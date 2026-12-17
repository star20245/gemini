"""S1c: Bounded on-demand UI structure retrieval backed by LocalCodeGraphToolkit & SourceLedger.

Design invariants:
1. Completely framework-agnostic: zero file-extension whitelists, zero framework heuristics.
2. Reuses the exact EXPLORE (native tools) -> DRAFT (structured JSON) protocol and SourceLedger
   as S2 (`DemandDrivenActionRetriever`), so single-file pages conclude in 0 tool turns while
   cross-file column/component/config definitions are chased on demand within a strict turn budget.
3. All extracted `UiSurfaceAtom` / `UiItemAtom` anchors are normalized to `tier="frontend"` and
   backed by recorded `ui_observed_ranges` for S3 G1 verification.
"""
from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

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
from .retriever import export_observed_ranges
from .schema import (
    ActionPullTrace,
    BehaviorPlan,
    EvidenceAnchor,
    FactIndex,
    GateFinding,
    ToolCallRecord,
    UiSurfaceAtom,
    UiSurfaceExtractionOutput,
    UiSurfacePullResult,
)


_UI_OUTPUT_FIELD_EXAMPLES: Dict[str, Any] = {
    "ui_surfaces[].surface_id": "UI_01",
    "ui_surfaces[].module_group": "对齐 BehaviorPlan 中已有 module_group",
    "ui_surfaces[].name": "高内聚界面区域名称（如：主数据列表、顶部筛选栏、行内操作列、编辑弹窗表单）",
    "ui_surfaces[].action_ids": ["ACT_01"],
    "ui_surfaces[].items[].label": "真实界面展示文案（列头、字段标签、按钮名称或提示文案）",
    "ui_surfaces[].items[].field_key": "绑定字段或属性键（无则填 null）",
    "ui_surfaces[].items[].widget_type": "控件类型（文本框/下拉框/日期选择/复选框/按钮/图标列等，无则填 null）",
    "ui_surfaces[].items[].note": "25字以内简明静态属性（只读/默认值/提示文案，无则留空；不写动态规则）",
    "ui_surfaces[].items[].anchors": [],
    "ui_surfaces[].anchors[].file_path": "相对路径/源码或配置文件",
    "ui_surfaces[].anchors[].start_line": 10,
    "ui_surfaces[].anchors[].end_line": 25,
    "ui_surfaces[].anchors[].symbol": "源码符号或配置键名（配置文件无符号时填 null）",
}

_ROLE_PRIORITY: Dict[str, int] = {
    "entry": 0,
    "source_block": 1,
    "component": 2,
}


def render_ui_output_template() -> str:
    """Render exact UiSurfaceExtractionOutput JSON template with Literal enums from Pydantic."""
    return render_pydantic_prompt_template(
        UiSurfaceExtractionOutput,
        field_examples=_UI_OUTPUT_FIELD_EXAMPLES,
        indent=2,
    )


class UiPullBudget(BaseModel):
    max_tool_turns: int = 4
    max_calls_per_turn: int = 4
    max_chars_total: int = 24_000
    entry_view_char_budget: int = 36_000
    soft_tool_output_chars: int = 3_000
    max_tool_output_chars: int = 6_000
    max_read_lines_output_chars: int = 24_000
    max_format_retries: int = 2


def _norm_rel_path(fp: str) -> str:
    return (fp or "").replace("\\", "/").lstrip("./")


def _compute_focus_dir(file_paths: Sequence[str]) -> str:
    """Derive a generic shared directory prefix from frontend files to prioritize nearby search hits."""
    parts_list = [
        _norm_rel_path(fp).split("/")[:-1]
        for fp in file_paths
        if _norm_rel_path(fp)
    ]
    if not parts_list:
        return ""
    common: List[str] = []
    for segs in zip(*parts_list):
        if len(set(segs)) == 1:
            common.append(segs[0])
        else:
            break
    return "/".join(common)


