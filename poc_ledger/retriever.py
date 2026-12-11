from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel

from case_builder.agent.ledger import SourceLedger
from case_builder.agent.tools import LocalCodeGraphToolkit
from case_builder.llm.provider import IModelProvider, llm_call_stage
from case_builder.llm.schema import (
    format_validation_error,
    parse_model_list_resilient,
    render_pydantic_prompt_template,
)
from case_builder.workspace.graph_store import GraphStore
from case_builder.workspace.repo_index import RepoIndex

from .gate import merge_ranges
from .schema import (
    ActionEvidenceResult,
    ActionExtractionOutput,
    ActionPullTrace,
    BehaviorPlan,
    BehaviorUnit,
    EndpointEntry,
    EvidenceAnchor,
    GateFinding,
    PageRuleLedger,
    RuleAtom,
    SharedContextAtom,
    ToolCallRecord,
)


# Literal enums (category / anchors[].tier / kind) are rendered natively from Pydantic.
_ACTION_OUTPUT_FIELD_EXAMPLES: Dict[str, Any] = {
    "rules[].rule_id": "R1",
    "rules[].action_ids": ["ACT_01"],
    "rules[].condition": "触发或判定条件（非空、语义自包含，禁止引用 R1/R2 等编号）",
    "rules[].constraint_or_logic": "业务约束或核心处理逻辑（非空、语义自包含）",
    "rules[].outcome": "执行结果或错误提示（非空）",
    "rules[].is_negative_branch": True,
    "rules[].shared_context_refs": ["CTX_01"],
    "rules[].anchors[].file_path": "相对路径/Foo.java",
    "rules[].anchors[].start_line": 10,
    "rules[].anchors[].end_line": 20,
    "rules[].anchors[].symbol": "execute",
    "updated_inputs": ["fileIds"],
    "updated_outputs": ["BwResult<Void>"],
    "affected_tables": ["table_name"],
    "new_shared_contexts[].context_id": "NEW_CTX_01",
    "new_shared_contexts[].name": "新发现的共享上下文名称",
    "new_shared_contexts[].summary": "简要说明",
    "new_shared_contexts[].anchors[].file_path": "相对路径/Foo.java",
}


def render_action_output_template() -> str:
    """Render exact ActionExtractionOutput JSON template with Literal enums from Pydantic."""
    return render_pydantic_prompt_template(
        ActionExtractionOutput,
        field_examples=_ACTION_OUTPUT_FIELD_EXAMPLES,
        indent=2,
    )


def _norm_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


def _norm_rel_path(fp: str) -> str:
    return (fp or "").replace("\\", "/").lstrip("./")


def _parse_action_output_resilient(
    raw_dict: Dict[str, Any],
) -> Tuple[Optional[ActionExtractionOutput], List[str]]:
    """Validate ActionExtractionOutput; on partial list error, salvage valid RuleAtoms via parse_model_list_resilient."""
    try:
        return ActionExtractionOutput.model_validate(raw_dict), []
    except Exception as exc:
        raw_rules = raw_dict.get("rules")
        if isinstance(raw_rules, list) and raw_rules:
            parsed_rules = parse_model_list_resilient(
                raw_rules, RuleAtom, field_name="rules", max_errors=5
            )
            if parsed_rules.valid_items:
                raw_ctxs = raw_dict.get("new_shared_contexts")
                valid_ctxs: List[SharedContextAtom] = []
                ctx_errors: List[str] = []
                if isinstance(raw_ctxs, list) and raw_ctxs:
                    parsed_ctxs = parse_model_list_resilient(
                        raw_ctxs,
                        SharedContextAtom,
                        field_name="new_shared_contexts",
                        max_errors=3,
                    )
                    valid_ctxs = parsed_ctxs.valid_items
                    ctx_errors = parsed_ctxs.errors

                def _str_list(val: Any) -> List[str]:
                    return [str(x).strip() for x in val if str(x).strip()] if isinstance(val, list) else []

                salvaged = ActionExtractionOutput(
                    rules=parsed_rules.valid_items,
                    updated_inputs=_str_list(raw_dict.get("updated_inputs")),
                    updated_outputs=_str_list(raw_dict.get("updated_outputs")),
                    affected_tables=_str_list(raw_dict.get("affected_tables")),
                    new_shared_contexts=valid_ctxs,
                )
                return salvaged, [*parsed_rules.errors, *ctx_errors]

        err = format_validation_error(
            exc,
            raw_data=raw_dict,
            root_model=ActionExtractionOutput,
            max_groups=5,
            max_chars=600,
        )
        return None, [err]


