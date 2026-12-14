from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from pydantic import BaseModel, Field

from case_builder.llm.provider import IModelProvider, llm_call_stage
from case_builder.llm.schema import (
    format_validation_error,
    parse_model_list_resilient,
    render_pydantic_prompt_template,
)

from .gate import merge_ranges
from .schema import (
    ActionEvidenceResult,
    ActionPullTrace,
    BehaviorPlan,
    BehaviorUnit,
    EndpointEntry,
    EvidenceAnchor,
    FactIndex,
    FrontendSourceRef,
    RuleAtom,
    SharedContextAtom,
)

_PLAN_TEMPLATE_EXAMPLES: Dict[str, Any] = {
    "entry_id": "page_entry_id",
    "page_title": "页面名称",
    "shared_contexts[].context_id": "CTX_01",
    "shared_contexts[].name": "页面级共享上下文名称",
    "shared_contexts[].summary": "跨动作共享的状态/枚举/权限/联动说明",
    "behaviors[].action_id": "ACT_01",
    "behaviors[].module_group": "模块分组名称",
    "behaviors[].name": "面向业务的动作名称（不含底层框架或变量标识）",
    "behaviors[].ui_label": "界面控件文案（纯前端独立组件或视图切换可填 api_endpoints=[]）",
    "behaviors[].is_write_op": True,
    "behaviors[].inputs": ["参数或输入要素"],
    "behaviors[].outputs": ["返回或反馈"],
    "behaviors[].api_endpoints": ["POST /path/to/api"],
    "behaviors[].shared_context_refs": ["CTX_01"],
}


class FrontendRuleBatchOutput(BaseModel):
    """Structured output schema for Step S1b (frontend rules for a bounded batch of behaviors).

    S1a owns the BehaviorPlan as the single source of truth; S1b only attaches frontend rules
    and shared contexts to existing behaviors so concurrent batches cannot invent duplicate UI actions.
    """

    rules: List[RuleAtom] = Field(default_factory=list)
    new_shared_contexts: List[SharedContextAtom] = Field(default_factory=list)


# NOTE: Do NOT override Literal enum fields (category, tier, kind) here so
# render_pydantic_prompt_template renders all valid enum literals natively from Pydantic.
_FE_BATCH_TEMPLATE_EXAMPLES: Dict[str, Any] = {
    "rules[].rule_id": "FE_R1",
    "rules[].action_ids": ["ACT_01"],
    "rules[].condition": "前端触发或校验条件（语义自包含，不引用临时编号）",
    "rules[].constraint_or_logic": "前端校验/状态/交互/防重/回退约束",
    "rules[].outcome": "前端提示/弹窗/跳转/请求或状态变化",
    "rules[].is_negative_branch": True,
    "rules[].shared_context_refs": ["CTX_01"],
    "rules[].anchors[].file_path": "相对路径/前端文件",
    "rules[].anchors[].start_line": 10,
    "rules[].anchors[].end_line": 20,
    "rules[].anchors[].symbol": "handler_or_rule_key",
    "new_shared_contexts[].context_id": "NEW_CTX_01",
    "new_shared_contexts[].name": "跨多动作共享的前端上下文",
    "new_shared_contexts[].summary": "说明",
}


class DecomposeDiagnostics(BaseModel):
    llm_behaviors_count: int = 0
    covered_endpoints_by_llm: int = 0
    total_endpoints: int = 0
    auto_filled_count: int = 0
    format_retries: int = 0
    coverage_retries: int = 0
    used_schema_fallback: bool = False
    warnings: List[str] = Field(default_factory=list)


@dataclass
class FrontendPrefixBundle:
    """Immutable full-page frontend prefix + exact observed ranges per file."""

    prefix_text: str
    observed_ranges: Dict[str, List[Tuple[int, int]]]
    file_count: int
    total_lines: int
    total_chars: int
    truncated_files: List[str] = field(default_factory=list)


def _norm_rel(fp: str) -> str:
    return (fp or "").replace("\\", "/").lstrip("./")


