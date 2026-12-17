from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from pydantic import BaseModel, Field

from case_builder.llm.provider import IModelProvider
from case_builder.llm.schema import (
    parse_model_list_resilient,
    render_pydantic_prompt_template,
)

from .gate import merge_ranges
from .llm_utils import run_toolless_structured_call
from .schema import (
    ActionEvidenceResult,
    ActionPullTrace,
    BehaviorPlan,
    BehaviorTriggerType,
    BehaviorUnit,
    EndpointEntry,
    EvidenceAnchor,
    FactIndex,
    FrontendSourceRef,
    GateFinding,
    RuleAtom,
    SharedContextAtom,
)

_PLAN_TEMPLATE_EXAMPLES: Dict[str, Any] = {
    "entry_id": "page_entry_id",
    "page_title": "页面名称",
    "shared_contexts[].context_id": "CTX_01",
    "shared_contexts[].name": "页面级共享上下文名称",
    "shared_contexts[].summary": "跨动作共享的状态/枚举/权限/联动说明",
    "shared_contexts[].code_key": "可选标识码（枚举/字典/权限/配置键，无则填 null）",
    "behaviors[].action_id": "ACT_01",
    "behaviors[].module_group": "模块分组名称",
    "behaviors[].name": "面向业务的动作名称（不含底层框架或变量标识）",
    "behaviors[].ui_label": "面向业务的展示控件文案（合并多触发控件时可填概括文案）",
    "behaviors[].covered_ui_labels": ["被本动作覆盖或合并的静态前端动作原标签"],
    "behaviors[].is_write_op": True,
    "behaviors[].inputs": ["参数或输入要素"],
    "behaviors[].outputs": ["返回或反馈"],
    "behaviors[].api_endpoints": ["POST /path/to/api"],
    "behaviors[].shared_context_refs": ["CTX_01"],
}


class S1aBehaviorUnit(BaseModel):
    """S1a-only BehaviorUnit contract excluding backend-owned database table fields.

    S1a inspects only frontend source and lightweight endpoint paths (no backend/SQL/ORM);
    S2 is the sole owner of database table facts.
    """

    action_id: str
    module_group: str
    name: str
    trigger_type: BehaviorTriggerType
    ui_label: Optional[str] = None
    covered_ui_labels: List[str] = Field(default_factory=list)
    is_write_op: bool
    inputs: List[str] = Field(default_factory=list)
    outputs: List[str] = Field(default_factory=list)
    api_endpoints: List[str] = Field(default_factory=list)
    shared_context_refs: List[str] = Field(default_factory=list)
    anchors: List[EvidenceAnchor] = Field(default_factory=list)

    def to_behavior_unit(self) -> BehaviorUnit:
        return BehaviorUnit(**self.model_dump(), affected_tables=[])


class S1aBehaviorPlan(BaseModel):
    """Structured output schema for Step S1a (frontend behavior plan without backend table fields)."""

    entry_id: str
    page_title: str
    shared_contexts: List[SharedContextAtom] = Field(default_factory=list)
    behaviors: List[S1aBehaviorUnit] = Field(default_factory=list)

    def to_behavior_plan(self, entry_id: str, fallback_title: str) -> BehaviorPlan:
        return BehaviorPlan(
            entry_id=entry_id,
            page_title=self.page_title or fallback_title,
            shared_contexts=list(self.shared_contexts),
            behaviors=[b.to_behavior_unit() for b in self.behaviors],
        )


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
            continue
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
    # Also support sibling client_root prefix (e.g. client_root=/ws/web, rel_path=web/src/...)
    if client_root is not None:
        croot = client_root.resolve()
        cname = croot.name.strip("/\\")
        if cname and clean.startswith(cname + "/"):
            stripped = clean[len(cname) + 1 :]
            if stripped:
                cand = (croot / stripped).resolve()
                try:
                    cand.relative_to(croot)
                except ValueError:
                    return None
                if cand.is_file():
                    return cand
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
        S1aBehaviorPlan,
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
        "- **如实判定界面挂载（严禁编造不存在的按钮文案）**：\n"
        "  - 仅当在前端模板、布局标记或组件渲染代码中**确实存在可见的按钮、菜单项、表格行操作或表单提交入口**时，才标为 `user_action` / `form_submit` / `query_filter` 并填写界面真实文案到 `ui_label`；\n"
        "  - 若某个方法或后端接口仅存在于脚本、逻辑层/模型层或后端控制器中，当前页面视图中**未挂载**任何可见交互入口，必须标为 `trigger_type=\"logic_only\"` 且 `ui_label` 填 `null`（绝不允许为未挂载方法臆造按钮名称）；\n"
        "  - 页面初始化自动触发或依赖路由/监听自动拉取的动作标为 `auto_load`。\n"
        "- **面向业务命名与前端动作全覆盖**：`name` 与 `ui_label` 使用产品与测试可读的业务名称，不要出现底层框架映射词、内部变量名或组件绑定标识；当多个静态前端触发文案被合并到同一个 BehaviorUnit 或改写为业务名称时，必须在 `covered_ui_labels` 中原样列出所有被吸收的 `静态识别的前端动作线索` 原始 `ui_label`（确保每条静态前端线索都显式归属到至少一个动作的 `ui_label` 或 `covered_ui_labels`）。\n"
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
    return batches


