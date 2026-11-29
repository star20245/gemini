import re
from abc import ABC, abstractmethod
from typing import List, Dict, Optional
from pydantic import BaseModel, Field


class DictItem(BaseModel):
    """单个字典枚举项"""
    value: str = Field(description="字典项存储值/编码 (如 '1', '.doc')")
    label: str = Field(description="字典项业务展示名称 (如 '送审版', 'Word文档')")


class DictDefinition(BaseModel):
    """单个系统字典定义"""
    dict_code: str = Field(description="字典唯一编码")
    dict_name: str = Field(default="", description="字典中文名称")
    items: List[DictItem] = Field(default_factory=list)
    source: str = Field(default="UNKNOWN", description="来源标识: CODE_LITERAL | REPO_STATIC | DICT_SNAPSHOT")

    def source_tag(self) -> str:
        mapping = {
            "CODE_LITERAL": "源码字面量",
            "REPO_STATIC": "仓库枚举",
            "DICT_SNAPSHOT": "字典快照",
        }
        return mapping.get(self.source, self.source or "外部字典")


class RuntimeConfigSpec(BaseModel):
    """外部化部署参数或全局运行开关说明"""
    key: str = Field(description="配置项键名")
    description: str = Field(default="", description="业务含义说明")
    default_or_value: str = Field(default="", description="当前值或默认值")
    source: str = Field(default="CONTEXT_SNAPSHOT", description="配置来源")


class MenuNode(BaseModel):
    """标准系统菜单节点模型 (与底层系统/表结构解耦)"""
    menu_id: str = Field(description="菜单唯一标识")
    parent_id: str = Field(default="", description="父级菜单标识 (根节点为空或 '0')")
    menu_name: str = Field(description="菜单显示名称")
    menu_code: str = Field(default="", description="菜单编码/权限标识")
    url: str = Field(default="", description="绑定路由或页面路径")
    order: int = Field(default=0, description="同级排序号")
    visible: bool = Field(default=True, description="是否在侧边导航可见 (False 常为下挂子页/详情页)")
    source: str = Field(default="REPO_STATIC", description="来源标识: REPO_STATIC | CONTEXT_SNAPSHOT")


class RoleBinding(BaseModel):
    """标准角色与菜单/权限绑定模型"""
    role_name: str = Field(description="角色中文名称")
    role_code: str = Field(default="", description="角色编码")
    target_menus: List[str] = Field(
        default_factory=list,
        description="绑定的菜单编码、菜单名称或路由路径列表 (为空表示仅已知系统存在该角色，未绑定具体菜单)"
    )
    permissions: List[str] = Field(default_factory=list, description="关联权限码列表")
    source: str = Field(default="REPO_STATIC", description="来源标识: REPO_STATIC | CONTEXT_SNAPSHOT")


class WorkflowSpec(BaseModel):
    """标准业务流程与工作流先验契约模型"""
    workflow_code: str = Field(description="流程唯一编码或标识")
    workflow_name: str = Field(default="", description="流程名称")
    trigger_menus: List[str] = Field(
        default_factory=list,
        description="关联的触发菜单编码、菜单名称或路由路径列表 (为空表示全局通用流程)"
    )
    nodes: List[str] = Field(default_factory=list, description="有序审批/状态节点列表")
    transitions: List[str] = Field(default_factory=list, description="关键状态流转或分支约束规则")
    description: str = Field(default="", description="流程业务说明")
    source: str = Field(default="CONTEXT_SNAPSHOT", description="来源标识: REPO_STATIC | CONTEXT_SNAPSHOT")


