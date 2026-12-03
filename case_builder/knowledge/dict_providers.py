import json
import logging
import os
import re
from typing import Dict, List, Optional

from ..repo_index import RepoIndex
from . import sql_mapping
from .base import DictCatalog, DictDefinition, DictItem, IDictProvider, MenuNode, RoleBinding, RuntimeConfigSpec, WorkflowSpec

logger = logging.getLogger(__name__)


class StaticRepoDictProvider(IDictProvider):
    def __init__(self, repo_index: Optional[RepoIndex] = None):
        self._repo_index = repo_index

    def load(self, project_root: str) -> DictCatalog:
        catalog = DictCatalog()
        if not project_root or not os.path.isdir(project_root):
            return catalog
        idx = self._repo_index or RepoIndex(project_root)
        has_sql = False
        for item in idx.all_files():
            low = item.name_lower
            if low.endswith(".sql"):
                has_sql = True
            elif low.endswith((".java", ".kt")) and ("enum" in low or "dict" in low):
                self._scan_jvm_enum_file(idx.read_text(item.abs_path) or "", catalog)
            elif low.endswith((".js", ".ts")) and any(k in low for k in ("dict", "enum", "constant")):
                self._scan_js_dict_file(idx.read_text(item.abs_path) or "", catalog)
        if has_sql:
            catalog.merge_from(sql_mapping.extract_standard_sql_menus_and_roles(project_root, repo_index=idx))
        catalog.dictionaries = {k: v for k, v in catalog.dictionaries.items() if v.items}
        return catalog

    @staticmethod
    def _scan_jvm_enum_file(content: str, catalog: DictCatalog) -> None:
        if not (em := re.search(r"\benum\s+([A-Za-z_]\w*)\s*\{([\s\S]*?);", content)):
            return
        items = [DictItem(value=cm.group(2).strip(), label=cm.group(3).strip()) for cm in re.finditer(r'\b([A-Z][A-Z0-9_]*)\s*\(\s*["\']?([^"\',)\s]+)["\']?\s*,\s*["\']([^"\']+)["\']', em.group(2))]
        if items:
            snake = re.sub(r"(?<!^)(?=[A-Z])", "_", re.sub(r"(?:Enum|Dict)$", "", em.group(1))).upper()
            if snake and snake not in catalog.dictionaries:
                catalog.dictionaries[snake] = DictDefinition(dict_code=snake, dict_name=em.group(1), items=items, source="REPO_STATIC")

    @staticmethod
    def _scan_js_dict_file(content: str, catalog: DictCatalog) -> None:
        for m in re.finditer(r"(?:export\s+)?(?:const|let|var)\s+([A-Z][A-Z0-9_]{2,})\s*=\s*\[([\s\S]*?)\]", content, re.M):
            items = []
            for om in re.finditer(r"\{([^{}]+)\}", m.group(2)):
                vm = re.search(r"\bvalue\s*:\s*['\"`]([^'\"`]+)['\"`]", om.group(1))
                lm = re.search(r"\b(?:label|text|name)\s*:\s*['\"`]([^'\"`]+)['\"`]", om.group(1))
                if vm and lm:
                    items.append(DictItem(value=vm.group(1).strip(), label=lm.group(1).strip()))
            if items and m.group(1) not in catalog.dictionaries:
                catalog.dictionaries[m.group(1)] = DictDefinition(dict_code=m.group(1), items=items, source="REPO_STATIC")


