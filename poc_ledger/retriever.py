from __future__ import annotations

import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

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
from .llm_utils import compact_assistant_msg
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
    UiSurfaceAtom,
    UiSurfacePullResult,
    normalize_table_names,
)

logger = logging.getLogger(__name__)


# Literal enums (category / anchors[].tier / kind) are rendered natively from Pydantic.
_ACTION_OUTPUT_FIELD_EXAMPLES: Dict[str, Any] = {
    "rules[].rule_id": "R1",
    "rules[].action_ids": ["ACT_01"],
    "rules[].condition": "触发或判定条件（非空、业务口径、语义自包含，禁止引用 R1/R2 等编号）",
    "rules[].constraint_or_logic": "业务约束或核心处理逻辑（非空、面向业务表达、语义自包含）",
    "rules[].outcome": "执行结果或错误提示（非空）",
    "rules[].is_negative_branch": True,
    "rules[].shared_context_refs": ["CTX_01"],
    "rules[].anchors[].file_path": "相对路径/目标后端文件",
    "rules[].anchors[].start_line": 10,
    "rules[].anchors[].end_line": 20,
    "rules[].anchors[].symbol": "method_or_symbol",
    "updated_inputs": ["参数或字段名"],
    "updated_outputs": ["返回结构或业务反馈"],
    "affected_tables": ["table_name"],
    "new_shared_contexts[].context_id": "NEW_CTX_01",
    "new_shared_contexts[].name": "跨多个业务动作共享的后端上下文名称",
    "new_shared_contexts[].summary": "简要说明",
    "new_shared_contexts[].anchors[].file_path": "相对路径/目标后端文件",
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


_NON_CODE_TABLE_SUFFIXES = frozenset({".md", ".markdown"})


def filter_observed_tables(
    tables: Sequence[str],
    ledger: SourceLedger,
) -> Tuple[List[str], List[str]]:
    """Keep only canonical table names literally appearing as whole identifiers in observed source files."""
    candidates = normalize_table_names(tables)
    if not candidates:
        return [], []

    # Intentionally scan whole observed files rather than narrow line spans: class-level ORM
    # table mappings sit in file headers while S2 reads methods below, so span-only slicing
    # drops real tables with zero false-positive reduction across benchmarks.
    chunks: List[str] = []
    for p_obj in ledger.export_observed_spans():
        if p_obj.suffix.lower() in _NON_CODE_TABLE_SUFFIXES:
            continue
        lines = ledger.read_lines(p_obj)
        if lines:
            chunks.append("\n".join(lines).lower())
    if not chunks:
        return [], candidates

    corpus = "\n".join(chunks)
    kept: List[str] = []
    dropped: List[str] = []
    for tbl in candidates:
        parts_re = r"[`\"'\[\]]*\.[`\"'\[\]]*".join(re.escape(p) for p in tbl.split("."))
        if re.search(rf"(?<![a-z0-9_]){parts_re}(?![a-z0-9_])", corpus):
            kept.append(tbl)
        else:
            dropped.append(tbl)
    return kept, dropped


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
    """Serialize SourceLedger observed spans into relative-path -> [(start, end)] dict via public API."""
    proj = project_root.resolve()
    cli = client_root.resolve() if client_root else proj
    out: Dict[str, List[Tuple[int, int]]] = {}

    for p_obj, spans in ledger.export_observed_spans().items():
        rel = p_obj.as_posix()
        for base in (proj, cli):
            try:
                rel = p_obj.resolve().relative_to(base).as_posix()
                break
            except ValueError:
                continue

        if spans is None:
            lines = ledger.read_lines(p_obj)
            end_ln = len(lines) if lines else 100_000
            merged = [(1, max(1, end_ln))]
        else:
            merged = list(spans)

        if merged:
            norm_rel = _norm_rel_path(rel)
            out[norm_rel] = merge_ranges([*out.get(norm_rel, []), *merged])
    return out


def _build_action_system_prompt(max_tool_turns: int, is_write_op: bool) -> str:
    depth_guidance = (
        "当前动作是【写操作/状态变更】：请专注顺着真实后端调用链追到核心业务校验、状态流转、写库、锁/事务或异步任务实现（不停留在薄层入口转发壳），"
        "优先提取后端异常/拦截分支（is_negative_branch=true）；前端交互与表单校验已由前置阶段独立全量提取，本阶段无需检索或读取前端文件。"
        if is_write_op
        else "当前动作是【只读查询】：请专注确认后端筛选条件、排序分页、权限过滤与返回口径，证据充分后尽早停止工具调用并输出结案 JSON；"
        "前端交互已由前置阶段独立提取，本阶段无需检索或读取前端文件。"
    )
    template = render_action_output_template()
    return (
        "你是后端代码取证与规则提炼专家，正在执行【阶段 S2：围绕单个 BehaviorUnit 的按需后端渐进取证】。\n"
        f"{depth_guidance}\n\n"
        "可用只读工具（由本地 CodeGraph SQLite 图谱与 SourceLedger 驱动，支持单轮并行调用多个工具）：\n"
        "1. `codegraph_explore`（首选）：按类名/符号名/路径查 CodeGraph 节点，一次返回带行号源码片段及 2 跳调用与实现关系。\n"
        "2. `outline_file`：查看大文件的类字段/方法大纲与行号，避免盲读上百行无关代码。\n"
        "3. `read_code_lines`：按精确行号区间精读源码（单次最多 200 行）。\n"
        "4. `search_code`：按关键字或正则检索字段声明/调用点（支持 `path_glob` 与 `context_lines`；"
        "**注意：若 keyword 含 `|` 等正则多词匹配语法，必须显式传 `regex=true`**；请传 `scope='backend'` 聚焦后端源码）。\n\n"
        f"取证与止损纪律（最多 {max_tool_turns} 轮工具调用）：\n"
        "- **严格单接口聚焦**：仅沿本动作 `api_endpoints` 给定的起始后端入口向下追链，严禁顺着同文件相邻的其他接口方法越界取证或抽取不属于本动作接口的规则。\n"
        "- **严禁凭 `search_code` 截断残片脑补逻辑**：`search_code` 仅用于定位文件行号或核对 1~5 行常量/配置；一旦看到方法体被截断或未闭合，必须用 `read_code_lines` 精读完整方法体后再写规则，未读到的分支宁可不写、严禁推断。\n"
        "- 遇到通用接口或委托方法（如 `handler.execute(...)` / `service.process(...)`）时，优先用 `search_code(keyword='字段名', scope='backend', path_glob='*当前文件名*')` 或 `outline_file` 确定真实类型，再直接调用 `codegraph_explore('真实类名')` 一步直达目标实现，避免误入同名无关类。\n"
        "- 一旦后端核心校验/分支/状态/写库/异常与源码锚点已齐备，立即停止工具调用并严格按下方 JSON 模板输出结案 JSON：\n"
        f"```json\n{template}\n```\n"
        "- 枚举取值必须严格使用模板中列出的值；每条 RuleAtom 必须具备非空的 condition / constraint_or_logic / outcome，且 anchors 的文件与行号必须严格落在你本轮已读到的真实源码行区间内。\n"
        "- 规则质量与口径纪律：\n"
        "  1) 每条 RuleAtom 必须**语义自包含**：严禁在 condition / constraint_or_logic / outcome 中引用 `R1`、`R2`、`BR_xxx` 等临时或交叉规则编号，须直接写明具体业务前提。\n"
        "  2) **排除纯框架样板**：不要为通用的入口异常包装（如统一的 try/catch 捕获异常并返回通用失败提示）或纯切面/审计日志注解单独产出业务规则，除非存在特定业务分支或差异化拦截。\n"
        "  3) **面向业务语言表述**：规则正文应聚焦业务条件、业务约束与执行结果（精确的文件路径、符号名和行号保留在 `anchors` 中即可，无需在正文堆砌内部实现标识）。\n"
        "- 共享上下文纪律：已知页面共享上下文请直接复用其 `CTX_xx` 编号填入 `shared_context_refs`；**仅当某状态、枚举字典、权限守卫或联动契约确实跨多个业务动作共享时**，才写入 `new_shared_contexts`（并使用 `NEW_CTX_01`、`NEW_CTX_02`... 命名）。\n"
        "- `affected_tables` 仅填写你在本动作已读取的 SQL / ORM / 实体映射 / DDL 等源码中**亲眼看到原文字面名**的物理表名（统一小写即可）；"
        "若调用链止步于外部依赖/二进制包且未读到任何真实表名定义，必须返回 `[]`，严禁根据类名、DTO、接口路径或前缀惯例推断表名（未在已读源码文件中出现的表名会被后置核验自动剔除）。"
    )


class DemandDrivenActionRetriever:
    """S2: Per-BehaviorUnit backend progressive retrieval loop backed by CodeGraph (GraphStore + LocalCodeGraphToolkit + SourceLedger)."""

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
        """Step 0 (Backend): Read ONLY depth=0 entry method(s) via toolkit so SourceLedger records exact spans."""
        snippets: List[str] = []
        chars = 0
        for ep_key in behavior.api_endpoints:
            ep = endpoints_by_key.get(ep_key)
            if ep is None or not ep.entry_file:
                continue
            target_ln = max(1, ep.entry_start_line)
            s = target_ln
            e = ep.entry_end_line if ep.entry_end_line >= s else s + self.budget.entry_preview_lines - 1
            if self.graph_store.is_indexed():
                if enc := self.graph_store.find_enclosing_node(ep.entry_file, target_ln):
                    es = max(1, int(enc[0]))
                    ee = max(es, int(enc[1]))
                    if es <= target_ln <= ee and (ee - es + 1) <= self.budget.entry_preview_lines * 2:
                        s, e = es, ee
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
        """Execute bounded backend EXPLORE (native CodeGraph tools) -> DRAFT (schema JSON) for ONE BehaviorUnit."""
        t0 = time.monotonic()

        # Pure UI-only actions (api_endpoints=[]) have no backend endpoints and must NEVER
        # enter the backend tool loop (frontend reflow is routed to S1b instead).
        if not behavior.api_endpoints:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            return ActionEvidenceResult(
                action_id=behavior.action_id,
                rules=[],
                trace=ActionPullTrace(
                    action_id=behavior.action_id,
                    api_endpoints=[],
                    tool_turns=0,
                    total_llm_turns=0,
                    chars_read=0,
                    elapsed_ms=elapsed_ms,
                    codegraph_indexed=self.graph_store.is_indexed(),
                    observed_ranges={},
                    tool_calls=[],
                    stop_reason="ui_only_no_backend_endpoint",
                ),
            )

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
        chars_state = {"read": 0}

        def _cg_max_chars() -> int:
            over_soft = (
                self.budget.max_chars_per_action > 0
                and chars_state["read"] >= self.budget.max_chars_per_action
            )
            return (
                min(self.budget.max_tool_output_chars, self.budget.soft_tool_output_chars)
                if over_soft
                else self.budget.max_tool_output_chars
            )

        registry = toolkit.build_registry(
            max_output_chars=self.budget.max_tool_output_chars,
            read_lines_max_output_chars=self.budget.max_read_lines_output_chars,
            codegraph_max_chars_fn=_cg_max_chars,
        )
        openai_tools = registry.to_openai_tools()

        max_tool_turns = (
            self.budget.write_max_tool_turns
            if behavior.is_write_op
            else self.budget.read_max_tool_turns
        )
        if reflow_findings:
            max_tool_turns = min(max_tool_turns, 4)

        entry_snippets, be_chars = self._seed_entry_snippets(
            behavior, endpoints_by_key, toolkit
        )
        chars_read = be_chars
        chars_state["read"] = chars_read

        ctx_summary = [
            {"context_id": c.context_id, "name": c.name, "summary": c.summary}
            for c in shared_contexts
        ]
        behavior_prompt_json = behavior.model_dump_json(indent=2, exclude={"affected_tables"})
        user_sections = [
            f"## 目标业务动作（单动作后端聚焦）\n{behavior_prompt_json}",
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
        use_schema = True
        disable_reasoning_next = False
        extracted: Optional[ActionExtractionOutput] = None
        max_loop_turns = max_tool_turns + self.budget.max_format_retries + 5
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

            stage = "POC_S2_EXPLORE" if can_tools else "POC_S2_DRAFT"
            with llm_call_stage(stage):
                try:
                    turn = provider.chat_turn(
                        messages,
                        tools=openai_tools if can_tools else None,
                        tool_choice="auto" if can_tools else None,
                        temperature=0.0,
                        max_tokens=8192,
                        reasoning_effort=effort,
                        response_schema=(ActionExtractionOutput if (not can_tools and use_schema) else None),
                    )
                except Exception as exc:
                    if not can_tools and use_schema:
                        use_schema = False
                        draft_errors.append(
                            f"schema_mode_fallback: {str(exc).splitlines()[0][:160]}"
                        )
                        continue
                    raise
            total_llm_turns += 1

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
                exec_map: Dict[int, Any] = {}
                seq_indices = [
                    i
                    for i, tc in enumerate(batch)
                    if not (spec := registry.get(tc.name)) or not spec.parallel_safe
                ]
                par_indices = [i for i in range(len(batch)) if i not in set(seq_indices)]
                for i in seq_indices:
                    tc = batch[i]
                    exec_map[i] = registry.execute(tc.name, tc.arguments)
                if len(par_indices) >= 2:
                    with ThreadPoolExecutor(max_workers=min(4, len(par_indices))) as pool:
                        futs = {
                            i: pool.submit(registry.execute, batch[i].name, batch[i].arguments)
                            for i in par_indices
                        }
                        for i, fut in futs.items():
                            exec_map[i] = fut.result()
                else:
                    for i in par_indices:
                        tc = batch[i]
                        exec_map[i] = registry.execute(tc.name, tc.arguments)

                for idx, tc in enumerate(turn.tool_calls):
                    if idx >= self.budget.max_calls_per_turn:
                        out_text = f"[已跳过] 单轮工具调用超过上限 ({self.budget.max_calls_per_turn})"
                    else:
                        tres = exec_map[idx]
                        out_text = tres.output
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

            if turn.truncated:
                format_retries += 1
                draft_errors.append(f"turn {total_llm_turns}: truncated")
                disable_reasoning_next = True
                phase = "DRAFT"
                if format_retries > self.budget.max_format_retries:
                    stop_reason = "truncated"
                    break
                messages.append(compact_assistant_msg(turn.content, limit=1200))
                messages.append(
                    {
                        "role": "user",
                        "content": "上一轮输出因触及长度上限被截断，请精简描述并直接输出完整合法的 ActionExtractionOutput JSON。",
                    }
                )
                continue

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
                messages.append(compact_assistant_msg(turn.content))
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

            if can_tools:
                phase = "DRAFT"
                draft_errors.append(f"turn {total_llm_turns}: non-json text during EXPLORE, transitioning to DRAFT")
                messages.append(compact_assistant_msg(turn.content))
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
            messages.append(compact_assistant_msg(turn.content))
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
            affected_tables, dropped_tables = filter_observed_tables(
                extracted.affected_tables, ledger
            )
            if dropped_tables:
                logger.info(
                    "[S2 BE] %s dropped ungrounded affected_tables: %s",
                    behavior.action_id,
                    dropped_tables,
                )
            new_ctxs = list(extracted.new_shared_contexts)
            for idx, r in enumerate(extracted.rules, start=1):
                rid = r.rule_id.strip() if r.rule_id else f"{behavior.action_id}_R{idx}"
                # Single-action S2 pull strictly owns behavior.action_id; cross-action sharing
                # is established deterministically by assemble_ledger when sibling actions also observe the anchor.
                rules.append(r.model_copy(update={"rule_id": rid, "action_ids": [behavior.action_id]}))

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


def merge_reflow_result(
    prev_res: Optional[ActionEvidenceResult],
    reflow_res: ActionEvidenceResult,
    *,
    prev_observed: Optional[Dict[str, List[Tuple[int, int]]]] = None,
    prev_behavior: Optional[BehaviorUnit] = None,
    fallback_shared_contexts: Optional[List[SharedContextAtom]] = None,
    plan_ctx_ids: Optional[Set[str]] = None,
) -> ActionEvidenceResult:
    """Merge an S3->S2 single-action reflow result with its prior R1 state so incremental
    reflow preserves earlier observed_ranges, metadata, and referenced shared contexts."""
    merged_obs: Dict[str, List[Tuple[int, int]]] = {}
    for source in (
        prev_observed or {},
        prev_res.trace.observed_ranges if prev_res else {},
        reflow_res.trace.observed_ranges,
    ):
        for fp, spans in source.items():
            norm_fp = _norm_rel_path(fp)
            merged_obs[norm_fp] = merge_ranges([*merged_obs.get(norm_fp, []), *spans])

    merged_inputs = list(
        dict.fromkeys(
            [
                *(prev_res.updated_inputs if prev_res else []),
                *(prev_behavior.inputs if prev_behavior else []),
                *reflow_res.updated_inputs,
            ]
        )
    )
    merged_outputs = list(
        dict.fromkeys(
            [
                *(prev_res.updated_outputs if prev_res else []),
                *(prev_behavior.outputs if prev_behavior else []),
                *reflow_res.updated_outputs,
            ]
        )
    )
    base_tables = (
        prev_res.affected_tables
        if prev_res is not None
        else (prev_behavior.affected_tables if prev_behavior is not None else [])
    )
    merged_tables = normalize_table_names([*base_tables, *reflow_res.affected_tables])

    final_rules = list(reflow_res.rules) if reflow_res.rules else list(prev_res.rules if prev_res else [])
    referenced_cids: Set[str] = {
        cid for r in final_rules for cid in r.shared_context_refs if cid
    }
    plan_ids = set(plan_ctx_ids or ())
    fallback_by_id = {c.context_id: c for c in (fallback_shared_contexts or [])}

    merged_ctxs: List[SharedContextAtom] = []
    seen_ctx_ids: Set[str] = set()
    seen_ctx_sigs: Set[Tuple[str, str]] = set()

    for cid in sorted(referenced_cids):
        if cid in plan_ids:
            continue
        ctx = fallback_by_id.get(cid)
        if ctx is not None and cid not in seen_ctx_ids:
            seen_ctx_ids.add(cid)
            seen_ctx_sigs.add((ctx.kind, _norm_text(ctx.name)))
            merged_ctxs.append(ctx)

    for src_ctxs in (reflow_res.new_shared_contexts, prev_res.new_shared_contexts if prev_res else []):
        for c in src_ctxs:
            sig = (c.kind, _norm_text(c.name))
            if c.context_id in seen_ctx_ids or sig in seen_ctx_sigs:
                continue
            seen_ctx_ids.add(c.context_id)
            seen_ctx_sigs.add(sig)
            merged_ctxs.append(c)

    api_eps = list(
        reflow_res.trace.api_endpoints
        or (prev_res.trace.api_endpoints if prev_res else [])
        or (prev_behavior.api_endpoints if prev_behavior else [])
    )
    merged_trace = reflow_res.trace.model_copy(
        update={
            "api_endpoints": api_eps,
            "observed_ranges": merged_obs,
        }
    )
    return ActionEvidenceResult(
        action_id=reflow_res.action_id,
        rules=final_rules,
        updated_inputs=merged_inputs,
        updated_outputs=merged_outputs,
        affected_tables=merged_tables,
        new_shared_contexts=merged_ctxs,
        trace=merged_trace,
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


def _anchors_strongly_overlap(
    a_list: List[EvidenceAnchor],
    b_list: List[EvidenceAnchor],
    *,
    min_lines: int = 3,
    min_ratio: float = 0.5,
) -> bool:
    """Return True when two anchor lists share a substantial overlapping line block in the same file."""
    for a in a_list:
        afp = _norm_rel_path(a.file_path)
        aspan = max(1, a.end_line - a.start_line + 1)
        for b in b_list:
            if afp != _norm_rel_path(b.file_path):
                continue
            bspan = max(1, b.end_line - b.start_line + 1)
            min_span = min(aspan, bspan)
            if min_span < min_lines:
                continue
            overlap = min(a.end_line, b.end_line) - max(a.start_line, b.start_line) + 1
            if overlap >= min_lines and (overlap / min_span) >= min_ratio:
                return True
    return False


def _find_matching_s2_context(
    incoming: SharedContextAtom,
    ctx_list: List[SharedContextAtom],
    s1_ctx_ids: Set[str],
) -> Optional[str]:
    """Deterministically deduplicate S2-discovered contexts by code_key or strong source anchor overlap."""
    inc_key = _norm_text(incoming.code_key or "")
    for existing in ctx_list:
        if inc_key and existing.code_key and inc_key == _norm_text(existing.code_key):
            return existing.context_id
        if existing.context_id in s1_ctx_ids:
            continue
        if incoming.anchors and existing.anchors and _anchors_strongly_overlap(
            incoming.anchors, existing.anchors
        ):
            return existing.context_id
    return None


def merge_frontend_and_backend_results(
    fe_results: List[ActionEvidenceResult],
    be_results: List[ActionEvidenceResult],
) -> List[ActionEvidenceResult]:
    """Combine S1b frontend results (tier='frontend' rules + FE observed_ranges) and
    S2 backend results (BE rules + BE observed_ranges) per action_id before S3 assembly."""
    fe_by_id = {r.action_id: r for r in fe_results}
    be_by_id = {r.action_id: r for r in be_results}
    all_ids: List[str] = list(dict.fromkeys([*(r.action_id for r in fe_results), *(r.action_id for r in be_results)]))

    combined: List[ActionEvidenceResult] = []
    for aid in all_ids:
        fe = fe_by_id.get(aid)
        be = be_by_id.get(aid)
        if fe is None and be is not None:
            combined.append(
                be.model_copy(update={"affected_tables": normalize_table_names(be.affected_tables)})
            )
            continue
        if be is None and fe is not None:
            combined.append(fe.model_copy(update={"affected_tables": []}))
            continue
        assert fe is not None and be is not None

        merged_obs: Dict[str, List[Tuple[int, int]]] = {}
        for obs_map in (fe.trace.observed_ranges, be.trace.observed_ranges):
            for fp, spans in obs_map.items():
                norm_fp = _norm_rel_path(fp)
                merged_obs[norm_fp] = merge_ranges([*merged_obs.get(norm_fp, []), *spans])

        fe_rules = list(fe.rules)
        be_rules = list(be.rules)
        fe_ctxs = list(fe.new_shared_contexts)
        be_ctxs = list(be.new_shared_contexts)

        # Disambiguate colliding local context_ids (e.g. both FE and BE emitting NEW_CTX_01)
        # so assemble_ledger's per-action remap never overwrites FE's context with BE's.
        fe_sig_by_id = {c.context_id: (c.kind, _norm_text(c.name)) for c in fe_ctxs}
        be_collide_remap: Dict[str, str] = {}
        fe_collide_remap: Dict[str, str] = {}
        used_local_ids = {c.context_id for c in fe_ctxs} | {c.context_id for c in be_ctxs}
        for c in be_ctxs:
            if c.context_id in fe_sig_by_id and fe_sig_by_id[c.context_id] != (c.kind, _norm_text(c.name)):
                fe_new = f"FE_{c.context_id}"
                while fe_new in used_local_ids:
                    fe_new = f"FE_{fe_new}"
                used_local_ids.add(fe_new)
                fe_collide_remap[c.context_id] = fe_new

                be_new = f"BE_{c.context_id}"
                while be_new in used_local_ids:
                    be_new = f"BE_{be_new}"
                used_local_ids.add(be_new)
                be_collide_remap[c.context_id] = be_new

        if fe_collide_remap:
            fe_ctxs = [
                c.model_copy(update={"context_id": fe_collide_remap.get(c.context_id, c.context_id)})
                for c in fe_ctxs
            ]
            fe_rules = [
                r.model_copy(
                    update={
                        "shared_context_refs": [
                            fe_collide_remap.get(cid, cid) for cid in r.shared_context_refs
                        ]
                    }
                )
                for r in fe_rules
            ]
        if be_collide_remap:
            be_ctxs = [
                c.model_copy(update={"context_id": be_collide_remap.get(c.context_id, c.context_id)})
                for c in be_ctxs
            ]
            be_rules = [
                r.model_copy(
                    update={
                        "shared_context_refs": [
                            be_collide_remap.get(cid, cid) for cid in r.shared_context_refs
                        ]
                    }
                )
                for r in be_rules
            ]

        merged_rules = [*fe_rules, *be_rules]
        merged_ctxs = [*fe_ctxs, *be_ctxs]
        merged_trace = ActionPullTrace(
            action_id=aid,
            api_endpoints=list(dict.fromkeys([*fe.trace.api_endpoints, *be.trace.api_endpoints])),
            tool_turns=fe.trace.tool_turns + be.trace.tool_turns,
            total_llm_turns=fe.trace.total_llm_turns + be.trace.total_llm_turns,
            format_retries=fe.trace.format_retries + be.trace.format_retries,
            draft_errors=[*fe.trace.draft_errors, *be.trace.draft_errors],
            chars_read=fe.trace.chars_read + be.trace.chars_read,
            elapsed_ms=fe.trace.elapsed_ms + be.trace.elapsed_ms,
            codegraph_indexed=be.trace.codegraph_indexed,
            observed_ranges=merged_obs,
            tool_calls=list(be.trace.tool_calls),
            stop_reason=be.trace.stop_reason,
        )
        combined.append(
            ActionEvidenceResult(
                action_id=aid,
                rules=merged_rules,
                updated_inputs=list(dict.fromkeys([*fe.updated_inputs, *be.updated_inputs])),
                updated_outputs=list(dict.fromkeys([*fe.updated_outputs, *be.updated_outputs])),
                affected_tables=normalize_table_names(be.affected_tables),
                new_shared_contexts=merged_ctxs,
                trace=merged_trace,
            )
        )
    return combined


def assemble_ledger(
    plan: BehaviorPlan,
    action_results: List[ActionEvidenceResult],
    *,
    ui_result: Optional[UiSurfacePullResult] = None,
) -> PageRuleLedger:
    """S3 Assembly: merge per-action evidence with collision-free CTX renumbering,
    anchor-overlap S2 context deduplication, per-action observed_ranges isolation,
    full-condition rule deduplication, BR_xxx numbering, and page-level UI surfaces."""
    results_by_id = {res.action_id: res for res in action_results}

    merged_behaviors: List[BehaviorUnit] = []
    ctx_list: List[SharedContextAtom] = []
    ctx_id_to_idx: Dict[str, int] = {}
    ctx_sig_to_id: Dict[Tuple[str, str], str] = {}
    s1_ctx_ids: Set[str] = set()
    max_ctx_num = 0

    for c in plan.shared_contexts:
        if c.context_id in ctx_id_to_idx:
            continue
        ctx_id_to_idx[c.context_id] = len(ctx_list)
        ctx_list.append(c)
        s1_ctx_ids.add(c.context_id)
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
            merged_behaviors.append(b.model_copy(update={"affected_tables": []}))
            continue

        merged_behaviors.append(
            b.model_copy(
                update={
                    "inputs": list(dict.fromkeys([*b.inputs, *res.updated_inputs])),
                    "outputs": list(dict.fromkeys([*b.outputs, *res.updated_outputs])),
                    "affected_tables": normalize_table_names(res.affected_tables),
                }
            )
        )

        act_remap: Dict[str, str] = {}
        for c in res.new_shared_contexts:
            sig = (c.kind, _norm_text(c.name))
            target_id = ctx_sig_to_id.get(sig) or _find_matching_s2_context(
                c, ctx_list, s1_ctx_ids
            )
            if target_id is not None:
                existing_idx = ctx_id_to_idx[target_id]
                existing_ctx = ctx_list[existing_idx]
                merged_anchors = _merge_anchor_lists(existing_ctx.anchors, c.anchors)
                ctx_list[existing_idx] = existing_ctx.model_copy(
                    update={
                        "anchors": merged_anchors,
                        "code_key": existing_ctx.code_key or c.code_key,
                    }
                )
            else:
                target_id = _alloc_ctx_id()
                ctx_id_to_idx[target_id] = len(ctx_list)
                ctx_sig_to_id[sig] = target_id
                ctx_list.append(c.model_copy(update={"context_id": target_id}))
            act_remap[c.context_id] = target_id
        per_action_ctx_remaps[b.action_id] = act_remap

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

    assembled_surfaces: List[UiSurfaceAtom] = []
    ui_observed_ranges: Dict[str, List[Tuple[int, int]]] = {}
    if ui_result is not None:
        action_to_group: Dict[str, str] = {
            b.action_id: (b.module_group or "默认功能块") for b in merged_behaviors
        }
        logic_only_aids: Set[str] = {
            b.action_id for b in merged_behaviors if b.trigger_type == "logic_only"
        }
        valid_groups = list(dict.fromkeys(action_to_group.values()))
        valid_group_set = set(valid_groups)

        for s_idx, surf in enumerate(ui_result.ui_surfaces, start=1):
            clean_action_ids = [
                aid for aid in surf.action_ids if aid not in logic_only_aids
            ]
            grp = (surf.module_group or "").strip()
            if valid_group_set and grp not in valid_group_set:
                aligned = next(
                    (action_to_group[aid] for aid in clean_action_ids if aid in action_to_group),
                    None,
                ) or next(
                    (action_to_group[aid] for aid in surf.action_ids if aid in action_to_group),
                    None,
                )
                grp = aligned or valid_groups[0]
            elif not grp:
                grp = valid_groups[0] if valid_groups else "默认功能块"

            norm_s_anchors = [
                a.model_copy(
                    update={"file_path": _norm_rel_path(a.file_path), "tier": "frontend"}
                )
                for a in surf.anchors
            ]
            norm_items = [
                it.model_copy(
                    update={
                        "anchors": [
                            a.model_copy(
                                update={
                                    "file_path": _norm_rel_path(a.file_path),
                                    "tier": "frontend",
                                }
                            )
                            for a in it.anchors
                        ]
                    }
                )
                for it in surf.items
            ]
            assembled_surfaces.append(
                surf.model_copy(
                    update={
                        "surface_id": f"UI_{s_idx:02d}",
                        "module_group": grp,
                        "action_ids": clean_action_ids,
                        "anchors": norm_s_anchors,
                        "items": norm_items,
                    }
                )
            )

        for fp, rlist in ui_result.trace.observed_ranges.items():
            norm_fp = _norm_rel_path(fp)
            ui_observed_ranges[norm_fp] = merge_ranges(
                [*ui_observed_ranges.get(norm_fp, []), *rlist]
            )
            observed_ranges[norm_fp] = merge_ranges(
                [*observed_ranges.get(norm_fp, []), *rlist]
            )

    return PageRuleLedger(
        entry_id=plan.entry_id,
        page_title=plan.page_title,
        shared_contexts=ctx_list,
        behaviors=merged_behaviors,
        rules=numbered_rules,
        ui_surfaces=assembled_surfaces,
        observed_ranges=observed_ranges,
        observed_ranges_by_action=observed_ranges_by_action,
        ui_observed_ranges=ui_observed_ranges,
    )