def _resolve_frontend_file(
    rel_path: str,
    repo_root: Path,
    client_root: Optional[Path] = None,
) -> Optional[Path]:
    clean = _norm_rel(rel_path)
    if not clean:
        return None
    roots: List[Path] = []
    if client_root is not None:
        roots.append(client_root.resolve())
    roots.append(repo_root.resolve())

    for root in roots:
        cand = (root / clean).resolve()
        try:
            cand.relative_to(root)
        except ValueError:
            pass
        if cand.is_file():
            return cand
        try:
            rel_under_proj = cand.relative_to(repo_root.resolve()).as_posix()
            if client_root is not None and client_root.resolve() != repo_root.resolve():
                try:
                    sub = client_root.resolve().relative_to(repo_root.resolve()).as_posix()
                    if rel_under_proj.startswith(sub + "/"):
                        inner = (client_root.resolve() / rel_under_proj[len(sub) + 1 :]).resolve()
                        if inner.is_file():
                            return inner
                except ValueError:
                    pass
        except ValueError:
            pass
    return None


def _rel_label_for_file(
    abs_path: Path,
    repo_root: Path,
    client_root: Optional[Path] = None,
    fallback_rel: str = "",
) -> str:
    rp = abs_path.resolve()
    if client_root is not None:
        try:
            return rp.relative_to(client_root.resolve()).as_posix()
        except ValueError:
            pass
    try:
        return rp.relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return _norm_rel(fallback_rel) or rp.name


def build_frontend_prefix(
    fact_index: FactIndex,
    repo_root: Path,
    *,
    client_root: Optional[Path] = None,
    max_frontend_chars: int = 200_000,
) -> FrontendPrefixBundle:
    """Assemble full-page frontend source with line numbers (no narrow line-window slicing)
    as a deterministic shared prefix and record exact observed line spans per file."""
    seen_files: Set[str] = set()
    file_entries: List[Tuple[str, str, List[str]]] = []
    for ref in fact_index.frontend_files:
        fp = _norm_rel(ref.file_path)
        if not fp or fp in seen_files:
            continue
        resolved = _resolve_frontend_file(fp, repo_root, client_root)
        if resolved is None:
            continue
        seen_files.add(fp)
        label = _rel_label_for_file(resolved, repo_root, client_root, fp)
        lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
        file_entries.append((label, ref.role or "view", lines))

    blocks: List[str] = []
    observed: Dict[str, List[Tuple[int, int]]] = {}
    total_lines = 0
    total_chars = 0
    truncated_files: List[str] = []
    cap = max(4_000, int(max_frontend_chars))

    for label, role, lines in file_entries:
        if not lines:
            continue
        total_lines += len(lines)
        remaining = cap - total_chars
        if remaining <= 200 and blocks:
            truncated_files.append(f"{label} (omitted due to max_frontend_chars)")
            continue

        numbered: List[str] = []
        used_in_file = 0
        kept_end = 0
        for ln, raw in enumerate(lines, start=1):
            row = f"{ln:4d} | {raw}"
            if numbered and total_chars + used_in_file + len(row) + 1 > cap:
                numbered.append("// ... (超过单页前端前缀字符上限，已按行边界截断)")
                truncated_files.append(f"{label}:{kept_end + 1}-{len(lines)}")
                break
            numbered.append(row)
            used_in_file += len(row) + 1
            kept_end = ln

        if kept_end >= 1:
            observed[label] = merge_ranges([*observed.get(label, []), (1, kept_end)])
            body = "\n".join(numbered)
            blk = f"### 前端源码: {label} (role={role}, L1-{kept_end}/{len(lines)})\n```\n{body}\n```"
            blocks.append(blk)
            total_chars += len(blk)

    prefix_text = "\n\n".join(blocks) if blocks else "（无可用前端源码文件）"
    return FrontendPrefixBundle(
        prefix_text=prefix_text,
        observed_ranges=observed,
        file_count=len(blocks),
        total_lines=total_lines,
        total_chars=len(prefix_text),
        truncated_files=truncated_files,
    )


def _format_endpoint_lines(fact_index: FactIndex) -> List[str]:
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
    return ep_lines


