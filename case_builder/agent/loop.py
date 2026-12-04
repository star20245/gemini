"""Generic multi-turn tool-calling agent loop with schema validation and gate feedback."""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple, Type

from pydantic import BaseModel

from ..model.provider import GatewayRequestError, IModelProvider, ToolCall, TurnResponse, llm_call_stage
from .tool_registry import ToolRegistry

logger = logging.getLogger(__name__)

READY_TO_DRAFT_TOOL = "ready_to_draft"
_READY_TO_DRAFT_SCHEMA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": READY_TO_DRAFT_TOOL,
        "description": "当已收集足够源码证据、准备输出最终结构化 JSON 时调用，结束工具探索阶段。",
        "parameters": {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "已核实的关键源码结论摘要"}
            },
            "required": [],
        },
    },
}


@dataclass
class GateResult:
    passed: bool
    feedback: str = ""
    record: Optional[Dict[str, Any]] = None
    payload: Any = None
    allow_tools: Optional[bool] = None
    retry_kind: Literal["evidence", "semantic", "default"] = "default"


@dataclass
class LoopState:
    turn: int
    tool_turns: int
    gate_retries: int
    tool_history: List[str]
    protocol: str
    raw_final_dict: Optional[Dict[str, Any]] = None
    messages_snapshot: List[Dict[str, Any]] = field(default_factory=list)


LoopPhase = Literal["EXPLORE", "SYNTHESIZE"]


@dataclass
class LoopConfig:
    max_tool_turns: int = 3
    max_gate_retries: int = 1
    max_total_turns: int = 6
    max_calls_per_turn: int = 4
    dedup_tool_calls: bool = False
    allow_tools_after_reject: bool = True
    separate_evidence_retry: bool = False
    max_post_reject_tool_turns: int = 0
    max_parse_errors: int = 1
    max_format_retries: int = 1
    raise_on_final_parse_error: bool = False
    max_history_tool_chars: int = 14000
    soft_tool_output_chars: int = 1800
    enable_ready_tool: bool = False
    require_initial_tool_turn: bool = False
    initial_phase: Optional[LoopPhase] = None
    stage_prefix: str = ""
    effort_for_turn: Optional[Callable[[int], Optional[str]]] = None
    effort_for_phase: Optional[Callable[[LoopPhase, int], Optional[str]]] = None
    initial_tool_hint: Optional[str] = None
    final_turn_hint: Optional[str] = None
    log_prefix: str = "AgentLoop"


@dataclass
class LoopResult:
    output: Any = None
    raw_final_dict: Optional[Dict[str, Any]] = None
    gate_result: Optional[GateResult] = None
    gate_history: List[Dict[str, Any]] = field(default_factory=list)
    messages: List[Dict[str, Any]] = field(default_factory=list)
    steps_taken: int = 0
    tool_turns: int = 0
    gate_retries: int = 0
    evidence_retries: int = 0
    semantic_retries: int = 0
    extra_tool_turns_granted: int = 0
    tool_history: List[str] = field(default_factory=list)
    protocol: str = "native"
    error_message: str = ""


