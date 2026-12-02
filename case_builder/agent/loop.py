import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple, Type

from pydantic import BaseModel

from ..model.provider import GatewayRequestError, IModelProvider, ToolCall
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
    """AgentLoop 运行策略配置（统一控制探索轮次、门禁修正配额与上下文预算）"""
    max_tool_turns: int = 4
    max_gate_retries: int = 1
    max_total_turns: int = 6
    max_calls_per_turn: int = 4
    dedup_tool_calls: bool = False
    allow_tools_after_reject: bool = True
    max_parse_errors: int = 1
    raise_on_final_parse_error: bool = False
    max_history_tool_chars: int = 28000
    soft_tool_output_chars: int = 2500
    effort_for_turn: Optional[Callable[[int], Optional[str]]] = None
    initial_tool_hint: Optional[str] = None
    final_turn_hint: str = (
        "【重要指令】探索轮次配额已用尽，本轮禁止再调用工具，请直接输出完整的最终结果 JSON。"
    )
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
    protocol: str = "native"
    error_message: str = ""
    messages: List[Dict[str, Any]] = field(default_factory=list)


def _call_signature(tc: ToolCall) -> str:
    try:
        args_repr = json.dumps(tc.arguments, sort_keys=True, ensure_ascii=False)
    except Exception:
        args_repr = str(tc.arguments)
    return f"{tc.name}:{args_repr}"


