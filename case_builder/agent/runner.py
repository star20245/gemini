"""Minimal ReAct AgentLoop and FeatureInvestigator (Explore -> Draft -> Gate + Patch -> Stage2)."""
from __future__ import annotations

import contextvars
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Literal, Optional, Set, Tuple, Type

from pydantic import BaseModel

from ..config import ProgressivePolicy
from ..context.formatter import is_write_slice
from ..context.models import EntryContext
from ..context.rules import format_rules_prompt, load_rules, match_rules
from ..llm.entities import (
    BehaviorUnitPlan, FeatureAsset, FeaturePatchOutput, PageBehaviorPlan,
    SrsDraftOutput, Stage2TestCasesOutput, apply_feature_patch,
)
from ..llm.provider import GatewayRequestError, IModelProvider, ToolCall, llm_call_stage
from ..llm.schema import format_validation_error
from ..utils import clamp_budget
from .critic import CriticFinding, CriticReport, verify_asset
from .ledger import SourceLedger
from .merger import AssetMerger
from .planner import ProgressivePlanner
from .prompts import (
    SRS_SYSTEM_PROMPT, STAGE2_FOLLOWUP_PROMPT, _S1_DECOMPOSE_SYSTEM_PROMPT,
    _SHARED_EXAMPLES, _build_stage2_prompt, serialize_srs_for_stage2,
)
from .tools import LocalCodeGraphToolkit, ToolRegistry
from .verifier import SemanticEvidenceVerifier, SemanticVerificationResult

logger = logging.getLogger(__name__)
ProgressivePlanCallback = Callable[[str, PageBehaviorPlan], None]

_CODE_DISCOVERY_CODES = frozenset({
    "UNOBSERVED_ANCHOR", "ANCHOR_LINE_UNOBSERVED", "ANCHOR_LINE_OUT_OF_RANGE",
    "MISSING_SOURCE_ANCHOR", "HIGH_ANOMALY_ALL_INFERRED", "EMPTY_RULES",
})


@dataclass
class GateResult:
    passed: bool
    feedback: str = ""
    allow_tools: bool = False
    retry_kind: Literal["evidence", "semantic", "default"] = "default"
    record: Dict[str, Any] = field(default_factory=dict)
    payload: Any = None


@dataclass
class LoopResult:
    output: Optional[BaseModel] = None
    gate_result: Optional[GateResult] = None
    gate_history: List[Dict[str, Any]] = field(default_factory=list)
    steps_taken: int = 0
    tool_turns: int = 0
    gate_retries: int = 0
    evidence_retries: int = 0
    semantic_retries: int = 0
    tool_history: List[str] = field(default_factory=list)
    messages: List[Dict[str, Any]] = field(default_factory=list)
    error_message: str = ""


