from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Tuple

from .schema import BehaviorUnit, EvidenceAnchor, PageRuleLedger, RuleAtom


def _format_anchors(anchors: List[EvidenceAnchor]) -> str:
    if not anchors:
        return "（无锚点）"
    parts = [f"`{a.file_path}:{a.start_line}-{a.end_line}`" for a in anchors]
    return ", ".join(dict.fromkeys(parts))


def render_srs_markdown(ledger: PageRuleLedger) -> str:
    """Deterministically project a validated PageRuleLedger into a structured SRS view."""
    lines: List[str] = [
        f"# {ledger.page_title} — 功能规格说明（SRS 视图）",
        "",
        f"> **Entry ID**: `{ledger.entry_id}` | **业务动作数**: {len(ledger.behaviors)} | **规则原子数**: {len(ledger.rules)}",
        "",
    ]

    if ledger.shared_contexts:
        lines.extend([
            "## 1. 页面级共享上下文与联动说明",
            "",
            "| ID | 名称 | 类型 | 说明 | 数据字典 | 源码锚点 |",
            "| :--- | :--- | :--- | :--- | :--- | :--- |",
        ])
        for ctx in ledger.shared_contexts:
            lines.append(
                f"| `{ctx.context_id}` | {ctx.name} | `{ctx.kind}` | {ctx.summary} | "
                f"{ctx.dict_code or '-'} | {_format_anchors(ctx.anchors)} |"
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
        lines.extend([
            f"## {g_idx}. {group_name}",
            "",
            "### 交互动作与接口清单",
            "",
            "| 动作 ID | 动作名称 | 触发方式 | UI 文案 | 写操作 | 关联接口 | 关联表 |",
            "| :--- | :--- | :--- | :--- | :---: | :--- | :--- |",
        ])
        for b in behaviors:
            apis = ", ".join(f"`{ep}`" for ep in b.api_endpoints) or "-"
            tables = ", ".join(f"`{t}`" for t in b.affected_tables) or "-"
            lines.append(
                f"| `{b.action_id}` | {b.name} | `{b.trigger_type}` | {b.ui_label or '-'} | "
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
    # Pack positive rules into 1 E2E case per action; add targeted negative cases with a cap.
    low = max(4, min(action_floor + max(1, len(neg_rules) // 2), 20))
    high = max(low + 2, min(action_floor + len(neg_rules), 28))
    return low, high


def build_test_scenarios(ledger: PageRuleLedger) -> List[Dict[str, Any]]:
    """Build deduplicated, action-complete, rule-packed test scenarios from a ledger."""
    scenarios: List[Dict[str, Any]] = []
    behavior_map = {b.action_id: b for b in ledger.behaviors}
    rules_by_action: Dict[str, List[RuleAtom]] = defaultdict(list)
    for r in ledger.rules:
        for aid in r.action_ids:
            rules_by_action[aid].append(r)

    case_idx = 1

    # 1. Every BehaviorUnit gets 1 core positive E2E case packing all positive rules for that action.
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

    # 2. Negative/guard rules become targeted exception cases (deduplicated across shared actions).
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
    """Project a validated PageRuleLedger into a concise, auditable test suite Markdown."""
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
            f"| `{s['case_id']}` | {s['type']} | {s['ui_label']} (`{s['action_id']}`) | "
            f"{rids} | {s['precondition']} | {s['steps']} | {s['expected']} |"
        )

    lines.append("")
    return "\n".join(lines)
