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
    """Unified execution plan produced by 0-LLM Plan stage for both K=1 fast-path and K>1 heavy pages."""

    is_progressive: bool
    units: List[BehaviorUnitPlan]


@dataclass
class UnitSrsResult:
    """Immutable handoff produced by Stage 1 SRS synthesis for each execution unit."""

    unit_plan: BehaviorUnitPlan
    asset: FeatureAsset
    critic: CriticReport
    sem_result: Optional[SemanticVerificationResult] = None
    messages: List[Dict[str, Any]] = field(default_factory=list)
    scope: Optional[UnitScope] = None
    ledger: Optional[SourceLedger] = None
