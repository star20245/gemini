from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Set, Tuple, Type, TypeVar

from pydantic import BaseModel, Field

from case_builder.llm.provider import IModelProvider
from case_builder.llm.schema import render_pydantic_prompt_template

from .llm_utils import run_toolless_structured_call
from .schema import (
    BehaviorUnit,
    EndpointEntry,
    EvidenceAnchor,
    FactIndex,
    PageRuleLedger,
    RuleAtom,
    RuleCategory,
    SharedContextAtom,
    UiSurfaceAtom,
)

TModel = TypeVar("TModel", bound=BaseModel)

SRS_SCHEMA_VERSION = "1.0"
TESTS_SCHEMA_VERSION = "1.0"

ScenarioEntryMode = Literal["ui_interactive", "auto_or_navigation", "logic_only"]
ChunkOpenIssueKind = Literal["fe_be_gap", "rule_conflict", "runtime_dependency"]
OpenIssueKind = Literal["unmounted_ui", "fe_be_gap", "rule_conflict", "runtime_dependency"]
TableAccessMode = Literal["read", "write", "read_write"]
SrsRenderStrategy = Literal["clean", "verified"]

_UI_KIND_LABELS: Dict[str, str] = {
    "table": "列表/表格",
    "filter_bar": "筛选栏",
    "form": "表单/弹窗",
    "toolbar": "工具栏/操作按钮",
    "tree": "树形视图",
    "detail_panel": "信息展示区",
}

_CATEGORY_LABELS: Dict[str, str] = {
    "validation": "校验",
    "permission_guard": "权限/守卫",
    "state_transition": "状态流转",
    "calculation": "口径/计算",
    "ui_interaction": "界面交互",
}

_CTX_KIND_LABELS: Dict[str, str] = {
    "state_var": "页面状态",
    "dict_enum": "字典/枚举",
    "permission": "权限口径",
    "shared_guard": "共享约束",
}

_ENTRY_MODE_LABELS: Dict[str, str] = {
    "ui_interactive": "界面交互",
    "auto_or_navigation": "自动加载/联动",
    "logic_only": "仅接口/逻辑层（未挂载UI）",
}

_OPEN_ISSUE_LABELS: Dict[str, str] = {
    "unmounted_ui": "界面未挂载入口",
    "fe_be_gap": "前后端实现差异",
    "rule_conflict": "业务口径冲突",
    "runtime_dependency": "运行期外部依赖",
}

_TABLE_ACCESS_LABELS: Dict[str, str] = {
    "read": "读",
    "write": "写",
    "read_write": "读写",
}

_LEADING_STEP_NUM_RE = re.compile(r"^\s*\d+[\.\、\)]\s*")
_TRACE_BLOCK_RE = re.compile(r"\n?<!-- trace -->\n.*?<!-- /trace -->\n?", re.DOTALL)


# --- Shared Deterministic Helpers ---


def _format_anchors(anchors: List[EvidenceAnchor]) -> str:
    if not anchors:
        return "（无锚点）"
    parts = [f"`{a.file_path}:{a.start_line}-{a.end_line}`" for a in anchors]
    return ", ".join(dict.fromkeys(parts))


def _md_cell(text: str) -> str:
    return (text or "").replace("|", r"\|").replace("\r\n", "\n").replace("\n", "<br>").strip()


def _strip_step_prefix(step: str) -> str:
    return _LEADING_STEP_NUM_RE.sub("", (step or "").strip()).strip()


def _normalize_endpoint_key(endpoint: str) -> str:
    parts = (endpoint or "").strip().split()
    if len(parts) >= 2:
        return f"{parts[0].upper()} {' '.join(parts[1:])}"
    return (endpoint or "").strip()


def _default_s4_reasoning_effort() -> Optional[str]:
    """Default S4 restructuring calls to reasoning_effort='none' unless overridden by env."""
    return None if (os.environ.get("CODEGRAPH_LLM_REASONING_EFFORT") or "").strip() else "none"


def _wrap_trace_block(inner_lines: List[str]) -> List[str]:
    """Wrap verified-only audit lines in a minimal block-level <!-- trace --> fence."""
    if not inner_lines:
        return []
    return ["<!-- trace -->", *inner_lines, "<!-- /trace -->", ""]


def strip_srs_trace_markers(markdown_text: str) -> str:
    """Deterministically strip all <!-- trace --> ... <!-- /trace --> blocks from verified SRS Markdown."""
    cleaned = _TRACE_BLOCK_RE.sub("\n\n", markdown_text or "")
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip() + "\n"


def _build_api_and_table_indices(
    ledger: PageRuleLedger,
    fact_index: Optional[FactIndex] = None,
) -> Tuple[List[ProjectedApiIndexEntry], List[ProjectedTableIndexEntry]]:
    """0-LLM deterministic construction of API & physical table indices from ledger (+ optional FactIndex)."""
    fact_ep_map: Dict[str, EndpointEntry] = {}
    if fact_index is not None:
        for ep in fact_index.endpoints:
            key = _normalize_endpoint_key(f"{ep.method} {ep.path}")
            if key and key not in fact_ep_map:
                fact_ep_map[key] = ep

    ep_order: List[str] = []
    ep_actions: Dict[str, List[str]] = defaultdict(list)
    ep_tables: Dict[str, List[str]] = defaultdict(list)
    ep_write: Dict[str, bool] = {}

    table_order: List[str] = []
    table_actions: Dict[str, List[str]] = defaultdict(list)
    table_apis: Dict[str, List[str]] = defaultdict(list)
    table_modes: Dict[str, Set[str]] = defaultdict(set)

    for b in ledger.behaviors:
        mode = "write" if b.is_write_op else "read"
        norm_eps: List[str] = []
        for raw_ep in b.api_endpoints:
            k = _normalize_endpoint_key(raw_ep)
            if not k:
                continue
            norm_eps.append(k)
            if k not in ep_order:
                ep_order.append(k)
            if b.action_id not in ep_actions[k]:
                ep_actions[k].append(b.action_id)
            ep_write[k] = ep_write.get(k, False) or b.is_write_op
            for tbl in b.affected_tables:
                t = tbl.strip()
                if t and t not in ep_tables[k]:
                    ep_tables[k].append(t)

        for tbl in b.affected_tables:
            t = tbl.strip()
            if not t:
                continue
            if t not in table_order:
                table_order.append(t)
            if b.action_id not in table_actions[t]:
                table_actions[t].append(b.action_id)
            table_modes[t].add(mode)
            for k in norm_eps:
                if k not in table_apis[t]:
                    table_apis[t].append(k)

    for k, fep in fact_ep_map.items():
        if k not in ep_order:
            ep_order.append(k)
        ep_write[k] = ep_write.get(k, False) or fep.is_write_op
        for tbl in fep.tables:
            t = tbl.strip()
            if not t:
                continue
            if t not in ep_tables[k]:
                ep_tables[k].append(t)
            if t not in table_order:
                table_order.append(t)
            if k not in table_apis[t]:
                table_apis[t].append(k)
            table_modes[t].add("write" if fep.is_write_op else "read")

    api_index: List[ProjectedApiIndexEntry] = []
    for k in ep_order:
        fep = fact_ep_map.get(k)
        backend_entry = ""
        fe_sites: List[str] = []
        if fep is not None:
            if fep.entry_file:
                end_part = (
                    f"-{fep.entry_end_line}"
                    if fep.entry_end_line and fep.entry_end_line >= fep.entry_start_line
                    else ""
                )
                sym_part = f" ({fep.entry_symbol})" if fep.entry_symbol else ""
                backend_entry = f"{fep.entry_file}:{fep.entry_start_line}{end_part}{sym_part}"
            fe_sites = list(dict.fromkeys(s.strip() for s in fep.frontend_call_sites if s.strip()))
        api_index.append(
            ProjectedApiIndexEntry(
                endpoint=k,
                is_write_op=bool(ep_write.get(k, False)),
                action_ids=list(ep_actions.get(k, [])),
                affected_tables=list(ep_tables.get(k, [])),
                backend_entry=backend_entry,
                frontend_call_sites=fe_sites,
            )
        )

    table_index: List[ProjectedTableIndexEntry] = []
    for t in table_order:
        modes = table_modes.get(t, set())
        access_mode: TableAccessMode = (
            "read_write"
            if {"read", "write"}.issubset(modes)
            else ("write" if "write" in modes else "read")
        )
        table_index.append(
            ProjectedTableIndexEntry(
                table_name=t,
                access_mode=access_mode,
                action_ids=list(table_actions.get(t, [])),
                api_endpoints=list(table_apis.get(t, [])),
            )
        )

    return api_index, table_index


# --- 0-LLM Deterministic White-Box Audit Views ---


def _render_audit_ui_surfaces(ledger: PageRuleLedger, sec_num: int) -> List[str]:
    if not ledger.ui_surfaces:
        return []
    lines: List[str] = [f"## {sec_num}. 页面界面与数据要素", ""]
    group_order: List[str] = []
    for b in ledger.behaviors:
        g = b.module_group or "默认功能块"
        if g not in group_order:
            group_order.append(g)
    by_group: Dict[str, List[UiSurfaceAtom]] = defaultdict(list)
    for s in ledger.ui_surfaces:
        g = s.module_group or "默认功能块"
        if g not in group_order:
            group_order.append(g)
        by_group[g].append(s)

    sub_idx = 1
    for g in group_order:
        surfaces = by_group.get(g)
        if not surfaces:
            continue
        lines.extend([f"### {sec_num}.{sub_idx} {g}", ""])
        sub_idx += 1
        for s in surfaces:
            kind_label = _UI_KIND_LABELS.get(s.kind, s.kind)
            act_part = (
                f" · 关联动作: {', '.join(f'`{a}`' for a in s.action_ids)}"
                if s.action_ids
                else ""
            )
            anc_part = f" · 证据: {_format_anchors(s.anchors)}" if s.anchors else ""
            lines.append(
                f"#### {s.name}（`{s.surface_id}` · {kind_label}{act_part}{anc_part}）"
            )
            lines.append("")
            if not s.items:
                lines.append("- *（该界面区域未拆分细项）*")
                lines.append("")
                continue
            lines.extend(
                [
                    "| 展示文案 | 控件类型 | 绑定字段 | 说明 | 源码锚点 |",
                    "| :--- | :--- | :--- | :--- | :--- |",
                ]
            )
            for it in s.items:
                fk = f"`{it.field_key}`" if it.field_key else "-"
                item_anc = _format_anchors(it.anchors) if it.anchors else "-"
                lines.append(
                    f"| {_md_cell(it.label)} | {_md_cell(it.widget_type or '-')} | "
                    f"{fk} | {_md_cell(it.note or '-')} | {item_anc} |"
                )
            lines.append("")
    return lines


def _render_appendix_from_indices(
    api_index: List[ProjectedApiIndexEntry],
    table_index: List[ProjectedTableIndexEntry],
    sec_num: int,
) -> List[str]:
    if not api_index and not table_index:
        return []
    lines: List[str] = [f"## {sec_num}. 附录：接口与数据实体索引", ""]
    sub_idx = 1
    if api_index:
        lines.extend([f"### {sec_num}.{sub_idx} 接口索引", ""])
        sub_idx += 1
        has_coords = any(e.backend_entry or e.frontend_call_sites for e in api_index)
        if has_coords:
            lines.extend(
                [
                    "| 接口端点 | 读写 | 关联动作 | 涉及数据表 | 后端入口坐标 | 前端调用点 |",
                    "| :--- | :---: | :--- | :--- | :--- | :--- |",
                ]
            )
        else:
            lines.extend(
                [
                    "| 接口端点 | 读写 | 关联动作 | 涉及数据表 |",
                    "| :--- | :---: | :--- | :--- |",
                ]
            )
        for e in api_index:
            rw = "写" if e.is_write_op else "读"
            acts = ", ".join(f"`{a}`" for a in e.action_ids) or "-"
            tbls = ", ".join(f"`{t}`" for t in e.affected_tables) or "-"
            if has_coords:
                be_coord = f"`{e.backend_entry}`" if e.backend_entry else "-"
                fe_sites = (
                    "<br>".join(_md_cell(s) for s in e.frontend_call_sites[:3])
                    if e.frontend_call_sites
                    else "-"
                )
                lines.append(
                    f"| `{e.endpoint}` | {rw} | {acts} | {tbls} | {_md_cell(be_coord)} | {fe_sites} |"
                )
            else:
                lines.append(f"| `{e.endpoint}` | {rw} | {acts} | {tbls} |")
        lines.append("")

    if table_index:
        lines.extend(
            [
                f"### {sec_num}.{sub_idx} 涉及数据实体/物理表",
                "",
                "| 数据实体/物理表 | 访问模式 | 关联动作 | 关联接口 |",
                "| :--- | :---: | :--- | :--- |",
            ]
        )
        for t in table_index:
            mode_str = _TABLE_ACCESS_LABELS.get(t.access_mode, t.access_mode)
            acts = ", ".join(f"`{a}`" for a in t.action_ids) or "-"
            apis = ", ".join(f"`{ep}`" for ep in t.api_endpoints) or "-"
            lines.append(f"| `{t.table_name}` | {mode_str} | {acts} | {apis} |")
        lines.append("")

    return lines