class AgentLoop:
    """
    统一多轮智能体核心循环（决策 -> 工具执行 -> 终态门禁）：
    - 全程使用标准 messages 历史，静态系统提示与初始上下文前缀永不变动，天然命中前缀 KV-Cache；
    - 门禁驳回时保留上一轮草稿 assistant 消息，使模型精准局部修正而非蒙眼重写；
    - ToolRegistry 从参数模型生成原生 tools 定义，并校验每次调用。
    """

    def __init__(
        self,
        model_provider: IModelProvider,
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

    def run(
        self,
        system_prompt: str,
        initial_user_prompt: str,
        *,
        initial_messages: Optional[List[Dict[str, Any]]] = None,
    ) -> LoopResult:
        cfg = self.config
        result = LoopResult()
        if initial_messages:
            messages: List[Dict[str, Any]] = list(initial_messages)
            if initial_user_prompt:
                messages.append({"role": "user", "content": initial_user_prompt})
        else:
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": initial_user_prompt},
            ]
        result.messages = messages

        tools_payload = self.tools.to_openai_tools() if len(self.tools) > 0 else None

        seen_calls = set()
        cumulative_tool_chars = 0
        gate_rejected = False
        last_gate_allow_tools = False
        force_finalize_next = False
        consecutive_parse_errors = 0

        for turn_no in range(1, max(1, cfg.max_total_turns) + 1):
            result.steps_taken = turn_no
            can_use_tools = (
                tools_payload is not None
                and result.tool_turns < cfg.max_tool_turns
                and not force_finalize_next
                and (not gate_rejected or cfg.allow_tools_after_reject or last_gate_allow_tools)
            )
            force_finalize_next = False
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

            try:
                if can_use_tools:
                    turn = self.model_provider.chat_turn(
                        messages=req_messages, tools=tools_payload, tool_choice="auto",
                        reasoning_effort=effort, response_schema=None,
                    )
                else:
                    turn = self.model_provider.chat_turn(
                        messages=req_messages, tools=None, tool_choice=None,
                        reasoning_effort=effort, response_schema=self.final_schema,
                    )
                result.protocol = turn.protocol
                consecutive_parse_errors = 0
            except GatewayRequestError as exc:
                result.error_message = str(exc)
                if cfg.raise_on_final_parse_error:
                    raise
                break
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

            # 原生工具调用按 ID 一一回填，包括被配额拦截的调用。
            if turn.tool_calls:
                messages.append({
                    "role": "assistant", "content": turn.content,
                    "tool_calls": [
                        {"id": call.id, "type": "function", "function": {
                            "name": call.name,
                            "arguments": call.arguments if isinstance(call.arguments, str)
                                         else json.dumps(call.arguments, ensure_ascii=False),
                        }}
                        for call in turn.tool_calls
                    ],
                })

                # 配额已尽仍试图调工具：直接拦截并明确告知，避免误进终稿 Schema 校验白耗门禁重试
                if not can_use_tools:
                    logger.warning("[%s Step %s] 工具配额已禁用但模型仍请求工具调用，拦截并要求直接输出终稿。", cfg.log_prefix, turn_no)
                    for tc in turn.tool_calls:
                        messages.append({"role": "tool", "tool_call_id": tc.id, "name": tc.name,
                                         "content": f"[工具已禁用] {cfg.final_turn_hint}"})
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
                    if idx > cfg.max_calls_per_turn:
                        output = f"[已跳过] 单轮工具调用超过上限 ({cfg.max_calls_per_turn})"
                    elif short_circuited:
                        output = f"[安全短路] {short_circuit_reason}"
                    elif dup_flags.get(idx, False):
                        output = f"[重复调用已跳过] {tc.name}"
                    else:
                        executed_any = True
                        tres = parallel_results[idx] if idx in parallel_results else self.tools.execute(tc.name, tc.arguments)
                        logged_args = tres.normalized_args or tc.arguments
                        result.tool_history.append(f"Step{turn_no}:{tc.name}({logged_args})")
                        output = tres.output
                        if tres.stop_batch:
                            short_circuited = True
                            short_circuit_reason = tres.stop_batch_reason or "同批后续工具调用已中止。"
                        if (
                            cfg.max_history_tool_chars > 0
                            and cumulative_tool_chars >= cfg.max_history_tool_chars
                            and len(output) > cfg.soft_tool_output_chars
                        ):
                            output = (
                                output[:cfg.soft_tool_output_chars]
                                + "\n... (已达历史工具字符预算，新输出按紧凑模式截断；可用 read_code_lines 精准按行读取)"
                            )
                        cumulative_tool_chars += len(output)
                    messages.append({"role": "tool", "tool_call_id": tc.id, "name": tc.name, "content": output})

                if not executed_any:
                    messages.append({"role": "user", "content": "本轮调用均已跳过，请依据已有证据输出结果。"})
                continue

            # 终态产出解析与门禁验收
            if turn.raw_assistant_msg:
                messages.append(turn.raw_assistant_msg)

            # 响应因 max_tokens 被截断时，绝不静默采信 json_repair 补齐的残缺资产，显式要求精简重写
            if turn.truncated:
                if is_hard_final_turn:
                    result.error_message = "最终响应因长度限制截断"
                    if cfg.raise_on_final_parse_error:
                        raise ValueError(result.error_message)
                    break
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
            if parsed_dict is None:
                # 探索轮（未开启 response_schema）模型返回纯文本收尾时，直接平滑切换至结构化终稿轮，不误扣门禁配额
                if can_use_tools and not is_hard_final_turn:
                    force_finalize_next = True
                    messages.append({
                        "role": "user",
                        "content": "探索阶段已结束，请直接按要求的 JSON Schema 输出完整最终结果。",
                    })
                    continue
                parse_err = "响应正文未包含合法 JSON 对象"
                if is_hard_final_turn:
                    result.error_message = f"最终输出不是合法 JSON: {parse_err}"
                    if cfg.raise_on_final_parse_error:
                        raise ValueError(result.error_message)
                    break
                result.gate_retries += 1
                force_finalize_next = True
                result.gate_history.append({
                    "turn": turn_no,
                    "stage": "SCHEMA_VALIDATE",
                    "passed": False,
                    "grounding_score": 0.0,
                    "issues": [parse_err],
                    "warnings": [],
                })
                messages.append({
                    "role": "user",
                    "content": f"### [JSON 解析失败 - 请输出完整合法 JSON]\n{parse_err}",
                })
                continue

            try:
                final_obj = self.final_schema.model_validate(parsed_dict)
            except Exception as val_err:
                if is_hard_final_turn:
                    result.error_message = f"最终输出 Schema 校验失败: {val_err}"
                    if cfg.raise_on_final_parse_error:
                        raise
                    break
                result.gate_retries += 1
                force_finalize_next = True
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
                    "content": f"### [JSON Schema 校验失败 - 请基于上一轮草稿修正字段类型与结构]\n{str(val_err)[:1000]}",
                })
                continue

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

        if result.output is None:
            if not result.error_message:
                result.error_message = f"达到最大步数 ({cfg.max_total_turns}) 仍未产出合法终稿 JSON"
            if cfg.raise_on_final_parse_error:
                raise RuntimeError(result.error_message)
        return result
