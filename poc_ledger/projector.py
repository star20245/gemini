from __future__ import annotations

import json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Literal, Optional, Set, Tuple, Type, TypeVar

from pydantic import BaseModel, Field

from case_builder.llm.provider import IModelProvider, llm_call_stage
from case_builder.llm.schema import format_validation_error, render_pydantic_prompt_template

from .schema import BehaviorUnit, EvidenceAnchor, PageRuleLedger, RuleAtom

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


# --- S4 Lightweight Tool-less LLM Projection + Deterministic Provenance Gate ---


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
    branch_type: Literal["main_flow", "exception_guard", "calculation", "ui_interaction"]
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


_SRS_TEMPLATE_EXAMPLES: Dict[str, Any] = {
    "page_summary": "页面核心定位与业务闭环简述",
    "shared_contexts[].context_id": "CTX_01",
    "shared_contexts[].name": "共享上下文名称",
    "shared_contexts[].summary": "面向业务与测试的共享口径说明",
    "shared_contexts[].dict_code": None,
    "shared_contexts[].source_ctx_ids": ["CTX_01"],
    "common_error_handling": "页面级通用异常与事务回滚说明（折叠重复入口兜底）",
    "folded_boilerplate_rule_ids": ["BR_004"],
    "modules[].module_group": "模块分组名称",
    "modules[].summary": "该模块核心职责简述",
    "modules[].action_ids": ["ACT_01"],
    "modules[].rules[].spec_id": "SPEC_001",
    "modules[].rules[].title": "简短业务规则标题",
    "modules[].rules[].action_ids": ["ACT_01"],
    "modules[].rules[].description": "面向产品/测试的清晰业务规则表述（不堆砌内部类名/SQL ID）",
    "modules[].rules[].source_rule_ids": ["BR_001"],
}

_TESTS_TEMPLATE_EXAMPLES: Dict[str, Any] = {
    "design_notes": "正向路径拆分与异常等价类收敛说明",
    "excluded_non_testable_rule_ids": ["BR_004"],
    "cases[].case_id": "TC_001",
    "cases[].module_group": "模块分组名称",
    "cases[].title": "场景标题（如：新增目录-正常创建 / 重新切片-特定策略勾选清理图谱）",
    "cases[].action_ids": ["ACT_01"],
    "cases[].precondition": "具体可构造的黑盒前置数据与页面状态",
    "cases[].steps": ["1. 具体界面交互步骤", "2. 填写表单并提交"],
    "cases[].expected_results": ["界面提示与列表/状态可见变化", "数据一致性与下游联动结果"],
    "cases[].source_rule_ids": ["BR_001", "BR_002"],
}


def build_s4_ledger_digest(ledger: PageRuleLedger) -> Dict[str, Any]:
    """Build a compact, anchor-stripped JSON digest of PageRuleLedger for tool-less S4 LLM projection."""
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


def build_s4_srs_prompts(ledger: PageRuleLedger) -> Tuple[str, str]:
    """Build prompts for tool-less S4 SRS business-view projection."""
    template = render_pydantic_prompt_template(
        ProjectedSrsDocument,
        field_examples=_SRS_TEMPLATE_EXAMPLES,
        indent=2,
    )
    digest = build_s4_ledger_digest(ledger)
    sys_p = (
        "你是资深产品架构师，负责【阶段 S4-SRS：规则账本到业务功能规格说明的无工具投射】。\n"
        "输入是一份已通过代码证据门禁校验的 `PageRuleLedger` 摘要。你没有源码工具，**严禁编造输入中不存在的业务事实、规则编号（BR_xxx）、动作编号（ACT_xx）或上下文编号（CTX_xx）**。\n\n"
        "重组与提纯要求：\n"
        "1. **共享上下文去重瘦身**：将语义重复的 `CTX_xx` 合并为 1 条（在 `source_ctx_ids` 中列出所有来源 ID）；仅保留真正跨多个动作共享的页面级上下文，单一动作的局部实现细节下沉到对应模块的规则描述中。\n"
        "2. **折叠框架样板异常**：多个动作重复出现的通用入口 `try/catch` 兜底提示、纯日志/审计注解等框架样板，统一归纳到 `common_error_handling`，并将这些规则 ID 登记在 `folded_boilerplate_rule_ids` 中，不要在每个模块重复罗列。\n"
        "3. **白盒转业务语言**：将内部类名、方法名、低代码 SQL 标识、事务传播参数翻译为产品与测试可读的业务口径（保留精确的错误提示文案、枚举语义、状态流转、权限边界与数据口径）；同一业务能力在不同动作间重复表达的规则可按跨动作共享规则合并（`action_ids` 与 `source_rule_ids` 均如实列出）。\n"
        "4. **全量溯源**：原始账本中的每一条 `BR_xxx` 要么归属到某条 `ProjectedBusinessRule.source_rule_ids`，要么登记在 `folded_boilerplate_rule_ids`，确保零遗漏、零编造。\n"
        "5. 仅输出合法的 ProjectedSrsDocument JSON，严格遵守以下字段名与枚举取值：\n"
        f"```json\n{template}\n```"
    )
    usr_p = (
        f"## 页面规则账本摘要（共 {len(ledger.behaviors)} 个动作，{len(ledger.rules)} 条已核验规则，"
        f"{len(ledger.shared_contexts)} 条上下文）\n"
        f"```json\n{json.dumps(digest, ensure_ascii=False, indent=2)}\n```"
    )
    return sys_p, usr_p