def build_decompose_prompts(
    fact_index: FactIndex,
    repo_root: Path,
    *,
    client_root: Optional[Path] = None,
    max_frontend_chars: int = 200_000,
    prefix_bundle: Optional[FrontendPrefixBundle] = None,
) -> Tuple[str, str]:
    """Step S1a: Build prompt over full-page frontend source + lightweight backend endpoint table."""
    bundle = prefix_bundle or build_frontend_prefix(
        fact_index,
        repo_root,
        client_root=client_root,
        max_frontend_chars=max_frontend_chars,
    )
    ep_lines = _format_endpoint_lines(fact_index)
    template = render_pydantic_prompt_template(
        BehaviorPlan,
        field_examples=_PLAN_TEMPLATE_EXAMPLES,
        indent=2,
    )

    system_prompt = (
        "你是软件架构与需求分析专家，负责【阶段 S1a：基于完整前端源码与后端接口表的业务动作拆解】。\n"
        "你是页面 `BehaviorPlan` 的唯一真源，请阅读全量前端页面/组件源码与轻量后端接口表，完成两件事：\n"
        "1. 提炼页面级共享状态与上下文（shared_contexts，如跨动作共享的页面状态、公共筛选/上下文参数、权限守卫、枚举或配置口径）。\n"
        "2. 将页面业务交互与后端接口聚合成清晰、无冗余的独立业务动作列表（behaviors: BehaviorUnit[]）。\n\n"
        "硬性粒度与归属约束：\n"
        "- **后端接口全覆盖且单主归属**：每个后端接口（METHOD /path）必须归属到至少一个 BehaviorUnit，且原则上**仅归属 1 个主 BehaviorUnit**，禁止把同一接口重复挂到多个动作上：\n"
        "  - 共用同一查询接口的多个筛选项、搜索条件、排序与分页切换，必须合并为 **1 个**查询动作；\n"
        "  - 共用同一写接口的新增/编辑、单个/批量操作合并为 **1 个**写动作；\n"
        "  - 组合型前端编排若复用已有独立后端接口，避免重复挂载已独立的原子接口（其编排规则归入对应主动作或组合动作前端规则）。\n"
        "- **纯前端动作粗粒度收敛**：仅对真正独立的视图或组件级纯前端能力（如独立子视图切换、无后端接口的本地交互或跨区域联动能力）拆出 `api_endpoints: []` 的粗粒度动作；**严禁**将单个控件显隐、样式/文案提示、弹窗关闭重置、局部状态刷新拆成独立动作（这些规则会在 S1b 挂载到对应的主动作下）。\n"
        "- **面向业务命名**：`name` 与 `ui_label` 使用产品与测试可读的业务名称，不要出现底层框架映射词、内部变量名或组件绑定标识。\n"
        "- **输出保持精炼**：本阶段不需要产出 RuleAtom，且每个 BehaviorUnit 的 `anchors` 可留空或仅保留 1 个核心触发锚点（详细源码锚点留给 S1b 与 S2 阶段）。\n"
        "- 仅输出合法的 BehaviorPlan JSON，严格遵守以下字段名与枚举取值：\n"
        f"```json\n{template}\n```"
    )

    user_prompt = (
        f"## 页面元信息\n"
        f"- entry_id: {fact_index.entry_id}\n"
        f"- page_title: {fact_index.page_title}\n\n"
        f"## 静态识别的前端动作线索\n"
        f"{json.dumps(fact_index.frontend_actions, ensure_ascii=False, indent=2)}\n\n"
        f"## 轻量后端接口入口表（共 {len(fact_index.endpoints)} 条，未预展开调用树）\n"
        + ("\n".join(ep_lines) if ep_lines else "（无匹配后端接口）")
        + f"\n\n## 全量前端源码（共 {bundle.file_count} 个文件，{bundle.total_lines} 行）\n"
        + bundle.prefix_text
    )
    return system_prompt, user_prompt


def plan_frontend_rule_batches(
    plan: BehaviorPlan,
    fact_index: FactIndex,
    *,
    max_actions_per_batch: int = 8,
) -> List[List[BehaviorUnit]]:
    """Partition plan.behaviors into compact batches (preserving module_group & action order)
    so each S1b LLM call stays well inside output token limits while reusing the identical prefix."""
    cap = max(1, int(max_actions_per_batch))
    if not plan.behaviors:
        return []

    ep_map = {f"{ep.method} {ep.path}": ep for ep in fact_index.endpoints}
    groups: List[Tuple[str, List[BehaviorUnit]]] = []
    group_idx: Dict[str, int] = {}
    for b in plan.behaviors:
        gname = b.module_group or "默认模块"
        if gname not in group_idx:
            group_idx[gname] = len(groups)
            groups.append((gname, []))
        groups[group_idx[gname]][1].append(b)

    batches: List[List[BehaviorUnit]] = []
    cur: List[BehaviorUnit] = []
    for _, b_list in groups:
        for b in b_list:
            if len(cur) >= cap:
                batches.append(cur)
                cur = []
            cur.append(b)
    if cur:
        batches.append(cur)

    covered_eps = {
        ep.strip() for batch in batches for b in batch for ep in b.api_endpoints
    }
    missing_eps = [f"{e.method} {e.path}" for e in fact_index.endpoints if f"{e.method} {e.path}" not in covered_eps]
    if missing_eps and batches:
        for m_ep in missing_eps:
            for b in plan.behaviors:
                if m_ep in b.api_endpoints:
                    for batch in batches:
                        if any(x.action_id == b.action_id for x in batch):
                            break
                    break
            else:
                _ = ep_map.get(m_ep)

    return batches