class ActionPullBudget(BaseModel):
    write_max_tool_turns: int = 8
    read_max_tool_turns: int = 4
    max_calls_per_turn: int = 4
    # Soft threshold: once cumulative chars_read reaches this threshold, broad search/explore
    # outputs tighten to soft_tool_output_chars; explicit read_code_lines is never post-truncated
    # after SourceLedger registration so observed spans stay 100% honest and re-reads aren't blocked.
    max_chars_per_action: int = 16_000
    soft_tool_output_chars: int = 3_000
    max_tool_output_chars: int = 6_000
    max_read_lines_output_chars: int = 24_000
    entry_preview_lines: int = 60
    max_format_retries: int = 2
    max_reflow_rounds: int = 1


def export_observed_ranges(
    ledger: SourceLedger,
    project_root: Path,
    client_root: Optional[Path] = None,
) -> Dict[str, List[Tuple[int, int]]]:
    """Serialize SourceLedger observed spans into relative-path -> [(start, end)] dict."""
    proj = project_root.resolve()
    cli = client_root.resolve() if client_root else proj
    out: Dict[str, List[Tuple[int, int]]] = {}

    with ledger._lock:
        snapshot = dict(ledger._observed_ranges)

    for path_key, spans in snapshot.items():
        rel = path_key.as_posix()
        for base in (proj, cli):
            try:
                rel = path_key.resolve().relative_to(base).as_posix()
                break
            except ValueError:
                continue

        if spans is None:
            lines = ledger.read_lines(path_key)
            end_ln = len(lines) if lines else 100_000
            merged = [(1, max(1, end_ln))]
        else:
            merged = SourceLedger.merge_spans(spans, gap=1)

        if merged:
            norm_rel = _norm_rel_path(rel)
            out[norm_rel] = merge_ranges([*out.get(norm_rel, []), *merged])
    return out


