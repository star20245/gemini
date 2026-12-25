"""Shared stage-handoff dataclasses (`ExecutionPlan`, `UnitSrsResult`) keeping L2 stages strictly decoupled."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..context.models import UnitScope
from ..entities import BehaviorUnitPlan, FeatureAsset
from .critic import CriticReport
from .ledger import SourceLedger
from .verifier import SemanticVerificationResult


@dataclass
class ExecutionPlan:
    """Unified execution plan produced by Stage 2 (Plan) for both U=1 fast-path and U=K heavy pages."""

    is_progressive: bool
    page_summary: str
    shared_context: str
    units: List[BehaviorUnitPlan]
    fact_index_markdown: str = ""


@dataclass
class UnitSrsResult:
    """Immutable handoff produced by Stage 3 (Stage 1 SRS synthesis) for each execution unit."""

    unit_plan: BehaviorUnitPlan
    asset: FeatureAsset
    critic: CriticReport
    sem_result: Optional[SemanticVerificationResult] = None
    messages: List[Dict[str, Any]] = field(default_factory=list)
    scope: Optional[UnitScope] = None
    ledger: Optional[SourceLedger] = None
