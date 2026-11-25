from abc import ABC, abstractmethod
from typing import List, Dict, Any, Optional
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


class UIRules(BaseModel):
    """从客户端代码中提取出的通用界面规则与约束"""
    validation_rules: List[str] = Field(default_factory=list, description="校验规则 (如必填、正则、大小限制、联动校验)")
    state_controls: List[str] = Field(default_factory=list, description="状态控制 (如按钮置灰 disabled、显隐控制 v-if/hidden)")
    data_mappings: List[str] = Field(default_factory=list, description="字典与展示字段映射 (如 statusMap、列定义)")
    raw_snippets: List[str] = Field(default_factory=list, description="关键约束代码原始片段")
    # 结构化直通字段 (用于需求资产沉淀)
    fields: List[FieldSpec] = Field(default_factory=list, description="结构化字段字典")
    actions: List[UIActionSpec] = Field(default_factory=list, description="结构化按钮与操作清单")
    permissions: List[str] = Field(default_factory=list, description="前端权限标识列表")
    aggregated_components: List[str] = Field(default_factory=list, description="合并提取的子组件相对路径")


class NetworkCall(BaseModel):
    """客户端发起的通用网络调用特征"""
    method: str = Field(default="POST", description="HTTP 请求方法 (GET/POST/PUT/DELETE)")
    path: str = Field(description="请求路径模板 (如 /sys/dept/load.do)")
    callee_name: str = Field(default="", description="调用的 API 函数或方法名")
    api_file: Optional[str] = Field(default="", description="定义的 API 文件路径")
    params: List[str] = Field(default_factory=list, description="传递的关键参数列表")


class IClientAdapter(ABC):
    """
    客户端适配器顶层 SPI 接口
    任何前端/客户端框架 (Vue, React, Flutter, 小程序, 原生App) 只需实现此 3 个方法即可接入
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
