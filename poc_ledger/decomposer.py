from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from case_builder.agent.ledger import SourceLedger
from case_builder.llm.provider import IModelProvider, llm_call_stage
from case_builder.llm.schema import parse_model_list_resilient, render_pydantic_prompt_template
from case_builder.utils import render_numbered_lines
from case_builder.workspace.repo_index import RepoIndex

from .bridge import default_is_write_endpoint
from .schema import BehaviorPlan, BehaviorUnit, FactIndex, SharedContextAtom


class DecomposeDiagnostics(BaseModel):
    """Explicit S1 telemetry so fallback/coercion/drift never hides silently."""

    llm_behaviors_count: int = 0
    coerced_behaviors_count: int = 0
    auto_filled_count: int = 0
    llm_shared_contexts_count: int = 0
    total_endpoints: int = 0
    covered_endpoints_by_llm: int = 0
    used_schema_fallback: bool = False
    warnings: List[str] = Field(default_factory=list)


_BEHAVIOR_PLAN_EXAMPLES: Dict[str, Any] = {
    "entry_id": "entry_id",
    "page_title": "页面标题",
    "shared_contexts[].context_id": "CTX_01",
    "shared_contexts[].name": "共享上下文名称",
    "shared_contexts[].kind": "state_var | dict_enum | permission | shared_guard",
    "shared_contexts[].summary": "共享状态或联动说明",
    "shared_contexts[].anchors[].file_path": "相对路径/Foo.vue",
    "shared_contexts[].anchors[].start_line": 1,
    "shared_contexts[].anchors[].end_line": 10,
    "shared_contexts[].anchors[].symbol": "sym",
    "shared_contexts[].anchors[].tier": "frontend | backend_entry | backend_domain | sql",
    "behaviors[].action_id": "ACT_01",
    "behaviors[].module_group": "模块分组名（如：文件与切片管理 / 目录树维护 / 列表与字典查询）",
    "behaviors[].name": "业务动作名称",
    "behaviors[].trigger_type": "button | row_action | form_submit | filter_query | tree_event | auto_load",
    "behaviors[].ui_label": "按钮或操作文案",
    "behaviors[].is_write_op": True,
    "behaviors[].inputs": ["参数或字段"],
    "behaviors[].outputs": ["返回或结果"],
    "behaviors[].api_endpoints": ["POST /path"],
    "behaviors[].affected_tables": [],
    "behaviors[].shared_context_refs": ["CTX_01"],
    "behaviors[].anchors[].file_path": "相对路径/Foo.java",
    "behaviors[].anchors[].start_line": 1,
    "behaviors[].anchors[].end_line": 10,
    "behaviors[].anchors[].symbol": "sym",
    "behaviors[].anchors[].tier": "frontend | backend_entry | backend_domain | sql",
}


def render_behavior_plan_template() -> str:
    """Render exact BehaviorPlan JSON template with explicit field names and Literal enums."""
    return render_pydantic_prompt_template(
        BehaviorPlan,
        field_examples=_BEHAVIOR_PLAN_EXAMPLES,
        indent=2,
    )


def _normalize_trigger_type(raw: Any, is_write_op: bool, apis: List[str]) -> str:
    val = str(raw or "").strip().lower()
    allowed = {"button", "row_action", "form_submit", "filter_query", "tree_event", "auto_load"}
    if val in allowed:
        return val
    if any(k in val for k in ("tree", "catalog", "node", "树", "目录")):
        return "tree_event"
    if any(k in val for k in ("row", "table", "line", "行")):
        return "row_action"
    if any(k in val for k in ("form", "submit", "表单", "提交")):
        return "form_submit"
    if any(k in val for k in ("query", "search", "filter", "list", "page", "筛选", "查询", "搜索")):
        return "filter_query"
    if any(k in val for k in ("load", "init", "mount", "自动")):
        return "auto_load"
    if val in ("click", "btn", "action", "点击", "按钮"):
        return "button" if is_write_op else "filter_query"
    joined_api = " ".join(apis).lower()
    if any(k in joined_api for k in ("query", "list", "page", "search", "tree", "getbyid")):
        return "filter_query"
    return "button" if is_write_op else "filter_query"