def build_s4_tests_prompts(ledger: PageRuleLedger) -> Tuple[str, str]:
    """Build prompts for tool-less S4 QA black-box test-suite projection."""
    template = render_pydantic_prompt_template(
        ProjectedTestSuite,
        field_examples=_TESTS_TEMPLATE_EXAMPLES,
        indent=2,
    )
    digest = build_s4_ledger_digest(ledger)
    sys_p = (
        "你是资深测试架构师，负责【阶段 S4-Test：规则账本到可执行黑盒测试用例的无工具投射】。\n"
        "输入是一份已通过代码证据门禁校验的 `PageRuleLedger` 摘要。你没有源码工具，**严禁编造输入中不存在的业务规则、规则编号（BR_xxx）或动作编号（ACT_xx）**。\n\n"
        "用例编排与收敛要求：\n"
        "1. **正向用例按互斥业务路径拆分**：同一动作下若包含互斥的业务分支（如新增 vs 编辑、启用 vs 停用、不同策略分支、不同下载类型、续期 vs 删除、重做 vs 续跑），必须拆分为独立的 `positive` 用例；同一主流程内的串行步骤保留在一条端到端正向用例中，不要把互斥场景混在一条用例里。\n"
        "2. **异常/边界/并发用例按黑盒等价类收敛**：把同一校验维度的细分必填/空值/格式拦截合理归类为清晰的 `negative` / `boundary` / `state_or_concurrency` 用例；对纯框架级异常捕获、审计日志注解或无法从黑盒构造的内部组件绑定保护，统一登记到 `excluded_non_testable_rule_ids`，不要凑数。\n"
        "3. **黑盒可执行表达**：`precondition` 写明具体业务数据与前置状态；`steps` 写成 1、2、3 顺序的真实页面交互步骤；`expected_results` 写明界面提示文案、状态变化或业务结果（去除内部方法名、SQL ID 与事务传播术语）。\n"
        "4. **全量动作覆盖与规则溯源**：页面中每一个 `BehaviorUnit`（`ACT_xx`）必须至少被 1 条测试用例覆盖；每条用例必须填写来源 `source_rule_ids`（真实存在的 `BR_xxx`），全部 `BR_xxx` 要么被用例覆盖，要么显式登记在 `excluded_non_testable_rule_ids`。\n"
        "5. 仅输出合法的 ProjectedTestSuite JSON，严格遵守以下字段名与枚举取值：\n"
        f"```json\n{template}\n```"
    )
    usr_p = (
        f"## 页面规则账本摘要（共 {len(ledger.behaviors)} 个动作，{len(ledger.rules)} 条已核验规则）\n"
        f"```json\n{json.dumps(digest, ensure_ascii=False, indent=2)}\n```"
    )
    return sys_p, usr_p