def _parse_ui_output_resilient(
    raw_dict: Dict[str, Any],
) -> Tuple[Optional[UiSurfaceExtractionOutput], List[str]]:
    """Validate UiSurfaceExtractionOutput; salvage valid UiSurfaceAtoms on partial list errors."""
    try:
        return UiSurfaceExtractionOutput.model_validate(raw_dict), []
    except Exception as exc:
        raw_surfaces = raw_dict.get("ui_surfaces")
        if isinstance(raw_surfaces, list) and raw_surfaces:
            parsed = parse_model_list_resilient(
                raw_surfaces, UiSurfaceAtom, field_name="ui_surfaces", max_errors=5
            )
            if parsed.valid_items:
                return UiSurfaceExtractionOutput(ui_surfaces=parsed.valid_items), parsed.errors
        err = format_validation_error(
            exc,
            raw_data=raw_dict,
            root_model=UiSurfaceExtractionOutput,
            max_groups=5,
            max_chars=600,
        )
        return None, [err]


def _normalize_ui_surfaces(
    surfaces: List[UiSurfaceAtom],
    plan: BehaviorPlan,
) -> List[UiSurfaceAtom]:
    """Enforce frontend tier on all anchors, align module_group with BehaviorPlan,
    and strip logic_only (unmounted) actions from UI surface bindings."""
    action_to_group: Dict[str, str] = {
        b.action_id: (b.module_group or "默认功能块") for b in plan.behaviors
    }
    logic_only_aids: Set[str] = {
        b.action_id for b in plan.behaviors if b.trigger_type == "logic_only"
    }
    valid_groups = list(dict.fromkeys(action_to_group.values()))
    valid_group_set = set(valid_groups)

    normalized: List[UiSurfaceAtom] = []
    for idx, surf in enumerate(surfaces, start=1):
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
                update={
                    "file_path": _norm_rel_path(a.file_path),
                    "tier": "frontend",
                }
            )
            for a in surf.anchors
        ]
        norm_items = []
        for item in surf.items:
            norm_i_anchors = [
                a.model_copy(
                    update={
                        "file_path": _norm_rel_path(a.file_path),
                        "tier": "frontend",
                    }
                )
                for a in item.anchors
            ]
            norm_items.append(item.model_copy(update={"anchors": norm_i_anchors}))

        normalized.append(
            surf.model_copy(
                update={
                    "surface_id": f"UI_{idx:02d}",
                    "module_group": grp,
                    "action_ids": clean_action_ids,
                    "anchors": norm_s_anchors,
                    "items": norm_items,
                }
            )
        )
    return normalized


