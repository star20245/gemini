from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from case_builder.agent.ledger import SourceLedger
from case_builder.llm.provider import IModelProvider, llm_call_stage
from case_builder.llm.schema import (
    format_validation_error,
    parse_model_list_resilient,
    render_pydantic_prompt_template,
)
from case_builder.utils import render_numbered_lines
from case_builder.workspace.repo_index import RepoIndex

from .schema import BehaviorPlan, BehaviorUnit, FactIndex, SharedContextAtom


class DecomposeDiagnostics(BaseModel):
    """Explicit S1 telemetry so validation retries and coverage gaps stay visible without silent heuristics."""

    llm_behaviors_count: int = 0
    auto_filled_count: int = 0
    llm_shared_contexts_count: int = 0
    total_endpoints: int = 0
    covered_endpoints_by_llm: int = 0
    format_retries: int = 0
    used_schema_fallback: bool = False
    warnings: List[str] = Field(default_factory=list)


# Literal enums (kind / trigger_type / anchors[].tier) are rendered automatically
# from Pydantic model definitions by render_pydantic_prompt_template().
_BEHAVIOR_PLAN_EXAMPLES: Dict[str, Any] = {
    "entry_id": "entry_id",
    "page_title": "页面标题",
    "shared_contexts[].context_id": "CTX_01",
    "shared_contexts[].name": "共享上下文名称",
    "shared_contexts[].summary": "共享状态或联动说明",
    "shared_contexts[].anchors[].file_path": "相对路径",
    "behaviors[].action_id": "ACT_01",
    "behaviors[].module_group": "模块分组名",
    "behaviors[].name": "业务动作名称",
    "behaviors[].ui_label": "按钮或操作文案",
    "behaviors[].is_write_op": True,
    "behaviors[].inputs": ["参数或字段"],
    "behaviors[].outputs": ["返回或结果"],
    "behaviors[].api_endpoints": ["POST /path"],
    "behaviors[].affected_tables": [],
    "behaviors[].shared_context_refs": ["CTX_01"],
    "behaviors[].anchors[].file_path": "相对路径",
}


def render_behavior_plan_template() -> str:
    """Render exact BehaviorPlan JSON template with Literal enums sourced directly from Pydantic."""
    return render_pydantic_prompt_template(
        BehaviorPlan,
        field_examples=_BEHAVIOR_PLAN_EXAMPLES,
        indent=2,
    )


def _compact_assistant_msg(content: str, limit: int = 2400) -> Dict[str, Any]:
    txt = (content or "").strip()
    if len(txt) > limit:
        txt = txt[:limit] + "\n... [内容过长已折叠]"
    return {"role": "assistant", "content": txt or "[空响应]"}