def _compact_assistant_msg(content: str, limit: int = 2400) -> Dict[str, Any]:
    txt = (content or "").strip()
    if len(txt) > limit:
        txt = txt[:limit] + "\n... [内容过长已折叠]"
    return {"role": "assistant", "content": txt or "[空响应]"}


def _check_srs_provenance(ledger: PageRuleLedger, srs: ProjectedSrsDocument) -> List[str]:
    valid_rules = {r.rule_id for r in ledger.rules}
    valid_actions = {b.action_id for b in ledger.behaviors}
    valid_ctxs = {c.context_id for c in ledger.shared_contexts}

    fab_rules = sorted(
        {
            rid
            for m in srs.modules
            for r in m.rules
            for rid in r.source_rule_ids
            if rid not in valid_rules
        }
        | {rid for rid in srs.folded_boilerplate_rule_ids if rid not in valid_rules}
    )
    fab_actions = sorted(
        {
            aid
            for m in srs.modules
            for aid in [*m.action_ids, *(a for r in m.rules for a in r.action_ids)]
            if aid not in valid_actions
        }
    )
    fab_ctxs = sorted(
        {
            cid
            for c in srs.shared_contexts
            for cid in c.source_ctx_ids
            if cid not in valid_ctxs
        }
    )
    errors: List[str] = []
    if fab_rules:
        errors.append(f"引用了账本中不存在的 BR 编号: {fab_rules[:10]}")
    if fab_actions:
        errors.append(f"引用了账本中不存在的 ACT 编号: {fab_actions[:10]}")
    if fab_ctxs:
        errors.append(f"引用了账本中不存在的 CTX 编号: {fab_ctxs[:10]}")
    return errors


