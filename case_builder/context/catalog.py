"""Lightweight prior metadata catalog (static repo enums/constants + optional JSON snapshots)."""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Dict, List, Optional, Sequence
from pydantic import BaseModel, Field

from ..workspace.repo_index import RepoIndex

logger = logging.getLogger(__name__)


class DictItem(BaseModel):
    value: str
    label: str


class DictDefinition(BaseModel):
    dict_code: str
    dict_name: str = ""
    items: List[DictItem] = Field(default_factory=list)
    source: str = "REPO_STATIC"

    def source_tag(self) -> str:
        return {
            "REPO_STATIC": "仓库枚举",
            "DICT_SNAPSHOT": "字典快照",
            "CONTEXT_SNAPSHOT": "先验快照",
        }.get(self.source, self.source or "外部字典")


class RuntimeConfigSpec(BaseModel):
    key: str
    description: str = ""
    default_or_value: str = ""
    source: str = "CONTEXT_SNAPSHOT"


class MenuNode(BaseModel):
    menu_id: str
    parent_id: str = ""
    menu_name: str
    menu_code: str = ""
    url: str = ""
    order: int = 0
    visible: bool = True
    source: str = "CONTEXT_SNAPSHOT"


class RoleBinding(BaseModel):
    role_name: str
    role_code: str = ""
    target_menus: List[str] = Field(default_factory=list)
    permissions: List[str] = Field(default_factory=list)
    source: str = "CONTEXT_SNAPSHOT"


class DictCatalog(BaseModel):
    """Unified runtime metadata catalog for dictionaries, menus, roles, and runtime configs."""

    dictionaries: Dict[str, DictDefinition] = Field(default_factory=dict)
    runtime_configs: List[RuntimeConfigSpec] = Field(default_factory=list)
    menus: List[MenuNode] = Field(default_factory=list)
    roles: List[RoleBinding] = Field(default_factory=list)
    unresolved_codes: Dict[str, List[str]] = Field(default_factory=dict)

    @staticmethod
    def anchor_slug(dict_code: str) -> str:
        return re.sub(r"[^a-zA-Z0-9_-]+", "-", (dict_code or "").strip().lower()).strip("-") or "dict"

    def get(self, dict_code: str) -> Optional[DictDefinition]:
        if not (code := (dict_code or "").strip()):
            return None
        if code in self.dictionaries:
            return self.dictionaries[code]
        cu = code.upper()
        return next((v for k, v in self.dictionaries.items() if k.upper() == cu), None)

    def merge_from(self, other: "DictCatalog") -> None:
        for code, defn in other.dictionaries.items():
            ek = next((k for k in self.dictionaries if k.upper() == code.upper()), None)
            if ek and not defn.dict_name:
                defn = defn.model_copy(update={"dict_name": self.dictionaries[ek].dict_name})
            self.dictionaries[ek or code] = defn
        cfg_idx = {c.key: i for i, c in enumerate(self.runtime_configs)}
        for cfg in other.runtime_configs:
            if cfg.key in cfg_idx:
                self.runtime_configs[cfg_idx[cfg.key]] = cfg
            else:
                cfg_idx[cfg.key] = len(self.runtime_configs)
                self.runtime_configs.append(cfg)
        m_idx = {(m.menu_id or f"{m.parent_id}:{m.menu_name}:{m.url}"): i for i, m in enumerate(self.menus)}
        for m in other.menus:
            mk = m.menu_id or f"{m.parent_id}:{m.menu_name}:{m.url}"
            if mk in m_idx:
                self.menus[m_idx[mk]] = m
            else:
                m_idx[mk] = len(self.menus)
                self.menus.append(m)
        r_idx = {(r.role_name.strip().lower(), r.role_code.strip().lower()): i for i, r in enumerate(self.roles)}
        for r in other.roles:
            rk = (r.role_name.strip().lower(), r.role_code.strip().lower())
            if rk in r_idx:
                prev = self.roles[r_idx[rk]]
                self.roles[r_idx[rk]] = r.model_copy(update={
                    "target_menus": list(dict.fromkeys(prev.target_menus + r.target_menus)),
                    "permissions": list(dict.fromkeys(prev.permissions + r.permissions)),
                })
            else:
                r_idx[rk] = len(self.roles)
                self.roles.append(r)

    def match_menu_node(self, route_path: str, menu_code: str = "", entry_title: str = "") -> Optional[MenuNode]:
        if not self.menus:
            return None
        rp = "/" + (route_path or "").strip().strip("/").lower()
        mc = (menu_code or "").strip().lower()
        et = (entry_title or "").strip().lower()
        for m in self.menus:
            if mc and m.menu_code and m.menu_code.strip().lower() == mc:
                return m
        for m in self.menus:
            mu = "/" + (m.url or "").strip().strip("/").lower()
            if rp != "/" and mu == rp:
                return m
        for m in self.menus:
            if et and m.menu_name.strip().lower() == et:
                return m
        return None

    def resolve_menu_breadcrumb(self, route_path: str, menu_code: str = "", entry_title: str = "") -> str:
        node = self.match_menu_node(route_path, menu_code=menu_code, entry_title=entry_title)
        if node is None:
            return ""
        by_id = {m.menu_id: m for m in self.menus if m.menu_id}
        parts = [node.menu_name]
        cur = node
        seen = {node.menu_id}
        while cur.parent_id and cur.parent_id in by_id and cur.parent_id not in seen:
            cur = by_id[cur.parent_id]
            seen.add(cur.menu_id)
            parts.append(cur.menu_name)
        return " > ".join(reversed(parts))

    def resolve_roles_for_entry(self, route_path: str, menu_code: str = "", menu_name: str = "") -> List[str]:
        if not self.roles:
            return []
        targets = {x.strip().lower() for x in (route_path, menu_code, menu_name) if x and x.strip()}
        matched: List[str] = []
        for r in self.roles:
            tset = {t.strip().lower() for t in r.target_menus}
            if "*" in tset or (targets and (tset & targets)):
                if r.role_name not in matched:
                    matched.append(r.role_name)
        return matched

    def format_roles_for_prompt(self, route_path: str, menu_code: str = "", menu_name: str = "") -> str:
        roles = self.resolve_roles_for_entry(route_path, menu_code=menu_code, menu_name=menu_name)
        if not roles:
            return ""
        return f"- 已实证绑定角色: {', '.join(roles)}（actors 请优先引用上述实证角色）"

    def format_inline_hint(self, dict_code: str) -> str:
        code = (dict_code or "").strip()
        if not code:
            return ""
        defn = self.get(code)
        if defn and defn.items:
            if len(defn.items) <= 8:
                vals = "、".join(f"{it.value}={it.label}" for it in defn.items)
                return f"[字典 `{defn.dict_code}`: {vals}]"
            slug = self.anchor_slug(defn.dict_code)
            return f"[字典 `{defn.dict_code}` 共 {len(defn.items)} 项，详见 [全局数据字典](../DATA_DICTIONARY.md#{slug})]"
        return f"[待补录字典: {code}]"

    def format_for_prompt(self, dict_codes: Sequence[str]) -> str:
        lines: List[str] = []
        for code in dict_codes:
            defn = self.get(code)
            if defn and defn.items:
                tag = defn.source_tag()
                if len(defn.items) <= 8:
                    vals = "、".join(f"{it.value}={it.label}" for it in defn.items)
                    lines.append(f"- `{defn.dict_code}` ({defn.dict_name or '字典'}, 来源={tag}): {vals}")
                else:
                    head = "、".join(f"{it.value}={it.label}" for it in defn.items[:5])
                    lines.append(f"- `{defn.dict_code}` ({defn.dict_name or '字典'}, 共{len(defn.items)}项, 来源={tag}): {head} 等")
            else:
                lines.append(f"- `{code}`: [未解析，严禁臆造枚举值]")
        return "\n".join(lines)


