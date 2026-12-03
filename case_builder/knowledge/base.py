import re
from abc import ABC, abstractmethod
from typing import Dict, List, Optional
from pydantic import BaseModel, Field


class DictItem(BaseModel):
    value: str
    label: str


class DictDefinition(BaseModel):
    dict_code: str
    dict_name: str = ""
    items: List[DictItem] = Field(default_factory=list)
    source: str = "UNKNOWN"

    def source_tag(self) -> str:
        return {"CODE_LITERAL": "源码字面量", "REPO_STATIC": "仓库枚举", "DICT_SNAPSHOT": "字典快照", "VERIFIED_SQL": "SQL 字典映射已核验"}.get(self.source, self.source or "外部字典")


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
    source: str = "REPO_STATIC"


class RoleBinding(BaseModel):
    role_name: str
    role_code: str = ""
    target_menus: List[str] = Field(default_factory=list)
    permissions: List[str] = Field(default_factory=list)
    source: str = "REPO_STATIC"


class WorkflowSpec(BaseModel):
    workflow_code: str
    workflow_name: str = ""
    trigger_menus: List[str] = Field(default_factory=list)
    nodes: List[str] = Field(default_factory=list)
    transitions: List[str] = Field(default_factory=list)
    description: str = ""
    source: str = "CONTEXT_SNAPSHOT"


