"""Clean linear agentic engine: Prepare -> Explore/Draft/Patch -> Dual-Tier Verify -> Linear Stage 2."""
from __future__ import annotations

import contextvars
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Literal, Optional, Sequence, Set, Tuple, Type

from pydantic import BaseModel

from ..deliver.schema import (
    AssetPatch,
    CriticFinding,
    CriticReport,
    FeatureAsset,
    SemanticReport,
    TestCase,
    TestCaseBatch,
    apply_patch,
    format_validation_error,
    parse_model_list_resilient,
    render_prompt_skeleton,
    stage1_json_schema,
)
from ..substrate.codegraph import BackendSlice, CodeGraphStore
from ..substrate.discovery import ClientDiscoverer, ClientEntry, EntryEvidence, PathNormalizer
from ..substrate.workspace import (
    ProjectConfig,
    RepoIndex,
    fence_language_for_path,
    format_rules_prompt,
    match_rules,
)
from ..verify.critic import (
    CriticValidator,
    EvidenceContext,
    ObservedSourceIndex,
    apply_verification_tiers,
    ensure_critic_report,
    merge_findings,
)
from ..verify.judge import SemanticJudge
from .llm import (
    GatewayRequestError,
    IModelProvider,
    RunTelemetry,
    SchemaSpec,
    ToolCall,
    bind_run_telemetry,
    current_entry_label,
    llm_call_stage,
    record_llm_timings,
    summarize_llm_timings,
    telemetry_entry_scope,
)
from .tools import EvidenceLedger, ReadOnlyToolkit, ToolRegistry

logger = logging.getLogger(__name__)

READY_TO_DRAFT_TOOL = "ready_to_draft"
_READY_TO_DRAFT_SCHEMA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": READY_TO_DRAFT_TOOL,
        "description": "当所需源码证据已全部查证完毕、准备输出结构化终稿 JSON 时调用。",
        "parameters": {"type": "object", "properties": {"summary": {"type": "string", "description": "关键发现摘要"}}},
    },
}

_CODE_DISCOVERY_CODES = frozenset({
    "UNOBSERVED_ANCHOR",
    "ANCHOR_LINE_UNOBSERVED",
    "ANCHOR_LINE_OUT_OF_RANGE",
    "MISSING_SOURCE_ANCHOR",
    "ANCHOR_SYMBOL_NOT_FOUND",
    "HIGH_ANOMALY_ALL_INFERRED",
    "EMPTY_RULES",
})

_STAGE1_SYSTEM_PROMPT = f"""你是具备自主源码调查能力的产品需求分析师与全栈架构专家。
基于提供的静态证据包与只读调查工具，逆向还原该入口对应的业务需求规格（SRS）与可证伪的原子业务规则。

【调查与实证纪律】
1. 仅在上下文存在盲区、截断或间接调用时按需调用只读工具（`codegraph_explore` / `read_code_lines` / `search_code` / `outline_file`）；证据清晰时直接输出单个合法 JSON 对象。
2. `code_anchor` 必须指向本轮已内联或工具读取过的真实文件与行号（同文件多段用逗号 `a.ts:10-20,40-50`，跨文件用分号 `a.ts:10-20; b.java:30-45`）；无本地源码的外部依赖标注 `【契约推演】`。
3. 一条业务规则只描述一个可被锚点源码直接证实的原子行为；禁止编造常量、默认文案或未展示接口。

【输出 JSON 结构参考】
{render_prompt_skeleton(FeatureAsset, exclude_fields=("test_cases", "metadata", "anchor", "verification_tier"))}"""

_STAGE2_FOLLOWUP_PROMPT = f"""Stage 1 业务规则与需求规格已通过实证核验。请基于上述源码与业务规则，生成 6~10 条覆盖 `POSITIVE | NEGATIVE | BOUNDARY | SECURITY` 四类的端到端测试用例。
要求：
1. 每条用例通过 `related_rules` 关联对应 `rule_id`；
2. 禁止将前端内部 UI/Loading 状态变量作为用户输入项；
3. 仅输出单个符合以下结构的 JSON 对象：
{render_prompt_skeleton(TestCaseBatch)}"""

_STAGE2_SYSTEM_PROMPT = f"""你是资深质量保障架构师。请依据给定的功能需求规格、业务规则与关联源码片段，设计 6~10 条覆盖 `POSITIVE | NEGATIVE | BOUNDARY | SECURITY` 的端到端测试用例。
要求：通过 `related_rules` 关联 `rule_id`，禁止将内部 UI/Loading 状态当用户输入，仅输出单个合法 JSON 对象：
{render_prompt_skeleton(TestCaseBatch)}"""


# ---------------------------------------------------------------------------
# Compact Bounded AgentLoop
# ---------------------------------------------------------------------------

LoopPhase = Literal["EXPLORE", "SYNTHESIZE"]


@dataclass
class GateResult:
    passed: bool
    feedback: str = ""
    record: Optional[Dict[str, Any]] = None
    payload: Any = None
    allow_tools: bool = False
    retry_kind: Literal["evidence", "semantic", "default"] = "default"


@dataclass
class LoopState:
    turn: int
    tool_turns: int
    gate_retries: int
    raw_final_dict: Optional[Dict[str, Any]] = None
    messages_snapshot: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class LoopConfig:
    max_tool_turns: int = 3
    max_gate_retries: int = 1
    max_total_turns: int = 6
    max_calls_per_turn: int = 4
    max_format_retries: int = 1
    max_post_reject_tool_turns: int = 1
    separate_evidence_retry: bool = True
    max_history_tool_chars: int = 14000
    soft_tool_output_chars: int = 1800
    initial_phase: Optional[LoopPhase] = None
    stage_prefix: str = ""
    raise_on_failure: bool = False


@dataclass
class LoopResult:
    output: Optional[Any] = None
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
    error_message: str = ""


def _call_sig(tc: ToolCall) -> str:
    try:
        return f"{tc.name}:{json.dumps(tc.arguments, sort_keys=True, ensure_ascii=False)}"
    except Exception:
        return f"{tc.name}:{tc.arguments}"


