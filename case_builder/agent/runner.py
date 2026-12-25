"""L1 flat FeatureRunner orchestrating Context -> Plan -> Stage 1 -> Reduce -> Stage 2 without recursion or single-track fallback."""
from __future__ import annotations

import contextvars
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, List, Optional, Tuple

from ..config import ProgressivePolicy
from ..context.builder import ContextBuilder
from ..context.models import PageFacts
from ..entities import BehaviorUnitPlan, FeatureAsset
from ..frontend import ClientEntry
from ..llm.provider import GatewayRequestError, IModelProvider
from .critic import CriticFinding, CriticReport
from .gate import VerificationGate
from .ledger import SourceLedger
from .merger import AssetMerger
from .models import ExecutionPlan, UnitSrsResult
from .planner import ExecutionPlanner
from .stage1 import SrsSynthesizer
from .stage2 import TestCaseSynthesizer
from .tools import LocalCodeGraphToolkit

logger = logging.getLogger(__name__)
ProgressivePlanCallback = Callable[[str, ExecutionPlan], None]


class FeatureRunner:
    """Thin flat L1 workflow runner: Context -> Plan -> Stage 1 (U=1 or parallel U=K) -> Reduce -> Stage 2."""

    def __init__(
        self,
        provider: IModelProvider,
        *,
        max_steps: int = 5,
        max_critic_retries: int = 1,
        semantic_critic: str = "strict",
        verifier_provider: Optional[IModelProvider] = None,
        include_user_rules: Optional[bool] = None,
        include_flowchart: bool = False,
        progressive_policy: Optional[ProgressivePolicy] = None,
    ) -> None:
        self.provider = provider
        self.verifier_provider = verifier_provider or provider
        self.max_steps = max(1, int(max_steps))
        self.max_critic_retries = max(0, int(max_critic_retries))
        norm_sem = (semantic_critic or "strict").strip().lower()
        self.semantic_critic = norm_sem if norm_sem in ("strict", "warn", "off") else "strict"
        self.include_user_rules = include_user_rules
        self.include_flowchart = bool(include_flowchart)
        self.progressive_policy = progressive_policy or ProgressivePolicy()
        self.planner = ExecutionPlanner(provider, self.progressive_policy)
        self.stage1 = SrsSynthesizer(
            provider,
            max_steps=self.max_steps,
            max_critic_retries=self.max_critic_retries,
            include_user_rules=self.include_user_rules,
            include_flowchart=self.include_flowchart,
        )
        self.stage2 = TestCaseSynthesizer(provider, max_workers=self.progressive_policy.max_unit_workers)

    @staticmethod
    def _build_unit_toolkit(
        context_builder: ContextBuilder,
        scope,
        focus_dir: str,
    ) -> Tuple[SourceLedger, LocalCodeGraphToolkit]:
        ledger = SourceLedger.from_unit_scope(
            scope,
            project_root=context_builder.project_root,
            client_root=context_builder.client_root,
            repo_index=context_builder.repo_index,
            graph_store=context_builder.graph_store,
        )
        toolkit = LocalCodeGraphToolkit(
            project_root=context_builder.project_root,
            client_root=context_builder.client_root,
            repo_index=context_builder.repo_index,
            client_index=context_builder.client_index,
            graph_store=context_builder.graph_store,
            ledger=ledger,
            focus_dir=focus_dir,
        )
        return ledger, toolkit

    def _run_stage1_units(
        self,
        facts: PageFacts,
        plan: ExecutionPlan,
        context_builder: ContextBuilder,
        gate: VerificationGate,
        *,
        mode: str,
    ) -> List[UnitSrsResult]:
        focus_dir = os.path.dirname(facts.entry.component_path or "")

        # Fast path: U=1 single unit (no ThreadPool, no progressive isolation overhead)
        if not plan.is_progressive or len(plan.units) == 1:
            u = plan.units[0]
            scope = context_builder.project_unit(facts, u, is_unit_scoped=False)
            _, toolkit = self._build_unit_toolkit(context_builder, scope, focus_dir)
            return [self.stage1.synthesize_unit(scope, u, toolkit, gate, mode=mode, direct_only=False)]

        def _exec_one(u_idx: int) -> UnitSrsResult:
            u: BehaviorUnitPlan = plan.units[u_idx]
            siblings = "; ".join(f"{s.unit_id}:{s.unit_name}" for j, s in enumerate(plan.units) if j != u_idx)
            u_scope = context_builder.project_unit(
                facts, u, is_unit_scoped=True, shared_context=plan.shared_context, sibling_summary=siblings,
            )
            last_exc: Optional[Exception] = None
            last_ledger: Optional[SourceLedger] = None
            for attempt in range(2):
                u_ledger, u_toolkit = self._build_unit_toolkit(context_builder, u_scope, focus_dir)
                last_ledger = u_ledger
                try:
                    res = self.stage1.synthesize_unit(
                        u_scope, u, u_toolkit, gate, mode=mode, direct_only=(attempt > 0),
                    )
                    if attempt > 0:
                        res.asset.agent_metadata["unit_isolated_retried"] = True
                    return res
                except GatewayRequestError:
                    raise
                except Exception as exc:
                    last_exc = exc
                    if attempt == 0:
                        logger.warning(
                            "[FeatureRunner] [%s] 单元 %s (%s) 首轮执行异常，隔离重试 1 次 (direct_only=True): %s",
                            facts.entry.entry_title, u.unit_id, u.unit_name, exc,
                        )
                        continue
                    logger.warning(
                        "[FeatureRunner] [%s] 单元 %s (%s) 隔离重试仍失败，标记失败直落 drafts/: %s",
                        facts.entry.entry_title, u.unit_id, u.unit_name, exc,
                    )

            err_msg = f"单元 {u.unit_id} ({u.unit_name}) 执行异常: {last_exc}"
            finding = CriticFinding(code="UNIT_EXECUTION_FAILED", message=err_msg)
            failed_rep = CriticReport(passed=False, issues=[err_msg], findings=[finding], grounding_score=0.0)
            failed_asset = FeatureAsset(
                feature_name=u.unit_name,
                menu_path=facts.entry.route_path,
                api_endpoint=u_scope.net_summary,
                agent_metadata={
                    "mode": mode,
                    "stage1_mode": "single",
                    "critic_passed": False,
                    "critic_first_pass": False,
                    "critic_history": [
                        {
                            "turn": 0,
                            "stage": "STAGE1_SRS",
                            "passed": False,
                            "issues": [err_msg],
                            "findings": [finding.model_dump()],
                        }
                    ],
                    "semantic_critic_mode": gate.semantic_critic,
                    "unit_isolated_retried": True,
                    "observed_files": sorted(last_ledger.get_observed_files()) if last_ledger else [],
                },
            )
            return UnitSrsResult(unit_plan=u, asset=failed_asset, critic=failed_rep, scope=u_scope, ledger=last_ledger)

        with ThreadPoolExecutor(max_workers=min(self.progressive_policy.max_unit_workers, len(plan.units))) as pool:
            futs = [pool.submit(contextvars.copy_context().run, _exec_one, idx) for idx in range(len(plan.units))]
            return [fut.result() for fut in futs]

    def run(
        self,
        entry: ClientEntry,
        context_builder: ContextBuilder,
        *,
        mode: str = "full",
        facts: Optional[PageFacts] = None,
        on_progressive_plan: Optional[ProgressivePlanCallback] = None,
    ) -> Tuple[FeatureAsset, CriticReport]:
        """Flat 5-stage orchestration: Context -> Plan -> Stage 1 -> Reduce -> Stage 2."""
        eff_facts = facts if facts is not None else context_builder.extract_page_facts(entry)
        plan = self.planner.plan(eff_facts, context_builder.projector, max_steps=self.max_steps)

        if plan.is_progressive:
            logger.info(
                "[FeatureRunner] [%s] S1 拆解为 %d 个业务动作单元: %s",
                eff_facts.entry.entry_title,
                len(plan.units),
                " | ".join(f"{u.unit_id}:{u.unit_name}({len(u.route_ids)}路由/{len(u.action_ids)}按钮)" for u in plan.units),
            )
            if on_progressive_plan is not None:
                try:
                    on_progressive_plan(plan.fact_index_markdown, plan)
                except Exception as exc:
                    logger.warning("[FeatureRunner] [%s] on_progressive_plan 回调异常，已忽略: %s", eff_facts.entry.entry_title, exc)

        gate = VerificationGate(
            self.verifier_provider,
            semantic_critic=self.semantic_critic,
            include_user_rules=self.include_user_rules,
        )
        unit_results = self._run_stage1_units(eff_facts, plan, context_builder, gate, mode=mode)
        asset, critic, shared_msgs = AssetMerger.merge_and_hydrate(
            eff_facts, plan, unit_results, context_builder.formatter
        )
        retried_cnt = sum(1 for ur in unit_results if (ur.asset.agent_metadata or {}).get("unit_isolated_retried"))
        if retried_cnt > 0:
            asset.agent_metadata["unit_isolated_retries"] = retried_cnt

        if mode == "full" and critic.passed:
            self.stage2.run(
                asset, eff_facts, plan, unit_results, gate, critic=critic, shared_messages=shared_msgs
            )
        return asset, critic


__all__ = [
    "FeatureRunner",
    "ProgressivePlanCallback",
]
