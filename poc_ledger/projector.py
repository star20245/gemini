from __future__ import annotations

import json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Literal, Optional, Set, Tuple, Type, TypeVar

from pydantic import BaseModel, Field

from case_builder.llm.provider import IModelProvider, llm_call_stage
from case_builder.llm.schema import format_validation_error, render_pydantic_prompt_template

from .schema import (
    BehaviorUnit,
    EvidenceAnchor,
    PageRuleLedger,
    RuleAtom,
    RuleCategory,
    SharedContextAtom,
)

TModel = TypeVar("TModel", bound=BaseModel)


# --- 0-LLM Deterministic White-Box Audit Views ---


def _format_anchors(anchors: List[EvidenceAnchor]) -> str:
    if not anchors:
        return "（无锚点）"
    parts = [f"`{a.file_path}:{a.start_line}-{a.end_line}`" for a in anchors]
    return ", ".join(dict.fromkeys(parts))


def _md_cell(text: str) -> str:
    return (text or "").replace("|", r"\|").replace("\r\n", "\n").replace("\n", "<br>").strip()


def render_srs_markdown(ledger: PageRuleLedger) -> str:
    """Deterministically project a validated PageRuleLedger into a structured white-box SRS audit view."""
    lines: List[str] = [
        f"# {ledger.page_title} — 功能规格说明（SRS 视图）",
        "",
        f"> **Entry ID**: `{ledger.entry_id}` | **业务动作数**: {len(ledger.behaviors)} | **规则原子数**: {len(ledger.rules)}",
        "",
    ]

    if ledger.shared_contexts:
        lines.extend(
            [
                "## 1. 页面级共享上下文与联动说明",
                "",
                "| ID | 名称 | 类型 | 说明 | 数据字典 | 源码锚点 |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for ctx in ledger.shared_contexts:
            lines.append(
                f"| `{ctx.context_id}` | {_md_cell(ctx.name)} | `{ctx.kind}` | {_md_cell(ctx.summary)} | "
                f"{_md_cell(ctx.dict_code or '-')} | {_format_anchors(ctx.anchors)} |"
            )
        lines.append("")

    groups: Dict[str, List[BehaviorUnit]] = defaultdict(list)
    for b in ledger.behaviors:
        groups[b.module_group or "默认功能块"].append(b)

    rules_by_action: Dict[str, List[RuleAtom]] = defaultdict(list)
    for r in ledger.rules:
        for aid in r.action_ids:
            rules_by_action[aid].append(r)

    sec_offset = 2 if ledger.shared_contexts else 1
    for g_idx, (group_name, behaviors) in enumerate(groups.items(), start=sec_offset):
        lines.extend(
            [
                f"## {g_idx}. {group_name}",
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
        seen_in_group = set()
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

    seen_neg_rules = set()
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


# --- S4 Lightweight Tool-less Map-Reduce LLM Projection + Deterministic Provenance Gate ---


class ProjectedSharedContext(BaseModel):
    context_id: str
    name: str
    kind: Literal["state_var", "dict_enum", "permission", "shared_guard"]
    summary: str
    dict_code: Optional[str] = None
    source_ctx_ids: List[str] = Field(default_factory=list)


class ProjectedBusinessRule(BaseModel):
    spec_id: str
    title: str
    category: RuleCategory
    is_negative_branch: bool
    action_ids: List[str] = Field(default_factory=list)
    description: str
    source_rule_ids: List[str] = Field(default_factory=list)


class ProjectedModuleSection(BaseModel):
    module_group: str
    summary: str = ""
    action_ids: List[str] = Field(default_factory=list)
    rules: List[ProjectedBusinessRule] = Field(default_factory=list)


class ProjectedSrsDocument(BaseModel):
    page_summary: str
    shared_contexts: List[ProjectedSharedContext] = Field(default_factory=list)
    common_error_handling: str = ""
    folded_boilerplate_rule_ids: List[str] = Field(default_factory=list)
    modules: List[ProjectedModuleSection] = Field(default_factory=list)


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
    design_notes: str = ""
    excluded_non_testable_rule_ids: List[str] = Field(default_factory=list)
    cases: List[ProjectedTestCase] = Field(default_factory=list)


# Internal bounded Map-Reduce chunk schemas (keep every single LLM call well below output token caps)
class ProjectedPageHeader(BaseModel):
    page_summary: str
    shared_contexts: List[ProjectedSharedContext] = Field(default_factory=list)
    common_error_handling: str = ""


class ProjectedModuleSrsChunk(BaseModel):
    module_summary: str = ""
    folded_boilerplate_rule_ids: List[str] = Field(default_factory=list)
    rules: List[ProjectedBusinessRule] = Field(default_factory=list)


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
    uncovered_test_rule_ids: List[str] = Field(default_factory=list)
    uncovered_test_action_ids: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    metrics: Dict[str, float] = Field(default_factory=dict)


class S4ProjectionBundle(BaseModel):
    srs: ProjectedSrsDocument
    tests: ProjectedTestSuite
    report: S4ProjectionReport
    srs_markdown: str
    tests_markdown: str


_HEADER_TEMPLATE_EXAMPLES: Dict[str, Any] = {
    "page_summary": "页面核心业务定位与主要流程简述",
    "shared_contexts[].context_id": "CTX_01",
    "shared_contexts[].name": "共享上下文名称",
    "shared_contexts[].summary": "面向业务与测试的共享口径说明",
    "shared_contexts[].dict_code": None,
    "shared_contexts[].source_ctx_ids": ["CTX_01"],
    "common_error_handling": "页面级通用异常兜底、提示口径与写操作事务回滚说明",
}

_MODULE_SRS_TEMPLATE_EXAMPLES: Dict[str, Any] = {
    "module_summary": "1~2 句简述本块核心业务职责",
    "folded_boilerplate_rule_ids": ["BR_004"],
    "rules[].spec_id": "SPEC_01",
    "rules[].title": "简短业务规则标题",
    "rules[].is_negative_branch": False,
    "rules[].action_ids": ["ACT_01"],
    "rules[].description": "面向产品/测试的清晰业务规则表述（不堆砌底层代码符号或内部实现标识）",
    "rules[].source_rule_ids": ["BR_001"],
}

_MODULE_TESTS_TEMPLATE_EXAMPLES: Dict[str, Any] = {
    "design_notes": "1 句简述本块正向拆分与异常收敛策略（勿逐条列举 BR 编号）",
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


def build_s4_ledger_digest(ledger: PageRuleLedger) -> Dict[str, Any]:
    """Build a compact, anchor-stripped JSON digest of PageRuleLedger."""
    return {
        "entry_id": ledger.entry_id,
        "page_title": ledger.page_title,
        "shared_contexts": [
            {
                "context_id": c.context_id,
                "name": c.name,
                "kind": c.kind,
                "summary": c.summary,
                **({"dict_code": c.dict_code} if c.dict_code else {}),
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
                "inputs": b.inputs,
                "outputs": b.outputs,
                "api_endpoints": b.api_endpoints,
                "shared_context_refs": b.shared_context_refs,
            }
            for b in ledger.behaviors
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
                "shared_context_refs": r.shared_context_refs,
            }
            for r in ledger.rules
        ],
    }


def plan_s4_module_chunks(
    ledger: PageRuleLedger,
    *,
    max_rules_per_chunk: int = 35,
) -> List[S4ModuleChunk]:
    """Deterministically partition behaviors and rules by module_group into bounded chunks
    so S4 never overflows model output token caps regardless of page size."""
    cap = max(5, int(max_rules_per_chunk))
    behavior_by_id = {b.action_id: b for b in ledger.behaviors}

    # Assign each rule strictly once to its primary action_id so chunks form an exact partition of ledger.rules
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
        cur_behaviors: List[BehaviorUnit] = []
        cur_rules: List[RuleAtom] = []
        part_idx = 1

        for b in behaviors:
            b_rules = rules_by_primary_action.get(b.action_id, [])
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


def build_s4_header_prompts(ledger: PageRuleLedger) -> Tuple[str, str]:
    """Step 4a: Build lightweight prompt to summarize page & deduplicate shared contexts."""
    template = render_pydantic_prompt_template(
        ProjectedPageHeader,
        field_examples=_HEADER_TEMPLATE_EXAMPLES,
        indent=2,
    )
    payload = {
        "entry_id": ledger.entry_id,
        "page_title": ledger.page_title,
        "shared_contexts": [
            {
                "context_id": c.context_id,
                "name": c.name,
                "kind": c.kind,
                "summary": c.summary,
                **({"dict_code": c.dict_code} if c.dict_code else {}),
            }
            for c in ledger.shared_contexts
        ],
        "behaviors": [
            {
                "action_id": b.action_id,
                "module_group": b.module_group,
                "name": b.name,
                "ui_label": b.ui_label,
                "is_write_op": b.is_write_op,
            }
            for b in ledger.behaviors
        ],
    }
    sys_p = (
        "你是资深产品架构师，负责【阶段 S4-Header：页面概述与共享上下文提纯】。\n"
        "你没有源码工具，严禁编造输入中不存在的上下文编号（CTX_xx）或业务事实。\n"
        "任务：\n"
        "1. 用 2~3 句话概括页面核心职责（`page_summary`）。\n"
        "2. 对 `shared_contexts` 去重瘦身：语义重复的 `CTX_xx` 合并为 1 条，并在 `source_ctx_ids` 列出全部来源 ID；仅保留真正跨多个动作共享的页面级上下文（剔除仅用于单一动作的局部实现细节），使用面向业务的清晰表述。\n"
        "3. 提炼 `common_error_handling`：概括页面级统一异常提示与写操作事务回滚约定。\n"
        "4. 仅输出合法的 ProjectedPageHeader JSON，严格遵守以下字段名与枚举取值：\n"
        f"```json\n{template}\n```"
    )
    usr_p = f"```json\n{json.dumps(payload, ensure_ascii=False, indent=2)}\n```"
    return sys_p, usr_p


def _build_chunk_payload(
    ledger: PageRuleLedger,
    chunk: S4ModuleChunk,
    shared_contexts: List[ProjectedSharedContext],
) -> Dict[str, Any]:
    return {
        "page_title": ledger.page_title,
        "module_group": chunk.module_group,
        "page_shared_contexts": [
            {"context_id": c.context_id, "name": c.name, "summary": c.summary}
            for c in shared_contexts
        ],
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
    """Step 4b: Build bounded prompt for one module chunk's business SRS projection."""
    template = render_pydantic_prompt_template(
        ProjectedModuleSrsChunk,
        field_examples=_MODULE_SRS_TEMPLATE_EXAMPLES,
        indent=2,
    )
    payload = _build_chunk_payload(ledger, chunk, shared_contexts)
    sys_p = (
        "你是资深产品架构师，负责【阶段 S4-SRS：单模块规则账本到业务功能规格说明的无工具投射】。\n"
        "输入是已通过代码证据门禁校验的本模块动作与规则子集。**严禁编造输入中不存在的业务事实、规则编号（BR_xxx）或动作编号（ACT_xx）**。\n\n"
        "重组与提纯要求：\n"
        "1. **折叠框架样板**：通用入口 `try/catch` 兜底提示、纯审计日志注解等框架样板无需单列业务规则，将其 `BR_xxx` 登记到 `folded_boilerplate_rule_ids`。\n"
        "2. **白盒转业务语言**：将内部类名、方法名、数据访问标识与框架/事务实现细节翻译为产品与测试可读的业务口径（保留精确的错误提示文案、状态流转、权限边界与数据口径）；逻辑互补或跨动作重复的规则可适度合并并在 `source_rule_ids` 全部列出。\n"
        "3. **分类沿用账本契约**：`category` 与 `is_negative_branch` 严格沿用输入规则的标准分类枚举与布尔定义。\n"
        "4. **全量溯源**：本块输入中的每一条 `BR_xxx` 必须要么出现在某条 `rules[].source_rule_ids` 中，要么登记在 `folded_boilerplate_rule_ids` 中，确保零遗漏、零编造。\n"
        "5. 仅输出合法的 ProjectedModuleSrsChunk JSON，严格遵守以下字段名与枚举取值：\n"
        f"```json\n{template}\n```"
    )
    usr_p = (
        f"## 模块 `{chunk.module_group}` 规则子集（{len(chunk.behaviors)} 个动作，{len(chunk.rules)} 条规则）\n"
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
        "输入是已通过代码证据门禁校验的本模块动作与规则子集。**严禁编造输入中不存在的业务规则、规则编号（BR_xxx）或动作编号（ACT_xx）**。\n\n"
        "用例编排与收敛要求：\n"
        "1. **正向用例按互斥业务路径拆分**：同一动作下若包含互斥的执行路径、模式分支或策略分支（例如不同的操作模式、条件分支或生命周期流转），必须拆分为独立的 `positive` 用例；同一主流程内的串行步骤保留在同一条端到端正向用例中。\n"
        "2. **异常/边界/并发用例按黑盒等价类收敛**：同一校验维度的细分拦截合理归类为清晰的 `negative` / `boundary` / `state_or_concurrency` 用例；纯框架异常捕获、审计日志注解或无法从黑盒构造的内部保护登记到 `excluded_non_testable_rule_ids`。\n"
        "3. **黑盒可执行表达**：`precondition` 写明具体业务数据与前置状态；`steps` 写成顺序的真实页面交互步骤；`expected_results` 写明界面提示文案、状态变化或业务结果（去除内部代码符号与底层框架术语）。`design_notes` 保持 1 句精炼说明，不要逐条复述全部规则编号。\n"
        "4. **全量动作与规则溯源**：本块输入中的每一个 `BehaviorUnit`（`ACT_xx`）必须至少被 1 条用例覆盖；本块每一条 `BR_xxx` 必须要么出现在用例的 `source_rule_ids` 中，要么登记在 `excluded_non_testable_rule_ids` 中。\n"
        "5. 仅输出合法的 ProjectedModuleTestsChunk JSON，严格遵守以下字段名与枚举取值：\n"
        f"```json\n{template}\n```"
    )
    usr_p = (
        f"## 模块 `{chunk.module_group}` 规则子集（{len(chunk.behaviors)} 个动作，{len(chunk.rules)} 条规则）\n"
        f"```json\n{json.dumps(payload, ensure_ascii=False, indent=2)}\n```"
    )
    return sys_p, usr_p


def build_s4_srs_prompts(ledger: PageRuleLedger) -> Tuple[str, str]:
    """Compatibility helper returning the header prompt for page-level inspection."""
    return build_s4_header_prompts(ledger)


def build_s4_tests_prompts(ledger: PageRuleLedger) -> Tuple[str, str]:
    """Compatibility helper returning the first module chunk test prompt for inspection."""
    chunks = plan_s4_module_chunks(ledger)
    ctxs = [
        ProjectedSharedContext(
            context_id=c.context_id,
            name=c.name,
            kind=c.kind,
            summary=c.summary,
            dict_code=c.dict_code,
            source_ctx_ids=[c.context_id],
        )
        for c in ledger.shared_contexts
    ]
    if not chunks:
        chunks = [S4ModuleChunk("默认#1", "默认功能块", [], [])]
    return build_s4_module_tests_prompts(ledger, chunks[0], ctxs)


def _compact_assistant_msg(content: str, limit: int = 2400) -> Dict[str, Any]:
    txt = (content or "").strip()
    if len(txt) > limit:
        txt = txt[:limit] + "\n... [内容过长已折叠]"
    return {"role": "assistant", "content": txt or "[空响应]"}


def _check_header_provenance(ledger: PageRuleLedger, header: ProjectedPageHeader) -> List[str]:
    valid_ctxs = {c.context_id for c in ledger.shared_contexts}
    fab_ctxs = sorted(
        {
            cid
            for c in header.shared_contexts
            for cid in c.source_ctx_ids
            if cid not in valid_ctxs
        }
    )
    if fab_ctxs:
        return [f"引用了账本中不存在的 CTX 编号: {fab_ctxs[:10]}"]
    return []


def _check_srs_chunk_provenance(
    valid_page_actions: Set[str],
    chunk: S4ModuleChunk,
    res: ProjectedModuleSrsChunk,
) -> List[str]:
    chunk_rules = {r.rule_id for r in chunk.rules}
    fab_rules = sorted(
        {rid for r in res.rules for rid in r.source_rule_ids if rid not in chunk_rules}
        | {rid for rid in res.folded_boilerplate_rule_ids if rid not in chunk_rules}
    )
    fab_actions = sorted(
        {aid for r in res.rules for aid in r.action_ids if aid not in valid_page_actions}
    )
    errors: List[str] = []
    if fab_rules:
        errors.append(f"引用了本块不存在的 BR 编号: {fab_rules[:10]}")
    if fab_actions:
        errors.append(f"引用了不存在的 ACT 编号: {fab_actions[:10]}")
    return errors


def _check_tests_chunk_provenance(
    valid_page_actions: Set[str],
    chunk: S4ModuleChunk,
    res: ProjectedModuleTestsChunk,
) -> List[str]:
    chunk_rules = {r.rule_id for r in chunk.rules}
    chunk_actions = {b.action_id for b in chunk.behaviors}

    fab_rules = sorted(
        {rid for c in res.cases for rid in c.source_rule_ids if rid not in chunk_rules}
        | {rid for rid in res.excluded_non_testable_rule_ids if rid not in chunk_rules}
    )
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
    max_tokens: int = 8192,
) -> Tuple[TModel, List[str]]:
    """Run one bounded tool-less structured JSON LLM call with schema + provenance self-correction."""
    template = render_pydantic_prompt_template(
        model_cls, field_examples=field_examples, indent=2
    )
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_prompt},
    ]
    warnings: List[str] = []
    use_schema = True
    disable_reasoning_next = False
    retries = 0
    last_valid_model: Optional[TModel] = None
    last_preview = ""
    max_attempts = max_retries + 2

    with llm_call_stage(stage_name):
        for attempt in range(1, max_attempts + 1):
            effort = "none" if disable_reasoning_next else None
            disable_reasoning_next = False
            try:
                turn = provider.chat_turn(
                    messages,
                    tools=None,
                    tool_choice=None,
                    temperature=0.0,
                    max_tokens=max_tokens,
                    reasoning_effort=effort,
                    response_schema=model_cls if use_schema else None,
                )
            except Exception as exc:
                if use_schema:
                    use_schema = False
                    warnings.append(
                        f"{stage_name} schema_mode_exception: {str(exc).splitlines()[0][:160]}"
                    )
                    continue
                raise

            last_preview = (turn.content or "").strip()[:240]

            if turn.truncated:
                retries += 1
                disable_reasoning_next = True
                warnings.append(
                    f"{stage_name} attempt {attempt}: truncated (content_chars={len(turn.content or '')})"
                )
                if retries > max_retries:
                    break
                messages.append(_compact_assistant_msg(turn.content, limit=1200))
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"上一轮输出因触及长度上限被截断，请大幅精简措辞并直接输出完整合法的 {model_cls.__name__} JSON。"
                        ),
                    }
                )
                continue

            if isinstance(turn.parsed_dict, dict):
                try:
                    parsed = model_cls.model_validate(turn.parsed_dict)
                except Exception as exc:
                    err_msg = format_validation_error(
                        exc,
                        raw_data=turn.parsed_dict,
                        root_model=model_cls,
                        max_groups=6,
                        max_chars=800,
                    )
                    warnings.append(f"{stage_name} attempt {attempt} validation_error: {err_msg}")
                    retries += 1
                    if retries > max_retries:
                        break
                    messages.append(_compact_assistant_msg(turn.content))
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                f"### [JSON Schema 校验失败 - 请修正并输出完整合法的 {model_cls.__name__} JSON]\n"
                                f"{err_msg}\n\n```json\n{template}\n```"
                            ),
                        }
                    )
                    continue

                last_valid_model = parsed
                prov_errors = provenance_checker(parsed)
                if not prov_errors:
                    return parsed, warnings

                warnings.append(
                    f"{stage_name} attempt {attempt} provenance_error: {'; '.join(prov_errors)}"
                )
                retries += 1
                if retries > max_retries:
                    return parsed, warnings
                messages.append(_compact_assistant_msg(turn.content))
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "### [溯源一致性门禁未通过 - 请修正以下编号/覆盖问题并输出完整 JSON]\n"
                            + "\n".join(f"- {e}" for e in prov_errors)
                        ),
                    }
                )
                continue

            retries += 1
            warnings.append(
                f"{stage_name} attempt {attempt}: invalid_json (content_chars={len(turn.content or '')})"
            )
            if retries > max_retries:
                break
            messages.append(_compact_assistant_msg(turn.content))
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"输出不是合法 JSON 对象，请直接输出以 `{{` 开头、以 `}}` 结尾的 {model_cls.__name__} JSON：\n"
                        f"```json\n{template}\n```"
                    ),
                }
            )

    if last_valid_model is not None:
        return last_valid_model, warnings
    diag = "; ".join(warnings) if warnings else "no diagnostic warnings recorded"
    raise ValueError(
        f"{stage_name} failed to produce a valid {model_cls.__name__} JSON. "
        f"diagnostics=[{diag}] last_preview={last_preview!r}"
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
        rid for m in srs.modules for r in m.rules for rid in r.source_rule_ids
    }
    srs_folded = set(srs.folded_boilerplate_rule_ids)
    test_rule_refs = {rid for c in tests.cases for rid in c.source_rule_ids}
    test_excluded = set(tests.excluded_non_testable_rule_ids)

    fab_srs_rules = sorted((srs_rule_refs | srs_folded) - valid_rules)
    fab_test_rules = sorted((test_rule_refs | test_excluded) - valid_rules)

    srs_actions = {
        aid
        for m in srs.modules
        for aid in [*m.action_ids, *(a for r in m.rules for a in r.action_ids)]
    }
    test_actions = {aid for c in tests.cases for aid in c.action_ids}
    fab_actions = sorted((srs_actions | test_actions) - valid_actions)

    srs_ctx_refs = {cid for c in srs.shared_contexts for cid in c.source_ctx_ids}
    fab_ctxs = sorted(srs_ctx_refs - valid_ctxs)

    uncovered_srs_rules = sorted(valid_rules - (srs_rule_refs | srs_folded))
    uncovered_test_rules = sorted(valid_rules - (test_rule_refs | test_excluded))
    uncovered_test_actions = sorted(valid_actions - test_actions)

    out_warnings = list(warnings or [])
    if uncovered_srs_rules:
        out_warnings.append(
            f"SRS 未显式归属或折叠 {len(uncovered_srs_rules)} 条规则: {uncovered_srs_rules[:10]}"
        )
    if uncovered_test_rules:
        out_warnings.append(
            f"Test 未显式覆盖或排除 {len(uncovered_test_rules)} 条规则: {uncovered_test_rules[:10]}"
        )

    total_rules = max(len(valid_rules), 1)
    total_actions = max(len(valid_actions), 1)
    srs_rule_count = sum(len(m.rules) for m in srs.modules)

    passed = not (fab_srs_rules or fab_test_rules or fab_actions or fab_ctxs or uncovered_test_actions)
    metrics = {
        "raw_rule_count": float(len(valid_rules)),
        "projected_srs_rule_count": float(srs_rule_count),
        "projected_shared_context_count": float(len(srs.shared_contexts)),
        "projected_test_case_count": float(len(tests.cases)),
        "srs_rule_accountability": round(
            len((srs_rule_refs | srs_folded) & valid_rules) / total_rules, 3
        ),
        "test_rule_accountability": round(
            len((test_rule_refs | test_excluded) & valid_rules) / total_rules, 3
        ),
        "test_action_coverage": round(
            len(test_actions & valid_actions) / total_actions, 3
        ),
    }
    return S4ProjectionReport(
        passed=passed,
        fabricated_srs_rule_ids=fab_srs_rules,
        fabricated_test_rule_ids=fab_test_rules,
        fabricated_action_ids=fab_actions,
        fabricated_ctx_ids=fab_ctxs,
        uncovered_srs_rule_ids=uncovered_srs_rules,
        uncovered_test_rule_ids=uncovered_test_rules,
        uncovered_test_action_ids=uncovered_test_actions,
        warnings=out_warnings,
        metrics=metrics,
    )


