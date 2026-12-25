"""Stage 3 (Stage 1 SRS synthesis): single-unit SrsSynthesizer wiring PromptRenderer, AgentLoop, and VerificationGate."""
from __future__ import annotations

from typing import Any, Dict, Optional

from ..context.models import UnitScope
from ..context.rules import format_rules_prompt, load_rules, match_rules
from ..entities import (
    BehaviorUnitPlan,
    FeatureAsset,
    FeaturePatchOutput,
    FeaturePatchWithFlowchartOutput,
    SrsDraftOutput,
    SrsDraftWithFlowchartOutput,
    apply_feature_patch,
)
from ..llm.provider import IModelProvider
from ..utils import clamp_budget
from .critic import CriticReport
from .gate import VerificationGate, apply_verification_tiers
from .ledger import SourceLedger
from .loop import AgentLoop, GateResult
from .models import UnitSrsResult
from .prompts import SRS_TRUNCATION_RETRY_PROMPT, build_srs_system_prompt, render_stage1_user_prompt
from .tools import LocalCodeGraphToolkit


def _hydrate_entry_defaults(asset: FeatureAsset, scope: UnitScope) -> FeatureAsset:
    if not (asset.feature_name or "").strip():
        asset.feature_name = scope.entry.entry_title or scope.entry.route_path or "未命名功能"
    if not (asset.menu_path or "").strip():
        asset.menu_path = str(
            scope.entry.meta.get("menu_breadcrumb")
            or scope.entry.entry_title
            or scope.entry.route_path
            or ""
        )
    if not (asset.api_endpoint or "").strip():
        if asset.api_contracts:
            asset.api_endpoint = asset.api_contracts[0].endpoint
        elif scope.network_calls:
            asset.api_endpoint = f"{scope.network_calls[0].method} {scope.network_calls[0].path}".strip()
        else:
            asset.api_endpoint = scope.entry.route_path or ""
    return asset


