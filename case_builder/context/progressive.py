"""Pure static S0 fact indexing and S2 UnitScope projection (zero Prompt text, zero ContextBuilder back-reference)."""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from ..config import ProgressivePolicy, ProjectConfig
from ..entities import BehaviorUnitPlan
from ..frontend import IClientAdapter, UIActionSpec
from ..utils import norm_rel_path
from ..workspace import BackendSlice, GraphStore, PathNormalizer, RepoIndex
from .formatter import SliceFormatter, is_executable_kind, is_write_slice, is_xml_snippet
from .models import IMPLICIT_DIALOG_BUTTONS, MAX_ACTIVE_UI_BUTTONS, AnomalySignal, PageFacts, UnitScope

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


def is_mandatory_action(act: UIActionSpec) -> bool:
    """Return True when an active UI action must be explicitly covered by a unit's sub_use_cases[].buttons."""
    raw = (act.name or "").strip()
    norm = re.sub(r"\s+", "", raw).lower()
    return bool(norm and norm not in IMPLICIT_DIALOG_BUTTONS and "{{" not in raw and "}}" not in raw and not (act.trigger_condition or "").strip())


def build_action_index(actions: Sequence[UIActionSpec]) -> Dict[str, UIActionSpec]:
    """Build canonical S0 action_id ('A01'..'Ann') -> active UIActionSpec mapping."""
    active_btns = [a for a in (actions or ()) if getattr(a, "status", "active") == "active" and (getattr(a, "name", "") or "").strip()]
    if not active_btns:
        return {}
    ordered = sorted(active_btns, key=lambda a: 1 if re.sub(r"\s+", "", a.name.strip()).lower() in IMPLICIT_DIALOG_BUTTONS else 0)
    index: Dict[str, UIActionSpec] = {}
    seen: Set[Tuple[str, str, str, str, str, int]] = set()
    for act in ordered:
        key = action_identity_key(act)
        if key not in seen:
            seen.add(key)
            index[f"A{len(index) + 1:02d}"] = act
    return index


