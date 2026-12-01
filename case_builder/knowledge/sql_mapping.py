"""Discover SQL dictionary mappings via LLM schema understanding + framework-agnostic data verification."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections import defaultdict
from pathlib import Path
from weakref import WeakValueDictionary

from pydantic import BaseModel, ConfigDict, Field

from ..facts.models import VerifiedFact
from ..facts.store import VerifiedFactStore
from ..model.provider import IModelProvider
from ..utils import DEFAULT_IGNORE_DIRS
from .base import DictCatalog, DictDefinition, DictItem

_FACT_KIND = "sql_dict"
_FACT_KEY = "global"
_SCHEMA_VERSION = 2
_LOCK_GUARD = threading.Lock()
_PROJECT_LOCKS = WeakValueDictionary()

_NAME = r'[`"]?([A-Za-z_]\w*)[`"]?'
_INSERT = re.compile(
    rf"INSERT\s+(?:IGNORE\s+)?INTO\s+{_NAME}\s*(?:\(([^)]+)\))?\s+VALUES\s*(\(.+\))",
    re.I | re.S,
)
_MUTATION = re.compile(rf"(?:UPDATE|DELETE\s+FROM|REPLACE\s+INTO)\s+{_NAME}", re.I)
_RESET = re.compile(rf"(?:TRUNCATE(?:\s+TABLE)?|DROP\s+TABLE(?:\s+IF\s+EXISTS)?)\s+{_NAME}", re.I)
_PRIVATE = re.compile(
    r"password|passwd|secret|token|api_?key|private_?key|credential|salt|email|phone|mobile|login_ip",
    re.I,
)
_DICT_TABLE_HINT = re.compile(r"dict|enum|code|lookup|option", re.I)
_NON_DICT_TABLE = re.compile(
    r"^(?:(?:sys_|t_|bw_)?(?:[a-z0-9_]*_)?(?:menu|role|user|dept|post|notice|config|job|oper_?log|logininfor|"
    r"gen_table|qrtz_|quartz_|act_|flyway|schema_version|alembic).*|.*(?:_role_menu|_user_role|_role_dept|_user_post))$",
    re.I,
)
_IGNORED = DEFAULT_IGNORE_DIRS | {"test", "tests", "__tests__", "coverage", "fixtures", "golden_fixtures"}
_SOURCE_EXTS = {".vue", ".js", ".ts", ".tsx", ".jsx", ".java", ".kt", ".py", ".go", ".xml", ".html"}

_SYSTEM_PROMPT = """从实际项目的 SQL 建表与 INSERT 样本中识别字典表及其列语义，返回单个 JSON 对象。
metadata_mapping 以物理表名（小写）为键：
- dict_code: 字典组编码列（若为“主表+明细表”外键结构，填明细表的外键列）
- item_value: 选项存储值列
- item_label: 选项展示文字列
- dict_name: 可选，字典中文名称列（无则留空字符串 ""）
- parent_table / parent_key / parent_code: 可选，仅主子表结构填写（主表名、主表关联键、主表字典编码列）；单表结构留空 ""
所有值必须是真实的物理列名，不能是数据内容。不要把主键 id 列当成 dict_code，也不要把非字典业务表（菜单/用户/角色/日志等）放进来；若存在字典目录主表（如 sys_dict_type）但明细表（如 sys_dict_data）已自带 dict_type，只需输出明细表，不要单独输出无选项值/标签的主表。
不确定或非字典表请省略；若无字典表返回 {"metadata_mapping":{}}。"""


class MappingColumns(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dict_code: str
    item_value: str
    item_label: str
    dict_name: str = ""
    parent_table: str = ""
    parent_key: str = ""
    parent_code: str = ""


class MappingProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    metadata_mapping: dict[str, MappingColumns] = Field(default_factory=dict)


class VerifiedMapping(BaseModel):
    columns: MappingColumns
    evidence: list[str] = Field(default_factory=list)


class DiscoveryResult(BaseModel):
    status: str
    fingerprint: str = ""
    accepted: dict[str, VerifiedMapping] = Field(default_factory=dict)
    rejected: dict[str, str] = Field(default_factory=dict)
    cache_hit: bool = False
    model_calls: int = 0
    note: str = ""
    catalog: DictCatalog = Field(default_factory=DictCatalog)


def _literal(token: str) -> str | None:
    """Parse portable SQL literals (numbers and single-quoted strings); reject NULL/expressions."""
    t = token.strip()
    if not t or t.upper() == "NULL":
        return None
    if re.fullmatch(r"-?\d+(?:\.\d+)?", t):
        return t
    if re.fullmatch(r"'(?:[^'\\]|\\.|'')*'", t, re.S):
        inner = t[1:-1].replace("''", "'").replace("\\'", "'")
        return inner
    return None


def _scan_sql_tables(root: Path):
    from .dict_providers import StaticRepoDictProvider as SQL

    if not root.is_dir():
        raise FileNotFoundError(f"工程目录不存在：{root}")

    sql_files: list[Path] = []
    sql_hashes: dict[str, str] = {}
    for base, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d.lower() not in _IGNORED and not d.startswith((".", "output_cases")))
        for name in sorted(files):
            path = Path(base, name)
            if path.suffix.lower() != ".sql" or path.is_symlink():
                continue
            try:
                if not path.resolve().is_relative_to(root):
                    continue
                data = path.read_bytes()
            except OSError:
                continue
            rel = path.relative_to(root).as_posix()
            sql_hashes[rel] = hashlib.sha256(data).hexdigest()[:12]
            sql_files.append(path)

    digest = hashlib.sha256(f"sql-dict-v{_SCHEMA_VERSION}".encode())
    for rel in sorted(sql_hashes):
        digest.update(f"\0{rel}:{sql_hashes[rel]}".encode())
    fingerprint = digest.hexdigest()

    layouts: dict[str, list[str]] = {}
    tables: dict[str, list[dict[str, str]]] = defaultdict(list)
    table_cols: dict[str, list[str]] = {}
    mutated_tables: set[str] = set()
    incomplete_tables: set[str] = set()

    scripts: list[str] = []
    for path in sql_files:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        scripts.append(text)
        SQL._collect_create_table_schemas(text, layouts)

    for script in scripts:
        for statement in SQL._iter_sql_statements(script):
            match = _INSERT.fullmatch(statement)
            if not match:
                mutation = _MUTATION.match(statement)
                if mutation:
                    mutated_tables.add(mutation[1].lower())
                reset = _RESET.match(statement)
                if reset and reset[1].lower() in tables:
                    mutated_tables.add(reset[1].lower())
                continue
            table, raw_names, values = match.groups()
            table = table.lower()
            names = [c.strip().strip('`"').lower() for c in raw_names.split(",")] if raw_names else layouts.get(table, [])
            if not names or len(names) != len(set(names)):
                incomplete_tables.add(table)
                continue
            table_cols.setdefault(table, names)
            for item in SQL._extract_sql_value_tuples(values):
                cells = SQL._split_sql_values(item, preserve_literals=True)
                if len(cells) != len(names):
                    incomplete_tables.add(table)
                    continue
                row: dict[str, str] = {}
                for col_name, cell in zip(names, cells):
                    val = _literal(cell)
                    if val is not None:
                        row[col_name] = val
                tables[table].append(row)

    return fingerprint, sql_hashes, dict(tables), table_cols, mutated_tables, incomplete_tables


def _is_candidate_shape(table: str, rows: list[dict[str, str]], cols: list[str]) -> bool:
    if len(cols) < 2 or not rows:
        return False
    has_hint = bool(_DICT_TABLE_HINT.search(table))
    if not has_hint and _NON_DICT_TABLE.match(table):
        return False
    if has_hint:
        return True
    if len(rows) >= 2 and len(cols) >= 3:
        return any(
            1 <= len({r[c] for r in rows if c in r}) < len([r for r in rows if c in r])
            for c in cols
        )
    return False


def _select_candidate_tables(
    tables: dict[str, list[dict[str, str]]],
    table_cols: dict[str, list[str]],
    mutated_tables: set[str],
    incomplete_tables: set[str],
) -> list[str]:
    candidates: list[str] = []
    for table in sorted(tables):
        if table in mutated_tables or table in incomplete_tables:
            continue
        cols = [c for c in table_cols.get(table, []) if not _PRIVATE.search(c)]
        if _is_candidate_shape(table, tables[table], cols):
            candidates.append(table)
    return candidates[:25]


def _collect_source_texts(root: Path) -> list[str]:
    texts: list[str] = []
    for base, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d.lower() not in _IGNORED and not d.startswith((".", "output_cases")))
        for name in sorted(files):
            path = Path(base, name)
            if path.suffix.lower() not in _SOURCE_EXTS or path.is_symlink():
                continue
            try:
                if not path.resolve().is_relative_to(root):
                    continue
                if path.stat().st_size > 200_000:
                    continue
                texts.append(path.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                continue
    return texts


def _is_inactive_row(row: dict[str, str]) -> bool:
    for k in ("del_flag", "is_deleted", "deleted"):
        if k in row and row[k].strip().lower() in ("1", "2", "true"):
            return True
    if "status" in row and row["status"].strip().lower() in ("disabled", "inactive", "deleted"):
        return True
    return False


def _verify(
    root: Path,
    tables: dict[str, list[dict[str, str]]],
    table_cols: dict[str, list[str]],
    mutated_tables: set[str],
    incomplete_tables: set[str],
    mappings: dict[str, MappingColumns],
    rejected: dict[str, str],
):
    verified: dict[str, VerifiedMapping] = {}
    projected: dict[str, dict[tuple[str, str], tuple[str, str, str]]] = {}
    source_texts: list[str] | None = None

    for raw_table, proposal in mappings.items():
        table = raw_table.lower()
        if table not in tables:
            rejected[table] = "候选表不存在或无 INSERT 数据"
            continue
        if table in mutated_tables or table in incomplete_tables:
            rejected[table] = "SQL 含未支持的数据变更或不完整记录"
            continue

        c_code = proposal.dict_code.strip().lower()
        c_val = proposal.item_value.strip().lower()
        c_lbl = proposal.item_label.strip().lower()
        c_dname = proposal.dict_name.strip().lower()
        p_table = proposal.parent_table.strip().lower()
        p_key = proposal.parent_key.strip().lower()
        p_code = proposal.parent_code.strip().lower()

        cols = set(table_cols.get(table, []))
        mapped = [c_code, c_val, c_lbl]
        if len(set(mapped)) != 3 or not set(mapped) <= cols:
            rejected[table] = "提案未使用候选表中三个独立的物理列"
            continue
        if any(_PRIVATE.search(c) for c in mapped):
            rejected[table] = "候选列包含敏感字段"
            continue

        parent_lookup: dict[str, tuple[str, str]] = {}
        if p_table:
            if p_table not in tables or p_table in mutated_tables:
                rejected[table] = f"主表 {p_table} 不存在或含未支持的数据变更"
                continue
            p_cols = set(table_cols.get(p_table, []))
            if not p_key or not p_code or p_key not in p_cols or p_code not in p_cols:
                rejected[table] = f"主表 {p_table} 缺少关联列 {p_key}/{p_code}"
                continue
            for prow in tables[p_table]:
                if _is_inactive_row(prow):
                    continue
                pk = prow.get(p_key, "").strip()
                pc = prow.get(p_code, "").strip()
                pn = prow.get(c_dname, "").strip() if c_dname and c_dname in p_cols else ""
                if pk and pc:
                    parent_lookup[pk] = (pc, pn)
            if not parent_lookup:
                rejected[table] = f"主表 {p_table} 无有效字典主记录"
                continue

        rows = [r for r in tables[table] if not _is_inactive_row(r)]
        if not rows:
            rejected[table] = "表内无有效活跃字典记录"
            continue

        facts: dict[tuple[str, str], tuple[str, str, str]] = {}
        groups: set[str] = set()
        val_samples: list[str] = []
        lbl_samples: list[str] = []
        failed_reason = ""

        for row in rows:
            if not ({c_code, c_val, c_lbl} <= row.keys()):
                failed_reason = "部分记录缺少映射列、包含 SQL NULL 或由表达式动态生成"
                break
            raw_code = row[c_code].strip()
            ival = row[c_val].strip()
            ilbl = row[c_lbl].strip()
            dname = row.get(c_dname, "").strip() if c_dname and c_dname in cols else ""
            if p_table:
                joined = parent_lookup.get(raw_code)
                if not joined:
                    continue
                dcode, pdname = joined
                if not dname:
                    dname = pdname
            else:
                dcode = raw_code

            if not dcode or ival == "" or not ilbl:
                failed_reason = "存在空的字典编码、存储值或展示标签"
                break
            key = (dcode.upper(), ival)
            if key in facts and facts[key][1] != ilbl:
                failed_reason = "同一字典的同一存储值存在冲突标签"
                break
            facts[key] = (dcode, ilbl, dname)
            groups.add(dcode)
            val_samples.append(ival)
            lbl_samples.append(ilbl)

        if failed_reason or not facts:
            rejected[table] = failed_reason or "未能提取到有效字典项"
            continue

        # Cardinality guard: prevent primary-key id columns from impersonating dict_code
        n_items = len(facts)
        n_groups = len(groups)
        if n_items >= 4 and n_groups == n_items:
            rejected[table] = "dict_code 列每组仅含 1 条记录，疑似主键列而非字典分组编码"
            continue
        if n_groups >= 3 and all(re.fullmatch(r"\d+", g) for g in groups):
            rejected[table] = "dict_code 列全为纯数字编号，疑似主键列而非字典分组编码"
            continue

        # Value / Label inversion guard
        code_like_lbl = sum(1 for x in lbl_samples if re.fullmatch(r"-?\d+|[A-Za-z]", x))
        text_like_val = sum(
            1 for x in val_samples
            if re.search(r"[\u4e00-\u9fff\s]", x) or (len(x) >= 2 and not re.fullmatch(r"-?\d+", x))
        )
        if n_items >= 2 and (code_like_lbl / n_items) >= 0.8 and (text_like_val / n_items) >= 0.5:
            rejected[table] = "item_value 与 item_label 疑似倒置"
            continue

        # Cross-codebase literal reference check (framework-agnostic)
        if source_texts is None:
            source_texts = _collect_source_texts(root)
        code_refs = 0
        if source_texts:
            joined_src = "\n".join(source_texts)
            for g in groups:
                if len(g) >= 2 and re.search(rf"(?<![A-Za-z0-9_$]){re.escape(g)}(?![A-Za-z0-9_$])", joined_src):
                    code_refs += 1
            if n_groups >= 3 and code_refs == 0 and not _DICT_TABLE_HINT.search(table):
                rejected[table] = "提取的字典编码在项目源码中 0 次命中且表名非字典表"
                continue

        ev = [f"table={table}", f"groups={n_groups}", f"items={n_items}"]
        if source_texts:
            ev.append(f"code_refs={code_refs}/{n_groups}")
        if p_table:
            ev.append(f"parent={p_table}")
        verified[table] = VerifiedMapping(columns=proposal, evidence=ev)
        projected[table] = facts

    # Cross-table conflict guard
    owners: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
    for table, facts in projected.items():
        for key, (_, label, _) in facts.items():
            owners[key][table] = label
    for by_table in owners.values():
        if len(set(by_table.values())) > 1:
            for table in by_table:
                verified.pop(table, None)
                rejected[table] = "多个候选表对同一字典值给出了冲突标签"

    catalog = DictCatalog()
    grouped_defs: dict[str, tuple[str, str, dict[str, str]]] = {}
    for table in verified:
        for (_, val), (code, label, dname) in projected[table].items():
            spelling, cur_dname, items = grouped_defs.setdefault(code.upper(), (code, dname, {}))
            if dname and not cur_dname:
                grouped_defs[code.upper()] = (spelling, dname, items)
            items[val] = label
    for spelling, dname, items in grouped_defs.values():
        catalog.dictionaries[spelling] = DictDefinition(
            dict_code=spelling,
            dict_name=dname,
            source="VERIFIED_SQL",
            items=[DictItem(value=v, label=l) for v, l in items.items()],
        )
    return verified, catalog


def discover_dictionary_mappings(
    project_root: str | Path,
    model_provider: IModelProvider | None = None,
    *,
    refresh: bool = False,
    fact_store: VerifiedFactStore | None = None,
) -> DiscoveryResult:
    """Discover SQL dictionary column mappings once and cache them in .casebuilder/facts.json."""
    root = Path(project_root).resolve()
    with _LOCK_GUARD:
        project_lock = _PROJECT_LOCKS.setdefault(root, threading.Lock())
    try:
        with project_lock:
            return _discover(root, model_provider, refresh, fact_store)
    except (OSError, UnicodeError) as exc:
        return DiscoveryResult(status="error", note=f"无法读取或保存项目证据：{exc}")


def _discover(
    root: Path,
    provider: IModelProvider | None,
    refresh: bool,
    fact_store: VerifiedFactStore | None,
) -> DiscoveryResult:
    fingerprint, sql_hashes, tables, table_cols, mutated, incomplete = _scan_sql_tables(root)
    candidate_names = _select_candidate_tables(tables, table_cols, mutated, incomplete)
    rejected: dict[str, str] = {}
    for t in sorted(tables):
        if t in mutated or t in incomplete:
            cols = [c for c in table_cols.get(t, []) if not _PRIVATE.search(c)]
            if _is_candidate_shape(t, tables[t], cols):
                rejected[t] = "SQL 含未支持的数据变更或不完整记录"

    result = DiscoveryResult(status="no_candidates", fingerprint=fingerprint, rejected=rejected)
    if not candidate_names:
        result.status = "unconfirmed" if rejected else "no_candidates"
        if not rejected:
            result.note = "未检测到包含 INSERT 样本的 SQL 字典候选表"
        return result

    store = fact_store or VerifiedFactStore(str(root), load_existing=True)
    cached_proposal: MappingProposal | None = None
    cached_rejected: dict[str, str] = {}
    if not refresh:
        fact = store.get_fresh(_FACT_KIND, _FACT_KEY, verifier_version=str(_SCHEMA_VERSION))
        if fact and fact.payload.get("fingerprint") == fingerprint:
            try:
                cached_proposal = MappingProposal(metadata_mapping=fact.payload.get("metadata_mapping", {}))
                raw_rej = fact.payload.get("rejected", {})
                if isinstance(raw_rej, dict):
                    cached_rejected = {k: str(v) for k, v in raw_rej.items()}
            except Exception:
                cached_proposal = None

    if cached_proposal and cached_proposal.metadata_mapping:
        cache_rejected = dict(rejected)
        accepted, catalog = _verify(
            root, tables, table_cols, mutated, incomplete, cached_proposal.metadata_mapping, cache_rejected
        )
        if len(accepted) == len(cached_proposal.metadata_mapping):
            result.cache_hit = True
            result.accepted = accepted
            result.catalog = catalog
            for k, v in cached_rejected.items():
                if k not in accepted:
                    cache_rejected.setdefault(k, v)
            result.rejected = cache_rejected
            result.status = "partial" if cache_rejected else "verified"
            return result

    if provider is None:
        result.rejected = rejected
        result.status = "needs_model"
        result.note = "当前 SQL 指纹没有可复用的验真映射"
        return result

    samples: dict[str, dict] = {}
    for table in candidate_names:
        cols = [c for c in table_cols.get(table, []) if not _PRIVATE.search(c)]
        sample_rows = [
            {c: row[c][:80] for c in cols if c in row}
            for row in tables[table][:5]
        ]
        samples[table] = {"columns": cols, "sample_rows": sample_rows}

    try:
        result.model_calls = 1
        raw = provider.generate_structured_json(
            system_prompt=_SYSTEM_PROMPT,
            user_prompt=json.dumps({"tables": samples}, ensure_ascii=False),
            schema_model=MappingProposal,
            temperature=0.0,
            reasoning_effort="none",
            max_attempts=1,
        )
        proposal = MappingProposal.model_validate(raw)
    except Exception as exc:
        result.status = "error"
        result.note = f"候选映射生成失败（{type(exc).__name__}）"
        return result

    result.accepted, result.catalog = _verify(
        root, tables, table_cols, mutated, incomplete, proposal.metadata_mapping, rejected
    )
    result.rejected = rejected
    if result.accepted:
        result.status = "partial" if rejected else "verified"
        try:
            store.put(
                VerifiedFact(
                    kind=_FACT_KIND,
                    key=_FACT_KEY,
                    payload={
                        "version": _SCHEMA_VERSION,
                        "fingerprint": fingerprint,
                        "metadata_mapping": {t: v.columns.model_dump() for t, v in result.accepted.items()},
                        "evidence": {t: v.evidence for t, v in result.accepted.items()},
                        "rejected": rejected,
                    },
                    evidence_hashes=sql_hashes,
                    verifier_version=str(_SCHEMA_VERSION),
                ),
                require_evidence=True,
                persist=True,
            )
        except OSError as exc:
            result.status = "error"
            result.note = f"已验真，但无法保存映射缓存：{exc}"
    else:
        result.status = "unconfirmed"
    return result
