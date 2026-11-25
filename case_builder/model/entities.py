from typing import List, Optional, Dict, Any
from pydantic import BaseModel, Field


class BusinessRuleEntity(BaseModel):
    """业务规则实体"""
    rule_id: Optional[str] = Field(default="BR_001", description="规则编号")
    rule_type: str = Field(description="规则类型: VALIDATION | PERMISSION | STATE_MACHINE | EXCEPTION")
    tier: str = Field(description="产生层级: CLIENT_UI | BACKEND_SERVICE")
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


class FeatureAsset(BaseModel):
    """功能点聚合资产"""
    feature_name: str = Field(description="功能名称")
    menu_path: str = Field(description="菜单或访问路径")
    api_endpoint: str = Field(description="绑定的 API 端点")
    business_rules: List[BusinessRuleEntity] = Field(default_factory=list, description="业务规则矩阵")
    test_cases: List[TestCaseEntity] = Field(default_factory=list, description="测试用例列表")
    summary: Optional[str] = Field(default="", description="功能概述")
    agent_metadata: Dict[str, Any] = Field(default_factory=dict, description="智能体内循环与校验元数据 (轮次、补查轨迹、Critic结论)")