def normalize_action_id(raw_id: str, valid_ids: Dict[str, UIActionSpec]) -> Optional[str]:
    tok = (raw_id or "").strip().upper()
    if tok in valid_ids:
        return tok
    if (m := _ACTION_ID_RE.match(tok)) and (padded := f"A{int(m.group(1)):02d}") in valid_ids:
        return padded
    return None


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
        self.formatter, self.normalizer = formatter, normalizer
        self.client_root, self.client_index, self.client_adapter = client_root, client_index, client_adapter
        self.graph_store, self.registered_routes = graph_store, registered_routes
        self.project_config, self.policy = project_config, progressive_policy
        self._to_project_rel, self._detect_anomalies = to_project_rel, detect_anomalies_fn

    @staticmethod
    def compact_module_label(path: str) -> str:
        parts = [p for p in norm_rel_path(path).split("/") if p]
        return "/".join(parts[-2:]) if len(parts) >= 2 else (parts[0] if parts else "")

    def select_representative_leaf(self, s: BackendSlice) -> Optional[Any]:
        """Select the most semantically representative executable method in a route slice using pure structural signals."""
        exec_items = [
            it for it in s.call_tree
            if it.depth > 0 and not self.formatter.is_noise_call_item(it)
            and not is_xml_snippet(it.file_path, it.kind) and is_executable_kind(it.kind)
        ]
        if not exec_items:
            return None
        min_depth: Dict[str, int] = {}
        for it in exec_items:
            fp = (it.file_path or "").replace("\\", "/").lower()
            min_depth[fp] = min(it.depth, min_depth.get(fp, it.depth))
        exec_items = [it for it in exec_items if it.depth == min_depth.get((it.file_path or "").replace("\\", "/").lower(), it.depth)]

        segs = [seg for seg in (s.route_path or s.route_name or "").split("/") if seg and not seg.startswith((":", "{", "$"))][-2:]
        raw_stems = [re.sub(r"\.[a-z0-9]+$", "", seg.lower()) for seg in segs]
        stems = list(dict.fromkeys(
            tok.lower()
            for seg in segs
            for base in (re.sub(r"\.[a-z0-9]+$", "", seg),)
            for tok in ([base] if len(base) >= 3 else []) + [p for p in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z]|$)", base) if len(p) >= 4]
        ))

        def _score(it: Any) -> Tuple[int, int, int]:
            fname = os.path.splitext(os.path.basename(it.file_path or ""))[0].lower()
            mname = (it.name or "").lower()
            stem_score = max(
                (18 if (st in raw_stems and (st == mname or st in mname or st in fname)) else 10
                 for st in stems if st in mname or st in fname),
                default=0,
            )
            snip_len = len((it.code_snippet or "").strip())
            bonus = -10 if 0 < snip_len < 120 else (min(12, snip_len // 50) if snip_len >= 120 else 0)
            return (stem_score + min(it.depth, 4) * 5 + bonus, min(it.depth, 4), snip_len)

        return max(exec_items, key=_score)

    @staticmethod
    def _fact_clusters_signature(facts: PageFacts) -> Tuple[Any, ...]:
        return (
            (facts.entry.component_path or "").replace("\\", "/").strip().lower(),
            tuple((s.route_id, s.route_path, s.route_name, s.route_method, s.controller_file, s.matched) for s in (facts.backend_slices or ())),
            tuple((nc.method, nc.path, nc.callee_name, nc.api_file, nc.source_line) for nc in (facts.network_calls or ())),
            tuple(facts.ui_rules.aggregated_components or ()),
        )

    def compute_fact_clusters(self, facts: PageFacts) -> Dict[Tuple[str, str], List[Tuple[BackendSlice, List[str]]]]:
        """Deterministically group backend slices by (frontend_callsite_file, backend_module_path), cached per PageFacts."""
        sig = self._fact_clusters_signature(facts)
        if (cached := facts._fact_clusters_cache) is not None and cached[0] == sig:
            return {k: list(v) for k, v in cached[1].items()}

        entry_fe = (facts.entry.component_path or "").replace("\\", "/")
        entry_fe_norm = entry_fe.strip().lower()
        rows: List[Tuple[str, str, str, str, BackendSlice, List[str]]] = []
        for s in facts.backend_slices:
            cs = self.formatter.find_frontend_callsites(s, facts.network_calls, facts.ui_rules)
            first_fe = cs[0].split("`")[1].split(":")[0].replace("\\", "/") if (cs and "`" in cs[0]) else entry_fe
            ctrl_p = (norm_rel_path(s.controller_file) if (s.matched and s.controller_file) else "external") or "external"
            rows.append((first_fe, ctrl_p, (s.route_path or s.route_name or "").strip().lower(), (s.route_method or "").strip().upper(), s, cs))
        rows.sort(key=lambda it: (0 if it[0].lower() != entry_fe_norm else 1, it[0].lower(), it[1].lower(), it[2], it[3]))

        clusters: Dict[Tuple[str, str], List[Tuple[BackendSlice, List[str]]]] = {}
        for fe_f, ctrl_p, _, _, s, cs in rows:
            clusters.setdefault((fe_f, ctrl_p), []).append((s, cs))
        facts._fact_clusters_cache = (sig, {k: list(v) for k, v in clusters.items()})
        return clusters

    def build_route_index(self, facts: PageFacts) -> Dict[str, BackendSlice]:
        """Return canonical S0 route_id ('R01'..'Rnn') -> BackendSlice mapping matching build_lightweight_fact_index."""
        slices = [s for items in self.compute_fact_clusters(facts).values() for s, _ in items]
        return {f"R{i:02d}": s for i, s in enumerate(slices, 1)}

    @staticmethod
    def build_action_index(facts: PageFacts) -> Dict[str, UIActionSpec]:
        """Return canonical S0 action_id ('A01'..'Ann') -> active UIActionSpec mapping."""
        return build_action_index(facts.ui_rules.actions)

    def build_lightweight_fact_index(self, facts: PageFacts) -> str:
        """S0: 0-LLM lightweight fact index (~3k-8k chars) for progressive disclosure decomposition."""
        lines = [
            f"## 页面骨架事实索引: {facts.entry.entry_title} (`{facts.entry.route_path}`)",
            f"- 入口文件: `{facts.entry.component_path}`",
        ]
        if facts.menu_breadcrumb:
            lines.append(f"- 菜单层级: `{facts.menu_breadcrumb}`")

        fe_files = list(dict.fromkeys(
            r.replace("\\", "/")
            for r in [facts.entry.component_path, *facts.ui_rules.aggregated_components, *(sb.rel_path for sb in facts.ui_rules.source_blocks)]
            if r
        ))
        if fe_files:
            lines.append("\n### 前端文件大纲")
            for idx, rel in enumerate(fe_files[:12]):
                lc = self.client_index.line_count(rel)
                syms = self.graph_store.get_file_symbols(self._to_project_rel(rel), limit=12) if self.graph_store.is_indexed() else []
                sym_str = (" | 符号: " + ", ".join(f"{s['name']}(L{s['start_line']}-{s['end_line']})" for s in syms)) if syms else ""
                if lc is not None and lc >= 120 and len([s for s in syms if (s["end_line"] - s["start_line"]) < int(lc * 0.8)]) < 3:
                    if outline := self.client_adapter.extract_component_outline(self.client_root, rel):
                        sym_str += f" | {outline}"
                lines.append(f"- [{'主入口' if idx == 0 else '关联文件'}] `{rel}` ({f'{lc} 行' if lc is not None else '未知行数'}{sym_str})")

        if facts.ui_rules.permissions:
            lines.append(f"\n### 权限标识\n- {', '.join(f'`{p}`' for p in facts.ui_rules.permissions[:20])}")

        action_index = self.build_action_index(facts)
        if action_index:
            seen_b: Set[Tuple[str, str, str, str]] = set()
            btn_items: List[str] = []
            for aid, a in action_index.items():
                bk = (a.name.strip(), a.container.strip(), a.widget_tag.strip(), (a.api_ref or "").strip())
                if bk not in seen_b:
                    seen_b.add(bk)
                    ctx_tag = a.container or (f"<{a.widget_tag}>" if a.widget_tag else "")
                    btn_items.append(f"{aid}:「{a.name.strip()}」" + (f"({ctx_tag})" if ctx_tag else ""))
            overflow_b = max(0, len(btn_items) - MAX_ACTIVE_UI_BUTTONS)
            suffix_b = f"（另有 {overflow_b} 个未展开）" if overflow_b else ""
            lines.append(f"\n### 前端活跃交互入口清单 (纯跳转与弹窗入口按钮也须归属到对应动作单元)\n- {', '.join(btn_items[:MAX_ACTIVE_UI_BUTTONS])}{suffix_b}")
        if facts.referenced_dict_codes:
            lines.append(f"\n### 引用字典编码\n- {', '.join(f'`{d}`' for d in facts.referenced_dict_codes[:20])}")

        api_bound = [a for a in action_index.values() if (a.api_ref or "").strip()]
        route_norm = facts.route_normalizer or self.normalizer

        def _bound_actions_suffix(sl: BackendSlice, rpath: str) -> str:
            labels = list(dict.fromkeys(
                f"「{a.name.strip()}」" + (f"({ct})" if (ct := (a.container or "").strip() or (f"<{a.widget_tag.strip()}>" if (a.widget_tag or "").strip() else "")) else "")
                for a in api_bound if route_norm.routes_match(a.api_ref, rpath, method_b=sl.route_method)
            ))
            return f" | 绑定按钮: {', '.join(labels[:3])}{f' 等{len(labels)}项' if len(labels) > 3 else ''}" if labels else ""

        lines.append("\n### 后端路由与确定性模块簇地图 (按前端调用组件 × 后端模块预聚簇)")
        entry_fe_norm = (facts.entry.component_path or "").replace("\\", "/").strip().lower()
        large_thr, r_idx = self.policy.max_routes_per_unit, 0
        for (fe_f, ctrl_p), items in self.compute_fact_clusters(facts).items():
            is_sub = bool(fe_f and entry_fe_norm and fe_f.lower() != entry_fe_norm)
            tag = (
                "独立子组件簇 · 单独成单元，不与主入口混装" if (is_sub and len(items) >= 3)
                else "大模块簇 · 请按交互闭环拆分为多个纯净单元" if len(items) > large_thr
                else "独立模块原子簇 · 保持完整或仅与强调用闭环路由合并" if len(items) >= 2
                else "单路由 · 按调用闭环归入关联单元"
            )
            lines.append(f"\n#### 簇: `{fe_f or 'entry'}` × `{self.compact_module_label(ctrl_p) or 'external'}` ({len(items)} 路由 | {tag})")
            for s, callsites in items:
                r_idx += 1
                rw, rpath = ("WRITE" if is_write_slice(s) else "READ"), (s.route_path or s.route_name)
                cs_txt = f" | 前端: {', '.join(callsites)}" if callsites else ""
                btn_txt = _bound_actions_suffix(s, rpath)
                if not s.matched:
                    lines.append(f"- R{r_idx:02d} | [{rw}|外部] `{s.route_method} {rpath}`{cs_txt}{btn_txt}")
                    continue
                leaf = self.select_representative_leaf(s)
                leaf_txt = f" | 代表方法(d{leaf.depth}): {self.compact_module_label(leaf.file_path)}:{leaf.name}" if leaf else ""
                tables = list(dict.fromkeys((ts.table_name or "").strip() for ts in s.table_schemas if (ts.table_name or "").strip()))[:4]
                tbl_txt = f" | 表: {', '.join(tables)}" if tables else ""
                lines.append(f"- R{r_idx:02d} | [{rw}] `{s.route_method} {rpath}` | 入口: {self.compact_module_label(s.controller_file)}:{s.controller_line}{leaf_txt}{tbl_txt}{cs_txt}{btn_txt}")
        return "\n".join(lines)

    def estimate_dynamic_backend_budget(self, slices: List[BackendSlice], *, ceiling: Optional[int] = None) -> int:
        """Estimate backend prompt budget from actual executable [start_line, end_line] snippet sizes."""
        eff_ceiling = self.policy.unit_backend_budget_ceiling if ceiling is None else int(ceiling)
        seen: Set[Tuple[str, int, int]] = set()
        exec_chars, max_single = 0, self.formatter.max_single_snippet_chars
        for s in slices or []:
            for it in s.call_tree:
                if it.code_snippet and is_executable_kind(it.kind) and not is_xml_snippet(it.file_path, it.kind):
                    k = (it.file_path, it.start_line, it.end_line)
                    if k not in seen:
                        seen.add(k)
                        exec_chars += min(len(it.code_snippet), max_single)
        floor = self.formatter.max_backend_slice_chars
        return floor if exec_chars <= 0 else min(max(floor, eff_ceiling), max(floor, int(exec_chars * 1.15) + 4_000))

    def _filter_unit_unresolved(
        self, facts: PageFacts, unit_blocks: Sequence[Any], unit_snips: Sequence[str],
        unit_calls: Sequence[Any], frontend_files: Sequence[str],
    ) -> Dict[str, List[str]]:
        if not facts.unresolved_api_imports:
            return {}
        fe_rels = list(dict.fromkeys(r.replace("\\", "/") for r in [*(sb.rel_path for sb in unit_blocks if sb.rel_path), *frontend_files] if r))
        corpus = "\n".join([*(txt for rel in fe_rels if (txt := self.client_index.read_text(rel))), *unit_snips])
        call_api_files = {norm_rel_path(nc.api_file).lower() for nc in unit_calls if nc.api_file}
        out: Dict[str, List[str]] = {}
        for af, fns in facts.unresolved_api_imports.items():
            af_norm = norm_rel_path(af).lower()
            matched = [
                fn for fn in fns
                if fn and ((corpus and re.search(rf"(?<![A-Za-z0-9_$]){re.escape(fn)}(?![A-Za-z0-9_$])", corpus)) or (not corpus and af_norm in call_api_files))
            ]
            if matched:
                out[af] = matched
        return out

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
        route_index, action_index = self.build_route_index(facts), self.build_action_index(facts)

        if not is_unit_scoped or unit_plan is None:
            unit_id = unit_plan.unit_id if unit_plan is not None else "U1"
            unit_name = (unit_plan.unit_name if unit_plan is not None else "") or facts.entry.entry_title
            focus_text = unit_plan.frontend_focus if unit_plan is not None else ""
            unit_slices, unit_calls, unit_ui_rules = list(facts.backend_slices), list(facts.network_calls), facts.ui_rules
            unit_unresolved, unit_anomalies = dict(facts.unresolved_api_imports), list(facts.anomalies)
            route_ids = list(route_index.keys())
            assigned_action_ids, assigned_action_specs = list(action_index.keys()), list(action_index.values())
            client_snips = "\n\n".join(unit_ui_rules.raw_snippets) if unit_ui_rules.raw_snippets else "无额外脚本片段"
            backend_text, included_ranges, unread_cnt, trunc_cnt = self.formatter.format_backend_slices_detailed(
                unit_slices, network_calls=unit_calls, ui_rules=unit_ui_rules
            )
            net_summary = facts.net_summary or ("; ".join(f"{c.method} {c.path}" for c in unit_calls) or "无显式网络调用")
        else:
            unit_id = unit_plan.unit_id or "U1"
            unit_name = unit_plan.unit_name or facts.entry.entry_title
            focus_text = (unit_plan.frontend_focus or "").strip()
            route_ids, unit_slices, seen_rids = [], [], set()
            for raw_rid in unit_plan.route_ids or []:
                tok = (raw_rid or "").strip().upper()
                if tok not in route_index and (m := _ROUTE_ID_RE.match(tok)):
                    tok = f"R{int(m.group(1)):02d}"
                if tok in route_index and tok not in seen_rids:
                    seen_rids.add(tok)
                    route_ids.append(tok)
                    unit_slices.append(route_index[tok])
            if not unit_slices:
                logger.warning("[UnitProjector] 单元 %s (%s) 路由编号命中 0 条切片 (route_ids=%s)，保留空切片上下文。", unit_id, unit_name, list(unit_plan.route_ids or [])[:8])

            unit_calls = [
                nc for nc in facts.network_calls
                if any(normalizer.routes_match(nc.path or "", s.route_path or s.route_name or "", method_a=nc.method, method_b=s.route_method) for s in unit_slices)
            ]
            wanted_fe = {f.replace("\\", "/").strip().lower() for f in (unit_plan.frontend_files or []) if f and f.strip()}
            entry_rel_l = (facts.entry.component_path or "").replace("\\", "/").lower()
            wanted_dirs = {os.path.dirname(f) for f in wanted_fe if "/" in f}
            known_views = {r.replace("\\", "/").strip().lower() for r in [facts.entry.component_path, *(facts.ui_rules.aggregated_components or [])] if r}

            def _fe_selected(rel_path: str) -> bool:
                rl = (rel_path or "").replace("\\", "/").strip().lower()
                if not rl:
                    return False
                if not wanted_fe or rl in wanted_fe or any(rl.endswith("/" + w) or w.endswith("/" + rl) for w in wanted_fe):
                    return True
                return os.path.dirname(rl) in wanted_dirs and rl not in known_views

            unit_blocks = [sb for sb in facts.ui_rules.source_blocks if _fe_selected(sb.rel_path)]
            if not unit_blocks and facts.ui_rules.source_blocks:
                unit_blocks = [sb for sb in facts.ui_rules.source_blocks if (sb.rel_path or "").replace("\\", "/").lower() == entry_rel_l] or list(facts.ui_rules.source_blocks)
            unit_snips = list(dict.fromkeys(sb.rendered_snippet for sb in unit_blocks if sb.rendered_snippet))
            unit_fe_set = {(sb.rel_path or "").replace("\\", "/").strip().lower() for sb in unit_blocks if sb.rel_path} | wanted_fe

            assigned_action_ids = list(dict.fromkeys(naid for raw in (unit_plan.action_ids or []) if (naid := normalize_action_id(raw, action_index))))
            assigned_action_specs = [action_index[aid] for aid in assigned_action_ids]
            assigned_keys = {action_identity_key(a) for a in assigned_action_specs}

            def _keep_file(act: UIActionSpec) -> bool:
                return act.origin in ("widget", "runtime") or not (act.source_file or "").strip() or not unit_fe_set or norm_rel_path(act.source_file).lower() in unit_fe_set

            def _action_in_unit(act: UIActionSpec) -> bool:
                if act.status != "active":
                    return _keep_file(act)
                return (
                    action_identity_key(act) in assigned_keys
                    or act.origin in ("widget", "runtime")
                    or not (act.source_file or "").strip()
                    or ((not is_mandatory_action(act)) and _keep_file(act))
                )

            unit_ui_rules = facts.ui_rules.model_copy(update={
                "raw_snippets": unit_snips, "source_blocks": unit_blocks,
                "actions": [a for a in facts.ui_rules.actions if _action_in_unit(a)],
            })
            unit_unresolved = self._filter_unit_unresolved(facts, unit_blocks, unit_snips, unit_calls, unit_plan.frontend_files or ())
            backend_text, included_ranges, unread_cnt, trunc_cnt = self.formatter.format_backend_slices_detailed(
                unit_slices, network_calls=unit_calls, ui_rules=unit_ui_rules,
                max_slice_chars=self.estimate_dynamic_backend_budget(unit_slices),
            )
            client_snips = "\n\n".join(unit_snips) if unit_snips else "无额外脚本片段"
            net_summary = "; ".join(f"{c.method} {c.path}" for c in unit_calls) or "; ".join(f"{s.route_method} {s.route_path}" for s in unit_slices) or "无显式网络调用"
            unit_anomalies = self._detect_anomalies(
                client_root=self.client_root, entry=facts.entry, ui_rules=unit_ui_rules, network_calls=unit_calls,
                backend_slices=unit_slices, registered_routes=self.registered_routes, project_config=self.project_config,
                unresolved_api_imports=unit_unresolved, repo_index=self.client_index,
            )

        manifest = self.formatter.build_evidence_manifest(facts.entry, unit_ui_rules, unit_calls, unit_slices, unit_unresolved, set(included_ranges.keys()))
        corpus = "\n\n".join(filter(None, [client_snips, backend_text]))
        return UnitScope(
            entry=facts.entry, unit_id=unit_id, unit_name=unit_name, is_unit_scoped=is_unit_scoped,
            ui_rules=unit_ui_rules, network_calls=unit_calls, backend_slices=unit_slices, anomalies=unit_anomalies,
            unresolved_api_imports=unit_unresolved, route_ids=route_ids, action_ids=assigned_action_ids,
            assigned_action_specs=assigned_action_specs, frontend_focus=focus_text, shared_context=shared_context,
            sibling_units_summary=sibling_summary, client_snippets_text=client_snips, backend_slice_text=backend_text,
            evidence_manifest_text=manifest, locked_skeleton_text=self.formatter.format_locked_skeleton(unit_calls, unit_slices),
            ui_action_skeleton_text=self.formatter.format_ui_action_skeleton(unit_ui_rules, unit_scope=is_unit_scoped),
            source_corpus=corpus, included_backend_ranges=included_ranges,
            supplemental_context=self.client_adapter.extract_verification_context(corpus),
            unread_index_count=unread_cnt, truncated_snippet_count=trunc_cnt,
            dict_context_text=facts.dict_context_text, unresolved_dict_codes=list(facts.unresolved_dict_codes),
            referenced_dict_codes=list(facts.referenced_dict_codes), known_roles=list(facts.known_roles),
            roles_text=facts.roles_text, menu_breadcrumb=facts.menu_breadcrumb, menu_code=facts.menu_code,
            net_summary=net_summary, route_normalizer=normalizer,
        )