def build_frontend_extraction_prompts(
    plan: BehaviorPlan,
    fact_index: FactIndex,
    batch_behaviors: List[BehaviorUnit],
    prefix_bundle: FrontendPrefixBundle,
) -> Tuple[str, str]:
    """Step S1b: Build a tool-less extraction prompt sharing the exact immutable frontend prefix
    for a bounded batch of behaviors."""
    ep_map = {f"{ep.method} {ep.path}": ep for ep in fact_index.endpoints}
    all_actions_index = [
        {
            "action_id": b.action_id,
            "module_group": b.module_group,
            "name": b.name,
            "ui_label": b.ui_label,
            "api_endpoints": b.api_endpoints,
        }
        for b in plan.behaviors
    ]
    target_items = []
    for b in batch_behaviors:
        callsites: List[str] = []
        for ep_k in b.api_endpoints:
            ep = ep_map.get(ep_k)
            if ep and ep.frontend_call_sites:
                callsites.extend(ep.frontend_call_sites)
        target_items.append(
            {
                "action_id": b.action_id,
                "module_group": b.module_group,
                "name": b.name,
                "trigger_type": b.trigger_type,
                "ui_label": b.ui_label,
                "is_write_op": b.is_write_op,
                "api_endpoints": b.api_endpoints,
                "frontend_call_sites": callsites,
                "shared_context_refs": b.shared_context_refs,
            }
        )

    ctx_summary = [
        {"context_id": c.context_id, "name": c.name, "kind": c.kind, "summary": c.summary}
        for c in plan.shared_contexts
    ]
    template = render_pydantic_prompt_template(
        FrontendRuleBatchOutput,
        field_examples=_FE_BATCH_TEMPLATE_EXAMPLES,
        indent=2,
    )

    system_prompt = (
        "你是前端需求与交互取证专家，正在执行【阶段 S1b：基于完整前端源码的批量动作前端规则提取】。\n"
        "你没有工具，严禁编造源码中不存在的文件路径、行号、提示文案或编号；**严禁新增动作编号**，只为本批已给定的目标动作提取前端规则。\n\n"
        "提取范围（仅聚焦本批目标动作相关的前端交互逻辑，不提取纯后端逻辑，不重复提取属于其他批次动作的规则）：\n"
        "- 输入与表单约束：必填、格式/范围校验、字段间的动态联动与自动填充、默认值及重置规则\n"
        "- 交互控制与状态守卫：二次确认与弹窗流转、防重提交/加载禁用状态、基于权限或业务状态的控件显隐与拦截\n"
        "- 展示与端侧状态流转：数据格式化/状态映射与提示文案、筛选/排序/本地过滤联动、异步刷新或失败回退处理\n\n"
        "硬性防幻觉与口径纪律：\n"
        "1. 每条 RuleAtom 的 `action_ids` 必须严格取自本批目标动作（`ACT_xx`），且 `anchors` 必须使用 `tier=\"frontend\"` 及本前缀中真实存在的文件与行号。\n"
        "2. 每条规则必须**语义自包含**，禁止在文本中引用 `R1`/`FE_R1`/`BR_xxx` 等临时编号；排除纯样板与无关内部实现标识。\n"
        "3. 仅输出合法的 FrontendRuleBatchOutput JSON：\n"
        f"```json\n{template}\n```"
    )

    user_prompt = (
        f"## 页面: {plan.page_title} (`{plan.entry_id}`)\n\n"
        f"## 已知页面共享上下文\n{json.dumps(ctx_summary, ensure_ascii=False, indent=2)}\n\n"
        f"## 全页动作总览（供区分归属边界）\n{json.dumps(all_actions_index, ensure_ascii=False, indent=2)}\n\n"
        f"## 本批重点提取的目标动作（共 {len(target_items)} 个）\n{json.dumps(target_items, ensure_ascii=False, indent=2)}\n\n"
        f"## 完整前端源码前缀（与同页其他 S1b 批次完全一致，便于命中 KV Prefix Cache）\n"
        + prefix_bundle.prefix_text
    )
    return system_prompt, user_prompt