def render_projected_srs_markdown(
    ledger: PageRuleLedger,
    srs: ProjectedSrsDocument,
    report: Optional[S4ProjectionReport] = None,
) -> str:
    """Render an LLM-projected business SRS view while deterministically binding ledger metadata & anchors."""
    rule_by_id = {r.rule_id: r for r in ledger.rules}
    behavior_by_id = {b.action_id: b for b in ledger.behaviors}
    ctx_by_id = {c.context_id: c for c in ledger.shared_contexts}

    total_spec_rules = sum(len(m.rules) for m in srs.modules)
    acct_str = (
        f" | **规则溯源覆盖**: {report.metrics.get('srs_rule_accountability', 0.0) * 100:.1f}%"
        if report
        else ""
    )
    lines: List[str] = [
        f"# {ledger.page_title} — 功能规格说明（SRS 业务视图）",
        "",
        (
            f"> **Entry ID**: `{ledger.entry_id}` | **业务动作数**: {len(ledger.behaviors)} | "
            f"**提纯规格规则**: {total_spec_rules}（溯源原账本 {len(ledger.rules)} 条） | "
            f"**页面共享上下文**: {len(srs.shared_contexts)}{acct_str}"
        ),
        "",
        "## 1. 页面概述",
        "",
        srs.page_summary.strip(),
        "",
    ]

    sec_num = 2
    if srs.shared_contexts:
        lines.extend(
            [
                f"## {sec_num}. 页面级共享上下文与联动口径",
                "",
                "| ID | 名称 | 类型 | 业务说明 | 数据字典 | 溯源上下文 |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for ctx in srs.shared_contexts:
            dict_code = ctx.dict_code
            if not dict_code:
                for scid in ctx.source_ctx_ids:
                    if scid in ctx_by_id and ctx_by_id[scid].dict_code:
                        dict_code = ctx_by_id[scid].dict_code
                        break
            src_refs = ", ".join(f"`{c}`" for c in ctx.source_ctx_ids) or "-"
            lines.append(
                f"| `{ctx.context_id}` | {_md_cell(ctx.name)} | `{ctx.kind}` | "
                f"{_md_cell(ctx.summary)} | {_md_cell(dict_code or '-')} | {src_refs} |"
            )
        lines.append("")
        sec_num += 1

    if srs.common_error_handling.strip() or srs.folded_boilerplate_rule_ids:
        lines.extend(
            [
                f"## {sec_num}. 页面级通用异常处理与事务兜底",
                "",
                srs.common_error_handling.strip()
                or "各入口统一捕获异常并按操作类型返回标准失败提示，写操作异常时自动回滚事务。",
                "",
            ]
        )
        if srs.folded_boilerplate_rule_ids:
            folded = ", ".join(f"`{r}`" for r in srs.folded_boilerplate_rule_ids)
            lines.append(f"> 已折叠通用入口兜底规则：{folded}")
            lines.append("")
        sec_num += 1

    category_labels = {
        "validation": "校验",
        "permission_guard": "权限/守卫",
        "state_transition": "状态流转",
        "calculation": "口径/计算",
        "ui_interaction": "界面交互",
    }

    for mod in srs.modules:
        lines.append(f"## {sec_num}. {mod.module_group}")
        lines.append("")
        if mod.summary.strip():
            lines.append(mod.summary.strip())
            lines.append("")

        mod_behaviors = [
            behavior_by_id[aid] for aid in mod.action_ids if aid in behavior_by_id
        ]
        if mod_behaviors:
            lines.extend(
                [
                    "### 交互动作与接口清单",
                    "",
                    "| 动作 ID | 动作名称 | 触发方式 | UI 文案 | 写操作 | 关联接口 | 关联表 |",
                    "| :--- | :--- | :--- | :--- | :---: | :--- | :--- |",
                ]
            )
            for b in mod_behaviors:
                apis = ", ".join(f"`{ep}`" for ep in b.api_endpoints) or "-"
                tables = ", ".join(f"`{t}`" for t in b.affected_tables) or "-"
                lines.append(
                    f"| `{b.action_id}` | {_md_cell(b.name)} | `{b.trigger_type}` | "
                    f"{_md_cell(b.ui_label or '-')} | {'是' if b.is_write_op else '否'} | "
                    f"{apis} | {tables} |"
                )
            lines.append("")

        lines.append("### 业务规则")
        lines.append("")
        if not mod.rules:
            lines.append("- *（该模块暂无独立规则）*")
        else:
            for r in mod.rules:
                branch_tag = "异常/拦截" if r.is_negative_branch else "主流程"
                cat_tag = category_labels.get(r.category, r.category)
                act_str = ", ".join(f"`{a}`" for a in r.action_ids) or "-"
                src_str = ", ".join(f"`{rid}`" for rid in r.source_rule_ids) or "-"
                anchors: List[EvidenceAnchor] = []
                for rid in r.source_rule_ids:
                    if raw_r := rule_by_id.get(rid):
                        anchors.extend(raw_r.anchors)
                anc_part = f" · 证据: {_format_anchors(anchors[:3])}" if anchors else ""
                lines.append(
                    f"- **`{r.spec_id}` {r.title}** [{branch_tag} · {cat_tag}]"
                    f"（动作: {act_str} · 溯源: {src_str}{anc_part}）："
                    f"{r.description.strip()}"
                )
        lines.append("")
        sec_num += 1

    return "\n".join(lines).rstrip() + "\n"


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
        f"# {ledger.page_title} — 端到端测试用例（QA 黑盒视图）",
        "",
        (
            f"> **Entry ID**: `{ledger.entry_id}` | **用例总数**: {len(tests.cases)} "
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
                _md_cell(s if s.lstrip()[:2].endswith(".") else f"{i}. {s}")
                for i, s in enumerate(c.steps, start=1)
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


def _assemble_projected_srs(
    header: ProjectedPageHeader,
    chunks: List[S4ModuleChunk],
    chunk_results: List[ProjectedModuleSrsChunk],
) -> ProjectedSrsDocument:
    """Deterministically reduce per-chunk SRS projections into a single sequentially numbered SRS document."""
    mod_order: List[str] = []
    mod_summaries: Dict[str, List[str]] = defaultdict(list)
    mod_actions: Dict[str, List[str]] = defaultdict(list)
    mod_rules: Dict[str, List[ProjectedBusinessRule]] = defaultdict(list)
    folded_ids: List[str] = []

    for chunk, res in zip(chunks, chunk_results):
        mname = chunk.module_group
        if mname not in mod_order:
            mod_order.append(mname)
        if res.module_summary.strip():
            mod_summaries[mname].append(res.module_summary.strip())
        for b in chunk.behaviors:
            if b.action_id not in mod_actions[mname]:
                mod_actions[mname].append(b.action_id)
        mod_rules[mname].extend(res.rules)
        for rid in res.folded_boilerplate_rule_ids:
            if rid not in folded_ids:
                folded_ids.append(rid)

    modules: List[ProjectedModuleSection] = []
    spec_idx = 1
    for mname in mod_order:
        numbered_rules: List[ProjectedBusinessRule] = []
        for r in mod_rules[mname]:
            numbered_rules.append(r.model_copy(update={"spec_id": f"SPEC_{spec_idx:03d}"}))
            spec_idx += 1
        modules.append(
            ProjectedModuleSection(
                module_group=mname,
                summary="\n\n".join(dict.fromkeys(mod_summaries[mname])),
                action_ids=mod_actions[mname],
                rules=numbered_rules,
            )
        )

    return ProjectedSrsDocument(
        page_summary=header.page_summary,
        shared_contexts=list(header.shared_contexts),
        common_error_handling=header.common_error_handling,
        folded_boilerplate_rule_ids=folded_ids,
        modules=modules,
    )


def _assemble_projected_tests(
    chunks: List[S4ModuleChunk],
    chunk_results: List[ProjectedModuleTestsChunk],
) -> ProjectedTestSuite:
    """Deterministically reduce per-chunk Test projections into a single sequentially numbered Test suite."""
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

    return ProjectedTestSuite(
        design_notes="\n".join(dict.fromkeys(notes)),
        excluded_non_testable_rule_ids=excluded,
        cases=cases,
    )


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
        max_tokens=4096,
    )


def project_srs_with_llm(
    ledger: PageRuleLedger,
    provider: IModelProvider,
    *,
    max_retries: int = 2,
    max_rules_per_chunk: int = 35,
    workers: int = 4,
    header: Optional[ProjectedPageHeader] = None,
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
            max_tokens=8192,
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

    return _assemble_projected_srs(header, chunks, chunk_results), all_warnings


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
                dict_code=c.dict_code,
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
            max_tokens=8192,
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

    return _assemble_projected_tests(chunks, chunk_results), all_warnings


def project_ledger_with_llm(
    ledger: PageRuleLedger,
    provider: IModelProvider,
    *,
    max_retries: int = 2,
    max_rules_per_chunk: int = 35,
    workers: int = 4,
    concurrent: bool = True,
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
            max_tokens=8192,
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
            max_tokens=8192,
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

    srs = _assemble_projected_srs(header, chunks, [p[0] for p in srs_pairs])
    tests = _assemble_projected_tests(chunks, [p[0] for p in test_pairs])

    report = validate_s4_projection(ledger, srs, tests, warnings=all_warnings)
    return S4ProjectionBundle(
        srs=srs,
        tests=tests,
        report=report,
        srs_markdown=render_projected_srs_markdown(ledger, srs, report=report),
        tests_markdown=render_projected_tests_markdown(ledger, tests, report=report),
    )
