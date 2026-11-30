import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple, Type

from pydantic import BaseModel

from ..model.provider import (
    ToolCall,
    TurnResponse,
    UniversalOpenAICompatibleProvider,
    extract_turn_from_dict,
    flatten_messages_to_prompts,
)
from .tool_registry import ToolRegistry

logger = logging.getLogger(__name__)


@dataclass
class GateResult:
    """终态验收门禁的统一返回结构（CriticValidator / 三层硬门禁共享）"""
    passed: bool
    feedback: str = ""
    record: Optional[Dict[str, Any]] = None
    payload: Any = None
    allow_tools: bool = False


@dataclass
class LoopState:
    """暴露给门禁回调的只读循环状态快照"""
    turn: int
    tool_turns: int
    gate_retries: int
    tool_history: List[str]
    protocol: str


@dataclass
class LoopConfig:
    """AgentLoop 运行策略配置（将 Investigator 与 Healer 的节奏差异收敛为显式参数）"""
    max_tool_turns: int = 4
    max_gate_retries: int = 1
    max_total_turns: int = 6
    max_calls_per_turn: int = 4
    dedup_tool_calls: bool = False
    allow_tools_after_reject: bool = False
    allow_abort: bool = False
    max_parse_errors: int = 1
    raise_on_final_parse_error: bool = False
    keep_recent_tool_turns: int = 2
    max_history_tool_chars: int = 28000
    effort_for_turn: Optional[Callable[[int], Optional[str]]] = None
    initial_tool_hint: Optional[str] = None
    final_turn_hint: str = (
        "【重要指令】探索轮次配额已用尽，本轮禁止再调用工具，请直接输出完整的最终结果 JSON。"
    )
    legacy_structured_schema: Optional[Type[BaseModel]] = None
    log_prefix: str = "AgentLoop"


@dataclass
class LoopResult:
    """AgentLoop 完整执行产出与遥测轨迹"""
    output: Optional[Any] = None
    raw_final_dict: Optional[Dict[str, Any]] = None
    gate_result: Optional[GateResult] = None
    gate_history: List[Dict[str, Any]] = field(default_factory=list)
    steps_taken: int = 0
    tool_turns: int = 0
    gate_retries: int = 0
    tool_history: List[str] = field(default_factory=list)
    protocol: str = "json"
    aborted: bool = False
    abort_reason: str = ""
    error_message: str = ""
    messages: List[Dict[str, Any]] = field(default_factory=list)


def _call_signature(tc: ToolCall) -> str:
    try:
        args_repr = json.dumps(tc.arguments, sort_keys=True, ensure_ascii=False)
    except Exception:
        args_repr = str(tc.arguments)
    return f"{tc.name}:{args_repr}"


def _invoke_provider_turn(
    provider: Any,
    messages: List[Dict[str, Any]],
    tools_payload: Optional[List[Dict[str, Any]]],
    tool_choice: Optional[str],
    reasoning_effort: Optional[str],
    tool_prompt_docs: Optional[str],
    legacy_structured_schema: Optional[Type[BaseModel]],
) -> TurnResponse:
    """
    统一调用大模型回合：
    1. 优先走 IModelProvider.chat_turn（原生 tools + 多轮 messages + auto 降级）；
    2. 兼容仅实现 generate_structured_json 或 complete_json 的旧/鸭子类型 Provider（含历史单测 Mock）。
    """
    if hasattr(provider, "chat_turn"):
        return provider.chat_turn(
            messages=messages,
            tools=tools_payload,
            tool_choice=tool_choice,
            reasoning_effort=reasoning_effort,
            tool_prompt_docs=tool_prompt_docs,
        )

    sys_prompt, usr_prompt = flatten_messages_to_prompts(messages)
    if hasattr(provider, "generate_structured_json") and legacy_structured_schema is not None:
        obj = provider.generate_structured_json(
            system_prompt=sys_prompt,
            user_prompt=usr_prompt,
            schema_model=legacy_structured_schema,
            reasoning_effort=reasoning_effort,
        )
        raw_dict = obj.model_dump() if hasattr(obj, "model_dump") else dict(obj)
        return extract_turn_from_dict(raw_dict, protocol="legacy")

    if hasattr(provider, "complete_json"):
        raw_dict = provider.complete_json(
            sys_prompt,
            usr_prompt,
            reasoning_effort=reasoning_effort,
        )
        return extract_turn_from_dict(raw_dict, protocol="legacy")

    raise TypeError(f"Unsupported model provider: {type(provider).__name__}")