def parse_behavior_plan_resilient(
    raw_dict: Dict[str, Any], fact_index: FactIndex
) -> Tuple[BehaviorPlan, List[str]]:
    """Validate BehaviorPlan strictly against schema; salvage only valid items on partial list failure."""
    warnings: List[str] = []
    try:
        plan = BehaviorPlan.model_validate(raw_dict)
    except Exception as exc:
        warnings.append(f"schema_validation_failed: {str(exc).splitlines()[0][:160]}")
        parsed_ctxs = parse_model_list_resilient(
            raw_dict.get("shared_contexts") if isinstance(raw_dict.get("shared_contexts"), list) else [],
            SharedContextAtom,
            field_name="shared_contexts",
        )
        parsed_beh = parse_model_list_resilient(
            raw_dict.get("behaviors") if isinstance(raw_dict.get("behaviors"), list) else [],
            BehaviorUnit,
            field_name="behaviors",
        )
        if parsed_ctxs.errors:
            warnings.extend(parsed_ctxs.errors[:3])
        if parsed_beh.errors:
            warnings.extend(parsed_beh.errors[:5])
        plan = BehaviorPlan(
            entry_id=fact_index.entry_id,
            page_title=fact_index.page_title,
            shared_contexts=parsed_ctxs.valid_items,
            behaviors=parsed_beh.valid_items,
        )

    dedup_ctxs: List[SharedContextAtom] = []
    seen_ctx = set()
    for c in plan.shared_contexts:
        if c.context_id not in seen_ctx:
            seen_ctx.add(c.context_id)
            dedup_ctxs.append(c)

    return (
        BehaviorPlan(
            entry_id=fact_index.entry_id,
            page_title=fact_index.page_title,
            shared_contexts=dedup_ctxs,
            behaviors=list(plan.behaviors),
        ),
        warnings,
    )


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

    plan_template = render_behavior_plan_template()
    system_prompt = (
        "你是软件架构与需求分析专家，负责【阶段 S1：业务动作拆解】。\n"
        "请阅读前端页面源码与轻量后端接口表，完成两件事：\n"
        "1. 提炼页面级共享状态与上下文（shared_contexts，如全局策略变量、树联动参数、公共权限/字典）。\n"
        "2. 将页面交互控件与后端接口聚合为清晰的独立业务动作列表（behaviors: BehaviorUnit[]）。\n"
        "硬性约束：\n"
        "- 每个后端接口（METHOD /path）必须准确归属到至少一个 BehaviorUnit 的 `api_endpoints` 中，禁止遗漏。\n"
        "- 每个独立操作按钮/行操作应有清晰的 `BehaviorUnit`（填准 `ui_label` 与 `trigger_type`）。\n"
        "- 适度聚合同类子流操作，避免无意义的 1 接口 1 动作碎片化。\n"
        "- 本阶段**不需要**编造后端业务规则（`RuleAtom` 留给 S2 按需取证阶段）。\n"
        "- 仅输出合法的 BehaviorPlan JSON，必须严格使用以下字段名与枚举取值：\n"
        f"```json\n{plan_template}\n```"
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


def ensure_behavior_coverage_with_diagnostics(
    plan: BehaviorPlan,
    fact_index: FactIndex,
    *,
    warnings: Optional[List[str]] = None,
    format_retries: int = 0,
    used_schema_fallback: bool = False,
) -> Tuple[BehaviorPlan, DecomposeDiagnostics]:
    """Deterministic S1 coverage guard + explicit diagnostics."""
    diag_warnings = list(warnings or [])
    llm_behaviors_count = len(plan.behaviors)
    llm_ctx_count = len(plan.shared_contexts)

    canonical_keys = [f"{ep.method} {ep.path}" for ep in fact_index.endpoints]
    canonical_set = set(canonical_keys)
    covered_apis = {
        ep.strip()
        for b in plan.behaviors
        for ep in b.api_endpoints
        if ep.strip() in canonical_set
    }
    covered_by_llm_count = len(covered_apis)

    existing_ids = {b.action_id for b in plan.behaviors}
    behaviors = list(plan.behaviors)
    auto_idx = 1
    auto_filled_count = 0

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
        auto_filled_count += 1

    if auto_filled_count > 0:
        diag_warnings.append(
            f"auto_filled {auto_filled_count}/{len(canonical_keys)} uncovered endpoints via ACT_AUTO_*"
        )

    diagnostics = DecomposeDiagnostics(
        llm_behaviors_count=llm_behaviors_count,
        auto_filled_count=auto_filled_count,
        llm_shared_contexts_count=llm_ctx_count,
        total_endpoints=len(canonical_keys),
        covered_endpoints_by_llm=covered_by_llm_count,
        format_retries=format_retries,
        used_schema_fallback=used_schema_fallback,
        warnings=diag_warnings,
    )
    return (
        BehaviorPlan(
            entry_id=fact_index.entry_id,
            page_title=fact_index.page_title,
            shared_contexts=list(plan.shared_contexts),
            behaviors=behaviors,
        ),
        diagnostics,
    )


def ensure_behavior_coverage(
    plan: BehaviorPlan,
    fact_index: FactIndex,
) -> BehaviorPlan:
    """Deterministic S1 guard: attach any endpoint missed by the LLM so S2 never drops APIs."""
    guarded, _ = ensure_behavior_coverage_with_diagnostics(plan, fact_index)
    return guarded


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


def decompose_behaviors_with_diagnostics(
    fact_index: FactIndex,
    project_root: Path,
    provider: IModelProvider,
    *,
    client_root: Optional[Path] = None,
    repo_index: Optional[RepoIndex] = None,
    frontend_char_budget: int = 28_000,
    max_format_retries: int = 2,
) -> Tuple[BehaviorPlan, DecomposeDiagnostics]:
    """Execute S1 decomposition with strict Pydantic validation and error-feedback self-correction."""
    sys_p, usr_p = build_decompose_prompts(
        fact_index,
        project_root,
        client_root=client_root,
        repo_index=repo_index,
        frontend_char_budget=frontend_char_budget,
    )
    plan_template = render_behavior_plan_template()
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": sys_p},
        {"role": "user", "content": usr_p},
    ]

    warnings: List[str] = []
    used_schema_fallback = False
    use_schema = True
    disable_reasoning_next = False
    format_retries = 0
    plan: Optional[BehaviorPlan] = None
    last_raw_dict: Optional[Dict[str, Any]] = None
    max_attempts = max_format_retries + 2

    with llm_call_stage("POC_S1_DECOMPOSE"):
        for attempt in range(1, max_attempts + 1):
            effort = "none" if disable_reasoning_next else None
            disable_reasoning_next = False
            try:
                turn = provider.chat_turn(
                    messages,
                    temperature=0.0,
                    max_tokens=8192,
                    reasoning_effort=effort,
                    response_schema=BehaviorPlan if use_schema else None,
                )
            except Exception as schema_exc:
                if use_schema:
                    used_schema_fallback = True
                    use_schema = False
                    warnings.append(
                        f"schema_mode_exception: {str(schema_exc).splitlines()[0][:160]}"
                    )
                    continue
                raise

            if turn.truncated:
                format_retries += 1
                disable_reasoning_next = True
                warnings.append(f"attempt {attempt}: truncated")
                if format_retries > max_format_retries:
                    break
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "上一轮输出因触及长度上限被截断，请精简描述并直接输出完整合法的 BehaviorPlan JSON。"
                        ),
                    }
                )
                continue

            if isinstance(turn.parsed_dict, dict):
                last_raw_dict = turn.parsed_dict
                try:
                    validated = BehaviorPlan.model_validate(turn.parsed_dict)
                    dedup_ctxs: List[SharedContextAtom] = []
                    seen_ctx = set()
                    for c in validated.shared_contexts:
                        if c.context_id not in seen_ctx:
                            seen_ctx.add(c.context_id)
                            dedup_ctxs.append(c)
                    plan = BehaviorPlan(
                        entry_id=fact_index.entry_id,
                        page_title=fact_index.page_title,
                        shared_contexts=dedup_ctxs,
                        behaviors=list(validated.behaviors),
                    )
                    break
                except Exception as exc:
                    err_msg = format_validation_error(
                        exc,
                        raw_data=turn.parsed_dict,
                        root_model=BehaviorPlan,
                        max_groups=6,
                        max_chars=800,
                    )
                    warnings.append(f"attempt {attempt} validation_error: {err_msg}")
                    format_retries += 1
                    if format_retries > max_format_retries:
                        break
                    messages.append(_compact_assistant_msg(turn.content))
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                f"### [JSON Schema 校验失败 - 请仅修正以下字段并输出完整合法的 BehaviorPlan JSON]\n"
                                f"{err_msg}\n\n"
                                f"请严格对照标准字段名与枚举取值：\n```json\n{plan_template}\n```"
                            ),
                        }
                    )
                    continue

            format_retries += 1
            warnings.append(f"attempt {attempt}: invalid_json")
            if format_retries > max_format_retries:
                break
            messages.append(_compact_assistant_msg(turn.content))
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "输出不是合法 JSON 对象，请直接输出以 `{` 开头、以 `}` 结尾的 BehaviorPlan JSON：\n"
                        f"```json\n{plan_template}\n```"
                    ),
                }
            )

    if plan is None:
        if last_raw_dict is not None:
            plan, salvage_warns = parse_behavior_plan_resilient(last_raw_dict, fact_index)
            warnings.extend(salvage_warns)
        else:
            raise ValueError("S1 decompose failed to produce a valid JSON object from LLM.")

    return ensure_behavior_coverage_with_diagnostics(
        plan,
        fact_index,
        warnings=warnings,
        format_retries=format_retries,
        used_schema_fallback=used_schema_fallback,
    )


def decompose_behaviors(
    fact_index: FactIndex,
    project_root: Path,
    provider: IModelProvider,
    *,
    client_root: Optional[Path] = None,
    repo_index: Optional[RepoIndex] = None,
    frontend_char_budget: int = 28_000,
    max_format_retries: int = 2,
) -> BehaviorPlan:
    """Execute S1: decompose a page into BehaviorUnits + SharedContextAtoms with coverage guard."""
    plan, _ = decompose_behaviors_with_diagnostics(
        fact_index,
        project_root,
        provider,
        client_root=client_root,
        repo_index=repo_index,
        frontend_char_budget=frontend_char_budget,
        max_format_retries=max_format_retries,
    )
    return plan