def _build_action_system_prompt(max_tool_turns: int, is_write_op: bool) -> str:
    depth_guidance = (
        "当前动作是【写操作/状态变更】：请顺着真实调用链追到核心业务校验、状态流转、写库或异步任务实现，"
        "不要停留在薄层 Controller/Facade 转发壳；优先提取异常/拦截分支（is_negative_branch=true）。"
        if is_write_op
        else "当前动作是【只读查询】：确认筛选条件、排序分页、权限过滤与返回口径即可，证据充分后尽早停止工具调用并输出结案 JSON。"
    )
    template = render_action_output_template()
    return (
        "你是代码取证与规则提炼专家，正在执行【阶段 S2：围绕单个 BehaviorUnit 的按需渐进取证】。\n"
        f"{depth_guidance}\n\n"
        "可用只读工具（由本地 CodeGraph SQLite 图谱与 SourceLedger 驱动，支持单轮并行调用多个工具）：\n"
        "1. `codegraph_explore`（首选）：按类名/符号名/路径查 CodeGraph 节点，一次返回带行号源码片段及 2 跳调用与实现关系。\n"
        "2. `outline_file`：查看大文件的类字段/方法大纲与行号，避免盲读上百行无关代码。\n"
        "3. `read_code_lines`：按精确行号区间精读源码（单次最多 200 行）。\n"
        "4. `search_code`：按关键字或正则检索字段声明/调用点（支持 `path_glob` 与 `context_lines`）。\n\n"
        f"取证与止损纪律（最多 {max_tool_turns} 轮工具调用）：\n"
        "- 遇到 `xxxService.execute(...)` 等通用方法名委托时，优先用 `search_code(keyword='xxxService', path_glob='*当前文件名*')` 或 `outline_file` 确定真实类型，再直接调用 `codegraph_explore('真实类名')` 一步直达目标实现，避免误入同名无关类。\n"
        "- 一旦核心校验/分支/副作用与源码锚点已齐备，立即停止工具调用并严格按下方 JSON 模板输出结案 JSON：\n"
        f"```json\n{template}\n```\n"
        "- 枚举取值必须严格使用模板中列出的值；每条 RuleAtom 必须具备非空的 condition / constraint_or_logic / outcome，且 anchors 的文件与行号必须严格落在你本轮已读到的真实源码行区间内。\n"
        "- 每条 RuleAtom 必须**语义自包含**：严禁在 condition / constraint_or_logic / outcome 中引用 `R1`、`R2`、`BR_xxx` 等临时或交叉规则编号，须直接写明具体业务前提。\n"
        "- 共享上下文命名纪律：已知页面共享上下文请直接复用其 `CTX_xx` 编号填入 `shared_context_refs`；仅对本动作新发现的后端/跨分支共享上下文在 `new_shared_contexts` 中使用 `NEW_CTX_01`、`NEW_CTX_02`... 命名，避免与已有 `CTX_xx` 冲突。\n"
        "- `affected_tables` 仅填写本动作实证源码中实际涉及的表名，严禁猜测或抄写无关表。"
    )


def _compact_assistant_msg(content: str, limit: int = 2400) -> Dict[str, Any]:
    txt = (content or "").strip()
    if len(txt) > limit:
        txt = txt[:limit] + "\n... [内容过长已折叠]"
    return {"role": "assistant", "content": txt or "[空响应]"}


