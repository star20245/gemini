from typing import List, Optional, Dict, Any
from pydantic import BaseModel, Field


class AccessControlSpec(BaseModel):
    """角色权限与数据范围"""
    roles_or_permissions: List[str] = Field(default_factory=list, description="菜单/按钮/接口权限标识")
    data_scope: str = Field(default="", description="数据权限范围 (如全量/按机构部门隔离)")


class FieldDictionaryEntity(BaseModel):
    """前端表单/列表字段字典"""
    label: str = Field(description="字段中文名")
    prop: str = Field(default="", description="字段英文名/prop")
    widget_type: str = Field(default="", description="控件类型 (text/select/radio/tree/date等)")
    required: bool = Field(default=False, description="是否必填")
    dict_code: str = Field(default="", description="关联系统字典编码 (如 VERSION_TYPE)")
    constraints_or_dict: str = Field(default="", description="长度/格式/字典码/枚举选项说明")
    display_scope: str = Field(default="", description="展示范围 (表单/列表/查询)")


class TableSchemaEntity(BaseModel):
    """后端库表与实体映射"""
    table_name: str = Field(description="数据库表名")
    entity_name: str = Field(default="", description="关联 Java 实体/DTO/Mapper")
    primary_key: str = Field(default="", description="主键或业务唯一键")
    key_columns: List[str] = Field(default_factory=list, description="核心业务列")
    constraints: str = Field(default="", description="唯一约束、逻辑删除或审计字段说明")
    source_anchor: str = Field(default="", description="源码锚点 (XML/Entity 文件)")

    def __getitem__(self, key: str) -> Any:
        if key in type(self).model_fields:
            return getattr(self, key)
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        if key in type(self).model_fields:
            return getattr(self, key)
        return default


class ApiContractEntity(BaseModel):
    """接口契约明细"""
    endpoint: str = Field(description="HTTP 方法与路径 (如 POST /sys/dept/save.do)")
    purpose: str = Field(default="", description="接口用途说明")
    request_params: str = Field(default="", description="关键请求参数 (Query/Body)")
    response_schema: str = Field(default="", description="响应结构说明")
    error_handling: str = Field(default="", description="异常码、校验失败或事务边界")
    grounding_type: str = Field(default="源码实证", description="源码实证 | 契约推演")


class BusinessRuleEntity(BaseModel):
    """业务规则实体"""
    rule_id: Optional[str] = Field(default="BR_001", description="规则编号")
    rule_type: str = Field(description="规则类型: VALIDATION | PERMISSION | STATE_MACHINE | CALCULATION | EXCEPTION")
    tier: str = Field(description="产生层级: CLIENT_UI | BACKEND_SERVICE")
    related_action: str = Field(default="", description="关联页面操作/场景 (如 新增/编辑、删除、查询)")
    code_anchor: str = Field(description="代码锚点或文件位置")
    description: str = Field(description="业务规则详细描述")


class TestCaseEntity(BaseModel):
    """功能与测试用例实体"""
    case_id: str = Field(description="用例编号 (如 TC_001)")
    type: str = Field(description="用例类型: POSITIVE | NEGATIVE | BOUNDARY | SECURITY")
    title: str = Field(description="用例标题")
    pre_condition: str = Field(description="前置条件")
    input_and_steps: str = Field(description="测试输入与操作步骤")
    expected_ui: str = Field(description="前端界面预期表现 (提示、跳转、按钮状态等)")
    expected_db: str = Field(description="后端数据与状态预期表现 (接口响应、数据库变更等)")
    related_rules: List[str] = Field(default_factory=list, description="关联业务规则编号 (如 ['BR_001'])")


class UseCaseFlowStep(BaseModel):
    """子用例操作流程步骤"""
    step_no: int = Field(default=1, description="步骤序号")
    actor: str = Field(default="用户", description="参与者")
    system_behavior: str = Field(default="", description="操作或系统行为描述")
    business_rule: str = Field(default="", description="触发的业务规则")


class FormFieldSpec(BaseModel):
    """场景一：表单/详情字段说明"""
    label: str = Field(description="字段名称")
    widget_type: str = Field(default="", description="控件类型")
    dict_code: str = Field(default="", description="关联系统字典编码 (如 VERSION_TYPE)")
    business_rule: str = Field(default="", description="填写、校验、显示、默认值规则及字典值")


