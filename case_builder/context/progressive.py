"""Pure static S0 fact indexing and S2 UnitScope projection (zero Prompt text, zero ContextBuilder back-reference)."""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from ..config import ProgressivePolicy, ProjectConfig
from ..entities import BehaviorUnitPlan
from ..frontend import IClientAdapter, NetworkCall, UIActionSpec
from ..utils import norm_rel_path
from ..workspace import BackendSlice, GraphStore, PathNormalizer, RepoIndex
from .formatter import SliceFormatter, is_executable_kind, is_write_slice, is_xml_snippet
from .models import (
    IMPLICIT_DIALOG_BUTTONS,
    MAX_ACTIVE_UI_BUTTONS,
    AnomalySignal,
    PageFacts,
    UnitScope,
)

logger = logging.getLogger(__name__)
_ROUTE_ID_RE = re.compile(r"^R(\d+)$", re.IGNORECASE)
_ACTION_ID_RE = re.compile(r"^A(\d+)$", re.IGNORECASE)


def action_identity_key(act: Any) -> Tuple[str, str, str, str, str, int]:
    """Canonical deterministic identity tuple for a UIActionSpec across S0/S1/S2/Critic."""
    return (
        re.sub(r"\s+", "", (getattr(act, "name", "") or "").strip()).lower(),
        re.sub(r"\s+", "", (getattr(act, "container", "") or "").strip()).lower(),
        (getattr(act, "widget_tag", "") or "").strip().lower(),
        re.sub(r"\s+", " ", (getattr(act, "api_ref", "") or "").strip()).lower(),
        norm_rel_path(getattr(act, "source_file", "") or "").lower(),
        int(getattr(act, "source_line", 0) or 0),
    )


def build_action_index(actions: Sequence[UIActionSpec]) -> Dict[str, UIActionSpec]:
    """Build canonical S0 action_id ('A01'..'Ann') -> active UIActionSpec mapping."""
    active_btns = [
        a for a in (actions or ())
        if getattr(a, "status", "active") == "active" and (getattr(a, "name", "") or "").strip()
    ]
    if not active_btns:
        return {}
    ordered = sorted(
        active_btns,
        key=lambda a: 1 if re.sub(r"\s+", "", a.name.strip()).lower() in IMPLICIT_DIALOG_BUTTONS else 0,
    )
    index: Dict[str, UIActionSpec] = {}
    seen: Set[Tuple[str, str, str, str, str, int]] = set()
    a_idx = 0
    for act in ordered:
        key = action_identity_key(act)
        if key in seen:
            continue
        seen.add(key)
        a_idx += 1
        index[f"A{a_idx:02d}"] = act
    return index


def normalize_action_id(raw_id: str, valid_ids: Dict[str, UIActionSpec]) -> Optional[str]:
    tok = (raw_id or "").strip().upper()
    if not tok:
        return None
    if tok in valid_ids:
        return tok
    if m := _ACTION_ID_RE.match(tok):
        padded = f"A{int(m.group(1)):02d}"
        if padded in valid_ids:
            return padded
    return None


def is_mandatory_action(act: UIActionSpec) -> bool:
    """Return True when an active UI action must be explicitly covered by a unit's sub_use_cases[].buttons."""
    name = (act.name or "").strip()
    if not name or "{{" in name or "}}" in name or (act.trigger_condition or "").strip():
        return False
    return re.sub(r"\s+", "", name).lower() not in IMPLICIT_DIALOG_BUTTONS