def _scan_static_repo_dicts(project_root: str, repo_index: Optional[RepoIndex] = None) -> DictCatalog:
    catalog = DictCatalog()
    if not project_root or not os.path.isdir(project_root):
        return catalog
    idx = repo_index or RepoIndex(project_root)
    for item in idx.all_files(exts=(".java", ".kt", ".js", ".ts")):
        low = item.name_lower
        if low.endswith((".java", ".kt")) and ("enum" in low or "dict" in low):
            txt = idx.read_text(item.abs_path) or ""
            if em := re.search(r"\benum\s+([A-Za-z_]\w*)\s*\{([\s\S]*?);", txt):
                items = [
                    DictItem(value=cm.group(2).strip(), label=cm.group(3).strip())
                    for cm in re.finditer(r'\b([A-Z][A-Z0-9_]*)\s*\(\s*["\']?([^"\',)\s]+)["\']?\s*,\s*["\']([^"\']+)["\']', em.group(2))
                ]
                if items:
                    snake = re.sub(r"(?<!^)(?=[A-Z])", "_", re.sub(r"(?:Enum|Dict)$", "", em.group(1))).upper()
                    if snake and snake not in catalog.dictionaries:
                        catalog.dictionaries[snake] = DictDefinition(dict_code=snake, dict_name=em.group(1), items=items, source="REPO_STATIC")
        elif low.endswith((".js", ".ts")) and any(k in low for k in ("dict", "enum", "constant")):
            txt = idx.read_text(item.abs_path) or ""
            for m in re.finditer(r"(?:export\s+)?(?:const|let|var)\s+([A-Z][A-Z0-9_]{2,})\s*=\s*\[([\s\S]*?)\]", txt, re.M):
                items = []
                for om in re.finditer(r"\{([^{}]+)\}", m.group(2)):
                    vm = re.search(r"\bvalue\s*:\s*['\"`]([^'\"`]+)['\"`]", om.group(1))
                    lm = re.search(r"\b(?:label|text|name)\s*:\s*['\"`]([^'\"`]+)['\"`]", om.group(1))
                    if vm and lm:
                        items.append(DictItem(value=vm.group(1).strip(), label=lm.group(1).strip()))
                if items and m.group(1) not in catalog.dictionaries:
                    catalog.dictionaries[m.group(1)] = DictDefinition(dict_code=m.group(1), items=items, source="REPO_STATIC")
    return catalog


