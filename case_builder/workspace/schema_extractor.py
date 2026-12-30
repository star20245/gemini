"""Backend schema-extraction SPI (`ISchemaExtractor`) and built-in Java/MyBatis/JPA extractor."""
from __future__ import annotations

import os
import re
import threading
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Tuple

from ..config import ProjectConfig
from ..entities import TableSchemaEntity
from .models import BackendSlice, CallTreeNode
from .repo_index import RepoIndex


class ISchemaExtractor(ABC):
    """Symmetric backend SPI for attaching ORM/SQL/table-schema evidence onto a BackendSlice."""

    @abstractmethod
    def enrich_slice(
        self,
        bslice: BackendSlice,
        *,
        project_root: str,
        repo_index: RepoIndex,
        project_config: ProjectConfig,
        controller_file: str = "",
    ) -> None:
        """Mutate `bslice` in place to attach ORM/SQL mapper nodes and/or `table_schemas`."""


def _read_snippet(repo_index: RepoIndex, rel_path: str, start_line: int, end_line: int) -> str:
    lines = repo_index.read_lines(rel_path)
    if lines is None:
        return f"// [文件未在磁盘找到: {rel_path}]"
    s, e = max(1, start_line), min(len(lines), end_line)
    return "" if s > len(lines) or e < s else "\n".join(lines[s - 1 : e])


