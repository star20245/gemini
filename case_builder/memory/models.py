from typing import Any, List, Type
from pydantic import BaseModel, Field, model_validator


def _coerce_nulls_for_model(cls: Type[BaseModel], data: Any) -> Any:
    if not isinstance(data, dict):
        return data
    out = dict(data)
    for name, field_info in cls.model_fields.items():
        if name in out and out[name] is None:
            if not field_info.is_required():
                # 仅删除显式 None，让 Pydantic 自动回落到声明的 default / default_factory
                del out[name]
            else:
                out[name] = ""
    return out


class ApiMappingFact(BaseModel):
    """经源码指纹与 Critic/路由核验的接口封装映射记忆"""
    api_file: str = Field(description="相对客户端或工程根的 API 文件路径")
    func_name: str = Field(default="*", description="导入/导出的函数名，或 '*' 表示文件级")
    method: str = Field(default="POST", description="HTTP 方法")
    path: str = Field(description="归一化后的接口路径 (以 '/' 开头)")
    file_hash: str = Field(default="", description="源文件 SHA256[:12] 指纹")
    backend_route: str = Field(default="", description="核验命中的后端路由标识")
    verified_by: str = Field(default="CRITIC_AND_SOURCE")
    hit_count: int = Field(default=1)
    updated_at: str = Field(default="")

    @model_validator(mode="before")
    @classmethod
    def _coerce_nulls(cls, data: Any) -> Any:
        return _coerce_nulls_for_model(cls, data)


class TableFact(BaseModel):
    """经源码/XML/实体核验的物理表记忆"""
    table_name: str = Field(description="真实物理表名")
    entity_name: str = Field(default="")
    mapper_file: str = Field(default="")
    primary_key: str = Field(default="")
    key_columns: List[str] = Field(default_factory=list)
    file_hash: str = Field(default="")
    hit_count: int = Field(default=1)
    updated_at: str = Field(default="")

    @model_validator(mode="before")
    @classmethod
    def _coerce_nulls(cls, data: Any) -> Any:
        return _coerce_nulls_for_model(cls, data)


class ModuleSummaryFact(BaseModel):
    """经源码实证的高频共享模块摘要记忆"""
    file_path: str = Field(description="模块相对路径")
    summary: str = Field(default="", description="核心逻辑摘要 (<= 300 字)")
    key_rules: List[str] = Field(default_factory=list)
    file_hash: str = Field(default="")
    hit_count: int = Field(default=1)
    updated_at: str = Field(default="")

    @model_validator(mode="before")
    @classmethod
    def _coerce_nulls(cls, data: Any) -> Any:
        return _coerce_nulls_for_model(cls, data)


class FeedbackLesson(BaseModel):
    """中环反馈经验规则 (Critic 高频驳回/告警教训 或 人工审阅覆盖)"""
    lesson_id: str
    source: str = Field(default="CRITIC_AUTO", description="CRITIC_AUTO | HUMAN_OVERRIDE")
    scope: str = Field(default="*", description="适用作用域: '*' 全局，或路由/模块前缀")
    rule_text: str
    evidence_entries: List[str] = Field(default_factory=list)
    hit_count: int = Field(default=1)
    updated_at: str = Field(default="")

    @model_validator(mode="before")
    @classmethod
    def _coerce_nulls(cls, data: Any) -> Any:
        return _coerce_nulls_for_model(cls, data)


class ProjectMemoryData(BaseModel):
    """项目级实证记忆存储结构 (.codegraph/project_memory.json)"""
    schema_version: str = Field(default="1.0")
    api_mappings: List[ApiMappingFact] = Field(default_factory=list)
    table_facts: List[TableFact] = Field(default_factory=list)
    module_summaries: List[ModuleSummaryFact] = Field(default_factory=list)
    feedback_lessons: List[FeedbackLesson] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _coerce_nulls(cls, data: Any) -> Any:
        return _coerce_nulls_for_model(cls, data)