def _fold_invalid_msg(raw_msg: Optional[Dict[str, Any]], *, truncated: bool) -> Optional[Dict[str, Any]]:
    if not raw_msg:
        return None
    if truncated:
        return {"role": "assistant", "content": "[上一轮输出因触及 max_tokens 被截断，已丢弃残缺正文]"}
    content = str(raw_msg.get("content") or "")
    if len(content) <= 4000:
        return raw_msg
    return {**raw_msg, "content": content[:800] + f"\n... (已折叠 {len(content) - 1600} 字符无效正文) ...\n" + content[-800:]}


class _BoundedLoop:
    """Minimal sync multi-turn explore -> synthesize -> gate -> patch loop."""

    def __init__(
        self,
        provider: IModelProvider,
        tools: ToolRegistry,
        final_model: Type[BaseModel],
        gate: Callable[[Any, LoopState], GateResult],
        config: LoopConfig,
        *,
        final_schema_spec: Optional[SchemaSpec] = None,
        patch_model: Optional[Type[BaseModel]] = None,
        patch_merger: Optional[Callable[[Any, Any], Any]] = None,
        can_use_patch: Optional[Callable[[Any], bool]] = None,
    ) -> None:
        self.provider = provider
        self.tools = tools
        self.final_model = final_model
        self.final_schema_spec = final_schema_spec or final_model
        self.gate = gate
        self.cfg = config
        self.patch_model = patch_model
        self.patch_merger = patch_merger
        self.can_use_patch = can_use_patch

    def run(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        initial_messages: Optional[List[Dict[str, Any]]] = None,
    ) -> LoopResult:
        cfg = self.cfg
        if initial_messages:
            messages = list(initial_messages) + ([{"role": "user", "content": user_prompt}] if user_prompt else [])
        else:
            messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}]

        result = LoopResult(messages=messages)
        base_tools = self.tools.to_openai_tools() if len(self.tools) > 0 else None
        explore_tools = ([*base_tools, _READY_TO_DRAFT_SCHEMA] if (base_tools and cfg.max_tool_turns >= 2) else base_tools)
        phase: LoopPhase = (
            cfg.initial_phase if (explore_tools and cfg.max_tool_turns > 0 and cfg.initial_phase in ("EXPLORE", "SYNTHESIZE"))
            else ("EXPLORE" if (explore_tools and cfg.max_tool_turns > 0) else "SYNTHESIZE")
        )

        seen_calls: Set[str] = set()
        cum_tool_chars = 0
        format_retries = 0
        patch_active = False
        lbl = current_entry_label()
        tag = f"[{lbl}] " if lbl else ""

        for turn_no in range(1, max(1, cfg.max_total_turns) + 1):
            result.steps_taken = turn_no
            eff_max_tools = cfg.max_tool_turns + result.extra_tool_turns_granted
            if result.tool_turns >= eff_max_tools:
                phase = "SYNTHESIZE"
            can_tools = bool(phase == "EXPLORE" and explore_tools)

            stage_label = cfg.stage_prefix or ("EXPLORE" if can_tools else ("PATCH" if (patch_active and self.patch_model) else "SYNTHESIZE"))
            schema_spec: Optional[SchemaSpec] = None if can_tools else (self.patch_model if (patch_active and self.patch_model) else self.final_schema_spec)

            try:
                with llm_call_stage(stage_label):
                    turn = self.provider.chat_turn(
                        messages=list(messages),
                        tools=explore_tools if can_tools else None,
                        tool_choice="auto" if can_tools else None,
                        response_schema=schema_spec,
                    )
            except GatewayRequestError as exc:
                result.error_message = str(exc)
                if cfg.raise_on_failure:
                    raise
                break

            # Branch A: Tool calls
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
                                "arguments": json.dumps(c.arguments, ensure_ascii=False),
                            },
                        }
                        for c in turn.tool_calls
                    ],
                })
                if not can_tools:
                    messages.extend(
                        {"role": "tool", "tool_call_id": c.id, "name": c.name, "content": "[工具已禁用] 请直接输出合法 JSON。"}
                        for c in turn.tool_calls
                    )
                    continue

                has_ready = any(c.name == READY_TO_DRAFT_TOOL for c in turn.tool_calls)
                if any(c.name != READY_TO_DRAFT_TOOL for c in turn.tool_calls):
                    result.tool_turns += 1
                    tnames = [tc.name for tc in turn.tool_calls[: cfg.max_calls_per_turn] if tc.name != READY_TO_DRAFT_TOOL]
                    logger.info("[Loop] %sStep %s/%s | 调工具 (%s/%s): %s", tag, turn_no, cfg.max_total_turns, result.tool_turns, eff_max_tools, ", ".join(tnames))

                runnable: List[int] = []
                dup_flags: Dict[int, bool] = {}
                for idx in range(1, min(len(turn.tool_calls), cfg.max_calls_per_turn) + 1):
                    tc = turn.tool_calls[idx - 1]
                    if tc.name == READY_TO_DRAFT_TOOL:
                        dup_flags[idx] = False
                    elif (sig := _call_sig(tc)) in seen_calls:
                        dup_flags[idx] = True
                    else:
                        seen_calls.add(sig)
                        dup_flags[idx] = False
                        runnable.append(idx)

                pre: Dict[int, Any] = {}
                if len(runnable) >= 2 and all((sp := self.tools.get(turn.tool_calls[i - 1].name)) and sp.parallel_safe for i in runnable):
                    with ThreadPoolExecutor(max_workers=min(4, len(runnable))) as pool:
                        futs = {
                            i: pool.submit(
                                contextvars.copy_context().run,
                                self.tools.execute,
                                turn.tool_calls[i - 1].name,
                                turn.tool_calls[i - 1].arguments,
                            )
                            for i in runnable
                        }
                        pre = {i: f.result() for i, f in futs.items()}

                for idx, tc in enumerate(turn.tool_calls, 1):
                    if tc.name == READY_TO_DRAFT_TOOL:
                        out = "[已确认进入结构化终稿阶段，请按 JSON Schema 输出完整结果]"
                    elif idx > cfg.max_calls_per_turn:
                        out = f"[已跳过] 单轮工具调用超过上限 ({cfg.max_calls_per_turn})"
                    elif dup_flags.get(idx):
                        out = f"[重复调用已跳过] {tc.name}"
                    else:
                        tres = pre[idx] if idx in pre else self.tools.execute(tc.name, tc.arguments)
                        result.tool_history.append(f"Step{turn_no}:{tc.name}({tres.normalized_args or tc.arguments})")
                        out = tres.output
                        if cfg.max_history_tool_chars > 0 and cum_tool_chars >= cfg.max_history_tool_chars and len(out) > cfg.soft_tool_output_chars:
                            out = out[:cfg.soft_tool_output_chars] + "\n... (已达历史工具字符预算，已按紧凑模式截断)"
                        cum_tool_chars += len(out)
                    messages.append({"role": "tool", "tool_call_id": tc.id, "name": tc.name, "content": out})

                if has_ready or result.tool_turns >= eff_max_tools:
                    phase = "SYNTHESIZE"
                continue

            # Branch B: Truncated or non-JSON draft
            can_fallback_prev = bool(patch_active and result.output is not None)
            if turn.truncated:
                if folded := _fold_invalid_msg(turn.raw_assistant_msg, truncated=True):
                    messages.append(folded)
                format_retries += 1
                msg_txt = "模型响应达到 max_tokens 长度上限被截断，拒绝采信残缺 JSON"
                logger.warning("[Loop] %sStep %s/%s 输出截断 (%s/%s)", tag, turn_no, cfg.max_total_turns, format_retries, cfg.max_format_retries)
                result.gate_history.append({
                    "turn": turn_no, "stage": "LENGTH_TRUNCATED", "passed": False, "grounding_score": 0.0,
                    "issues": [msg_txt], "warnings": [],
                    "findings": [{"code": "LENGTH_TRUNCATED", "severity": "ISSUE", "stage": "LENGTH_TRUNCATED", "message": msg_txt}],
                })
                if format_retries > cfg.max_format_retries or turn_no >= cfg.max_total_turns:
                    result.error_message = "局部补丁截断，已回退保留上一轮草稿" if can_fallback_prev else msg_txt
                    if cfg.raise_on_failure and not can_fallback_prev:
                        raise ValueError(result.error_message)
                    break
                messages.append({"role": "user", "content": "### [输出因长度上限截断]\n请精简描述，重新输出完整、合法的 JSON 对象。"})
                phase = "SYNTHESIZE"
                continue

            if turn.parsed_dict is None:
                if folded := _fold_invalid_msg(turn.raw_assistant_msg, truncated=False):
                    messages.append(folded)
                if can_tools and turn_no < cfg.max_total_turns:
                    messages.append({"role": "user", "content": "探索已结束，请直接按要求的 JSON Schema 输出完整合法 JSON 对象。"})
                    phase = "SYNTHESIZE"
                    continue
                format_retries += 1
                msg_txt = "响应正文未包含合法 JSON 对象"
                logger.warning("[Loop] %sStep %s/%s 未输出合法 JSON (%s/%s)", tag, turn_no, cfg.max_total_turns, format_retries, cfg.max_format_retries)
                result.gate_history.append({
                    "turn": turn_no, "stage": "SCHEMA_VALIDATE", "passed": False, "grounding_score": 0.0,
                    "issues": [msg_txt], "warnings": [],
                    "findings": [{"code": "SCHEMA_INVALID_JSON", "severity": "ISSUE", "stage": "SCHEMA_VALIDATE", "message": msg_txt}],
                })
                if format_retries > cfg.max_format_retries or turn_no >= cfg.max_total_turns:
                    result.error_message = "局部补丁非合法 JSON，已回退上一轮草稿" if can_fallback_prev else msg_txt
                    if cfg.raise_on_failure and not can_fallback_prev:
                        raise ValueError(result.error_message)
                    break
                messages.append({"role": "user", "content": "### [JSON 解析失败]\n请直接输出单个以 `{` 开头、以 `}` 结尾的合法 JSON 对象。"})
                phase = "SYNTHESIZE"
                continue

            if turn.raw_assistant_msg:
                messages.append(turn.raw_assistant_msg)

            # Branch C: Pydantic schema validation (with compact schema_guard feedback)
            active_model: Type[BaseModel] = self.final_model
            is_full_dict = ("feature_name" in turn.parsed_dict and "business_rules" in turn.parsed_dict) and not any(
                k.startswith(("upsert_", "remove_")) for k in turn.parsed_dict
            )
            try:
                if patch_active and self.patch_model and self.patch_merger and result.output is not None and not is_full_dict:
                    active_model = self.patch_model
                    patch_obj = self.patch_model.model_validate(turn.parsed_dict)
                    final_obj = self.patch_merger(result.output, patch_obj)
                    final_dict = final_obj.model_dump() if isinstance(final_obj, BaseModel) else turn.parsed_dict
                else:
                    final_obj = self.final_model.model_validate(turn.parsed_dict)
                    final_dict = turn.parsed_dict
            except Exception as exc:
                if turn.raw_assistant_msg and messages and messages[-1] is turn.raw_assistant_msg:
                    if folded := _fold_invalid_msg(turn.raw_assistant_msg, truncated=False):
                        messages[-1] = folded
                compact_err = format_validation_error(exc, raw_data=turn.parsed_dict, root_model=active_model)
                format_retries += 1
                logger.warning(
                    "[Loop] %sStep %s/%s Schema 校验失败 (%s/%s): %s",
                    tag, turn_no, cfg.max_total_turns, format_retries, cfg.max_format_retries, compact_err.splitlines()[0][:140],
                )
                result.gate_history.append({
                    "turn": turn_no, "stage": "SCHEMA_VALIDATE", "passed": False, "grounding_score": 0.0,
                    "issues": [compact_err[:300]], "warnings": [],
                    "findings": [{"code": "SCHEMA_VALIDATION_ERROR", "severity": "ISSUE", "stage": "SCHEMA_VALIDATE", "message": compact_err[:300]}],
                })
                if format_retries > cfg.max_format_retries or turn_no >= cfg.max_total_turns:
                    result.error_message = (
                        f"局部补丁 Schema 校验失败，已回退保留上一轮草稿: {compact_err}"
                        if can_fallback_prev
                        else f"最终输出 Schema 校验失败: {compact_err}"
                    )
                    if cfg.raise_on_failure and not can_fallback_prev:
                        raise
                    break
                messages.append({"role": "user", "content": f"### [JSON Schema 校验失败 - 请仅修正以下字段后重新输出合法 JSON]\n{compact_err}"})
                phase = "SYNTHESIZE"
                continue

            # Branch D: Gate verification
            format_retries = 0
            state = LoopState(
                turn=turn_no, tool_turns=result.tool_turns, gate_retries=result.gate_retries,
                raw_final_dict=final_dict, messages_snapshot=list(messages),
            )
            gate_res = self.gate(final_obj, state)
            if gate_res.record is not None:
                result.gate_history.append(gate_res.record)
            result.output, result.raw_final_dict, result.gate_result = final_obj, final_dict, gate_res

            if gate_res.passed or turn_no >= cfg.max_total_turns:
                return result

            if cfg.separate_evidence_retry and gate_res.retry_kind == "evidence":
                if result.evidence_retries >= cfg.max_gate_retries:
                    return result
                result.evidence_retries += 1
            elif cfg.separate_evidence_retry and gate_res.retry_kind == "semantic":
                if result.semantic_retries >= cfg.max_gate_retries:
                    return result
                result.semantic_retries += 1
            elif result.gate_retries >= cfg.max_gate_retries:
                return result

            result.gate_retries += 1
            if gate_res.allow_tools and explore_tools is not None and result.tool_turns >= (cfg.max_tool_turns + result.extra_tool_turns_granted):
                if result.extra_tool_turns_granted < cfg.max_post_reject_tool_turns:
                    result.extra_tool_turns_granted += 1
            can_re_explore = bool(
                gate_res.allow_tools and explore_tools is not None and result.tool_turns < (cfg.max_tool_turns + result.extra_tool_turns_granted)
            )
            first_iss = (gate_res.record.get("issues") or [""])[0][:120] if isinstance(gate_res.record, dict) else ""
            logger.warning(
                "[Loop] %sStep %s/%s 门禁驳回 (kind=%s, 补查=%s): %s",
                tag, turn_no, cfg.max_total_turns, gate_res.retry_kind, can_re_explore, first_iss,
            )
            phase = "EXPLORE" if can_re_explore else "SYNTHESIZE"
            patch_active = bool(
                self.patch_model and self.patch_merger and result.output is not None
                and (self.can_use_patch is None or self.can_use_patch(result.output))
            )
            messages.append({"role": "user", "content": gate_res.feedback or "验收门禁未通过，请基于上一轮草稿修正。"})

        if result.output is None and not result.error_message:
            result.error_message = f"达到最大步数 ({cfg.max_total_turns}) 仍未产出合法终稿 JSON"
        return result