def _compact_old_tool_turns(
    messages: List[Dict[str, Any]],
    tool_turn_indices: List[Tuple[int, List[int]]],
    keep_recent: int,
    max_total_chars: int,
) -> None:
    """
    多轮上下文护栏：仅当历史工具输出总字符超过阈值时，折叠早于最近 keep_recent 轮的工具输出，
    同时保持 messages[0] (system) 与 messages[1] (初始切片) 字节不变，且绝不删除 role=tool 消息。
    """
    if len(tool_turn_indices) <= keep_recent:
        return
    total_chars = sum(
        len(str(messages[idx].get("content") or ""))
        for _turn_no, idxs in tool_turn_indices
        for idx in idxs
        if idx < len(messages)
    )
    if total_chars <= max_total_chars:
        return

    older_turns = tool_turn_indices[:-keep_recent] if keep_recent > 0 else tool_turn_indices
    for turn_no, idxs in older_turns:
        for idx in idxs:
            if idx >= len(messages):
                continue
            cur = str(messages[idx].get("content") or "")
            if len(cur) <= 220 or cur.startswith("[已折叠"):
                continue
            tname = messages[idx].get("name") or f"Step {turn_no}"
            messages[idx] = {
                **messages[idx],
                "content": f"[已折叠第 {turn_no} 轮历史工具输出 `{tname}`，原长 {len(cur)} 字符；如需原文可重新按行读取]",
            }