class SnapshotDictProvider(IDictProvider):
    def __init__(self, dict_file: Optional[str] = None, context_file: Optional[str] = None):
        self.dict_file, self.context_file = dict_file, context_file

    def load(self, project_root: str) -> DictCatalog:
        catalog = DictCatalog()
        for raw, is_ctx in ((self.dict_file, False), (self.context_file, True)):
            if raw:
                self._load_json_path(raw, project_root, catalog, is_ctx)
        return catalog

    def _load_json_path(self, raw_path: str, project_root: str, catalog: DictCatalog, is_context: bool) -> None:
        path = raw_path if os.path.isabs(raw_path) else os.path.join(project_root, raw_path)
        if not os.path.isfile(path):
            logger.warning("[DictProvider] 指定的快照文件不存在，已跳过: %s", path)
            return
        try:
            data = json.load(open(path, "r", encoding="utf-8"))
        except Exception as e:
            logger.warning("[DictProvider] 解析快照文件失败 (%s): %s", path, e)
            return
        if isinstance(data, dict) and (is_context or isinstance(data.get("dictionaries"), (dict, list))):
            if data.get("dictionaries") is not None:
                self._ingest_dicts(data["dictionaries"], catalog)
            for cfg in data.get("runtime_configs") or []:
                if isinstance(cfg, dict) and cfg.get("key"):
                    catalog.runtime_configs.append(RuntimeConfigSpec.model_validate(cfg))
            if data.get("menus"):
                self._ingest_menus(data["menus"], catalog)
            if data.get("roles"):
                self._ingest_roles(data["roles"], catalog)
            if data.get("workflows"):
                self._ingest_workflows(data["workflows"], catalog)
        else:
            self._ingest_dicts(data, catalog)

    def _ingest_menus(self, payload, catalog: DictCatalog, parent_id: str = "") -> None:
        if not isinstance(payload, list):
            return
        for idx, it in enumerate(payload, 1):
            if not isinstance(it, dict) or not (title := str(it.get("menu_name") or it.get("title") or it.get("name") or "").strip()):
                continue
            mid = str(it.get("menu_id") or it.get("id") or f"ctx_{parent_id}_{idx}").strip()
            pid = str(it.get("parent_id") if it.get("parent_id") is not None else parent_id).strip()
            ord_v = int(it.get("order", idx)) if str(it.get("order", "")).isdigit() else idx
            catalog.menus.append(MenuNode(
                menu_id=mid, parent_id=pid, menu_name=title, menu_code=str(it.get("menu_code") or it.get("code") or "").strip(),
                url=str(it.get("url") or it.get("path") or "").strip(), order=ord_v, visible=bool(it.get("visible", True)), source="CONTEXT_SNAPSHOT",
            ))
            if isinstance(it.get("children"), list) and it["children"]:
                self._ingest_menus(it["children"], catalog, parent_id=mid)

    @staticmethod
    def _ingest_roles(payload, catalog: DictCatalog) -> None:
        if isinstance(payload, dict):
            r2m: Dict[str, List[str]] = {}
            for tgt, rlist in payload.items():
                for rn in ([rlist] if isinstance(rlist, str) else (rlist if isinstance(rlist, list) else [])):
                    if s := str(rn).strip():
                        r2m.setdefault(s, []).append(str(tgt).strip())
            for rname, menus in r2m.items():
                catalog.roles.append(RoleBinding(role_name=rname, target_menus=list(dict.fromkeys(menus)), source="CONTEXT_SNAPSHOT"))
        elif isinstance(payload, list):
            for it in payload:
                if isinstance(it, dict) and (rn := str(it.get("role_name") or it.get("name") or "").strip()):
                    catalog.roles.append(RoleBinding(
                        role_name=rn, role_code=str(it.get("role_code") or it.get("code") or "").strip(),
                        target_menus=[str(x).strip() for x in (it.get("target_menus") or it.get("menus") or []) if str(x).strip()],
                        permissions=[str(x).strip() for x in (it.get("permissions") or []) if str(x).strip()], source="CONTEXT_SNAPSHOT",
                    ))

    @staticmethod
    def _ingest_workflows(payload, catalog: DictCatalog) -> None:
        items = ([{**e, "workflow_code": e.get("workflow_code", str(c).strip())} for c, e in payload.items() if isinstance(e, dict)]
                 if isinstance(payload, dict) else ([x for x in payload if isinstance(x, dict)] if isinstance(payload, list) else []))
        for it in items:
            if wcode := str(it.get("workflow_code") or it.get("code") or it.get("id") or "").strip():
                catalog.workflows.append(WorkflowSpec(
                    workflow_code=wcode, workflow_name=str(it.get("workflow_name") or it.get("name") or it.get("title") or "").strip(),
                    trigger_menus=[str(x).strip() for x in (it.get("trigger_menus") or it.get("menus") or it.get("routes") or []) if str(x).strip()],
                    nodes=[str(x).strip() for x in (it.get("nodes") or it.get("steps") or []) if str(x).strip()],
                    transitions=[str(x).strip() for x in (it.get("transitions") or it.get("rules") or []) if str(x).strip()],
                    description=str(it.get("description") or it.get("desc") or "").strip(), source="CONTEXT_SNAPSHOT",
                ))

    def _ingest_dicts(self, payload, catalog: DictCatalog) -> None:
        if isinstance(payload, dict):
            for code, entry in payload.items():
                if not (dc := str(code).strip()):
                    continue
                if isinstance(entry, dict) and "items" in entry:
                    catalog.dictionaries[dc] = DictDefinition(dict_code=dc, dict_name=str(entry.get("dict_name") or entry.get("name") or ""), items=self._parse_items(entry.get("items") or []), source="DICT_SNAPSHOT")
                elif isinstance(entry, list):
                    catalog.dictionaries[dc] = DictDefinition(dict_code=dc, items=self._parse_items(entry), source="DICT_SNAPSHOT")
                elif isinstance(entry, dict):
                    catalog.dictionaries[dc] = DictDefinition(dict_code=dc, items=[DictItem(value=str(k), label=str(v)) for k, v in entry.items()], source="DICT_SNAPSHOT")
        elif isinstance(payload, list):
            grouped: Dict[str, DictDefinition] = {}
            for r in payload:
                if not isinstance(r, dict) or not (dc := str(r.get("dict_code") or r.get("dictCode") or r.get("dict_type") or r.get("dicCode") or "").strip()):
                    continue
                dn = str(r.get("dict_name") or r.get("dictName") or "").strip()
                val = str(next((r[k] for k in ("value", "item_value", "itemValue", "dict_value") if r.get(k) is not None), "")).strip()
                lbl = str(r.get("label") or r.get("item_name") or r.get("itemName") or r.get("dict_label") or val).strip()
                if not val:
                    continue
                defn = grouped.setdefault(dc, DictDefinition(dict_code=dc, dict_name=dn, items=[], source="DICT_SNAPSHOT"))
                if dn and not defn.dict_name:
                    defn.dict_name = dn
                defn.items.append(DictItem(value=val, label=lbl))
            catalog.dictionaries.update(grouped)

    @staticmethod
    def _parse_items(raw_items: list) -> List[DictItem]:
        items: List[DictItem] = []
        for it in raw_items:
            if isinstance(it, dict):
                val = str(next((it[k] for k in ("value", "item_value", "code") if it.get(k) is not None), "")).strip()
                lbl = str(it.get("label") or it.get("item_name") or it.get("name") or it.get("text") or val).strip()
                if val or lbl:
                    items.append(DictItem(value=val or lbl, label=lbl or val))
            elif isinstance(it, str) and it.strip():
                items.append(DictItem(value=it.strip(), label=it.strip()))
        return items


class CompositeDictProvider(IDictProvider):
    def __init__(self, providers: List[IDictProvider]):
        self.providers = providers

    def load(self, project_root: str) -> DictCatalog:
        catalog = DictCatalog()
        for p in self.providers:
            catalog.merge_from(p.load(project_root))
        return catalog