class DictCatalog(BaseModel):
    """全局解析后的运行时元数据目录 (统一承载字典、菜单树、角色权限、工作流与运行开关)"""
    dictionaries: Dict[str, DictDefinition] = Field(default_factory=dict)
    runtime_configs: List[RuntimeConfigSpec] = Field(default_factory=list)
    menus: List[MenuNode] = Field(default_factory=list)
    roles: List[RoleBinding] = Field(default_factory=list)
    workflows: List[WorkflowSpec] = Field(default_factory=list)
    unresolved_codes: Dict[str, List[str]] = Field(
        default_factory=dict,
        description="未命中编码 -> 引用它的功能名称列表"
    )

    @staticmethod
    def anchor_slug(dict_code: str) -> str:
        """生成 Markdown 锚点 slug，兼容 GitHub/GitLab 标题跳转"""
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", (dict_code or "").strip().lower()).strip("-")
        return slug or "dict"

    def get(self, dict_code: str) -> Optional[DictDefinition]:
        if not dict_code:
            return None
        code = dict_code.strip()
        if code in self.dictionaries:
            return self.dictionaries[code]
        code_upper = code.upper()
        for k, v in self.dictionaries.items():
            if k.upper() == code_upper:
                return v
        return None

    def merge_from(self, other: "DictCatalog") -> None:
        """按后入覆盖前入的原则合并另一份字典目录"""
        for code, definition in other.dictionaries.items():
            existing_key = None
            for k in self.dictionaries:
                if k.upper() == code.upper():
                    existing_key = k
                    break
            target_key = existing_key or code
            if existing_key and not definition.dict_name:
                definition = definition.model_copy(update={"dict_name": self.dictionaries[existing_key].dict_name})
            self.dictionaries[target_key] = definition

        existing_cfg_keys = {c.key: idx for idx, c in enumerate(self.runtime_configs)}
        for cfg in other.runtime_configs:
            if cfg.key in existing_cfg_keys:
                self.runtime_configs[existing_cfg_keys[cfg.key]] = cfg
            else:
                existing_cfg_keys[cfg.key] = len(self.runtime_configs)
                self.runtime_configs.append(cfg)

        existing_menu_keys = {
            (m.menu_id or f"{m.parent_id}:{m.menu_name}:{m.url}"): idx
            for idx, m in enumerate(self.menus)
        }
        for m in other.menus:
            mkey = m.menu_id or f"{m.parent_id}:{m.menu_name}:{m.url}"
            if mkey in existing_menu_keys:
                self.menus[existing_menu_keys[mkey]] = m
            else:
                existing_menu_keys[mkey] = len(self.menus)
                self.menus.append(m)

        existing_role_keys = {
            (r.role_name.strip().lower(), r.role_code.strip().lower()): idx
            for idx, r in enumerate(self.roles)
        }
        for r in other.roles:
            rkey = (r.role_name.strip().lower(), r.role_code.strip().lower())
            if rkey in existing_role_keys:
                prev = self.roles[existing_role_keys[rkey]]
                merged_menus = list(dict.fromkeys(prev.target_menus + r.target_menus))
                merged_perms = list(dict.fromkeys(prev.permissions + r.permissions))
                self.roles[existing_role_keys[rkey]] = r.model_copy(
                    update={"target_menus": merged_menus, "permissions": merged_perms}
                )
            else:
                existing_role_keys[rkey] = len(self.roles)
                self.roles.append(r)

        existing_wf_keys = {
            w.workflow_code.strip().lower(): idx
            for idx, w in enumerate(self.workflows)
            if w.workflow_code.strip()
        }
        for w in other.workflows:
            wkey = w.workflow_code.strip().lower()
            if not wkey:
                continue
            if wkey in existing_wf_keys:
                prev = self.workflows[existing_wf_keys[wkey]]
                self.workflows[existing_wf_keys[wkey]] = w.model_copy(
                    update={
                        "workflow_name": w.workflow_name or prev.workflow_name,
                        "trigger_menus": list(dict.fromkeys(prev.trigger_menus + w.trigger_menus)),
                        "nodes": list(dict.fromkeys(prev.nodes + w.nodes)),
                        "transitions": list(dict.fromkeys(prev.transitions + w.transitions)),
                        "description": w.description or prev.description,
                    }
                )
            else:
                existing_wf_keys[wkey] = len(self.workflows)
                self.workflows.append(w)

    @staticmethod
    def _norm_route(path: str) -> str:
        return (path or "").strip().strip("/").lower()

    def match_menu_node(self, route_path: str, menu_code: str = "", entry_title: str = "") -> Optional[MenuNode]:
        """将前端路由入口匹配到标准菜单树节点 (优先精确 URL -> menu_code/末段 -> 名称匹配)"""
        if not self.menus:
            return None
        norm_r = self._norm_route(route_path)
        tail_seg = norm_r.split("/")[-1] if norm_r else ""
        code_l = (menu_code or "").strip().lower()
        leaf_title = (entry_title or "").split("->")[-1].strip().lower()

        # 1. URL 精确或后缀匹配 (忽略 '#')
        if norm_r:
            for m in self.menus:
                mu = self._norm_route(m.url)
                if mu and mu != "#" and (mu == norm_r or norm_r.endswith("/" + mu) or mu.endswith("/" + norm_r)):
                    return m

        # 2. menu_code 精确匹配 (优先 visible=True，再看全部)
        candidates_by_code = []
        for m in self.menus:
            mc = (m.menu_code or "").strip().lower()
            if mc and (mc == code_l or (tail_seg and mc == tail_seg)):
                candidates_by_code.append(m)
        if candidates_by_code:
            candidates_by_code.sort(key=lambda x: (0 if x.visible else 1, x.order))
            return candidates_by_code[0]

        # 3. 菜单名称兜底匹配
        if leaf_title:
            for m in self.menus:
                if (m.menu_name or "").strip().lower() == leaf_title:
                    return m
        return None

    def resolve_menu_breadcrumb(self, route_path: str, menu_code: str = "", entry_title: str = "") -> str:
        """向上追溯父级菜单，返回 '一级菜单 > 二级菜单 > 当前页' 面包屑；无匹配返回空串"""
        node = self.match_menu_node(route_path, menu_code=menu_code, entry_title=entry_title)
        if not node:
            return ""
        by_id = {m.menu_id: m for m in self.menus if m.menu_id}
        chain: List[str] = []
        cur: Optional[MenuNode] = node
        visited = set()
        while cur and cur.menu_id not in visited:
            visited.add(cur.menu_id)
            name = (cur.menu_name or "").strip()
            if name and (not chain or chain[-1] != name):
                chain.append(name)
            pid = (cur.parent_id or "").strip()
            if not pid or pid in ("0", "-1", "root", "ROOT", "NULL", "null"):
                break
            cur = by_id.get(pid)
        chain.reverse()
        return " > ".join(chain)

    def build_menu_tree(self) -> List[Dict]:
        """构建有序多级菜单树结构，供 README 总览与章节编排使用"""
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

        def _build(node: MenuNode, visited: set) -> Dict:
            visited = visited | {node.menu_id}
            kids = sorted(children_map.get(node.menu_id, []), key=lambda x: (0 if x.visible else 1, x.order, x.menu_name))
            return {
                "node": node,
                "children": [_build(k, visited) for k in kids if k.menu_id not in visited],
            }

        roots.sort(key=lambda x: (0 if x.visible else 1, x.order, x.menu_name))
        return [_build(r, set()) for r in roots]

    @classmethod
    def _entry_matches_targets(
        cls, targets: List[str], route_path: str, menu_code: str = "", menu_name: str = ""
    ) -> bool:
        if not targets:
            return False
        norm_r = cls._norm_route(route_path)
        tail_seg = norm_r.split("/")[-1] if norm_r else ""
        code_l = (menu_code or "").strip().lower()
        name_l = (menu_name or "").strip().lower()
        for tgt in targets:
            tl = cls._norm_route(tgt)
            if not tl:
                continue
            if (
                (norm_r and (tl == norm_r or norm_r.endswith("/" + tl)))
                or (code_l and tl == code_l)
                or (tail_seg and tl == tail_seg)
                or (name_l and tl == name_l)
            ):
                return True
        return False

    def resolve_roles_for_entry(self, route_path: str, menu_code: str = "", menu_name: str = "") -> List[str]:
        """返回与当前菜单/路由存在明确绑定关系的角色名称列表"""
        if not self.roles:
            return []
        matched: List[str] = []
        for rb in self.roles:
            if self._entry_matches_targets(rb.target_menus, route_path, menu_code=menu_code, menu_name=menu_name):
                if rb.role_name not in matched:
                    matched.append(rb.role_name)
        return matched

    def resolve_workflows_for_entry(self, route_path: str, menu_code: str = "", menu_name: str = "") -> List[WorkflowSpec]:
        """返回与当前菜单/路由存在绑定关系的流程契约列表"""
        if not self.workflows:
            return []
        return [
            wf for wf in self.workflows
            if self._entry_matches_targets(wf.trigger_menus, route_path, menu_code=menu_code, menu_name=menu_name)
        ]

    def format_workflows_for_prompt(self, route_path: str, menu_code: str = "", menu_name: str = "") -> str:
        """将当前入口命中的工作流先验节点与状态流转规则格式化为 Prompt 上下文"""
        matched = self.resolve_workflows_for_entry(route_path, menu_code=menu_code, menu_name=menu_name)
        if not matched:
            return ""
        lines: List[str] = []
        for wf in matched:
            title = f"{wf.workflow_name} (`{wf.workflow_code}`)" if wf.workflow_name else f"`{wf.workflow_code}`"
            parts = [f"- **{title}**"]
            if wf.nodes:
                parts.append(f"节点顺序: {' -> '.join(wf.nodes)}")
            if wf.transitions:
                parts.append(f"流转约束: {'；'.join(wf.transitions)}")
            if wf.description:
                parts.append(f"说明: {wf.description}")
            lines.append(" | ".join(parts))
        return "\n".join(lines)

    def format_roles_for_prompt(self, route_path: str, menu_code: str = "", menu_name: str = "") -> str:
        """为 Prompt 生成参与者角色的实证约束说明 (优先使用菜单树中的中文菜单名而非英文路由代码)"""
        bound = self.resolve_roles_for_entry(route_path, menu_code=menu_code, menu_name=menu_name)
        if bound:
            return (
                f"- 当前功能在权限快照中已明确绑定以下角色：{', '.join(bound)}。"
                f"请在用例 `actors` 中优先使用上述实证角色，不要额外虚构未出现的岗位名称。"
            )
        # 优先取菜单树中解析出的中文菜单名 (若命中的是隐藏子页且名字为英文代码，向上回退至可见父菜单名)
        display_menu_name = ""
        node = self.match_menu_node(route_path, menu_code=menu_code, entry_title=menu_name)
        if node:
            by_id = {m.menu_id: m for m in self.menus if m.menu_id}
            if node.visible or not re.fullmatch(r"[A-Za-z0-9_.-]+", (node.menu_name or "").strip()):
                display_menu_name = (node.menu_name or "").strip()
            else:
                parent = by_id.get((node.parent_id or "").strip())
                display_menu_name = ((parent.menu_name if parent else "") or node.menu_name or "").strip()
        leaf = display_menu_name or (menu_name or "").split("->")[-1].strip() or "当前功能"
        return (
            f"- 当前未提供本页面的角色-菜单绑定快照（系统 RBAC 角色由数据库权限管理动态配置）。\n"
            f"- **严禁凭空编造具体业务岗位名称**（如“业务专家”“部门领导”“普通工作人员”“审核员”等源码中未出现的称谓）。\n"
            f"- 若源码中存在显式权限/角色标识（如 `@PreAuthorize` / `v-permission`），请直接引用该标识；"
            f"若为免登录公开/分享页，请写 `匿名访客 / 免登录用户`；"
            f"否则 `actors` 必须统一诚实填写：`具备「{leaf}」菜单访问权限的已登录用户（具体绑定角色由系统权限管理动态配置）`。"
        )

    def assign_section_numbers(self, assets: list, base_chapter: int = 3) -> Dict[str, str]:
        """按菜单树拓扑顺序为每个 FeatureAsset 自动编排层级章节号 (如 3.1 / 3.1.1 / 3.2)"""
        mapping: Dict[str, str] = {}
        if not assets:
            return mapping

        asset_by_norm = {
            self._norm_route(getattr(a, "menu_path", "")): a
            for a in assets if getattr(a, "menu_path", "")
        }
        # 仅当路由末段在全量资产中唯一时才建尾段索引，避免多个模块共享 detail/index 时串台
        tail_buckets: Dict[str, list] = {}
        for a in assets:
            mp = getattr(a, "menu_path", "")
            if mp:
                t = self._norm_route(mp).split("/")[-1]
                if t:
                    tail_buckets.setdefault(t, []).append(a)
        asset_by_tail = {t: lst[0] for t, lst in tail_buckets.items() if len(lst) == 1}
        assigned_paths: set = set()

        def _match_asset(node: MenuNode):
            nu = self._norm_route(node.url)
            nc = (node.menu_code or "").strip().lower()
            a = asset_by_norm.get(nu) if (nu and nu != "#") else None
            if not a and nc:
                a = asset_by_tail.get(nc)
            return a

        tree = self.build_menu_tree()
        top_idx = 0

        def _walk(nodes: List[Dict], prefix: str, parent_asset_path: str = ""):
            nonlocal top_idx
            sub_idx = 0
            for item in nodes:
                node = item["node"]
                a = _match_asset(node)
                ap = getattr(a, "menu_path", "") if a else ""

                # 跳过与父节点指向同一份文档的冗余隐藏子节点
                if not node.visible and ap and ap == parent_asset_path and not item["children"]:
                    continue

                if not prefix:
                    # 仅对含至少一个已生成资产的子树分配顶层章节号
                    if not _subtree_has_asset(item):
                        continue
                    top_idx += 1
                    cur_sec = f"{base_chapter}.{top_idx}"
                else:
                    if not _subtree_has_asset(item):
                        continue
                    sub_idx += 1
                    cur_sec = f"{prefix}.{sub_idx}"

                if a and ap and ap not in assigned_paths:
                    assigned_paths.add(ap)
                    mapping[ap] = cur_sec
                    a.section_no = cur_sec

                if item["children"]:
                    _walk(item["children"], cur_sec, parent_asset_path=ap or parent_asset_path)

        def _subtree_has_asset(item: Dict) -> bool:
            if _match_asset(item["node"]) is not None:
                return True
            return any(_subtree_has_asset(c) for c in item["children"])

        if tree:
            _walk(tree, "")

        # 未挂入菜单树的独立入口顺延顶层章节号
        for a in assets:
            ap = getattr(a, "menu_path", "")
            if ap and ap not in assigned_paths:
                top_idx += 1
                sec = f"{base_chapter}.{top_idx}"
                assigned_paths.add(ap)
                mapping[ap] = sec
                a.section_no = sec

        return mapping

    def format_for_prompt(
        self,
        dict_codes: List[str],
        small_threshold: int = 8,
        sample_size: int = 5
    ) -> str:
        """
        将本页关联的字典编码格式化为轻量化 Prompt 上下文：
        - 小字典 (<= small_threshold 项): 全量列出枚举项
        - 大字典 (> small_threshold 项): 列出名称、总数与前 sample_size 个代表样本
        - 未命中编码: 明确告知模型禁止猜测示例值
        """
        seen = set()
        lines: List[str] = []
        for raw_code in dict_codes:
            code = (raw_code or "").strip()
            if not code or code.upper() in seen:
                continue
            seen.add(code.upper())

            defn = self.get(code)
            if defn and defn.items:
                tag = defn.source_tag()
                name_part = f"（{defn.dict_name}）" if defn.dict_name else ""
                if len(defn.items) <= small_threshold:
                    items_str = "、".join(
                        f"{it.label}({it.value})" if it.label and it.label != it.value else it.value
                        for it in defn.items
                    )
                    lines.append(f"- `{code}`{name_part} [{tag}] 完整选项({len(defn.items)}项): {items_str}")
                else:
                    samples = "、".join(
                        f"{it.label}({it.value})" if it.label and it.label != it.value else it.value
                        for it in defn.items[:sample_size]
                    )
                    lines.append(
                        f"- `{code}`{name_part} [{tag}] 共 {len(defn.items)} 项，代表选项: {samples} 等"
                        f"（完整清单见全局数据字典，编写测试/规则时仅可使用真实代表项或说明遵循该字典）"
                    )
            else:
                lines.append(
                    f"- `{code}` [待补录字典]: 当前仅存在字典编码，未提供具体枚举值，**严禁推测或编造示例选项**"
                )
        return "\n".join(lines)

    def format_field_annotation(
        self,
        dict_code: str,
        small_threshold: int = 8,
        sample_size: int = 3,
        doc_link: str = "../DATA_DICTIONARY.md"
    ) -> str:
        """为单页 SRS 字段说明生成标准化的字典来源标注或全局字典跳转链接"""
        code = (dict_code or "").strip()
        if not code:
            return ""
        defn = self.get(code)
        if defn and defn.items:
            tag = defn.source_tag()
            if len(defn.items) <= small_threshold:
                items_str = " / ".join(
                    f"{it.label}({it.value})" if it.label and it.label != it.value else it.value
                    for it in defn.items
                )
                return f"[{tag}] 字典 `{code}`：{items_str}"
            samples = "、".join(
                it.label or it.value for it in defn.items[:sample_size]
            )
            slug = self.anchor_slug(defn.dict_code)
            return (
                f"[{tag}] 字典 `{code}`（共 {len(defn.items)} 项，如 {samples} 等，"
                f"详见 [全局数据字典]({doc_link}#{slug})）"
            )
        return f"[待补录字典: `{code}`]"


class IDictProvider(ABC):
    """外部/静态运行时元数据提供者 SPI (统一承载字典、菜单树、角色权限与运行开关)"""

    @abstractmethod
    def load(self, project_root: str) -> DictCatalog:
        """从指定数据源加载并构建 RuntimeMetadataCatalog (DictCatalog)"""
        pass


# 语义别名，向后兼容既有 IDictProvider / DictCatalog 引用
RuntimeMetadataCatalog = DictCatalog
IMetadataProvider = IDictProvider