def _compact_assistant_msg(content: str, limit: int = 2400) -> Dict[str, Any]:
    txt = (content or "").strip()
    if len(txt) > limit:
        txt = txt[:limit] + "\n... [内容过长已折叠]"
    return {"role": "assistant", "content": txt or "[空响应]"}


def _salvage_plan_items(
    raw_dict: Dict[str, Any],
    fact_index: FactIndex,
) -> Optional[BehaviorPlan]:
    """Salvage strictly valid BehaviorUnits & SharedContextAtoms when retries are exhausted."""
    raw_behaviors = raw_dict.get("behaviors")
    if not isinstance(raw_behaviors, list) or not raw_behaviors:
        return None
    parsed_b = parse_model_list_resilient(
        raw_behaviors, BehaviorUnit, field_name="behaviors", max_errors=6
    )
    if not parsed_b.valid_items:
        return None
    valid_ctxs: List[SharedContextAtom] = []
    raw_ctxs = raw_dict.get("shared_contexts")
    if isinstance(raw_ctxs, list) and raw_ctxs:
        parsed_c = parse_model_list_resilient(
            raw_ctxs,
            SharedContextAtom,
            field_name="shared_contexts",
            max_errors=4,
        )
        valid_ctxs = parsed_c.valid_items
    return BehaviorPlan(
        entry_id=fact_index.entry_id,
        page_title=str(raw_dict.get("page_title") or fact_index.page_title),
        shared_contexts=valid_ctxs,
        behaviors=parsed_b.valid_items,
    )


def ensure_behavior_coverage(
    plan: BehaviorPlan,
    fact_index: FactIndex,
) -> Tuple[BehaviorPlan, int]:
    """Deterministic S1 guard: attach any endpoint missed by the LLM so S2 never drops APIs."""
    covered_apis = {ep.strip() for b in plan.behaviors for ep in b.api_endpoints}
    existing_ids = {b.action_id for b in plan.behaviors}
    behaviors = list(plan.behaviors)
    auto_idx = 1
    auto_filled = 0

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
        auto_filled += 1

    guarded = BehaviorPlan(
        entry_id=fact_index.entry_id,
        page_title=fact_index.page_title,
        shared_contexts=list(plan.shared_contexts),
        behaviors=behaviors,
    )
    return guarded, auto_filled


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


def _run_toolless_json_call(
    *,
    stage_name: str,
    sys_prompt: str,
    usr_prompt: str,
    provider: IModelProvider,
    schema_cls: type[BaseModel],
    template_json: str,
    max_retries: int = 2,
    max_tokens: int = 16384,
) -> Tuple[Optional[Dict[str, Any]], int, List[str]]:
    """Execute a tool-less JSON LLM call with schema & truncation self-correction."""
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": usr_prompt},
    ]
    warnings: List[str] = []
    retries = 0
    use_schema = True
    disable_reasoning_next = False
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
                    response_schema=schema_cls if use_schema else None,
                )
            except Exception as exc:
                if use_schema:
                    use_schema = False
                    warnings.append(
                        f"{stage_name} schema_mode_fallback: {str(exc).splitlines()[0][:160]}"
                    )
                    continue
                raise

            if turn.truncated:
                retries += 1
                disable_reasoning_next = True
                warnings.append(f"{stage_name} attempt {attempt}: truncated")
                if retries > max_retries:
                    break
                messages.append(_compact_assistant_msg(turn.content, limit=1200))
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"上一轮输出因触及长度上限被截断，请精简字段措辞并输出完整合法的 {schema_cls.__name__} JSON。"
                        ),
                    }
                )
                continue

            if isinstance(turn.parsed_dict, dict):
                return turn.parsed_dict, retries, warnings

            retries += 1
            warnings.append(f"{stage_name} attempt {attempt}: non_dict_json")
            if retries > max_retries:
                break
            messages.append(_compact_assistant_msg(turn.content))
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"输出不是合法 JSON 对象，请严格按以下 {schema_cls.__name__} 模板输出：\n"
                        f"```json\n{template_json}\n```"
                    ),
                }
            )

    return None, retries, warnings


