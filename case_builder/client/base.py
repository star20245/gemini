from abc import ABC, abstractmethod
from typing import List, Dict, Any, Optional, Tuple
from pydantic import BaseModel, Field


class ClientEntry(BaseModel):
    """通用的业务入口定义 (如一个菜单项或独立功能页)"""
    entry_id: str = Field(description="入口唯一标识")
    entry_title: str = Field(description="菜单或功能名称")
    route_path: str = Field(description="前端路由/页面标识")
    component_path: str = Field(description="关联的视图组件源码相对路径")
    module: Optional[str] = Field(default="", description="所属模块")
    is_standalone: bool = Field(default=False, description="是否为未被路由引用的孤立视图")
    consumed_components: List[str] = Field(default_factory=list, description="已聚合归属的子组件路径列表")
    meta: Dict[str, Any] = Field(default_factory=dict, description="其他元数据")


class FieldSpec(BaseModel):
    """结构化提取的前端字段定义"""
    label: str = ""
    prop: str = ""
    widget_type: str = ""
    source_section: str = ""
    required: bool = False
    constraints: str = ""
    options: List[str] = Field(default_factory=list)
    dict_code: str = ""
    show_if: str = ""
    disabled: str = ""


class UIActionSpec(BaseModel):
    """结构化提取的前端交互按钮/操作定义"""
    name: str
    handler: str = ""
    permission: str = ""
    trigger_condition: str = ""
    api_ref: str = ""


class SourceBlockSpec(BaseModel):
    """前端源码切片区间元数据，供 EvidenceLedger 精确记账"""
    rel_path: str
    title: str = ""
    lang: str = ""
    start_line: int = 1
    end_line: int = 1
    truncated: bool = False


class UIRules(BaseModel):
    """从客户端代码中提取出的通用界面规则与约束"""
    validation_rules: List[str] = Field(default_factory=list, description="校验规则 (如必填、正则、大小限制、联动校验)")
    state_controls: List[str] = Field(default_factory=list, description="状态控制 (如按钮置灰 disabled、显隐控制 v-if/hidden)")
    data_mappings: List[str] = Field(default_factory=list, description="字典与展示字段映射 (如 statusMap、列定义)")
    raw_snippets: List[str] = Field(default_factory=list, description="关键约束代码原始片段")
    source_blocks: List[SourceBlockSpec] = Field(default_factory=list, description="带真实行号区间的源码块元数据")
    # 结构化直通字段 (用于需求资产沉淀)
    fields: List[FieldSpec] = Field(default_factory=list, description="结构化字段字典")
    actions: List[UIActionSpec] = Field(default_factory=list, description="结构化按钮与操作清单")
    permissions: List[str] = Field(default_factory=list, description="前端权限标识列表")
    aggregated_components: List[str] = Field(default_factory=list, description="合并提取的子组件相对路径")
    child_entry_refs: List[Dict[str, str]] = Field(default_factory=list, description="嵌套的独立路由子页面引用（停止向下展开源码，仅做导航关联）")
    unresolved_shells: List[str] = Field(default_factory=list, description="静态扫描识别到但未能穿透的动态薄壳目标清单")
    referenced_dict_codes: List[str] = Field(default_factory=list, description="前端脚本/动态调用中直接引用的字典编码列表")


class NetworkCall(BaseModel):
    """客户端发起的通用网络调用特征"""
    method: str = Field(default="POST", description="HTTP 请求方法 (GET/POST/PUT/DELETE)")
    path: str = Field(description="请求路径模板 (如 /sys/dept/load.do)")
    callee_name: str = Field(default="", description="调用的 API 函数或方法名")
    api_file: Optional[str] = Field(default="", description="定义的 API 文件路径")
    params: List[str] = Field(default_factory=list, description="传递的关键参数列表")
    source: str = Field(default="static", description="来源标识: static | memory | codegraph")


class GuardRuleSpec(BaseModel):
    """全局前置守卫与鉴权流程契约"""
    name: str = Field(description="守卫或拦截机制名称 (如 路由鉴权守卫 / 首次改密拦截)")
    trigger_scope: str = Field(default="全局", description="作用范围 (全局受保护路由 / 登录态 / 所有请求)")
    behavior: str = Field(description="业务语言描述的流转条件、放行规则与阻断跳转行为")
    source_anchor: str = Field(default="", description="源码文件路径或符号锚点")


class SharedWidgetDefaultSpec(BaseModel):
    """公共基础组件的隐式默认行为契约"""
    widget_role: str = Field(description="组件业务角色 (如 数据表格 / 查询栏 / 文件上传 / 确认弹窗)")
    default_behaviors: List[str] = Field(default_factory=list, description="影响需求与测试的默认行为")
    source_anchor: str = Field(default="", description="公共组件或文档锚点")