def _parse_snapshot_items(raw_items: list) -> List[DictItem]:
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


def _ingest_snapshot_dicts(payload, catalog: DictCatalog) -> None:
    if isinstance(payload, dict):
        for code, entry in payload.items():
            if not (dc := str(code).strip()):
                continue
            if isinstance(entry, dict) and "items" in entry:
                catalog.dictionaries[dc] = DictDefinition(
                    dict_code=dc, dict_name=str(entry.get("dict_name") or entry.get("name") or ""),
                    items=_parse_snapshot_items(entry.get("items") or []), source="DICT_SNAPSHOT",
                )
            elif isinstance(entry, list):
                catalog.dictionaries[dc] = DictDefinition(dict_code=dc, items=_parse_snapshot_items(entry), source="DICT_SNAPSHOT")
            elif isinstance(entry, dict):
                catalog.dictionaries[dc] = DictDefinition(
                    dict_code=dc, items=[DictItem(value=str(k), label=str(v)) for k, v in entry.items()], source="DICT_SNAPSHOT"
                )
    elif isinstance(payload, list):
        grouped: Dict[str, DictDefinition] = {}
        for r in payload:
            if not isinstance(r, dict) or not (dc := str(r.get("dict_code") or r.get("dictCode") or r.get("dict_type") or r.get("dicCode") or "").strip()):
                continue
            val = str(next((r[k] for k in ("value", "item_value", "itemValue", "dict_value") if r.get(k) is not None), "")).strip()
            lbl = str(r.get("label") or r.get("item_name") or r.get("itemName") or r.get("dict_label") or val).strip()
            if not val:
                continue
            defn = grouped.setdefault(dc, DictDefinition(dict_code=dc, dict_name=str(r.get("dict_name") or r.get("dictName") or "").strip(), items=[], source="DICT_SNAPSHOT"))
            defn.items.append(DictItem(value=val, label=lbl))
        catalog.dictionaries.update(grouped)


def _ingest_snapshot_menus(payload, catalog: DictCatalog, parent_id: str = "") -> None:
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
            url=str(it.get("url") or it.get("path") or "").strip(), order=ord_v, visible=bool(it.get("visible", True)),
        ))
        if isinstance(it.get("children"), list) and it["children"]:
            _ingest_snapshot_menus(it["children"], catalog, parent_id=mid)


def _load_snapshot(raw_path: str, project_root: str, catalog: DictCatalog, is_context: bool) -> None:
    path = raw_path if os.path.isabs(raw_path) else os.path.join(project_root, raw_path)
    if not os.path.isfile(path):
        logger.warning("[Catalog] 快照文件不存在，已跳过: %s", path)
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        logger.warning("[Catalog] 解析快照失败 (%s): %s", path, exc)
        return
    if isinstance(data, dict) and (is_context or isinstance(data.get("dictionaries"), (dict, list))):
        if data.get("dictionaries") is not None:
            _ingest_snapshot_dicts(data["dictionaries"], catalog)
        for cfg in data.get("runtime_configs") or []:
            if isinstance(cfg, dict) and cfg.get("key"):
                catalog.runtime_configs.append(RuntimeConfigSpec.model_validate(cfg))
        if data.get("menus"):
            _ingest_snapshot_menus(data["menus"], catalog)
        if isinstance(data.get("roles"), list):
            for it in data["roles"]:
                if isinstance(it, dict) and (rn := str(it.get("role_name") or it.get("name") or "").strip()):
                    catalog.roles.append(RoleBinding(
                        role_name=rn, role_code=str(it.get("role_code") or it.get("code") or "").strip(),
                        target_menus=[str(x).strip() for x in (it.get("target_menus") or it.get("menus") or []) if str(x).strip()],
                        permissions=[str(x).strip() for x in (it.get("permissions") or []) if str(x).strip()],
                    ))
    else:
        _ingest_snapshot_dicts(data, catalog)


def load_catalog(
    project_root: str,
    *,
    dict_file: Optional[str] = None,
    context_file: Optional[str] = None,
    repo_index: Optional[RepoIndex] = None,
) -> DictCatalog:
    catalog = _scan_static_repo_dicts(project_root, repo_index=repo_index)
    if dict_file:
        _load_snapshot(dict_file, project_root, catalog, is_context=False)
    if context_file:
        _load_snapshot(context_file, project_root, catalog, is_context=True)
    return catalog