def _build_ui_system_prompt(max_tool_turns: int, output_template: str) -> str:
    return (
        "你是严谨的前端架构分析工程师，负责【阶段 S1c：页面级静态界面结构按需取证】。\n"
        "你的唯一职责是提取本页真实存在的**静态界面结构**（表格列头、筛选栏、表单录入项、工具栏/行内操作按钮、树节点展示项、详情展示面板），"
        "**只记录静态展示与绑定信息，不要把动态校验、权限拦截或业务状态流转规则写入 note**（动态规则已由其他阶段独立提取）。\n\n"
        "取证与防幻觉纪律：\n"
        "1. **零多余调用原则**：若起始已内联的视图/组件源码已完整包含所有表头列、筛选控件、表单字段与按钮定义，**无需调用任何工具**，直接仅输出纯 JSON 对象（不要在 JSON 前后附加说明文字）即可 1 轮结案。\n"
        "2. **跨文件按需追链（预算上限 %d 轮工具调用）**：\n"
        "   - 若入口视图中仅看到占位列（如无语义的 C1/C2 占位）、外部配置标识、表/表单初始化函数调用、或跨文件引用的自定义单元格/子组件/弹窗，**必须**使用工具追到真实列头与控件定义源码或配置文件，严禁停留在占位列或用“列表数据区”一笔带过；\n"
        "   - 调用 `search_code` 查找跨文件配置或组件定义时，**必须使用 `scope=\"all\"`、留空 `path_glob=\"\"`（不要盲猜特定文件后缀，工具会自动兼顾源码与配置文件），并显式传入 `context_lines=5`**；若配置块超过上下 5 行，再用 `read_code_lines` 一次读全；\n"
        "   - 对于起始仅给大纲、未内联的同页子视图或弹窗文件，如涉及独立界面区域（列表/筛选/表单/按钮），用 `read_code_lines` 精准补读后提取。\n"
        "3. **严禁伪造与严禁套壳**：\n"
        "   - 每个 `UiSurfaceAtom` 的 `anchors` **必须非空**，且必须指向你实际读取过的源码或配置文件精确行区间；\n"
        "   - 同一连续配置块/模板块内的同源列或字段直接共用父级 `surface.anchors`，子项 `item.anchors` 默认留空 `[]` 以保持输出紧凑；**仅当某子项定义在与父级不同的独立文件时，拆成独立 `UiSurfaceAtom` 或显式填写该项的 `item.anchors`**；\n"
        "   - `note` 控制在 25 字以内，**严格使用产品与业务语言**描述静态属性（如占位提示、默认选项、只读、日期格式、悬浮提示、字数上限；无补充属性直接填 `\"\"`）；**严禁写入样式类名、组件实现类名、图标名、字体/字号、布局边距、模板占位变量或事件绑定表达式**，也不要写入动态校验与权限规则；\n"
        "   - 锚点 `symbol` 仅当锚点位于真实函数/方法/类体内时填写源码中的真实符号名；模板标签或配置文件锚点**一律填 `null`**（严禁自造伪选择器）；\n"
        "   - 按独立视觉区域拆分 `UiSurfaceAtom`（例如表格底部的分页栏单独作为一个工具栏区域，不要混入行内操作菜单气泡中）；\n"
        "   - **严禁将不可见的内部排序键、内部主键或隐藏中间字段写成可见表格列**；若某业务动作仅在逻辑层存在而未在任何界面控件挂载（如 `trigger_type=\"logic_only\"`），如实不伪造按钮，且**严禁将该动作 ID 绑入任何表格或容器的 `action_ids`**。\n"
        "4. `module_group` 必须严格取自给定 `BehaviorPlan` 中已有的模块分组名称；`action_ids` 仅填写在该界面区域内存在真实交互触发入口的 `ACT_xx`。\n"
        "5. 证据充分时立即停止工具调用，仅输出严格符合以下结构的纯 JSON 对象（勿输出额外正文）：\n"
        "```json\n%s\n```"
    ) % (max_tool_turns, output_template)


def load_matching_ui_surfaces(
    ui_file: Path,
    plan: BehaviorPlan,
) -> Tuple[Optional[UiSurfacePullResult], Optional[str]]:
    """Load 03_ui_surfaces.json only when its entry_id and action_ids match the current BehaviorPlan."""
    if not ui_file.is_file():
        return None, None
    try:
        res = UiSurfacePullResult.model_validate_json(ui_file.read_text(encoding="utf-8"))
    except Exception as exc:
        return None, f"{ui_file.name}: invalid UiSurfacePullResult ({type(exc).__name__}: {exc})"

    if res.entry_id != plan.entry_id:
        return (
            None,
            f"{ui_file.name}: entry_id mismatch ({res.entry_id!r} != {plan.entry_id!r})",
        )
    valid_aids = {b.action_id for b in plan.behaviors}
    dangling = sorted(
        {
            aid
            for s in res.ui_surfaces
            for aid in s.action_ids
            if aid and aid not in valid_aids
        }
    )
    if dangling:
        return (
            None,
            f"{ui_file.name}: stale action_ids not in current BehaviorPlan ({dangling[:10]})",
        )
    return res, None


def merge_ui_reflow_result(
    previous: Optional[UiSurfacePullResult],
    reflow: UiSurfacePullResult,
) -> UiSurfacePullResult:
    """Merge S3 UI reflow output while preserving previously observed ranges and cumulative stats."""
    merged_obs: Dict[str, List[Tuple[int, int]]] = {}
    for src in (
        previous.trace.observed_ranges if previous else {},
        reflow.trace.observed_ranges,
    ):
        for fp, spans in src.items():
            norm = _norm_rel_path(fp)
            merged_obs[norm] = merge_ranges([*merged_obs.get(norm, []), *spans])

    merged_trace = reflow.trace.model_copy(
        update={
            "observed_ranges": merged_obs,
            "tool_calls": [
                *(previous.trace.tool_calls if previous else []),
                *reflow.trace.tool_calls,
            ],
            "tool_turns": (previous.trace.tool_turns if previous else 0) + reflow.trace.tool_turns,
            "total_llm_turns": (previous.trace.total_llm_turns if previous else 0)
            + reflow.trace.total_llm_turns,
            "chars_read": (previous.trace.chars_read if previous else 0) + reflow.trace.chars_read,
            "elapsed_ms": (previous.trace.elapsed_ms if previous else 0) + reflow.trace.elapsed_ms,
        }
    )
    return reflow.model_copy(update={"trace": merged_trace})