def build_frontend_extraction_prompts(
    plan: BehaviorPlan,
    fact_index: FactIndex,
    batch_behaviors: List[BehaviorUnit],
    prefix_bundle: FrontendPrefixBundle,
    *,
    reflow_findings: Optional[List[GateFinding]] = None,
    previous_rules: Optional[List[RuleAtom]] = None,
) -> Tuple[str, str]:
    """Step S1b: Build a tool-less extraction prompt placing the immutable full-page frontend
    prefix BEFORE per-batch dynamic targets so consecutive batches hit KV Prefix Cache."""
    ep_map = {f"{ep.method} {ep.path}": ep for ep in fact_index.endpoints}
    all_actions_index = [
        {
            "action_id": b.action_id,
            "module_group": b.module_group,
            "name": b.name,
            "ui_label": b.ui_label,
            "covered_ui_labels": b.covered_ui_labels,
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
                "covered_ui_labels": b.covered_ui_labels,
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

    # Place ALL static page-level blocks (including the full frontend source prefix) BEFORE
    # per-batch variable sections so consecutive S1b batches and reflow calls hit KV Prefix Cache.
    user_sections = [
        f"## 页面: {plan.page_title} (`{plan.entry_id}`)",
        f"## 已知页面共享上下文\n{json.dumps(ctx_summary, ensure_ascii=False, indent=2)}",
        f"## 全页动作总览（供区分归属边界）\n{json.dumps(all_actions_index, ensure_ascii=False, indent=2)}",
        "## 完整前端源码前缀（与同页其他 S1b 批次完全一致，置于动态批次之前以命中 KV Prefix Cache）\n"
        + prefix_bundle.prefix_text,
        f"## 本批重点提取的目标动作（共 {len(target_items)} 个）\n{json.dumps(target_items, ensure_ascii=False, indent=2)}",
    ]
    if reflow_findings:
        user_sections.append(
            "## S3 门禁前端回流修复要求（仅修正以下缺口并输出该动作完整合法的前端规则集）\n"
            + json.dumps([f.model_dump() for f in reflow_findings], ensure_ascii=False, indent=2)
        )
    if previous_rules:
        user_sections.append(
            "## 上轮已提取的该动作前端规则（请保留有效规则并修复上述问题）\n"
            + json.dumps([r.model_dump() for r in previous_rules], ensure_ascii=False, indent=2)
        )

    return system_prompt, "\n\n".join(user_sections)


def _salvage_plan_items(
    raw_dict: Dict[str, Any],
    fact_index: FactIndex,
) -> Optional[BehaviorPlan]:
    """Salvage strictly valid BehaviorUnits & SharedContextAtoms when retries are exhausted."""
    raw_behaviors = raw_dict.get("behaviors")
    if not isinstance(raw_behaviors, list) or not raw_behaviors:
        return None
    parsed_b = parse_model_list_resilient(
        raw_behaviors, S1aBehaviorUnit, field_name="behaviors", max_errors=6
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
        behaviors=[b.to_behavior_unit() for b in parsed_b.valid_items],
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
                trigger_type="user_action" if ep.is_write_op else "query_filter",
                ui_label=None,
                is_write_op=ep.is_write_op,
                api_endpoints=[key],
                affected_tables=[],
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
                trigger_type="user_action" if ep.is_write_op else "query_filter",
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


def _collect_covered_ui_labels(plan: Union[BehaviorPlan, S1aBehaviorPlan]) -> Set[str]:
    covered: Set[str] = set()
    for b in plan.behaviors:
        if b.ui_label and b.ui_label.strip():
            covered.add(b.ui_label.strip())
        for lbl in b.covered_ui_labels:
            if lbl and lbl.strip():
                covered.add(lbl.strip())
    return covered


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
    schema self-correction, and bounded endpoint + frontend_action coverage self-correction."""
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
        S1aBehaviorPlan, field_examples=_PLAN_TEMPLATE_EXAMPLES, indent=2
    )

    diag = DecomposeDiagnostics(total_endpoints=len(fact_index.endpoints))
    if bundle.truncated_files:
        diag.warnings.append(
            f"前端前缀达到字符上限 ({max_frontend_chars})，已截断: {bundle.truncated_files[:5]}"
        )

    all_ep_keys = {f"{ep.method} {ep.path}" for ep in fact_index.endpoints}
    ep_detail_map = {f"{ep.method} {ep.path}": ep for ep in fact_index.endpoints}
    expected_fe_labels = list(
        dict.fromkeys(
            (fa.get("ui_label") or "").strip()
            for fa in fact_index.frontend_actions
            if (fa.get("ui_label") or "").strip()
        )
    )
    fe_label_set = set(expected_fe_labels)

    def _missing_items(candidate: S1aBehaviorPlan) -> Tuple[List[str], List[str]]:
        cand_eps = {
            ep.strip()
            for b in candidate.behaviors
            for ep in b.api_endpoints
            if ep.strip() in all_ep_keys
        }
        miss_eps = [
            f"{ep.method} {ep.path}"
            for ep in fact_index.endpoints
            if f"{ep.method} {ep.path}" not in cand_eps
        ]
        cand_labels = _collect_covered_ui_labels(candidate)
        miss_labels = [lbl for lbl in expected_fe_labels if lbl not in cand_labels]
        return miss_eps, miss_labels

    def _coverage_checker(candidate: S1aBehaviorPlan) -> List[str]:
        miss_eps, miss_labels = _missing_items(candidate)
        errs: List[str] = []
        if miss_eps:
            errs.append(f"missing {len(miss_eps)} endpoints: {miss_eps[:8]}")
        if miss_labels:
            errs.append(f"missing {len(miss_labels)} frontend_actions: {miss_labels[:8]}")
        return errs

    def _coverage_feedback(candidate: S1aBehaviorPlan, _errs: List[str]) -> str:
        miss_eps, miss_labels = _missing_items(candidate)
        parts: List[str] = []
        if miss_eps:
            missing_lines: List[str] = []
            for key in miss_eps:
                ep = ep_detail_map[key]
                cs = (
                    f" | 前端调用点: {', '.join(ep.frontend_call_sites)}"
                    if ep.frontend_call_sites
                    else ""
                )
                missing_lines.append(
                    f"- [{'WRITE' if ep.is_write_op else 'READ'}] `{key}` (后端入口: `{ep.entry_symbol or 'entry'}`){cs}"
                )
            parts.append(
                f"### [接口覆盖率核对 - 遗漏 {len(miss_eps)} 个后端接口]\n"
                "你上一轮输出的 BehaviorPlan 遗漏了以下后端接口：\n" + "\n".join(missing_lines)
            )
        if miss_labels:
            parts.append(
                f"### [前端动作覆盖核对 - 遗漏 {len(miss_labels)} 个静态前端触发标签]\n"
                "以下静态识别的前端控件文案尚未出现在任何动作的 `ui_label` 或 `covered_ui_labels` 中：\n"
                + "\n".join(f"- `{lbl}`" for lbl in miss_labels)
                + "\n请将已合并的控件原标签写入对应主动作的 `covered_ui_labels`（或仅在确属独立纯前端能力时补充粗粒度纯前端动作）。"
            )
        parts.append(
            "请保留已有全部有效共享上下文与业务动作，补齐上述遗漏归属后重新输出完整合法的 BehaviorPlan JSON（确保单主归属与面向业务命名）。"
        )
        return "\n\n".join(parts)

    def _best_key(candidate: S1aBehaviorPlan) -> Tuple[int, int]:
        cand_eps = {
            ep.strip()
            for b in candidate.behaviors
            for ep in b.api_endpoints
            if ep.strip() in all_ep_keys
        }
        cand_labels = _collect_covered_ui_labels(candidate) & fe_label_set
        return (len(cand_eps), len(cand_labels))

    call_res = run_toolless_structured_call(
        stage_name="POC_S1A_DECOMPOSE",
        sys_prompt=sys_p,
        user_prompt=usr_p,
        model_cls=S1aBehaviorPlan,
        provider=provider,
        template_json=template,
        max_format_retries=max_format_retries,
        max_semantic_retries=max(0, int(max_coverage_retries)),
        max_tokens=16384,
        truncation_hint="上一轮输出因触及长度上限被截断，请精简字段措辞（anchors 留空即可）并输出完整合法的 BehaviorPlan JSON。",
        post_validate=lambda validated: validated.model_copy(
            update={
                "entry_id": fact_index.entry_id,
                "page_title": validated.page_title or fact_index.page_title,
            }
        ),
        best_candidate_key=_best_key,
        semantic_checker=_coverage_checker,
        semantic_feedback_builder=_coverage_feedback,
        error_max_groups=6,
        error_max_chars=700,
    )
    diag.format_retries = call_res.format_retries
    diag.coverage_retries = call_res.semantic_retries
    diag.warnings.extend(call_res.warnings)

    parsed_plan: Optional[BehaviorPlan] = (
        call_res.model.to_behavior_plan(fact_index.entry_id, fact_index.page_title)
        if call_res.model is not None
        else None
    )
    if parsed_plan is None and call_res.last_raw_dict is not None:
        salvaged = _salvage_plan_items(call_res.last_raw_dict, fact_index)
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


def _salvage_frontend_batch_output(
    raw_dict: Dict[str, Any],
) -> Tuple[List[SharedContextAtom], List[RuleAtom], List[str]]:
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
    return parsed_ctxs.valid_items, parsed_rules.valid_items, [*parsed_rules.errors, *parsed_ctxs.errors]


def _run_frontend_batch(
    *,
    stage_name: str,
    plan: BehaviorPlan,
    fact_index: FactIndex,
    batch: List[BehaviorUnit],
    bundle: FrontendPrefixBundle,
    provider: IModelProvider,
    template: str,
    max_format_retries: int,
    reflow_findings: Optional[List[GateFinding]] = None,
    previous_rules: Optional[List[RuleAtom]] = None,
) -> Tuple[List[BehaviorUnit], List[SharedContextAtom], List[RuleAtom], List[str], int, int, int]:
    t0 = time.monotonic()
    sys_p, usr_p = build_frontend_extraction_prompts(
        plan,
        fact_index,
        batch,
        bundle,
        reflow_findings=reflow_findings,
        previous_rules=previous_rules,
    )
    batch_id_set = {b.action_id for b in batch}

    def _check_batch_action_ids(out: FrontendRuleBatchOutput) -> List[str]:
        bad: List[str] = []
        for r in out.rules:
            invalid_aids = [a for a in r.action_ids if a not in batch_id_set]
            if not r.action_ids or invalid_aids:
                bad.append(
                    f"规则 {r.rule_id} 的 action_ids={r.action_ids} 超出本批目标动作 {sorted(batch_id_set)}"
                )
        return bad[:6]

    call_res = run_toolless_structured_call(
        stage_name=stage_name,
        sys_prompt=sys_p,
        user_prompt=usr_p,
        model_cls=FrontendRuleBatchOutput,
        provider=provider,
        template_json=template,
        max_format_retries=max_format_retries,
        max_semantic_retries=1,
        max_tokens=16384,
        semantic_checker=_check_batch_action_ids,
        error_max_groups=5,
        error_max_chars=600,
    )
    elapsed_ms = int((time.monotonic() - t0) * 1000)

    if call_res.model is not None:
        return (
            batch,
            list(call_res.model.new_shared_contexts),
            list(call_res.model.rules),
            list(call_res.warnings),
            call_res.llm_turns,
            call_res.format_retries,
            elapsed_ms,
        )

    if isinstance(call_res.last_raw_dict, dict):
        ctxs, rules, salvage_errs = _salvage_frontend_batch_output(call_res.last_raw_dict)
        return (
            batch,
            ctxs,
            rules,
            [*call_res.warnings, *salvage_errs],
            call_res.llm_turns,
            call_res.format_retries,
            elapsed_ms,
        )

    return (
        batch,
        [],
        [],
        [*call_res.warnings, f"{stage_name} 未返回合法 JSON"],
        call_res.llm_turns,
        call_res.format_retries,
        elapsed_ms,
    )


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
    action batches with schema + action_id self-correction (zero invented UI actions)."""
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

    def _exec(b_idx: int, batch: List[BehaviorUnit]):
        return _run_frontend_batch(
            stage_name=f"POC_S1B_FE[{b_idx + 1}/{len(batches)}]",
            plan=plan,
            fact_index=fact_index,
            batch=batch,
            bundle=bundle,
            provider=provider,
            template=template,
            max_format_retries=max_format_retries,
        )

    eff_workers = max(1, int(workers)) if (concurrent and len(batches) > 1) else 1
    if eff_workers == 1:
        batch_outputs = [_exec(i, b) for i, b in enumerate(batches)]
    else:
        with ThreadPoolExecutor(max_workers=min(eff_workers, len(batches))) as pool:
            futs = [pool.submit(_exec, i, b) for i, b in enumerate(batches)]
            batch_outputs = [f.result() for f in futs]

    all_warnings: List[str] = []
    plan_ctx_ids: Set[str] = {c.context_id for c in plan.shared_contexts}
    rules_by_action: Dict[str, List[RuleAtom]] = {b.action_id: [] for b in plan.behaviors}
    ctxs_by_action: Dict[str, List[SharedContextAtom]] = {b.action_id: [] for b in plan.behaviors}
    seen_ctx_ids_by_action: Dict[str, Set[str]] = {b.action_id: set() for b in plan.behaviors}
    meta_by_action: Dict[str, Tuple[int, int, int]] = {}

    for b_idx, (batch, ctxs, rules, warns, llm_turns, fmt_retries, elapsed_ms) in enumerate(
        batch_outputs
    ):
        all_warnings.extend(warns)
        batch_ids = [b.action_id for b in batch]
        batch_id_set = set(batch_ids)
        for aid in batch_ids:
            meta_by_action[aid] = (llm_turns, fmt_retries, elapsed_ms)

        # Namespace batch-local new_shared_contexts so concurrent S1b batches and S2 actions
        # never overwrite each other's NEW_CTX_xx ids during assemble_ledger remapping.
        batch_ctx_remap: Dict[str, str] = {}
        scoped_ctxs: Dict[str, SharedContextAtom] = {}
        for c in ctxs:
            orig_id = c.context_id.strip()
            scoped_id = orig_id if orig_id in plan_ctx_ids else f"FE_B{b_idx + 1}_{orig_id}"
            batch_ctx_remap[orig_id] = scoped_id
            scoped_ctxs[scoped_id] = c.model_copy(update={"context_id": scoped_id})

        referenced_scoped_ids: Set[str] = set()
        for r in rules:
            fe_anchors = [
                a.model_copy(update={"tier": "frontend"}) if a.tier != "frontend" else a
                for a in r.anchors
            ]
            remapped_refs = [batch_ctx_remap.get(cid, cid) for cid in r.shared_context_refs]
            norm_r = r.model_copy(
                update={"anchors": fe_anchors, "shared_context_refs": remapped_refs}
            )
            target_aids = [a for a in norm_r.action_ids if a in batch_id_set]
            if not target_aids:
                all_warnings.append(
                    f"S1b 批次 {b_idx + 1} 规则 {r.rule_id} 引用了非本批/不存在的 action_ids={r.action_ids}，已丢弃"
                )
                continue
            for aid in target_aids:
                rules_by_action.setdefault(aid, []).append(
                    norm_r.model_copy(update={"action_ids": [aid]})
                )
                for cid in remapped_refs:
                    if cid in scoped_ctxs:
                        referenced_scoped_ids.add(cid)
                        if cid not in seen_ctx_ids_by_action[aid]:
                            seen_ctx_ids_by_action[aid].add(cid)
                            ctxs_by_action[aid].append(scoped_ctxs[cid])

        if batch_ids:
            anchor_aid = batch_ids[0]
            for cid, ctx_atom in scoped_ctxs.items():
                if cid not in referenced_scoped_ids and cid not in seen_ctx_ids_by_action[anchor_aid]:
                    seen_ctx_ids_by_action[anchor_aid].add(cid)
                    ctxs_by_action[anchor_aid].append(ctx_atom)

    fe_results: List[ActionEvidenceResult] = []
    for b in plan.behaviors:
        llm_turns, fmt_retries, elapsed_ms = meta_by_action.get(b.action_id, (0, 0, 0))
        fe_results.append(
            ActionEvidenceResult(
                action_id=b.action_id,
                rules=rules_by_action.get(b.action_id, []),
                new_shared_contexts=ctxs_by_action.get(b.action_id, []),
                trace=ActionPullTrace(
                    action_id=b.action_id,
                    api_endpoints=list(b.api_endpoints),
                    tool_turns=0,
                    total_llm_turns=llm_turns,
                    format_retries=fmt_retries,
                    chars_read=bundle.total_chars,
                    elapsed_ms=elapsed_ms,
                    observed_ranges=dict(bundle.observed_ranges),
                    stop_reason="fe_shared_prefix",
                ),
            )
        )

    return plan, fe_results, all_warnings


def reflow_frontend_rules_for_action(
    plan: BehaviorPlan,
    fact_index: FactIndex,
    behavior: BehaviorUnit,
    repo_root: Path,
    provider: IModelProvider,
    *,
    reflow_findings: List[GateFinding],
    previous_rules: Optional[List[RuleAtom]] = None,
    client_root: Optional[Path] = None,
    max_frontend_chars: int = 200_000,
    max_format_retries: int = 2,
    prefix_bundle: Optional[FrontendPrefixBundle] = None,
) -> Tuple[ActionEvidenceResult, List[str]]:
    """S3 -> S1b single-action frontend reflow over the immutable full-page frontend prefix."""
    bundle = prefix_bundle or build_frontend_prefix(
        fact_index,
        repo_root,
        client_root=client_root,
        max_frontend_chars=max_frontend_chars,
    )
    template = render_pydantic_prompt_template(
        FrontendRuleBatchOutput, field_examples=_FE_BATCH_TEMPLATE_EXAMPLES, indent=2
    )
    _, ctxs, rules, warns, llm_turns, fmt_retries, elapsed_ms = _run_frontend_batch(
        stage_name=f"POC_S1B_REFLOW[{behavior.action_id}]",
        plan=plan,
        fact_index=fact_index,
        batch=[behavior],
        bundle=bundle,
        provider=provider,
        template=template,
        max_format_retries=max_format_retries,
        reflow_findings=reflow_findings,
        previous_rules=previous_rules,
    )

    plan_ctx_ids = {c.context_id for c in plan.shared_contexts}
    ctx_remap: Dict[str, str] = {}
    scoped_ctxs: List[SharedContextAtom] = []
    for c in ctxs:
        orig_id = c.context_id.strip()
        scoped_id = orig_id if orig_id in plan_ctx_ids else f"FE_REFLOW_{behavior.action_id}_{orig_id}"
        ctx_remap[orig_id] = scoped_id
        scoped_ctxs.append(c.model_copy(update={"context_id": scoped_id}))

    cleaned_rules: List[RuleAtom] = []
    for r in rules:
        fe_anchors = [
            a.model_copy(update={"tier": "frontend"}) if a.tier != "frontend" else a
            for a in r.anchors
        ]
        remapped_refs = [ctx_remap.get(cid, cid) for cid in r.shared_context_refs]
        cleaned_rules.append(
            r.model_copy(
                update={
                    "action_ids": [behavior.action_id],
                    "anchors": fe_anchors,
                    "shared_context_refs": remapped_refs,
                }
            )
        )

    res = ActionEvidenceResult(
        action_id=behavior.action_id,
        rules=cleaned_rules,
        new_shared_contexts=scoped_ctxs,
        trace=ActionPullTrace(
            action_id=behavior.action_id,
            api_endpoints=list(behavior.api_endpoints),
            tool_turns=0,
            total_llm_turns=llm_turns,
            format_retries=fmt_retries,
            draft_errors=list(warns),
            chars_read=bundle.total_chars,
            elapsed_ms=elapsed_ms,
            observed_ranges=dict(bundle.observed_ranges),
            stop_reason="fe_reflow",
        ),
    )
    return res, warns