class ListColumnSpec(BaseModel):
    """场景二：列表字段说明"""
    label: str = Field(description="字段名称")
    dict_code: str = Field(default="", description="关联系统字典编码 (可选)")
    display_rule: str = Field(default="", description="显示规则")


class FilterConditionSpec(BaseModel):
    """场景二：筛选条件"""
    label: str = Field(description="字段名称")
    widget_type: str = Field(default="", description="控件类型")
    dict_code: str = Field(default="", description="关联系统字典编码 (可选)")
    description: str = Field(default="", description="筛选说明")


class PageElementSpec(BaseModel):
    """场景三：其它页面元素说明"""
    element: str = Field(description="元素名称")
    description: str = Field(default="", description="显示或操作规则")


class ButtonLogicSpec(BaseModel):
    """操作按钮与逻辑"""
    name: str = Field(description="操作按钮名")
    logic: str = Field(default="", description="操作逻辑")


class SubUseCaseSpec(BaseModel):
    """需求团队标准功能用例规格 (支持表单/列表/其它页面/无页面四类场景)"""
    use_case_name: str = Field(description="功能用例名称")
    description: str = Field(default="", description="用例描述")
    actors: str = Field(default="", description="参与者角色")
    priority: str = Field(default="中", description="优先级: 高 | 中 | 低")
    pre_condition: str = Field(default="用户已登录并具备对应功能权限", description="前置条件")
    post_condition: str = Field(default="", description="后置条件")

    # 1. 系统操作流程/审批流程
    need_flowchart: bool = Field(default=False, description="是否需要流程图 (仅复杂分支/多角色/异常/跨模块流转)")
    flow_mermaid: str = Field(default="", description="Mermaid 流程图 (need_flowchart=true 时提供)")
    flow_steps: List[UseCaseFlowStep] = Field(default_factory=list, description="操作流程步骤表")

    # 2. 规则与约束 (四选一场景)
    scene_type: str = Field(default="FORM", description="场景类型: FORM | LIST | CUSTOM_PAGE | BACKGROUND")
    form_fields: List[FormFieldSpec] = Field(default_factory=list, description="场景一：表单字段说明")
    list_columns: List[ListColumnSpec] = Field(default_factory=list, description="场景二：列表字段说明")
    filters: List[FilterConditionSpec] = Field(default_factory=list, description="场景二：筛选条件")
    page_elements: List[PageElementSpec] = Field(default_factory=list, description="场景三：页面元素说明")
    buttons: List[ButtonLogicSpec] = Field(default_factory=list, description="操作按钮及逻辑")
    case_business_rules: str = Field(default="", description="用例级别的业务规则（非字段级）")

    # 3. 功能及数据权限 & 4. 非功能性需求
    permissions: str = Field(default="无", description="功能及数据权限说明")
    non_functional_reqs: str = Field(default="无", description="非功能性需求说明")


class FeatureAsset(BaseModel):
    """功能点聚合资产 (支持需求规格说明书 SRS + 测试用例库)"""
    feature_name: str = Field(description="功能名称")
    menu_path: str = Field(description="菜单或访问路径")
    menu_breadcrumb: str = Field(default="", description="完整多级菜单归属面包屑 (如 企业知识库 > 知识库 > 知识库列表)")
    section_no: str = Field(default="", description="按菜单树自动编排的文档章节号 (如 3.1.2，空则默认 3.1)")
    api_endpoint: str = Field(description="绑定的 API 端点")
    summary: Optional[str] = Field(default="", description="功能概述")

    # 需求资产核心要素 (统一功能用例模板 + 技术映射)
    sub_use_cases: List[SubUseCaseSpec] = Field(default_factory=list, description="按场景拆分的标准功能用例列表")
    access_control: Optional[AccessControlSpec] = Field(default=None, description="角色权限与数据范围")
    data_dictionary: List[FieldDictionaryEntity] = Field(default_factory=list, description="前端表单与列表字段字典")
    table_schemas: List[TableSchemaEntity] = Field(default_factory=list, description="后端库表与实体映射")
    api_contracts: List[ApiContractEntity] = Field(default_factory=list, description="接口契约明细")

    # 核心规则与测试用例
    business_rules: List[BusinessRuleEntity] = Field(default_factory=list, description="业务规则矩阵")
    test_cases: List[TestCaseEntity] = Field(default_factory=list, description="测试用例列表")
    agent_metadata: Dict[str, Any] = Field(default_factory=dict, description="智能体内循环与校验元数据 (轮次、补查轨迹、Critic结论)")