def _check_tests_provenance(ledger: PageRuleLedger, tests: ProjectedTestSuite) -> List[str]:
    valid_rules = {r.rule_id for r in ledger.rules}
    valid_actions = {b.action_id for b in ledger.behaviors}

    fab_rules = sorted(
        {
            rid
            for c in tests.cases
            for rid in c.source_rule_ids
            if rid not in valid_rules
        }
        | {rid for rid in tests.excluded_non_testable_rule_ids if rid not in valid_rules}
    )
    fab_actions = sorted(
        {aid for c in tests.cases for aid in c.action_ids if aid not in valid_actions}
    )
    covered_actions = {aid for c in tests.cases for aid in c.action_ids if aid in valid_actions}
    missing_actions = sorted(valid_actions - covered_actions)

    errors: List[str] = []
    if fab_rules:
        errors.append(f"引用了账本中不存在的 BR 编号: {fab_rules[:10]}")
    if fab_actions:
        errors.append(f"引用了账本中不存在的 ACT 编号: {fab_actions[:10]}")
    if missing_actions:
        errors.append(f"以下业务动作缺少测试用例覆盖: {missing_actions}")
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
) -> Tuple[TModel, List[str]]:
    """Run one tool-less structured JSON LLM call with schema + provenance self-correction."""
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
                    max_tokens=16384,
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

            if turn.truncated:
                retries += 1
                disable_reasoning_next = True
                warnings.append(f"{stage_name} attempt {attempt}: truncated")
                if retries > max_retries:
                    break
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"上一轮输出因触及长度上限被截断，请精简措辞并直接输出完整合法的 {model_cls.__name__} JSON。"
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
            warnings.append(f"{stage_name} attempt {attempt}: invalid_json")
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
    raise ValueError(f"{stage_name} failed to produce a valid {model_cls.__name__} JSON.")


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
                srs.common_error_handling.strip() or "各入口统一捕获异常并按操作类型返回标准失败提示，写操作异常时自动回滚事务。",
                "",
            ]
        )
        if srs.folded_boilerplate_rule_ids:
            folded = ", ".join(f"`{r}`" for r in srs.folded_boilerplate_rule_ids)
            lines.append(f"> 已折叠通用入口兜底规则：{folded}")
            lines.append("")
        sec_num += 1

    branch_labels = {
        "main_flow": "主流程",
        "exception_guard": "异常/拦截",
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
                b_tag = branch_labels.get(r.branch_type, r.branch_type)
                act_str = ", ".join(f"`{a}`" for a in r.action_ids) or "-"
                src_str = ", ".join(f"`{rid}`" for rid in r.source_rule_ids) or "-"
                # Deterministically attach verified anchors from ledger by source_rule_ids
                anchors: List[EvidenceAnchor] = []
                for rid in r.source_rule_ids:
                    if raw_r := rule_by_id.get(rid):
                        anchors.extend(raw_r.anchors)
                anc_part = f" · 证据: {_format_anchors(anchors[:3])}" if anchors else ""
                lines.append(
                    f"- **`{r.spec_id}` {r.title}** [{b_tag}]（动作: {act_str} · 溯源: {src_str}{anc_part}）："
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
        lines.extend([f"**用例编排说明**：{tests.design_notes.strip()}", ""])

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
        steps_str = "<br>".join(
            _md_cell(s if s.lstrip()[:2].endswith(".") else f"{i}. {s}")
            for i, s in enumerate(c.steps, start=1)
        ) or "-"
        exp_str = "<br>".join(_md_cell(f"- {e}") for e in c.expected_results) or "-"
        rids = ", ".join(f"`{r}`" for r in c.source_rule_ids) or "-"
        lines.append(
            f"| `{c.case_id}` | {c.priority} | {_md_cell(c.module_group)} | "
            f"{type_labels.get(c.case_type, c.case_type)} | {_md_cell(c.title)} | "
            f"{_md_cell(act_str)} | {_md_cell(c.precondition)} | {steps_str} | {exp_str} | {rids} |"
        )

    lines.append("")
    return "\n".join(lines)


def project_srs_with_llm(
    ledger: PageRuleLedger,
    provider: IModelProvider,
    *,
    max_retries: int = 2,
) -> Tuple[ProjectedSrsDocument, List[str]]:
    """Run tool-less S4 SRS business-view projection with schema + provenance self-correction."""
    sys_p, usr_p = build_s4_srs_prompts(ledger)
    return _run_toolless_structured_projection(
        stage_name="POC_S4_SRS",
        sys_prompt=sys_p,
        user_prompt=usr_p,
        model_cls=ProjectedSrsDocument,
        field_examples=_SRS_TEMPLATE_EXAMPLES,
        provider=provider,
        provenance_checker=lambda doc: _check_srs_provenance(ledger, doc),
        max_retries=max_retries,
    )


def project_tests_with_llm(
    ledger: PageRuleLedger,
    provider: IModelProvider,
    *,
    max_retries: int = 2,
) -> Tuple[ProjectedTestSuite, List[str]]:
    """Run tool-less S4 QA black-box test-suite projection with schema + provenance self-correction."""
    sys_p, usr_p = build_s4_tests_prompts(ledger)
    return _run_toolless_structured_projection(
        stage_name="POC_S4_TESTS",
        sys_prompt=sys_p,
        user_prompt=usr_p,
        model_cls=ProjectedTestSuite,
        field_examples=_TESTS_TEMPLATE_EXAMPLES,
        provider=provider,
        provenance_checker=lambda suite: _check_tests_provenance(ledger, suite),
        max_retries=max_retries,
    )


def project_ledger_with_llm(
    ledger: PageRuleLedger,
    provider: IModelProvider,
    *,
    max_retries: int = 2,
    concurrent: bool = True,
) -> S4ProjectionBundle:
    """Execute lightweight tool-less S4 dual-view projection + deterministic provenance gate."""
    if concurrent:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_srs = pool.submit(project_srs_with_llm, ledger, provider, max_retries=max_retries)
            f_tests = pool.submit(project_tests_with_llm, ledger, provider, max_retries=max_retries)
            srs, srs_warns = f_srs.result()
            tests, test_warns = f_tests.result()
    else:
        srs, srs_warns = project_srs_with_llm(ledger, provider, max_retries=max_retries)
        tests, test_warns = project_tests_with_llm(ledger, provider, max_retries=max_retries)

    report = validate_s4_projection(
        ledger, srs, tests, warnings=[*srs_warns, *test_warns]
    )
    return S4ProjectionBundle(
        srs=srs,
        tests=tests,
        report=report,
        srs_markdown=render_projected_srs_markdown(ledger, srs, report=report),
        tests_markdown=render_projected_tests_markdown(ledger, tests, report=report),
    )