class AgentLoop:
    """
    统一多轮智能体核心循环（决策 -> 工具执行 -> 终态门禁）：
    - 全程使用标准 messages 历史，静态系统提示与初始上下文前缀永不变动，天然命中前缀 KV-Cache；
    - 门禁驳回时保留上一轮草稿 assistant 消息，使模型精准局部修正而非蒙眼重写；
    - 通过 ToolRegistry 屏蔽原生 OpenAI tools 与文本 JSON 降级协议的差异。
    """

    def __init__(
        self,
        model_provider: Any,
        tools: ToolRegistry,
        final_schema: Type[BaseModel],
        gate: Callable[[Any, LoopState], GateResult],
        config: Optional[LoopConfig] = None,
    ):
        self.model_provider = model_provider
        self.tools = tools
        self.final_schema = final_schema
        self.gate = gate
        self.config = config or LoopConfig()

    def run(self, system_prompt: str, initial_user_prompt: str) -> LoopResult:
        cfg = self.config
        result = LoopResult()
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": initial_user_prompt},
        ]
        result.messages = messages

        tools_payload = self.tools.to_openai_tools() if len(self.tools) > 0 else None
        tool_prompt_docs = self.tools.render_prompt_docs() if len(self.tools) > 0 else None

        seen_calls = set()
        tool_turn_indices: List[Tuple[int, List[int]]] = []
        gate_rejected = False
        last_gate_allow_tools = False
        consecutive_parse_errors = 0

        for turn_no in range(1, max(1, cfg.max_total_turns) + 1):
            result.steps_taken = turn_no
            can_use_tools = (
                tools_payload is not None
                and result.tool_turns < cfg.max_tool_turns
                and (not gate_rejected or cfg.allow_tools_after_reject or last_gate_allow_tools)
            )
            last_gate_allow_tools = False
            is_hard_final_turn = (
                (not can_use_tools and result.gate_retries >= cfg.max_gate_retries)
                or turn_no >= cfg.max_total_turns
            )
            effort = cfg.effort_for_turn(turn_no) if cfg.effort_for_turn else None

            # 仅通过浅拷贝附带本轮瞬时提示，绝不篡改 messages[0..1] 静态前缀
            req_messages = list(messages)
            if turn_no == 1 and can_use_tools and cfg.initial_tool_hint:
                req_messages.append({"role": "user", "content": cfg.initial_tool_hint})
            elif not can_use_tools and cfg.max_tool_turns > 0 and cfg.final_turn_hint:
                # 仅在确实不允许再用工具且历史还没到最后一条相同提示时附加
                if not messages or messages[-1].get("content") != cfg.final_turn_hint:
                    req_messages.append({"role": "user", "content": cfg.final_turn_hint})

            tool_choice = "auto" if can_use_tools else "none"
            try:
                turn = _invoke_provider_turn(
                    provider=self.model_provider,
                    messages=req_messages,
                    tools_payload=tools_payload,
                    tool_choice=tool_choice,
                    reasoning_effort=effort,
                    tool_prompt_docs=tool_prompt_docs,
                    legacy_structured_schema=cfg.legacy_structured_schema,
                )
                result.protocol = turn.protocol
                consecutive_parse_errors = 0
            except Exception as exc:
                consecutive_parse_errors += 1
                logger.warning(
                    "[%s Step %s/%s] 模型调用/解析异常 (%s/%s): %s",
                    cfg.log_prefix,
                    turn_no,
                    cfg.max_total_turns,
                    consecutive_parse_errors,
                    cfg.max_parse_errors,
                    exc,
                )
                if consecutive_parse_errors >= cfg.max_parse_errors or turn_no >= cfg.max_total_turns:
                    result.error_message = f"第 {turn_no} 步模型调用/解析失败: {exc}"
                    if cfg.raise_on_final_parse_error:
                        raise
                    break
                messages.append({
                    "role": "user",
                    "content": f"### Step {turn_no} 输出格式错误\n{str(exc)[:600]}\n请严格输出合法 JSON。",
                })
                continue

            # ── 分支 1：主动中止 (ABORT) ──
            if turn.aborted and cfg.allow_abort:
                result.aborted = True
                result.abort_reason = (
                    str((turn.parsed_dict or {}).get("root_cause_summary") or "").strip()
                    or turn.thought
                    or "智能体主动中止"
                )
                if turn.raw_assistant_msg:
                    messages.append(turn.raw_assistant_msg)
                logger.info("[%s Step %s] action=ABORT: %s", cfg.log_prefix, turn_no, result.abort_reason[:80])
                return result

            # ── 分支 2：空工具调用意图（如 CALL_TOOL 但未填工具名）──
            if turn.empty_tool_call_intent:
                if turn.raw_assistant_msg:
                    messages.append(turn.raw_assistant_msg)
                messages.append({
                    "role": "user",
                    "content": f"### Step {turn_no} 工具调用为空，请补齐有效工具参数或直接输出最终结果 JSON。",
                })
                continue

            # ── 分支 3：工具调用 ──
            if turn.tool_calls:
                is_native_tool_msg = (
                    turn.protocol == "native"
                    and isinstance(turn.raw_assistant_msg.get("tool_calls"), list)
                    and len(turn.raw_assistant_msg["tool_calls"]) > 0
                )
                if turn.raw_assistant_msg:
                    messages.append(turn.raw_assistant_msg)

                # 配额已尽仍试图调工具：直接拦截并明确告知，避免误进终稿 Schema 校验白耗门禁重试
                if not can_use_tools:
                    logger.warning("[%s Step %s] 工具配额已禁用但模型仍请求工具调用，拦截并要求直接输出终稿。", cfg.log_prefix, turn_no)
                    if is_native_tool_msg:
                        for tc in turn.tool_calls:
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "name": tc.name,
                                "content": f"[工具已禁用] {cfg.final_turn_hint}",
                            })
                    else:
                        messages.append({"role": "user", "content": cfg.final_turn_hint})
                    continue

                result.tool_turns += 1
                logger.info(
                    "[%s Step %s | 工具轮 %s/%s] tools=%s",
                    cfg.log_prefix,
                    turn_no,
                    result.tool_turns,
                    cfg.max_tool_turns,
                    [tc.name for tc in turn.tool_calls[:cfg.max_calls_per_turn]],
                )

                batch_msg_indices: List[int] = []
                obs_parts: List[str] = []
                if turn.thought and not is_native_tool_msg:
                    obs_parts.append(f"### Step {turn_no} Thought: {turn.thought}")

                short_circuited = False
                short_circuit_reason = ""
                executed_any = False

                # 若本批可执行工具均声明为 parallel_safe 且数量 >= 2，则真并发执行后按原序回填消息
                batch_limit = min(len(turn.tool_calls), cfg.max_calls_per_turn)
                runnable_indices: List[int] = []
                dup_flags: Dict[int, bool] = {}
                for idx in range(1, batch_limit + 1):
                    tc = turn.tool_calls[idx - 1]
                    if cfg.dedup_tool_calls:
                        sig = _call_signature(tc)
                        if sig in seen_calls:
                            dup_flags[idx] = True
                            continue
                        seen_calls.add(sig)
                    dup_flags[idx] = False
                    runnable_indices.append(idx)

                can_parallel_batch = (
                    len(runnable_indices) >= 2
                    and all(
                        (spec := self.tools.get(turn.tool_calls[i - 1].name)) is not None and spec.parallel_safe
                        for i in runnable_indices
                    )
                )
                parallel_results: Dict[int, Any] = {}
                if can_parallel_batch:
                    with ThreadPoolExecutor(max_workers=min(4, len(runnable_indices))) as pool:
                        futs = {
                            i: pool.submit(
                                self.tools.execute,
                                turn.tool_calls[i - 1].name,
                                turn.tool_calls[i - 1].arguments,
                            )
                            for i in runnable_indices
                        }
                        for i, fut in futs.items():
                            parallel_results[i] = fut.result()

                for idx, tc in enumerate(turn.tool_calls, 1):
                    # 超过单轮最大调用数的尾部项
                    if idx > cfg.max_calls_per_turn:
                        if is_native_tool_msg:
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "name": tc.name,
                                "content": f"[已跳过] 单轮工具调用超过上限 ({cfg.max_calls_per_turn})",
                            })
                            batch_msg_indices.append(len(messages) - 1)
                        continue

                    if short_circuited:
                        if is_native_tool_msg:
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "name": tc.name,
                                "content": f"[安全短路] {short_circuit_reason}",
                            })
                            batch_msg_indices.append(len(messages) - 1)
                        continue

                    if dup_flags.get(idx, False):
                        dup_msg = f"[重复调用已跳过] {tc.name}"
                        if is_native_tool_msg:
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "name": tc.name,
                                "content": dup_msg,
                            })
                            batch_msg_indices.append(len(messages) - 1)
                        else:
                            obs_parts.append(f"#### Tool {idx}: `{tc.name}`\n{dup_msg}")
                        continue

                    executed_any = True
                    tres = (
                        parallel_results[idx]
                        if idx in parallel_results
                        else self.tools.execute(tc.name, tc.arguments)
                    )
                    logged_args = tres.normalized_args or tc.arguments
                    result.tool_history.append(f"Step{turn_no}:{tc.name}({logged_args})")

                    if is_native_tool_msg:
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "name": tc.name,
                            "content": tres.output,
                        })
                        batch_msg_indices.append(len(messages) - 1)
                    else:
                        obs_parts.append(f"#### Tool {idx}: `{tc.name}`\n{tres.output}")

                    if tres.stop_batch:
                        short_circuited = True
                        short_circuit_reason = tres.stop_batch_reason or "同批后续工具调用已被安全短路中止。"
                        if not is_native_tool_msg and idx < batch_limit:
                            obs_parts.append(f"#### [安全短路] {short_circuit_reason}")

                if not is_native_tool_msg:
                    if not obs_parts:
                        obs_text = "工具调用为空或全部重复，请直接依据现有全部证据输出最终结果 JSON。"
                    else:
                        obs_text = "\n\n".join(obs_parts)
                    messages.append({"role": "user", "content": obs_text})
                    batch_msg_indices.append(len(messages) - 1)
                elif not executed_any:
                    messages.append({
                        "role": "user",
                        "content": "本轮工具调用均已跳过或重复，请直接依据现有全部证据输出最终结果 JSON。",
                    })

                if batch_msg_indices:
                    tool_turn_indices.append((turn_no, batch_msg_indices))
                    _compact_old_tool_turns(
                        messages,
                        tool_turn_indices,
                        keep_recent=cfg.keep_recent_tool_turns,
                        max_total_chars=cfg.max_history_tool_chars,
                    )
                continue

            # ── 分支 4：终态产出解析与门禁验收 ──
            if turn.raw_assistant_msg:
                messages.append(turn.raw_assistant_msg)

            # 响应因 max_tokens 被截断时，绝不静默采信 json_repair 补齐的残缺资产，显式要求精简重写
            if turn.truncated and not is_hard_final_turn:
                result.gate_retries += 1
                gate_rejected = True
                result.gate_history.append({
                    "turn": turn_no,
                    "stage": "LENGTH_TRUNCATED",
                    "passed": False,
                    "grounding_score": 0.0,
                    "issues": ["模型响应达到 max_tokens 长度上限被截断，拒绝采信残缺 JSON"],
                    "warnings": [],
                })
                logger.warning("[%s Step %s] 响应因 max_tokens 截断，拒绝静默修补，要求精简重出完整 JSON。", cfg.log_prefix, turn_no)
                messages.append({
                    "role": "user",
                    "content": (
                        "### [输出因达到最大长度上限被截断 - 拒绝残缺 JSON]\n"
                        "上一轮输出未完整闭合（finish_reason=length）。请精简各字段冗长描述、避免重复示例，"
                        "重新输出完整、合法且无截断的最终结果 JSON。"
                    ),
                })
                continue

            parsed_dict = turn.parsed_dict
            parse_err: Optional[str] = None
            if parsed_dict is None:
                try:
                    parsed_dict, _ = UniversalOpenAICompatibleProvider._parse_dict_with_meta(turn.content)
                except ValueError as ve:
                    parse_err = str(ve)

            if parse_err is not None or parsed_dict is None:
                trunc_hint = "（检测到上次输出达到 max_tokens 截断，请精简冗长描述后输出完整 JSON）" if turn.truncated else ""
                if is_hard_final_turn:
                    result.error_message = f"最终输出不是合法 JSON: {parse_err}"
                    if cfg.raise_on_final_parse_error:
                        raise ValueError(result.error_message)
                    break
                result.gate_retries += 1
                result.gate_history.append({
                    "turn": turn_no,
                    "stage": "SCHEMA_VALIDATE",
                    "passed": False,
                    "grounding_score": 0.0,
                    "issues": [f"非合法 JSON: {(parse_err or '')[:260]}"],
                    "warnings": [],
                })
                messages.append({
                    "role": "user",
                    "content": f"### [JSON 解析失败 - 请输出完整合法 JSON]{trunc_hint}\n{(parse_err or '')[:800]}",
                })
                continue

            try:
                final_obj = self.final_schema.model_validate(parsed_dict)
            except Exception as val_err:
                trunc_hint = "（上次响应因达到长度上限被截断，请精简字段说明确保 JSON 完整闭合）" if turn.truncated else ""
                if is_hard_final_turn:
                    result.error_message = f"最终输出 Schema 校验失败: {val_err}"
                    if cfg.raise_on_final_parse_error:
                        raise
                    break
                result.gate_retries += 1
                result.gate_history.append({
                    "turn": turn_no,
                    "stage": "SCHEMA_VALIDATE",
                    "passed": False,
                    "grounding_score": 0.0,
                    "issues": [str(val_err)[:300]],
                    "warnings": [],
                })
                logger.warning("[%s Schema 校验驳回 Step %s] %s", cfg.log_prefix, turn_no, str(val_err)[:160])
                messages.append({
                    "role": "user",
                    "content": f"### [JSON Schema 校验失败 - 请基于上一轮草稿修正字段类型与结构]{trunc_hint}\n{str(val_err)[:1000]}",
                })
                continue

            # 支持终稿内显式声明 ABORT（如 Healer 统一协议）
            if cfg.allow_abort and str(getattr(final_obj, "action", "") or "").upper() == "ABORT":
                result.aborted = True
                result.abort_reason = (
                    str(getattr(final_obj, "root_cause_summary", "") or "").strip()
                    or str(getattr(final_obj, "thought", "") or "").strip()
                    or "智能体主动中止"
                )
                return result

            state = LoopState(
                turn=turn_no,
                tool_turns=result.tool_turns,
                gate_retries=result.gate_retries,
                tool_history=list(result.tool_history),
                protocol=result.protocol,
            )
            gate_res = self.gate(final_obj, state)
            if gate_res.record is not None:
                result.gate_history.append(gate_res.record)

            result.output = final_obj
            result.raw_final_dict = parsed_dict
            result.gate_result = gate_res

            if gate_res.passed:
                return result

            # 门禁未通过：检查是否还有独立门禁修正配额
            if result.gate_retries >= cfg.max_gate_retries or turn_no >= cfg.max_total_turns:
                return result

            result.gate_retries += 1
            gate_rejected = True
            last_gate_allow_tools = bool(gate_res.allow_tools)
            logger.warning(
                "[%s 门禁驳回 修正 %s/%s] %s",
                cfg.log_prefix,
                result.gate_retries,
                cfg.max_gate_retries,
                (gate_res.feedback or "").splitlines()[0][:120],
            )
            messages.append({
                "role": "user",
                "content": gate_res.feedback or "验收门禁未通过，请基于上一轮草稿修正后重新提交。",
            })

        if result.output is None and not result.aborted:
            if not result.error_message:
                result.error_message = f"达到最大步数 ({cfg.max_total_turns}) 仍未产出合法终稿 JSON"
            if cfg.raise_on_final_parse_error:
                raise RuntimeError(result.error_message)
        return result
