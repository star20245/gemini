"""FeatureInvestigator orchestrating SourceLedger, AgentLoop, Critic, SemanticVerifier, Progressive Disclosure, and Stage 2."""
from __future__ import annotations

import contextvars
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

from ..config import ProgressivePolicy
from ..context.formatter import is_write_slice
from ..context.models import PageFacts, UnitScope
from ..context.rules import format_rules_prompt, load_rules, match_rules
from ..entities import (
    BehaviorUnitPlan,
    FeatureAsset,
    FeaturePatchOutput,
    PageBehaviorPlan,
    SrsDraftOutput,
    Stage2TestCasesOutput,
    apply_feature_patch,
)
from ..llm.provider import GatewayRequestError, IModelProvider, llm_call_stage
from ..llm.schema import format_validation_error
from ..utils import clamp_budget
from .critic import CriticFinding, CriticReport, find_missing_ui_actions, verify_asset
from .ledger import SourceLedger
from .loop import AgentLoop, GateResult
from .merger import AssetMerger
from .planner import ProgressivePlanner
from .prompts import (
    SRS_SYSTEM_PROMPT,
    SRS_TRUNCATION_RETRY_PROMPT,
    STAGE2_FOLLOWUP_PROMPT,
    render_stage1_user_prompt,
    render_stage2_prompt,
    serialize_srs_for_stage2,
)
from .tools import LocalCodeGraphToolkit
from .verifier import SemanticEvidenceVerifier, SemanticVerificationResult

logger = logging.getLogger(__name__)
ProgressivePlanCallback = Callable[[str, PageBehaviorPlan], None]

_CODE_DISCOVERY_CODES = frozenset({
    "UNOBSERVED_ANCHOR",
    "ANCHOR_LINE_UNOBSERVED",
    "ANCHOR_LINE_OUT_OF_RANGE",
    "MISSING_SOURCE_ANCHOR",
    "HIGH_ANOMALY_ALL_INFERRED",
    "EMPTY_RULES",
})