def decompose_behaviors_with_diagnostics(
    fact_index: FactIndex,
    repo_root: Path,
    provider: IModelProvider,
    *,
    client_root: Optional[Path] = None,
    max_frontend_chars: int = 200_000,
    max_format_retries: int = 2,
    max_coverage_retries: int = 1,
    prefix_bundle: Optional[FrontendPrefixBundle] = None,
) -> Tuple[BehaviorPlan, DecomposeDiagnostics]:
    """Step S1a: Decompose full-page frontend + endpoint index into BehaviorPlan with diagnostics,
    schema self-correction, and bounded missing-endpoint coverage self-correction."""
    bundle = prefix_bundle or build_frontend_prefix(
        fact_index,
        repo_root,
        client_root=client_root,
        max_frontend_chars=max_frontend_chars,
    )
    sys_p, usr_p = build_decompose_prompts(
        fact_index,
        repo_root,
        client_root=client_root,
        max_frontend_chars=max_frontend_chars,
        prefix_bundle=bundle,
    )
    template = render_pydantic_prompt_template(
        BehaviorPlan, field_examples=_PLAN_TEMPLATE_EXAMPLES, indent=2
    )

    diag = DecomposeDiagnostics(total_endpoints=len(fact_index.endpoints))
    if bundle.truncated_files:
        diag.warnings.append(
            f"前端前缀达到字符上限 ({max_frontend_chars})，已截断: {bundle.truncated_files[:5]}"
        )

    all_ep_keys = {f"{ep.method} {ep.path}" for ep in fact_index.endpoints}
    ep_detail_map = {f"{ep.method} {ep.path}": ep for ep in fact_index.endpoints}
    eff_cov_retries = max(0, int(max_coverage_retries))

    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": sys_p},
        {"role": "user", "content": usr_p},
    ]
    use_schema = True
    disable_reasoning_next = False
    last_raw_dict: Optional[Dict[str, Any]] = None
    parsed_plan: Optional[BehaviorPlan] = None
    best_covered_count = -1

    with llm_call_stage("POC_S1A_DECOMPOSE"):
        for attempt in range(1, max_format_retries + eff_cov_retries + 3):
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
                    response_schema=BehaviorPlan if use_schema else None,
                )
            except Exception as exc:
                if use_schema:
                    use_schema = False
                    diag.warnings.append(
                        f"POC_S1A_DECOMPOSE schema_mode_fallback: {str(exc).splitlines()[0][:160]}"
                    )
                    continue
                raise

            if turn.truncated:
                diag.format_retries += 1
                disable_reasoning_next = True
                diag.warnings.append(f"POC_S1A_DECOMPOSE attempt {attempt}: truncated")
                if diag.format_retries > max_format_retries:
                    break
                messages.append(_compact_assistant_msg(turn.content, limit=1200))
                messages.append(
                    {
                        "role": "user",
                        "content": "上一轮输出因触及长度上限被截断，请精简字段措辞（anchors 留空即可）并输出完整合法的 BehaviorPlan JSON。",
                    }
                )
                continue

            if not isinstance(turn.parsed_dict, dict):
                diag.format_retries += 1
                diag.warnings.append(f"POC_S1A_DECOMPOSE attempt {attempt}: non_dict_json")
                if diag.format_retries > max_format_retries:
                    break
                messages.append(_compact_assistant_msg(turn.content))
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"输出不是合法 JSON 对象，请严格按以下 BehaviorPlan 模板输出：\n"
                            f"```json\n{template}\n```"
                        ),
                    }
                )
                continue

            last_raw_dict = turn.parsed_dict
            try:
                validated = BehaviorPlan.model_validate(turn.parsed_dict)
                candidate = validated.model_copy(
                    update={
                        "entry_id": fact_index.entry_id,
                        "page_title": validated.page_title or fact_index.page_title,
                    }
                )
            except Exception as exc:
                err = format_validation_error(
                    exc,
                    raw_data=turn.parsed_dict,
                    root_model=BehaviorPlan,
                    max_groups=6,
                    max_chars=700,
                )
                diag.format_retries += 1
                diag.warnings.append(f"POC_S1A_DECOMPOSE attempt {attempt}: {err}")
                if diag.format_retries > max_format_retries:
                    break
                messages.append(_compact_assistant_msg(turn.content))
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"### [JSON Schema 校验失败 - 请仅修正以下字段并保留全部动作]\n{err}\n\n"
                            f"请严格对照标准字段名与枚举取值：\n```json\n{template}\n```"
                        ),
                    }
                )
                continue

            cand_covered = {
                ep.strip()
                for b in candidate.behaviors
                for ep in b.api_endpoints
                if ep.strip() in all_ep_keys
            }
            if len(cand_covered) >= best_covered_count:
                parsed_plan = candidate
                best_covered_count = len(cand_covered)

            missing_eps = [
                f"{ep.method} {ep.path}"
                for ep in fact_index.endpoints
                if f"{ep.method} {ep.path}" not in cand_covered
            ]
            if not missing_eps or diag.coverage_retries >= eff_cov_retries:
                break

            diag.coverage_retries += 1
            diag.warnings.append(
                f"POC_S1A_DECOMPOSE attempt {attempt}: missing {len(missing_eps)} endpoints: {missing_eps[:8]}"
            )
            missing_lines: List[str] = []
            for key in missing_eps:
                ep = ep_detail_map[key]
                cs = (
                    f" | 前端调用点: {', '.join(ep.frontend_call_sites)}"
                    if ep.frontend_call_sites
                    else ""
                )
                missing_lines.append(
                    f"- [{'WRITE' if ep.is_write_op else 'READ'}] `{key}` (后端入口: `{ep.entry_symbol or 'entry'}`){cs}"
                )
            assistant_text = turn.content or json.dumps(turn.parsed_dict, ensure_ascii=False)
            messages.append(_compact_assistant_msg(assistant_text))
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"### [接口覆盖率核对 - 遗漏 {len(missing_eps)} 个后端接口]\n"
                        "你上一轮输出的 BehaviorPlan 遗漏了以下后端接口：\n"
                        + "\n".join(missing_lines)
                        + "\n\n请保留已有全部有效共享上下文与业务动作，并将上述遗漏接口合理归入对应模块分组的已有动作或新增清晰业务命名的动作中，"
                        "重新输出完整合法的 BehaviorPlan JSON（确保 100% 覆盖全部接口，保持单主归属与面向业务命名）。"
                    ),
                }
            )

    if parsed_plan is None and last_raw_dict is not None:
        salvaged = _salvage_plan_items(last_raw_dict, fact_index)
        if salvaged is not None:
            parsed_plan = salvaged
            diag.used_schema_fallback = True

    if parsed_plan is None:
        diag.used_schema_fallback = True
        diag.warnings.append(
            "S1a 结构化输出未通过，已确定性回退为逐接口动作骨架（由后续守卫补全全部接口）"
        )
        guarded, auto_filled = ensure_behavior_coverage(
            build_fallback_behavior_plan(fact_index), fact_index
        )
        diag.auto_filled_count = auto_filled
        return guarded, diag

    diag.llm_behaviors_count = len(parsed_plan.behaviors)
    llm_covered = {
        ep.strip()
        for b in parsed_plan.behaviors
        for ep in b.api_endpoints
        if ep.strip() in all_ep_keys
    }
    diag.covered_endpoints_by_llm = len(llm_covered)

    guarded, auto_filled = ensure_behavior_coverage(parsed_plan, fact_index)
    diag.auto_filled_count = auto_filled
    return guarded, diag


