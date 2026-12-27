"""Generic ReAct state-machine loop (EXPLORE -> DRAFT/PATCH -> GATE -> FIX) with orthogonal turns & circuit breakers."""
from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Literal, Optional, Set, Tuple, Type

from pydantic import BaseModel

from ..budget import ModelBudgetProfile, est_messages_tokens, est_tokens, truncate_to_token_budget
from ..llm.provider import GatewayRequestError, IModelProvider, ToolCall, llm_call_stage
from ..llm.schema import format_validation_error
from .tools import ToolRegistry

logger = logging.getLogger(__name__)


@dataclass
class GateResult:
    passed: bool
    feedback: str = ""
    allow_tools: bool = False
    retry_kind: Literal["evidence", "semantic", "default"] = "default"
    record: Dict[str, Any] = field(default_factory=dict)
    payload: Any = None
    issue_signatures: Tuple[str, ...] = ()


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
    llm_calls: int = 0
    total_tokens: int = 0
    aborted_reason: str = ""
    tool_history: List[str] = field(default_factory=list)
    messages: List[Dict[str, Any]] = field(default_factory=list)
    error_message: str = ""


def extract_turn_tokens(turn: Any) -> int:
    """Extract real token usage from a TurnResponse when present, else 0."""
    prompt_t = int(getattr(turn, "prompt_tokens", 0) or 0)
    comp_t = int(getattr(turn, "completion_tokens", 0) or 0)
    if prompt_t + comp_t > 0:
        return prompt_t + comp_t
    usage = getattr(turn, "usage", None)
    if isinstance(usage, dict):
        tot = int(usage.get("total_tokens") or 0)
        if tot > 0:
            return tot
        return int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
    return 0


