from __future__ import annotations

import json
import re
from typing import Callable, Dict, List, Tuple

from .navigator import CodeNavigator
from .schema import BehaviorPlan, BehaviorUnit, FactIndex

ChatCallable = Callable[[List[Dict[str, str]]], str]


def _extract_json_payload(raw: str) -> str:
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    if fence:
        return fence.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        return text[start : end + 1]
    return text


def build_decompose_prompts(
    fact_index: FactIndex,
    navigator: CodeNavigator,
    *,
    frontend_char_budget: int = 28_000,
) -> Tuple[str, str]:
    """S1: Build compact prompts to decompose frontend + endpoint table into BehaviorUnits."""
    fe_nav = navigator.fork_for_action(
        max_read_chars=frontend_char_budget,
        max_lines_per_call=300,
    )
    fe_blocks: List[str] = []
    for ref in fact_index.frontend_files:
        if fe_nav.remaining_chars < 120:
            break
        end_ln = ref.end_line if ref.end_line >= ref.start_line else ref.start_line + 299
        snippet = fe_nav.read_code_lines(ref.file_path, ref.start_line, end_ln)
        if not snippet.startswith("[ERROR]"):
            fe_blocks.append(f"### 前端文件: {ref.file_path} ({ref.role})\n```\n{snippet}\n```")

    ep_lines: List[str] = []
    for i, ep in enumerate(fact_index.endpoints, start=1):
        kind = "WRITE" if ep.is_write_op else "READ"
        callsites = f" | 前端调用点: {', '.join(ep.frontend_call_sites)}" if ep.frontend_call_sites else ""
        entry_loc = f"{ep.entry_file}:{ep.entry_start_line}" if ep.entry_file else "未定位"
        ep_lines.append(
            f"{i:2d}. [{kind}] `{ep.method} {ep.path}` -> 后端入口 `{ep.entry_symbol or 'entry'}` ({entry_loc}){callsites}"
        )

    system_prompt = (
        "你是软件架构与需求分析专家，负责【阶段 S1：业务动作拆解】。\n"
        "请阅读前端页面源码与轻量后端接口表，完成两件事：\n"
        "1. 提炼页面级共享状态与上下文（shared_contexts，如全局策略变量、树联动参数、公共权限/字典）。\n"
        "2. 将页面所有交互控件（按钮、行操作、表单提交、列表筛选、树事件）与后端接口聚合成清晰的独立业务动作列表（behaviors: BehaviorUnit[]）。\n"
        "硬性约束：\n"
        "- 每个后端接口（METHOD /path）必须且准确归属到至少一个 BehaviorUnit 的 api_endpoints 中，禁止遗漏。\n"
        "- 每个独立操作按钮/行操作应有清晰的 BehaviorUnit（填准 ui_label 与 trigger_type）。\n"
        "- 本阶段**不需要**编造后端业务规则（RuleAtom 留给 S2 按需取证阶段）。\n"
        "- 仅输出合法的 BehaviorPlan JSON（包含 entry_id, page_title, shared_contexts, behaviors）。"
    )

    user_prompt = (
        f"## 页面元信息\n"
        f"- entry_id: {fact_index.entry_id}\n"
        f"- page_title: {fact_index.page_title}\n\n"
        f"## 静态识别的前端动作线索\n"
        f"{json.dumps(fact_index.frontend_actions, ensure_ascii=False, indent=2)}\n\n"
        f"## 轻量后端接口入口表（共 {len(fact_index.endpoints)} 条，未预展开调用树）\n"
        + ("\n".join(ep_lines) if ep_lines else "（无匹配后端接口）")
        + "\n\n## 前端页面源码\n"
        + ("\n\n".join(fe_blocks) if fe_blocks else "（未读取到前端源码文件）")
    )
    return system_prompt, user_prompt


def ensure_behavior_coverage(
    plan: BehaviorPlan,
    fact_index: FactIndex,
) -> BehaviorPlan:
    """Deterministic S1 guard: attach any endpoint missed by the LLM so S2 never drops APIs."""
    covered_apis = {ep.strip() for b in plan.behaviors for ep in b.api_endpoints}
    existing_ids = {b.action_id for b in plan.behaviors}
    behaviors = list(plan.behaviors)
    auto_idx = 1

    for ep in fact_index.endpoints:
        key = f"{ep.method} {ep.path}"
        if key in covered_apis:
            continue
        while f"ACT_AUTO_{auto_idx:02d}" in existing_ids:
            auto_idx += 1
        aid = f"ACT_AUTO_{auto_idx:02d}"
        existing_ids.add(aid)
        tail = ep.path.rstrip("/").split("/")[-1] or ep.entry_symbol or aid
        behaviors.append(
            BehaviorUnit(
                action_id=aid,
                module_group="未分组补充动作",
                name=f"接口动作：{tail}",
                trigger_type="button" if ep.is_write_op else "filter_query",
                ui_label=None,
                is_write_op=ep.is_write_op,
                api_endpoints=[key],
                affected_tables=list(ep.tables),
            )
        )
        covered_apis.add(key)

    return BehaviorPlan(
        entry_id=fact_index.entry_id,
        page_title=fact_index.page_title,
        shared_contexts=list(plan.shared_contexts),
        behaviors=behaviors,
    )


def build_fallback_behavior_plan(fact_index: FactIndex) -> BehaviorPlan:
    """0-LLM fallback plan: 1 BehaviorUnit per endpoint (useful for single-action S2 testing)."""
    behaviors: List[BehaviorUnit] = []
    for idx, ep in enumerate(fact_index.endpoints, start=1):
        tail = ep.path.rstrip("/").split("/")[-1] or ep.entry_symbol or f"ep_{idx}"
        behaviors.append(
            BehaviorUnit(
                action_id=f"ACT_{idx:02d}",
                module_group="写操作" if ep.is_write_op else "查询与展示",
                name=tail,
                trigger_type="button" if ep.is_write_op else "filter_query",
                ui_label=None,
                is_write_op=ep.is_write_op,
                api_endpoints=[f"{ep.method} {ep.path}"],
                affected_tables=list(ep.tables),
            )
        )
    return BehaviorPlan(
        entry_id=fact_index.entry_id,
        page_title=fact_index.page_title,
        shared_contexts=[],
        behaviors=behaviors,
    )


def decompose_behaviors(
    fact_index: FactIndex,
    navigator: CodeNavigator,
    chat_fn: ChatCallable,
    *,
    frontend_char_budget: int = 28_000,
) -> BehaviorPlan:
    """Execute S1: decompose a page into BehaviorUnits + SharedContextAtoms with coverage guard."""
    sys_p, usr_p = build_decompose_prompts(
        fact_index, navigator, frontend_char_budget=frontend_char_budget
    )
    raw = chat_fn(
        [
            {"role": "system", "content": sys_p},
            {"role": "user", "content": usr_p},
        ]
    )
    plan = BehaviorPlan.model_validate_json(_extract_json_payload(raw))
    return ensure_behavior_coverage(plan, fact_index)