# ---------------------------------------------------------------------------
# Engine — Clean Linear Pipeline (No Speculative Stage 2 Complexity)
# ---------------------------------------------------------------------------

@dataclass
class EngineConfig:
    mode: Literal["full", "srs"] = "full"
    max_explore_turns: int = 3
    max_critic_retries: int = 1
    semantic_mode: Literal["strict", "warn", "off"] = "strict"
    cascade_semantic: bool = True
    stage2_shared_prefix_max_chars: int = 140000
    max_backend_slice_chars: int = 18000
    max_single_snippet_chars: int = 3500
    workers: int = 3


@dataclass
class EntryBundle:
    entry: ClientEntry
    client_evidence: EntryEvidence
    backend_slices: List[BackendSlice]
    anomalies: List[Tuple[str, str, str]]
    toolkit: ReadOnlyToolkit
    evidence_context: EvidenceContext
    user_prompt: str
    applied_rule_ids: List[str] = field(default_factory=list)


@dataclass
class EntryOutcome:
    entry: ClientEntry
    asset: Optional[FeatureAsset]
    critic_report: CriticReport
    semantic_report: Optional[SemanticReport]
    passed: bool
    duration_ms: int = 0
    timings: List[Dict[str, Any]] = field(default_factory=list)
    error: str = ""