class UnitProjector:
    """Stateless projector turning whole-page `PageFacts` into S0 indices and pure `UnitScope` views."""

    def __init__(
        self,
        *,
        formatter: SliceFormatter,
        normalizer: PathNormalizer,
        client_root: str,
        client_index: RepoIndex,
        client_adapter: IClientAdapter,
        graph_store: GraphStore,
        registered_routes: List[Dict[str, Any]],
        project_config: ProjectConfig,
        progressive_policy: ProgressivePolicy,
        to_project_rel: Callable[[str], str],
        detect_anomalies_fn: Callable[..., List[AnomalySignal]],
    ) -> None:
        self.formatter = formatter
        self.normalizer = normalizer
        self.client_root = client_root
        self.client_index = client_index
        self.client_adapter = client_adapter
        self.graph_store = graph_store
        self.registered_routes = registered_routes
        self.project_config = project_config
        self.policy = progressive_policy
        self._to_project_rel = to_project_rel
        self._detect_anomalies = detect_anomalies_fn

    @staticmethod
    def compact_module_label(path: str) -> str:
        norm = norm_rel_path(path)
        if not norm:
            return ""
        parts = [p for p in norm.split("/") if p]
        return "/".join(parts[-2:]) if len(parts) >= 2 else parts[0]

    def select_representative_leaf(self, s: BackendSlice) -> Optional[Any]:
        """Select the most semantically representative executable method in a route slice using pure structural signals."""
        exec_items = [
            it for it in s.call_tree
            if it.depth > 0
            and not self.formatter.is_noise_call_item(it)
            and not is_xml_snippet(it.file_path, it.kind)
            and is_executable_kind(it.kind)
        ]
        if not exec_items:
            return None
        min_depth_by_file: Dict[str, int] = {}
        for it in exec_items:
            fp = (it.file_path or "").replace("\\", "/").lower()
            if fp not in min_depth_by_file or it.depth < min_depth_by_file[fp]:
                min_depth_by_file[fp] = it.depth
        exec_items = [
            it for it in exec_items
            if it.depth == min_depth_by_file.get((it.file_path or "").replace("\\", "/").lower(), it.depth)
        ]
        segs = [seg for seg in (s.route_path or s.route_name or "").split("/") if seg and not seg.startswith((":", "{", "$"))]
        raw_stems = [re.sub(r"\.[a-z0-9]+$", "", seg.lower()) for seg in segs[-2:]]
        stems: List[str] = []
        for seg in segs[-2:]:
            base = re.sub(r"\.[a-z0-9]+$", "", seg)
            if len(base) >= 3:
                stems.append(base.lower())
            for part in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z]|$)", base):
                if len(part) >= 4:
                    stems.append(part.lower())
        stems = list(dict.fromkeys(stems))

        def _score(it: Any) -> Tuple[int, int, int]:
            fname = os.path.splitext(os.path.basename(it.file_path or ""))[0].lower()
            mname = (it.name or "").lower()
            stem_score = 0
            for st in stems:
                if st in raw_stems and (st == mname or st in mname or st in fname):
                    stem_score = max(stem_score, 18)
                elif st in mname or st in fname:
                    stem_score = max(stem_score, 10)
            score = stem_score + min(it.depth, 4) * 5
            snip_len = len((it.code_snippet or "").strip())
            if 0 < snip_len < 120:
                score -= 10
            elif snip_len >= 120:
                score += min(12, snip_len // 50)
            return (score, min(it.depth, 4), snip_len)

        return max(exec_items, key=_score)

    @staticmethod
    def _fact_clusters_signature(facts: PageFacts) -> Tuple[Any, ...]:
        return (
            (facts.entry.component_path or "").replace("\\", "/").strip().lower(),
            tuple(
                (s.route_id, s.route_path, s.route_name, s.route_method, s.controller_file, s.matched)
                for s in (facts.backend_slices or ())
            ),
            tuple(
                (nc.method, nc.path, nc.callee_name, nc.api_file, nc.source_line)
                for nc in (facts.network_calls or ())
            ),
            tuple(facts.ui_rules.aggregated_components or ()),
        )

    def compute_fact_clusters(
        self,
        facts: PageFacts,
    ) -> Dict[Tuple[str, str], List[Tuple[BackendSlice, List[str]]]]:
        """Deterministically group backend slices by (frontend_callsite_file, backend_module_path), cached per PageFacts."""
        sig = self._fact_clusters_signature(facts)
        cached = facts._fact_clusters_cache
        if cached is not None and cached[0] == sig:
            return {k: list(v) for k, v in cached[1].items()}

        entry_fe_norm = (facts.entry.component_path or "").replace("\\", "/").strip().lower()
        route_rows: List[Tuple[str, str, str, str, BackendSlice, List[str]]] = []
        for s in facts.backend_slices:
            callsites = self.formatter.find_frontend_callsites(s, facts.network_calls, facts.ui_rules)
            first_fe = (
                callsites[0].split("`")[1].split(":")[0].replace("\\", "/")
                if (callsites and "`" in callsites[0])
                else (facts.entry.component_path or "").replace("\\", "/")
            )
            ctrl_path = (norm_rel_path(s.controller_file) if (s.matched and s.controller_file) else "external") or "external"
            rpath = (s.route_path or s.route_name or "").strip()
            rmethod = (s.route_method or "").strip().upper()
            route_rows.append((first_fe, ctrl_path, rpath.lower(), rmethod, s, callsites))
        route_rows.sort(
            key=lambda item: (0 if item[0].lower() != entry_fe_norm else 1, item[0].lower(), item[1].lower(), item[2], item[3])
        )

        clusters: Dict[Tuple[str, str], List[Tuple[BackendSlice, List[str]]]] = {}
        for fe_f, ctrl_p, _, _, s, cs in route_rows:
            clusters.setdefault((fe_f, ctrl_p), []).append((s, cs))
        facts._fact_clusters_cache = (sig, {k: list(v) for k, v in clusters.items()})
        return clusters

    def build_route_index(self, facts: PageFacts) -> Dict[str, BackendSlice]:
        """Return canonical S0 route_id ('R01'..'Rnn') -> BackendSlice mapping matching build_lightweight_fact_index."""
        clusters = self.compute_fact_clusters(facts)
        index: Dict[str, BackendSlice] = {}
        r_idx = 0
        for items in clusters.values():
            for s, _ in items:
                r_idx += 1
                index[f"R{r_idx:02d}"] = s
        return index

    @staticmethod
    def build_action_index(facts: PageFacts) -> Dict[str, UIActionSpec]:
        """Return canonical S0 action_id ('A01'..'Ann') -> active UIActionSpec mapping."""
        return build_action_index(facts.ui_rules.actions)

    def build_lightweight_fact_index(self, facts: PageFacts) -> str:
        """S0: 0-LLM lightweight fact index (~3k-8k chars) for progressive disclosure decomposition."""
        lines: List[str] = [
            f"## 页面骨架事实索引: {facts.entry.entry_title} (`{facts.entry.route_path}`)",
            f"- 入口文件: `{facts.entry.component_path}`",
        ]
        if facts.menu_breadcrumb:
            lines.append(f"- 菜单层级: `{facts.menu_breadcrumb}`")

        fe_files = list(dict.fromkeys(
            r.replace("\\", "/") for r in [facts.entry.component_path, *facts.ui_rules.aggregated_components] if r
        ))
        for sb in facts.ui_rules.source_blocks:
            rel = (sb.rel_path or "").replace("\\", "/")
            if rel and rel not in fe_files:
                fe_files.append(rel)
        if fe_files:
            lines.append("\n### 前端文件大纲")
            for idx, rel in enumerate(fe_files[:12]):
                lc = self.client_index.line_count(rel)
                sym_str = ""
                syms: List[Dict[str, Any]] = []
                if self.graph_store.is_indexed():
                    syms = self.graph_store.get_file_symbols(self._to_project_rel(rel), limit=12)
                    if syms:
                        sym_str = " | 符号: " + ", ".join(f"{s['name']}(L{s['start_line']}-{s['end_line']})" for s in syms)
                if lc is not None and lc >= 120:
                    fine_syms = [s for s in syms if (s["end_line"] - s["start_line"]) < int(lc * 0.8)]
                    if len(fine_syms) < 3:
                        if outline := self.client_adapter.extract_component_outline(self.client_root, rel):
                            sym_str += f" | {outline}"
                lines.append(f"- [{'主入口' if idx == 0 else '关联文件'}] `{rel}` ({f'{lc} 行' if lc is not None else '未知行数'}{sym_str})")

        if facts.ui_rules.permissions:
            lines.append(f"\n### 权限标识\n- {', '.join(f'`{p}`' for p in facts.ui_rules.permissions[:20])}")

        action_index = self.build_action_index(facts)
        ordered_btns = list(action_index.values())
        if action_index:
            seen_b: Set[Tuple[str, str, str, str]] = set()
            btn_items: List[str] = []
            for aid, a in action_index.items():
                bk = (a.name.strip(), a.container.strip(), a.widget_tag.strip(), (a.api_ref or "").strip())
                if bk in seen_b:
                    continue
                seen_b.add(bk)
                ctx_tag = a.container or (f"<{a.widget_tag}>" if a.widget_tag else "")
                btn_items.append(f"{aid}:「{a.name.strip()}」" + (f"({ctx_tag})" if ctx_tag else ""))
            overflow_b = max(0, len(btn_items) - MAX_ACTIVE_UI_BUTTONS)
            suffix_b = f"（另有 {overflow_b} 个未展开）" if overflow_b else ""
            lines.append(
                f"\n### 前端活跃交互入口清单 (纯跳转与弹窗入口按钮也须归属到对应动作单元)\n- {', '.join(btn_items[:MAX_ACTIVE_UI_BUTTONS])}{suffix_b}"
            )
        if facts.referenced_dict_codes:
            lines.append(f"\n### 引用字典编码\n- {', '.join(f'`{d}`' for d in facts.referenced_dict_codes[:20])}")

        api_bound_actions = [a for a in ordered_btns if (a.api_ref or "").strip()]
        route_norm = facts.route_normalizer or self.normalizer

        def _bound_actions_suffix(slice_obj: BackendSlice, route_path: str) -> str:
            if not api_bound_actions:
                return ""
            matched_labels: List[str] = []
            seen_lbl: Set[Tuple[str, str]] = set()
            for act in api_bound_actions:
                if route_norm.routes_match(act.api_ref, route_path, method_b=slice_obj.route_method):
                    nm = act.name.strip()
                    ct = (act.container or "").strip() or (f"<{act.widget_tag.strip()}>" if (act.widget_tag or "").strip() else "")
                    if (nm, ct) not in seen_lbl:
                        seen_lbl.add((nm, ct))
                        matched_labels.append(f"「{nm}」" + (f"({ct})" if ct else ""))
            if not matched_labels:
                return ""
            extra = f" 等{len(matched_labels)}项" if len(matched_labels) > 3 else ""
            return f" | 绑定按钮: {', '.join(matched_labels[:3])}{extra}"

        lines.append("\n### 后端路由与确定性模块簇地图 (按前端调用组件 × 后端模块预聚簇)")
        entry_fe_norm = (facts.entry.component_path or "").replace("\\", "/").strip().lower()
        clusters = self.compute_fact_clusters(facts)
        large_thr = self.policy.max_routes_per_unit

        r_idx = 0
        for (fe_f, ctrl_p), items in clusters.items():
            is_sub_comp = bool(fe_f and entry_fe_norm and fe_f.lower() != entry_fe_norm)
            if is_sub_comp and len(items) >= 3:
                tag = "独立子组件簇 · 单独成单元，不与主入口混装"
            elif len(items) > large_thr:
                tag = "大模块簇 · 请按交互闭环拆分为多个纯净单元"
            elif len(items) >= 2:
                tag = "独立模块原子簇 · 保持完整或仅与强调用闭环路由合并"
            else:
                tag = "单路由 · 按调用闭环归入关联单元"
            ctrl_label = self.compact_module_label(ctrl_p) or "external"
            lines.append(f"\n#### 簇: `{fe_f or 'entry'}` × `{ctrl_label}` ({len(items)} 路由 | {tag})")
            for s, callsites in items:
                r_idx += 1
                rw = "WRITE" if is_write_slice(s) else "READ"
                rpath = s.route_path or s.route_name
                cs_txt = f" | 前端: {', '.join(callsites)}" if callsites else ""
                btn_txt = _bound_actions_suffix(s, rpath)
                if not s.matched:
                    lines.append(f"- R{r_idx:02d} | [{rw}|外部] `{s.route_method} {rpath}`{cs_txt}{btn_txt}")
                    continue
                deepest = self.select_representative_leaf(s)
                leaf_txt = f" | 代表方法(d{deepest.depth}): {self.compact_module_label(deepest.file_path)}:{deepest.name}" if deepest else ""
                tables = list(dict.fromkeys((ts.table_name or "").strip() for ts in s.table_schemas if (ts.table_name or "").strip()))[:4]
                tbl_txt = f" | 表: {', '.join(tables)}" if tables else ""
                lines.append(
                    f"- R{r_idx:02d} | [{rw}] `{s.route_method} {rpath}` | 入口: {self.compact_module_label(s.controller_file)}:{s.controller_line}{leaf_txt}{tbl_txt}{cs_txt}{btn_txt}"
                )
        return "\n".join(lines)

    def estimate_dynamic_backend_budget(self, slices: List[BackendSlice], *, ceiling: Optional[int] = None) -> int:
        """Estimate backend prompt budget from actual executable [start_line, end_line] snippet sizes."""
        eff_ceiling = self.policy.unit_backend_budget_ceiling if ceiling is None else int(ceiling)
        seen: Set[Tuple[str, int, int]] = set()
        exec_chars = 0
        max_single = self.formatter.max_single_snippet_chars
        for s in slices or []:
            for it in s.call_tree:
                if not it.code_snippet or not is_executable_kind(it.kind) or is_xml_snippet(it.file_path, it.kind):
                    continue
                k = (it.file_path, it.start_line, it.end_line)
                if k not in seen:
                    seen.add(k)
                    exec_chars += min(len(it.code_snippet), max_single)
        floor = self.formatter.max_backend_slice_chars
        return floor if exec_chars <= 0 else min(max(floor, eff_ceiling), max(floor, int(exec_chars * 1.15) + 4_000))

    def project_unit(
        self,
        facts: PageFacts,
        unit_plan: Optional[BehaviorUnitPlan] = None,
        *,
        is_unit_scoped: bool = False,
        shared_context: str = "",
        sibling_summary: str = "",
    ) -> UnitScope:
        """Project `PageFacts` into a pure `UnitScope` (strict strong-ID action screening, zero Prompt formatting)."""
        normalizer = facts.route_normalizer or self.normalizer
        route_index = self.build_route_index(facts)
        action_index = self.build_action_index(facts)

        if not is_unit_scoped or unit_plan is None:
            unit_id = unit_plan.unit_id if unit_plan is not None else "U1"
            unit_name = (unit_plan.unit_name if unit_plan is not None else "") or facts.entry.entry_title
            unit_slices = list(facts.backend_slices)
            unit_calls = list(facts.network_calls)
            unit_ui_rules = facts.ui_rules
            unit_unresolved = dict(facts.unresolved_api_imports)
            unit_anomalies = list(facts.anomalies)
            route_ids = list(route_index.keys())
            assigned_action_ids = list(action_index.keys())
            assigned_action_specs = list(action_index.values())
            client_snips = "\n\n".join(unit_ui_rules.raw_snippets) if unit_ui_rules.raw_snippets else "无额外脚本片段"
            backend_text, included_ranges, unread_cnt, trunc_cnt = self.formatter.format_backend_slices_detailed(
                unit_slices, network_calls=unit_calls, ui_rules=unit_ui_rules
            )
            net_summary = facts.net_summary or ("; ".join(f"{c.method} {c.path}" for c in unit_calls) or "无显式网络调用")
            focus_text = unit_plan.frontend_focus if unit_plan is not None else ""
        else:
            unit_id = unit_plan.unit_id or "U1"
            unit_name = unit_plan.unit_name or facts.entry.entry_title
            focus_text = (unit_plan.frontend_focus or "").strip()
            unit_slices = []
            route_ids = []
            seen_rids: Set[str] = set()
            for raw_rid in unit_plan.route_ids or []:
                tok = (raw_rid or "").strip().upper()
                if tok not in route_index:
                    if m := _ROUTE_ID_RE.match(tok):
                        tok = f"R{int(m.group(1)):02d}"
                if tok in route_index and tok not in seen_rids:
                    seen_rids.add(tok)
                    route_ids.append(tok)
                    unit_slices.append(route_index[tok])
            if not unit_slices:
                logger.warning(
                    "[UnitProjector] 单元 %s (%s) 路由编号命中 0 条切片 (route_ids=%s)，保留空切片上下文。",
                    unit_id, unit_name, list(unit_plan.route_ids or [])[:8],
                )

            unit_calls = [
                nc for nc in facts.network_calls
                if any(
                    normalizer.routes_match(nc.path or "", s.route_path or s.route_name or "", method_a=nc.method, method_b=s.route_method)
                    for s in unit_slices
                )
            ]

            wanted_fe = {f.replace("\\", "/").strip().lower() for f in (unit_plan.frontend_files or []) if f and f.strip()}
            entry_rel_l = (facts.entry.component_path or "").replace("\\", "/").lower()
            wanted_dirs = {os.path.dirname(f) for f in wanted_fe if "/" in f}
            known_views = {
                r.replace("\\", "/").strip().lower()
                for r in [facts.entry.component_path, *(facts.ui_rules.aggregated_components or [])]
                if r
            }

            def _fe_selected(rel_path: str) -> bool:
                rl = (rel_path or "").replace("\\", "/").strip().lower()
                if not rl:
                    return False
                if not wanted_fe:
                    return True
                if rl in wanted_fe or any(rl.endswith("/" + w) or w.endswith("/" + rl) for w in wanted_fe):
                    return True
                return os.path.dirname(rl) in wanted_dirs and rl not in known_views

            unit_blocks = [sb for sb in facts.ui_rules.source_blocks if _fe_selected(sb.rel_path)]
            if not unit_blocks and facts.ui_rules.source_blocks:
                unit_blocks = [
                    sb for sb in facts.ui_rules.source_blocks
                    if (sb.rel_path or "").replace("\\", "/").lower() == entry_rel_l
                ] or list(facts.ui_rules.source_blocks)
            unit_snips = list(dict.fromkeys(sb.rendered_snippet for sb in unit_blocks if sb.rendered_snippet))
            unit_fe_set = {(sb.rel_path or "").replace("\\", "/").strip().lower() for sb in unit_blocks if sb.rel_path} | wanted_fe

            # Strict strong-ID action projection: active mandatory buttons by unit_plan.action_ids; global/non-active by origin/file
            assigned_action_ids = []
            assigned_action_specs = []
            assigned_aid_set: Set[str] = set()
            for raw_aid in unit_plan.action_ids or []:
                norm_aid = normalize_action_id(raw_aid, action_index)
                if norm_aid and norm_aid not in assigned_aid_set:
                    assigned_aid_set.add(norm_aid)
                    assigned_action_ids.append(norm_aid)
                    assigned_action_specs.append(action_index[norm_aid])
            assigned_key_set = {action_identity_key(a) for a in assigned_action_specs}

            def _keep_by_origin_or_file(act: UIActionSpec) -> bool:
                return (
                    act.origin in ("widget", "runtime")
                    or not (act.source_file or "").strip()
                    or not unit_fe_set
                    or norm_rel_path(act.source_file).lower() in unit_fe_set
                )

            def _action_in_unit(act: UIActionSpec) -> bool:
                if act.status != "active":
                    return _keep_by_origin_or_file(act)
                if action_identity_key(act) in assigned_key_set:
                    return True
                if act.origin in ("widget", "runtime") or not (act.source_file or "").strip():
                    return True
                return (not is_mandatory_action(act)) and _keep_by_origin_or_file(act)

            unit_ui_rules = facts.ui_rules.model_copy(update={
                "raw_snippets": unit_snips,
                "source_blocks": unit_blocks,
                "actions": [a for a in facts.ui_rules.actions if _action_in_unit(a)],
            })

            unit_unresolved = {}
            if facts.unresolved_api_imports:
                unit_fe_rels = list(dict.fromkeys(
                    r.replace("\\", "/") for r in [*(sb.rel_path for sb in unit_blocks if sb.rel_path), *(unit_plan.frontend_files or [])] if r
                ))
                fe_chunks = [txt for rel in unit_fe_rels if (txt := self.client_index.read_text(rel))]
                if unit_snips:
                    fe_chunks.extend(unit_snips)
                unit_fe_corpus = "\n".join(fe_chunks)
                unit_call_api_files = {norm_rel_path(nc.api_file).lower() for nc in unit_calls if nc.api_file}
                for af, fns in facts.unresolved_api_imports.items():
                    af_norm = norm_rel_path(af).lower()
                    matched_fns = [
                        fn for fn in fns
                        if fn and (
                            (unit_fe_corpus and re.search(rf"(?<![A-Za-z0-9_$]){re.escape(fn)}(?![A-Za-z0-9_$])", unit_fe_corpus))
                            or (not unit_fe_corpus and af_norm in unit_call_api_files)
                        )
                    ]
                    if matched_fns:
                        unit_unresolved[af] = matched_fns

            unit_budget = self.estimate_dynamic_backend_budget(unit_slices)
            backend_text, included_ranges, unread_cnt, trunc_cnt = self.formatter.format_backend_slices_detailed(
                unit_slices, network_calls=unit_calls, ui_rules=unit_ui_rules, max_slice_chars=unit_budget
            )
            client_snips = "\n\n".join(unit_snips) if unit_snips else "无额外脚本片段"
            net_summary = (
                "; ".join(f"{c.method} {c.path}" for c in unit_calls)
                or "; ".join(f"{s.route_method} {s.route_path}" for s in unit_slices)
                or "无显式网络调用"
            )
            unit_anomalies = self._detect_anomalies(
                client_root=self.client_root,
                entry=facts.entry,
                ui_rules=unit_ui_rules,
                network_calls=unit_calls,
                backend_slices=unit_slices,
                registered_routes=self.registered_routes,
                project_config=self.project_config,
                unresolved_api_imports=unit_unresolved,
                repo_index=self.client_index,
            )

        manifest = self.formatter.build_evidence_manifest(
            facts.entry, unit_ui_rules, unit_calls, unit_slices, unit_unresolved, set(included_ranges.keys())
        )
        locked_skeleton = self.formatter.format_locked_skeleton(unit_calls, unit_slices)
        ui_action_skeleton = self.formatter.format_ui_action_skeleton(unit_ui_rules, unit_scope=is_unit_scoped)
        corpus = "\n\n".join(filter(None, [client_snips, backend_text]))

        return UnitScope(
            entry=facts.entry,
            unit_id=unit_id,
            unit_name=unit_name,
            is_unit_scoped=is_unit_scoped,
            ui_rules=unit_ui_rules,
            network_calls=unit_calls,
            backend_slices=unit_slices,
            anomalies=unit_anomalies,
            unresolved_api_imports=unit_unresolved,
            route_ids=route_ids,
            action_ids=assigned_action_ids,
            assigned_action_specs=assigned_action_specs,
            frontend_focus=focus_text,
            shared_context=shared_context,
            sibling_units_summary=sibling_summary,
            client_snippets_text=client_snips,
            backend_slice_text=backend_text,
            evidence_manifest_text=manifest,
            locked_skeleton_text=locked_skeleton,
            ui_action_skeleton_text=ui_action_skeleton,
            source_corpus=corpus,
            included_backend_ranges=included_ranges,
            supplemental_context=self.client_adapter.extract_verification_context(corpus),
            unread_index_count=unread_cnt,
            truncated_snippet_count=trunc_cnt,
            dict_context_text=facts.dict_context_text,
            unresolved_dict_codes=list(facts.unresolved_dict_codes),
            referenced_dict_codes=list(facts.referenced_dict_codes),
            known_roles=list(facts.known_roles),
            roles_text=facts.roles_text,
            menu_breadcrumb=facts.menu_breadcrumb,
            menu_code=facts.menu_code,
            net_summary=net_summary,
            route_normalizer=normalizer,
        )
