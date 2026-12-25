"""FeatureInvestigator wiring ExecutionPlanner, SrsSynthesizer, VerificationGate, AssetMerger, and Stage 2."""
from __future__ import annotations

import contextvars
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..config import ProgressivePolicy
from ..context.formatter import is_write_slice
from ..context.models import PageFacts, UnitScope
from ..entities import BehaviorUnitPlan, FeatureAsset, Stage2TestCasesOutput
from ..llm.provider import GatewayRequestError, IModelProvider, llm_call_stage
from ..llm.schema import format_validation_error
from .critic import CriticFinding, CriticReport
from .gate import VerificationGate
from .ledger import SourceLedger
from .loop import AgentLoop
from .merger import AssetMerger
from .models import ExecutionPlan, UnitSrsResult
from .planner import ExecutionPlanner
from .prompts import STAGE2_FOLLOWUP_PROMPT, render_stage2_prompt, serialize_srs_for_stage2
from .stage1 import SrsSynthesizer
from .tools import LocalCodeGraphToolkit

logger = logging.getLogger(__name__)
ProgressivePlanCallback = Callable[[str, ExecutionPlan], None]


class FeatureInvestigator:
    """Entry investigator orchestrating Plan -> Stage 1 -> Reduce -> Stage 2 (transitional facade until M5 FeatureRunner)."""

    def __init__(
        self,
        provider: IModelProvider,
        *,
        max_steps: int = 5,
        max_critic_retries: int = 1,
        semantic_critic: str = "strict",
        verifier_provider: Optional[IModelProvider] = None,
        include_user_rules: Optional[bool] = None,
        progressive_policy: Optional[ProgressivePolicy] = None,
    ) -> None:
        self.provider = provider
        self.verifier_provider = verifier_provider or provider
        self.max_steps = max(1, int(max_steps))
        self.max_critic_retries = max(0, int(max_critic_retries))
        normalized_sem = (semantic_critic or "strict").strip().lower()
        self.semantic_critic = normalized_sem if normalized_sem in ("strict", "warn", "off") else "strict"
        self.include_user_rules = include_user_rules
        self.progressive_policy = progressive_policy or ProgressivePolicy()
        self.planner = ExecutionPlanner(provider, self.progressive_policy)
        self.stage1 = SrsSynthesizer(
            provider,
            max_steps=self.max_steps,
            max_critic_retries=self.max_critic_retries,
            include_user_rules=self.include_user_rules,
        )

    @staticmethod
    def _facts_from_scope(scope: UnitScope) -> PageFacts:
        return PageFacts(
            entry=scope.entry,
            ui_rules=scope.ui_rules,
            network_calls=scope.network_calls,
            backend_slices=scope.backend_slices,
            anomalies=scope.anomalies,
            unresolved_api_imports=scope.unresolved_api_imports,
            dict_context_text=scope.dict_context_text,
            unresolved_dict_codes=scope.unresolved_dict_codes,
            referenced_dict_codes=scope.referenced_dict_codes,
            known_roles=scope.known_roles,
            roles_text=scope.roles_text,
            menu_breadcrumb=scope.menu_breadcrumb,
            menu_code=scope.menu_code,
            net_summary=scope.net_summary,
            route_normalizer=scope.route_normalizer,
        )

    def _should_decompose(self, facts: PageFacts, context_builder: Optional[Any]) -> bool:
        projector = getattr(context_builder, "projector", None)
        return self.planner.should_decompose(facts, projector, max_steps=self.max_steps)

    def _investigate_progressive(
        self,
        facts: PageFacts,
        toolkit: LocalCodeGraphToolkit,
        context_builder: Any,
        *,
        mode: str = "full",
        on_progressive_plan: Optional[ProgressivePlanCallback] = None,
    ) -> Optional[Tuple[FeatureAsset, CriticReport]]:
        plan = self.planner.plan(facts, context_builder.projector, max_steps=self.max_steps)
        if not plan.is_progressive or len(plan.units) < 2:
            return None

        logger.info(
            "[Progressive] [%s] S1 拆解为 %d 个业务动作单元: %s",
            facts.entry.entry_title,
            len(plan.units),
            " | ".join(f"{u.unit_id}:{u.unit_name}({len(u.route_ids)}路由)" for u in plan.units),
        )
        if on_progressive_plan is not None:
            try:
                on_progressive_plan(plan.fact_index_markdown, plan)
            except Exception as exc:
                logger.warning("[Progressive] [%s] on_progressive_plan 回调异常，已忽略: %s", facts.entry.entry_title, exc)

        def _run_unit(u_idx: int) -> UnitSrsResult:
            u = plan.units[u_idx]
            siblings = "; ".join(f"{s.unit_id}:{s.unit_name}" for j, s in enumerate(plan.units) if j != u_idx)
            u_scope = context_builder.project_unit(
                facts, u, is_unit_scoped=True, shared_context=plan.shared_context, sibling_summary=siblings,
            )
            write_cnt = sum(1 for s in u_scope.backend_slices if is_write_slice(s))
            unit_max = max(4, min(12, write_cnt + 4))
            unit_min = max(3, min(unit_max - 2, (write_cnt + 1) // 2 + 2))
            for unit_attempt in range(2):
                u_ledger = SourceLedger.from_unit_scope(
                    u_scope,
                    project_root=context_builder.project_root,
                    client_root=context_builder.client_root,
                    repo_index=context_builder.repo_index,
                    graph_store=context_builder.graph_store,
                )
                u_toolkit = LocalCodeGraphToolkit(
                    project_root=context_builder.project_root,
                    client_root=context_builder.client_root,
                    repo_index=context_builder.repo_index,
                    client_index=context_builder.client_index,
                    graph_store=context_builder.graph_store,
                    ledger=u_ledger,
                    focus_dir=toolkit.focus_dir,
                )
                try:
                    u_asset, u_rep = self.investigate(
                        u_scope,
                        u_toolkit,
                        mode=mode,
                        context_builder=None,
                        _allow_decompose=False,
                        _case_budget=(unit_min, unit_max),
                        _unit_scope=u.unit_name,
                        _retry_direct=(unit_attempt > 0),
                    )
                    if unit_attempt > 0:
                        u_asset.agent_metadata["unit_isolated_retried"] = True
                    return UnitSrsResult(unit_plan=u, asset=u_asset, critic=u_rep, scope=u_scope, ledger=u_ledger)
                except GatewayRequestError:
                    raise
                except Exception as exc:
                    if unit_attempt == 0:
                        logger.warning(
                            "[Progressive] [%s] 动作单元 %s (%s) 首轮执行异常，执行单单元隔离重试（直出+降思考）: %s",
                            facts.entry.entry_title, u.unit_id, u.unit_name, exc,
                        )
                        continue
                    raise
            raise RuntimeError(f"动作单元 {u.unit_id} 重试耗尽")

        unit_results: List[UnitSrsResult] = []
        with ThreadPoolExecutor(max_workers=min(self.progressive_policy.max_unit_workers, len(plan.units))) as pool:
            futs = [
                (plan.units[idx], pool.submit(contextvars.copy_context().run, _run_unit, idx))
                for idx in range(len(plan.units))
            ]
            for u_plan, fut in futs:
                try:
                    unit_results.append(fut.result())
                except GatewayRequestError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "[Progressive] [%s] 动作单元 %s (%s) 执行失败，安全回退单轨模式: %s",
                        facts.entry.entry_title, u_plan.unit_id, u_plan.unit_name, exc,
                    )
                    return None

        for ur in unit_results:
            for obs in (ur.asset.agent_metadata or {}).get("observed_files") or []:
                toolkit.ledger.register(obs, origin="tool")

        merged_asset, merged_critic, _ = AssetMerger.merge_and_hydrate(
            facts, plan, unit_results, formatter=context_builder.formatter
        )
        retried_cnt = sum(1 for ur in unit_results if (ur.asset.agent_metadata or {}).get("unit_isolated_retried"))
        if retried_cnt > 0:
            merged_asset.agent_metadata["unit_isolated_retries"] = retried_cnt
        return merged_asset, merged_critic

    def _run_stage2(
        self,
        asset: FeatureAsset,
        scope: UnitScope,
        ledger: SourceLedger,
        critic: CriticReport,
        loop_messages: List[Dict[str, Any]],
        *,
        case_budget: Optional[Tuple[int, int]],
        unit_scope: str,
    ) -> None:
        s2_prompt = render_stage2_prompt(case_budget[0], case_budget[1], unit_scope) if case_budget is not None else STAGE2_FOLLOWUP_PROMPT
        if sum(len(str(m.get("content") or "")) for m in loop_messages) <= 140_000:
            s2_msgs = list(loop_messages) + [{"role": "user", "content": s2_prompt}]
        else:
            s2_msgs = [
                {"role": "system", "content": "你是资深 QA 测试架构师，请基于已核实的 SRS 需求规格与业务规则输出结构化测试用例 JSON。"},
                {"role": "user", "content": f"### [已核实 SRS 规格]\n{serialize_srs_for_stage2(asset)}\n\n{s2_prompt}"},
            ]

        s2_last_err = ""
        s2_effort: Optional[str] = None
        for attempt in range(2):
            s2_turn = None
            try:
                with llm_call_stage("STAGE2"):
                    s2_turn = self.provider.chat_turn(
                        s2_msgs, temperature=0.2, reasoning_effort=s2_effort, response_schema=Stage2TestCasesOutput,
                    )
                if s2_turn.truncated:
                    s2_effort = "none"
                    raise ValueError("Stage2 输出截断")
                if not isinstance(s2_turn.parsed_dict, dict):
                    raise ValueError("Stage2 输出非合法 JSON")
                asset.test_cases = list(Stage2TestCasesOutput.model_validate(s2_turn.parsed_dict).test_cases)
                s2_issues = VerificationGate.evaluate_cases(asset, scope, ledger)
                if not s2_issues:
                    s2_last_err = ""
                    break
                s2_last_err = "; ".join(f.message for f in s2_issues)
                if attempt == 0:
                    s2_msgs.extend([
                        s2_turn.raw_assistant_msg or {"role": "assistant", "content": s2_turn.content},
                        {"role": "user", "content": "用例门禁未通过，请修正以下问题并重新输出 JSON：\n" + "\n".join(f"- {f.message}" for f in s2_issues)},
                    ])
                else:
                    critic.merge(s2_issues)
            except GatewayRequestError:
                raise
            except Exception as exc:
                err = format_validation_error(
                    exc, raw_data=getattr(s2_turn, "parsed_dict", None), root_model=Stage2TestCasesOutput, max_groups=4, max_chars=500,
                )
                s2_last_err = err
                if attempt == 0:
                    if s2_turn is not None and not s2_turn.truncated:
                        s2_msgs.append(AgentLoop._compact_assistant_msg(s2_turn.content))
                    s2_msgs.append({"role": "user", "content": f"Stage2 JSON Schema 校验失败，请严格按上述字段名修正后重新输出合法 JSON：\n{err}"})

        if not asset.test_cases:
            critic.merge([
                CriticFinding(code="STAGE2_EMPTY_CASES", stage="STAGE2_CASES", message=f"Stage2 未能产出合法测试用例: {s2_last_err or '空列表'}")
            ])

    def investigate(
        self,
        scope: UnitScope,
        toolkit: LocalCodeGraphToolkit,
        *,
        mode: str = "full",
        context_builder: Optional[Any] = None,
        facts: Optional[PageFacts] = None,
        on_progressive_plan: Optional[ProgressivePlanCallback] = None,
        _allow_decompose: bool = True,
        _case_budget: Optional[Tuple[int, int]] = None,
        _unit_scope: str = "",
        _retry_direct: bool = False,
    ) -> Tuple[FeatureAsset, CriticReport]:
        eff_facts = facts if facts is not None else self._facts_from_scope(scope)
        if _allow_decompose and self._should_decompose(eff_facts, context_builder):
            prog = self._investigate_progressive(
                eff_facts, toolkit, context_builder, mode=mode, on_progressive_plan=on_progressive_plan,
            )
            if prog is not None:
                return prog

        gate = VerificationGate(
            self.verifier_provider,
            semantic_critic=self.semantic_critic,
            include_user_rules=self.include_user_rules,
        )
        u_plan = BehaviorUnitPlan(
            unit_id=scope.unit_id or "U1",
            unit_name=_unit_scope or scope.unit_name or scope.entry.entry_title,
            route_ids=list(scope.route_ids),
            action_ids=list(scope.action_ids),
        )
        unit_res = self.stage1.synthesize_unit(
            scope, u_plan, toolkit, gate, mode=mode, direct_only=_retry_direct,
        )
        if mode == "full" and unit_res.critic.passed and not unit_res.asset.test_cases:
            self._run_stage2(
                unit_res.asset, scope, toolkit.ledger, unit_res.critic, unit_res.messages,
                case_budget=_case_budget, unit_scope=_unit_scope,
            )
        return unit_res.asset, unit_res.critic


__all__ = [
    "FeatureInvestigator",
    "ProgressivePlanCallback",
]
