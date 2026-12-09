"""Verification layer: Tier-1 deterministic Critic + rule_lint, and Tier-2 P2-b SemanticJudge."""
from __future__ import annotations

from .critic import (
    CriticValidator,
    EvidenceContext,
    ObservedSourceIndex,
    apply_verification_tiers,
    ensure_critic_report,
    merge_findings,
    run_rule_lint,
)
from .judge import RuleEvidenceItem, SemanticJudge

__all__ = [
    "CriticValidator",
    "EvidenceContext",
    "ObservedSourceIndex",
    "RuleEvidenceItem",
    "SemanticJudge",
    "apply_verification_tiers",
    "ensure_critic_report",
    "merge_findings",
    "run_rule_lint",
]