class BaselineSourceBundle(BaseModel):
    """适配器定位出的工程级基线源码清单 (覆盖前端与后端全局横切层)"""
    guard_and_router_files: List[str] = Field(default_factory=list)
    store_files: List[str] = Field(default_factory=list)
    http_interceptor_files: List[str] = Field(default_factory=list)
    shared_component_files: List[str] = Field(default_factory=list)
    global_config_files: List[str] = Field(default_factory=list)
    backend_global_files: List[str] = Field(default_factory=list)
    state_action_index: Dict[str, str] = Field(default_factory=dict)

    def all_files(self) -> List[str]:
        seen = set()
        ordered: List[str] = []
        for group in (
            self.guard_and_router_files,
            self.store_files,
            self.http_interceptor_files,
            self.shared_component_files,
            self.global_config_files,
            self.backend_global_files,
        ):
            for f in group:
                norm = f.replace("\\", "/")
                if norm and norm not in seen:
                    seen.add(norm)
                    ordered.append(norm)
        return ordered

    def is_empty(self) -> bool:
        return not self.all_files() and not self.state_action_index


class ProjectBaseline(BaseModel):
    """工程级静态全局基座 (前后端全局横切规范)"""
    fingerprint: str = Field(default="", description="用于缓存校验的基线源文件哈希指纹")
    global_auth_and_guards: List[GuardRuleSpec] = Field(default_factory=list)
    shared_widget_defaults: List[SharedWidgetDefaultSpec] = Field(default_factory=list)
    global_http_contracts: List[str] = Field(default_factory=list, description="全局请求/响应拦截契约")
    backend_global_contracts: List[str] = Field(default_factory=list, description="后端全局横切契约 (异常拦截/安全过滤器/数据权限/配置限额)")
    state_action_index: Dict[str, str] = Field(default_factory=dict, description="全局状态动作/Store名到源码路径索引")
    source_files: List[str] = Field(default_factory=list, description="本次基线实际读取的工程源文件列表")
    summary_for_prompt: str = Field(default="", description="注入单页推理 Prompt 的浓缩基线摘要 (<= 500 字)")

    def is_empty(self) -> bool:
        return (
            not self.summary_for_prompt
            and not self.global_auth_and_guards
            and not self.shared_widget_defaults
            and not self.global_http_contracts
            and not self.backend_global_contracts
            and not self.state_action_index
        )

    def format_for_prompt(self, snippet_text: str = "") -> str:
        """构建注入单页 Prompt 的轻量化全局基线提示 (受控长度，不稀释单页规则)"""
        parts: List[str] = []
        if self.summary_for_prompt:
            summary = self.summary_for_prompt.strip()
            if len(summary) > 600:
                summary = summary[:600] + "..."
            parts.append(summary)

        if self.state_action_index and snippet_text:
            matched_actions = [
                f"`{act}` -> `{fpath}`"
                for act, fpath in self.state_action_index.items()
                if act in snippet_text
            ][:8]
            if matched_actions:
                parts.append("本页命中的全局状态动作定位提示: " + "；".join(matched_actions))

        return "\n".join(parts)


class IClientAdapter(ABC):
    """
    客户端适配器顶层 SPI 接口
    任何前端/客户端框架 (Vue, React, Flutter, 小程序, 原生App) 只需实现核心 3 个方法即可接入，
    可选覆盖 discover_baseline_sources / extract_project_baseline 以启用工程全局基座能力。
    """

    @abstractmethod
    def discover_entries(self, client_root: str) -> List[ClientEntry]:
        """从客户端代码库中自动扫描并返回所有业务菜单/入口"""
        pass

    @abstractmethod
    def extract_ui_rules(self, client_root: str, component_path: str) -> UIRules:
        """从具体的视图组件代码中提炼界面约束与显性规则"""
        pass

    @abstractmethod
    def extract_network_calls(self, client_root: str, component_path: str) -> List[NetworkCall]:
        """提炼该页面组件触发的网络请求特征"""
        pass

    def extract_network_calls_with_unresolved(
        self, client_root: str, component_path: str
    ) -> Tuple[List[NetworkCall], Dict[str, List[str]]]:
        """可选：同时返回已解析的网络请求与导入自 API 模块但未解析出 URL 的函数清单"""
        return self.extract_network_calls(client_root, component_path), {}

    def discover_baseline_sources(self, client_root: str) -> BaselineSourceBundle:
        """可选：定位工程内路由守卫、全局状态、公共组件及配置文件"""
        return BaselineSourceBundle()

    def with_dialect_profile(self, dialect_profile: Optional[Any]) -> "IClientAdapter":
        """返回绑定项目方言配置的适配器实例（默认不持有状态，直接返回自身）。"""
        return self

    def extract_verification_context(self, source_corpus: str, max_chars: int = 3000) -> str:
        """可选：提取供 Tier-2 语义盲审参考的额外上下文片段（如视图模板绑定摘要）。"""
        return ""

    def with_repo_index(self, repo_index: Optional[Any]) -> "IClientAdapter":
        """返回绑定共享 RepoIndex 缓存的适配器实例（默认不持有状态，直接返回自身）。"""
        return self

    def with_routed_components(self, routed_components: Optional[Dict[str, Tuple[str, str]]]) -> "IClientAdapter":
        """可选：注入已注册路由组件映射，供子组件展开时执行路由边界隔离。"""
        return self

    def extract_project_baseline(self, client_root: str) -> ProjectBaseline:
        """可选：确定性提取部分全局基线与状态索引"""
        bundle = self.discover_baseline_sources(client_root)
        return ProjectBaseline(
            state_action_index=dict(bundle.state_action_index),
            source_files=bundle.all_files()
        )