def render_srs_markdown(ledger: PageRuleLedger, *, fact_index: Optional[FactIndex] = None) -> str:
    """Deterministically project a validated PageRuleLedger into a structured white-box SRS audit view."""
    ui_items_total = sum(len(s.items) for s in ledger.ui_surfaces)
    ui_stat = (
        f" | **界面区域**: {len(ledger.ui_surfaces)}（{ui_items_total} 项）"
        if ledger.ui_surfaces
        else ""
    )
    lines: List[str] = [
        f"# {ledger.page_title} — 功能规格说明（SRS 白盒审计视图）",
        "",
        (
            f"> **Entry ID**: `{ledger.entry_id}` | **业务动作数**: {len(ledger.behaviors)} | "
            f"**规则原子数**: {len(ledger.rules)}{ui_stat}"
        ),
        "",
    ]

    sec_num = 1
    if ledger.shared_contexts:
        lines.extend(
            [
                f"## {sec_num}. 页面级共享上下文与联动说明",
                "",
                "| ID | 名称 | 类型 | 说明 | 标识/编码 | 源码锚点 |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for ctx in ledger.shared_contexts:
            lines.append(
                f"| `{ctx.context_id}` | {_md_cell(ctx.name)} | `{ctx.kind}` | {_md_cell(ctx.summary)} | "
                f"{_md_cell(ctx.code_key or '-')} | {_format_anchors(ctx.anchors)} |"
            )
        lines.append("")
        sec_num += 1

    if ledger.ui_surfaces:
        lines.extend(_render_audit_ui_surfaces(ledger, sec_num))
        sec_num += 1

    groups: Dict[str, List[BehaviorUnit]] = defaultdict(list)
    for b in ledger.behaviors:
        groups[b.module_group or "默认功能块"].append(b)

    rules_by_action: Dict[str, List[RuleAtom]] = defaultdict(list)
    for r in ledger.rules:
        for aid in r.action_ids:
            rules_by_action[aid].append(r)

    for group_name, behaviors in groups.items():
        lines.extend(
            [
                f"## {sec_num}. {group_name}",
                "",
                "### 交互动作与接口清单",
                "",
                "| 动作 ID | 动作名称 | 触发方式 | UI 文案 | 写操作 | 关联接口 | 关联表 |",
                "| :--- | :--- | :--- | :--- | :---: | :--- | :--- |",
            ]
        )
        for b in behaviors:
            apis = ", ".join(f"`{ep}`" for ep in b.api_endpoints) or "-"
            tables = ", ".join(f"`{t}`" for t in b.affected_tables) or "-"
            lines.append(
                f"| `{b.action_id}` | {_md_cell(b.name)} | `{b.trigger_type}` | {_md_cell(b.ui_label or '-')} | "
                f"{'是' if b.is_write_op else '否'} | {apis} | {tables} |"
            )
        lines.append("")

        for b in behaviors:
            if b.inputs or b.outputs:
                lines.append(f"**{b.name}（`{b.action_id}`）要素**：")
                if b.inputs:
                    lines.append(f"- 输入要素：{'; '.join(b.inputs)}")
                if b.outputs:
                    lines.append(f"- 输出/反馈：{'; '.join(b.outputs)}")
                if b.shared_context_refs:
                    lines.append(
                        f"- 依赖共享上下文：{', '.join(f'`{c}`' for c in b.shared_context_refs)}"
                    )
                lines.append("")

        lines.append("### 业务规则")
        lines.append("")
        seen_in_group: Set[str] = set()
        group_rules: List[RuleAtom] = []
        for b in behaviors:
            for r in rules_by_action.get(b.action_id, []):
                if r.rule_id not in seen_in_group:
                    seen_in_group.add(r.rule_id)
                    group_rules.append(r)

        if not group_rules:
            lines.append("- *（该功能块暂无挂载规则）*")
        else:
            for r in group_rules:
                shared_tag = " [跨动作共享]" if len(r.action_ids) >= 2 else ""
                branch_tag = "[异常/拦截]" if r.is_negative_branch else "[主流程/口径]"
                lines.append(
                    f"- **`{r.rule_id}`** {branch_tag}{shared_tag}（`{r.category}` · 动作: "
                    f"{', '.join(f'`{a}`' for a in r.action_ids)}）："
                    f"当{r.condition}，{r.constraint_or_logic}，{r.outcome}。"
                    f"（证据：{_format_anchors(r.anchors)}）"
                )
        lines.append("")
        sec_num += 1

    api_index, table_index = _build_api_and_table_indices(ledger, fact_index=fact_index)
    lines.extend(_render_appendix_from_indices(api_index, table_index, sec_num))

    return "\n".join(lines).rstrip() + "\n"


def compute_test_target_bounds(ledger: PageRuleLedger) -> Tuple[int, int]:
    """Compute a disciplined [min, max] test case target window from ledger structure."""
    action_floor = max(1, len(ledger.behaviors))
    neg_rules = [r for r in ledger.rules if r.is_negative_branch]
    low = max(4, min(action_floor + max(1, len(neg_rules) // 2), 20))
    high = max(low + 2, min(action_floor + len(neg_rules), 28))
    return low, high


def build_test_scenarios(ledger: PageRuleLedger) -> List[Dict[str, Any]]:
    """Build deduplicated, action-complete, rule-packed test scenarios from a ledger (0-LLM)."""
    scenarios: List[Dict[str, Any]] = []
    behavior_map = {b.action_id: b for b in ledger.behaviors}
    rules_by_action: Dict[str, List[RuleAtom]] = defaultdict(list)
    for r in ledger.rules:
        for aid in r.action_ids:
            rules_by_action[aid].append(r)

    case_idx = 1

    for b in ledger.behaviors:
        pos_rules = [r for r in rules_by_action.get(b.action_id, []) if not r.is_negative_branch]
        rule_ids = [r.rule_id for r in pos_rules]
        expected_points = [
            f"[{r.rule_id}] {r.constraint_or_logic} -> {r.outcome}" for r in pos_rules
        ]
        if not expected_points:
            expected_points = [
                f"操作「{b.ui_label or b.name}」执行成功，界面反馈与数据状态一致。"
            ]
        scenarios.append(
            {
                "case_id": f"TC_{case_idx:03d}",
                "type": "正向主流程",
                "action_id": b.action_id,
                "action_name": b.name,
                "ui_label": b.ui_label or b.name,
                "rule_ids": rule_ids,
                "precondition": (
                    f"已进入「{ledger.page_title}」页面，前置共享条件就绪"
                    + (
                        f"（关联上下文: {', '.join(b.shared_context_refs)}）"
                        if b.shared_context_refs
                        else ""
                    )
                ),
                "steps": (
                    f"触发「{b.ui_label or b.name}」（{b.trigger_type}）"
                    + (f"，输入/选择：{'; '.join(b.inputs)}" if b.inputs else "")
                ),
                "expected": "；".join(expected_points),
            }
        )
        case_idx += 1

    seen_neg_rules: Set[str] = set()
    for r in ledger.rules:
        if not r.is_negative_branch or r.rule_id in seen_neg_rules:
            continue
        seen_neg_rules.add(r.rule_id)
        primary_aid = r.action_ids[0] if r.action_ids else ""
        b = behavior_map.get(primary_aid)
        action_name = b.name if b else primary_aid
        ui_label = (b.ui_label or b.name) if b else primary_aid
        scenarios.append(
            {
                "case_id": f"TC_{case_idx:03d}",
                "type": f"异常/拦截（{r.category}）",
                "action_id": primary_aid,
                "action_name": action_name,
                "ui_label": ui_label,
                "rule_ids": [r.rule_id],
                "precondition": r.condition,
                "steps": f"在满足上述条件时触发「{ui_label}」",
                "expected": f"{r.constraint_or_logic}；{r.outcome}",
            }
        )
        case_idx += 1

    return scenarios


def render_tests_markdown(ledger: PageRuleLedger) -> str:
    """Project a validated PageRuleLedger into a 0-LLM white-box audit test suite Markdown."""
    scenarios = build_test_scenarios(ledger)
    low, high = compute_test_target_bounds(ledger)

    covered_actions = {s["action_id"] for s in scenarios if s["action_id"]}
    covered_rules = {rid for s in scenarios for rid in s["rule_ids"]}
    action_cov = len(covered_actions) / max(len(ledger.behaviors), 1) * 100
    rule_cov = len(covered_rules) / max(len(ledger.rules), 1) * 100

    lines: List[str] = [
        f"# {ledger.page_title} — 端到端测试用例（Test 视图）",
        "",
        (
            f"> **Entry ID**: `{ledger.entry_id}` | **生成用例数**: {len(scenarios)} "
            f"（建议精炼区间: {low}~{high}） | **动作覆盖率**: {action_cov:.1f}% | "
            f"**规则覆盖率**: {rule_cov:.1f}%"
        ),
        "",
        "| 用例 ID | 类型 | 触发动作 | 关联规则 | 前置条件 | 操作步骤 | 预期结果 |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]

    for s in scenarios:
        rids = ", ".join(f"`{r}`" for r in s["rule_ids"]) or "-"
        lines.append(
            f"| `{s['case_id']}` | {_md_cell(s['type'])} | {_md_cell(s['ui_label'])} (`{s['action_id']}`) | "
            f"{rids} | {_md_cell(s['precondition'])} | {_md_cell(s['steps'])} | {_md_cell(s['expected'])} |"
        )

    lines.append("")
    return "\n".join(lines)


# --- S4 Canonical Self-Contained Output Contract Models ---


class ProjectedSharedContext(BaseModel):
    context_id: str
    name: str
    kind: Literal["state_var", "dict_enum", "permission", "shared_guard"]
    summary: str
    code_key: Optional[str] = None
    source_ctx_ids: List[str] = Field(default_factory=list)


class ProjectedRolePermission(BaseModel):
    """Page-level actor / permission boundary summarized from verified permission rules & contexts."""

    role_or_permission: str
    data_scope: str = ""
    allowed_actions: List[str] = Field(default_factory=list)
    guard_summary: str = ""
    source_ctx_ids: List[str] = Field(default_factory=list)
    source_rule_ids: List[str] = Field(default_factory=list)


class ProjectedStateLifecycle(BaseModel):
    """Core business entity/process state enum & transition overview."""

    subject: str
    states: List[str] = Field(default_factory=list)
    transitions: str
    source_ctx_ids: List[str] = Field(default_factory=list)
    source_rule_ids: List[str] = Field(default_factory=list)


class ProjectedChunkOpenIssue(BaseModel):
    """LLM-emitted chunk open issue (unmounted_ui is derived deterministically from logic_only behaviors)."""

    kind: ChunkOpenIssueKind
    title: str
    detail: str
    action_ids: List[str] = Field(default_factory=list)
    source_rule_ids: List[str] = Field(default_factory=list)


class ProjectedOpenIssue(BaseModel):
    """Verified implementation gap or review risk surfaced for product sign-off."""

    kind: OpenIssueKind
    title: str
    detail: str
    action_ids: List[str] = Field(default_factory=list)
    source_rule_ids: List[str] = Field(default_factory=list)


class ProjectedApiIndexEntry(BaseModel):
    """0-LLM bound API endpoint catalog entry."""

    endpoint: str
    is_write_op: bool
    action_ids: List[str] = Field(default_factory=list)
    affected_tables: List[str] = Field(default_factory=list)
    backend_entry: str = ""
    frontend_call_sites: List[str] = Field(default_factory=list)


class ProjectedTableIndexEntry(BaseModel):
    """0-LLM bound physical table access summary."""

    table_name: str
    access_mode: TableAccessMode
    action_ids: List[str] = Field(default_factory=list)
    api_endpoints: List[str] = Field(default_factory=list)


class ProjectedChunkBusinessRule(BaseModel):
    """LLM-emitted chunk rule schema (without anchors; anchors are 0-LLM bound during assembly)."""

    spec_id: str
    title: str
    category: RuleCategory
    is_negative_branch: bool
    action_ids: List[str] = Field(default_factory=list)
    description: str
    source_rule_ids: List[str] = Field(default_factory=list)


class ProjectedBusinessRule(ProjectedChunkBusinessRule):
    """Assembled SRS rule carrying 0-LLM resolved source evidence anchors."""

    anchors: List[EvidenceAnchor] = Field(default_factory=list)


class ProjectedChunkScenario(BaseModel):
    """LLM-emitted chunk business scenario (entry_mode/API/table metadata are 0-LLM bound during assembly)."""

    scenario_id: str
    module_group: str
    title: str
    action_ids: List[str] = Field(default_factory=list)
    trigger_and_precondition: str
    main_flow: List[str] = Field(default_factory=list)
    rules: List[ProjectedChunkBusinessRule] = Field(default_factory=list)


class ProjectedBusinessScenario(ProjectedChunkScenario):
    """Assembled self-contained business scenario with 0-LLM bound entry_mode, anchors, APIs, and tables."""

    entry_mode: ScenarioEntryMode = "ui_interactive"
    rules: List[ProjectedBusinessRule] = Field(default_factory=list)
    api_endpoints: List[str] = Field(default_factory=list)
    affected_tables: List[str] = Field(default_factory=list)


class ProjectedSrsDocument(BaseModel):
    """Self-contained single-file Output Contract (07_srs_projected.json) for As-Is SRS consumers."""

    schema_version: str = SRS_SCHEMA_VERSION
    entry_id: str = ""
    page_title: str = ""
    provenance_metrics: Dict[str, float] = Field(default_factory=dict)
    page_summary: str
    page_layout_and_navigation: str = ""
    role_permissions: List[ProjectedRolePermission] = Field(default_factory=list)
    state_lifecycles: List[ProjectedStateLifecycle] = Field(default_factory=list)
    shared_contexts: List[ProjectedSharedContext] = Field(default_factory=list)
    common_error_handling: str = ""
    folded_boilerplate_rule_ids: List[str] = Field(default_factory=list)
    ui_surfaces: List[UiSurfaceAtom] = Field(default_factory=list)
    scenarios: List[ProjectedBusinessScenario] = Field(default_factory=list)
    open_issues: List[ProjectedOpenIssue] = Field(default_factory=list)
    api_index: List[ProjectedApiIndexEntry] = Field(default_factory=list)
    table_index: List[ProjectedTableIndexEntry] = Field(default_factory=list)


class ProjectedTestCase(BaseModel):
    case_id: str
    module_group: str
    title: str
    case_type: Literal["positive", "negative", "boundary", "state_or_concurrency"]
    priority: Literal["P0", "P1", "P2"] = "P1"
    action_ids: List[str] = Field(default_factory=list)
    precondition: str
    steps: List[str] = Field(default_factory=list)
    expected_results: List[str] = Field(default_factory=list)
    source_rule_ids: List[str] = Field(default_factory=list)


class ProjectedTestSuite(BaseModel):
    """Self-contained Output Contract (08_tests_projected.json) for QA black-box test consumers."""

    schema_version: str = TESTS_SCHEMA_VERSION
    entry_id: str = ""
    page_title: str = ""
    design_notes: str = ""
    excluded_non_testable_rule_ids: List[str] = Field(default_factory=list)
    cases: List[ProjectedTestCase] = Field(default_factory=list)


# Internal bounded Map-Reduce chunk schemas
class ProjectedPageHeader(BaseModel):
    page_summary: str
    page_layout_and_navigation: str = ""
    role_permissions: List[ProjectedRolePermission] = Field(default_factory=list)
    state_lifecycles: List[ProjectedStateLifecycle] = Field(default_factory=list)
    shared_contexts: List[ProjectedSharedContext] = Field(default_factory=list)
    common_error_handling: str = ""


class ProjectedModuleSrsChunk(BaseModel):
    folded_boilerplate_rule_ids: List[str] = Field(default_factory=list)
    scenarios: List[ProjectedChunkScenario] = Field(default_factory=list)
    open_issues: List[ProjectedChunkOpenIssue] = Field(default_factory=list)


class ProjectedModuleTestsChunk(BaseModel):
    design_notes: str = ""
    excluded_non_testable_rule_ids: List[str] = Field(default_factory=list)
    cases: List[ProjectedTestCase] = Field(default_factory=list)


@dataclass
class S4ModuleChunk:
    chunk_id: str
    module_group: str
    behaviors: List[BehaviorUnit]
    rules: List[RuleAtom]


class S4ProjectionReport(BaseModel):
    passed: bool
    fabricated_srs_rule_ids: List[str] = Field(default_factory=list)
    fabricated_test_rule_ids: List[str] = Field(default_factory=list)
    fabricated_action_ids: List[str] = Field(default_factory=list)
    fabricated_ctx_ids: List[str] = Field(default_factory=list)
    uncovered_srs_rule_ids: List[str] = Field(default_factory=list)
    uncovered_srs_action_ids: List[str] = Field(default_factory=list)
    uncovered_test_rule_ids: List[str] = Field(default_factory=list)
    uncovered_test_action_ids: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    metrics: Dict[str, float] = Field(default_factory=dict)


class S4ProjectionBundle(BaseModel):
    srs: ProjectedSrsDocument
    tests: ProjectedTestSuite
    report: S4ProjectionReport
    srs_markdown: str
    srs_verified_markdown: str
    tests_markdown: str


_HEADER_TEMPLATE_EXAMPLES: Dict[str, Any] = {
    "page_summary": "2~3 句面向产品与业务概括页面核心定位与主要能力",
    "page_layout_and_navigation": "概括页面主结构、子视图、弹窗及外部页面跳转关系（无代码类名）",
    "role_permissions[].role_or_permission": "管理员 / 普通授权用户（或具体权限项）",
    "role_permissions[].data_scope": "全量可见 / 仅本人已授权范围",
    "role_permissions[].allowed_actions": ["列表查询", "新增/修改"],
    "role_permissions[].guard_summary": "未登录或无权限时的拦截口径与精确提示文案",
    "role_permissions[].source_ctx_ids": ["CTX_01"],
    "role_permissions[].source_rule_ids": ["BR_001"],
    "state_lifecycles[].subject": "核心业务状态对象（如：单据处理状态 / 截标状态）",
    "state_lifecycles[].states": ["待处理", "处理中", "已完成", "失败"],
    "state_lifecycles[].transitions": "核心状态触发动作、流转路径及对界面控件/数据展示的联动影响",
    "state_lifecycles[].source_ctx_ids": ["CTX_02"],
    "state_lifecycles[].source_rule_ids": ["BR_002"],
    "shared_contexts[].context_id": "CTX_01",
    "shared_contexts[].name": "共享业务口径名称",
    "shared_contexts[].summary": "面向业务的跨动作共享口径说明（剔除纯技术辅助变量）",
    "shared_contexts[].code_key": None,
    "shared_contexts[].source_ctx_ids": ["CTX_01"],
    "common_error_handling": "页面级通用异常提示、空态处理与写操作事务回滚口径",
}

_MODULE_SRS_TEMPLATE_EXAMPLES: Dict[str, Any] = {
    "folded_boilerplate_rule_ids": ["BR_004"],
    "scenarios[].scenario_id": "SC_01",
    "scenarios[].module_group": "模块分组名称",
    "scenarios[].title": "高内聚业务场景名称（如：列表查询与条件筛选）",
    "scenarios[].action_ids": ["ACT_01"],
    "scenarios[].trigger_and_precondition": "用户触发入口、前置状态及权限前提（若 trigger_type 为 logic_only 则如实说明仅接口/逻辑层存在、界面未挂载）",
    "scenarios[].main_flow": [
        "1. 用户在界面触发操作并填写或选择条件",
        "2. 系统校验前置条件与输入并执行业务处理",
        "3. 系统更新状态并在界面展示反馈结果",
    ],
    "scenarios[].rules[].spec_id": "SPEC_01",
    "scenarios[].rules[].title": "简短业务规则标题",
    "scenarios[].rules[].is_negative_branch": False,
    "scenarios[].rules[].action_ids": ["ACT_01"],
    "scenarios[].rules[].description": "面向产品/测试的清晰业务规则（采用真实界面文案，保留精确提示语与口径，不含代码符号）",
    "scenarios[].rules[].source_rule_ids": ["BR_001"],
    "open_issues[].kind": "fe_be_gap",
    "open_issues[].title": "简短待确认问题标题（无问题时 open_issues 留空列表 []）",
    "open_issues[].detail": "客观说明现存前后端实现差异、口径冲突或运行期外部依赖",
    "open_issues[].action_ids": ["ACT_02"],
    "open_issues[].source_rule_ids": ["BR_005"],
}

_MODULE_TESTS_TEMPLATE_EXAMPLES: Dict[str, Any] = {
    "design_notes": "1 句简述正向拆分与异常收敛策略（勿逐条列举 BR 编号，禁写“本块”）",
    "excluded_non_testable_rule_ids": ["BR_004"],
    "cases[].case_id": "TC_01",
    "cases[].module_group": "模块分组名称",
    "cases[].title": "场景标题（动作名称-具体业务分支或校验场景）",
    "cases[].action_ids": ["ACT_01"],
    "cases[].precondition": "具体可构造的黑盒前置数据与页面状态",
    "cases[].steps": ["1. 具体界面交互步骤", "2. 填写表单并提交"],
    "cases[].expected_results": ["界面提示与列表/状态可见变化", "数据一致性与下游联动结果"],
    "cases[].source_rule_ids": ["BR_001", "BR_002"],
}


def export_contract_schemas(out_dir: Path) -> Dict[str, Path]:
    """Export canonical JSON Schema contract files directly from Pydantic source-of-truth models."""
    out_dir.mkdir(parents=True, exist_ok=True)
    contracts: Dict[str, Tuple[str, Type[BaseModel]]] = {
        "fact_index": ("fact_index.schema.json", FactIndex),
        "srs_output": ("srs_output.schema.json", ProjectedSrsDocument),
        "tests_output": ("tests_output.schema.json", ProjectedTestSuite),
    }
    written: Dict[str, Path] = {}
    for key, (filename, model_cls) in contracts.items():
        target = out_dir / filename
        schema_doc = model_cls.model_json_schema()
        target.write_text(
            json.dumps(schema_doc, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        written[key] = target
    return written


def _order_oversized_group_behaviors(
    behaviors: List[BehaviorUnit],
    ui_surfaces: List[UiSurfaceAtom],
) -> List[BehaviorUnit]:
    """Stably group read/init/nav behaviors ahead of writes, while co-locating write-modal
    auto_load helpers next to the write action that shares their UiSurfaceAtom."""
    by_id = {b.action_id: b for b in behaviors}
    query_ids = {b.action_id for b in behaviors if b.trigger_type == "query_filter"}
    write_ids = {b.action_id for b in behaviors if b.is_write_op}

    bound_host: Dict[str, str] = {}
    for b in behaviors:
        if b.trigger_type != "auto_load" or b.is_write_op:
            continue
        shared_surfaces = [s for s in ui_surfaces if b.action_id in s.action_ids]
        if not shared_surfaces:
            continue
        co_actions = {aid for s in shared_surfaces for aid in s.action_ids if aid in by_id}
        if co_actions & query_ids:
            continue
        host_writes = [aid for aid in by_id if aid in (co_actions & write_ids)]
        if host_writes:
            bound_host[b.action_id] = host_writes[0]

    unattached = [b for b in behaviors if b.action_id not in bound_host]
    sorted_base = sorted(
        unattached,
        key=lambda b: (
            b.is_write_op,
            b.trigger_type not in ("auto_load", "query_filter", "ui_event"),
        ),
    )

    helpers_by_host: Dict[str, List[BehaviorUnit]] = defaultdict(list)
    for b in behaviors:
        if b.action_id in bound_host:
            helpers_by_host[bound_host[b.action_id]].append(b)

    ordered: List[BehaviorUnit] = []
    for b in sorted_base:
        ordered.append(b)
        if b.action_id in helpers_by_host:
            ordered.extend(helpers_by_host[b.action_id])
    return ordered


def plan_s4_module_chunks(
    ledger: PageRuleLedger,
    *,
    max_rules_per_chunk: int = 35,
) -> List[S4ModuleChunk]:
    """Deterministically partition behaviors and rules by module_group into bounded chunks
    so S4 never overflows model output token caps regardless of page size."""
    cap = max(5, int(max_rules_per_chunk))
    behavior_by_id = {b.action_id: b for b in ledger.behaviors}

    rules_by_primary_action: Dict[str, List[RuleAtom]] = defaultdict(list)
    orphan_rules: List[RuleAtom] = []
    for r in ledger.rules:
        primary_aid = next((aid for aid in r.action_ids if aid in behavior_by_id), None)
        if primary_aid is not None:
            rules_by_primary_action[primary_aid].append(r)
        else:
            orphan_rules.append(r)

    groups: Dict[str, List[BehaviorUnit]] = defaultdict(list)
    for b in ledger.behaviors:
        groups[b.module_group or "默认功能块"].append(b)

    chunks: List[S4ModuleChunk] = []
    for mod_name, behaviors in groups.items():
        total_group_rules = sum(
            len(rules_by_primary_action.get(b.action_id, [])) for b in behaviors
        )
        ordered_behaviors = (
            _order_oversized_group_behaviors(behaviors, ledger.ui_surfaces)
            if len(behaviors) > 1 and total_group_rules > cap
            else list(behaviors)
        )

        cur_behaviors: List[BehaviorUnit] = []
        cur_rules: List[RuleAtom] = []
        part_idx = 1

        for b in ordered_behaviors:
            b_rules = rules_by_primary_action.get(b.action_id, [])
            if len(b_rules) > cap:
                if cur_behaviors:
                    chunks.append(
                        S4ModuleChunk(
                            chunk_id=f"{mod_name}#{part_idx}",
                            module_group=mod_name,
                            behaviors=cur_behaviors,
                            rules=cur_rules,
                        )
                    )
                    part_idx += 1
                    cur_behaviors = []
                    cur_rules = []
                for off in range(0, len(b_rules), cap):
                    chunks.append(
                        S4ModuleChunk(
                            chunk_id=f"{mod_name}#{part_idx}",
                            module_group=mod_name,
                            behaviors=[b],
                            rules=list(b_rules[off : off + cap]),
                        )
                    )
                    part_idx += 1
                continue
            if cur_behaviors and len(cur_rules) + len(b_rules) > cap:
                chunks.append(
                    S4ModuleChunk(
                        chunk_id=f"{mod_name}#{part_idx}",
                        module_group=mod_name,
                        behaviors=cur_behaviors,
                        rules=cur_rules,
                    )
                )
                part_idx += 1
                cur_behaviors = []
                cur_rules = []
            cur_behaviors.append(b)
            cur_rules.extend(b_rules)

        if cur_behaviors:
            chunks.append(
                S4ModuleChunk(
                    chunk_id=f"{mod_name}#{part_idx}",
                    module_group=mod_name,
                    behaviors=cur_behaviors,
                    rules=cur_rules,
                )
            )

    if orphan_rules:
        if chunks:
            chunks[-1].rules.extend(orphan_rules)
        else:
            chunks.append(
                S4ModuleChunk(
                    chunk_id="默认功能块#1",
                    module_group="默认功能块",
                    behaviors=[],
                    rules=orphan_rules,
                )
            )
    return chunks


_SHARED_CONTAINER_SURFACE_KINDS = frozenset({"table", "tree", "detail_panel"})


def build_ui_glossary(
    ledger: PageRuleLedger,
    chunk: S4ModuleChunk,
) -> List[Dict[str, Any]]:
    """Build a compact, anchor-stripped read-only UI terminology glossary for one S4 chunk.

    Interactive surfaces (toolbar/form/filter_bar) with explicit action_ids are scoped
    strictly to chunks that own at least one of those actions so split multi-chunk modules
    do not receive another chunk's modals/toolbars; unbound surfaces and shared display
    containers (table/tree/detail_panel) remain available across the same module_group.
    """
    if not ledger.ui_surfaces:
        return []
    chunk_action_ids = {b.action_id for b in chunk.behaviors}
    matched: List[UiSurfaceAtom] = []
    for s in ledger.ui_surfaces:
        if chunk_action_ids & set(s.action_ids):
            matched.append(s)
        elif s.module_group == chunk.module_group and (
            not s.action_ids or s.kind in _SHARED_CONTAINER_SURFACE_KINDS
        ):
            matched.append(s)
    selected = (
        matched
        or [s for s in ledger.ui_surfaces if s.module_group == chunk.module_group]
        or list(ledger.ui_surfaces)
    )
    glossary: List[Dict[str, Any]] = []
    for s in selected:
        items_compact: List[str] = []
        for it in s.items:
            meta: List[str] = []
            if it.widget_type:
                meta.append(it.widget_type)
            if it.field_key:
                meta.append(it.field_key)
            items_compact.append(
                f"{it.label}（{' / '.join(meta)}）" if meta else it.label
            )
        glossary.append(
            {
                "surface_id": s.surface_id,
                "kind": s.kind,
                "name": s.name,
                "action_ids": list(s.action_ids),
                "items": items_compact,
            }
        )
    return glossary


def _compact_header_rule_digest(
    rules: List[RuleAtom],
    *,
    category: RuleCategory,
    limit: int = 40,
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen_sig: Set[Tuple[str, str]] = set()
    for r in rules:
        if r.category != category:
            continue
        primary_act = r.action_ids[0] if r.action_ids else ""
        sig = (primary_act, r.condition.strip()[:36])
        if sig in seen_sig:
            continue
        seen_sig.add(sig)
        out.append(
            {
                "rule_id": r.rule_id,
                "action_ids": r.action_ids,
                "condition": r.condition[:90],
                "logic": r.constraint_or_logic[:90],
                "outcome": r.outcome[:90],
            }
        )
        if len(out) >= limit:
            break
    return out


def build_s4_header_prompts(ledger: PageRuleLedger) -> Tuple[str, str]:
    """Step 4a: Build enriched single-call prompt for page overview, layout, permissions,
    state lifecycles, and business-only shared contexts."""
    template = render_pydantic_prompt_template(
        ProjectedPageHeader,
        field_examples=_HEADER_TEMPLATE_EXAMPLES,
        indent=2,
    )
    ui_outlines = [
        {
            "surface_id": s.surface_id,
            "module_group": s.module_group,
            "kind": s.kind,
            "name": s.name,
            "action_ids": list(s.action_ids),
            "item_labels": [it.label for it in s.items[:16]],
        }
        for s in ledger.ui_surfaces
    ]
    perm_digest = _compact_header_rule_digest(ledger.rules, category="permission_guard", limit=30)
    state_digest = _compact_header_rule_digest(ledger.rules, category="state_transition", limit=45)

    payload: Dict[str, Any] = {
        "entry_id": ledger.entry_id,
        "page_title": ledger.page_title,
        "shared_contexts": [
            {
                "context_id": c.context_id,
                "name": c.name,
                "kind": c.kind,
                "summary": c.summary,
                **({"code_key": c.code_key} if c.code_key else {}),
            }
            for c in ledger.shared_contexts
        ],
        "behaviors": [
            {
                "action_id": b.action_id,
                "module_group": b.module_group,
                "name": b.name,
                "trigger_type": b.trigger_type,
                "ui_label": b.ui_label,
                "is_write_op": b.is_write_op,
            }
            for b in ledger.behaviors
        ],
        **({"ui_surface_outlines": ui_outlines} if ui_outlines else {}),
        **({"permission_rules": perm_digest} if perm_digest else {}),
        **({"state_rules": state_digest} if state_digest else {}),
    }
    sys_p = (
        "你是资深产品架构师，负责【阶段 S4-Header：页面全局需求结构提纯】。\n"
        "输入来自已通过代码证据验真的事实摘要。**严禁编造输入中不存在的业务事实、上下文编号（CTX_xx）或规则编号（BR_xxx）**；"
        "**面向产品评审写作**：全部使用中文业务术语描述页面结构、角色、状态对象与枚举，严禁直抄英文变量名、内部字段名、HTTP 动词、内部枚举代码、类/方法名、DTO 包装类名或“规则账本/分块”等工具元语言。\n\n"
        "任务：\n"
        "1. `page_summary`：用 2~3 句面向产品与业务概括页面核心职责。\n"
        "2. `page_layout_and_navigation`：严格以 `ui_surface_outlines`（及其 `item_labels`）为界面真源，用 2~5 句清晰描述页面真实存在的区域划分、按钮、子视图/弹窗层次与外部跳转；`behaviors` 中标为 `trigger_type=\"logic_only\"` 的动作未挂载界面入口，**严禁**将其写成页面布局或表格行内按钮。\n"
        "3. `role_permissions`：汇总全页涉及的角色、权限项、数据可见范围及访问拦截口径；若页面无显式角色/权限控制则输出 `[]`。每条仅引用输入中真实存在的 `source_ctx_ids` / `source_rule_ids`。\n"
        "4. `state_lifecycles`：提炼全页最核心的 1~5 个业务状态对象（如处理状态、审核/推送状态、截标状态等），用中文业务名称写明状态枚举与核心流转/界面联动口径（不夹带英文变量名或 HTTP 动词）；无明显状态机时输出 `[]`。每条仅引用输入中真实存在的 `source_ctx_ids` / `source_rule_ids`。\n"
        "5. `shared_contexts`：对输入 `shared_contexts` 严格去重瘦身——仅保留产品/测试真正需要理解的**跨动作业务口径与字典枚举**（通常 ≤ 8 条），剔除纯前端工具监听器、队列生产者类名、视图模型名、内部主键拼接细节等研发实现变量；语义重复的合并并在 `source_ctx_ids` 列出全部来源 ID。\n"
        "6. `common_error_handling`：概括页面级统一异常提示与写操作事务回滚约定。\n"
        "7. 仅输出合法的 ProjectedPageHeader JSON，严格遵守以下字段名与枚举取值：\n"
        f"```json\n{template}\n```"
    )
    usr_p = f"```json\n{json.dumps(payload, ensure_ascii=False, indent=2)}\n```"
    return sys_p, usr_p


def _build_chunk_payload(
    ledger: PageRuleLedger,
    chunk: S4ModuleChunk,
    shared_contexts: List[ProjectedSharedContext],
) -> Dict[str, Any]:
    ui_glossary = build_ui_glossary(ledger, chunk)
    return {
        "page_title": ledger.page_title,
        "module_group": chunk.module_group,
        "page_shared_contexts": [
            {"context_id": c.context_id, "name": c.name, "summary": c.summary}
            for c in shared_contexts
        ],
        **({"ui_glossary": ui_glossary} if ui_glossary else {}),
        "behaviors": [
            {
                "action_id": b.action_id,
                "name": b.name,
                "trigger_type": b.trigger_type,
                "ui_label": b.ui_label,
                "is_write_op": b.is_write_op,
                "inputs": b.inputs,
                "outputs": b.outputs,
                "api_endpoints": b.api_endpoints,
                "shared_context_refs": b.shared_context_refs,
            }
            for b in chunk.behaviors
        ],
        "rules": [
            {
                "rule_id": r.rule_id,
                "action_ids": r.action_ids,
                "category": r.category,
                "is_negative_branch": r.is_negative_branch,
                "condition": r.condition,
                "constraint_or_logic": r.constraint_or_logic,
                "outcome": r.outcome,
            }
            for r in chunk.rules
        ],
    }


def build_s4_module_srs_prompts(
    ledger: PageRuleLedger,
    chunk: S4ModuleChunk,
    shared_contexts: List[ProjectedSharedContext],
) -> Tuple[str, str]:
    """Step 4b: Build bounded prompt for one module chunk's As-Is scenario SRS projection."""
    template = render_pydantic_prompt_template(
        ProjectedModuleSrsChunk,
        field_examples=_MODULE_SRS_TEMPLATE_EXAMPLES,
        indent=2,
    )
    payload = _build_chunk_payload(ledger, chunk, shared_contexts)
    sys_p = (
        "你是资深产品架构师，负责【阶段 S4-SRS：单模块现状需求规格（As-Is SRS）的无工具投射】。\n"
        "输入是已通过代码证据验真的动作与规则子集（若存在 `ui_glossary`，则为经源码实证的只读界面文案参考）。"
        "**严禁编造输入中不存在的业务事实、界面控件、规则编号（BR_xxx）或动作编号（ACT_xx）**。\n\n"
        "重组与提纯要求：\n"
        "1. **高内聚业务场景归组**：将动作按真实用户业务闭环组织为 1~N 个清晰 `scenarios`。"
        "初始化加载（`auto_load`）、下拉选项加载、视图打开或返回导航（`ui_event`）等辅助动作应并入其服务的宿主业务场景"
        "（在宿主 `scenario.action_ids` 共同列出），避免碎片化拆分；独立核心操作以及 `trigger_type=\"logic_only\"`（未挂载界面）的独立能力各自保持清晰场景（勿把 `logic_only` 强行伪装成有界面按钮）。\n"
        "2. **对齐真实界面文案，禁用代码黑话与工具元语言**：\n"
        "   - 若输入含 `ui_glossary`，优先使用其中的真实列头、表单项与按钮文案（去掉按钮文案中多余的排版空格），替代代码字段名与底层实现术语；若动作 `trigger_type=\"logic_only\"`（`ui_label` 为空），在 `trigger_and_precondition` 如实写明“仅逻辑/接口层实现，当前界面未挂载入口”；\n"
        "   - **严禁在任何描述文本中出现**“本块 / 分块 / 规则账本 / 界面词表 / ui_glossary”以及底层 DTO 包装类名等技术元语言，通篇写成可直接给产品评审阅读的自然业务规格。\n"
        "3. **主流程骨架与规则严格分工**：`main_flow` 写 3~5 步精炼用户交互与系统处理主线（禁止把下方规则正文复制进 `main_flow`）；"
        "`rules` 承载真实业务口径、校验、权限拦截、状态流转、计算口径与精确提示文案（逻辑互补或跨动作重复的规则可适度合并并在 `source_rule_ids` 全部列出）。\n"
        "4. **严格限定折叠纯技术管道规则**：仅通用入口异常捕获兜底、纯审计日志注解、纯响应 DTO 包装（如分页壳封装/空列表返回结构）、"
        "`count==0` 查询短路优化、缓冲流关闭等无业务感知的纯工程管道规则，可登记到 `folded_boilerplate_rule_ids`；"
        "**严禁折叠权限守卫（`permission_guard`）、写操作独立事务回滚策略以及独立业务接口能力（如批量删除）**。\n"
        "5. **仅在规则确有实证时登记 `open_issues`**（无问题时输出空列表 `[]`；未挂载界面入口由系统自动汇总，无需在此输出）：\n"
        "   - `fe_be_gap`：前端与后端筛选参数/校验口径存在明确实证不一致（如前端未传某筛选条件但后端支持）；\n"
        "   - `rule_conflict`：同一业务概念在不同动作规则中存在明确实证的口径冲突；\n"
        "   - `runtime_dependency`：明确依赖外部字典中心、异步队列消费端或后台定时任务等单页代码外行为。\n"
        "6. **分类契约与全量溯源**：`category` 与 `is_negative_branch` 严格沿用输入规则枚举与布尔定义。"
        "本输入中的每一个 `ACT_xx` 必须至少归属到 1 个 `scenarios[].action_ids`；"
        "每一条 `BR_xxx` 必须要么出现在某条 `scenarios[].rules[].source_rule_ids` 中，要么登记在 `folded_boilerplate_rule_ids` 中，确保零遗漏、零编造。\n"
        "7. 仅输出合法的 ProjectedModuleSrsChunk JSON，严格遵守以下字段名与枚举取值：\n"
        f"```json\n{template}\n```"
    )
    usr_p = (
        f"## 模块 `{chunk.module_group}` 动作与规则子集（{len(chunk.behaviors)} 个动作，{len(chunk.rules)} 条规则）\n"
        f"```json\n{json.dumps(payload, ensure_ascii=False, indent=2)}\n```"
    )
    return sys_p, usr_p


def build_s4_module_tests_prompts(
    ledger: PageRuleLedger,
    chunk: S4ModuleChunk,
    shared_contexts: List[ProjectedSharedContext],
) -> Tuple[str, str]:
    """Step 4c: Build bounded prompt for one module chunk's black-box QA test projection."""
    template = render_pydantic_prompt_template(
        ProjectedModuleTestsChunk,
        field_examples=_MODULE_TESTS_TEMPLATE_EXAMPLES,
        indent=2,
    )
    payload = _build_chunk_payload(ledger, chunk, shared_contexts)
    sys_p = (
        "你是资深测试架构师，负责【阶段 S4-Test：单模块规则账本到可执行黑盒测试用例的无工具投射】。\n"
        "输入是已通过代码证据门禁校验的本模块动作与规则子集（若存在 `ui_glossary`，则为经源码实证的只读界面文案词表）。"
        "**严禁编造输入中不存在的业务规则、界面控件、规则编号（BR_xxx）或动作编号（ACT_xx）**。\n\n"
        "用例编排与收敛要求：\n"
        "1. **正向用例按互斥业务路径拆分**：同一动作下若包含互斥的执行路径、模式分支或策略分支（例如不同的操作模式、条件分支或生命周期流转），必须拆分为独立的 `positive` 用例；同一主流程内的串行步骤保留在同一条端到端正向用例中。\n"
        "2. **异常/边界/并发用例按黑盒等价类收敛**：同一校验维度的细分拦截合理归类为清晰的 `negative` / `boundary` / `state_or_concurrency` 用例；纯框架异常捕获、审计日志注解或无法从黑盒构造的内部保护登记到 `excluded_non_testable_rule_ids`。\n"
        "3. **黑盒可执行表达与真实界面文案对齐**：`precondition` 写明具体业务数据与前置状态；`steps` 写成顺序的真实可执行步骤；`expected_results` 写明界面提示文案、状态变化或业务结果（去除内部代码符号与底层框架术语）。若输入含 `ui_glossary`，优先使用其中的真实列头、表单项与按钮文案；若动作 `trigger_type=\"logic_only\"`（无界面按钮挂载），`steps` 必须写“通过后端接口或逻辑层调用触发……”，严禁编造“点击某按钮”。`design_notes` 保持 1 句精炼说明，不要逐条复述全部规则编号，且严禁出现“本块 / 分块”等元语言。\n"
        "4. **全量动作与规则溯源**：本块输入中的每一个 `BehaviorUnit`（`ACT_xx`）必须至少被 1 条用例覆盖；本块每一条 `BR_xxx` 必须要么出现在用例的 `source_rule_ids` 中，要么登记在 `excluded_non_testable_rule_ids` 中。\n"
        "5. 仅输出合法的 ProjectedModuleTestsChunk JSON，严格遵守以下字段名与枚举取值：\n"
        f"```json\n{template}\n```"
    )
    usr_p = (
        f"## 模块 `{chunk.module_group}` 规则子集（{len(chunk.behaviors)} 个动作，{len(chunk.rules)} 条规则）\n"
        f"```json\n{json.dumps(payload, ensure_ascii=False, indent=2)}\n```"
    )
    return sys_p, usr_p


def _check_header_provenance(ledger: PageRuleLedger, header: ProjectedPageHeader) -> List[str]:
    valid_ctxs = {c.context_id for c in ledger.shared_contexts}
    valid_rules = {r.rule_id for r in ledger.rules}
    ctx_refs = {
        cid
        for c in header.shared_contexts
        for cid in c.source_ctx_ids
    } | {
        cid
        for p in header.role_permissions
        for cid in p.source_ctx_ids
    } | {
        cid
        for s in header.state_lifecycles
        for cid in s.source_ctx_ids
    }
    rule_refs = {
        rid
        for p in header.role_permissions
        for rid in p.source_rule_ids
    } | {
        rid
        for s in header.state_lifecycles
        for rid in s.source_rule_ids
    }
    fab_ctxs = sorted(ctx_refs - valid_ctxs)
    fab_rules = sorted(rule_refs - valid_rules)
    errors: List[str] = []
    if fab_ctxs:
        errors.append(f"引用了账本中不存在的 CTX 编号: {fab_ctxs[:10]}")
    if fab_rules:
        errors.append(f"引用了账本中不存在的 BR 编号: {fab_rules[:10]}")
    return errors


def _check_srs_chunk_provenance(
    valid_page_actions: Set[str],
    chunk: S4ModuleChunk,
    res: ProjectedModuleSrsChunk,
) -> List[str]:
    chunk_rules = {r.rule_id for r in chunk.rules}
    chunk_actions = {b.action_id for b in chunk.behaviors}

    referenced = {
        rid for sc in res.scenarios for r in sc.rules for rid in r.source_rule_ids
    }
    folded = set(res.folded_boilerplate_rule_ids)
    issue_rules = {rid for iss in res.open_issues for rid in iss.source_rule_ids}
    fab_rules = sorted((referenced | folded | issue_rules) - chunk_rules)
    missing_rules = sorted(chunk_rules - (referenced | folded))

    scenario_actions = {aid for sc in res.scenarios for aid in sc.action_ids}
    rule_actions = {
        aid for sc in res.scenarios for r in sc.rules for aid in r.action_ids
    }
    issue_actions = {aid for iss in res.open_issues for aid in iss.action_ids}
    fab_actions = sorted((scenario_actions | rule_actions | issue_actions) - valid_page_actions)
    missing_actions = sorted(chunk_actions - (scenario_actions & chunk_actions))

    perm_rule_ids = {r.rule_id for r in chunk.rules if r.category == "permission_guard"}
    forbidden_folded_perm = sorted(folded & perm_rule_ids)

    errors: List[str] = []
    if fab_rules:
        errors.append(f"引用了本块不存在的 BR 编号: {fab_rules[:10]}")
    if fab_actions:
        errors.append(f"引用了不存在的 ACT 编号: {fab_actions[:10]}")
    if missing_actions:
        errors.append(
            f"本块以下业务动作未归属到任何 scenarios[].action_ids: {missing_actions}"
        )
    if missing_rules:
        errors.append(
            "本块以下规则既未归属到 scenarios[].rules[].source_rule_ids "
            f"也未登记到 folded_boilerplate_rule_ids: {missing_rules[:10]}"
        )
    if forbidden_folded_perm:
        errors.append(
            "权限守卫规则（permission_guard）不得折叠进 folded_boilerplate_rule_ids，"
            f"须保留到业务场景规则中: {forbidden_folded_perm[:10]}"
        )
    return errors


def _check_tests_chunk_provenance(
    valid_page_actions: Set[str],
    chunk: S4ModuleChunk,
    res: ProjectedModuleTestsChunk,
) -> List[str]:
    chunk_rules = {r.rule_id for r in chunk.rules}
    chunk_actions = {b.action_id for b in chunk.behaviors}

    referenced = {rid for c in res.cases for rid in c.source_rule_ids}
    excluded = set(res.excluded_non_testable_rule_ids)
    fab_rules = sorted((referenced | excluded) - chunk_rules)
    missing_rules = sorted(chunk_rules - (referenced | excluded))
    fab_actions = sorted(
        {aid for c in res.cases for aid in c.action_ids if aid not in valid_page_actions}
    )
    covered_actions = {aid for c in res.cases for aid in c.action_ids if aid in chunk_actions}
    missing_actions = sorted(chunk_actions - covered_actions)

    errors: List[str] = []
    if fab_rules:
        errors.append(f"引用了本块不存在的 BR 编号: {fab_rules[:10]}")
    if fab_actions:
        errors.append(f"引用了不存在的 ACT 编号: {fab_actions[:10]}")
    if missing_actions:
        errors.append(f"本块以下业务动作缺少测试用例覆盖: {missing_actions}")
    if missing_rules:
        errors.append(
            f"本块以下规则既未覆盖到 cases[].source_rule_ids 也未登记到 excluded_non_testable_rule_ids: {missing_rules[:10]}"
        )
    return errors


def _run_toolless_structured_projection(
    *,
    stage_name: str,
    sys_prompt: str,
    user_prompt: str,
    model_cls: Type[TModel],
    field_examples: Dict[str, Any],
    provider: IModelProvider,
    provenance_checker: Callable[[TModel], List[str]],
    max_retries: int = 2,
    max_tokens: int = 12288,
) -> Tuple[TModel, List[str]]:
    """Run one bounded tool-less structured JSON LLM call with schema + provenance self-correction."""
    res = run_toolless_structured_call(
        stage_name=stage_name,
        sys_prompt=sys_prompt,
        user_prompt=user_prompt,
        model_cls=model_cls,
        provider=provider,
        field_examples=field_examples,
        max_format_retries=max_retries,
        max_semantic_retries=max_retries,
        shared_retry_budget=True,
        max_tokens=max_tokens,
        default_reasoning_effort=_default_s4_reasoning_effort(),
        truncation_hint=(
            f"上一轮输出因触及长度上限被截断，请大幅精简措辞并直接输出完整合法的 {model_cls.__name__} JSON。"
        ),
        semantic_checker=provenance_checker,
        semantic_feedback_builder=lambda _m, errs: (
            "### [溯源一致性门禁未通过 - 请修正以下编号/覆盖问题并输出完整 JSON]\n"
            + "\n".join(f"- {e}" for e in errs)
        ),
        error_max_groups=6,
        error_max_chars=800,
    )
    if res.model is not None:
        return res.model, res.warnings
    diag = "; ".join(res.warnings) if res.warnings else "no diagnostic warnings recorded"
    raise ValueError(
        f"{stage_name} failed to produce a valid {model_cls.__name__} JSON. "
        f"diagnostics=[{diag}] last_preview={res.last_preview!r}"
    )


def validate_s4_projection(
    ledger: PageRuleLedger,
    srs: ProjectedSrsDocument,
    tests: ProjectedTestSuite,
    *,
    warnings: Optional[List[str]] = None,
) -> S4ProjectionReport:
    """Deterministic provenance gate for S4 LLM projections: zero fabricated IDs + full accountability."""
    valid_rules = {r.rule_id for r in ledger.rules}
    valid_actions = {b.action_id for b in ledger.behaviors}
    valid_ctxs = {c.context_id for c in ledger.shared_contexts}

    srs_rule_refs = {
        rid for sc in srs.scenarios for r in sc.rules for rid in r.source_rule_ids
    }
    srs_folded = set(srs.folded_boilerplate_rule_ids)
    srs_aux_rule_refs = (
        {rid for p in srs.role_permissions for rid in p.source_rule_ids}
        | {rid for st in srs.state_lifecycles for rid in st.source_rule_ids}
        | {rid for iss in srs.open_issues for rid in iss.source_rule_ids}
    )
    test_rule_refs = {rid for c in tests.cases for rid in c.source_rule_ids}
    test_excluded = set(tests.excluded_non_testable_rule_ids)

    fab_srs_rules = sorted((srs_rule_refs | srs_folded | srs_aux_rule_refs) - valid_rules)
    fab_test_rules = sorted((test_rule_refs | test_excluded) - valid_rules)

    srs_scenario_actions = {aid for sc in srs.scenarios for aid in sc.action_ids}
    srs_all_actions = (
        {
            aid
            for sc in srs.scenarios
            for aid in [*sc.action_ids, *(a for r in sc.rules for a in r.action_ids)]
        }
        | {aid for iss in srs.open_issues for aid in iss.action_ids}
    )
    test_actions = {aid for c in tests.cases for aid in c.action_ids}
    fab_actions = sorted((srs_all_actions | test_actions) - valid_actions)

    srs_ctx_refs = (
        {cid for c in srs.shared_contexts for cid in c.source_ctx_ids}
        | {cid for p in srs.role_permissions for cid in p.source_ctx_ids}
        | {cid for st in srs.state_lifecycles for cid in st.source_ctx_ids}
    )
    fab_ctxs = sorted(srs_ctx_refs - valid_ctxs)

    uncovered_srs_rules = sorted(valid_rules - (srs_rule_refs | srs_folded))
    uncovered_srs_actions = sorted(valid_actions - srs_scenario_actions)
    uncovered_test_rules = sorted(valid_rules - (test_rule_refs | test_excluded))
    uncovered_test_actions = sorted(valid_actions - test_actions)

    out_warnings = list(warnings or [])
    if uncovered_srs_rules:
        out_warnings.append(
            f"SRS 未显式归属或折叠 {len(uncovered_srs_rules)} 条规则: {uncovered_srs_rules[:10]}"
        )
    if uncovered_srs_actions:
        out_warnings.append(
            f"SRS 场景未归属 {len(uncovered_srs_actions)} 个动作: {uncovered_srs_actions[:10]}"
        )
    if uncovered_test_rules:
        out_warnings.append(
            f"Test 未显式覆盖或排除 {len(uncovered_test_rules)} 条规则: {uncovered_test_rules[:10]}"
        )

    total_rules = len(valid_rules)
    total_actions = len(valid_actions)
    srs_rule_count = sum(len(sc.rules) for sc in srs.scenarios)

    passed = not (
        fab_srs_rules
        or fab_test_rules
        or fab_actions
        or fab_ctxs
        or uncovered_srs_actions
        or uncovered_test_actions
        or uncovered_srs_rules
        or uncovered_test_rules
    )
    metrics = {
        "raw_rule_count": float(total_rules),
        "projected_srs_scenario_count": float(len(srs.scenarios)),
        "projected_srs_rule_count": float(srs_rule_count),
        "projected_shared_context_count": float(len(srs.shared_contexts)),
        "projected_open_issue_count": float(len(srs.open_issues)),
        "projected_test_case_count": float(len(tests.cases)),
        "srs_rule_accountability": (
            1.0
            if total_rules == 0
            else round(len((srs_rule_refs | srs_folded) & valid_rules) / total_rules, 3)
        ),
        "srs_action_coverage": (
            1.0
            if total_actions == 0
            else round(len(srs_scenario_actions & valid_actions) / total_actions, 3)
        ),
        "test_rule_accountability": (
            1.0
            if total_rules == 0
            else round(len((test_rule_refs | test_excluded) & valid_rules) / total_rules, 3)
        ),
        "test_action_coverage": (
            1.0
            if total_actions == 0
            else round(len(test_actions & valid_actions) / total_actions, 3)
        ),
    }
    return S4ProjectionReport(
        passed=passed,
        fabricated_srs_rule_ids=fab_srs_rules,
        fabricated_test_rule_ids=fab_test_rules,
        fabricated_action_ids=fab_actions,
        fabricated_ctx_ids=fab_ctxs,
        uncovered_srs_rule_ids=uncovered_srs_rules,
        uncovered_srs_action_ids=uncovered_srs_actions,
        uncovered_test_rule_ids=uncovered_test_rules,
        uncovered_test_action_ids=uncovered_test_actions,
        warnings=out_warnings,
        metrics=metrics,
    )


# --- Reference Renderers (0-LLM, Strictly Consuming Self-Contained ProjectedSrsDocument) ---


def render_verified_srs_markdown(srs: ProjectedSrsDocument) -> str:
    """Render the self-contained ProjectedSrsDocument into Verified Markdown with clean
    block-level <!-- trace --> ... <!-- /trace --> collapsible evidence fences (zero inline comments)."""
    total_spec_rules = sum(len(sc.rules) for sc in srs.scenarios)
    total_ui_items = sum(len(s.items) for s in srs.ui_surfaces)
    ui_stat = (
        f" | **界面区域**: {len(srs.ui_surfaces)}（{total_ui_items} 项）"
        if srs.ui_surfaces
        else ""
    )
    api_write_map = {e.endpoint: e.is_write_op for e in srs.api_index}

    lines: List[str] = [
        f"# {srs.page_title or srs.entry_id or '页面'} — 现状功能需求规格说明书（As-Is SRS）",
        "",
        f"> **核心场景**: {len(srs.scenarios)}{ui_stat} | **规格规则**: {total_spec_rules}",
        "",
    ]

    # Top verified-only provenance summary block
    raw_r = int(srs.provenance_metrics.get("raw_rule_count", 0))
    srs_acct = srs.provenance_metrics.get("srs_rule_accountability")
    srs_act_cov = srs.provenance_metrics.get("srs_action_coverage")
    meta_parts = [f"Schema `v{srs.schema_version}`"]
    if srs.entry_id:
        meta_parts.append(f"Entry ID `{srs.entry_id}`")
    if raw_r:
        meta_parts.append(f"溯源原账本 {raw_r} 条规则")
    if srs_acct is not None:
        meta_parts.append(f"规则溯源覆盖 {srs_acct * 100:.1f}%")
    if srs_act_cov is not None:
        meta_parts.append(f"动作覆盖 {srs_act_cov * 100:.1f}%")
    lines.extend(_wrap_trace_block([f"> **验证溯源**: {' | '.join(meta_parts)}"]))

    # Section 1: Page Overview, Capability Panorama & Layout/Navigation
    lines.extend(["## 1. 页面概述与功能全景", "", srs.page_summary.strip(), ""])
    sub1 = 1
    if srs.scenarios:
        lines.extend(
            [
                f"### 1.{sub1} 功能场景一览表",
                "",
                "| 序号 | 所属模块 | 业务场景 | 入口形态 | 读写 | 规则数 |",
                "| :---: | :--- | :--- | :--- | :---: | :---: |",
            ]
        )
        sub1 += 1
        for idx, sc in enumerate(srs.scenarios, start=1):
            entry_label = _ENTRY_MODE_LABELS.get(sc.entry_mode, sc.entry_mode)
            is_write = any(api_write_map.get(ep, False) for ep in sc.api_endpoints)
            rw_label = "写" if is_write else ("读" if sc.api_endpoints else "界面")
            lines.append(
                f"| {idx} | {_md_cell(sc.module_group)} | {_md_cell(sc.title)} | "
                f"{entry_label} | {rw_label} | {len(sc.rules)} |"
            )
        lines.append("")

    if srs.page_layout_and_navigation.strip():
        lines.extend(
            [
                f"### 1.{sub1} 页面结构与视图流转",
                "",
                srs.page_layout_and_navigation.strip(),
                "",
            ]
        )

    sec_num = 2

    # Section 2: Global Rules (Role Permissions, Core State Lifecycles, Business Contexts & Error Handling)
    has_global = bool(
        srs.role_permissions
        or srs.state_lifecycles
        or srs.shared_contexts
        or srs.common_error_handling.strip()
    )
    if has_global:
        lines.extend([f"## {sec_num}. 全局规则：权限、状态与共享口径", ""])
        sub2 = 1

        if srs.role_permissions:
            lines.extend(
                [
                    f"### {sec_num}.{sub2} 角色与权限矩阵",
                    "",
                    "| 角色 / 权限项 | 数据可见范围 | 可操作功能 | 拦截口径 |",
                    "| :--- | :--- | :--- | :--- |",
                ]
            )
            sub2 += 1
            for p in srs.role_permissions:
                acts_str = "、".join(p.allowed_actions) if p.allowed_actions else "-"
                lines.append(
                    f"| {_md_cell(p.role_or_permission)} | {_md_cell(p.data_scope or '-')} | "
                    f"{_md_cell(acts_str)} | {_md_cell(p.guard_summary or '-')} |"
                )
            lines.append("")

        if srs.state_lifecycles:
            lines.extend(
                [
                    f"### {sec_num}.{sub2} 核心业务状态与流转",
                    "",
                    "| 状态对象 | 状态枚举 | 流转条件与联动影响 |",
                    "| :--- | :--- | :--- |",
                ]
            )
            sub2 += 1
            for st in srs.state_lifecycles:
                states_str = " / ".join(st.states) if st.states else "-"
                lines.append(
                    f"| {_md_cell(st.subject)} | {_md_cell(states_str)} | {_md_cell(st.transitions)} |"
                )
            lines.append("")

        if srs.shared_contexts or srs.common_error_handling.strip():
            lines.extend([f"### {sec_num}.{sub2} 共享业务口径与异常兜底", ""])
            sub2 += 1
            if srs.shared_contexts:
                lines.extend(
                    [
                        "| 口径名称 | 类型 | 业务说明 |",
                        "| :--- | :--- | :--- |",
                    ]
                )
                for ctx in srs.shared_contexts:
                    k_label = _CTX_KIND_LABELS.get(ctx.kind, ctx.kind)
                    lines.append(
                        f"| {_md_cell(ctx.name)} | {k_label} | {_md_cell(ctx.summary)} |"
                    )
                lines.append("")
            if srs.common_error_handling.strip():
                lines.extend([srs.common_error_handling.strip(), ""])

        # Verified-only global traceability block
        global_trace: List[str] = []
        trace_rows: List[str] = []
        for p in srs.role_permissions:
            refs = [*(f"`{c}`" for c in p.source_ctx_ids), *(f"`{r}`" for r in p.source_rule_ids)]
            trace_rows.append(
                f"| 权限 | {_md_cell(p.role_or_permission)} | - | {', '.join(refs) or '-'} |"
            )
        for st in srs.state_lifecycles:
            refs = [*(f"`{c}`" for c in st.source_ctx_ids), *(f"`{r}`" for r in st.source_rule_ids)]
            trace_rows.append(
                f"| 状态 | {_md_cell(st.subject)} | - | {', '.join(refs) or '-'} |"
            )
        for ctx in srs.shared_contexts:
            refs = [f"`{c}`" for c in ctx.source_ctx_ids]
            trace_rows.append(
                f"| 共享口径 | {_md_cell(ctx.name)} (`{ctx.context_id}`) | "
                f"{_md_cell(ctx.code_key or '-')} | {', '.join(refs) or '-'} |"
            )
        if trace_rows or srs.folded_boilerplate_rule_ids:
            global_trace.extend(
                [
                    "<details>",
                    "<summary>全局规则溯源（权限 / 状态 / 共享口径 / 已折叠技术管道规则）</summary>",
                    "",
                ]
            )
            if trace_rows:
                global_trace.extend(
                    [
                        "| 类别 | 名称 | 标识/编码 | 溯源编号 |",
                        "| :--- | :--- | :--- | :--- |",
                        *trace_rows,
                        "",
                    ]
                )
            if srs.folded_boilerplate_rule_ids:
                folded_str = ", ".join(f"`{r}`" for r in srs.folded_boilerplate_rule_ids)
                global_trace.extend([f"已折叠通用兜底与纯技术管道规则：{folded_str}", ""])
            global_trace.append("</details>")
            lines.extend(_wrap_trace_block(global_trace))

        sec_num += 1
    elif srs.folded_boilerplate_rule_ids:
        folded_str = ", ".join(f"`{r}`" for r in srs.folded_boilerplate_rule_ids)
        lines.extend(
            _wrap_trace_block([f"> 已折叠通用兜底与纯技术管道规则：{folded_str}"])
        )

    # Section 3: Page UI Surfaces & Data Elements (clean 3-col tables + per-group trace block)
    if srs.ui_surfaces:
        lines.extend([f"## {sec_num}. 页面界面与数据要素", ""])
        group_order: List[str] = []
        for sc in srs.scenarios:
            g = sc.module_group or "默认功能块"
            if g not in group_order:
                group_order.append(g)
        by_group: Dict[str, List[UiSurfaceAtom]] = defaultdict(list)
        for s in srs.ui_surfaces:
            g = s.module_group or "默认功能块"
            if g not in group_order:
                group_order.append(g)
            by_group[g].append(s)

        sub_idx = 1
        for g in group_order:
            surfaces = by_group.get(g)
            if not surfaces:
                continue
            lines.extend([f"### {sec_num}.{sub_idx} {g}", ""])
            sub_idx += 1
            group_trace_rows: List[str] = []
            for s in surfaces:
                kind_label = _UI_KIND_LABELS.get(s.kind, s.kind)
                lines.extend([f"#### {s.name}（{kind_label}）", ""])
                if not s.items:
                    lines.extend(["- *（该界面区域未拆分细项）*", ""])
                    acts = ", ".join(f"`{a}`" for a in s.action_ids) or "-"
                    group_trace_rows.append(
                        f"| `{s.surface_id}` | {_md_cell(s.name)} | {acts} | - | - | {_format_anchors(s.anchors)} |"
                    )
                    continue
                lines.extend(
                    [
                        "| 展示文案 | 控件类型 | 说明 |",
                        "| :--- | :--- | :--- |",
                    ]
                )
                acts = ", ".join(f"`{a}`" for a in s.action_ids) or "-"
                for idx_it, it in enumerate(s.items):
                    lines.append(
                        f"| {_md_cell(it.label)} | {_md_cell(it.widget_type or '-')} | "
                        f"{_md_cell(it.note or '-')} |"
                    )
                    fk = f"`{it.field_key}`" if it.field_key else "-"
                    anc = (
                        _format_anchors(it.anchors)
                        if it.anchors
                        else (_format_anchors(s.anchors) if idx_it == 0 else "同区域")
                    )
                    if it.field_key or it.anchors or idx_it == 0:
                        group_trace_rows.append(
                            f"| `{s.surface_id}` | {_md_cell(s.name)} | {acts if idx_it == 0 else '-'} | "
                            f"{_md_cell(it.label)} | {fk} | {anc} |"
                        )
                lines.append("")

            if group_trace_rows:
                lines.extend(
                    _wrap_trace_block(
                        [
                            "<details>",
                            f"<summary>界面绑定字段与源码锚点（{g} · {len(surfaces)} 个区域）</summary>",
                            "",
                            "| 区域 ID | 区域名称 | 关联动作 | 展示文案 | 绑定字段 | 源码锚点 |",
                            "| :--- | :--- | :--- | :--- | :--- | :--- |",
                            *group_trace_rows,
                            "</details>",
                        ]
                    )
                )
        sec_num += 1

    # Section 4: Core Business Scenarios & Rules (pure business prose + exception table + collapsible trace)
    lines.extend([f"## {sec_num}. 核心业务场景与规则", ""])
    distinct_mods = {sc.module_group for sc in srs.scenarios if sc.module_group}
    if not srs.scenarios:
        lines.extend(["- *（当前页面未识别出独立业务场景）*", ""])
    for sc_idx, sc in enumerate(srs.scenarios, start=1):
        mod_part = f"（{sc.module_group}）" if len(distinct_mods) > 1 and sc.module_group else ""
        logic_badge = " `[仅接口/逻辑层，界面未挂载]`" if sc.entry_mode == "logic_only" else ""
        lines.extend([f"### {sec_num}.{sc_idx} {sc.title}{mod_part}{logic_badge}", ""])

        if sc.trigger_and_precondition.strip():
            lines.append(f"**触发入口与前置条件**：{sc.trigger_and_precondition.strip()}")
            lines.append("")

        if sc.main_flow:
            lines.append("**主流程**：")
            for step_i, raw_step in enumerate(sc.main_flow, start=1):
                clean_step = _strip_step_prefix(raw_step)
                if clean_step:
                    lines.append(f"{step_i}. {clean_step}")
            lines.append("")

        pos_rules = [r for r in sc.rules if not r.is_negative_branch]
        neg_rules = [r for r in sc.rules if r.is_negative_branch]

        if pos_rules:
            lines.append("**核心业务规则**：")
            for r in pos_rules:
                lines.append(f"- **{r.title}**：{r.description.strip()}")
            lines.append("")

        if neg_rules:
            lines.extend(
                [
                    "**校验与异常拦截**：",
                    "",
                    "| 校验/拦截项 | 类型 | 触发条件、系统处理与提示文案 |",
                    "| :--- | :---: | :--- |",
                ]
            )
            for r in neg_rules:
                cat_tag = _CATEGORY_LABELS.get(r.category, r.category)
                lines.append(
                    f"| {_md_cell(r.title)} | {cat_tag} | {_md_cell(r.description.strip())} |"
                )
            lines.append("")

        if not pos_rules and not neg_rules:
            lines.extend(["- *（本场景暂无独立业务规则或异常拦截）*", ""])

        # Single block-level collapsible trace table for this scenario
        summary_parts = [f"{sc.scenario_id}"]
        if sc.action_ids:
            summary_parts.append(f"动作: {', '.join(sc.action_ids)}")
        summary_parts.append(f"{len(sc.rules)} 条规则")
        if sc.api_endpoints:
            summary_parts.append(f"接口: {', '.join(sc.api_endpoints[:3])}")
        if sc.affected_tables:
            summary_parts.append(f"库表: {', '.join(sc.affected_tables[:4])}")
        sc_trace_lines: List[str] = [
            "<details>",
            f"<summary>溯源证据（{' · '.join(summary_parts)}）</summary>",
            "",
        ]
        if sc.api_endpoints:
            sc_trace_lines.append(
                f"- **关联接口**：{', '.join(f'`{ep}`' for ep in sc.api_endpoints)}"
            )
        if sc.affected_tables:
            sc_trace_lines.append(
                f"- **涉及数据表**：{', '.join(f'`{t}`' for t in sc.affected_tables)}"
            )
        if sc.api_endpoints or sc.affected_tables:
            sc_trace_lines.append("")
        if sc.rules:
            sc_trace_lines.extend(
                [
                    "| 规格编号 | 规则项 | 分支 | 动作 | 账本编号 | 源码证据 |",
                    "| :--- | :--- | :---: | :--- | :--- | :--- |",
                ]
            )
            for r in sc.rules:
                br_lbl = "异常/拦截" if r.is_negative_branch else "主流程"
                r_acts = ", ".join(f"`{a}`" for a in r.action_ids) or "-"
                r_srcs = ", ".join(f"`{rid}`" for rid in r.source_rule_ids) or "-"
                anc_str = _format_anchors(r.anchors[:3]) if r.anchors else "-"
                sc_trace_lines.append(
                    f"| `{r.spec_id}` | {_md_cell(r.title)} | {br_lbl} | {r_acts} | {r_srcs} | {anc_str} |"
                )
        sc_trace_lines.append("</details>")
        lines.extend(_wrap_trace_block(sc_trace_lines))

    sec_num += 1

    # Section 5: Open Issues & Implementation Gaps for Product Sign-off
    if srs.open_issues:
        lines.extend(
            [
                f"## {sec_num}. 现存实现差异与待产品确认项",
                "",
                "| 类型 | 待确认项 | 说明与影响 |",
                "| :--- | :--- | :--- |",
            ]
        )
        issue_trace_rows: List[str] = []
        for iss in srs.open_issues:
            k_lbl = _OPEN_ISSUE_LABELS.get(iss.kind, iss.kind)
            lines.append(
                f"| {k_lbl} | {_md_cell(iss.title)} | {_md_cell(iss.detail)} |"
            )
            acts = ", ".join(f"`{a}`" for a in iss.action_ids) or "-"
            rids = ", ".join(f"`{r}`" for r in iss.source_rule_ids) or "-"
            issue_trace_rows.append(
                f"| {_md_cell(iss.title)} | {acts} | {rids} |"
            )
        lines.append("")
        lines.extend(
            _wrap_trace_block(
                [
                    "<details>",
                    f"<summary>待确认项溯源（{len(srs.open_issues)} 项）</summary>",
                    "",
                    "| 待确认项 | 关联动作 | 账本编号 |",
                    "| :--- | :--- | :--- |",
                    *issue_trace_rows,
                    "</details>",
                ]
            )
        )
        sec_num += 1

    # Section 6 (verified-only): API & Data Entity Appendix wrapped in trace fence
    appendix_lines = _render_appendix_from_indices(srs.api_index, srs.table_index, sec_num)
    if appendix_lines:
        lines.extend(_wrap_trace_block(appendix_lines))

    return "\n".join(lines).rstrip() + "\n"


def render_clean_srs_markdown(srs: ProjectedSrsDocument) -> str:
    """Render clean product-review As-Is SRS by stripping all <!-- trace --> blocks from verified output."""
    return strip_srs_trace_markers(render_verified_srs_markdown(srs))


SRS_RENDER_STRATEGIES: Dict[str, Callable[[ProjectedSrsDocument], str]] = {
    "verified": render_verified_srs_markdown,
    "clean": render_clean_srs_markdown,
}


def render_projected_srs_markdown(
    srs: ProjectedSrsDocument,
    *,
    strategy: SrsRenderStrategy = "clean",
) -> str:
    """Render a self-contained ProjectedSrsDocument using the selected 0-LLM render strategy."""
    renderer = SRS_RENDER_STRATEGIES.get(strategy)
    if renderer is None:
        raise ValueError(
            f"Unknown SRS render strategy: {strategy!r}. Available: {sorted(SRS_RENDER_STRATEGIES)}"
        )
    return renderer(srs)


def render_projected_tests_markdown(
    ledger: PageRuleLedger,
    tests: ProjectedTestSuite,
    report: Optional[S4ProjectionReport] = None,
) -> str:
    """Render an LLM-projected black-box QA test suite Markdown with deterministic provenance stats."""
    behavior_by_id = {b.action_id: b for b in ledger.behaviors}
    p_counts = {p: sum(1 for c in tests.cases if c.priority == p) for p in ("P0", "P1", "P2")}

    cov_str = ""
    if report:
        cov_str = (
            f" | **动作覆盖率**: {report.metrics.get('test_action_coverage', 0.0) * 100:.1f}%"
            f" | **规则溯源覆盖**: {report.metrics.get('test_rule_accountability', 0.0) * 100:.1f}%"
        )

    lines: List[str] = [
        f"# {tests.page_title or ledger.page_title} — 端到端测试用例（QA 黑盒视图）",
        "",
        (
            f"> **Entry ID**: `{tests.entry_id or ledger.entry_id}` | **用例总数**: {len(tests.cases)} "
            f"(P0: {p_counts['P0']}, P1: {p_counts['P1']}, P2: {p_counts['P2']}){cov_str}"
        ),
        "",
    ]

    if tests.design_notes.strip():
        lines.extend(
            [
                "<details>",
                "<summary>用例编排说明（展开查看各模块拆分与收敛策略）</summary>",
                "",
                tests.design_notes.strip(),
                "",
                "</details>",
                "",
            ]
        )

    if tests.excluded_non_testable_rule_ids:
        excl = ", ".join(f"`{r}`" for r in tests.excluded_non_testable_rule_ids)
        lines.extend([f"> 已登记无需独立黑盒用例的框架/兜底规则：{excl}", ""])

    type_labels = {
        "positive": "正向场景",
        "negative": "异常拦截",
        "boundary": "边界校验",
        "state_or_concurrency": "状态/并发",
    }

    lines.extend(
        [
            "| 用例 ID | 优先级 | 模块 | 类型 | 用例标题 | 触发动作 | 前置条件 | 操作步骤 | 预期结果 | 溯源规则 |",
            "| :--- | :---: | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
        ]
    )

    for c in tests.cases:
        act_parts = []
        for aid in c.action_ids:
            b = behavior_by_id.get(aid)
            act_parts.append(f"{b.ui_label or b.name} (`{aid}`)" if b else f"`{aid}`")
        act_str = ", ".join(act_parts) or "-"
        steps_str = (
            "<br>".join(
                _md_cell(f"{i}. {_strip_step_prefix(s)}")
                for i, s in enumerate(c.steps, start=1)
                if _strip_step_prefix(s)
            )
            or "-"
        )
        exp_str = "<br>".join(_md_cell(f"- {e}") for e in c.expected_results) or "-"
        rids = ", ".join(f"`{r}`" for r in c.source_rule_ids) or "-"
        lines.append(
            f"| `{c.case_id}` | {c.priority} | {_md_cell(c.module_group)} | "
            f"{type_labels.get(c.case_type, c.case_type)} | {_md_cell(c.title)} | "
            f"{_md_cell(act_str)} | {_md_cell(c.precondition)} | {steps_str} | {exp_str} | {rids} |"
        )

    lines.append("")
    return "\n".join(lines)


# --- Deterministic Reduce / Self-Contained Assembly ---


def _resolve_rule_anchors(
    source_rule_ids: List[str],
    rule_by_id: Dict[str, RuleAtom],
) -> List[EvidenceAnchor]:
    anchors: List[EvidenceAnchor] = []
    seen: Set[Tuple[str, int, int]] = set()
    for rid in source_rule_ids:
        if raw_r := rule_by_id.get(rid):
            for a in raw_r.anchors:
                ak = (a.file_path, a.start_line, a.end_line)
                if ak not in seen:
                    seen.add(ak)
                    anchors.append(a)
    return anchors


def _derive_scenario_entry_mode(sc_behaviors: List[BehaviorUnit]) -> ScenarioEntryMode:
    """Deterministically derive scenario entry_mode from S1a BehaviorUnit.trigger_type."""
    if not sc_behaviors:
        return "ui_interactive"
    triggers = {b.trigger_type for b in sc_behaviors}
    if triggers == {"logic_only"}:
        return "logic_only"
    if triggers <= {"auto_load", "ui_event"} and all(
        b.trigger_type == "auto_load" or not (b.ui_label and b.ui_label.strip())
        for b in sc_behaviors
    ):
        return "auto_or_navigation"
    return "ui_interactive"


def _assemble_projected_srs(
    ledger: PageRuleLedger,
    header: ProjectedPageHeader,
    chunks: List[S4ModuleChunk],
    chunk_results: List[ProjectedModuleSrsChunk],
    *,
    fact_index: Optional[FactIndex] = None,
) -> ProjectedSrsDocument:
    """Deterministically reduce per-chunk SRS projections and bind all 0-LLM ledger/FactIndex metadata
    into a single self-contained ProjectedSrsDocument."""
    rule_by_id = {r.rule_id: r for r in ledger.rules}
    behavior_by_id = {b.action_id: b for b in ledger.behaviors}
    ctx_by_id = {c.context_id: c for c in ledger.shared_contexts}

    # Backfill missing code_key on header.shared_contexts from ledger.shared_contexts
    hydrated_contexts: List[ProjectedSharedContext] = []
    for ctx in header.shared_contexts:
        code_key = ctx.code_key
        if not code_key:
            for scid in ctx.source_ctx_ids:
                if scid in ctx_by_id and ctx_by_id[scid].code_key:
                    code_key = ctx_by_id[scid].code_key
                    break
        hydrated_contexts.append(ctx.model_copy(update={"code_key": code_key}))

    raw_scenarios: List[ProjectedChunkScenario] = []
    folded_ids: List[str] = []
    raw_issues: List[ProjectedOpenIssue] = []

    for chunk, res in zip(chunks, chunk_results):
        for rid in res.folded_boilerplate_rule_ids:
            if rid not in folded_ids:
                folded_ids.append(rid)
        for iss in res.open_issues:
            raw_issues.append(
                ProjectedOpenIssue(
                    kind=iss.kind,
                    title=iss.title,
                    detail=iss.detail,
                    action_ids=list(iss.action_ids),
                    source_rule_ids=list(iss.source_rule_ids),
                )
            )
        for sc in res.scenarios:
            dedup_aids = list(dict.fromkeys(sc.action_ids))
            norm_sc = sc.model_copy(
                update={
                    "module_group": chunk.module_group,
                    "action_ids": dedup_aids,
                }
            )
            # Re-merge adjacent chunks that came from splitting one oversized single behavior
            if (
                raw_scenarios
                and len(dedup_aids) == 1
                and raw_scenarios[-1].module_group == norm_sc.module_group
                and raw_scenarios[-1].action_ids == dedup_aids
            ):
                prev = raw_scenarios[-1]
                raw_scenarios[-1] = prev.model_copy(
                    update={
                        "rules": [*prev.rules, *norm_sc.rules],
                        "main_flow": prev.main_flow or norm_sc.main_flow,
                        "trigger_and_precondition": (
                            prev.trigger_and_precondition or norm_sc.trigger_and_precondition
                        ),
                    }
                )
            else:
                raw_scenarios.append(norm_sc)

    referenced_rule_ids: Set[str] = set()
    assembled_scenarios: List[ProjectedBusinessScenario] = []
    spec_idx = 1
    for sc_idx, sc in enumerate(raw_scenarios, start=1):
        ordered_rules = sorted(sc.rules, key=lambda r: r.is_negative_branch)
        bound_rules: List[ProjectedBusinessRule] = []
        for r in ordered_rules:
            referenced_rule_ids.update(r.source_rule_ids)
            bound_rules.append(
                ProjectedBusinessRule(
                    spec_id=f"SPEC_{spec_idx:03d}",
                    title=r.title,
                    category=r.category,
                    is_negative_branch=r.is_negative_branch,
                    action_ids=list(dict.fromkeys(r.action_ids)),
                    description=r.description,
                    source_rule_ids=list(dict.fromkeys(r.source_rule_ids)),
                    anchors=_resolve_rule_anchors(r.source_rule_ids, rule_by_id),
                )
            )
            spec_idx += 1

        sc_behaviors = [behavior_by_id[aid] for aid in sc.action_ids if aid in behavior_by_id]
        sc_apis = list(
            dict.fromkeys(
                _normalize_endpoint_key(ep)
                for b in sc_behaviors
                for ep in b.api_endpoints
                if ep.strip()
            )
        )
        sc_tables = list(
            dict.fromkeys(t.strip() for b in sc_behaviors for t in b.affected_tables if t.strip())
        )
        assembled_scenarios.append(
            ProjectedBusinessScenario(
                scenario_id=f"SC_{sc_idx:02d}",
                module_group=sc.module_group,
                title=sc.title,
                entry_mode=_derive_scenario_entry_mode(sc_behaviors),
                action_ids=list(sc.action_ids),
                trigger_and_precondition=sc.trigger_and_precondition,
                main_flow=list(sc.main_flow),
                rules=bound_rules,
                api_endpoints=sc_apis,
                affected_tables=sc_tables,
            )
        )

    clean_folded = [rid for rid in folded_ids if rid not in referenced_rule_ids]

    # Deterministically synthesize unmounted_ui issues from S1a logic_only behaviors,
    # then append deduplicated LLM-surfaced fe_be_gap / rule_conflict / runtime_dependency issues.
    dedup_issues: List[ProjectedOpenIssue] = []
    seen_issue_keys: Set[Tuple[str, str]] = set()
    covered_unmounted_actions: Set[str] = set()

    for sc in assembled_scenarios:
        if sc.entry_mode != "logic_only":
            continue
        title = f"{sc.title}未在界面挂载操作入口"
        if ("unmounted_ui", title) not in seen_issue_keys:
            seen_issue_keys.add(("unmounted_ui", title))
            dedup_issues.append(
                ProjectedOpenIssue(
                    kind="unmounted_ui",
                    title=title,
                    detail="当前界面未显式挂载该场景的交互按钮或入口，仅逻辑/接口层存在实现；需产品确认是否补接界面入口或下线废弃接口。",
                    action_ids=list(sc.action_ids),
                    source_rule_ids=list(
                        dict.fromkeys(
                            rid for r in sc.rules for rid in r.source_rule_ids
                        )
                    )[:6],
                )
            )
        covered_unmounted_actions.update(sc.action_ids)

    for b in ledger.behaviors:
        if b.trigger_type != "logic_only" or b.action_id in covered_unmounted_actions:
            continue
        title = f"{b.name}未在界面挂载操作入口"
        if ("unmounted_ui", title) not in seen_issue_keys:
            seen_issue_keys.add(("unmounted_ui", title))
            b_rids = [r.rule_id for r in ledger.rules if b.action_id in r.action_ids][:6]
            dedup_issues.append(
                ProjectedOpenIssue(
                    kind="unmounted_ui",
                    title=title,
                    detail="当前界面未显式挂载该动作的交互按钮或入口，仅逻辑/接口层存在实现；需产品确认是否补接界面入口或下线废弃接口。",
                    action_ids=[b.action_id],
                    source_rule_ids=b_rids,
                )
            )
        covered_unmounted_actions.add(b.action_id)

    for iss in raw_issues:
        key = (iss.kind, iss.title.strip())
        if key in seen_issue_keys:
            continue
        seen_issue_keys.add(key)
        dedup_issues.append(
            iss.model_copy(
                update={
                    "action_ids": list(dict.fromkeys(iss.action_ids)),
                    "source_rule_ids": list(dict.fromkeys(iss.source_rule_ids)),
                }
            )
        )

    api_index, table_index = _build_api_and_table_indices(ledger, fact_index=fact_index)

    return ProjectedSrsDocument(
        schema_version=SRS_SCHEMA_VERSION,
        entry_id=ledger.entry_id,
        page_title=ledger.page_title,
        page_summary=header.page_summary,
        page_layout_and_navigation=header.page_layout_and_navigation,
        role_permissions=list(header.role_permissions),
        state_lifecycles=list(header.state_lifecycles),
        shared_contexts=hydrated_contexts,
        common_error_handling=header.common_error_handling,
        folded_boilerplate_rule_ids=clean_folded,
        ui_surfaces=[s.model_copy(deep=True) for s in ledger.ui_surfaces],
        scenarios=assembled_scenarios,
        open_issues=dedup_issues,
        api_index=api_index,
        table_index=table_index,
    )


def _assemble_projected_tests(
    ledger: PageRuleLedger,
    chunks: List[S4ModuleChunk],
    chunk_results: List[ProjectedModuleTestsChunk],
) -> ProjectedTestSuite:
    """Deterministically reduce per-chunk Test projections into a self-contained Test suite."""
    notes: List[str] = []
    excluded: List[str] = []
    cases: List[ProjectedTestCase] = []
    tc_idx = 1

    for chunk, res in zip(chunks, chunk_results):
        if res.design_notes.strip():
            notes.append(f"- **{chunk.module_group}**：{res.design_notes.strip()}")
        for rid in res.excluded_non_testable_rule_ids:
            if rid not in excluded:
                excluded.append(rid)
        for c in res.cases:
            cases.append(
                c.model_copy(
                    update={
                        "case_id": f"TC_{tc_idx:03d}",
                        "module_group": c.module_group or chunk.module_group,
                    }
                )
            )
            tc_idx += 1

    covered_rule_ids = {rid for c in cases for rid in c.source_rule_ids}
    clean_excluded = [rid for rid in excluded if rid not in covered_rule_ids]

    return ProjectedTestSuite(
        schema_version=TESTS_SCHEMA_VERSION,
        entry_id=ledger.entry_id,
        page_title=ledger.page_title,
        design_notes="\n".join(dict.fromkeys(notes)),
        excluded_non_testable_rule_ids=clean_excluded,
        cases=cases,
    )


# --- Public S4 Stage Entry Points ---


def project_page_header_with_llm(
    ledger: PageRuleLedger,
    provider: IModelProvider,
    *,
    max_retries: int = 2,
) -> Tuple[ProjectedPageHeader, List[str]]:
    sys_p, usr_p = build_s4_header_prompts(ledger)
    return _run_toolless_structured_projection(
        stage_name="POC_S4_HEADER",
        sys_prompt=sys_p,
        user_prompt=usr_p,
        model_cls=ProjectedPageHeader,
        field_examples=_HEADER_TEMPLATE_EXAMPLES,
        provider=provider,
        provenance_checker=lambda hdr: _check_header_provenance(ledger, hdr),
        max_retries=max_retries,
        max_tokens=8192,
    )


def project_srs_with_llm(
    ledger: PageRuleLedger,
    provider: IModelProvider,
    *,
    max_retries: int = 2,
    max_rules_per_chunk: int = 35,
    workers: int = 4,
    header: Optional[ProjectedPageHeader] = None,
    fact_index: Optional[FactIndex] = None,
) -> Tuple[ProjectedSrsDocument, List[str]]:
    """Run bounded Map-Reduce tool-less S4 SRS projection across module chunks."""
    all_warnings: List[str] = []
    if header is None:
        header, hdr_warns = project_page_header_with_llm(
            ledger, provider, max_retries=max_retries
        )
        all_warnings.extend(hdr_warns)

    chunks = plan_s4_module_chunks(ledger, max_rules_per_chunk=max_rules_per_chunk)
    valid_actions = {b.action_id for b in ledger.behaviors}

    def _run_chunk(chunk: S4ModuleChunk) -> Tuple[ProjectedModuleSrsChunk, List[str]]:
        sys_p, usr_p = build_s4_module_srs_prompts(ledger, chunk, header.shared_contexts)
        return _run_toolless_structured_projection(
            stage_name=f"POC_S4_SRS[{chunk.chunk_id}]",
            sys_prompt=sys_p,
            user_prompt=usr_p,
            model_cls=ProjectedModuleSrsChunk,
            field_examples=_MODULE_SRS_TEMPLATE_EXAMPLES,
            provider=provider,
            provenance_checker=lambda res: _check_srs_chunk_provenance(valid_actions, chunk, res),
            max_retries=max_retries,
            max_tokens=12288,
        )

    eff_workers = max(1, min(int(workers), len(chunks))) if chunks else 1
    if eff_workers == 1:
        pairs = [_run_chunk(c) for c in chunks]
    else:
        with ThreadPoolExecutor(max_workers=eff_workers) as pool:
            pairs = list(pool.map(_run_chunk, chunks))

    chunk_results = [p[0] for p in pairs]
    for _, warns in pairs:
        all_warnings.extend(warns)

    return (
        _assemble_projected_srs(
            ledger, header, chunks, chunk_results, fact_index=fact_index
        ),
        all_warnings,
    )


def project_tests_with_llm(
    ledger: PageRuleLedger,
    provider: IModelProvider,
    *,
    max_retries: int = 2,
    max_rules_per_chunk: int = 35,
    workers: int = 4,
    shared_contexts: Optional[List[ProjectedSharedContext]] = None,
) -> Tuple[ProjectedTestSuite, List[str]]:
    """Run bounded Map-Reduce tool-less S4 QA test-suite projection across module chunks."""
    all_warnings: List[str] = []
    ctxs = (
        list(shared_contexts)
        if shared_contexts is not None
        else [
            ProjectedSharedContext(
                context_id=c.context_id,
                name=c.name,
                kind=c.kind,
                summary=c.summary,
                code_key=c.code_key,
                source_ctx_ids=[c.context_id],
            )
            for c in ledger.shared_contexts
        ]
    )

    chunks = plan_s4_module_chunks(ledger, max_rules_per_chunk=max_rules_per_chunk)
    valid_actions = {b.action_id for b in ledger.behaviors}

    def _run_chunk(chunk: S4ModuleChunk) -> Tuple[ProjectedModuleTestsChunk, List[str]]:
        sys_p, usr_p = build_s4_module_tests_prompts(ledger, chunk, ctxs)
        return _run_toolless_structured_projection(
            stage_name=f"POC_S4_TESTS[{chunk.chunk_id}]",
            sys_prompt=sys_p,
            user_prompt=usr_p,
            model_cls=ProjectedModuleTestsChunk,
            field_examples=_MODULE_TESTS_TEMPLATE_EXAMPLES,
            provider=provider,
            provenance_checker=lambda res: _check_tests_chunk_provenance(valid_actions, chunk, res),
            max_retries=max_retries,
            max_tokens=12288,
        )

    eff_workers = max(1, min(int(workers), len(chunks))) if chunks else 1
    if eff_workers == 1:
        pairs = [_run_chunk(c) for c in chunks]
    else:
        with ThreadPoolExecutor(max_workers=eff_workers) as pool:
            pairs = list(pool.map(_run_chunk, chunks))

    chunk_results = [p[0] for p in pairs]
    for _, warns in pairs:
        all_warnings.extend(warns)

    return _assemble_projected_tests(ledger, chunks, chunk_results), all_warnings


def project_ledger_with_llm(
    ledger: PageRuleLedger,
    provider: IModelProvider,
    *,
    max_retries: int = 2,
    max_rules_per_chunk: int = 35,
    workers: int = 4,
    concurrent: bool = True,
    fact_index: Optional[FactIndex] = None,
) -> S4ProjectionBundle:
    """Execute bounded Map-Reduce tool-less S4 dual-view projection + deterministic provenance gate."""
    header, hdr_warns = project_page_header_with_llm(
        ledger, provider, max_retries=max_retries
    )
    chunks = plan_s4_module_chunks(ledger, max_rules_per_chunk=max_rules_per_chunk)
    valid_actions = {b.action_id for b in ledger.behaviors}

    def _run_srs(chunk: S4ModuleChunk) -> Tuple[ProjectedModuleSrsChunk, List[str]]:
        sys_p, usr_p = build_s4_module_srs_prompts(ledger, chunk, header.shared_contexts)
        return _run_toolless_structured_projection(
            stage_name=f"POC_S4_SRS[{chunk.chunk_id}]",
            sys_prompt=sys_p,
            user_prompt=usr_p,
            model_cls=ProjectedModuleSrsChunk,
            field_examples=_MODULE_SRS_TEMPLATE_EXAMPLES,
            provider=provider,
            provenance_checker=lambda res: _check_srs_chunk_provenance(valid_actions, chunk, res),
            max_retries=max_retries,
            max_tokens=12288,
        )

    def _run_tests(chunk: S4ModuleChunk) -> Tuple[ProjectedModuleTestsChunk, List[str]]:
        sys_p, usr_p = build_s4_module_tests_prompts(ledger, chunk, header.shared_contexts)
        return _run_toolless_structured_projection(
            stage_name=f"POC_S4_TESTS[{chunk.chunk_id}]",
            sys_prompt=sys_p,
            user_prompt=usr_p,
            model_cls=ProjectedModuleTestsChunk,
            field_examples=_MODULE_TESTS_TEMPLATE_EXAMPLES,
            provider=provider,
            provenance_checker=lambda res: _check_tests_chunk_provenance(valid_actions, chunk, res),
            max_retries=max_retries,
            max_tokens=12288,
        )

    eff_workers = max(1, int(workers)) if concurrent else 1
    if eff_workers == 1:
        srs_pairs = [_run_srs(c) for c in chunks]
        test_pairs = [_run_tests(c) for c in chunks]
    else:
        with ThreadPoolExecutor(max_workers=min(eff_workers, max(1, len(chunks) * 2))) as pool:
            srs_futs = [pool.submit(_run_srs, c) for c in chunks]
            test_futs = [pool.submit(_run_tests, c) for c in chunks]
            srs_pairs = [f.result() for f in srs_futs]
            test_pairs = [f.result() for f in test_futs]

    all_warnings: List[str] = list(hdr_warns)
    for _, warns in srs_pairs:
        all_warnings.extend(warns)
    for _, warns in test_pairs:
        all_warnings.extend(warns)

    srs = _assemble_projected_srs(
        ledger, header, chunks, [p[0] for p in srs_pairs], fact_index=fact_index
    )
    tests = _assemble_projected_tests(ledger, chunks, [p[0] for p in test_pairs])

    report = validate_s4_projection(ledger, srs, tests, warnings=all_warnings)
    srs = srs.model_copy(update={"provenance_metrics": dict(report.metrics)})

    verified_md = render_verified_srs_markdown(srs)
    clean_md = strip_srs_trace_markers(verified_md)

    return S4ProjectionBundle(
        srs=srs,
        tests=tests,
        report=report,
        srs_markdown=clean_md,
        srs_verified_markdown=verified_md,
        tests_markdown=render_projected_tests_markdown(ledger, tests, report=report),
    )