class AgentLoop:
    """Single-track ReAct loop with orthogonal turn limits, token tool pool, no-progress early stop, and dual circuit breakers."""

    DEFAULT_TRUNCATION_RETRY_PROMPT = "上轮输出因 max_tokens 被截断，请大幅精简各字段描述，重新输出以 `{` 开头的完整合法 JSON。"

    def __init__(
        self,
        provider: IModelProvider,
        tools: ToolRegistry,
        output_schema: Type[BaseModel],
        gate: Callable[[Any, int], GateResult],
        *,
        explore_turns: Optional[int] = None,
        repair_turns: Optional[int] = None,
        format_retries: Optional[int] = None,
        budget_profile: Optional[ModelBudgetProfile] = None,
        tool_pool_tokens: Optional[int] = None,
        soft_tool_output_tokens: Optional[int] = None,
        max_llm_calls: Optional[int] = None,
        max_task_total_tokens: Optional[int] = None,
        token_usage_fn: Optional[Callable[[], int]] = None,
        max_tool_turns: int = 3,
        max_gate_retries: int = 1,
        require_initial_tool: bool = False,
        start_with_tools: bool = True,
        max_calls_per_turn: int = 4,
        max_history_tool_chars: int = 14000,
        soft_tool_output_chars: int = 1800,
        patch_schema: Optional[Type[BaseModel]] = None,
        patch_merger: Optional[Callable[[Any, Any], Any]] = None,
        can_use_patch: Optional[Callable[[Any], bool]] = None,
        is_empty_output: Optional[Callable[[Any], bool]] = None,
        truncation_retry_prompt: Optional[str] = None,
    ) -> None:
        self.provider = provider
        self.tools = tools
        self.output_schema = output_schema
        self.gate = gate
        self.budget_profile = budget_profile

        self.explore_turns = max(0, int(max_tool_turns if explore_turns is None else explore_turns))
        self.repair_turns = max(0, int(max_gate_retries if repair_turns is None else repair_turns))
        self._explicit_format_retries = format_retries is not None
        self.format_retries = max(0, int(1 if format_retries is None else format_retries))
        self.max_tool_turns = self.explore_turns
        self.max_gate_retries = self.repair_turns

        self.tool_pool_tokens: Optional[int] = (
            max(0, int(tool_pool_tokens))
            if tool_pool_tokens is not None
            else (int(budget_profile.tool_pool_tokens) if budget_profile is not None else None)
        )
        self.soft_tool_output_tokens: int = (
            max(100, int(soft_tool_output_tokens))
            if soft_tool_output_tokens is not None
            else (int(budget_profile.soft_tool_output_tokens) if budget_profile is not None else 800)
        )
        self.max_llm_calls: Optional[int] = (
            max(1, int(max_llm_calls))
            if max_llm_calls is not None
            else (int(budget_profile.max_task_llm_calls) if budget_profile is not None else None)
        )
        self.max_task_total_tokens: Optional[int] = (
            max(1_000, int(max_task_total_tokens))
            if max_task_total_tokens is not None
            else (int(budget_profile.max_task_total_tokens) if budget_profile is not None else None)
        )
        self.token_usage_fn = token_usage_fn

        self.require_initial_tool = require_initial_tool
        self.start_with_tools = start_with_tools
        self.max_calls_per_turn = max_calls_per_turn
        self.max_history_tool_chars = max(0, int(max_history_tool_chars))
        self.soft_tool_output_chars = max(200, int(soft_tool_output_chars))
        self.patch_schema = patch_schema
        self.patch_merger = patch_merger
        self.can_use_patch = can_use_patch
        self.is_empty_output = is_empty_output
        self.truncation_retry_prompt = truncation_retry_prompt or self.DEFAULT_TRUNCATION_RETRY_PROMPT

    @staticmethod
    def _compact_assistant_msg(content: str, limit: int = 2400) -> Dict[str, Any]:
        txt = (content or "").strip()
        compact = (txt[:limit] + "\n... [内容过长已折叠]") if len(txt) > limit else txt
        return {"role": "assistant", "content": compact or "[空响应]"}

    @staticmethod
    def _call_sig(tc: ToolCall) -> str:
        return f"{tc.name}:{json.dumps(tc.arguments, sort_keys=True, ensure_ascii=False)}"

    def _is_full_draft_dict(self, parsed: Dict[str, Any]) -> bool:
        out_fields = set(self.output_schema.model_fields.keys())
        patch_fields = set(self.patch_schema.model_fields.keys()) if self.patch_schema is not None else set()
        patch_only = patch_fields - out_fields
        out_only = out_fields - patch_fields
        if patch_only and any(k in patch_only for k in parsed):
            return False
        return bool(out_only and any(k in out_only for k in parsed))

    def _sync_tokens(self, result: LoopResult) -> int:
        if self.token_usage_fn is not None:
            try:
                ext = int(self.token_usage_fn() or 0)
                if ext > result.total_tokens:
                    result.total_tokens = ext
            except Exception:
                pass
        return result.total_tokens

    def _check_circuit_breaker(self, result: LoopResult) -> Optional[str]:
        if self.max_llm_calls is not None and result.llm_calls >= self.max_llm_calls:
            return "CIRCUIT_BREAKER_LLM_CALLS"
        cur_tok = self._sync_tokens(result)
        if self.max_task_total_tokens is not None and cur_tok >= self.max_task_total_tokens:
            return "CIRCUIT_BREAKER_TOKENS"
        return None

    def run(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        initial_messages: Optional[List[Dict[str, Any]]] = None,
        disable_initial_reasoning: bool = False,
    ) -> LoopResult:
        if initial_messages:
            messages = list(initial_messages)
            if user_prompt:
                messages.append({"role": "user", "content": user_prompt})
        else:
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ]

        result = LoopResult(messages=messages)
        openai_tools = self.tools.to_openai_tools() if len(self.tools) > 0 else None
        eff_max_tool_turns = self.explore_turns
        phase: Literal["EXPLORE", "DRAFT"] = (
            "EXPLORE"
            if (openai_tools and eff_max_tool_turns > 0 and self.start_with_tools)
            else "DRAFT"
        )
        max_total_turns = max(3, eff_max_tool_turns + self.repair_turns * 4 + self.format_retries + 3)
        max_invalid_json_retries = self.format_retries if self._explicit_format_retries else max(2, self.format_retries)
        seen_calls: Set[str] = set()
        cum_tool_chars = 0
        cum_tool_tokens = 0
        format_retries_used = 0
        patch_active = False
        disable_reasoning_next = bool(disable_initial_reasoning)
        skip_schema_next = False
        empty_output_retried = False
        prev_issue_sigs: Optional[Set[str]] = None
        prev_retry_kind: Optional[str] = None

        for turn_no in range(1, max_total_turns + 1):
            if cb_reason := self._check_circuit_breaker(result):
                result.aborted_reason = cb_reason
                result.error_message = f"触发单 Task 熔断 ({cb_reason}): llm_calls={result.llm_calls}, total_tokens={result.total_tokens}"
                logger.warning("[AgentLoop] %s", result.error_message)
                return result

            result.steps_taken = turn_no
            if result.tool_turns >= eff_max_tool_turns:
                phase = "DRAFT"

            can_tools = phase == "EXPLORE" and openai_tools is not None
            use_patch = (
                (not can_tools)
                and patch_active
                and self.patch_schema is not None
                and result.output is not None
            )
            active_schema = self.patch_schema if use_patch else self.output_schema
            stage = "EXPLORE" if can_tools else ("PATCH" if use_patch else "SYNTHESIZE")
            effort_override = "none" if disable_reasoning_next else None
            disable_reasoning_next = False
            use_schema = (not can_tools) and (not skip_schema_next)
            skip_schema_next = False

            try:
                result.llm_calls += 1
                with llm_call_stage(stage):
                    turn = self.provider.chat_turn(
                        messages=messages,
                        tools=openai_tools if can_tools else None,
                        tool_choice="auto" if can_tools else None,
                        reasoning_effort=effort_override,
                        response_schema=active_schema if use_schema else None,
                    )
            except GatewayRequestError:
                raise
            except Exception as exc:
                format_retries_used += 1
                if format_retries_used > self.format_retries or turn_no >= max_total_turns:
                    result.error_message = f"第 {turn_no} 步调用/解析失败: {exc}"
                    raise
                if messages and messages[-1].get("role") != "assistant":
                    messages.append({"role": "assistant", "content": "[上轮响应解析异常，已忽略]"})
                messages.append({
                    "role": "user",
                    "content": f"上轮响应异常 ({str(exc)[:300]})，请严格输出单个以 `{{` 开头的合法 JSON 对象。",
                })
                phase = "DRAFT"
                continue

            turn_toks = extract_turn_tokens(turn)
            if turn_toks > 0:
                result.total_tokens += turn_toks
            elif self.token_usage_fn is not None:
                self._sync_tokens(result)
            elif self.max_task_total_tokens is not None:
                result.total_tokens += est_messages_tokens(messages) + est_tokens(turn.content or "")

            if turn.tool_calls:
                messages.append({
                    "role": "assistant",
                    "content": turn.content,
                    "tool_calls": [
                        {
                            "id": c.id,
                            "type": "function",
                            "function": {
                                "name": c.name,
                                "arguments": (
                                    json.dumps(c.arguments, ensure_ascii=False)
                                    if isinstance(c.arguments, dict)
                                    else str(c.arguments)
                                ),
                            },
                        }
                        for c in turn.tool_calls
                    ],
                })
                if not can_tools:
                    messages.extend(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "name": tc.name,
                            "content": "[工具已禁用] 请直接输出以 `{` 开头的合法 JSON。",
                        }
                        for tc in turn.tool_calls
                    )
                    phase = "DRAFT"
                    continue

                result.tool_turns += 1
                runnable: List[Tuple[int, ToolCall]] = []
                dup_idx: Set[int] = set()
                for idx, tc in enumerate(turn.tool_calls[: self.max_calls_per_turn]):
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

                pool_exhausted = False
                for idx, tc in enumerate(turn.tool_calls):
                    if idx >= self.max_calls_per_turn:
                        out = f"[已跳过] 超过单轮工具调用上限 ({self.max_calls_per_turn})"
                    elif idx in dup_idx:
                        out = f"[重复调用已跳过] {tc.name}"
                    else:
                        tres = exec_map[idx]
                        result.tool_history.append(f"Step{turn_no}:{tc.name}({tres.normalized_args or tc.arguments})")
                        out = tres.output

                    if self.tool_pool_tokens is not None and self.tool_pool_tokens > 0:
                        out_toks = est_tokens(out)
                        if out_toks > self.soft_tool_output_tokens:
                            out, _ = truncate_to_token_budget(
                                out,
                                self.soft_tool_output_tokens,
                                truncation_hint="\n... (单次工具返回已达 Token 软顶，已截断)",
                            )
                            out_toks = est_tokens(out)
                        cum_tool_tokens += out_toks
                        if cum_tool_tokens >= self.tool_pool_tokens:
                            pool_exhausted = True
                    elif (
                        self.max_history_tool_chars > 0
                        and cum_tool_chars >= self.max_history_tool_chars
                        and len(out) > self.soft_tool_output_chars
                    ):
                        out = out[: self.soft_tool_output_chars] + "\n... (工具历史已达软预算，本条输出已截断)"
                    cum_tool_chars += len(out)
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "name": tc.name,
                        "content": out,
                    })

                if pool_exhausted or result.tool_turns >= eff_max_tool_turns:
                    phase = "DRAFT"
                    reason_txt = "工具探索 Token 池已满" if pool_exhausted else "探索轮次已用尽"
                    messages.append({
                        "role": "user",
                        "content": f"【直接输出模式】{reason_txt}，工具已关闭，请直接输出以 `{{` 开头的完整合法 JSON。",
                    })
                continue

            if turn.truncated:
                format_retries_used += 1
                messages.append({"role": "assistant", "content": "[上轮输出因 max_tokens 被截断，已丢弃]"})
                if format_retries_used > self.format_retries or turn_no >= max_total_turns:
                    if use_patch and result.output is not None:
                        return result
                    result.error_message = "输出因 max_tokens 截断"
                    raise ValueError(result.error_message)
                messages.append({"role": "user", "content": self.truncation_retry_prompt})
                disable_reasoning_next = True
                phase = "DRAFT"
                continue

            if turn.parsed_dict is None:
                if can_tools and self.require_initial_tool and result.tool_turns == 0 and turn_no < max_total_turns:
                    messages.extend([
                        {"role": "assistant", "content": turn.content[:400]},
                        {"role": "user", "content": "存在高优先级源码盲区，请先调用只读工具核实源码。"},
                    ])
                    continue
                if can_tools:
                    messages.extend([
                        {"role": "assistant", "content": turn.content[:400]},
                        {"role": "user", "content": "【直接输出模式】探索已结束，工具已关闭，请直接输出以 `{` 开头的完整合法 JSON。"},
                    ])
                    phase = "DRAFT"
                    continue
                format_retries_used += 1
                messages.append({"role": "assistant", "content": turn.content[:400]})
                if format_retries_used > max_invalid_json_retries or turn_no >= max_total_turns:
                    if use_patch and result.output is not None:
                        return result
                    result.error_message = "响应正文不是合法 JSON 对象"
                    raise ValueError(result.error_message)
                messages.append({
                    "role": "user",
                    "content": "【格式纠偏】工具调用已关闭，请直接输出单个以 `{` 开头、`}` 结尾的合法 JSON 对象，严禁输出任何解释文本。",
                })
                continue

            is_patch_payload = bool(
                patch_active
                and self.patch_schema is not None
                and self.patch_merger is not None
                and result.output is not None
                and not self._is_full_draft_dict(turn.parsed_dict)
                and (use_patch or any(k in self.patch_schema.model_fields for k in turn.parsed_dict))
            )
            try:
                if is_patch_payload:
                    patch_obj = self.patch_schema.model_validate(turn.parsed_dict)  # type: ignore[union-attr]
                    draft_obj = self.patch_merger(result.output, patch_obj)  # type: ignore[misc]
                else:
                    draft_obj = self.output_schema.model_validate(turn.parsed_dict)
            except Exception as exc:
                format_retries_used += 1
                err = format_validation_error(
                    exc,
                    raw_data=turn.parsed_dict,
                    root_model=(self.patch_schema if is_patch_payload else self.output_schema),
                    max_groups=6,
                    max_chars=800,
                )
                logger.warning("[AgentLoop] Step %s %s Schema 校验失败 (retry=%s): %s", turn_no, stage, format_retries_used, err)
                if format_retries_used > self.format_retries or turn_no >= max_total_turns:
                    if use_patch and result.output is not None:
                        return result
                    result.error_message = f"Schema 校验失败: {err}"
                    raise ValueError(result.error_message) from exc
                messages.extend([
                    self._compact_assistant_msg(turn.content),
                    {"role": "user", "content": f"### [JSON Schema 校验失败 - 请仅修正以下字段后重新输出合法 JSON]\n{err}"},
                ])
                phase = "DRAFT"
                continue

            if (
                not is_patch_payload
                and self.is_empty_output is not None
                and self.is_empty_output(draft_obj)
                and not empty_output_retried
                and turn_no < max_total_turns
            ):
                empty_output_retried = True
                logger.warning("[AgentLoop] Step %s %s 产出空壳 JSON，降级关闭 json_schema 重试", turn_no, stage)
                messages.extend([
                    self._compact_assistant_msg(turn.content),
                    {
                        "role": "user",
                        "content": (
                            "上轮结构化输出核心列表为空（空壳 JSON），严禁返回空数组。"
                            "请直接输出包含完整业务细节的单个以 `{` 开头、`}` 结尾的合法 JSON 对象。"
                        ),
                    },
                ])
                skip_schema_next = True
                phase = "DRAFT"
                continue

            format_retries_used = 0
            messages.append(turn.raw_assistant_msg or {"role": "assistant", "content": turn.content})
            gate_res = self.gate(draft_obj, turn_no)
            if gate_res.record:
                result.gate_history.append(gate_res.record)
            result.output = draft_obj
            result.gate_result = gate_res
            self._sync_tokens(result)
            if gate_res.passed or turn_no >= max_total_turns:
                return result

            # Hard rule #1: No-Progress Early Stop (allow Tier-1 evidence -> Tier-2 semantic progression)
            if gate_res.issue_signatures:
                cur_sigs = set(gate_res.issue_signatures)
                if prev_issue_sigs is not None:
                    same_phase = prev_retry_kind == gate_res.retry_kind
                    if cur_sigs == prev_issue_sigs or (same_phase and len(cur_sigs) >= len(prev_issue_sigs)):
                        result.aborted_reason = "NO_PROGRESS_EARLY_STOP"
                        result.error_message = (
                            f"门禁修补无进展早停: 错误数未严格减少 ({len(prev_issue_sigs)} -> {len(cur_sigs)})"
                        )
                        logger.warning("[AgentLoop] %s", result.error_message)
                        return result
                prev_issue_sigs = cur_sigs
                prev_retry_kind = gate_res.retry_kind

            # Hard rule #2: Dual Circuit Breaker checked before spending another repair turn
            if cb_reason := self._check_circuit_breaker(result):
                result.aborted_reason = cb_reason
                result.error_message = f"触发单 Task 熔断 ({cb_reason}): llm_calls={result.llm_calls}, total_tokens={result.total_tokens}"
                logger.warning("[AgentLoop] %s", result.error_message)
                return result

            if gate_res.retry_kind == "evidence":
                if result.evidence_retries >= self.repair_turns:
                    return result
                result.evidence_retries += 1
            elif gate_res.retry_kind == "semantic":
                if result.semantic_retries >= self.repair_turns:
                    return result
                result.semantic_retries += 1
            elif result.gate_retries >= self.repair_turns:
                return result
            result.gate_retries += 1

            messages.append({"role": "user", "content": gate_res.feedback or "门禁未通过，请修正后重新输出。"})
            patch_active = bool(
                self.patch_schema is not None
                and self.patch_merger is not None
                and (self.can_use_patch is None or self.can_use_patch(result.output))
            )
            if gate_res.allow_tools and openai_tools is not None:
                if result.tool_turns >= eff_max_tool_turns:
                    eff_max_tool_turns += 1
                phase = "EXPLORE"
            else:
                phase = "DRAFT"

        if result.output is None:
            raise RuntimeError(result.error_message or f"达到最大步数 ({max_total_turns}) 仍未产出合法 JSON")
        return result


__all__ = ["AgentLoop", "GateResult", "LoopResult", "extract_turn_tokens"]