def _normalize_ctx_kind(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if val in ("state_var", "dict_enum", "permission", "shared_guard"):
        return val
    if any(k in val for k in ("dict", "enum", "字典", "枚举", "策略")):
        return "dict_enum"
    if any(k in val for k in ("perm", "auth", "role", "权限", "校验")):
        return "permission"
    if any(k in val for k in ("guard", "lock", "queue", "守卫", "联动")):
        return "shared_guard"
    return "state_var"


def _normalize_anchor_tier(raw_tier: Any, file_path: str) -> str:
    val = str(raw_tier or "").strip().lower()
    if val in ("frontend", "backend_entry", "backend_domain", "sql"):
        return val
    fp = (file_path or "").replace("\\", "/").lower()
    if any(k in val for k in ("sql", "mapper", "mybatis", "db", "xml")) or fp.endswith((".sql", ".xml")):
        return "sql"
    if any(k in val for k in ("front", "client", "ui", "view", "web", "page", "vue", "tsx", "jsx", "前端")) or fp.endswith(
        (".vue", ".ts", ".tsx", ".js", ".jsx", ".html", ".css")
    ):
        return "frontend"
    if any(k in val for k in ("entry", "controller", "route", "api", "gateway", "endpoint", "接口", "路由")):
        return "backend_entry"
    return "backend_domain"


def _coerce_anchors(raw_anchors: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_anchors, list):
        return []
    out: List[Dict[str, Any]] = []
    for a in raw_anchors:
        if not isinstance(a, dict):
            continue
        fp = str(a.get("file_path") or a.get("file") or a.get("path") or a.get("rel_path") or "").strip()
        if not fp:
            continue
        try:
            s = max(1, int(a.get("start_line") if a.get("start_line") is not None else (a.get("line_start") or a.get("line") or 1)))
        except (TypeError, ValueError):
            s = 1
        try:
            raw_e = a.get("end_line") if a.get("end_line") is not None else a.get("line_end")
            e = max(s, int(raw_e)) if raw_e is not None else s
        except (TypeError, ValueError):
            e = s
        sym_val = a.get("symbol")
        sym = str(sym_val).strip() if sym_val is not None and str(sym_val).strip() else None
        out.append(
            {
                "file_path": fp,
                "start_line": s,
                "end_line": e,
                "symbol": sym,
                "tier": _normalize_anchor_tier(a.get("tier") or a.get("layer") or a.get("type"), fp),
            }
        )
    return out


def _coerce_str_list(val: Any) -> List[str]:
    if not isinstance(val, list):
        return []
    out: List[str] = []
    for item in val:
        if isinstance(item, str):
            s = item.strip()
            if s:
                out.append(s)
        elif isinstance(item, dict):
            s = str(
                item.get("path")
                or item.get("endpoint")
                or item.get("url")
                or item.get("name")
                or item.get("label")
                or ""
            ).strip()
            if s:
                out.append(s)
    return out


def _infer_write_op(raw_b: Dict[str, Any], apis: List[str], ep_write_map: Dict[str, bool]) -> bool:
    if isinstance(raw_b.get("is_write_op"), bool):
        return raw_b["is_write_op"]
    for api in apis:
        if api in ep_write_map:
            if ep_write_map[api]:
                return True
        else:
            parts = api.strip().split(None, 1)
            if len(parts) == 2 and default_is_write_endpoint(parts[0], parts[1]):
                return True
    if apis:
        return False
    op_type = str(raw_b.get("op_type") or raw_b.get("type") or raw_b.get("kind") or "").lower()
    return any(k in op_type for k in ("write", "mutat", "写", "删", "改", "移", "传", "切"))


def _extract_raw_behaviors(raw_dict: Dict[str, Any]) -> List[Any]:
    for key in ("behaviors", "actions", "behavior_units", "items", "units"):
        val = raw_dict.get(key)
        if isinstance(val, list):
            return val
    groups = raw_dict.get("groups") or raw_dict.get("module_groups")
    if isinstance(groups, list):
        flattened: List[Any] = []
        for g in groups:
            if not isinstance(g, dict):
                continue
            g_name = str(g.get("module_group") or g.get("group") or g.get("name") or "").strip()
            sub_list = g.get("behaviors") or g.get("actions") or g.get("items") or []
            if isinstance(sub_list, list):
                for item in sub_list:
                    if isinstance(item, dict) and g_name and not item.get("module_group"):
                        flattened.append({**item, "module_group": g_name})
                    else:
                        flattened.append(item)
        if flattened:
            return flattened
    return []


def _coerce_raw_plan(raw_dict: Dict[str, Any], fact_index: FactIndex) -> Dict[str, Any]:
    """Adapt common LLM key/enum variations (e.g. id -> action_id, click -> button, tier aliases)."""
    ep_write_map = {f"{ep.method} {ep.path}": ep.is_write_op for ep in fact_index.endpoints}

    coerced_ctxs: List[Dict[str, Any]] = []
    raw_ctxs = raw_dict.get("shared_contexts")
    if not isinstance(raw_ctxs, list):
        raw_ctxs = raw_dict.get("contexts") or raw_dict.get("shared_states") or []
    for idx, c in enumerate(raw_ctxs, start=1):
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or c.get("title") or c.get("label") or f"共享上下文_{idx}").strip()
        summary = str(c.get("summary") or c.get("description") or c.get("desc") or name).strip()
        cid = str(c.get("context_id") or c.get("id") or f"CTX_{idx:02d}").strip()
        coerced_ctxs.append(
            {
                "context_id": cid or f"CTX_{idx:02d}",
                "name": name or f"共享上下文_{idx}",
                "kind": _normalize_ctx_kind(c.get("kind") or c.get("type") or c.get("category")),
                "summary": summary or name,
                "dict_code": c.get("dict_code"),
                "anchors": _coerce_anchors(c.get("anchors")),
            }
        )

    raw_behaviors = _extract_raw_behaviors(raw_dict)
    coerced_behaviors: List[Dict[str, Any]] = []
    for idx, b in enumerate(raw_behaviors, start=1):
        if not isinstance(b, dict):
            continue
        raw_id = str(b.get("action_id") or b.get("id") or f"ACT_{idx:02d}").strip()
        safe_id = re.sub(r"[^0-9A-Za-z_-]+", "_", raw_id).strip("_") or f"ACT_{idx:02d}"
        apis = _coerce_str_list(b.get("api_endpoints") or b.get("apis") or b.get("endpoints"))
        is_write = _infer_write_op(b, apis, ep_write_map)
        name = str(b.get("name") or b.get("title") or b.get("action_name") or safe_id).strip()
        mod_group = str(
            b.get("module_group")
            or b.get("group")
            or b.get("module")
            or ("写操作" if is_write else "查询与展示")
        ).strip()
        ui_lbl = b.get("ui_label")
        if ui_lbl is None:
            ui_lbl = b.get("button_text") or b.get("label")
        ui_lbl_clean = str(ui_lbl).strip() if ui_lbl is not None and str(ui_lbl).strip() else None

        coerced_behaviors.append(
            {
                "action_id": safe_id,
                "module_group": mod_group or ("写操作" if is_write else "查询与展示"),
                "name": name or safe_id,
                "trigger_type": _normalize_trigger_type(
                    b.get("trigger_type") or b.get("trigger") or b.get("interaction_type"),
                    is_write,
                    apis,
                ),
                "ui_label": ui_lbl_clean,
                "is_write_op": is_write,
                "inputs": _coerce_str_list(b.get("inputs")),
                "outputs": _coerce_str_list(b.get("outputs")),
                "api_endpoints": apis,
                "affected_tables": [],
                "shared_context_refs": _coerce_str_list(
                    b.get("shared_context_refs") or b.get("context_refs")
                ),
                "anchors": _coerce_anchors(b.get("anchors")),
            }
        )

    return {
        "entry_id": str(raw_dict.get("entry_id") or fact_index.entry_id),
        "page_title": str(raw_dict.get("page_title") or fact_index.page_title),
        "shared_contexts": coerced_ctxs,
        "behaviors": coerced_behaviors,
    }