def decompose_behaviors(
    fact_index: FactIndex,
    repo_root: Path,
    provider: IModelProvider,
    *,
    client_root: Optional[Path] = None,
    max_frontend_chars: int = 200_000,
    max_format_retries: int = 2,
    max_coverage_retries: int = 1,
) -> BehaviorPlan:
    plan, _ = decompose_behaviors_with_diagnostics(
        fact_index,
        repo_root,
        provider,
        client_root=client_root,
        max_frontend_chars=max_frontend_chars,
        max_format_retries=max_format_retries,
        max_coverage_retries=max_coverage_retries,
    )
    return plan


def extract_frontend_rules_with_shared_prefix(
    plan: BehaviorPlan,
    fact_index: FactIndex,
    repo_root: Path,
    provider: IModelProvider,
    *,
    client_root: Optional[Path] = None,
    max_frontend_chars: int = 200_000,
    max_actions_per_batch: int = 8,
    max_format_retries: int = 2,
    workers: int = 4,
    concurrent: bool = True,
    prefix_bundle: Optional[FrontendPrefixBundle] = None,
) -> Tuple[BehaviorPlan, List[ActionEvidenceResult], List[str]]:
    """Step S1b: Extract frontend rules over the immutable full-page frontend prefix in bounded
    action batches; attaches rules strictly to existing plan.behaviors (zero invented UI actions)."""
    bundle = prefix_bundle or build_frontend_prefix(
        fact_index,
        repo_root,
        client_root=client_root,
        max_frontend_chars=max_frontend_chars,
    )
    batches = plan_frontend_rule_batches(
        plan, fact_index, max_actions_per_batch=max_actions_per_batch
    )
    template = render_pydantic_prompt_template(
        FrontendRuleBatchOutput, field_examples=_FE_BATCH_TEMPLATE_EXAMPLES, indent=2
    )

    def _run_batch(b_idx: int, batch: List[BehaviorUnit]) -> Tuple[List[BehaviorUnit], List[SharedContextAtom], List[RuleAtom], List[str]]:
        sys_p, usr_p = build_frontend_extraction_prompts(plan, fact_index, batch, bundle)
        raw_dict, _, warns = _run_toolless_json_call(
            stage_name=f"POC_S1B_FE[{b_idx + 1}/{len(batches)}]",
            sys_prompt=sys_p,
            usr_prompt=usr_p,
            provider=provider,
            schema_cls=FrontendRuleBatchOutput,
            template_json=template,
            max_retries=max_format_retries,
            max_tokens=16384,
        )
        if not isinstance(raw_dict, dict):
            return batch, [], [], [*warns, f"批次 {b_idx + 1} 未返回合法 JSON"]

        try:
            out = FrontendRuleBatchOutput.model_validate(raw_dict)
            return batch, list(out.new_shared_contexts), list(out.rules), warns
        except Exception as exc:
            err = format_validation_error(
                exc,
                raw_data=raw_dict,
                root_model=FrontendRuleBatchOutput,
                max_groups=5,
                max_chars=600,
            )
            parsed_rules = parse_model_list_resilient(
                raw_dict.get("rules") if isinstance(raw_dict.get("rules"), list) else [],
                RuleAtom,
                field_name="rules",
                max_errors=5,
            )
            parsed_ctxs = parse_model_list_resilient(
                raw_dict.get("new_shared_contexts")
                if isinstance(raw_dict.get("new_shared_contexts"), list)
                else [],
                SharedContextAtom,
                field_name="new_shared_contexts",
                max_errors=3,
            )
            return (
                batch,
                parsed_ctxs.valid_items,
                parsed_rules.valid_items,
                [*warns, err, *parsed_rules.errors],
            )

    eff_workers = max(1, int(workers)) if (concurrent and len(batches) > 1) else 1
    if eff_workers == 1:
        batch_outputs = [_run_batch(i, b) for i, b in enumerate(batches)]
    else:
        with ThreadPoolExecutor(max_workers=min(eff_workers, len(batches))) as pool:
            futs = [pool.submit(_run_batch, i, b) for i, b in enumerate(batches)]
            batch_outputs = [f.result() for f in futs]

    all_warnings: List[str] = []
    all_ctxs: List[SharedContextAtom] = []
    rules_by_action: Dict[str, List[RuleAtom]] = {b.action_id: [] for b in plan.behaviors}

    for batch, ctxs, rules, warns in batch_outputs:
        all_warnings.extend(warns)
        all_ctxs.extend(ctxs)
        batch_ids = [b.action_id for b in batch]
        for r in rules:
            fe_anchors = [
                a.model_copy(update={"tier": "frontend"}) if a.tier != "frontend" else a
                for a in r.anchors
            ]
            norm_r = r.model_copy(update={"anchors": fe_anchors})
            target_aids = [a for a in norm_r.action_ids if a in rules_by_action]
            if not target_aids and batch_ids:
                target_aids = [batch_ids[0]]
            for aid in target_aids:
                rules_by_action.setdefault(aid, []).append(
                    norm_r.model_copy(update={"action_ids": [aid]})
                )

    fe_results: List[ActionEvidenceResult] = []
    for b in plan.behaviors:
        fe_results.append(
            ActionEvidenceResult(
                action_id=b.action_id,
                rules=rules_by_action.get(b.action_id, []),
                new_shared_contexts=all_ctxs if b.action_id == plan.behaviors[0].action_id else [],
                trace=ActionPullTrace(
                    action_id=b.action_id,
                    api_endpoints=list(b.api_endpoints),
                    tool_turns=0,
                    total_llm_turns=0,
                    chars_read=bundle.total_chars,
                    observed_ranges=dict(bundle.observed_ranges),
                    stop_reason="fe_shared_prefix",
                ),
            )
        )

    return plan, fe_results, all_warnings