class AgentLoop:
    """Model-agnostic tool-use and gate-retry loop."""

    def __init__(
        self, model_provider: IModelProvider, tools: ToolRegistry, final_schema: Type[BaseModel],
        gate: Callable[[Any, LoopState], GateResult], config: Optional[LoopConfig] = None,
        *,
        patch_schema: Optional[Type[BaseModel]] = None,
        patch_merger: Optional[Callable[[Any, Any, LoopState], Any]] = None,
        can_use_patch: Optional[Callable[[Any, GateResult], bool]] = None,
    ):
        self.model_provider = model_provider
        self.tools = tools
        self.final_schema = final_schema
        self.gate = gate
        self.config = config or LoopConfig()
        self.patch_schema = patch_schema
        self.patch_merger = patch_merger
        self.can_use_patch = can_use_patch

    def _init_run(self, system_prompt: str, initial_user_prompt: str, initial_messages: Optional[List[Dict[str, Any]]]):
        cfg = self.config
        if initial_messages:
            messages = list(initial_messages)
            if initial_user_prompt:
                messages.append({"role": "user", "content": initial_user_prompt})
        else:
            messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": initial_user_prompt}]
        result = LoopResult(messages=messages)
        tools_payload = self.tools.to_openai_tools() if len(self.tools) > 0 else None
        explore_tools = ([*tools_payload, _READY_TO_DRAFT_SCHEMA] if (tools_payload and cfg.enable_ready_tool) else tools_payload)
        if not tools_payload or cfg.max_tool_turns <= 0:
            phase: LoopPhase = "SYNTHESIZE"
        elif cfg.initial_phase in ("EXPLORE", "SYNTHESIZE"):
            phase = cfg.initial_phase
        else:
            phase = "EXPLORE"
        return result, messages, explore_tools, phase

    def _effective_max_tool_turns(self, result: LoopResult) -> int:
        return self.config.max_tool_turns + result.extra_tool_turns_granted

    def _retries_exhausted(self, result: LoopResult) -> bool:
        cfg = self.config
        if cfg.separate_evidence_retry:
            return result.evidence_retries >= cfg.max_gate_retries and result.semantic_retries >= cfg.max_gate_retries
        return result.gate_retries >= cfg.max_gate_retries

    def _turn_request(self, result: LoopResult, messages: List[Dict[str, Any]], explore_tools: Optional[List[Dict[str, Any]]], phase: LoopPhase, turn_no: int):
        cfg = self.config
        if result.tool_turns >= self._effective_max_tool_turns(result):
            phase = "SYNTHESIZE"
        can_tools = (phase == "EXPLORE" and explore_tools is not None)
        is_hard_final = (not can_tools and self._retries_exhausted(result)) or turn_no >= cfg.max_total_turns
        effort = cfg.effort_for_phase(phase, turn_no) if cfg.effort_for_phase else (cfg.effort_for_turn(turn_no) if cfg.effort_for_turn else None)
        req_msgs = list(messages)
        if turn_no == 1 and can_tools and cfg.initial_tool_hint:
            req_msgs.append({"role": "user", "content": cfg.initial_tool_hint})
        elif not can_tools and result.tool_turns > 0 and cfg.max_tool_turns > 0 and cfg.final_turn_hint and (not messages or messages[-1].get("content") != cfg.final_turn_hint):
            req_msgs.append({"role": "user", "content": cfg.final_turn_hint})
        turn_tools = explore_tools
        if can_tools and turn_tools and cfg.require_initial_tool_turn and result.tool_turns == 0:
            turn_tools = [t for t in turn_tools if (t.get("function") or {}).get("name") != READY_TO_DRAFT_TOOL]
        return phase, can_tools, is_hard_final, effort, req_msgs, turn_tools

    def _on_call_error(self, exc: Exception, result: LoopResult, messages: List[Dict[str, Any]], turn_no: int, parse_errs: int) -> Tuple[str, int]:
        cfg = self.config
        if isinstance(exc, GatewayRequestError):
            result.error_message = str(exc)
            return "break", parse_errs
        parse_errs += 1
        if parse_errs > cfg.max_parse_errors or turn_no >= cfg.max_total_turns:
            result.error_message = f"模型响应解析失败: {exc}"
            if cfg.raise_on_final_parse_error:
                raise
            return "break", parse_errs
        messages.append({"role": "user", "content": f"上一步输出格式有误（{exc}）。请严格按要求输出合法的工具调用或 JSON 对象。"})
        return "continue", parse_errs

    def _prepare_tool_batch(self, turn: TurnResponse, result: LoopResult, seen_calls: set):
        cfg = self.config
        calls = list(turn.tool_calls[: cfg.max_calls_per_turn])
        has_ready = any(c.name == READY_TO_DRAFT_TOOL for c in calls)
        exec_calls = [c for c in calls if c.name != READY_TO_DRAFT_TOOL]
        if has_ready and not exec_calls:
            return True, [], [], []
        dup_flags = [bool(cfg.dedup_tool_calls and (c.name, json.dumps(c.arguments or {}, sort_keys=True, ensure_ascii=False)) in seen_calls) for c in exec_calls]
        if cfg.dedup_tool_calls:
            for c, is_dup in zip(exec_calls, dup_flags):
                if not is_dup:
                    seen_calls.add((c.name, json.dumps(c.arguments or {}, sort_keys=True, ensure_ascii=False)))
        return has_ready, exec_calls, dup_flags, [self.tools.get(c.name) if not is_dup else None for c, is_dup in zip(exec_calls, dup_flags)]

    def _finish_tool_batch(self, turn: TurnResponse, result: LoopResult, messages: List[Dict[str, Any]], phase: LoopPhase, turn_no: int, has_ready: bool, dup_flags: List[bool], pre: List[Optional[Any]], cum_chars: int) -> Tuple[LoopPhase, int]:
        cfg = self.config
        if turn.raw_assistant_msg:
            messages.append(turn.raw_assistant_msg)
        executed = 0
        for is_dup, spec in zip(dup_flags, pre):
            if not is_dup and spec is not None:
                result.tool_turns += 1
                executed += 1
        for tc, is_dup, spec in zip(turn.tool_calls[: cfg.max_calls_per_turn], dup_flags, pre):
            if tc.name == READY_TO_DRAFT_TOOL:
                messages.append({"role": "tool", "tool_call_id": tc.id, "name": tc.name, "content": "已收到结束探索信号，请立即输出最终结构化 JSON。"})
                continue
            result.tool_history.append(f"{tc.name}({json.dumps(tc.arguments or {}, ensure_ascii=False)[:120]})")
            if is_dup:
                out = f"[工具 {tc.name}] 本轮已执行过相同参数调用，请基于已有结果继续或直接输出 JSON。"
            elif spec is None:
                out = f"[工具 {tc.name}] 未知工具，请仅调用已声明工具或直接输出 JSON。"
            else:
                out = spec.invoke(tc.arguments or {})
                if cfg.soft_tool_output_chars > 0:
                    cum_chars += len(out)
                    if cum_chars > cfg.max_history_tool_chars and len(out) > cfg.soft_tool_output_chars:
                        out = out[:cfg.soft_tool_output_chars] + "\n... (已达历史工具字符预算，新输出按紧凑模式截断；可用 read_code_lines 精准按行读取)"
                cum_chars += len(out)
            messages.append({"role": "tool", "tool_call_id": tc.id, "name": tc.name, "content": out})
        if has_ready or result.tool_turns >= self._effective_max_tool_turns(result):
            phase = "SYNTHESIZE"
        if not executed:
            messages.append({"role": "user", "content": "本轮调用均已跳过，请依据已有证据输出结果。"})
        return phase, cum_chars

    @staticmethod
    def _is_full_replacement_dict(parsed: Dict[str, Any]) -> bool:
        has_patch_keys = any(k.startswith(("upsert_", "remove_")) for k in parsed)
        return ("feature_name" in parsed and "business_rules" in parsed) and not has_patch_keys

    @staticmethod
    def _compact_failed_assistant_msg(raw_msg: Optional[Dict[str, Any]], *, truncated: bool = False) -> Optional[Dict[str, Any]]:
        """Drop or fold large invalid/truncated assistant payloads so history stays clean."""
        if not raw_msg:
            return None
        if truncated:
            return {"role": "assistant", "content": "[上一轮输出因触及 max_tokens 被截断，已丢弃残缺正文]"}
        content = str(raw_msg.get("content") or "")
        if len(content) <= 4000:
            return raw_msg
        folded = content[:800] + f"\n... (已折叠 {len(content) - 1600} 字符无效正文) ...\n" + content[-800:]
        return {**raw_msg, "content": folded}

    def _validate_draft(
        self, turn: TurnResponse, result: LoopResult, messages: List[Dict[str, Any]],
        can_tools: bool, is_hard_final: bool, turn_no: int, *, patch_active: bool = False, format_retries: int = 0,
    ):
        cfg = self.config
        can_fallback_prev = bool(patch_active and result.output is not None)

        if turn.truncated:
            compact_msg = self._compact_failed_assistant_msg(turn.raw_assistant_msg, truncated=True)
            if compact_msg:
                messages.append(compact_msg)
            format_retries += 1
            result.gate_history.append({
                "turn": turn_no, "stage": "LENGTH_TRUNCATED", "passed": False,
                "grounding_score": 0.0, "issues": ["模型响应达到 max_tokens 长度上限被截断，拒绝采信残缺 JSON"], "warnings": [],
            })
            if format_retries > cfg.max_format_retries or turn_no >= cfg.max_total_turns:
                result.error_message = "局部补丁因长度限制截断，已回退保留上一轮草稿" if can_fallback_prev else "最终响应因长度限制截断"
                if cfg.raise_on_final_parse_error and not can_fallback_prev:
                    raise ValueError(result.error_message)
                return None, "break", "SYNTHESIZE", format_retries
            messages.append({
                "role": "user",
                "content": (
                    "### [输出因达到最大长度上限被截断 - 拒绝残缺 JSON]\n"
                    "上一轮输出未完整闭合（已触及最大输出长度，残缺内容已丢弃）。"
                    "请精简各字段冗长描述、避免重复示例，重新输出完整、合法且无截断的 JSON。"
                ),
            })
            return None, "continue", "SYNTHESIZE", format_retries

        if turn.parsed_dict is None:
            compact_msg = self._compact_failed_assistant_msg(turn.raw_assistant_msg, truncated=False)
            if compact_msg:
                messages.append(compact_msg)
            if can_tools and cfg.require_initial_tool_turn and result.tool_turns == 0 and turn_no < cfg.max_total_turns:
                messages.append({"role": "user", "content": "检测到高优先级源码盲区，请先调用至少一个只读工具（如 `search_code` / `read_code_lines` / `codegraph_explore`）查证真实源码，不要跳过探索。"})
                return None, "continue", "EXPLORE", format_retries
            if can_tools and not is_hard_final:
                messages.append({"role": "user", "content": "探索阶段已结束，请直接按要求的 JSON Schema 输出完整最终结果。"})
                return None, "continue", "SYNTHESIZE", format_retries
            format_retries += 1
            result.gate_history.append({"turn": turn_no, "stage": "SCHEMA_VALIDATE", "passed": False, "grounding_score": 0.0, "issues": ["响应正文未包含合法 JSON 对象"], "warnings": []})
            if format_retries > cfg.max_format_retries or turn_no >= cfg.max_total_turns:
                result.error_message = "局部补丁未返回合法 JSON，已回退保留上一轮草稿" if can_fallback_prev else "最终输出不是合法 JSON: 响应正文未包含合法 JSON 对象"
                if cfg.raise_on_final_parse_error and not can_fallback_prev:
                    raise ValueError(result.error_message)
                return None, "break", "SYNTHESIZE", format_retries
            messages.append({"role": "user", "content": "### [JSON 解析失败 - 请直接输出完整合法 JSON]\n响应正文未包含合法 JSON 对象。当前阶段已禁用工具调用，必须直接输出单个以 `{` 开头、以 `}` 结尾的合法 JSON 对象。"})
            return None, "continue", "SYNTHESIZE", format_retries

        if turn.raw_assistant_msg:
            messages.append(turn.raw_assistant_msg)

        state = LoopState(
            turn=turn_no, tool_turns=result.tool_turns, gate_retries=result.gate_retries,
            tool_history=list(result.tool_history), protocol=result.protocol,
            raw_final_dict=turn.parsed_dict, messages_snapshot=list(messages),
        )
        try:
            if patch_active and self.patch_schema is not None and self.patch_merger is not None and result.output is not None and not self._is_full_replacement_dict(turn.parsed_dict):
                patch_obj = self.patch_schema.model_validate(turn.parsed_dict)
                final_obj = self.patch_merger(result.output, patch_obj, state)
                merged_dict = final_obj.model_dump() if isinstance(final_obj, BaseModel) else turn.parsed_dict
                state.raw_final_dict = merged_dict
                return (final_obj, state, merged_dict), "gate", "SYNTHESIZE", format_retries
            final_obj = self.final_schema.model_validate(turn.parsed_dict)
        except Exception as exc:
            if turn.raw_assistant_msg and messages and messages[-1] is turn.raw_assistant_msg:
                folded_msg = self._compact_failed_assistant_msg(turn.raw_assistant_msg, truncated=False)
                if folded_msg is not None:
                    messages[-1] = folded_msg
            format_retries += 1
            result.gate_history.append({"turn": turn_no, "stage": "SCHEMA_VALIDATE", "passed": False, "grounding_score": 0.0, "issues": [str(exc)[:300]], "warnings": []})
            if format_retries > cfg.max_format_retries or turn_no >= cfg.max_total_turns:
                result.error_message = f"局部补丁 Schema 校验失败，已回退保留上一轮草稿: {exc}" if can_fallback_prev else f"最终输出 Schema 校验失败: {exc}"
                if cfg.raise_on_final_parse_error and not can_fallback_prev:
                    raise
                return None, "break", "SYNTHESIZE", format_retries
            messages.append({"role": "user", "content": f"### [JSON Schema 校验失败 - 请基于上一轮草稿修正字段类型与结构]\n{str(exc)[:1000]}"})
            return None, "continue", "SYNTHESIZE", format_retries

        return (final_obj, state, turn.parsed_dict), "gate", "SYNTHESIZE", format_retries

    def _apply_gate(self, final_obj: Any, parsed_dict: Dict[str, Any], gate_res: GateResult, result: LoopResult, messages: List[Dict[str, Any]], explore_tools: Optional[List[Dict[str, Any]]], turn_no: int) -> Tuple[bool, LoopPhase]:
        cfg = self.config
        if gate_res.record is not None:
            result.gate_history.append(gate_res.record)
        result.output, result.raw_final_dict, result.gate_result = final_obj, parsed_dict, gate_res
        if gate_res.passed or turn_no >= cfg.max_total_turns:
            return True, "SYNTHESIZE"
        if cfg.separate_evidence_retry and gate_res.retry_kind == "evidence":
            if result.evidence_retries >= cfg.max_gate_retries:
                return True, "SYNTHESIZE"
            result.evidence_retries += 1
        elif cfg.separate_evidence_retry and gate_res.retry_kind == "semantic":
            if result.semantic_retries >= cfg.max_gate_retries:
                return True, "SYNTHESIZE"
            result.semantic_retries += 1
        elif result.gate_retries >= cfg.max_gate_retries:
            return True, "SYNTHESIZE"
        result.gate_retries += 1
        allow_re = cfg.allow_tools_after_reject if gate_res.allow_tools is None else gate_res.allow_tools
        if allow_re and explore_tools is not None and result.tool_turns >= self._effective_max_tool_turns(result) and result.extra_tool_turns_granted < cfg.max_post_reject_tool_turns:
            result.extra_tool_turns_granted += 1
        can_re = bool(explore_tools is not None and result.tool_turns < self._effective_max_tool_turns(result) and allow_re)
        logger.warning("[%s 门禁驳回 修正 %s/%s] %s", cfg.log_prefix, result.gate_retries, cfg.max_gate_retries, (gate_res.feedback or "").splitlines()[0][:120])
        messages.append({"role": "user", "content": gate_res.feedback or "验收门禁未通过，请基于上一轮草稿修正后重新提交。"})
        return False, ("EXPLORE" if can_re else "SYNTHESIZE")

    def _stage_and_schema(self, can_tools: bool, patch_active: bool) -> Tuple[str, Optional[Type[BaseModel]]]:
        if can_tools:
            return (self.config.stage_prefix or "EXPLORE"), None
        active_schema = self.patch_schema if (patch_active and self.patch_schema is not None) else self.final_schema
        stage_label = self.config.stage_prefix or ("PATCH" if (patch_active and self.patch_schema is not None) else "SYNTHESIZE")
        return stage_label, active_schema

    def _next_patch_active(self, result: LoopResult, gate_res: GateResult) -> bool:
        return bool(
            self.patch_schema is not None
            and self.patch_merger is not None
            and result.output is not None
            and (self.can_use_patch is None or self.can_use_patch(result.output, gate_res))
        )

    def run(self, system_prompt: str, initial_user_prompt: str, *, initial_messages: Optional[List[Dict[str, Any]]] = None) -> LoopResult:
        cfg = self.config
        result, messages, explore_tools, phase = self._init_run(system_prompt, initial_user_prompt, initial_messages)
        seen_calls, cum_chars, parse_errs, patch_active, format_retries = set(), 0, 0, False, 0

        for turn_no in range(1, max(1, cfg.max_total_turns) + 1):
            result.steps_taken = turn_no
            phase, can_tools, is_hard_final, effort, req_msgs, turn_tools = self._turn_request(result, messages, explore_tools, phase, turn_no)
            stage_label, active_schema = self._stage_and_schema(can_tools, patch_active)
            try:
                with llm_call_stage(stage_label):
                    turn = self.model_provider.chat_turn(
                        messages=req_msgs, tools=turn_tools if can_tools else None, tool_choice="auto" if can_tools else None,
                        reasoning_effort=effort, response_schema=active_schema,
                    )
                result.protocol, parse_errs = turn.protocol, 0
            except Exception as exc:
                act, parse_errs = self._on_call_error(exc, result, messages, turn_no, parse_errs)
                if act == "break":
                    break
                continue

            if turn.tool_calls:
                has_ready, exec_calls, dup_flags, pre = self._prepare_tool_batch(turn, result, seen_calls)
                if has_ready and not exec_calls:
                    phase = "SYNTHESIZE"
                    if turn.raw_assistant_msg:
                        messages.append(turn.raw_assistant_msg)
                    continue
                phase, cum_chars = self._finish_tool_batch(turn, result, messages, phase, turn_no, has_ready, dup_flags, pre, cum_chars)
                continue

            draft, status, phase, format_retries = self._validate_draft(
                turn, result, messages, can_tools, is_hard_final, turn_no,
                patch_active=patch_active, format_retries=format_retries,
            )
            if status == "break":
                break
            if status == "continue" or draft is None:
                continue
            format_retries = 0
            final_obj, state, parsed_dict = draft
            gate_res = self.gate(final_obj, state)
            stop, phase = self._apply_gate(final_obj, parsed_dict, gate_res, result, messages, explore_tools, turn_no)
            if stop:
                return result
            patch_active = self._next_patch_active(result, gate_res)

        if result.output is None:
            result.error_message = result.error_message or f"达到最大步数 ({cfg.max_total_turns}) 仍未产出合法终稿 JSON"
        return result

    async def arun(
        self, system_prompt: str, initial_user_prompt: str, *, initial_messages: Optional[List[Dict[str, Any]]] = None,
        agate: Optional[Callable[[Any, LoopState], Any]] = None,
    ) -> LoopResult:
        cfg = self.config
        result, messages, explore_tools, phase = self._init_run(system_prompt, initial_user_prompt, initial_messages)
        seen_calls, cum_chars, parse_errs, patch_active, format_retries = set(), 0, 0, False, 0

        for turn_no in range(1, max(1, cfg.max_total_turns) + 1):
            result.steps_taken = turn_no
            phase, can_tools, is_hard_final, effort, req_msgs, turn_tools = self._turn_request(result, messages, explore_tools, phase, turn_no)
            stage_label, active_schema = self._stage_and_schema(can_tools, patch_active)
            try:
                with llm_call_stage(stage_label):
                    turn = await self.model_provider.achat_turn(
                        messages=req_msgs, tools=turn_tools if can_tools else None, tool_choice="auto" if can_tools else None,
                        reasoning_effort=effort, response_schema=active_schema,
                    )
                result.protocol, parse_errs = turn.protocol, 0
            except Exception as exc:
                act, parse_errs = self._on_call_error(exc, result, messages, turn_no, parse_errs)
                if act == "break":
                    break
                continue

            if turn.tool_calls:
                has_ready, exec_calls, dup_flags, pre = self._prepare_tool_batch(turn, result, seen_calls)
                if has_ready and not exec_calls:
                    phase = "SYNTHESIZE"
                    if turn.raw_assistant_msg:
                        messages.append(turn.raw_assistant_msg)
                    continue
                phase, cum_chars = self._finish_tool_batch(turn, result, messages, phase, turn_no, has_ready, dup_flags, pre, cum_chars)
                continue

            draft, status, phase, format_retries = self._validate_draft(
                turn, result, messages, can_tools, is_hard_final, turn_no,
                patch_active=patch_active, format_retries=format_retries,
            )
            if status == "break":
                break
            if status == "continue" or draft is None:
                continue
            format_retries = 0
            final_obj, state, parsed_dict = draft
            gate_res = await agate(final_obj, state) if agate is not None else self.gate(final_obj, state)
            stop, phase = self._apply_gate(final_obj, parsed_dict, gate_res, result, messages, explore_tools, turn_no)
            if stop:
                return result
            patch_active = self._next_patch_active(result, gate_res)

        if result.output is None:
            result.error_message = result.error_message or f"达到最大步数 ({cfg.max_total_turns}) 仍未产出合法终稿 JSON"
        return result