class DemandDrivenActionRetriever:
    """S2: Per-BehaviorUnit native tool loop backed by CodeGraph (GraphStore + LocalCodeGraphToolkit + SourceLedger)."""

    def __init__(
        self,
        project_root: Path,
        *,
        client_root: Optional[Path] = None,
        repo_index: Optional[RepoIndex] = None,
        graph_store: Optional[GraphStore] = None,
        budget: Optional[ActionPullBudget] = None,
    ) -> None:
        self.project_root = project_root.resolve()
        self.client_root = client_root.resolve() if client_root else self.project_root
        self.repo_index = repo_index or RepoIndex(str(self.project_root))
        self.graph_store = graph_store or GraphStore(
            str(self.project_root), repo_index=self.repo_index
        )
        self.budget = budget or ActionPullBudget()

    def _seed_entry_snippets(
        self,
        behavior: BehaviorUnit,
        endpoints_by_key: Dict[str, EndpointEntry],
        toolkit: LocalCodeGraphToolkit,
    ) -> Tuple[List[str], int]:
        """Step 0: Read ONLY depth=0 entry method(s) via toolkit so SourceLedger records exact spans."""
        snippets: List[str] = []
        chars = 0
        for ep_key in behavior.api_endpoints:
            ep = endpoints_by_key.get(ep_key)
            if ep is None or not ep.entry_file:
                continue
            s = max(1, ep.entry_start_line)
            e = ep.entry_end_line if ep.entry_end_line >= s else s + self.budget.entry_preview_lines - 1
            if self.graph_store.is_indexed():
                if enc := self.graph_store.find_enclosing_node(ep.entry_file, s):
                    s = max(1, enc[0])
                    e = max(s, enc[1])
            e = min(e, s + self.budget.entry_preview_lines - 1)
            code = toolkit.read_code_lines(ep.entry_file, start=s, end=e)
            chars += len(code)
            snippets.append(
                f"### 入口 `{ep_key}` ({ep.entry_symbol or 'entry'} @ {ep.entry_file}:{s}-{e})\n"
                f"```\n{code}\n```"
            )
        return snippets, chars

    def pull_action(
        self,
        behavior: BehaviorUnit,
        endpoints_by_key: Dict[str, EndpointEntry],
        shared_contexts: List[SharedContextAtom],
        provider: IModelProvider,
        *,
        reflow_findings: Optional[List[GateFinding]] = None,
        previous_rules: Optional[List[RuleAtom]] = None,
    ) -> ActionEvidenceResult:
        """Execute bounded EXPLORE (native CodeGraph tools) -> DRAFT (schema JSON) for ONE BehaviorUnit."""
        t0 = time.monotonic()
        ledger = SourceLedger(
            str(self.project_root),
            str(self.client_root),
            repo_index=self.repo_index,
            graph_store=self.graph_store,
        )
        toolkit = LocalCodeGraphToolkit(
            project_root=str(self.project_root),
            client_root=str(self.client_root),
            repo_index=self.repo_index,
            graph_store=self.graph_store,
            ledger=ledger,
        )
        registry = toolkit.build_registry(max_output_chars=self.budget.max_tool_output_chars)
        # Ensure read_code_lines (already capped at 200 lines) is never post-truncated after ledger.register()
        if read_spec := registry.get("read_code_lines"):
            read_spec.max_output_chars = max(
                read_spec.max_output_chars, self.budget.max_read_lines_output_chars
            )

        chars_state = {"read": 0}
        # Pass dynamic max_chars into codegraph_explore BEFORE it registers rendered nodes in SourceLedger
        if cg_spec := registry.get("codegraph_explore"):
            def _bounded_cg_explore(args_obj: Any) -> str:
                over_soft = (
                    self.budget.max_chars_per_action > 0
                    and chars_state["read"] >= self.budget.max_chars_per_action
                )
                cap = (
                    min(self.budget.max_tool_output_chars, self.budget.soft_tool_output_chars)
                    if over_soft
                    else self.budget.max_tool_output_chars
                )
                return toolkit.codegraph_explore(args_obj.query, max_chars=cap)

            cg_spec.handler = _bounded_cg_explore

        openai_tools = registry.to_openai_tools()

        max_tool_turns = (
            self.budget.write_max_tool_turns
            if behavior.is_write_op
            else self.budget.read_max_tool_turns
        )
        if reflow_findings:
            max_tool_turns = min(max_tool_turns, 4)

        entry_snippets, chars_read = self._seed_entry_snippets(
            behavior, endpoints_by_key, toolkit
        )
        chars_state["read"] = chars_read
        ctx_summary = [
            {"context_id": c.context_id, "name": c.name, "summary": c.summary}
            for c in shared_contexts
        ]
        user_sections = [
            f"## 目标业务动作（单动作聚焦）\n{behavior.model_dump_json(indent=2)}",
            f"## 已知页面共享上下文\n{json.dumps(ctx_summary, ensure_ascii=False, indent=2)}",
            "## 起始后端入口源码（未预展开调用树，请使用 CodeGraph 工具按需逐跳取证）\n"
            + (
                "\n\n".join(entry_snippets)
                if entry_snippets
                else "（该动作暂无定位到的后端入口，请用 codegraph_explore / search_code 查证）"
            ),
        ]
        if reflow_findings:
            user_sections.append(
                "## S3 门禁回流修复要求（仅修复以下缺口，保留已有有效规则）\n"
                + json.dumps([f.model_dump() for f in reflow_findings], ensure_ascii=False, indent=2)
            )
        if previous_rules:
            user_sections.append(
                "## 上轮已提取的该动作规则\n"
                + json.dumps([r.model_dump() for r in previous_rules], ensure_ascii=False, indent=2)
            )

        messages: List[Dict[str, Any]] = [
            {
                "role": "system",
                "content": _build_action_system_prompt(max_tool_turns, behavior.is_write_op),
            },
            {"role": "user", "content": "\n\n".join(user_sections)},
        ]

        tool_calls_log: List[ToolCallRecord] = []
        draft_errors: List[str] = []
        tool_turns = 0
        total_llm_turns = 0
        format_retries = 0
        phase = "EXPLORE"
        stop_reason = "done"
        disable_reasoning_next = False
        extracted: Optional[ActionExtractionOutput] = None
        max_loop_turns = max_tool_turns + self.budget.max_format_retries + 4
        output_template = render_action_output_template()

        for _ in range(max_loop_turns):
            if tool_turns >= max_tool_turns:
                if phase == "EXPLORE":
                    stop_reason = "max_tool_turns_reached"
                    phase = "DRAFT"
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "【直接输出模式 | max_tool_turns_reached】探索轮次已用尽，工具已关闭。\n"
                                "请严格基于上述已读取的真实源码，按以下 JSON 模板直接输出结案 JSON（不要省略 rules）：\n"
                                f"```json\n{output_template}\n```"
                            ),
                        }
                    )

            can_tools = phase == "EXPLORE"
            effort = "none" if disable_reasoning_next else None
            disable_reasoning_next = False

            total_llm_turns += 1
            stage = "POC_S2_EXPLORE" if can_tools else "POC_S2_DRAFT"
            with llm_call_stage(stage):
                turn = provider.chat_turn(
                    messages,
                    tools=openai_tools if can_tools else None,
                    tool_choice="auto" if can_tools else None,
                    temperature=0.0,
                    max_tokens=8192,
                    reasoning_effort=effort,
                    response_schema=None if can_tools else ActionExtractionOutput,
                )

            # Native tool calls (EXPLORE phase)
            if turn.tool_calls:
                messages.append(
                    turn.raw_assistant_msg
                    or {
                        "role": "assistant",
                        "content": turn.content,
                        "tool_calls": [
                            {
                                "id": c.id,
                                "type": "function",
                                "function": {
                                    "name": c.name,
                                    "arguments": c.arguments
                                    if isinstance(c.arguments, str)
                                    else json.dumps(c.arguments, ensure_ascii=False),
                                },
                            }
                            for c in turn.tool_calls
                        ],
                    }
                )
                if not can_tools:
                    for tc in turn.tool_calls:
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "name": tc.name,
                                "content": "[工具已关闭] 请直接输出 ActionExtractionOutput JSON。",
                            }
                        )
                    continue

                tool_turns += 1
                batch = turn.tool_calls[: self.budget.max_calls_per_turn]
                exec_map = {}
                if len(batch) >= 2:
                    with ThreadPoolExecutor(max_workers=min(4, len(batch))) as pool:
                        futs = {
                            idx: pool.submit(registry.execute, tc.name, tc.arguments)
                            for idx, tc in enumerate(batch)
                        }
                        exec_map = {idx: f.result() for idx, f in futs.items()}
                else:
                    for idx, tc in enumerate(batch):
                        exec_map[idx] = registry.execute(tc.name, tc.arguments)

                for idx, tc in enumerate(turn.tool_calls):
                    if idx >= self.budget.max_calls_per_turn:
                        out_text = f"[已跳过] 单轮工具调用超过上限 ({self.budget.max_calls_per_turn})"
                    else:
                        tres = exec_map[idx]
                        out_text = tres.output
                        # Never post-truncate read_code_lines or codegraph_explore after SourceLedger
                        # registration (codegraph_explore already honors soft_tool_output_chars internally).
                        if (
                            tc.name not in ("read_code_lines", "codegraph_explore")
                            and self.budget.max_chars_per_action > 0
                            and chars_read >= self.budget.max_chars_per_action
                            and len(out_text) > self.budget.soft_tool_output_chars
                        ):
                            out_text = (
                                out_text[: self.budget.soft_tool_output_chars]
                                + "\n... (当前动作已达字符软预算，本条检索输出已截断；可继续精准 read_code_lines)"
                            )
                        chars_read += len(out_text)
                        chars_state["read"] = chars_read
                        tool_calls_log.append(
                            ToolCallRecord(
                                turn=tool_turns,
                                tool=tc.name,
                                args=tres.normalized_args or tc.arguments,
                                ok=tres.ok,
                                result_chars=len(out_text),
                            )
                        )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "name": tc.name,
                            "content": out_text,
                        }
                    )
                continue

            # Truncation guard -> retry with reasoning_effort="none" without consuming tool_turns
            if turn.truncated:
                format_retries += 1
                draft_errors.append(f"turn {total_llm_turns}: truncated")
                disable_reasoning_next = True
                phase = "DRAFT"
                if format_retries > self.budget.max_format_retries:
                    stop_reason = "truncated"
                    break
                messages.append(
                    {
                        "role": "user",
                        "content": "上一轮输出因触及长度上限被截断，请精简描述并直接输出完整合法的 ActionExtractionOutput JSON。",
                    }
                )
                continue

            # No tool calls -> validate structured output (with resilient list salvaging) or transition to DRAFT
            if isinstance(turn.parsed_dict, dict):
                parsed_out, errs = _parse_action_output_resilient(turn.parsed_dict)
                if parsed_out is not None:
                    if errs:
                        draft_errors.extend(errs)
                    extracted = parsed_out
                    if stop_reason != "max_tool_turns_reached":
                        stop_reason = "done"
                    break

                format_retries += 1
                err_msg = errs[0] if errs else "schema validation failed"
                draft_errors.append(f"turn {total_llm_turns}: {err_msg}")
                phase = "DRAFT"
                if format_retries > self.budget.max_format_retries:
                    stop_reason = f"schema_error:{err_msg[:120]}"
                    break
                messages.append(_compact_assistant_msg(turn.content))
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"### [JSON Schema 校验失败 - 请仅修正以下字段并保留全部 rules]\n{err_msg}\n\n"
                            f"请严格对照标准字段名与枚举取值：\n```json\n{output_template}\n```"
                        ),
                    }
                )
                continue

            # Plain text response without JSON -> switch to DRAFT with explicit template + response_schema
            if can_tools:
                phase = "DRAFT"
                draft_errors.append(f"turn {total_llm_turns}: non-json text during EXPLORE, transitioning to DRAFT")
                messages.append(_compact_assistant_msg(turn.content))
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "探索已完成，请严格按照以下 JSON 模板输出最终结构化 JSON（不要省略 rules）：\n"
                            f"```json\n{output_template}\n```"
                        ),
                    }
                )
                continue

            format_retries += 1
            draft_errors.append(f"turn {total_llm_turns}: invalid_json")
            if format_retries > self.budget.max_format_retries:
                stop_reason = "invalid_json"
                break
            messages.append(_compact_assistant_msg(turn.content))
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "输出不是合法 JSON 对象，请直接输出以 `{` 开头、以 `}` 结尾的 JSON，严格遵循以下模板：\n"
                        f"```json\n{output_template}\n```"
                    ),
                }
            )

        rules: List[RuleAtom] = []
        updated_inputs: List[str] = []
        updated_outputs: List[str] = []
        affected_tables: List[str] = []
        new_ctxs: List[SharedContextAtom] = []

        if extracted is not None:
            updated_inputs = [x.strip() for x in extracted.updated_inputs if x.strip()]
            updated_outputs = [x.strip() for x in extracted.updated_outputs if x.strip()]
            affected_tables = [x.strip() for x in extracted.affected_tables if x.strip()]
            new_ctxs = list(extracted.new_shared_contexts)
            for idx, r in enumerate(extracted.rules, start=1):
                rid = r.rule_id.strip() if r.rule_id else f"{behavior.action_id}_R{idx}"
                aids = list(r.action_ids) if r.action_ids else [behavior.action_id]
                if behavior.action_id not in aids:
                    aids = [behavior.action_id, *aids]
                rules.append(r.model_copy(update={"rule_id": rid, "action_ids": aids}))

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        trace = ActionPullTrace(
            action_id=behavior.action_id,
            api_endpoints=list(behavior.api_endpoints),
            tool_turns=tool_turns,
            total_llm_turns=total_llm_turns,
            format_retries=format_retries,
            draft_errors=draft_errors,
            chars_read=chars_read,
            elapsed_ms=elapsed_ms,
            codegraph_indexed=self.graph_store.is_indexed(),
            observed_ranges=export_observed_ranges(
                ledger, self.project_root, self.client_root
            ),
            tool_calls=tool_calls_log,
            stop_reason=stop_reason,
        )
        return ActionEvidenceResult(
            action_id=behavior.action_id,
            rules=rules,
            updated_inputs=updated_inputs,
            updated_outputs=updated_outputs,
            affected_tables=affected_tables,
            new_shared_contexts=new_ctxs,
            trace=trace,
        )


