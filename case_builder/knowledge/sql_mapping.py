"""Discover SQL dictionary, menu, and role mappings via LLM schema understanding + deterministic verification."""
from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import defaultdict
from pathlib import Path
from typing import Optional
from weakref import WeakValueDictionary

from pydantic import BaseModel, ConfigDict, Field

from ..facts.models import VerifiedFact
from ..facts.store import VerifiedFactStore
from ..languages import BACKEND_CODE_EXTS, CLIENT_CODE_EXTS
from ..model.provider import IModelProvider, llm_call_stage
from ..repo_index import RepoIndex
from . import sql_parser
from .base import DictCatalog, DictDefinition, DictItem, MenuNode, RoleBinding

_FACT_KIND, _FACT_KEY, _SCHEMA_VERSION = "sql_dict", "global", 2
_LOCK_GUARD = threading.Lock()
_PROJECT_LOCKS = WeakValueDictionary()

_NAME = r'[`"]?([A-Za-z_]\w*)[`"]?'
_INSERT = re.compile(rf"INSERT\s+(?:IGNORE\s+)?INTO\s+{_NAME}\s*(?:\(([^)]+)\))?\s+VALUES\s*(\(.+\))", re.I | re.S)
_UPDATE_STMT = re.compile(rf"UPDATE\s+{_NAME}\s+SET\s+([\s\S]+?)\s+WHERE\s+([\s\S]+)$", re.I)
_MUTATION = re.compile(rf"(?:UPDATE|DELETE\s+FROM|REPLACE\s+INTO)\s+{_NAME}", re.I)
_RESET = re.compile(rf"(?:TRUNCATE(?:\s+TABLE)?|DROP\s+TABLE(?:\s+IF\s+EXISTS)?)\s+{_NAME}", re.I)
_PRIVATE = re.compile(r"password|passwd|secret|token|api_?key|private_?key|credential|salt|email|phone|mobile|login_ip", re.I)
_DICT_TABLE_HINT = re.compile(r"dict|enum|code|lookup|option", re.I)
_META_TABLE_HINT = re.compile(r"dict|enum|code|lookup|option|menu|nav|resource|role", re.I)
_NON_DICT_TABLE = re.compile(
    r"^(?:(?:sys_|t_)?(?:[a-z0-9_]*_)?(?:menu|role|user|dept|post|notice|config|job|oper_?log|logininfor|"
    r"gen_table|qrtz_|quartz_|act_|flyway|schema_version|alembic).*|.*(?:_role_menu|_user_role|_role_dept|_user_post))$", re.I,
)
_IGNORED_SEGS = frozenset({"test", "tests", "__tests__", "coverage", "fixtures", "golden_fixtures"})
_SOURCE_EXTS = tuple(dict.fromkeys((*CLIENT_CODE_EXTS, *BACKEND_CODE_EXTS, ".xml")))

_SYSTEM_PROMPT = """从实际项目的 SQL 建表与 INSERT 样本中识别字典表、菜单表、角色表及角色-菜单关联表的列语义，返回单个 JSON 对象：
1. `metadata_mapping`（字典表，小写物理表名为键）：`dict_code`, `item_value`, `item_label`, 可选 `dict_name` / `parent_table` / `parent_key` / `parent_code`
2. `menu_tables`（可选）：`menu_id`, `parent_id`, `menu_name`, 可选 `url` / `menu_code` / `order_col` / `visible_col` / `type_col`
3. `role_tables`（可选）：`role_name`, 可选 `role_id` / `role_code`
4. `role_menu_tables`（可选）：`role_id`, `menu_id`
所有值必须是真实物理列名；不要把主键 id 当成 dict_code；不确定请省略。"""


