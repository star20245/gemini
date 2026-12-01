from typing import Any, Dict, Literal
from pydantic import Field

from ..utils import LLMBaseModel

FactKind = Literal["baseline", "sql_dict", "api_mapping", "table_fact", "module_summary", "feedback_lesson"]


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