def _merge_anchor_lists(
    existing: List[EvidenceAnchor], incoming: List[EvidenceAnchor]
) -> List[EvidenceAnchor]:
    merged = list(existing)
    seen = {
        (_norm_rel_path(a.file_path), a.start_line, a.end_line) for a in existing
    }
    for a in incoming:
        key = (_norm_rel_path(a.file_path), a.start_line, a.end_line)
        if key not in seen:
            seen.add(key)
            merged.append(a)
    return merged


def assemble_ledger(
    plan: BehaviorPlan,
    action_results: List[ActionEvidenceResult],
) -> PageRuleLedger:
    """S3 Assembly: merge per-action evidence with collision-free CTX renumbering,
    per-action observed_ranges isolation, full-condition rule deduplication, and BR_xxx numbering."""
    results_by_id = {res.action_id: res for res in action_results}

    merged_behaviors: List[BehaviorUnit] = []
    ctx_list: List[SharedContextAtom] = []
    ctx_id_to_idx: Dict[str, int] = {}
    ctx_sig_to_id: Dict[Tuple[str, str], str] = {}
    max_ctx_num = 0

    for c in plan.shared_contexts:
        if c.context_id in ctx_id_to_idx:
            continue
        ctx_id_to_idx[c.context_id] = len(ctx_list)
        ctx_list.append(c)
        ctx_sig_to_id[(c.kind, _norm_text(c.name))] = c.context_id
        m = re.fullmatch(r"CTX_(\d+)", c.context_id.strip())
        if m:
            max_ctx_num = max(max_ctx_num, int(m.group(1)))

    next_ctx_num = max(max_ctx_num + 1, len(ctx_list) + 1)

    def _alloc_ctx_id() -> str:
        nonlocal next_ctx_num
        while f"CTX_{next_ctx_num:02d}" in ctx_id_to_idx:
            next_ctx_num += 1
        cid = f"CTX_{next_ctx_num:02d}"
        next_ctx_num += 1
        return cid

    observed_ranges: Dict[str, List[Tuple[int, int]]] = {}
    observed_ranges_by_action: Dict[str, Dict[str, List[Tuple[int, int]]]] = {}
    per_action_ctx_remaps: Dict[str, Dict[str, str]] = {}

    for b in plan.behaviors:
        res = results_by_id.get(b.action_id)
        if res is None:
            merged_behaviors.append(b)
            continue

        merged_behaviors.append(
            b.model_copy(
                update={
                    "inputs": list(dict.fromkeys([*b.inputs, *res.updated_inputs])),
                    "outputs": list(dict.fromkeys([*b.outputs, *res.updated_outputs])),
                    "affected_tables": list(
                        dict.fromkeys([*b.affected_tables, *res.affected_tables])
                    ),
                }
            )
        )

        # Remap new_shared_contexts for this action so concurrent actions never collide on CTX_01 / NEW_CTX_01
        act_remap: Dict[str, str] = {}
        for c in res.new_shared_contexts:
            sig = (c.kind, _norm_text(c.name))
            if sig in ctx_sig_to_id:
                target_id = ctx_sig_to_id[sig]
                existing_idx = ctx_id_to_idx[target_id]
                existing_ctx = ctx_list[existing_idx]
                merged_anchors = _merge_anchor_lists(existing_ctx.anchors, c.anchors)
                ctx_list[existing_idx] = existing_ctx.model_copy(
                    update={"anchors": merged_anchors}
                )
            else:
                target_id = _alloc_ctx_id()
                ctx_id_to_idx[target_id] = len(ctx_list)
                ctx_sig_to_id[sig] = target_id
                ctx_list.append(c.model_copy(update={"context_id": target_id}))
            act_remap[c.context_id] = target_id
        per_action_ctx_remaps[b.action_id] = act_remap

        # Keep both per-action isolated observed ranges and page-wide merged union
        act_obs: Dict[str, List[Tuple[int, int]]] = {}
        for fp, rlist in res.trace.observed_ranges.items():
            norm_fp = _norm_rel_path(fp)
            act_obs[norm_fp] = merge_ranges([*act_obs.get(norm_fp, []), *rlist])
            observed_ranges.setdefault(norm_fp, []).extend(rlist)
        observed_ranges_by_action[b.action_id] = act_obs

    for fp in list(observed_ranges.keys()):
        observed_ranges[fp] = merge_ranges(observed_ranges[fp])

    dedup_rules: List[RuleAtom] = []
    sig_to_idx: Dict[Tuple[Any, ...], int] = {}

    for b in merged_behaviors:
        res = results_by_id.get(b.action_id)
        if res is None:
            continue
        act_remap = per_action_ctx_remaps.get(b.action_id, {})
        for rule in res.rules:
            remapped_ctxs = list(
                dict.fromkeys(
                    act_remap.get(cid, cid) for cid in rule.shared_context_refs if cid
                )
            )
            norm_rule = rule.model_copy(update={"shared_context_refs": remapped_ctxs})
            anchor_sig = tuple(
                sorted(
                    (_norm_rel_path(a.file_path), a.start_line, a.end_line)
                    for a in norm_rule.anchors
                )
            )
            dedup_key = (
                anchor_sig,
                norm_rule.category,
                norm_rule.is_negative_branch,
                _norm_text(norm_rule.condition),
            )
            if anchor_sig and dedup_key in sig_to_idx:
                existing = dedup_rules[sig_to_idx[dedup_key]]
                merged_aids = list(
                    dict.fromkeys([*existing.action_ids, *norm_rule.action_ids])
                )
                merged_ctxs = list(
                    dict.fromkeys(
                        [*existing.shared_context_refs, *norm_rule.shared_context_refs]
                    )
                )
                dedup_rules[sig_to_idx[dedup_key]] = existing.model_copy(
                    update={
                        "action_ids": merged_aids,
                        "shared_context_refs": merged_ctxs,
                    }
                )
            else:
                sig_to_idx[dedup_key] = len(dedup_rules)
                dedup_rules.append(norm_rule)

    numbered_rules = [
        r.model_copy(update={"rule_id": f"BR_{idx:03d}"})
        for idx, r in enumerate(dedup_rules, start=1)
    ]

    return PageRuleLedger(
        entry_id=plan.entry_id,
        page_title=plan.page_title,
        shared_contexts=ctx_list,
        behaviors=merged_behaviors,
        rules=numbered_rules,
        observed_ranges=observed_ranges,
        observed_ranges_by_action=observed_ranges_by_action,
    )