class DemandDrivenUiRetriever:
    """S1c page-level bounded UI surface retriever reusing LocalCodeGraphToolkit & SourceLedger."""

    def __init__(
        self,
        project_root: Path,
        *,
        client_root: Optional[Path] = None,
        repo_index: Optional[RepoIndex] = None,
        client_index: Optional[RepoIndex] = None,
        graph_store: Optional[GraphStore] = None,
        budget: Optional[UiPullBudget] = None,
    ) -> None:
        self.project_root = project_root.resolve()
        self.client_root = (client_root or project_root).resolve()
        self.repo_index = repo_index or RepoIndex(str(self.project_root))
        self.client_index = client_index
        self.graph_store = graph_store or GraphStore(
            str(self.project_root), repo_index=self.repo_index
        )
        self.budget = budget or UiPullBudget()

    def _seed_frontend_context(
        self,
        fact_index: FactIndex,
        toolkit: LocalCodeGraphToolkit,
    ) -> Tuple[List[str], List[str], int]:
        """Generic 2-layer Turn 0 seeding: outlines for all frontend_files + budgeted read_code_lines."""
        dedup_refs: List[Tuple[str, str, int]] = []
        seen: set[str] = set()
        for idx, ref in enumerate(fact_index.frontend_files):
            fp = _norm_rel_path(ref.file_path)
            if not fp or fp in seen:
                continue
            seen.add(fp)
            dedup_refs.append((fp, ref.role or "component", idx))

        # Measure line counts generically (no extension or keyword heuristics)
        meta: List[Tuple[int, int, int, str, str, int]] = []
        for fp, role, orig_idx in dedup_refs:
            abs_p = toolkit.ledger.safe_resolve(fp)
            lines = self.repo_index.read_lines(abs_p) if abs_p else None
            total_lines = len(lines) if lines is not None else 0
            total_chars = sum(len(ln) + 1 for ln in lines) if lines is not None else 0
            prio = _ROLE_PRIORITY.get(role, 3)
            meta.append((prio, total_chars, orig_idx, fp, role, total_lines))

        # Layer 1: outlines in original manifest order
        outlines: List[str] = []
        for fp, role, _ in dedup_refs:
            outlines.append(f"[{role}] `{fp}`\n{toolkit.outline_file(fp)}")

        # Layer 2: inline files within entry_view_char_budget (role priority -> smaller files first)
        inlined_blocks: List[str] = []
        used_chars = 0
        cap = max(2_000, int(self.budget.entry_view_char_budget))

        for _, est_chars, _, fp, _, total_lines in sorted(meta, key=lambda x: (x[0], x[1], x[2])):
            if total_lines <= 0:
                continue
            # Always allow at least the first file (if budget allows a prefix), otherwise only full fits
            if inlined_blocks and used_chars + est_chars > cap:
                continue
            start = 1
            while start <= total_lines and used_chars < cap:
                end = min(total_lines, start + 199)
                blk = toolkit.read_code_lines(fp, start, end)
                inlined_blocks.append(blk)
                used_chars += len(blk)
                start = end + 1
                if used_chars >= cap:
                    break

        return outlines, inlined_blocks, used_chars

    def pull_ui_surfaces(
        self,
        fact_index: FactIndex,
        plan: BehaviorPlan,
        provider: IModelProvider,
        *,
        reflow_findings: Optional[List[GateFinding]] = None,
        previous_surfaces: Optional[List[UiSurfaceAtom]] = None,
    ) -> UiSurfacePullResult:
        """Execute bounded EXPLORE (native tools) -> DRAFT (schema JSON) for page UI surfaces."""
        t0 = time.monotonic()

        if not fact_index.frontend_files:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            return UiSurfacePullResult(
                entry_id=plan.entry_id,
                ui_surfaces=[],
                trace=ActionPullTrace(
                    action_id="UI_SURFACES",
                    api_endpoints=[],
                    tool_turns=0,
                    total_llm_turns=0,
                    chars_read=0,
                    elapsed_ms=elapsed_ms,
                    codegraph_indexed=self.graph_store.is_indexed(),
                    observed_ranges={},
                    tool_calls=[],
                    stop_reason="no_frontend_files",
                ),
            )

        ledger = SourceLedger(
            str(self.project_root),
            str(self.client_root),
            repo_index=self.repo_index,
            graph_store=self.graph_store,
        )
        focus_dir = _compute_focus_dir([f.file_path for f in fact_index.frontend_files])
        toolkit = LocalCodeGraphToolkit(
            project_root=str(self.project_root),
            client_root=str(self.client_root),
            repo_index=self.repo_index,
            client_index=self.client_index,
            graph_store=self.graph_store,
            ledger=ledger,
            focus_dir=focus_dir,
        )

        chars_state = {"read": 0}

        def _cg_max_chars() -> int:
            over_soft = (
                self.budget.max_chars_total > 0
                and chars_state["read"] >= self.budget.max_chars_total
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
            min(self.budget.max_tool_turns, 3)
            if reflow_findings
            else self.budget.max_tool_turns
        )
        outlines, inlined_blocks, seed_chars = self._seed_frontend_context(fact_index, toolkit)
        chars_read = seed_chars
        tool_chars_read = 0
        chars_state["read"] = 0

        behavior_catalog = [
            {
                "action_id": b.action_id,
                "module_group": b.module_group,
                "name": b.name,
                "ui_label": b.ui_label,
                "trigger_type": b.trigger_type,
            }
            for b in plan.behaviors
        ]
        user_sections = [
            f"## 目标页面：`{plan.page_title}` (`{plan.entry_id}`)\n"
            f"### 已有业务动作与模块分组目录（module_group 与 action_ids 必须严格对齐此表）\n"
            f"```json\n{json.dumps(behavior_catalog, ensure_ascii=False, indent=2)}\n```",
            "## 本页前端文件清单与大纲\n" + "\n\n".join(outlines),
            "## 起始已内联源码（已自动登记观测区间，无需重复 read_code_lines 相同行段）\n"
            + ("\n\n".join(inlined_blocks) if inlined_blocks else "（无内联内容，请按需使用工具读取）"),
        ]
        if reflow_findings:
            user_sections.append(
                "## S3 门禁回流修复要求（仅修正以下 UI 锚点或引用缺口，保留已有有效界面结构）\n"
                + json.dumps(
                    [f.model_dump() for f in reflow_findings], ensure_ascii=False, indent=2
                )
            )
        if previous_surfaces:
            user_sections.append(
                "## 上轮已提取的界面结构\n"
                + json.dumps(
                    [s.model_dump() for s in previous_surfaces], ensure_ascii=False, indent=2
                )
            )

        output_template = render_ui_output_template()
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": _build_ui_system_prompt(max_tool_turns, output_template)},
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
        extracted: Optional[UiSurfaceExtractionOutput] = None
        max_loop_turns = max_tool_turns + self.budget.max_format_retries + 5

        for _ in range(max_loop_turns):
            if tool_turns >= max_tool_turns and phase == "EXPLORE":
                stop_reason = "max_tool_turns_reached"
                phase = "DRAFT"
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "【直接输出模式 | max_tool_turns_reached】探索轮次已用尽，工具已关闭。\n"
                            "请严格基于上述已读取的真实源码与配置，按以下模板直接输出结案 JSON：\n"
                            f"```json\n{output_template}\n```"
                        ),
                    }
                )

            can_tools = phase == "EXPLORE"
            effort = "none" if disable_reasoning_next else None
            disable_reasoning_next = False
            stage = "POC_S1C_EXPLORE" if can_tools else "POC_S1C_DRAFT"

            with llm_call_stage(stage):
                try:
                    turn = provider.chat_turn(
                        messages,
                        tools=openai_tools if can_tools else None,
                        tool_choice="auto" if can_tools else None,
                        temperature=0.0,
                        max_tokens=16384,
                        reasoning_effort=effort,
                        response_schema=(
                            UiSurfaceExtractionOutput if (not can_tools and use_schema) else None
                        ),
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
                                "content": "[工具已关闭] 请直接输出 UiSurfaceExtractionOutput JSON。",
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
                            and self.budget.max_chars_total > 0
                            and tool_chars_read >= self.budget.max_chars_total
                            and len(out_text) > self.budget.soft_tool_output_chars
                        ):
                            out_text = (
                                out_text[: self.budget.soft_tool_output_chars]
                                + "\n... (已达字符软预算，检索输出已截断；可继续精准 read_code_lines)"
                            )
                        tool_chars_read += len(out_text)
                        chars_read += len(out_text)
                        chars_state["read"] = tool_chars_read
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
                        "content": "上一轮输出因触及长度上限被截断，请精简 note 描述并直接输出完整合法的 UiSurfaceExtractionOutput JSON。",
                    }
                )
                continue

            if isinstance(turn.parsed_dict, dict):
                parsed_out, errs = _parse_ui_output_resilient(turn.parsed_dict)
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
                            f"### [JSON Schema 校验失败 - 请修正以下字段并保留全部 ui_surfaces]\n{err_msg}\n\n"
                            f"请严格对照标准字段名与枚举取值：\n```json\n{output_template}\n```"
                        ),
                    }
                )
                continue

            if can_tools:
                phase = "DRAFT"
                draft_errors.append(
                    f"turn {total_llm_turns}: non-json text during EXPLORE, transitioning to DRAFT"
                )
                messages.append(compact_assistant_msg(turn.content))
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "探索已完成，请严格按照以下 JSON 模板输出最终结构化 JSON：\n"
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
                        "输出不是合法 JSON，请仅输出完整合法的 UiSurfaceExtractionOutput JSON：\n"
                        f"```json\n{output_template}\n```"
                    ),
                }
            )

        observed = export_observed_ranges(ledger, self.project_root, self.client_root)
        surfaces = _normalize_ui_surfaces(
            extracted.ui_surfaces if extracted is not None else [], plan
        )
        elapsed_ms = int((time.monotonic() - t0) * 1000)

        return UiSurfacePullResult(
            entry_id=plan.entry_id,
            ui_surfaces=surfaces,
            trace=ActionPullTrace(
                action_id="UI_SURFACES",
                api_endpoints=[],
                tool_turns=tool_turns,
                total_llm_turns=total_llm_turns,
                format_retries=format_retries,
                draft_errors=draft_errors,
                chars_read=chars_read,
                elapsed_ms=elapsed_ms,
                codegraph_indexed=self.graph_store.is_indexed(),
                observed_ranges=observed,
                tool_calls=tool_calls_log,
                stop_reason=stop_reason,
            ),
        )


def pull_ui_surfaces(
    fact_index: FactIndex,
    plan: BehaviorPlan,
    repo_root: Path,
    provider: IModelProvider,
    *,
    client_root: Optional[Path] = None,
    repo_index: Optional[RepoIndex] = None,
    client_index: Optional[RepoIndex] = None,
    graph_store: Optional[GraphStore] = None,
    budget: Optional[UiPullBudget] = None,
    reflow_findings: Optional[List[GateFinding]] = None,
    previous_surfaces: Optional[List[UiSurfaceAtom]] = None,
) -> UiSurfacePullResult:
    """Convenience entrypoint for S1c page-level UI structure extraction."""
    retriever = DemandDrivenUiRetriever(
        repo_root,
        client_root=client_root,
        repo_index=repo_index,
        client_index=client_index,
        graph_store=graph_store,
        budget=budget,
    )
    return retriever.pull_ui_surfaces(
        fact_index,
        plan,
        provider,
        reflow_findings=reflow_findings,
        previous_surfaces=previous_surfaces,
    )