class FeatureInvestigator:
    """High-level entry investigator wiring SourceLedger, Tools, AgentLoop, Critic, SemanticVerifier, and Stage 2."""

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
        self.planner = ProgressivePlanner(provider, self.progressive_policy)

    @staticmethod
    def _apply_verification_tiers(
        asset: FeatureAsset,
        sem: Optional[SemanticVerificationResult],
    ) -> None:
        verdict_map = {
            (v.rule_id or "").strip().upper(): v.verdict
            for v in (sem.verdicts if sem else [])
        }
        for idx, rule in enumerate(asset.business_rules, 1):
            rid = (rule.rule_id or f"BR_{idx:03d}").strip().upper()
            if (rule.anchor and rule.anchor.grounding == "inferred") or "契约推演" in (rule.code_anchor or ""):
                rule.verification_tier = "INFERRED"
            elif verdict_map.get(rid) == "SUPPORTED":
                rule.verification_tier = "SEMANTIC"
            else:
                rule.verification_tier = "ANCHOR"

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
        return self.planner.should_decompose(facts, context_builder, max_steps=self.max_steps)

    def _investigate_progressive(
        self,
        facts: PageFacts,
        toolkit: LocalCodeGraphToolkit,
        context_builder: Any,
        *,
        mode: str = "full",
        on_progressive_plan: Optional[ProgressivePlanCallback] = None,
    ) -> Optional[Tuple[FeatureAsset, CriticReport]]:
        plan, fact_index = self.planner.decompose_behavior_units(facts, context_builder)
        if plan is None or len(plan.units) < 2:
            return None

        logger.info(
            "[Progressive] [%s] S1 拆解为 %d 个业务动作单元: %s",
            facts.entry.entry_title,
            len(plan.units),
            " | ".join(f"{u.unit_id}:{u.unit_name}({len(u.route_ids)}路由)" for u in plan.units),
        )
        if on_progressive_plan is not None:
            try:
                on_progressive_plan(fact_index, plan)
            except Exception as exc:
                logger.warning(
                    "[Progressive] [%s] on_progressive_plan 回调异常，已忽略: %s",
                    facts.entry.entry_title,
                    exc,
                )

        def _run_unit(u_idx: int) -> Tuple[BehaviorUnitPlan, FeatureAsset, CriticReport, UnitScope, SourceLedger]:
            u = plan.units[u_idx]
            siblings = "; ".join(f"{s.unit_id}:{s.unit_name}" for j, s in enumerate(plan.units) if j != u_idx)
            u_scope = context_builder.project_unit(
                facts,
                u,
                is_unit_scoped=True,
                shared_context=plan.shared_context,
                sibling_summary=siblings,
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
                    return u, u_asset, u_rep, u_scope, u_ledger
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

        unit_results: List[Tuple[BehaviorUnitPlan, FeatureAsset, CriticReport]] = []
        unit_runtime: List[Tuple[UnitScope, SourceLedger]] = []
        with ThreadPoolExecutor(max_workers=min(self.progressive_policy.max_unit_workers, len(plan.units))) as pool:
            futs = [
                (plan.units[idx], pool.submit(contextvars.copy_context().run, _run_unit, idx))
                for idx in range(len(plan.units))
            ]
            for u_plan, fut in futs:
                try:
                    u_p, u_a, u_r, u_c, u_l = fut.result()
                    unit_results.append((u_p, u_a, u_r))
                    unit_runtime.append((u_c, u_l))
                except GatewayRequestError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "[Progressive] [%s] 动作单元 %s (%s) 执行失败，安全回退单轨模式: %s",
                        facts.entry.entry_title, u_plan.unit_id, u_plan.unit_name, exc,
                    )
                    return None

        for _, u_asset, _ in unit_results:
            for obs in (u_asset.agent_metadata or {}).get("observed_files") or []:
                toolkit.ledger.register(obs, origin="tool")

        merged_asset, merged_critic = AssetMerger.merge_unit_assets(facts, unit_results, plan)
        merged_asset, merged_critic = self._heal_s4_missing_ui_buttons(facts, plan, unit_results, unit_runtime, merged_asset, merged_critic)
        retried_cnt = sum(1 for _, ua, _ in unit_results if (ua.agent_metadata or {}).get("unit_isolated_retried"))
        if retried_cnt > 0:
            merged_asset.agent_metadata["unit_isolated_retries"] = retried_cnt
        return merged_asset, merged_critic

    def _heal_s4_missing_ui_buttons(
        self,
        facts: PageFacts,
        plan: PageBehaviorPlan,
        unit_results: List[Tuple[BehaviorUnitPlan, FeatureAsset, CriticReport]],
        unit_runtime: List[Tuple[UnitScope, SourceLedger]],
        merged_asset: FeatureAsset,
        merged_critic: CriticReport,
    ) -> Tuple[FeatureAsset, CriticReport]:
        """Attempt 1-shot targeted FeaturePatchOutput heal when S4 only fails on <=8 MISSING_UI_BUTTON items."""
        if merged_critic.passed or self.max_critic_retries <= 0 or not all(u_rep.passed for _, _, u_rep in unit_results):
            return merged_asset, merged_critic
        issue_codes = {f.code for f in merged_critic.findings if f.severity == "ISSUE"}
        if issue_codes != {"MISSING_UI_BUTTON"}:
            return merged_asset, merged_critic
        missing_actions = find_missing_ui_actions(merged_asset, facts)
        if not (0 < len(missing_actions) <= 8):
            return merged_asset, merged_critic

        target_map = AssetMerger.map_missing_actions_to_units(missing_actions, plan, facts)
        targets = sorted(target_map.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:2]
        updated = list(unit_results)
        healed_any = False

        for u_idx, acts in targets:
            u_plan, u_asset, _ = updated[u_idx]
            u_scope, u_ledger = unit_runtime[u_idx]
            if not u_asset.sub_use_cases:
                continue
            uc_lines = "\n".join(
                f"- `{uc.use_case_name}` ({uc.scene_type}) 已有按钮: {', '.join(b.name for b in uc.buttons) or '无'}"
                for uc in u_asset.sub_use_cases
            )
            miss_lines = "\n".join(
                f"- 「{a.name.strip()}」"
                + (f" 容器={a.container}" if (a.container or "").strip() else "")
                + (f" handler={a.handler}" if (a.handler or "").strip() else "")
                + (f" api={a.api_ref}" if (a.api_ref or "").strip() else "")
                + (f" 源码={a.source_file}:{a.source_line}" if a.source_line else "")
                for a in acts
            )
            heal_user = (
                f"### [S4 按钮局部补齐 · 单元 {u_plan.unit_id}:{u_plan.unit_name}]\n"
                f"当前已有子用例：\n{uc_lines}\n\n"
                f"以下源码确认可见按钮在合并门禁中被遗漏，请严格沿用原名将其补入最匹配的已有子用例 `buttons` 表（严禁修改或删除无关字段）：\n"
                f"{miss_lines}\n\n"
                f"参考本单元已观察源码片段（截断）：\n{(u_scope.source_corpus or '')[:12000]}"
            )
            heal_msgs = [
                {"role": "system", "content": "你是严谨的需求规格修补助手。仅返回合法的 FeaturePatchOutput JSON（只填 `upsert_sub_use_cases`，每个子用例只需写 `use_case_name` 和需补齐的 `buttons`），严禁编造源码不存在的行为。"},
                {"role": "user", "content": heal_user},
            ]
            try:
                with llm_call_stage("PATCH"):
                    turn = self.provider.chat_turn(
                        heal_msgs, temperature=0.1, reasoning_effort="none", response_schema=FeaturePatchOutput,
                    )
                if turn.truncated or not isinstance(turn.parsed_dict, dict):
                    continue
                patch_obj = FeaturePatchOutput.model_validate(turn.parsed_dict)
                if not patch_obj.upsert_sub_use_cases:
                    continue
                patched, changed_rules, body_changed = apply_feature_patch(u_asset, patch_obj)
                healed = AssetMerger.merge_healed_sub_use_case_buttons(u_asset, patched)
                if len(find_missing_ui_actions(healed, u_scope, actions=acts)) >= len(acts):
                    continue
                healed_rep = verify_asset(healed, u_scope, u_ledger, require_test_cases=False, is_unit_scope=True)
                if healed_rep.passed and self.semantic_critic != "off":
                    sem = SemanticEvidenceVerifier.verify(
                        healed, u_ledger, self.verifier_provider,
                        mode=self.semantic_critic, supplemental_context=u_scope.supplemental_context,
                        route_path=facts.entry.route_path, component_path=facts.entry.component_path,
                        include_user_rules=self.include_user_rules,
                        changed_rule_ids=changed_rules, recheck_body=body_changed,
                    )
                    healed_rep.merge(sem.findings)
                if not healed_rep.passed:
                    logger.warning("[Progressive] [%s] S4 局部补齐未通过单元门禁，放弃补丁: %s", facts.entry.entry_title, healed_rep.issues[:2])
                    continue
                healed.agent_metadata = dict(u_asset.agent_metadata or {})
                healed.agent_metadata["patch_retries"] = int(healed.agent_metadata.get("patch_retries") or 0) + 1
                healed.agent_metadata["s4_button_healed"] = True
                updated[u_idx] = (u_plan, healed, healed_rep)
                healed_any = True
            except GatewayRequestError:
                raise
            except Exception as exc:
                logger.warning("[Progressive] [%s] S4 按钮局部自愈异常，保留原始合并结果: %s", facts.entry.entry_title, exc)

        if not healed_any:
            return merged_asset, merged_critic
        remerged_asset, remerged_critic = AssetMerger.merge_unit_assets(facts, updated, plan)
        remerged_asset.agent_metadata["s4_button_heal_applied"] = True
        return remerged_asset, remerged_critic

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
        if case_budget is not None:
            s2_prompt = render_stage2_prompt(case_budget[0], case_budget[1], unit_scope)
        else:
            s2_prompt = STAGE2_FOLLOWUP_PROMPT

        if sum(len(str(m.get("content") or "")) for m in loop_messages) <= 140_000:
            s2_msgs = list(loop_messages) + [{"role": "user", "content": s2_prompt}]
        else:
            s2_msgs = [
                {
                    "role": "system",
                    "content": "你是资深 QA 测试架构师，请基于已核实的 SRS 需求规格与业务规则输出结构化测试用例 JSON。",
                },
                {
                    "role": "user",
                    "content": f"### [已核实 SRS 规格]\n{serialize_srs_for_stage2(asset)}\n\n{s2_prompt}",
                },
            ]

        s2_last_err = ""
        s2_effort: Optional[str] = None
        for attempt in range(2):
            s2_turn = None
            try:
                with llm_call_stage("STAGE2"):
                    s2_turn = self.provider.chat_turn(
                        s2_msgs,
                        temperature=0.2,
                        reasoning_effort=s2_effort,
                        response_schema=Stage2TestCasesOutput,
                    )
                if s2_turn.truncated:
                    s2_effort = "none"
                    raise ValueError("Stage2 输出截断")
                if not isinstance(s2_turn.parsed_dict, dict):
                    raise ValueError("Stage2 输出非合法 JSON")

                asset.test_cases = list(
                    Stage2TestCasesOutput.model_validate(s2_turn.parsed_dict).test_cases
                )
                s2_issues = [
                    f
                    for f in verify_asset(asset, scope, ledger, require_test_cases=True).findings
                    if f.stage == "STAGE2_CASES" and f.severity == "ISSUE"
                ]
                if not s2_issues:
                    s2_last_err = ""
                    break

                s2_last_err = "; ".join(f.message for f in s2_issues)
                if attempt == 0:
                    s2_msgs.extend([
                        s2_turn.raw_assistant_msg or {"role": "assistant", "content": s2_turn.content},
                        {
                            "role": "user",
                            "content": (
                                "用例门禁未通过，请修正以下问题并重新输出 JSON：\n"
                                + "\n".join(f"- {f.message}" for f in s2_issues)
                            ),
                        },
                    ])
                else:
                    critic.merge(s2_issues)
            except GatewayRequestError:
                raise
            except Exception as exc:
                err = format_validation_error(
                    exc,
                    raw_data=getattr(s2_turn, "parsed_dict", None),
                    root_model=Stage2TestCasesOutput,
                    max_groups=4,
                    max_chars=500,
                )
                s2_last_err = err
                if attempt == 0:
                    if s2_turn is not None and not s2_turn.truncated:
                        s2_msgs.append(AgentLoop._compact_assistant_msg(s2_turn.content))
                    s2_msgs.append({
                        "role": "user",
                        "content": f"Stage2 JSON Schema 校验失败，请严格按上述字段名修正后重新输出合法 JSON：\n{err}",
                    })

        if not asset.test_cases:
            critic.merge([
                CriticFinding(
                    code="STAGE2_EMPTY_CASES",
                    stage="STAGE2_CASES",
                    message=f"Stage2 未能产出合法测试用例: {s2_last_err or '空列表'}",
                )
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
                eff_facts,
                toolkit,
                context_builder,
                mode=mode,
                on_progressive_plan=on_progressive_plan,
            )
            if prog is not None:
                return prog

        ledger: SourceLedger = toolkit.ledger
        loaded_rules = load_rules(ledger.project_root, include_user_rules=self.include_user_rules)
        writer_rules = match_rules(
            loaded_rules,
            role="writer",
            files=list(ledger.get_observed_files()),
            source_corpus=scope.source_corpus,
            route_path=scope.entry.route_path,
            component_path=scope.entry.component_path,
        )
        writer_block = format_rules_prompt(writer_rules, role="writer")

        has_high = any(a.severity == "HIGH" for a in scope.anomalies)
        has_med = any(a.severity == "MEDIUM" for a in scope.anomalies)
        has_trunc = any(a.code == "ANOMALY_TRUNCATED_SOURCE" for a in scope.anomalies)
        trunc_hits = max(0, int(scope.truncated_snippet_count))
        unread_idx_hits = max(0, int(scope.unread_index_count))
        heavy_low = (has_trunc and (trunc_hits >= 1 or len(scope.backend_slices) >= 3)) or unread_idx_hits >= 2

        raw_explore = 0 if self.max_steps == 1 else (self.max_steps - 1)
        if has_high:
            explore_budget = raw_explore
        elif unread_idx_hits >= 2 and raw_explore > 0:
            explore_budget = clamp_budget(
                1 + (unread_idx_hits + 2) // 3,
                hard_cap=raw_explore,
                policy_cap=4,
                floor=2,
            )
        elif has_med or heavy_low:
            explore_budget = min(raw_explore, 2)
        else:
            explore_budget = min(raw_explore, 1)

        start_with_tools = False if _retry_direct else bool(explore_budget > 0 and (has_high or has_med or heavy_low))
        critic_budget = 0 if self.max_steps == 1 else self.max_critic_retries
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

        def _hydrate_entry_defaults(asset: FeatureAsset) -> FeatureAsset:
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

        def patch_merger(prev_draft: SrsDraftOutput, patch_obj: FeaturePatchOutput) -> SrsDraftOutput:
            base_asset: FeatureAsset = state["asset"] or _hydrate_entry_defaults(prev_draft.to_feature_asset())
            merged, changed_rules, body_changed = apply_feature_patch(base_asset, patch_obj)
            has_unconsumed = state["changed_rules"] is not None
            state["asset"] = merged
            state["changed_rules"] = set(state["changed_rules"] or ()) | changed_rules
            state["body_changed"] = bool((state["body_changed"] if has_unconsumed else False) or body_changed)
            state["from_patch"] = True
            state["patch_retries"] += 1
            return SrsDraftOutput.model_validate(merged.model_dump())

        def gate(draft_obj: SrsDraftOutput, turn_no: int) -> GateResult:
            from_patch = bool(state["from_patch"])
            state["from_patch"] = False
            if from_patch and state["asset"] is not None:
                asset = state["asset"]
            else:
                asset = _hydrate_entry_defaults(draft_obj.to_feature_asset())
                state["sem"] = None
                state["changed_rules"] = None
                state["body_changed"] = True

            rep = verify_asset(asset, scope, ledger, require_test_cases=False, is_unit_scope=bool(_unit_scope or scope.is_unit_scoped))
            sem: Optional[SemanticVerificationResult] = None
            if rep.passed and self.semantic_critic != "off":
                sem = SemanticEvidenceVerifier.verify(
                    asset,
                    ledger,
                    self.verifier_provider,
                    mode=self.semantic_critic,
                    supplemental_context=scope.supplemental_context,
                    rules=loaded_rules,
                    route_path=scope.entry.route_path,
                    component_path=scope.entry.component_path,
                    include_user_rules=self.include_user_rules,
                    previous_result=state["sem"],
                    changed_rule_ids=state["changed_rules"],
                    recheck_body=bool(state["body_changed"]),
                )
                rep.merge(sem.findings)
                state["sem"] = sem
                state["changed_rules"] = None
                state["body_changed"] = True

            self._apply_verification_tiers(asset, sem or state["sem"])
            state["asset"] = asset

            active_sem = sem or state["sem"]
            rec = {
                "turn": turn_no,
                "stage": "STAGE1_SRS",
                "passed": rep.passed,
                "grounding_score": rep.grounding_score,
                "semantic_verified_ratio": active_sem.verified_ratio if active_sem else None,
                "issues": list(rep.issues),
                "warnings": list(rep.warnings),
                "findings": [f.model_dump() for f in rep.findings],
            }
            if rep.passed:
                return GateResult(passed=True, record=rec, payload=rep)

            has_code_gap = any(
                f.severity == "ISSUE" and f.code in _CODE_DISCOVERY_CODES
                for f in rep.findings
            )
            has_sem_issue = any(
                f.severity == "ISSUE" and f.code in ("SEMANTIC_CONTRADICTION", "SEMANTIC_BODY_CONTRADICTION")
                for f in rep.findings
            )
            retry_kind: Literal["evidence", "semantic", "default"] = "semantic" if has_sem_issue else "evidence"
            need_tools = bool(has_code_gap or (has_sem_issue and not (sem and sem.contradicted_excerpts)))

            fb = "### [Critic 门禁驳回 - 请修正以下问题]\n" + "\n".join(f"- {iss}" for iss in rep.issues)
            if sem and sem.contradicted_excerpts:
                fb += (
                    "\n\n#### [盲审器核对到的磁盘源码原文（可直接据此修正，无需重复读取）]\n"
                    + "\n".join(list(sem.contradicted_excerpts.values())[:3])
                )
            if sem and sem.unverifiable_clauses:
                fb += (
                    "\n\n#### [未证实子句缺口]\n"
                    + "\n".join(f"- {k}: {'; '.join(v)}" for k, v in list(sem.unverifiable_clauses.items())[:5])
                )
            if asset.business_rules:
                if need_tools:
                    fb += (
                        "\n\n【补查后增量修正】请先调用工具补齐缺失文件/行号源码，"
                        "然后仅返回需要修改或删除的局部补丁 JSON（upsert_business_rules / remove_rule_ids / upsert_sub_use_cases）。"
                    )
                else:
                    fb += (
                        "\n\n【增量修正模式】请只返回需要修改或删除的局部补丁 JSON"
                        "（upsert_business_rules / remove_rule_ids / upsert_sub_use_cases），严禁重复输出未改动的条目。"
                    )
            return GateResult(
                passed=False,
                feedback=fb,
                allow_tools=need_tools,
                retry_kind=retry_kind,
                record=rec,
                payload=rep,
            )

        loop = AgentLoop(
            self.provider,
            toolkit.build_registry(),
            SrsDraftOutput,
            gate,
            max_tool_turns=explore_budget,
            max_gate_retries=critic_budget,
            require_initial_tool=has_high and explore_budget > 0,
            start_with_tools=start_with_tools,
            patch_schema=FeaturePatchOutput,
            patch_merger=patch_merger,
            can_use_patch=lambda out: bool(state["asset"] and state["asset"].business_rules),
            is_empty_output=lambda out: not getattr(out, "sub_use_cases", None) and not getattr(out, "business_rules", None),
            truncation_retry_prompt=SRS_TRUNCATION_RETRY_PROMPT,
        )
        loop_res = loop.run(SRS_SYSTEM_PROMPT, init_prompt, disable_initial_reasoning=_retry_direct)
        asset: FeatureAsset = state["asset"] or loop_res.output.to_feature_asset()  # type: ignore[union-attr]
        critic: CriticReport = (
            loop_res.gate_result.payload
            if loop_res.gate_result
            else CriticReport(passed=False, issues=["缺少门禁报告"])
        )

        if mode == "full" and critic.passed and not asset.test_cases:
            self._run_stage2(
                asset,
                scope,
                ledger,
                critic,
                loop_res.messages,
                case_budget=_case_budget,
                unit_scope=_unit_scope,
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
            "semantic_critic_mode": self.semantic_critic,
            "semantic_verified_ratio": sem.verified_ratio if sem else None,
            "semantic_verdicts": [v.model_dump() for v in sem.verdicts] if sem else [],
            "critic_issues": list(critic.issues),
            "critic_warnings": list(critic.warnings),
            "rule_lint": dict(critic.rule_lint_summary),
            "applied_rules": applied_all,
        }
        return asset, critic


__all__ = [
    "FeatureInvestigator",
    "ProgressivePlanCallback",
]