class Engine:
    """Thread-safe linear, evidence-grounded feature synthesis & verification engine."""

    def __init__(
        self,
        project_root: str,
        provider: IModelProvider,
        *,
        verifier_provider: Optional[IModelProvider] = None,
        config: Optional[EngineConfig] = None,
        project_config: Optional[ProjectConfig] = None,
        discoverer: Optional[ClientDiscoverer] = None,
        codegraph: Optional[CodeGraphStore] = None,
        normalizer: Optional[PathNormalizer] = None,
    ) -> None:
        self.project_root = os.path.realpath(os.path.abspath(project_root))
        self.provider = provider
        self.verifier_provider = verifier_provider or provider
        self.cfg = config or EngineConfig()
        self.project_config = project_config or ProjectConfig()
        self.repo_index = RepoIndex(self.project_root)
        self.codegraph = codegraph or CodeGraphStore(self.project_root, repo_index=self.repo_index)
        self.discoverer = discoverer or ClientDiscoverer(
            self.project_root, config=self.project_config, repo_index=self.repo_index
        )
        self.normalizer = normalizer or PathNormalizer.auto_detect(
            self.project_root, self.discoverer.client_root, config=self.project_config, repo_index=self.repo_index
        )
        self._routes_lock = threading.Lock()
        self._routes_cache: Optional[Tuple[Any, ...]] = None

    def _get_routes(self) -> Tuple[Any, ...]:
        cached = self._routes_cache
        if cached is not None:
            return cached
        with self._routes_lock:
            if self._routes_cache is None:
                self._routes_cache = tuple(self.codegraph.list_routes())
            return self._routes_cache

    def _format_backend_slices(
        self,
        slices: List[BackendSlice],
    ) -> Tuple[str, Dict[str, List[Tuple[int, int]]]]:
        if not slices:
            return "未检测到匹配的本地后端切片。", {}
        unique: Dict[Tuple[str, int, int], Tuple[int, str, str, str]] = {}
        summary_entries: List[Tuple[str, Any]] = []
        for sl in slices:
            if not sl.matched:
                summary_entries.append(("raw", f"- [外部/未匹配] `{sl.route_method} {sl.route_path}`"))
                continue
            summary_entries.append(("raw", f"- 接口/通道: `{sl.route_name}` (`{sl.controller_file}:{sl.controller_line}`)"))
            for node in sl.call_tree:
                summary_entries.append(("node", node))
                key = (node.file_path, node.start_line, node.end_line)
                if node.code_snippet and key not in unique:
                    unique[key] = (node.depth, node.kind, node.name, node.code_snippet)

        merged: Dict[Tuple[str, int, int], Tuple[int, str, str, str, Set[Tuple[str, int, int]]]] = {}
        by_file: Dict[str, List[Tuple[Tuple[str, int, int], Tuple[int, str, str, str]]]] = {}
        for k, v in sorted(unique.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2])):
            by_file.setdefault(k[0], []).append((k, v))

        for fp, items in by_file.items():
            flines = self.repo_index.read_lines(fp)
            for k, (depth, kind, name, code) in items:
                sline, eline = k[1], k[2]
                prev_k = next(
                    (mk for mk in merged if mk[0] == fp and mk[1] > 0 and 0 < sline - mk[2] - 1 <= 30),
                    None,
                )
                if prev_k is not None and flines and eline <= len(flines):
                    new_end = max(prev_k[2], eline)
                    mcode = "\n".join(f"{ln}: {flines[ln - 1].rstrip()}" for ln in range(prev_k[1], new_end + 1))
                    if len(mcode) <= self.cfg.max_single_snippet_chars:
                        pd, pk, pn, _, porig = merged.pop(prev_k)
                        merged[(fp, prev_k[1], new_end)] = (min(pd, depth), pk, f"{pn}, {name}", mcode, porig | {k})
                        continue
                merged[k] = (depth, kind, name, code, {k})

        ordered = sorted(merged.items(), key=lambda kv: (kv[1][0], kv[0][0], kv[0][1]))
        blocks: List[str] = []
        inlined_keys: Set[Tuple[str, int, int]] = set()
        included_ranges: Dict[str, List[Tuple[int, int]]] = {}
        used_chars = omitted = 0

        for (fp, sln, eln), (_depth, _kind, name, code, orig_keys) in ordered:
            lang = fence_language_for_path(fp)
            body = code
            kept_end = eln
            if len(body) > self.cfg.max_single_snippet_chars:
                cut = body[: self.cfg.max_single_snippet_chars]
                if (nl := cut.rfind("\n")) > 0:
                    cut = cut[:nl]
                kept_lines = max(1, len(cut.splitlines()))
                kept_end = min(eln, sln + kept_lines - 1)
                body = cut + "\n// ... (单片段已截断，可按行调 read_code_lines 补读)"
            blk = f"#### `{name}` ({fp}:{sln}-{kept_end})\n```{lang}\n{body}\n```"
            if used_chars + len(blk) > self.cfg.max_backend_slice_chars and used_chars > 0:
                omitted += 1
                continue
            blocks.append(blk)
            inlined_keys.update(orig_keys)
            included_ranges.setdefault(fp, []).append((sln, kept_end))
            used_chars += len(blk)

        overview: List[str] = []
        for kind_tag, payload in summary_entries:
            if kind_tag == "raw":
                overview.append(payload)
            else:
                n = payload
                indent = "  " * (n.depth + 1)
                if (n.file_path, n.start_line, n.end_line) in inlined_keys:
                    overview.append(f"{indent}* [深度 {n.depth} | 已内联源码] `{n.kind}` **{n.name}** (`{n.file_path}:{n.start_line}-{n.end_line}`)")
                else:
                    overview.append(f"{indent}* [深度 {n.depth} | 仅索引·未内联·严禁直接引用] `{n.kind}` **{n.name}** (`{n.file_path}`，需先调 read_code_lines)")

        parts = ["### 后端调用树概览", "\n".join(overview[:60])]
        if blocks:
            parts.extend(["\n### 后端源码切片", *blocks])
        if omitted:
            parts.append(f"\n// ... (另有 {omitted} 个深层片段已省略)")
        return "\n".join(parts), included_ranges

    def prepare_bundle(
        self,
        entry: ClientEntry,
        *,
        routed_components: Optional[Dict[str, Tuple[str, str]]] = None,
    ) -> EntryBundle:
        ev = self.discoverer.extract_entry_evidence(entry, routed_components=routed_components)
        routes = self._get_routes()
        slices: List[BackendSlice] = []
        seen_route_ids: Set[str] = set()

        with self.codegraph:
            for call in ev.network_calls:
                matched = self.normalizer.match_route(call.method, call.path, routes)
                if matched and matched.node_id not in seen_route_ids:
                    seen_route_ids.add(matched.node_id)
                    slices.append(self.codegraph.slice_by_route(matched))
                elif not matched and not self.normalizer.is_ignored(call.path):
                    slices.append(BackendSlice(matched=False, route_method=call.method, route_path=call.path))

            client_files = [entry.component_path, *ev.aggregated_components, *ev.unresolved_api_imports.keys()]
            client_rel_proj: List[str] = []
            for cf in client_files:
                abs_cf = os.path.join(self.discoverer.client_root, cf)
                if os.path.isfile(abs_cf):
                    client_rel_proj.append(os.path.relpath(abs_cf, self.project_root).replace("\\", "/"))
            for target in self.codegraph.discover_cross_tier_targets(client_rel_proj):
                if target.target_id not in seen_route_ids:
                    seen_route_ids.add(target.target_id)
                    slices.append(self.codegraph.slice_by_symbol(target))

        backend_text, included_ranges = self._format_backend_slices(slices)

        ledger = EvidenceLedger(self.project_root, self.discoverer.client_root, repo_index=self.repo_index)
        for sp in ev.source_spans:
            ledger.register_range(sp.rel_path, start_line=sp.start_line, end_line=sp.end_line, origin="initial")
        for fp, spans in included_ranges.items():
            for sln, eln in spans:
                ledger.register_range(fp, start_line=sln, end_line=eln, origin="initial")

        raw_corpus = "\n\n".join([*ev.raw_snippets, backend_text])
        ledger.record_corpus(raw_corpus)
        toolkit = ReadOnlyToolkit(
            self.project_root,
            client_root=self.discoverer.client_root,
            repo_index=self.repo_index,
            codegraph=self.codegraph,
            ledger=ledger,
            focus_dir=os.path.dirname(entry.component_path),
        )

        anomalies: List[Tuple[str, str, str]] = []
        if ev.unresolved_api_imports:
            anomalies.append(("ANOMALY_PARTIAL_API_LOSS", "HIGH", f"存在未静态解析的 API 导入: {list(ev.unresolved_api_imports.keys())[:3]}"))
        if any(sp.truncated for sp in ev.source_spans) or "已截断" in backend_text or "已省略" in backend_text:
            anomalies.append(("ANOMALY_TRUNCATED_SLICE", "LOW", "部分前端或后端源码切片存在截断，可按需调 read_code_lines 补读。"))

        matched_writer = match_rules(
            self.project_config.rules, role="writer",
            files=list(ledger.get_observed_files()), source_corpus=raw_corpus,
            route_path=entry.route_path, component_path=entry.component_path,
        )
        matched_judge = match_rules(
            self.project_config.rules, role="judge",
            files=list(ledger.get_observed_files()), source_corpus=raw_corpus,
            route_path=entry.route_path, component_path=entry.component_path,
        )

        prompt_parts = [
            f"## 目标入口: {entry.entry_title} (`{entry.route_path}`)",
            f"- 入口文件: `{entry.component_path}`",
            "\n".join(ev.raw_snippets) or "无前端切片",
            backend_text,
        ]
        if anomalies:
            prompt_parts.append("### [静态缺口提示]\n" + "\n".join(f"- [{c}] ({sev}) {m}" for c, sev, m in anomalies))
        if writer_block := format_rules_prompt(matched_writer, role="writer"):
            prompt_parts.append(writer_block)

        ctx = EvidenceContext(
            observed_files=ledger.get_observed_files(),
            observed_ranges=ledger.get_observed_ranges(),
            network_calls=list(ev.network_calls),
            backend_slices=slices,
            require_test_cases=False,
            source_corpus=raw_corpus,
            project_root=self.project_root,
            client_root=self.discoverer.client_root,
            repo_index=self.repo_index,
            codegraph=self.codegraph,
            has_high_anomalies=any(sev == "HIGH" for _, sev, _ in anomalies),
        )
        return EntryBundle(
            entry=entry,
            client_evidence=ev,
            backend_slices=slices,
            anomalies=anomalies,
            toolkit=toolkit,
            evidence_context=ctx,
            user_prompt="\n\n".join(prompt_parts),
            applied_rule_ids=[r.id for r in matched_writer] + [r.id for r in matched_judge],
        )

    def _build_stage2_fallback_prompt(self, asset: FeatureAsset, ctx: EvidenceContext) -> str:
        rules_txt = "\n".join(f"- [{r.rule_id}] ({r.rule_type}/{r.tier}) {r.description}" for r in asset.business_rules) or "- 无"
        ucs_txt = "\n".join(f"- [{u.scene_type}] {u.use_case_name}: {u.case_business_rules or u.description}" for u in asset.sub_use_cases) or "- 无"
        excerpts: List[str] = []
        used = 0
        with ObservedSourceIndex(ctx) as sources:
            for r in asset.business_rules:
                if r.anchor and r.anchor.grounding != "inferred":
                    if ex := sources.extract_excerpt(r.anchor, radius=3, max_lines=16):
                        blk = f"### [{r.rule_id}] {r.code_anchor}\n```\n{ex}\n```"
                        if used + len(blk) > 3500 and excerpts:
                            break
                        excerpts.append(blk)
                        used += len(blk)
        parts = [
            f"## 功能: {asset.feature_name} (`{asset.menu_path}`)",
            f"### 业务概述\n{asset.summary or '-'}",
            f"### 子用例\n{ucs_txt}",
            f"### 已实证业务规则\n{rules_txt}",
        ]
        if excerpts:
            parts.append("### 规则关联源码片段\n" + "\n".join(excerpts))
        return "\n\n".join(parts)

    def _run_stage2(
        self,
        asset: FeatureAsset,
        stage1_res: LoopResult,
        bundle: EntryBundle,
    ) -> Tuple[List[TestCase], CriticReport, List[Dict[str, Any]], str]:
        live_ctx = bundle.evidence_context.with_updates(
            observed_files=bundle.toolkit.ledger.get_observed_files(),
            observed_ranges=bundle.toolkit.ledger.get_observed_ranges(),
            source_corpus=bundle.toolkit.ledger.get_source_corpus(),
            require_test_cases=True,
        )
        prefix = list(stage1_res.messages)
        p_chars = sum(len(str(m.get("content") or "")) for m in prefix)
        use_shared = bool(prefix and p_chars <= self.cfg.stage2_shared_prefix_max_chars)
        work_asset = asset.model_copy(deep=True)

        def _s2_gate(batch: TestCaseBatch, st: LoopState) -> GateResult:
            work_asset.test_cases = list(batch.test_cases)
            rep = CriticValidator.verify(work_asset, live_ctx)
            rec = {
                "turn": stage1_res.steps_taken, "stage": "STAGE2_CASES", "attempt": st.turn,
                "passed": rep.passed, "memory_safe": rep.memory_safe, "grounding_score": rep.grounding_score,
                "issues": list(rep.issues), "warnings": list(rep.warnings),
                "findings": [f.model_dump() for f in rep.findings],
            }
            s2_issues = rep.stage_issues("STAGE2_CASES")
            if not s2_issues:
                return GateResult(passed=True, record=rec, payload=rep)
            fb = "### [Stage 2 用例门禁驳回 - 请修正以下问题]\n" + "\n".join(f"- {iss}" for iss in s2_issues)
            return GateResult(passed=False, feedback=fb, record=rec, payload=rep)

        s2_loop = _BoundedLoop(
            self.provider,
            ToolRegistry(),
            TestCaseBatch,
            _s2_gate,
            LoopConfig(
                max_tool_turns=0, max_gate_retries=1, max_total_turns=3,
                max_calls_per_turn=0, max_format_retries=1, separate_evidence_retry=False,
                stage_prefix="STAGE2", raise_on_failure=False,
            ),
        )
        if use_shared:
            s2_res = s2_loop.run("", _STAGE2_FOLLOWUP_PROMPT, initial_messages=prefix)
        else:
            s2_res = s2_loop.run(_STAGE2_SYSTEM_PROMPT, self._build_stage2_fallback_prompt(asset, live_ctx))

        if s2_res.error_message or s2_res.output is None:
            err = s2_res.error_message or "Stage 2 未产出合法测试用例 JSON"
            err_msg = f"Stage 2 测试用例生成异常: {err}"
            err_rep = CriticReport(
                passed=False, memory_safe=False, issues=[err_msg],
                findings=[CriticFinding(code="STAGE2_GENERATION_ERROR", severity="ISSUE", stage="STAGE2_CASES", message=err_msg, blocks_memory=True)],
            )
            return [], err_rep, list(s2_res.gate_history), err

        s2_rep = ensure_critic_report(s2_res.gate_result.payload if s2_res.gate_result else None)
        return list(s2_res.output.test_cases), s2_rep, list(s2_res.gate_history), ""

    def run_entry(
        self,
        entry: ClientEntry,
        *,
        routed_components: Optional[Dict[str, Tuple[str, str]]] = None,
    ) -> EntryOutcome:
        t0 = time.monotonic()
        page_timings: List[Dict[str, Any]] = []
        label = (entry.entry_title or entry.route_path or entry.entry_id)[:28]

        with telemetry_entry_scope(entry.entry_id, label=label), record_llm_timings(page_timings):
            bundle = self.prepare_bundle(entry, routed_components=routed_components)
            matched_be = sum(1 for s in bundle.backend_slices if s.matched)
            logger.info(
                "[Prepare] [%s] 前端调用=%s | 后端切片=%s(命中=%s) | 异常=%s",
                label, len(bundle.client_evidence.network_calls), len(bundle.backend_slices), matched_be, len(bundle.anomalies),
            )
            registry = bundle.toolkit.build_registry()

            last_sem: Optional[SemanticReport] = None
            changed_rules: Optional[Set[str]] = None
            body_changed = True
            rejected_samples: List[Dict[str, str]] = []
            patch_count = 0

            def _make_live_ctx(req_cases: bool) -> EvidenceContext:
                return bundle.evidence_context.with_updates(
                    observed_files=bundle.toolkit.ledger.get_observed_files(),
                    observed_ranges=bundle.toolkit.ledger.get_observed_ranges(),
                    source_corpus=bundle.toolkit.ledger.get_source_corpus(),
                    require_test_cases=req_cases,
                )

            def _patch_merger(prev_asset: FeatureAsset, patch: AssetPatch) -> FeatureAsset:
                nonlocal changed_rules, body_changed, patch_count
                merged, changed, b_chg = apply_patch(prev_asset, patch)
                changed_rules = changed
                body_changed = b_chg
                patch_count += 1
                return merged

            def _stage1_gate(draft: FeatureAsset, st: LoopState) -> GateResult:
                nonlocal last_sem, changed_rules, body_changed
                if not draft.test_cases and isinstance(st.raw_final_dict, dict) and isinstance(st.raw_final_dict.get("test_cases"), list):
                    raw_tcs = st.raw_final_dict["test_cases"]
                    if raw_tcs:
                        parsed_tcs = parse_model_list_resilient(raw_tcs, TestCase, field_name="test_cases", max_errors=2)
                        draft.test_cases = [] if parsed_tcs.has_errors else parsed_tcs.valid_items

                live_ctx = _make_live_ctx(False)
                with ObservedSourceIndex(live_ctx) as sources:
                    rep = CriticValidator.verify(draft, live_ctx, sources=sources)
                    sem: Optional[SemanticReport] = None
                    if rep.passed and self.cfg.semantic_mode != "off":
                        sem = SemanticJudge.verify(
                            draft, live_ctx, self.verifier_provider,
                            mode=self.cfg.semantic_mode,
                            cascade=self.cfg.cascade_semantic,
                            previous_result=last_sem,
                            changed_rule_ids=changed_rules,
                            recheck_body=body_changed,
                            rules=self.project_config.rules,
                            route_path=entry.route_path,
                            component_path=entry.component_path,
                            sources=sources,
                        )
                        last_sem = sem
                        changed_rules = None
                        body_changed = True
                        merge_findings(rep, sem.findings)
                apply_verification_tiers(draft, sem)

                record = {
                    "turn": st.turn, "stage": "STAGE1_SRS", "passed": rep.passed, "memory_safe": rep.memory_safe,
                    "grounding_score": rep.grounding_score,
                    "semantic_verified_ratio": sem.verified_ratio if sem else None,
                    "issues": list(rep.issues), "warnings": list(rep.warnings),
                    "findings": [f.model_dump() for f in rep.findings],
                }
                if rep.passed:
                    return GateResult(passed=True, record=record, payload=rep)

                has_code_gap = any(f.severity == "ISSUE" and f.code in _CODE_DISCOVERY_CODES for f in rep.findings)
                has_sem_issue = any(f.severity == "ISSUE" and f.code in ("SEMANTIC_CONTRADICTION", "SEMANTIC_BODY_CONTRADICTION") for f in rep.findings)
                if has_sem_issue and sem is not None and len(rejected_samples) < 3:
                    desc_map = {r.rule_id.strip().upper(): r.description for r in draft.business_rules}
                    for v in sem.verdicts:
                        if v.verdict == "CONTRADICTED" and len(rejected_samples) < 3:
                            ru = v.rule_id.strip().upper()
                            rejected_samples.append({
                                "rule_id": v.rule_id,
                                "rule_claim": "[SRS_BODY]" if ru == "SRS_BODY" else desc_map.get(ru, v.rule_id),
                                "source_excerpt": v.evidence_quote,
                                "reason": v.reason,
                            })

                fb_lines = ["### [门禁驳回 - 请基于上一轮草稿修正以下问题]", *(f"- {iss}" for iss in rep.issues)]
                if sem and sem.contradicted_excerpts:
                    fb_lines.append("\n#### [冲突源码原文]\n" + "\n".join(list(sem.contradicted_excerpts.values())[:4]))
                if sem and sem.unverifiable_clauses:
                    fb_lines.append("\n#### [未证实子句]\n" + "\n".join(f"- {k}: {'; '.join(v)}" for k, v in list(sem.unverifiable_clauses.items())[:5]))
                if draft.business_rules:
                    fb_lines.append("\n【增量补丁模式】仅返回需修正/删除的 AssetPatch 字段，无需重复输出未改动条目。")

                return GateResult(
                    passed=False,
                    feedback="\n".join(fb_lines),
                    record=record,
                    payload=rep,
                    allow_tools=bool(has_code_gap or (has_sem_issue and not (sem and sem.contradicted_excerpts))),
                    retry_kind="semantic" if has_sem_issue else "evidence",
                )

            has_high = any(sev == "HIGH" for _, sev, _ in bundle.anomalies)
            explore_budget = self.cfg.max_explore_turns if has_high else min(self.cfg.max_explore_turns, 1)
            loop_cfg = LoopConfig(
                max_tool_turns=explore_budget,
                max_gate_retries=self.cfg.max_critic_retries,
                max_total_turns=max(2, explore_budget + self.cfg.max_critic_retries * 2 + 4),
                initial_phase="EXPLORE" if (has_high and explore_budget > 0) else "SYNTHESIZE",
                separate_evidence_retry=self.cfg.max_critic_retries >= 1,
                max_post_reject_tool_turns=1 if self.cfg.max_critic_retries >= 1 else 0,
            )

            s1_res = _BoundedLoop(
                self.provider,
                registry,
                FeatureAsset,
                _stage1_gate,
                loop_cfg,
                final_schema_spec=("FeatureAssetStage1", stage1_json_schema()),
                patch_model=AssetPatch,
                patch_merger=_patch_merger,
                can_use_patch=lambda a: bool(isinstance(a, FeatureAsset) and a.business_rules),
            ).run(_STAGE1_SYSTEM_PROMPT, bundle.user_prompt)

            if s1_res.output is None:
                err_rep = ensure_critic_report(s1_res.gate_result.payload if s1_res.gate_result else None)
                return EntryOutcome(
                    entry=entry, asset=None, critic_report=err_rep, semantic_report=last_sem,
                    passed=False, duration_ms=int((time.monotonic() - t0) * 1000),
                    timings=list(page_timings), error=s1_res.error_message or "Stage 1 未产出资产",
                )

            asset: FeatureAsset = s1_res.output
            critic = ensure_critic_report(s1_res.gate_result.payload if s1_res.gate_result else None)
            history = list(s1_res.gate_history)
            stage2_error = ""

            if self.cfg.mode == "full" and critic.passed and not asset.test_cases:
                ratio_txt = f"{last_sem.verified_ratio * 100:.0f}%" if (last_sem and last_sem.verified_ratio is not None) else "-"
                logger.info("[Stage2] [%s] Stage 1 通过 (%s 规则, 实证=%s)，开始生成测试用例", label, len(asset.business_rules), ratio_txt)
                tcs, s2_rep, s2_hist, stage2_error = self._run_stage2(asset, s1_res, bundle)
                history.extend(s2_hist)
                if tcs:
                    asset.test_cases = tcs
                if not s2_rep.passed:
                    merge_findings(critic, s2_rep.findings)
                elif s2_rep.warnings:
                    merge_findings(critic, [f for f in s2_rep.findings if f.severity == "WARNING"])

            for perm in bundle.client_evidence.permissions:
                if perm not in asset.permissions:
                    asset.permissions.append(perm)

            duration_ms = int((time.monotonic() - t0) * 1000)
            asset.metadata = {
                "mode": self.cfg.mode,
                "steps_taken": s1_res.steps_taken,
                "explore_steps": s1_res.tool_turns,
                "critic_retries": s1_res.gate_retries,
                "patch_retries": patch_count,
                "duration_ms": duration_ms,
                "critic_passed": critic.passed,
                "critic_gate_version": critic.gate_version,
                "critic_memory_safe": critic.memory_safe,
                "critic_first_pass": bool(history and history[0].get("passed")),
                "critic_history": history,
                "critic_issues": list(critic.issues),
                "critic_warnings": list(critic.warnings),
                "grounding_score": critic.grounding_score,
                "rule_lint": dict(critic.rule_lint_summary),
                "semantic_critic_mode": self.cfg.semantic_mode,
                "semantic_verified_ratio": last_sem.verified_ratio if last_sem else None,
                "semantic_verdicts": [v.model_dump() for v in last_sem.verdicts] if last_sem else [],
                "applied_rules": list(bundle.applied_rule_ids),
                "observed_files": sorted(bundle.toolkit.ledger.get_observed_files()),
                "tool_queried_files": sorted(bundle.toolkit.ledger.get_tool_queried_files()),
                "llm_timings": list(page_timings),
                "llm_stage_summary": summarize_llm_timings(page_timings),
            }
            if rejected_samples:
                asset.metadata["rejected_samples"] = rejected_samples
            if stage2_error:
                asset.metadata["stage2_error"] = stage2_error

            return EntryOutcome(
                entry=entry,
                asset=asset,
                critic_report=critic,
                semantic_report=last_sem,
                passed=critic.passed,
                duration_ms=duration_ms,
                timings=list(page_timings),
                error="" if critic.passed else (critic.issues[0] if critic.issues else stage2_error),
            )

    def run_entries(
        self,
        entries: Sequence[ClientEntry],
        *,
        workers: Optional[int] = None,
    ) -> Tuple[List[EntryOutcome], Dict[str, Any]]:
        """Execute a batch of entries concurrently with RunTelemetry as single billing truth."""
        telemetry = RunTelemetry()
        eff_workers = max(1, int(workers if workers is not None else self.cfg.workers))
        routed_map = {e.component_path.replace("\\", "/"): (e.entry_title, e.route_path) for e in entries if not e.is_standalone}
        usage_before = self.provider.get_usage_stats()
        t0 = time.monotonic()

        def _worker(entry: ClientEntry) -> EntryOutcome:
            with bind_run_telemetry(telemetry), telemetry_entry_scope(entry.entry_id, label=entry.entry_title):
                try:
                    return self.run_entry(entry, routed_components=routed_map)
                except Exception as exc:
                    logger.error("[Engine] [%s] 处理异常: %s", entry.entry_title, exc)
                    return EntryOutcome(
                        entry=entry, asset=None, critic_report=ensure_critic_report(None),
                        semantic_report=None, passed=False, error=str(exc),
                    )

        outcomes: List[EntryOutcome] = []
        if eff_workers == 1 or len(entries) <= 1:
            for e in entries:
                outcomes.append(_worker(e))
        else:
            with ThreadPoolExecutor(max_workers=min(eff_workers, len(entries))) as pool:
                fut_map = {pool.submit(_worker, e): i for i, e in enumerate(entries)}
                ordered: Dict[int, EntryOutcome] = {}
                for fut in as_completed(fut_map):
                    ordered[fut_map[fut]] = fut.result()
                outcomes = [ordered[i] for i in range(len(entries))]

        usage_after = self.provider.get_usage_stats()
        usage_delta = {k: int(usage_after.get(k, 0)) - int(usage_before.get(k, 0)) for k in usage_after}
        summary = {
            "elapsed_seconds": round(time.monotonic() - t0, 2),
            "mode": self.cfg.mode,
            "workers": eff_workers,
            "entries": {
                "total": len(entries),
                "passed": sum(1 for o in outcomes if o.passed),
                "failed": sum(1 for o in outcomes if not o.passed),
            },
            "usage": usage_delta,
            "llm_stage_breakdown": summarize_llm_timings(telemetry.all_timings()),
        }
        return outcomes, summary