def _normalize_api_ref(raw_ep: str, canonical_by_lower: Dict[str, str]) -> Optional[str]:
    cleaned = re.sub(r"\s+", " ", (raw_ep or "").strip())
    if not cleaned:
        return None
    low = cleaned.lower()
    if low in canonical_by_lower:
        return canonical_by_lower[low]
    parts = cleaned.split(" ", 1)
    path_part = (
        parts[1].strip().lower()
        if len(parts) == 2 and parts[0].upper() in ("GET", "POST", "PUT", "DELETE", "PATCH", "ANY")
        else low
    )
    for cand_low, canon in canonical_by_lower.items():
        cand_path = cand_low.split(" ", 1)[-1]
        if path_part == cand_path or (len(path_part) >= 6 and cand_path.endswith(path_part)):
            return canon
    return None


def _salvage_behavior_skeletons(
    raw_items: List[Any], warnings: List[str]
) -> List[BehaviorUnit]:
    """Last-resort salvage: keep behavior skeletons even if nested anchors are malformed."""
    salvaged: List[BehaviorUnit] = []
    for idx, item in enumerate(raw_items, start=1):
        if not isinstance(item, dict):
            continue
        stripped = {k: v for k, v in item.items() if k != "anchors"}
        stripped["anchors"] = []
        res = parse_model_list_resilient([stripped], BehaviorUnit, field_name="behaviors")
        if res.valid_items:
            salvaged.append(res.valid_items[0])
            warnings.append(f"salvaged_behavior_without_anchors[{idx}]: {stripped.get('action_id')}")
    return salvaged


