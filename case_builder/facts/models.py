from typing import Any, Dict, List, Literal
from pydantic import Field

from ..utils import LLMBaseModel

FactKind = Literal["baseline", "sql_dict", "api_mapping"]


class ApiMappingFact(LLMBaseModel):
    """经源码指纹与源码/路由核验的接口封装映射记忆"""
    api_file: str = Field(description="相对客户端或工程根的 API 文件路径")
    func_name: str = Field(default="*", description="导入/导出的函数名，或 '*' 表示文件级")
    method: str = Field(default="POST", description="HTTP 方法")
    path: str = Field(description="归一化后的接口路径 (以 '/' 开头)")
    file_hash: str = Field(default="", description="源文件 SHA256[:12] 指纹")
    backend_route: str = Field(default="", description="核验命中的后端路由标识")
    verified_by: str = Field(default="SOURCE_AND_ROUTE")
    hit_count: int = Field(default=1)
    updated_at: str = Field(default="")


class FeedbackLesson(LLMBaseModel):
    """人工审阅覆盖规则（只读加载自 .casebuilder/human_feedback.md）"""
    lesson_id: str
    source: str = Field(default="HUMAN_OVERRIDE")
    scope: str = Field(default="*", description="适用作用域: '*' 全局，或路由/模块前缀")
    rule_text: str
    evidence_entries: List[str] = Field(default_factory=list)
    hit_count: int = Field(default=99)
    updated_at: str = Field(default="")


class VerifiedFact(LLMBaseModel):
    """Unified evidence-backed fact persisted in .casebuilder/facts.json."""
    kind: FactKind
    key: str
    payload: Dict[str, Any] = Field(default_factory=dict)
    evidence_hashes: Dict[str, str] = Field(default_factory=dict)
    verifier_version: str = Field(default="1")
    hit_count: int = Field(default=1)
    updated_at: str = Field(default="")


class FactLedger(LLMBaseModel):
    """Unified fact ledger (.casebuilder/facts.json)."""
    schema_version: str = Field(default="2.0")
    facts: Dict[str, VerifiedFact] = Field(default_factory=dict)