class DictCatalog(BaseModel):
    dictionaries: Dict[str, DictDefinition] = Field(default_factory=dict)
    runtime_configs: List[RuntimeConfigSpec] = Field(default_factory=list)
    menus: List[MenuNode] = Field(default_factory=list)
    roles: List[RoleBinding] = Field(default_factory=list)
    workflows: List[WorkflowSpec] = Field(default_factory=list)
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

        w_idx = {w.workflow_code.strip().lower(): i for i, w in enumerate(self.workflows) if w.workflow_code.strip()}
        for w in other.workflows:
            if not (wk := w.workflow_code.strip().lower()):
                continue
            if wk in w_idx:
                prev = self.workflows[w_idx[wk]]
                self.workflows[w_idx[wk]] = w.model_copy(update={
                    "workflow_name": w.workflow_name or prev.workflow_name,
                    "trigger_menus": list(dict.fromkeys(prev.trigger_menus + w.trigger_menus)),
                    "nodes": list(dict.fromkeys(prev.nodes + w.nodes)),
                    "transitions": list(dict.fromkeys(prev.transitions + w.transitions)),
                    "description": w.description or prev.description,
                })
            else:
                w_idx[wk] = len(self.workflows)
                self.workflows.append(w)

    @staticmethod
    def _norm_route(path: str) -> str:
        return (path or "").strip().strip("/").lower()

    def match_menu_node(self, route_path: str, menu_code: str = "", entry_title: str = "") -> Optional[MenuNode]:
        if not self.menus:
            return None
        nr, cl = self._norm_route(route_path), (menu_code or "").strip().lower()
        tail = nr.split("/")[-1] if nr else ""
        leaf = (entry_title or "").split("->")[-1].strip().lower()
        if nr:
            for m in self.menus:
                mu = self._norm_route(m.url)
                if mu and mu != "#" and (mu == nr or nr.endswith("/" + mu) or mu.endswith("/" + nr)):
                    return m
        by_code = [m for m in self.menus if (mc := (m.menu_code or "").strip().lower()) and (mc == cl or (tail and mc == tail))]
        if by_code:
            by_code.sort(key=lambda x: (0 if x.visible else 1, x.order))
            return by_code[0]
        return next((m for m in self.menus if leaf and (m.menu_name or "").strip().lower() == leaf), None)

    def resolve_menu_breadcrumb(self, route_path: str, menu_code: str = "", entry_title: str = "") -> str:
        node = self.match_menu_node(route_path, menu_code=menu_code, entry_title=entry_title)
        if not node:
            return ""
        by_id = {m.menu_id: m for m in self.menus if m.menu_id}
        chain, cur, seen = [], node, set()
        while cur and cur.menu_id not in seen:
            seen.add(cur.menu_id)
            if (nm := (cur.menu_name or "").strip()) and (not chain or chain[-1] != nm):
                chain.append(nm)
            pid = (cur.parent_id or "").strip()
            if not pid or pid in ("0", "-1", "root", "ROOT", "NULL", "null"):
                break
            cur = by_id.get(pid)
        return " > ".join(reversed(chain))

    def build_menu_tree(self) -> List[Dict]:
        if not self.menus:
            return []
        by_id = {m.menu_id: m for m in self.menus if m.menu_id}
        children_map: Dict[str, List[MenuNode]] = {}
        roots: List[MenuNode] = []
        for m in self.menus:
            pid = (m.parent_id or "").strip()
            if not pid or pid in ("0", "-1", "root", "ROOT", "NULL", "null") or pid not in by_id or pid == m.menu_id:
                roots.append(m)
            else:
                children_map.setdefault(pid, []).append(m)

        def _build(node: MenuNode, vis: set) -> Dict:
            vis = vis | {node.menu_id}
            kids = sorted(children_map.get(node.menu_id, []), key=lambda x: (0 if x.visible else 1, x.order, x.menu_name))
            return {"node": node, "children": [_build(k, vis) for k in kids if k.menu_id not in vis]}

        roots.sort(key=lambda x: (0 if x.visible else 1, x.order, x.menu_name))
        return [_build(r, set()) for r in roots]

    @classmethod
    def _entry_matches_targets(cls, targets: List[str], route_path: str, menu_code: str = "", menu_name: str = "") -> bool:
        if not targets:
            return False
        nr, cl, nl = cls._norm_route(route_path), (menu_code or "").strip().lower(), (menu_name or "").strip().lower()
        tail = nr.split("/")[-1] if nr else ""
        for tgt in targets:
            if tl := cls._norm_route(tgt):
                if (nr and (tl == nr or nr.endswith("/" + tl))) or (cl and tl == cl) or (tail and tl == tail) or (nl and tl == nl):
                    return True
        return False

    def resolve_roles_for_entry(self, route_path: str, menu_code: str = "", menu_name: str = "") -> List[str]:
        return list(dict.fromkeys(r.role_name for r in self.roles if self._entry_matches_targets(r.target_menus, route_path, menu_code=menu_code, menu_name=menu_name)))

    def resolve_workflows_for_entry(self, route_path: str, menu_code: str = "", menu_name: str = "") -> List[WorkflowSpec]:
        return [w for w in self.workflows if self._entry_matches_targets(w.trigger_menus, route_path, menu_code=menu_code, menu_name=menu_name)]

    def format_workflows_for_prompt(self, route_path: str, menu_code: str = "", menu_name: str = "") -> str:
        lines = []
        for wf in self.resolve_workflows_for_entry(route_path, menu_code=menu_code, menu_name=menu_name):
            parts = [f"- **{f'{wf.workflow_name} (`{wf.workflow_code}`)' if wf.workflow_name else f'`{wf.workflow_code}`'}**"]
            if wf.nodes:
                parts.append(f"节点顺序: {' -> '.join(wf.nodes)}")
            if wf.transitions:
                parts.append(f"流转约束: {'；'.join(wf.transitions)}")
            if wf.description:
                parts.append(f"说明: {wf.description}")
            lines.append(" | ".join(parts))
        return "\n".join(lines)

    def format_roles_for_prompt(self, route_path: str, menu_code: str = "", menu_name: str = "") -> str:
        if bound := self.resolve_roles_for_entry(route_path, menu_code=menu_code, menu_name=menu_name):
            return f"- 当前功能在权限快照中已明确绑定以下角色：{', '.join(bound)}。请在用例 `actors` 中优先使用上述实证角色，不要额外虚构未出现的岗位名称。"
        dname = ""
        if node := self.match_menu_node(route_path, menu_code=menu_code, entry_title=menu_name):
            by_id = {m.menu_id: m for m in self.menus if m.menu_id}
            if node.visible or not re.fullmatch(r"[A-Za-z0-9_.-]+", (node.menu_name or "").strip()):
                dname = (node.menu_name or "").strip()
            else:
                parent = by_id.get((node.parent_id or "").strip())
                dname = ((parent.menu_name if parent else "") or node.menu_name or "").strip()
        leaf = dname or (menu_name or "").split("->")[-1].strip() or "当前功能"
        return (
            f"- 当前未提供本页面的角色-菜单绑定快照（系统 RBAC 角色由数据库权限管理动态配置）。\n"
            f"- **严禁凭空编造具体业务岗位名称**（如“业务专家”“部门领导”“普通工作人员”“审核员”等源码中未出现的称谓）。\n"
            f"- 若源码中存在显式权限/角色标识（如 `@PreAuthorize` / `v-permission`），请直接引用；公开页写 `匿名访客 / 免登录用户`；否则统一填写：`具备「{leaf}」菜单访问权限的已登录用户（具体绑定角色由系统权限管理动态配置）`。"
        )

    def assign_section_numbers(self, assets: list, base_chapter: int = 3) -> Dict[str, str]:
        mapping: Dict[str, str] = {}
        if not assets:
            return mapping
        by_norm = {self._norm_route(getattr(a, "menu_path", "")): a for a in assets if getattr(a, "menu_path", "")}
        buckets: Dict[str, list] = {}
        for a in assets:
            if (mp := getattr(a, "menu_path", "")) and (t := self._norm_route(mp).split("/")[-1]):
                buckets.setdefault(t, []).append(a)
        by_tail = {t: lst[0] for t, lst in buckets.items() if len(lst) == 1}
        assigned, top_idx = set(), 0

        def _match(node: MenuNode):
            nu, nc = self._norm_route(node.url), (node.menu_code or "").strip().lower()
            return (by_norm.get(nu) if (nu and nu != "#") else None) or (by_tail.get(nc) if nc else None)

        def _has_asset(item: Dict) -> bool:
            return _match(item["node"]) is not None or any(_has_asset(c) for c in item["children"])

        def _walk(nodes: List[Dict], prefix: str, parent_ap: str = ""):
            nonlocal top_idx
            sub_idx = 0
            for item in nodes:
                node = item["node"]
                a = _match(node)
                ap = getattr(a, "menu_path", "") if a else ""
                if not node.visible and ap and ap == parent_ap and not item["children"]:
                    continue
                if not _has_asset(item):
                    continue
                if not prefix:
                    top_idx += 1
                    sec = f"{base_chapter}.{top_idx}"
                else:
                    sub_idx += 1
                    sec = f"{prefix}.{sub_idx}"
                if a and ap and ap not in assigned:
                    assigned.add(ap)
                    mapping[ap] = sec
                    a.section_no = sec
                if item["children"]:
                    _walk(item["children"], sec, parent_ap=ap or parent_ap)

        if tree := self.build_menu_tree():
            _walk(tree, "")
        for a in assets:
            if (ap := getattr(a, "menu_path", "")) and ap not in assigned:
                top_idx += 1
                sec = f"{base_chapter}.{top_idx}"
                assigned.add(ap)
                mapping[ap] = sec
                a.section_no = sec
        return mapping

    def format_for_prompt(self, dict_codes: List[str], small_threshold: int = 8, sample_size: int = 5) -> str:
        seen, lines = set(), []
        for rc in dict_codes:
            if not (code := (rc or "").strip()) or code.upper() in seen:
                continue
            seen.add(code.upper())
            defn = self.get(code)
            if defn and defn.items:
                tag = defn.source_tag()
                np = f"（{defn.dict_name}）" if defn.dict_name else ""
                fmt = lambda its: "、".join(f"{it.label}({it.value})" if it.label and it.label != it.value else it.value for it in its)
                if len(defn.items) <= small_threshold:
                    lines.append(f"- `{code}`{np} [{tag}] 完整选项({len(defn.items)}项): {fmt(defn.items)}")
                else:
                    lines.append(f"- `{code}`{np} [{tag}] 共 {len(defn.items)} 项，代表选项: {fmt(defn.items[:sample_size])} 等（完整清单见全局数据字典）")
            else:
                lines.append(f"- `{code}` [待补录字典]: 当前仅存在字典编码，未提供具体枚举值，**严禁推测或编造示例选项**")
        return "\n".join(lines)

    def format_field_annotation(self, dict_code: str, small_threshold: int = 8, sample_size: int = 3, doc_link: str = "../DATA_DICTIONARY.md") -> str:
        if not (code := (dict_code or "").strip()):
            return ""
        defn = self.get(code)
        if defn and defn.items:
            tag = defn.source_tag()
            if len(defn.items) <= small_threshold:
                return f"[{tag}] 字典 `{code}`：{' / '.join(f'{it.label}({it.value})' if it.label and it.label != it.value else it.value for it in defn.items)}"
            samples = "、".join(it.label or it.value for it in defn.items[:sample_size])
            return f"[{tag}] 字典 `{code}`（共 {len(defn.items)} 项，如 {samples} 等，详见 [全局数据字典]({doc_link}#{self.anchor_slug(defn.dict_code)})）"
        return f"[待补录字典: `{code}`]"


class IDictProvider(ABC):
    @abstractmethod
    def load(self, project_root: str) -> DictCatalog:
        pass