class SrsSynthesizer:
    """Synthesizes and verifies Stage-1 SRS + business rules for a single `UnitScope`."""

    def __init__(
        self,
        provider: IModelProvider,
        *,
        max_steps: int = 5,
        max_critic_retries: int = 1,
        include_user_rules: Optional[bool] = None,
        include_flowchart: bool = False,
    ) -> None:
        self.provider = provider
        self.max_steps = max(1, int(max_steps))
        self.max_critic_retries = max(0, int(max_critic_retries))
        self.include_user_rules = include_user_rules
        self.include_flowchart = bool(include_flowchart)

    def _compute_budgets(self, scope: UnitScope, *, direct_only: bool) -> tuple[int, bool, int, bool]:
        has_high = any(a.severity == "HIGH" for a in scope.anomalies)
        has_med = any(a.severity == "MEDIUM" for a in scope.anomalies)
        has_trunc = any(a.code == "ANOMALY_TRUNCATED_SOURCE" for a in scope.anomalies)
        trunc_hits = max(0, int(scope.truncated_snippet_count))
        unread_hits = max(0, int(scope.unread_index_count))
        heavy_low = (has_trunc and (trunc_hits >= 1 or len(scope.backend_slices) >= 3)) or unread_hits >= 2

        raw_explore = 0 if self.max_steps == 1 else (self.max_steps - 1)
        if has_high:
            explore_budget = raw_explore
        elif unread_hits >= 2 and raw_explore > 0:
            explore_budget = clamp_budget(1 + (unread_hits + 2) // 3, hard_cap=raw_explore, policy_cap=4, floor=2)
        elif has_med or heavy_low:
            explore_budget = min(raw_explore, 2)
        else:
            explore_budget = min(raw_explore, 1)

        start_with_tools = False if direct_only else bool(explore_budget > 0 and (has_high or has_med or heavy_low))
        critic_budget = 0 if self.max_steps == 1 else self.max_critic_retries
        return explore_budget, start_with_tools, critic_budget, has_high

    def synthesize_unit(
        self,
        scope: UnitScope,
        unit_plan: BehaviorUnitPlan,
        toolkit: LocalCodeGraphToolkit,
        gate: VerificationGate,
        *,
        mode: str = "full",
        direct_only: bool = False,
    ) -> UnitSrsResult:
        """Run Stage-1 ReAct + VerificationGate + incremental Patch loop for one unit."""
        ledger: SourceLedger = toolkit.ledger
        loaded_rules = (
            list(gate.loaded_rules)
            if gate.loaded_rules is not None
            else load_rules(ledger.project_root, include_user_rules=self.include_user_rules)
        )
        writer_rules = match_rules(
            loaded_rules,
            role="writer",
            files=list(ledger.get_observed_files()),
            source_corpus=scope.source_corpus,
            route_path=scope.entry.route_path,
            component_path=scope.entry.component_path,
        )
        writer_block = format_rules_prompt(writer_rules, role="writer")
        explore_budget, start_with_tools, critic_budget, has_high = self._compute_budgets(scope, direct_only=direct_only)
        init_prompt = render_stage1_user_prompt(
            scope,
            writer_rules_text=writer_block,
            start_with_tools=start_with_tools,
        )

        state: Dict[str, Any] = {
            "asset": None,
            "sem": None,
            "changed_rules": None,
            "body_changed": True,
            "from_patch": False,
            "patch_retries": 0,
        }

        draft_schema = SrsDraftWithFlowchartOutput if self.include_flowchart else SrsDraftOutput
        patch_schema = FeaturePatchWithFlowchartOutput if self.include_flowchart else FeaturePatchOutput
        system_prompt = build_srs_system_prompt(include_flowchart=self.include_flowchart)

        def patch_merger(prev_draft: SrsDraftOutput, patch_obj: FeaturePatchOutput) -> SrsDraftOutput:
            base_asset: FeatureAsset = state["asset"] or _hydrate_entry_defaults(prev_draft.to_feature_asset(), scope)
            merged, changed_rules, body_changed = apply_feature_patch(base_asset, patch_obj)
            has_unconsumed = state["changed_rules"] is not None
            state["asset"] = merged
            state["changed_rules"] = set(state["changed_rules"] or ()) | changed_rules
            state["body_changed"] = bool((state["body_changed"] if has_unconsumed else False) or body_changed)
            state["from_patch"] = True
            state["patch_retries"] += 1
            return draft_schema.model_validate(merged.model_dump())

        def loop_gate(draft_obj: SrsDraftOutput, turn_no: int) -> GateResult:
            from_patch = bool(state["from_patch"])
            state["from_patch"] = False
            if from_patch and state["asset"] is not None:
                asset = state["asset"]
            else:
                asset = _hydrate_entry_defaults(draft_obj.to_feature_asset(), scope)
                state["sem"] = None
                state["changed_rules"] = None
                state["body_changed"] = True

            prev_sem = state["sem"]
            gate_res, active_sem = gate.evaluate_srs(
                asset,
                scope,
                ledger,
                turn_no=turn_no,
                previous_sem=prev_sem,
                changed_rule_ids=state["changed_rules"],
                recheck_body=bool(state["body_changed"]),
                is_unit_scope=scope.is_unit_scoped,
                loaded_rules=loaded_rules,
            )
            if active_sem is not prev_sem:
                state["sem"] = active_sem
                state["changed_rules"] = None
                state["body_changed"] = True
            apply_verification_tiers(asset, active_sem)
            state["asset"] = asset
            return gate_res

        loop = AgentLoop(
            self.provider,
            toolkit.build_registry(),
            draft_schema,
            loop_gate,
            max_tool_turns=explore_budget,
            max_gate_retries=critic_budget,
            require_initial_tool=has_high and explore_budget > 0,
            start_with_tools=start_with_tools,
            patch_schema=patch_schema,
            patch_merger=patch_merger,
            can_use_patch=lambda _out: bool(state["asset"] and state["asset"].business_rules),
            is_empty_output=lambda out: not getattr(out, "sub_use_cases", None) and not getattr(out, "business_rules", None),
            truncation_retry_prompt=SRS_TRUNCATION_RETRY_PROMPT,
        )
        loop_res = loop.run(system_prompt, init_prompt, disable_initial_reasoning=direct_only)
        asset: FeatureAsset = state["asset"] or _hydrate_entry_defaults(loop_res.output.to_feature_asset(), scope)  # type: ignore[union-attr]
        critic: CriticReport = (
            loop_res.gate_result.payload
            if loop_res.gate_result and isinstance(loop_res.gate_result.payload, CriticReport)
            else CriticReport(passed=False, issues=["缺少门禁报告"])
        )

        sem = state["sem"]
        applied_all = list(dict.fromkeys([r.id for r in writer_rules] + (sem.applied_judge_rules if sem else [])))
        asset.agent_metadata = {
            "mode": mode,
            "stage1_mode": "single",
            "steps_taken": loop_res.steps_taken,
            "explore_steps": loop_res.tool_turns,
            "critic_retries": loop_res.gate_retries,
            "patch_retries": state["patch_retries"],
            "tool_calls": loop_res.tool_history,
            "tool_calls_count": len(loop_res.tool_history),
            "tool_queried_files": sorted(ledger.get_tool_queried_files()),
            "observed_files": sorted(ledger.get_observed_files()),
            "anomalies_detected": [a.model_dump() for a in scope.anomalies],
            "critic_passed": critic.passed,
            "critic_gate_version": critic.gate_version,
            "critic_first_pass": bool(loop_res.gate_history and loop_res.gate_history[0].get("passed")),
            "critic_history": loop_res.gate_history,
            "grounding_score": critic.grounding_score,
            "semantic_critic_mode": gate.semantic_critic,
            "semantic_verified_ratio": sem.verified_ratio if sem else None,
            "semantic_verdicts": [v.model_dump() for v in sem.verdicts] if sem else [],
            "critic_issues": list(critic.issues),
            "critic_warnings": list(critic.warnings),
            "rule_lint": dict(critic.rule_lint_summary),
            "applied_rules": applied_all,
        }
        return UnitSrsResult(
            unit_plan=unit_plan,
            asset=asset,
            critic=critic,
            sem_result=sem,
            messages=loop_res.messages,
            scope=scope,
            ledger=ledger,
        )