def parse_behavior_plan_resilient(
    raw_dict: Dict[str, Any], fact_index: FactIndex
) -> Tuple[BehaviorPlan, List[str]]:
    """Validate BehaviorPlan with schema coercion + resilient item parsing + explicit warnings."""
    warnings: List[str] = []
    canonical_by_lower = {
        f"{ep.method} {ep.path}".lower(): f"{ep.method} {ep.path}"
        for ep in fact_index.endpoints
    }

    try:
        plan = BehaviorPlan.model_validate(raw_dict)
    except Exception as first_exc:
        warnings.append(f"direct_validate_failed: {str(first_exc).splitlines()[0][:160]}")
        adapted = _coerce_raw_plan(raw_dict, fact_index)
        try:
            plan = BehaviorPlan.model_validate(adapted)
        except Exception as second_exc:
            warnings.append(f"coerced_validate_failed: {str(second_exc).splitlines()[0][:160]}")
            parsed_ctxs = parse_model_list_resilient(
                adapted.get("shared_contexts") or [],
                SharedContextAtom,
                field_name="shared_contexts",
            )
            parsed_beh = parse_model_list_resilient(
                adapted.get("behaviors") or [],
                BehaviorUnit,
                field_name="behaviors",
            )
            beh_items = list(parsed_beh.valid_items)
            if not beh_items and (adapted.get("behaviors") or []):
                beh_items = _salvage_behavior_skeletons(adapted.get("behaviors") or [], warnings)
            if parsed_ctxs.errors:
                warnings.extend(parsed_ctxs.errors[:3])
            if parsed_beh.errors:
                warnings.extend(parsed_beh.errors[:5])
            plan = BehaviorPlan(
                entry_id=fact_index.entry_id,
                page_title=fact_index.page_title,
                shared_contexts=parsed_ctxs.valid_items,
                behaviors=beh_items,
            )

    normalized_behaviors: List[BehaviorUnit] = []
    for b in plan.behaviors:
        mapped_apis: List[str] = []
        for raw_api in b.api_endpoints:
            canon = _normalize_api_ref(raw_api, canonical_by_lower)
            if canon and canon not in mapped_apis:
                mapped_apis.append(canon)
            elif not canon:
                warnings.append(f"unmatched_llm_api_ref ({b.action_id}): {raw_api}")
        normalized_behaviors.append(b.model_copy(update={"api_endpoints": mapped_apis}))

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
            behaviors=normalized_behaviors,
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
        "聚类与拆解原则：\n"
        "- **适度聚合，避免 1 接口 1 动作碎片化**：同一业务子流下的同类操作（例如多个目录树增删改移接口、多组列表/树/字典查询接口、成对启停或批量清理接口）如在页面中属于同一业务动作/功能组，可归入同一 BehaviorUnit（`api_endpoints` 列出该动作关联的接口）；具备独立业务规则或独立按钮的操作保持独立 BehaviorUnit。\n"
        "- 每个后端接口（METHOD /path）必须准确归属到至少一个 BehaviorUnit 的 `api_endpoints` 中，禁止遗漏。\n"
        "- 每个独立操作按钮/行操作应有清晰的 `BehaviorUnit`（填准 `ui_label` 与 `trigger_type`）。\n"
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
    used_schema_fallback: bool = False,
) -> Tuple[BehaviorPlan, DecomposeDiagnostics]:
    """Deterministic S1 guard + explicit diagnostics so auto-filled fallback is always visible."""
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

    coerced_count = sum(1 for w in diag_warnings if "failed" in w or "unmatched" in w)
    diagnostics = DecomposeDiagnostics(
        llm_behaviors_count=llm_behaviors_count,
        coerced_behaviors_count=coerced_count,
        auto_filled_count=auto_filled_count,
        llm_shared_contexts_count=llm_ctx_count,
        total_endpoints=len(canonical_keys),
        covered_endpoints_by_llm=covered_by_llm_count,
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


def _decompose_with_provider(
    fact_index: FactIndex,
    project_root: Path,
    provider: IModelProvider,
    *,
    client_root: Optional[Path] = None,
    repo_index: Optional[RepoIndex] = None,
    frontend_char_budget: int = 28_000,
) -> BehaviorPlan:
    """Execute S1 structured extraction and return BehaviorPlan."""
    plan, _ = decompose_behaviors_with_diagnostics(
        fact_index,
        project_root,
        provider,
        client_root=client_root,
        repo_index=repo_index,
        frontend_char_budget=frontend_char_budget,
    )
    return plan


def decompose_behaviors_with_diagnostics(
    fact_index: FactIndex,
    project_root: Path,
    provider: IModelProvider,
    *,
    client_root: Optional[Path] = None,
    repo_index: Optional[RepoIndex] = None,
    frontend_char_budget: int = 28_000,
) -> Tuple[BehaviorPlan, DecomposeDiagnostics]:
    """Execute S1 decomposition and return (BehaviorPlan, DecomposeDiagnostics)."""
    sys_p, usr_p = build_decompose_prompts(
        fact_index,
        project_root,
        client_root=client_root,
        repo_index=repo_index,
        frontend_char_budget=frontend_char_budget,
    )
    warnings: List[str] = []
    used_schema_fallback = False

    with llm_call_stage("POC_S1_DECOMPOSE"):
        try:
            turn = provider.chat_turn(
                [
                    {"role": "system", "content": sys_p},
                    {"role": "user", "content": usr_p},
                ],
                temperature=0.0,
                max_tokens=8192,
                response_schema=BehaviorPlan,
            )
            if isinstance(turn.parsed_dict, dict):
                plan, parse_warns = parse_behavior_plan_resilient(turn.parsed_dict, fact_index)
                warnings.extend(parse_warns)
            else:
                plan = provider.generate_structured_json(
                    sys_p,
                    usr_p,
                    BehaviorPlan,
                    temperature=0.0,
                    max_tokens=8192,
                )
        except Exception as schema_exc:
            used_schema_fallback = True
            warnings.append(f"schema_mode_exception: {str(schema_exc).splitlines()[0][:160]}")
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
                plan, parse_warns = parse_behavior_plan_resilient(turn.parsed_dict, fact_index)
                warnings.extend(parse_warns)
            else:
                raise

    return ensure_behavior_coverage_with_diagnostics(
        plan,
        fact_index,
        warnings=warnings,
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
) -> BehaviorPlan:
    """Execute S1: decompose a page into BehaviorUnits + SharedContextAtoms with coverage guard."""
    return _decompose_with_provider(
        fact_index,
        project_root,
        provider,
        client_root=client_root,
        repo_index=repo_index,
        frontend_char_budget=frontend_char_budget,
    )