class MappingColumns(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dict_code: str
    item_value: str
    item_label: str
    dict_name: str = ""
    parent_table: str = ""
    parent_key: str = ""
    parent_code: str = ""


class MenuMappingColumns(BaseModel):
    model_config = ConfigDict(extra="forbid")
    menu_id: str
    parent_id: str
    menu_name: str
    url: str = ""
    menu_code: str = ""
    order_col: str = ""
    visible_col: str = ""
    type_col: str = ""


class RoleMappingColumns(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role_name: str
    role_id: str = ""
    role_code: str = ""


class RoleMenuMappingColumns(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role_id: str
    menu_id: str


class MappingProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    metadata_mapping: dict[str, MappingColumns] = Field(default_factory=dict)
    menu_tables: dict[str, MenuMappingColumns] = Field(default_factory=dict)
    role_tables: dict[str, RoleMappingColumns] = Field(default_factory=dict)
    role_menu_tables: dict[str, RoleMenuMappingColumns] = Field(default_factory=dict)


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
    t = token.strip()
    if not t or t.upper() == "NULL":
        return None
    if re.fullmatch(r"-?\d+(?:\.\d+)?", t):
        return t
    if re.fullmatch(r"'(?:[^'\\]|\\.|'')*'", t, re.S):
        return t[1:-1].replace("''", "'").replace("\\'", "'")
    return None


def _scan_sql_tables(root: Path, repo_index: Optional[RepoIndex] = None):
    if not root.is_dir():
        raise FileNotFoundError(f"工程目录不存在：{root}")
    idx = repo_index if (repo_index and Path(repo_index.root).resolve() == root) else RepoIndex(str(root))
    sql_files, sql_hashes = [], {}
    for item in idx.all_files(exts=(".sql",)):
        if any(s in _IGNORED_SEGS for s in item.rel_path.lower().split("/")):
            continue
        p = Path(item.abs_path)
        if p.is_symlink():
            continue
        try:
            if not p.resolve().is_relative_to(root):
                continue
        except OSError:
            continue
        sql_hashes[item.rel_path] = idx.sha12(item.abs_path)
        sql_files.append(p)

    digest = hashlib.sha256(f"sql-dict-v{_SCHEMA_VERSION}".encode())
    for rel in sorted(sql_hashes):
        digest.update(f"\0{rel}:{sql_hashes[rel]}".encode())
    fingerprint = digest.hexdigest()

    layouts, tables, table_cols = {}, defaultdict(list), {}
    mutated, incomplete, pending_updates = set(), set(), []
    scripts = []
    for p in sql_files:
        txt = p.read_text(encoding="utf-8-sig", errors="replace")
        scripts.append(txt)
        sql_parser.collect_create_table_schemas(txt, layouts)

    for script in scripts:
        for stmt in sql_parser.iter_sql_statements(script):
            if not (m := _INSERT.fullmatch(stmt)):
                if up_m := _UPDATE_STMT.match(stmt):
                    tn = up_m.group(1).lower()
                    mutated.add(tn)
                    if wm := re.search(r"[`\"']?([A-Za-z0-9_]+)[`\"']?\s*=\s*['\"]?([^'\"\s;]+)['\"]?", up_m.group(3)):
                        for assign in re.finditer(r"[`\"']?([A-Za-z0-9_]+)[`\"']?\s*=\s*['\"]?([^'\"\s,;]+)['\"]?", up_m.group(2)):
                            pending_updates.append((tn, assign.group(1).lower(), assign.group(2).strip(), wm.group(1).lower(), wm.group(2).strip()))
                elif mut := _MUTATION.match(stmt):
                    mutated.add(mut[1].lower())
                elif (rst := _RESET.match(stmt)) and rst[1].lower() in tables:
                    mutated.add(rst[1].lower())
                continue
            table, raw_names, values = m.groups()
            table = table.lower()
            names = [c.strip().strip('`"').lower() for c in raw_names.split(",")] if raw_names else layouts.get(table, [])
            if not names or len(names) != len(set(names)):
                incomplete.add(table)
                continue
            table_cols.setdefault(table, names)
            for item in sql_parser.extract_sql_value_tuples(values):
                cells = sql_parser.split_sql_values(item, preserve_literals=True)
                if len(cells) != len(names):
                    incomplete.add(table)
                    continue
                row = {cn: val for cn, cell in zip(names, cells) if (val := _literal(cell)) is not None}
                tables[table].append(row)
    return fingerprint, sql_hashes, dict(tables), table_cols, mutated, incomplete, pending_updates


def _is_candidate_shape(table: str, rows: list[dict[str, str]], cols: list[str]) -> bool:
    if len(cols) < 2 or not rows:
        return False
    if _DICT_TABLE_HINT.search(table) or _META_TABLE_HINT.search(table):
        return True
    if _NON_DICT_TABLE.match(table):
        return False
    return len(rows) >= 2 and len(cols) >= 3 and any(1 <= len({r[c] for r in rows if c in r}) < len([r for r in rows if c in r]) for c in cols)


def _is_inactive_row(row: dict[str, str]) -> bool:
    return any(row.get(k, "").strip().lower() in ("1", "2", "true") for k in ("del_flag", "is_deleted", "deleted")) or row.get("status", "").strip().lower() in ("disabled", "inactive", "deleted")


def _collect_source_texts(root: Path, repo_index: Optional[RepoIndex] = None) -> list[str]:
    idx = repo_index if (repo_index and Path(repo_index.root).resolve() == root) else RepoIndex(str(root))
    texts = []
    for item in idx.all_files(exts=_SOURCE_EXTS):
        if any(s in _IGNORED_SEGS for s in item.rel_path.lower().split("/")):
            continue
        p = Path(item.abs_path)
        try:
            if not p.is_symlink() and p.resolve().is_relative_to(root) and p.stat().st_size <= 200_000:
                if txt := idx.read_text(item.abs_path):
                    texts.append(txt)
        except OSError:
            continue
    return texts


def _verify(root: Path, tables, table_cols, mutated, incomplete, mappings: dict[str, MappingColumns], rejected: dict[str, str], repo_index: Optional[RepoIndex] = None):
    verified, projected, source_texts = {}, {}, None
    for raw_t, prop in mappings.items():
        table = raw_t.lower()
        if table not in tables:
            rejected[table] = "候选表不存在或无 INSERT 数据"
            continue
        if table in mutated or table in incomplete:
            rejected[table] = "SQL 含未支持的数据变更或不完整记录"
            continue
        cc, cv, cl, cd = prop.dict_code.strip().lower(), prop.item_value.strip().lower(), prop.item_label.strip().lower(), prop.dict_name.strip().lower()
        pt, pk_c, pc_c = prop.parent_table.strip().lower(), prop.parent_key.strip().lower(), prop.parent_code.strip().lower()
        cols = set(table_cols.get(table, []))
        mapped = [cc, cv, cl]
        if len(set(mapped)) != 3 or not set(mapped) <= cols:
            rejected[table] = "提案未使用候选表中三个独立的物理列"
            continue
        if any(_PRIVATE.search(c) for c in mapped):
            rejected[table] = "候选列包含敏感字段"
            continue

        parent_lookup = {}
        if pt:
            if pt not in tables or pt in mutated or not ({pk_c, pc_c} <= set(table_cols.get(pt, []))):
                rejected[table] = f"主表 {pt} 无效或缺少关联列"
                continue
            pcols = set(table_cols.get(pt, []))
            for pr in tables[pt]:
                if not _is_inactive_row(pr) and (pk := pr.get(pk_c, "").strip()) and (pc := pr.get(pc_c, "").strip()):
                    parent_lookup[pk] = (pc, pr.get(cd, "").strip() if cd and cd in pcols else "")
            if not parent_lookup:
                rejected[table] = f"主表 {pt} 无有效字典主记录"
                continue

        rows = [r for r in tables[table] if not _is_inactive_row(r)]
        if not rows:
            rejected[table] = "表内无有效活跃字典记录"
            continue

        facts, groups, vals, lbls, fail = {}, set(), [], [], ""
        for r in rows:
            if not ({cc, cv, cl} <= r.keys()):
                fail = "部分记录缺少映射列、包含 SQL NULL 或由表达式动态生成"
                break
            rc, iv, il = r[cc].strip(), r[cv].strip(), r[cl].strip()
            dn = r.get(cd, "").strip() if cd and cd in cols else ""
            if pt:
                if not (joined := parent_lookup.get(rc)):
                    continue
                dc, dn = joined[0], (dn or joined[1])
            else:
                dc = rc
            if not dc or iv == "" or not il:
                fail = "存在空的字典编码、存储值或展示标签"
                break
            k = (dc.upper(), iv)
            if k in facts and facts[k][1] != il:
                fail = "同一字典的同一存储值存在冲突标签"
                break
            facts[k] = (dc, il, dn)
            groups.add(dc)
            vals.append(iv)
            lbls.append(il)
        if fail or not facts:
            rejected[table] = fail or "未能提取到有效字典项"
            continue

        ni, ng = len(facts), len(groups)
        if (ni >= 4 and ng == ni) or (ng >= 3 and all(re.fullmatch(r"\d+", g) for g in groups)):
            rejected[table] = "dict_code 列疑似主键列而非字典分组编码"
            continue
        code_lbl = sum(1 for x in lbls if re.fullmatch(r"-?\d+|[A-Za-z]", x))
        txt_val = sum(1 for x in vals if re.search(r"[\u4e00-\u9fff\s]", x) or (len(x) >= 2 and not re.fullmatch(r"-?\d+", x)))
        if ni >= 2 and (code_lbl / ni) >= 0.8 and (txt_val / ni) >= 0.5:
            rejected[table] = "item_value 与 item_label 疑似倒置"
            continue

        if source_texts is None:
            source_texts = _collect_source_texts(root, repo_index=repo_index)
        code_refs = 0
        if source_texts:
            joined_src = "\n".join(source_texts)
            code_refs = sum(1 for g in groups if len(g) >= 2 and re.search(rf"(?<![A-Za-z0-9_$]){re.escape(g)}(?![A-Za-z0-9_$])", joined_src))
            if ng >= 3 and code_refs == 0 and not _DICT_TABLE_HINT.search(table):
                rejected[table] = "提取的字典编码在项目源码中 0 次命中且表名非字典表"
                continue

        ev = [f"table={table}", f"groups={ng}", f"items={ni}"] + ([f"code_refs={code_refs}/{ng}"] if source_texts else []) + ([f"parent={pt}"] if pt else [])
        verified[table], projected[table] = VerifiedMapping(columns=prop, evidence=ev), facts

    owners = defaultdict(dict)
    for t, facts in projected.items():
        for k, (_, lbl, _) in facts.items():
            owners[k][t] = lbl
    for bt in owners.values():
        if len(set(bt.values())) > 1:
            for t in bt:
                verified.pop(t, None)
                rejected[t] = "多个候选表对同一字典值给出了冲突标签"

    catalog, grouped_defs = DictCatalog(), {}
    for t in verified:
        for (_, val), (code, lbl, dn) in projected[t].items():
            sp, cdn, items = grouped_defs.setdefault(code.upper(), (code, dn, {}))
            if dn and not cdn:
                grouped_defs[code.upper()] = (sp, dn, items)
            items[val] = lbl
    for sp, dn, items in grouped_defs.values():
        catalog.dictionaries[sp] = DictDefinition(dict_code=sp, dict_name=dn, source="VERIFIED_SQL", items=[DictItem(value=v, label=l) for v, l in items.items()])
    return verified, catalog


def _apply_menu_updates(catalog: DictCatalog, updates, menu_tables: set[str]) -> None:
    if not updates or not menu_tables:
        return
    for tname, scol, sval, wcol, wval in updates:
        if tname not in menu_tables or scol not in ("display_flag", "visible", "is_visible", "del_flag", "status", "menu_name"):
            continue
        wv, sv, sv_l = wval.strip().lower(), sval.strip(), sval.strip().lower()
        kept = []
        for mn in catalog.menus:
            hit = ((wcol in ("menu_code", "code") and (mn.menu_code or "").lower() == wv) or (wcol in ("menu_id", "id") and (mn.menu_id or "").lower() == wv)
                   or (wcol in ("menu_name", "title", "name") and (mn.menu_name or "").lower() == wv) or (wcol in ("url", "path") and (mn.url or "").lower() == wv))
            if hit:
                if scol == "del_flag" and sv_l in ("1", "2", "true"):
                    continue
                if scol == "visible":
                    mn.visible = sv_l not in ("1", "false", "n", "no")
                elif scol in ("display_flag", "is_visible"):
                    mn.visible = sv_l not in ("0", "false", "n", "no")
                elif scol == "status" and sv_l in ("disabled", "inactive", "deleted"):
                    mn.visible = False
                elif scol == "menu_name" and sv:
                    mn.menu_name = sv
            kept.append(mn)
        catalog.menus = kept


def _verify_and_build_menus_roles(tables, table_cols, pending_updates, menu_tables, role_tables, role_menu_tables, catalog: DictCatalog, rejected: dict[str, str]):
    acc_m, acc_r, acc_rm = {}, {}, {}
    seen_mids = {m.menu_id for m in catalog.menus if m.menu_id}
    conf_menus = set()
    for raw_t, spec in menu_tables.items():
        t = raw_t.lower()
        if t not in tables:
            continue
        cols = set(table_cols.get(t, []))
        cid, cpid, cname = spec.menu_id.strip().lower(), spec.parent_id.strip().lower(), spec.menu_name.strip().lower()
        curl, ccode, cord, cvis, ctype = spec.url.strip().lower(), spec.menu_code.strip().lower(), spec.order_col.strip().lower(), spec.visible_col.strip().lower(), spec.type_col.strip().lower()
        if not ({cid, cpid, cname} <= cols) or len({cid, cpid, cname}) != 3 or (not curl and not ccode) or any(_PRIVATE.search(c) for c in (cid, cpid, cname)):
            rejected[t] = "菜单提案未使用有效且独立的主键/父键/名称列"
            continue
        added = 0
        for r in tables[t]:
            if _is_inactive_row(r) or (ctype and r.get(ctype, "").strip().upper() in ("F", "BUTTON", "BTN")):
                continue
            mid, mname = r.get(cid, "").strip(), r.get(cname, "").strip()
            if not mid or not mname or mid in seen_mids:
                continue
            seen_mids.add(mid)
            ov = int(r[cord]) if (cord and cord in cols and r.get(cord, "").lstrip("-").isdigit()) else 0
            vis = True
            if cvis and cvis in cols and cvis in r:
                vr = r[cvis].strip().lower()
                vis = (vr not in ("1", "false", "n", "no")) if cvis == "visible" else (vr not in ("0", "false", "n", "no"))
            catalog.menus.append(MenuNode(
                menu_id=mid, parent_id=r.get(cpid, "").strip(), menu_name=mname,
                menu_code=r.get(ccode, "").strip() if ccode and ccode in cols else "",
                url=r.get(curl, "").strip() if curl and curl in cols else "", order=ov, visible=vis, source="VERIFIED_SQL",
            ))
            added += 1
        if added:
            acc_m[t] = spec
            conf_menus.add(t)
    _apply_menu_updates(catalog, pending_updates, conf_menus)

    role_id_map, existing_roles = {}, {r.role_name.lower(): r for r in catalog.roles}
    for raw_t, spec in role_tables.items():
        t = raw_t.lower()
        if t not in tables:
            continue
        cols = set(table_cols.get(t, []))
        cn, cid, cc = spec.role_name.strip().lower(), spec.role_id.strip().lower(), spec.role_code.strip().lower()
        if cn not in cols or _PRIVATE.search(cn):
            rejected[t] = "角色提案列不存在"
            continue
        added = 0
        for r in tables[t]:
            if _is_inactive_row(r) or not (rn := r.get(cn, "").strip()):
                continue
            rid = r.get(cid, "").strip() if cid and cid in cols else ""
            if rn.lower() in existing_roles:
                if rid:
                    role_id_map[rid] = existing_roles[rn.lower()]
                continue
            rb = RoleBinding(role_name=rn, role_code=r.get(cc, "").strip() if cc and cc in cols else "", source="VERIFIED_SQL")
            existing_roles[rn.lower()] = rb
            catalog.roles.append(rb)
            if rid:
                role_id_map[rid] = rb
            added += 1
        if added:
            acc_r[t] = spec

    menu_id_map = {m.menu_id: m for m in catalog.menus if m.menu_id}
    for raw_t, spec in role_menu_tables.items():
        t = raw_t.lower()
        if t not in tables:
            continue
        cols = set(table_cols.get(t, []))
        cr, cm = spec.role_id.strip().lower(), spec.menu_id.strip().lower()
        if not cr or not cm or cr == cm or not ({cr, cm} <= cols):
            continue
        linked = 0
        for r in tables[t]:
            if (rb := role_id_map.get(r.get(cr, "").strip())) and (mn := menu_id_map.get(r.get(cm, "").strip())):
                for tgt in (mn.url, mn.menu_code, mn.menu_name):
                    if tgt and tgt != "#" and tgt not in rb.target_menus:
                        rb.target_menus.append(tgt)
                linked += 1
        if linked:
            acc_rm[t] = spec
    return acc_m, acc_r, acc_rm


def _pick_col(cols: list[str], candidates: tuple[str, ...]) -> str:
    return next((c for c in candidates if c in cols), "")


def extract_standard_sql_menus_and_roles(project_root: str | Path, repo_index: Optional[RepoIndex] = None) -> DictCatalog:
    root = Path(project_root).resolve()
    catalog = DictCatalog()
    if not root.is_dir():
        return catalog
    _fp, _h, tables, table_cols, _m, _inc, pending = _scan_sql_tables(root, repo_index=repo_index)
    mt, rt, rmt = {}, {}, {}
    for t, cols in table_cols.items():
        mid, mpid, mname = _pick_col(cols, ("menu_id", "res_id", "resource_id", "nav_id", "id")), _pick_col(cols, ("parent_id", "pid", "parent_menu_id", "p_id")), _pick_col(cols, ("menu_name", "res_name", "resource_name", "nav_name", "title", "label", "name"))
        murl, mcode = _pick_col(cols, ("url", "route_path", "menu_url", "path", "component")), _pick_col(cols, ("menu_code", "res_code", "perms", "menu_key", "code"))
        if mid and mpid and mname and (murl or mcode) and any(c in cols for c in ("menu_id", "menu_name", "menu_code", "menu_url", "route_path", "component", "url", "perms")):
            mt[t] = MenuMappingColumns(menu_id=mid, parent_id=mpid, menu_name=mname, url=murl, menu_code=mcode,
                                       order_col=_pick_col(cols, ("menu_order", "order_num", "sort_order", "sort", "seq")),
                                       visible_col=_pick_col(cols, ("display_flag", "is_visible", "visible")),
                                       type_col=_pick_col(cols, ("menu_type", "res_type")))
        if rn := _pick_col(cols, ("role_name", "rolename")):
            rt[t] = RoleMappingColumns(role_name=rn, role_id=_pick_col(cols, ("role_id", "roleid", "id")), role_code=_pick_col(cols, ("role_code", "role_key", "code")))
        if not any(c in cols for c in ("role_name", "menu_name", "title")):
            rr, rm = _pick_col(cols, ("role_id", "roleid")), _pick_col(cols, ("menu_id", "menuid", "res_id", "resource_id", "permission_id"))
            if rr and rm:
                rmt[t] = RoleMenuMappingColumns(role_id=rr, menu_id=rm)
    _verify_and_build_menus_roles(tables, table_cols, pending, mt, rt, rmt, catalog, {})
    return catalog


def discover_dictionary_mappings(
    project_root: str | Path, model_provider: IModelProvider | None = None, *, refresh: bool = False,
    fact_store: VerifiedFactStore | None = None, repo_index: Optional[RepoIndex] = None,
    use_cache: bool = True, write_cache: Optional[bool] = None,
) -> DiscoveryResult:
    root = Path(project_root).resolve()
    with _LOCK_GUARD:
        plock = _PROJECT_LOCKS.setdefault(root, threading.Lock())
    try:
        with plock:
            return _discover(
                root, model_provider, refresh, fact_store,
                repo_index=repo_index, use_cache=use_cache, write_cache=write_cache,
            )
    except (OSError, UnicodeError) as exc:
        return DiscoveryResult(status="error", note=f"无法读取或保存项目证据：{exc}")


def _discover(
    root: Path, provider: IModelProvider | None, refresh: bool,
    fact_store: VerifiedFactStore | None, repo_index: Optional[RepoIndex] = None,
    use_cache: bool = True, write_cache: Optional[bool] = None,
) -> DiscoveryResult:
    fp, sql_hashes, tables, table_cols, mutated, incomplete, pending = _scan_sql_tables(root, repo_index=repo_index)
    cands = [
        t for t in sorted(tables)
        if not ((t in mutated and not re.search(r"menu|nav|resource|role", t, re.I)) or t in incomplete)
        and _is_candidate_shape(t, tables[t], [c for c in table_cols.get(t, []) if not _PRIVATE.search(c)])
    ][:25]
    rejected = {
        t: "SQL 含未支持的数据变更或不完整记录"
        for t in sorted(tables)
        if ((t in mutated and not re.search(r"menu|nav|resource|role", t, re.I)) or t in incomplete)
        and _is_candidate_shape(t, tables[t], [c for c in table_cols.get(t, []) if not _PRIVATE.search(c)])
    }
    res = DiscoveryResult(status="no_candidates", fingerprint=fp, rejected=rejected)
    if not cands:
        res.status = "unconfirmed" if rejected else "no_candidates"
        if not rejected:
            res.note = "未检测到包含 INSERT 样本的 SQL 字典候选表"
        return res

    store = (fact_store or VerifiedFactStore(str(root), load_existing=True)) if use_cache else None
    cached_prop, cached_rej = None, {}
    if store is not None and not refresh and (fact := store.get_fresh(_FACT_KIND, _FACT_KEY, verifier_version=str(_SCHEMA_VERSION))) and fact.payload.get("fingerprint") == fp:
        try:
            cached_prop = MappingProposal(
                metadata_mapping=fact.payload.get("metadata_mapping", {}), menu_tables=fact.payload.get("menu_tables", {}),
                role_tables=fact.payload.get("role_tables", {}), role_menu_tables=fact.payload.get("role_menu_tables", {}),
            )
            if isinstance(rr := fact.payload.get("rejected", {}), dict):
                cached_rej = {k: str(v) for k, v in rr.items()}
        except Exception:
            cached_prop = None

    if cached_prop and (cached_prop.metadata_mapping or cached_prop.menu_tables or cached_prop.role_tables):
        crej = dict(rejected)
        acc, cat = _verify(root, tables, table_cols, mutated, incomplete, cached_prop.metadata_mapping, crej, repo_index=repo_index)
        am, ar, _arm = _verify_and_build_menus_roles(tables, table_cols, pending, cached_prop.menu_tables, cached_prop.role_tables, cached_prop.role_menu_tables, cat, crej)
        if len(acc) == len(cached_prop.metadata_mapping) and len(am) == len(cached_prop.menu_tables) and len(ar) == len(cached_prop.role_tables):
            for k, v in cached_rej.items():
                if k not in acc:
                    crej.setdefault(k, v)
            return DiscoveryResult(status="partial" if crej else "verified", fingerprint=fp, accepted=acc, rejected=crej, cache_hit=True, catalog=cat)

    if provider is None:
        return DiscoveryResult(status="needs_model", fingerprint=fp, rejected=rejected, note="当前 SQL 指纹没有可复用的验真映射")

    samples = {
        t: {"columns": (cols := [c for c in table_cols.get(t, []) if not _PRIVATE.search(c)]), "sample_rows": [{c: r[c][:80] for c in cols if c in r} for r in tables[t][:5]]}
        for t in cands
    }
    try:
        res.model_calls = 1
        with llm_call_stage("SQL_DICT"):
            prop = MappingProposal.model_validate(
                provider.generate_structured_json(
                    system_prompt=_SYSTEM_PROMPT,
                    user_prompt=json.dumps({"tables": samples}, ensure_ascii=False),
                    schema_model=MappingProposal,
                    temperature=0.0,
                    reasoning_effort="none",
                    max_attempts=1,
                )
            )
    except Exception as exc:
        res.status, res.note = "error", f"候选映射生成失败（{type(exc).__name__}）"
        return res

    res.accepted, res.catalog = _verify(root, tables, table_cols, mutated, incomplete, prop.metadata_mapping, rejected, repo_index=repo_index)
    am, ar, arm = _verify_and_build_menus_roles(tables, table_cols, pending, prop.menu_tables, prop.role_tables, prop.role_menu_tables, res.catalog, rejected)
    res.rejected = rejected
    can_write = use_cache if write_cache is None else write_cache
    if res.accepted or am or ar:
        res.status = "partial" if rejected else "verified"
        if store is not None and can_write:
            try:
                store.put(VerifiedFact(
                    kind=_FACT_KIND, key=_FACT_KEY,
                    payload={
                        "version": _SCHEMA_VERSION, "fingerprint": fp,
                        "metadata_mapping": {t: v.columns.model_dump() for t, v in res.accepted.items()},
                        "menu_tables": {t: v.model_dump() for t, v in am.items()},
                        "role_tables": {t: v.model_dump() for t, v in ar.items()},
                        "role_menu_tables": {t: v.model_dump() for t, v in arm.items()},
                        "evidence": {t: v.evidence for t, v in res.accepted.items()}, "rejected": rejected,
                    },
                    evidence_hashes=sql_hashes, verifier_version=str(_SCHEMA_VERSION),
                ), require_evidence=True, persist=True)
            except OSError as exc:
                res.status, res.note = "error", f"已验真，但无法保存映射缓存：{exc}"
    else:
        res.status = "unconfirmed"
    return res
