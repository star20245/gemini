from __future__ import annotations

import json
from pathlib import Path
from typing import List, Optional, Tuple

from case_builder.agent.ledger import SourceLedger
from case_builder.llm.provider import IModelProvider, llm_call_stage
from case_builder.utils import render_numbered_lines
from case_builder.workspace.repo_index import RepoIndex

from .schema import BehaviorPlan, BehaviorUnit, FactIndex


def build_decompose_prompts(
    fact_index: FactIndex,
    project_root: Path,
    *,
    client_root: Optional[Path] = None,
    repo_index: Optional[RepoIndex] = None,
    frontend_char_budget: int = 28_000,
) -> Tuple[str, str]:
    """S1: Build compact prompts from frontend source + lightweight endpoint table."""
    proj = project_root.resolve()
    cli = client_root.resolve() if client_root else proj
    ridx = repo_index or RepoIndex(str(proj))
    ledger = SourceLedger(str(proj), str(cli), repo_index=ridx)

    fe_blocks: List[str] = []
    used_chars = 0
    for ref in fact_index.frontend_files:
        remaining = frontend_char_budget - used_chars
        if remaining < 200:
            break
        abs_p = ledger.safe_resolve(ref.file_path)
        if not abs_p:
            continue
        lines = ridx.read_lines(abs_p)
        if not lines:
            continue
        s = max(1, ref.start_line)
        e = min(len(lines), ref.end_line) if ref.end_line >= s else min(len(lines), s + 299)
        rendered, actual_end, _ = render_numbered_lines(
            lines,
            start_line=s,
            end_line=e,
            char_budget=min(remaining, 10_000),
            truncation_hint="// ... (前端片段达预算截断)",
        )
        if rendered:
            fe_blocks.append(
                f"### 前端文件: {ref.file_path} (L{s}-L{actual_end}, {ref.role})\n```\n{rendered}\n```"
            )
            used_chars += len(rendered)

    ep_lines: List[str] = []
    for i, ep in enumerate(fact_index.endpoints, start=1):
        kind = "WRITE" if ep.is_write_op else "READ"
        callsites = (
            f" | 前端调用点: {', '.join(ep.frontend_call_sites)}"
            if ep.frontend_call_sites
            else ""
        )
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
        "- 每个后端接口（METHOD /path）必须准确归属到至少一个 BehaviorUnit 的 api_endpoints 中，禁止遗漏。\n"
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
                affected_tables=[],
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
                affected_tables=[],
            )
        )
    return BehaviorPlan(
        entry_id=fact_index.entry_id,
        page_title=fact_index.page_title,
        shared_contexts=[],
        behaviors=behaviors,
    )


def _decompose_with_provider(
    fact_index: FactIndex,
    project_root: Path,
    provider: IModelProvider,
    *,
    client_root: Optional[Path] = None,
    repo_index: Optional[RepoIndex] = None,
    frontend_char_budget: int = 28_000,
) -> BehaviorPlan:
    """Try structured JSON output first; fall back to chat_turn + JSON extraction for gateways/models
    that reject or struggle with response_format.json_schema."""
    sys_p, usr_p = build_decompose_prompts(
        fact_index,
        project_root,
        client_root=client_root,
        repo_index=repo_index,
        frontend_char_budget=frontend_char_budget,
    )
    with llm_call_stage("POC_S1_DECOMPOSE"):
        try:
            return provider.generate_structured_json(
                sys_p,
                usr_p,
                BehaviorPlan,
                temperature=0.0,
                max_tokens=8192,
            )
        except Exception:
            turn = provider.chat_turn(
                [
                    {"role": "system", "content": sys_p},
                    {"role": "user", "content": usr_p},
                ],
                temperature=0.0,
                max_tokens=8192,
                response_schema=None,
            )
            if isinstance(turn.parsed_dict, dict):
                return BehaviorPlan.model_validate(turn.parsed_dict)
            raise


def decompose_behaviors(
    fact_index: FactIndex,
    project_root: Path,
    provider: IModelProvider,
    *,
    client_root: Optional[Path] = None,
    repo_index: Optional[RepoIndex] = None,
    frontend_char_budget: int = 28_000,
) -> BehaviorPlan:
    """Execute S1: decompose a page into BehaviorUnits + SharedContextAtoms with coverage guard."""
    plan = _decompose_with_provider(
        fact_index,
        project_root,
        provider,
        client_root=client_root,
        repo_index=repo_index,
        frontend_char_budget=frontend_char_budget,
    )
    return ensure_behavior_coverage(plan, fact_index)
