"""Typed state machine for a single feature investigation turn lifecycle."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple, Type

from ..model.entities import (
    FeatureAsset,
    FeaturePatchOutput,
    Stage1SrsOutput,
    apply_feature_patch,
)
from ..rules import ProjectRule
from .critic import CriticReport
from .loop import LoopResult
from .semantic_verifier import SemanticVerificationResult


def asset_stage2_signature(asset: FeatureAsset) -> Tuple[Any, ...]:
    """Compute immutable signature of Stage-1 fields consumed by Stage-2 test case generation."""
    rules_sig = tuple(
        (r.rule_id, r.rule_type, r.tier, r.description, r.code_anchor)
        for r in (asset.business_rules or [])
    )
    srs_sig = tuple(
        (u.use_case_name, u.scene_type, u.case_business_rules)
        for u in (asset.sub_use_cases or [])
    )
    contracts_sig = tuple(c.endpoint for c in (asset.api_contracts or []))
    return (rules_sig, srs_sig, contracts_sig)


@dataclass
class InvestigationSession:
    """Explicit per-feature investigation state replacing the legacy untyped dict."""

    asset: Optional[FeatureAsset] = None
    sem: Optional[SemanticVerificationResult] = None
    patch_applied_count: int = 0
    last_patch_changed_rules: Optional[Set[str]] = None
    last_patch_body_changed: bool = True
    speculative_s2_res: Optional[LoopResult] = None
    speculative_s2_shared: Optional[bool] = None
    speculative_s2_parallel: bool = False
    speculative_s2_signature: Optional[Tuple[Any, ...]] = None
    stage2_invalidated: bool = False
    stage2_invalidation_reason: str = ""
    last_rule_lint: Dict[str, Any] = field(default_factory=dict)
    post_speculative_patched: bool = False
    loaded_rules: List[ProjectRule] = field(default_factory=list)
    applied_rules: List[str] = field(default_factory=list)
    rejected_samples: List[Dict[str, str]] = field(default_factory=list)
    explore_plan: Dict[str, Any] = field(default_factory=dict)

    def can_use_patch(self) -> bool:
        return bool(self.asset is not None and self.asset.business_rules)

    def apply_patch(
        self,
        prev_out: Stage1SrsOutput,
        patch_obj: FeaturePatchOutput,
        out_cls: Type[Stage1SrsOutput],
    ) -> Stage1SrsOutput:
        base_asset = self.asset if self.asset is not None else prev_out.to_feature_asset()
        merged_asset, changed_rules, body_changed = apply_feature_patch(base_asset, patch_obj)
        self.patch_applied_count += 1
        self.last_patch_changed_rules = changed_rules
        self.last_patch_body_changed = body_changed
        if self.speculative_s2_res is not None:
            self.post_speculative_patched = True
        out_obj = out_cls.from_feature_asset(merged_asset)
        self.asset = merged_asset
        return out_obj

    def record_semantic_result(self, sem: SemanticVerificationResult) -> None:
        self.sem = sem
        self.last_patch_changed_rules = None
        self.last_patch_body_changed = True

    def record_speculative_stage2(
        self,
        s2_res: Optional[LoopResult],
        s2_shared: Optional[bool],
        signature: Tuple[Any, ...],
        asset: FeatureAsset,
    ) -> None:
        if s2_res is None:
            return
        self.speculative_s2_res = s2_res
        self.speculative_s2_shared = s2_shared
        self.speculative_s2_parallel = True
        self.speculative_s2_signature = signature
        if s2_res.output is not None and s2_res.output.test_cases:
            asset.test_cases = list(s2_res.output.test_cases)

    def invalidate_speculative_stage2_if_stale(self, asset: FeatureAsset) -> bool:
        """Invalidate cached speculative Stage-2 result if Stage-1 signature changed after patching."""
        if (
            self.speculative_s2_res is not None
            and self.speculative_s2_signature is not None
            and asset_stage2_signature(asset) != self.speculative_s2_signature
        ):
            self.speculative_s2_res = None
            self.speculative_s2_shared = None
            self.stage2_invalidated = True
            self.stage2_invalidation_reason = "stage1_asset_changed_after_speculative_s2"
            asset.test_cases = []
            return True
        return False

    def record_gate_snapshot(
        self,
        stage1_asset: FeatureAsset,
        rep: CriticReport,
        sem_res: Optional[SemanticVerificationResult],
        *,
        has_sem_issue: bool,
        max_rejected_samples: int = 3,
    ) -> None:
        self.asset = stage1_asset
        if rep.rule_lint_summary:
            self.last_rule_lint = dict(rep.rule_lint_summary)
        if not rep.passed and has_sem_issue and sem_res is not None and len(self.rejected_samples) < max_rejected_samples:
            rule_desc_map = {
                (r.rule_id or "").strip().upper(): r.description
                for r in (stage1_asset.business_rules or [])
            }
            for v in sem_res.verdicts:
                if v.verdict != "CONTRADICTED":
                    continue
                if len(self.rejected_samples) >= max_rejected_samples:
                    break
                rid_u = (v.rule_id or "").strip().upper()
                claim = "[SRS_BODY]" if rid_u == "SRS_BODY" else rule_desc_map.get(rid_u, v.rule_id)
                self.rejected_samples.append(
                    {
                        "rule_id": v.rule_id,
                        "rule_claim": claim,
                        "source_excerpt": v.evidence_quote,
                        "reason": v.reason,
                    }
                )

    def to_metadata_fields(self) -> Dict[str, Any]:
        """Build session-owned keys merged into FeatureAsset.agent_metadata."""
        meta: Dict[str, Any] = {
            "patch_retries": self.patch_applied_count,
            "adaptive_explore_plan": self.explore_plan,
            "speculative_stage2_parallel": self.speculative_s2_parallel,
            "applied_rules": list(self.applied_rules),
            "rule_lint": dict(self.last_rule_lint),
            "stage2_invalidated": self.stage2_invalidated,
        }
        if self.stage2_invalidation_reason:
            meta["stage2_invalidation_reason"] = self.stage2_invalidation_reason
        if self.rejected_samples:
            meta["rejected_samples"] = list(self.rejected_samples[:3])
        return meta