class AgentLoop:
    """Clean, single-track ReAct loop: EXPLORE (tools) -> DRAFT/PATCH (json_schema) -> GATE -> FIX."""

    def __init__(
        self, provider: IModelProvider, tools: ToolRegistry, output_schema: Type[BaseModel],
        gate: Callable[[Any, int], GateResult], *, max_tool_turns: int = 3, max_gate_retries: int = 1,
        require_initial_tool: bool = False, start_with_tools: bool = True, max_calls_per_turn: int = 4,
        max_history_tool_chars: int = 14000, soft_tool_output_chars: int = 1800,
        patch_schema: Optional[Type[BaseModel]] = None, patch_merger: Optional[Callable[[Any, Any], Any]] = None,
        can_use_patch: Optional[Callable[[Any], bool]] = None,
    ) -> None:
        self.provider, self.tools, self.output_schema, self.gate = provider, tools, output_schema, gate
        self.max_tool_turns, self.max_gate_retries = max(0, int(max_tool_turns)), max(0, int(max_gate_retries))
        self.require_initial_tool, self.start_with_tools = require_initial_tool, start_with_tools
        self.max_calls_per_turn = max_calls_per_turn
        self.max_history_tool_chars = max(0, int(max_history_tool_chars))
        self.soft_tool_output_chars = max(200, int(soft_tool_output_chars))
        self.patch_schema, self.patch_merger, self.can_use_patch = patch_schema, patch_merger, can_use_patch

    @staticmethod
    def _compact_assistant_msg(content: str, limit: int = 2400) -> Dict[str, Any]:
        txt = (content or "").strip()
        return {"role": "assistant", "content": (txt[:limit] + "\n... [内容过长已折叠]" if len(txt) > limit else txt) or "[空响应]"}

    @staticmethod
    def _call_sig(tc: ToolCall) -> str:
        return f"{tc.name}:{json.dumps(tc.arguments, sort_keys=True, ensure_ascii=False)}"

    @staticmethod
    def _is_full_draft_dict(parsed: Dict[str, Any]) -> bool:
        return ("feature_name" in parsed and "business_rules" in parsed) and not any(k.startswith(("upsert_", "remove_")) for k in parsed)

    def run(
        self, system_prompt: str, user_prompt: str, *, initial_messages: Optional[List[Dict[str, Any]]] = None,
    ) -> LoopResult:
        messages = (
            list(initial_messages) + ([{"role": "user", "content": user_prompt}] if user_prompt else [])
            if initial_messages else
            [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}]
        )
        result = LoopResult(messages=messages)
        openai_tools = self.tools.to_openai_tools() if len(self.tools) > 0 else None
        eff_max_tool_turns = self.max_tool_turns
        phase: Literal["EXPLORE", "DRAFT"] = "EXPLORE" if (openai_tools and eff_max_tool_turns > 0 and self.start_with_tools) else "DRAFT"
        max_total_turns = max(3, eff_max_tool_turns + self.max_gate_retries * 4 + 4)
        seen_calls: Set[str] = set()
        cum_tool_chars = format_retries = 0
        patch_active = disable_reasoning_next = False

        for turn_no in range(1, max_total_turns + 1):
            result.steps_taken = turn_no
            if result.tool_turns >= eff_max_tool_turns:
                phase = "DRAFT"
            can_tools = phase == "EXPLORE" and openai_tools is not None
            use_patch = (not can_tools) and patch_active and self.patch_schema is not None and result.output is not None
            active_schema = self.patch_schema if use_patch else self.output_schema
            stage = "EXPLORE" if can_tools else ("PATCH" if use_patch else "SYNTHESIZE")
            effort_override = "none" if disable_reasoning_next else None
            disable_reasoning_next = False

            try:
                with llm_call_stage(stage):
                    turn = self.provider.chat_turn(
                        messages=messages, tools=openai_tools if can_tools else None,
                        tool_choice="auto" if can_tools else None, reasoning_effort=effort_override,
                        response_schema=None if can_tools else active_schema,
                    )
            except GatewayRequestError:
                raise
            except Exception as exc:
                format_retries += 1
                if format_retries > 1 or turn_no >= max_total_turns:
                    result.error_message = f"第 {turn_no} 步调用/解析失败: {exc}"
                    raise
                messages.append({"role": "user", "content": f"上轮响应异常 ({str(exc)[:300]})，请严格输出单个以 `{{` 开头的合法 JSON 对象。"})
                phase = "DRAFT"
                continue

            if turn.tool_calls:
                messages.append({
                    "role": "assistant", "content": turn.content,
                    "tool_calls": [
                        {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": json.dumps(c.arguments, ensure_ascii=False) if isinstance(c.arguments, dict) else str(c.arguments)}}
                        for c in turn.tool_calls
                    ],
                })
                if not can_tools:
                    messages.extend({"role": "tool", "tool_call_id": tc.id, "name": tc.name, "content": "[工具已禁用] 请直接输出以 `{` 开头的合法 JSON。"} for tc in turn.tool_calls)
                    phase = "DRAFT"
                    continue

                result.tool_turns += 1
                runnable: List[Tuple[int, ToolCall]] = []
                dup_idx: Set[int] = set()
                for idx, tc in enumerate(turn.tool_calls[:self.max_calls_per_turn]):
                    sig = self._call_sig(tc)
                    if sig in seen_calls:
                        dup_idx.add(idx)
                    else:
                        seen_calls.add(sig)
                        runnable.append((idx, tc))

                if len(runnable) >= 2:
                    with ThreadPoolExecutor(max_workers=min(4, len(runnable))) as pool:
                        futs = {idx: pool.submit(self.tools.execute, tc.name, tc.arguments) for idx, tc in runnable}
                        exec_map = {idx: f.result() for idx, f in futs.items()}
                else:
                    exec_map = {idx: self.tools.execute(tc.name, tc.arguments) for idx, tc in runnable}

                for idx, tc in enumerate(turn.tool_calls):
                    if idx >= self.max_calls_per_turn:
                        out = f"[已跳过] 超过单轮工具调用上限 ({self.max_calls_per_turn})"
                    elif idx in dup_idx:
                        out = f"[重复调用已跳过] {tc.name}"
                    else:
                        tres = exec_map[idx]
                        result.tool_history.append(f"Step{turn_no}:{tc.name}({tres.normalized_args or tc.arguments})")
                        out = tres.output
                    if self.max_history_tool_chars > 0 and cum_tool_chars >= self.max_history_tool_chars and len(out) > self.soft_tool_output_chars:
                        out = out[:self.soft_tool_output_chars] + "\n... (工具历史已达软预算，本条输出已截断)"
                    cum_tool_chars += len(out)
                    messages.append({"role": "tool", "tool_call_id": tc.id, "name": tc.name, "content": out})

                if result.tool_turns >= eff_max_tool_turns:
                    phase = "DRAFT"
                    messages.append({"role": "user", "content": "【直接输出模式】探索轮次已用尽，工具已关闭，请直接输出以 `{` 开头的完整合法 JSON。"})
                continue

            if turn.truncated:
                format_retries += 1
                messages.append({"role": "assistant", "content": "[上轮输出因 max_tokens 被截断，已丢弃]"})
                if format_retries > 1 or turn_no >= max_total_turns:
                    if use_patch and result.output is not None:
                        return result
                    result.error_message = "输出因 max_tokens 截断"
                    raise ValueError(result.error_message)
                messages.append({"role": "user", "content": "上轮输出被截断，请大幅精简各字段描述（保留 6~15 条核心原子规则），重新输出以 `{` 开头的完整合法 JSON。"})
                disable_reasoning_next, phase = True, "DRAFT"
                continue

            if turn.parsed_dict is None:
                if can_tools and self.require_initial_tool and result.tool_turns == 0 and turn_no < max_total_turns:
                    messages.extend([{"role": "assistant", "content": turn.content[:400]}, {"role": "user", "content": "存在高优先级源码盲区，请先调用只读工具核实源码。"}])
                    continue
                if can_tools:
                    messages.extend([{"role": "assistant", "content": turn.content[:400]}, {"role": "user", "content": "【直接输出模式】探索已结束，工具已关闭，请直接输出以 `{` 开头的完整合法 JSON。"}])
                    phase = "DRAFT"
                    continue
                format_retries += 1
                messages.append({"role": "assistant", "content": turn.content[:400]})
                if format_retries > 2 or turn_no >= max_total_turns:
                    if use_patch and result.output is not None:
                        return result
                    result.error_message = "响应正文不是合法 JSON 对象"
                    raise ValueError(result.error_message)
                messages.append({"role": "user", "content": "【格式纠偏】工具调用已关闭，请直接输出单个以 `{` 开头、`}` 结尾的合法 JSON 对象，严禁输出任何解释文本。"})
                continue

            is_patch_payload = bool(
                patch_active and self.patch_schema is not None and self.patch_merger is not None and result.output is not None
                and not self._is_full_draft_dict(turn.parsed_dict)
                and (use_patch or any(k.startswith(("upsert_", "remove_")) or k == "summary" for k in turn.parsed_dict))
            )
            try:
                draft_obj = (
                    self.patch_merger(result.output, self.patch_schema.model_validate(turn.parsed_dict))  # type: ignore[union-attr,misc]
                    if is_patch_payload else self.output_schema.model_validate(turn.parsed_dict)
                )
            except Exception as exc:
                format_retries += 1
                err = format_validation_error(exc, raw_data=turn.parsed_dict, root_model=active_schema, max_groups=6, max_chars=800)
                logger.warning("[AgentLoop] Step %s %s Schema 校验失败 (retry=%s): %s", turn_no, stage, format_retries, err)
                if format_retries > 1 or turn_no >= max_total_turns:
                    if use_patch and result.output is not None:
                        return result
                    result.error_message = f"Schema 校验失败: {err}"
                    raise ValueError(result.error_message) from exc
                messages.extend([self._compact_assistant_msg(turn.content), {"role": "user", "content": f"### [JSON Schema 校验失败 - 请仅修正以下字段后重新输出合法 JSON]\n{err}"}])
                phase = "DRAFT"
                continue

            format_retries = 0
            messages.append(turn.raw_assistant_msg or {"role": "assistant", "content": turn.content})
            gate_res = self.gate(draft_obj, turn_no)
            if gate_res.record:
                result.gate_history.append(gate_res.record)
            result.output, result.gate_result = draft_obj, gate_res
            if gate_res.passed or turn_no >= max_total_turns:
                return result

            if gate_res.retry_kind == "evidence":
                if result.evidence_retries >= self.max_gate_retries:
                    return result
                result.evidence_retries += 1
            elif gate_res.retry_kind == "semantic":
                if result.semantic_retries >= self.max_gate_retries:
                    return result
                result.semantic_retries += 1
            elif result.gate_retries >= self.max_gate_retries:
                return result
            result.gate_retries += 1

            messages.append({"role": "user", "content": gate_res.feedback or "门禁未通过，请修正后重新输出。"})
            patch_active = bool(self.patch_schema is not None and self.patch_merger is not None and (self.can_use_patch is None or self.can_use_patch(result.output)))
            if gate_res.allow_tools and openai_tools is not None:
                if result.tool_turns >= eff_max_tool_turns:
                    eff_max_tool_turns += 1
                phase = "EXPLORE"
            else:
                phase = "DRAFT"

        if result.output is None:
            raise RuntimeError(result.error_message or f"达到最大步数 ({max_total_turns}) 仍未产出合法 JSON")
        return result


class FeatureInvestigator:
    """High-level entry investigator wiring SourceLedger, Tools, AgentLoop, Critic, SemanticVerifier, and Stage 2."""

    PROGRESSIVE_MIN_MATCHED_SLICES = 6
    PROGRESSIVE_LARGE_CLUSTER_MIN = 7
    PROGRESSIVE_MIN_NETWORK_CALLS = 12
    PROGRESSIVE_ALT_MIN_SLICES = 6
    PROGRESSIVE_ALT_MIN_D0_CHARS = 10_000
    PROGRESSIVE_MAX_UNITS = 8

    # Thin compatibility delegations to ProgressivePlanner, AssetMerger & prompts
    _unit_capacity_bounds = staticmethod(ProgressivePlanner.unit_capacity_bounds)
    _reconcile_behavior_plan = staticmethod(ProgressivePlanner.reconcile_behavior_plan)
    _serialize_srs_for_stage2 = staticmethod(serialize_srs_for_stage2)
    _rewrite_br_refs = staticmethod(AssetMerger.rewrite_br_refs)
    _rewrite_br_refs_recursive = staticmethod(AssetMerger.rewrite_br_refs_recursive)
    _table_stem_info = staticmethod(AssetMerger.table_stem_info)
    _anchor_persistence_weight = staticmethod(AssetMerger.anchor_persistence_weight)
    _table_canonical_rank = staticmethod(AssetMerger.table_canonical_rank)
    _tables_equivalent = staticmethod(AssetMerger.tables_equivalent)
    _merge_table_pair = staticmethod(AssetMerger.merge_table_pair)
    merge_unit_assets = staticmethod(AssetMerger.merge_unit_assets)

    def __init__(
        self, provider: IModelProvider, *, max_steps: int = 5, max_critic_retries: int = 1,
        semantic_critic: str = "strict", verifier_provider: Optional[IModelProvider] = None,
        include_user_rules: Optional[bool] = None, max_unit_workers: Optional[int] = None,
        progressive_policy: Optional[ProgressivePolicy] = None,
    ) -> None:
        self.provider, self.verifier_provider = provider, verifier_provider or provider
        self.max_steps, self.max_critic_retries = max(1, int(max_steps)), max(0, int(max_critic_retries))
        ns = (semantic_critic or "strict").strip().lower()
        self.semantic_critic = ns if ns in ("strict", "warn", "off") else "strict"
        self.include_user_rules = include_user_rules
        base_policy = progressive_policy or ProgressivePolicy()
        if max_unit_workers is not None:
            base_policy = base_policy.model_copy(update={"max_unit_workers": max(1, int(max_unit_workers))})
        self.progressive_policy = base_policy
        self.max_unit_workers = self.progressive_policy.max_unit_workers
        self.planner = ProgressivePlanner(provider, self.progressive_policy)

    @staticmethod
    def _apply_verification_tiers(asset: FeatureAsset, sem: Optional[SemanticVerificationResult]) -> None:
        verdict_map = {(v.rule_id or "").strip().upper(): v.verdict for v in (sem.verdicts if sem else [])}
        for idx, r in enumerate(asset.business_rules, 1):
            rid = (r.rule_id or f"BR_{idx:03d}").strip().upper()
            if (r.anchor and r.anchor.grounding == "inferred") or "契约推演" in (r.code_anchor or ""):
                r.verification_tier = "INFERRED"
            elif verdict_map.get(rid) == "SUPPORTED":
                r.verification_tier = "SEMANTIC"
            else:
                r.verification_tier = "ANCHOR"

    def _should_decompose(self, ctx: EntryContext, context_builder: Optional[Any]) -> bool:
        return self.planner.should_decompose(ctx, context_builder, max_steps=self.max_steps)

    def _decompose_behavior_units(self, ctx: EntryContext, context_builder: Any) -> Tuple[Optional[PageBehaviorPlan], str]:
        return self.planner.decompose_behavior_units(ctx, context_builder)

    def _investigate_progressive(
        self, ctx: EntryContext, toolkit: LocalCodeGraphToolkit, context_builder: Any, *,
        mode: str = "full", on_progressive_plan: Optional[ProgressivePlanCallback] = None,
    ) -> Optional[Tuple[FeatureAsset, CriticReport]]:
        plan, fact_index = self.planner.decompose_behavior_units(ctx, context_builder)
        if plan is None or len(plan.units) < 2:
            return None
        logger.info(
            "[Progressive] [%s] S1 拆解为 %d 个业务动作单元: %s", ctx.entry.entry_title, len(plan.units),
            " | ".join(f"{u.unit_id}:{u.unit_name}({len(u.route_paths)}路由)" for u in plan.units),
        )
        if on_progressive_plan is not None:
            try:
                on_progressive_plan(fact_index, plan)
            except Exception as exc:
                logger.warning("[Progressive] [%s] on_progressive_plan 回调异常，已忽略: %s", ctx.entry.entry_title, exc)

        def _run_unit(u_idx: int) -> Tuple[BehaviorUnitPlan, FeatureAsset, CriticReport]:
            u = plan.units[u_idx]
            siblings = "; ".join(f"{s.unit_id}:{s.unit_name}" for j, s in enumerate(plan.units) if j != u_idx)
            u_ctx = context_builder.build_unit_context(
                ctx, unit_id=u.unit_id, unit_name=u.unit_name, route_paths=u.route_paths,
                frontend_files=u.frontend_files, frontend_focus=u.frontend_focus,
                shared_context=plan.shared_context, sibling_units_summary=siblings, allow_full_fallback=False,
            )
            u_ledger = SourceLedger.from_entry_context(
                u_ctx, project_root=context_builder.project_root, client_root=context_builder.client_root,
                repo_index=context_builder.repo_index, graph_store=context_builder.graph_store,
            )
            u_toolkit = LocalCodeGraphToolkit(
                project_root=context_builder.project_root, client_root=context_builder.client_root,
                repo_index=context_builder.repo_index, graph_store=context_builder.graph_store,
                ledger=u_ledger, focus_dir=toolkit.focus_dir,
            )
            write_cnt = sum(1 for s in u_ctx.backend_slices if is_write_slice(s))
            unit_max = max(4, min(12, write_cnt + 4))
            unit_min = max(3, min(unit_max - 2, (write_cnt + 1) // 2 + 2))
            u_asset, u_rep = self.investigate(
                u_ctx, u_toolkit, mode=mode, context_builder=None,
                _allow_decompose=False, _case_budget=(unit_min, unit_max), _unit_scope=u.unit_name,
            )
            return u, u_asset, u_rep

        with ThreadPoolExecutor(max_workers=min(self.max_unit_workers, len(plan.units))) as pool:
            futs = [pool.submit(contextvars.copy_context().run, _run_unit, idx) for idx in range(len(plan.units))]
            unit_results = [fut.result() for fut in futs]

        for _, u_asset, _ in unit_results:
            for obs in (u_asset.agent_metadata or {}).get("observed_files") or []:
                toolkit.ledger.register(obs, origin="tool")
        return AssetMerger.merge_unit_assets(ctx, unit_results, plan, fact_index=fact_index, policy=self.progressive_policy)

    def _run_stage2(
        self, asset: FeatureAsset, ctx: EntryContext, ledger: SourceLedger, critic: CriticReport,
        loop_messages: List[Dict[str, Any]], *, case_budget: Optional[Tuple[int, int]], unit_scope: str,
    ) -> None:
        s2_prompt = _build_stage2_prompt(case_budget[0], case_budget[1], unit_scope) if case_budget is not None else STAGE2_FOLLOWUP_PROMPT
        if sum(len(str(m.get("content") or "")) for m in loop_messages) <= 140_000:
            s2_msgs = list(loop_messages) + [{"role": "user", "content": s2_prompt}]
        else:
            s2_msgs = [
                {"role": "system", "content": "你是资深 QA 测试架构师，请基于已核实的 SRS 需求规格与业务规则输出结构化测试用例 JSON。"},
                {"role": "user", "content": f"### [已核实 SRS 规格]\n{serialize_srs_for_stage2(asset)}\n\n{s2_prompt}"},
            ]
        s2_last_err, s2_effort = "", None
        for attempt in range(2):
            s2_turn = None
            try:
                with llm_call_stage("STAGE2"):
                    s2_turn = self.provider.chat_turn(s2_msgs, temperature=0.2, reasoning_effort=s2_effort, response_schema=Stage2TestCasesOutput)
                if s2_turn.truncated:
                    s2_effort = "none"
                    raise ValueError("Stage2 输出截断")
                if not isinstance(s2_turn.parsed_dict, dict):
                    raise ValueError("Stage2 输出非合法 JSON")
                asset.test_cases = list(Stage2TestCasesOutput.model_validate(s2_turn.parsed_dict).test_cases)
                s2_issues = [f for f in verify_asset(asset, ctx, ledger, require_test_cases=True).findings if f.stage == "STAGE2_CASES" and f.severity == "ISSUE"]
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
                err = format_validation_error(exc, raw_data=getattr(s2_turn, "parsed_dict", None), root_model=Stage2TestCasesOutput, max_groups=4, max_chars=500)
                s2_last_err = err
                if attempt == 0:
                    if s2_turn is not None and not s2_turn.truncated:
                        s2_msgs.append(AgentLoop._compact_assistant_msg(s2_turn.content))
                    s2_msgs.append({"role": "user", "content": f"Stage2 JSON Schema 校验失败，请严格按上述字段名修正后重新输出合法 JSON：\n{err}"})
        if not asset.test_cases:
            critic.merge([CriticFinding(code="STAGE2_EMPTY_CASES", stage="STAGE2_CASES", message=f"Stage2 未能产出合法测试用例: {s2_last_err or '空列表'}")])

    def investigate(
        self, ctx: EntryContext, toolkit: LocalCodeGraphToolkit, *, mode: str = "full",
        context_builder: Optional[Any] = None, on_progressive_plan: Optional[ProgressivePlanCallback] = None,
        _allow_decompose: bool = True, _case_budget: Optional[Tuple[int, int]] = None, _unit_scope: str = "",
    ) -> Tuple[FeatureAsset, CriticReport]:
        if _allow_decompose and self._should_decompose(ctx, context_builder):
            prog = self._investigate_progressive(ctx, toolkit, context_builder, mode=mode, on_progressive_plan=on_progressive_plan)
            if prog is not None:
                return prog
        ledger: SourceLedger = toolkit.ledger
        loaded_rules = load_rules(ledger.project_root, include_user_rules=self.include_user_rules)
        writer_rules = match_rules(
            loaded_rules, role="writer", files=list(ledger.get_observed_files()),
            source_corpus=ctx.source_corpus, route_path=ctx.entry.route_path, component_path=ctx.entry.component_path,
        )
        init_prompt = ctx.user_prompt + (f"\n\n{w_blk}" if (w_blk := format_rules_prompt(writer_rules, role="writer")) else "")

        has_high = any(a.severity == "HIGH" for a in ctx.anomalies)
        has_med = any(a.severity == "MEDIUM" for a in ctx.anomalies)
        has_trunc = any(a.code == "ANOMALY_TRUNCATED_SOURCE" for a in ctx.anomalies)
        trunc_hits, unread_idx_hits = max(0, int(ctx.truncated_snippet_count)), max(0, int(ctx.unread_index_count))
        heavy_low = (has_trunc and (trunc_hits >= 1 or len(ctx.backend_slices) >= 3)) or unread_idx_hits >= 2

        raw_explore = 0 if self.max_steps == 1 else (self.max_steps - 1)
        if has_high:
            explore_budget = raw_explore
        elif unread_idx_hits >= 2 and raw_explore > 0:
            explore_budget = clamp_budget(1 + (unread_idx_hits + 2) // 3, hard_cap=raw_explore, policy_cap=4, floor=2)
        elif has_med or heavy_low:
            explore_budget = min(raw_explore, 2)
        else:
            explore_budget = min(raw_explore, 1)
        start_with_tools = bool(explore_budget > 0 and (has_high or has_med or heavy_low))
        critic_budget = 0 if self.max_steps == 1 else self.max_critic_retries

        if ctx.anomalies:
            an_lines = "\n".join(f"- [{a.code}] ({a.severity}) {a.message}" for a in ctx.anomalies)
            hint = "请先调只读工具补查缺失/截断源码再输出 JSON。" if start_with_tools else "已提供核心切片，请直接输出完整结构化 JSON。"
            init_prompt += f"\n\n### [静态异常探测提示]\n{an_lines}\n{hint}"
        if not start_with_tools:
            init_prompt += "\n\n【直接输出模式】本轮工具调用已关闭，请直接依据上述真实源码输出以 `{` 开头的完整合法 JSON，严禁输出解释正文或工具调用请求。"

        state: Dict[str, Any] = {"asset": None, "sem": None, "changed_rules": None, "body_changed": True, "from_patch": False, "patch_retries": 0}

        def _hydrate_entry_defaults(asset: FeatureAsset) -> FeatureAsset:
            if not (asset.feature_name or "").strip():
                asset.feature_name = ctx.entry.entry_title or ctx.entry.route_path or "未命名功能"
            if not (asset.menu_path or "").strip():
                asset.menu_path = str(ctx.entry.meta.get("menu_breadcrumb") or ctx.entry.entry_title or ctx.entry.route_path or "")
            if not (asset.api_endpoint or "").strip():
                if asset.api_contracts:
                    asset.api_endpoint = asset.api_contracts[0].endpoint
                elif ctx.network_calls:
                    asset.api_endpoint = f"{ctx.network_calls[0].method} {ctx.network_calls[0].path}".strip()
                else:
                    asset.api_endpoint = ctx.entry.route_path or ""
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
                state["sem"], state["changed_rules"], state["body_changed"] = None, None, True
            rep = verify_asset(asset, ctx, ledger, require_test_cases=False)
            sem: Optional[SemanticVerificationResult] = None
            if rep.passed and self.semantic_critic != "off":
                sem = SemanticEvidenceVerifier.verify(
                    asset, ledger, self.verifier_provider, mode=self.semantic_critic,
                    supplemental_context=ctx.supplemental_context, rules=loaded_rules,
                    route_path=ctx.entry.route_path, component_path=ctx.entry.component_path,
                    include_user_rules=self.include_user_rules, previous_result=state["sem"],
                    changed_rule_ids=state["changed_rules"], recheck_body=bool(state["body_changed"]),
                )
                rep.merge(sem.findings)
                state["sem"], state["changed_rules"], state["body_changed"] = sem, None, True
            self._apply_verification_tiers(asset, sem or state["sem"])
            state["asset"] = asset

            rec = {
                "turn": turn_no, "stage": "STAGE1_SRS", "passed": rep.passed, "grounding_score": rep.grounding_score,
                "semantic_verified_ratio": (sem or state["sem"]).verified_ratio if (sem or state["sem"]) else None,
                "issues": list(rep.issues), "warnings": list(rep.warnings), "findings": [f.model_dump() for f in rep.findings],
            }
            if rep.passed:
                return GateResult(passed=True, record=rec, payload=rep)

            has_code_gap = any(f.severity == "ISSUE" and f.code in _CODE_DISCOVERY_CODES for f in rep.findings)
            has_sem_issue = any(f.severity == "ISSUE" and f.code in ("SEMANTIC_CONTRADICTION", "SEMANTIC_BODY_CONTRADICTION") for f in rep.findings)
            retry_kind: Literal["evidence", "semantic", "default"] = "semantic" if has_sem_issue else "evidence"
            need_tools = bool(has_code_gap or (has_sem_issue and not (sem and sem.contradicted_excerpts)))

            fb = "### [Critic 门禁驳回 - 请修正以下问题]\n" + "\n".join(f"- {iss}" for iss in rep.issues)
            if sem and sem.contradicted_excerpts:
                fb += "\n\n#### [盲审器核对到的磁盘源码原文（可直接据此修正，无需重复读取）]\n" + "\n".join(list(sem.contradicted_excerpts.values())[:3])
            if sem and sem.unverifiable_clauses:
                fb += "\n\n#### [未证实子句缺口]\n" + "\n".join(f"- {k}: {'; '.join(v)}" for k, v in list(sem.unverifiable_clauses.items())[:5])
            if asset.business_rules:
                fb += (
                    "\n\n【补查后增量修正】请先调用工具补齐缺失文件/行号源码，然后仅返回需要修改或删除的局部补丁 JSON（upsert_business_rules / remove_rule_ids / upsert_sub_use_cases）。"
                    if need_tools else
                    "\n\n【增量修正模式】请只返回需要修改或删除的局部补丁 JSON（upsert_business_rules / remove_rule_ids / upsert_sub_use_cases），严禁重复输出未改动的条目。"
                )
            return GateResult(passed=False, feedback=fb, allow_tools=need_tools, retry_kind=retry_kind, record=rec, payload=rep)

        loop = AgentLoop(
            self.provider, toolkit.build_registry(), SrsDraftOutput, gate,
            max_tool_turns=explore_budget, max_gate_retries=critic_budget,
            require_initial_tool=has_high and explore_budget > 0, start_with_tools=start_with_tools,
            patch_schema=FeaturePatchOutput, patch_merger=patch_merger,
            can_use_patch=lambda out: bool(state["asset"] and state["asset"].business_rules),
        )
        loop_res = loop.run(SRS_SYSTEM_PROMPT, init_prompt)
        asset: FeatureAsset = state["asset"] or loop_res.output.to_feature_asset()  # type: ignore[union-attr]
        critic: CriticReport = loop_res.gate_result.payload if loop_res.gate_result else CriticReport(passed=False, issues=["缺少门禁报告"])

        if mode == "full" and critic.passed and not asset.test_cases:
            self._run_stage2(asset, ctx, ledger, critic, loop_res.messages, case_budget=_case_budget, unit_scope=_unit_scope)

        sem = state["sem"]
        applied_all = list(dict.fromkeys([r.id for r in writer_rules] + (sem.applied_judge_rules if sem else [])))
        asset.agent_metadata = {
            "mode": mode, "stage1_mode": "single", "steps_taken": loop_res.steps_taken,
            "explore_steps": loop_res.tool_turns, "critic_retries": loop_res.gate_retries,
            "patch_retries": state["patch_retries"], "tool_calls": loop_res.tool_history,
            "tool_calls_count": len(loop_res.tool_history), "tool_queried_files": sorted(ledger.get_tool_queried_files()),
            "observed_files": sorted(ledger.get_observed_files()), "anomalies_detected": [a.model_dump() for a in ctx.anomalies],
            "critic_passed": critic.passed, "critic_gate_version": critic.gate_version,
            "critic_first_pass": bool(loop_res.gate_history and loop_res.gate_history[0].get("passed")),
            "critic_history": loop_res.gate_history, "grounding_score": critic.grounding_score,
            "semantic_critic_mode": self.semantic_critic, "semantic_verified_ratio": sem.verified_ratio if sem else None,
            "semantic_verdicts": [v.model_dump() for v in sem.verdicts] if sem else [],
            "critic_issues": list(critic.issues), "critic_warnings": list(critic.warnings),
            "rule_lint": dict(critic.rule_lint_summary), "applied_rules": applied_all,
        }
        return asset, critic


__all__ = [
    "AgentLoop", "FeatureInvestigator", "GateResult", "LoopResult", "ProgressivePlanCallback",
    "SRS_SYSTEM_PROMPT", "STAGE2_FOLLOWUP_PROMPT", "_S1_DECOMPOSE_SYSTEM_PROMPT", "_SHARED_EXAMPLES",
]