class JavaOrmSchemaExtractor(ISchemaExtractor):
    """Built-in backend schema extractor for Java/Kotlin MyBatis XML mappers and JPA/MyBatis-Plus entities."""

    _DB_VENDOR_RE = re.compile(r"(?:_mysql|_oracle|_pg|_postgres|_postgresql|_sqlserver|mapper|dao)$", re.I)
    _NS_RE = re.compile(r'<mapper\b[^>]*\bnamespace\s*=\s*[\'"]([^\'"]+)[\'"]', re.I)
    _TBL_ANN_RE = re.compile(r"@(?:Table|TableName)\s*\(")
    _GENERIC_ENTITY_RE = re.compile(
        r"(?:(?:BaseMapper|JpaRepository|CrudRepository|IService)\s*<\s*([A-Z][A-Za-z0-9_]+)|ServiceImpl\s*<\s*[A-Z]\w*\s*,\s*([A-Z][A-Za-z0-9_]+))"
    )

    def __init__(self, project_config: Optional[ProjectConfig] = None) -> None:
        self._project_config = project_config
        self._lock = threading.Lock()
        self._catalog_cache: Dict[
            Tuple[str, int, Tuple[str, ...]],
            Tuple[Dict[str, List[str]], Dict[str, List[str]], Dict[str, List[str]], Dict[str, str]],
        ] = {}

    def _vendor_suffix_re(self, project_config: ProjectConfig) -> re.Pattern[str]:
        cfg = self._project_config or project_config
        extra_v = [
            s if s.startswith("_") else f"_{s}"
            for s in (s.strip().lower() for s in cfg.backend_slicing.xml_vendor_suffixes if s and s.strip())
        ]
        if not extra_v:
            return self._DB_VENDOR_RE
        return re.compile(
            rf"(?:{'|'.join(re.escape(v) for v in extra_v)}|_mysql|_oracle|_pg|_postgres|_postgresql|_sqlserver|mapper|dao)$",
            re.I,
        )

    @staticmethod
    def _normalize_mapper_stem(raw_name: str, vendor_re: re.Pattern[str]) -> str:
        s, prev = re.sub(r"\.xml$", "", (raw_name or "").strip(), flags=re.I), None
        while s and s != prev:
            prev, s = s, vendor_re.sub("", s)
        return re.sub(r"[^a-z0-9]", "", s.lower())

    def _ensure_xml_catalog(
        self, project_root: str, repo_index: RepoIndex, project_config: ProjectConfig, vendor_re: re.Pattern[str],
    ) -> Tuple[Dict[str, List[str]], Dict[str, List[str]], Dict[str, List[str]], Dict[str, str]]:
        cfg = self._project_config or project_config
        key = (
            os.path.abspath(project_root),
            id(repo_index),
            tuple(s.strip().lower() for s in cfg.backend_slicing.xml_vendor_suffixes if s and s.strip()),
        )
        with self._lock:
            if (cached := self._catalog_cache.get(key)) is not None:
                return cached
            by_name: Dict[str, List[str]] = {}
            by_ns: Dict[str, List[str]] = {}
            by_stem: Dict[str, List[str]] = {}
            entity_idx: Dict[str, str] = {}
            for item in repo_index.all_files(exts=(".xml", ".java", ".kt")):
                fl, full = item.name_lower, item.abs_path
                if fl.endswith(".xml"):
                    by_name.setdefault(os.path.basename(fl), []).append(full)
                    if stem := self._normalize_mapper_stem(os.path.basename(fl), vendor_re):
                        by_stem.setdefault(stem, []).append(full)
                    if nm := self._NS_RE.search((repo_index.read_text(full) or "")[:1024]):
                        fqn = nm.group(1).strip()
                        simple = fqn.split(".")[-1]
                        by_ns.setdefault(fqn.lower(), []).append(full)
                        by_ns.setdefault(simple.lower(), []).append(full)
                        if ns_stem := self._normalize_mapper_stem(simple, vendor_re):
                            by_stem.setdefault(ns_stem, []).append(full)
                elif any(k in item.rel_path.lower() for k in ("entity", "model", "domain", "po", "bean")) or re.search(
                    r"(?:entity|po|do|model|domain)\.(?:java|kt)$", fl
                ):
                    if self._TBL_ANN_RE.search((repo_index.read_text(full) or "")[:1024]):
                        entity_idx[os.path.splitext(os.path.basename(fl))[0].lower()] = full
            catalog = (by_name, by_ns, by_stem, entity_idx)
            self._catalog_cache[key] = catalog
            return catalog

    def _append_related_xml_and_entities(
        self, bslice: BackendSlice, project_root: str, repo_index: RepoIndex,
        project_config: ProjectConfig, controller_file: str, vendor_re: re.Pattern[str],
    ) -> None:
        by_name, by_ns, by_stem, entity_idx = self._ensure_xml_catalog(project_root, repo_index, project_config, vendor_re)
        keys, seen_k = [], set()

        def _add_k(k: str) -> None:
            kl = (k or "").strip()
            if kl and len(kl) >= 3 and kl.lower() not in seen_k:
                seen_k.add(kl.lower())
                keys.append(kl)

        for item in list(bslice.call_tree):
            if item.kind in ("class", "interface") and item.name:
                _add_k(item.name)
            if item.file_path:
                fstem = os.path.splitext(os.path.basename(item.file_path))[0]
                _add_k(fstem)
                if m := re.match(r"^([A-Z][A-Za-z0-9]+?)(?:Controller|AppService|QueryService|TxService|ServiceImpl|Service|Mapper|Dao|Repository)$", fstem):
                    _add_k(m.group(1))
                if re.search(r"(?:Mapper|Dao|Repository|ServiceImpl|Service)\.(?:java|kt)$", item.file_path, re.I):
                    for gm in self._GENERIC_ENTITY_RE.finditer(_read_snippet(repo_index, item.file_path, 1, 30)):
                        _add_k(gm.group(1) or gm.group(2) or "")
            if item.code_snippet:
                for gm in self._GENERIC_ENTITY_RE.finditer(item.code_snippet):
                    _add_k(gm.group(1) or gm.group(2) or "")
                for sm in re.finditer(r"['\"]([A-Za-z_]\w+)\.[A-Za-z_]\w+['\"]", item.code_snippet):
                    _add_k(sm.group(1))
        if controller_file:
            if m := re.match(r"^([A-Z][A-Za-z0-9]+?)Controller$", os.path.splitext(os.path.basename(controller_file))[0]):
                _add_k(m.group(1))

        seen_ids = {n.node_id for n in bslice.call_tree}
        added = 0
        for key in keys:
            if added >= 4:
                break
            pl = key.lower()
            ns_stem = self._normalize_mapper_stem(pl, vendor_re)
            cands = [*by_name.get(f"{pl}.xml", []), *by_name.get(f"{pl}mapper.xml", []), *by_name.get(f"{pl}dao.xml", []), *by_ns.get(pl, [])]
            if ns_stem and len(ns_stem) >= 4:
                cands.extend(by_stem.get(ns_stem, []))
            for full in dict.fromkeys(cands):
                if added >= 4:
                    break
                rel = os.path.relpath(full, project_root).replace("\\", "/")
                nid = f"xml:{rel}"
                if nid in seen_ids:
                    continue
                seen_ids.add(nid)
                raw_txt = repo_index.read_text(full) or ""
                if not raw_txt.strip():
                    continue
                bslice.call_tree.append(CallTreeNode(
                    node_id=nid, kind="sql_mapper", name=os.path.basename(full), file_path=rel,
                    start_line=1, end_line=max(1, len(raw_txt.splitlines())), depth=3, code_snippet=raw_txt,
                ))
                added += 1

        for key in keys:
            kl = key.lower()
            ent_p = entity_idx.get(kl) or entity_idx.get(f"{kl}entity") or entity_idx.get(f"{kl}po") or entity_idx.get(f"{kl}do")
            if ent_p:
                rel = os.path.relpath(ent_p, project_root).replace("\\", "/")
                nid = f"entity:{rel}"
                if nid not in seen_ids:
                    seen_ids.add(nid)
                    bslice.call_tree.append(CallTreeNode(
                        node_id=nid, kind="class", name=os.path.splitext(os.path.basename(ent_p))[0],
                        file_path=rel, start_line=1, end_line=80, depth=3, code_snippet=_read_snippet(repo_index, rel, 1, 80),
                    ))

    @staticmethod
    def _extract_table_schemas(bslice: BackendSlice) -> None:
        tables: Dict[str, Dict[str, Any]] = {
            tb.table_name.lower(): tb.model_dump() for tb in bslice.table_schemas if tb.table_name
        }

        def _ensure(tname: str, anchor: str, entity: str = "") -> Dict[str, Any]:
            k = tname.lower()
            if k not in tables:
                tables[k] = {"table_name": tname, "entity_name": entity, "primary_key": "", "key_columns": [], "constraints": "", "source_anchor": anchor}
            elif entity and not tables[k]["entity_name"]:
                tables[k]["entity_name"] = entity
            return tables[k]

        for item in bslice.call_tree:
            code = item.code_snippet or ""
            if not code:
                continue
            if item.file_path.endswith(".xml") or item.kind == "sql_mapper":
                clean = re.sub(r"<!--[\s\S]*?-->", "", code)
                rm = re.search(r'<resultMap[^>]+type\s*=\s*[\'"]([^\'"]+)[\'"]', clean)
                ent = rm.group(1).split(".")[-1] if rm else ""
                sql_only = re.sub(r"<[^>]+>", " ", clean)
                found: List[str] = []
                for tm in re.finditer(r'\b(?:FROM|INTO|UPDATE)\s+[`"\']?(?:[A-Za-z_]\w*[`"\']?\.[`"\']?)?([A-Za-z_]\w*)[`"\']?', sql_only, re.I):
                    t = tm.group(1)
                    if t.upper() not in ("SELECT", "SET", "WHERE", "VALUES", "DUAL", "ID", "AND", "OR") and t.lower() not in {x.lower() for x in found}:
                        found.append(t)
                id_m = re.search(r'<id\b[^>]*column\s*=\s*[\'"]([^\'"]+)[\'"]', clean)
                pk_col = id_m.group(1) if id_m else ""
                cols: List[str] = []
                for gm in re.finditer(r"<(?:id|result)\b([^>]+)>", clean):
                    cm = re.search(r'\bcolumn\s*=\s*[\'"]([^\'"]+)[\'"]', gm.group(1))
                    pm = re.search(r'\bproperty\s*=\s*[\'"]([^\'"]+)[\'"]', gm.group(1))
                    if cm and pm:
                        es = f"{cm.group(1)}({pm.group(1)})" if cm.group(1) != pm.group(1) else cm.group(1)
                        if es not in cols:
                            cols.append(es)
                for t in found[:5]:
                    tb = _ensure(t, item.file_path, ent)
                    tb["primary_key"] = tb["primary_key"] or pk_col
                    for c in cols[:20]:
                        if c not in tb["key_columns"]:
                            tb["key_columns"].append(c)
            elif item.file_path.endswith((".java", ".kt")):
                if am := re.search(r"@(?:Table|TableName)\s*\(([^)]*)\)", code):
                    args_str = am.group(1)
                    nm = re.search(r'\b(?:name|value)\s*=\s*[\'"]([^\'"]+)[\'"]', args_str) or re.match(r'\s*[\'"]([^\'"]+)[\'"]', args_str)
                    if nm:
                        _ensure(nm.group(1), item.file_path, item.name)
        bslice.table_schemas = [TableSchemaEntity.model_validate(v) for v in tables.values()]

    def enrich_slice(
        self, bslice: BackendSlice, *, project_root: str, repo_index: RepoIndex,
        project_config: ProjectConfig, controller_file: str = "",
    ) -> None:
        vendor_re = self._vendor_suffix_re(project_config)
        self._append_related_xml_and_entities(bslice, project_root, repo_index, project_config, controller_file, vendor_re)
        self._extract_table_schemas(bslice)
