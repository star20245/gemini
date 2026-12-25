"""Pure static route/action indexing, CodeGraph dedup volume helpers, and per-Task 24K UnitScope projection."""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from ..config import ProgressivePolicy, ProjectConfig
from ..entities import BehaviorUnitPlan
from ..frontend import IClientAdapter, SourceBlockSpec, UIActionSpec
from ..languages import fence_language_for_path
from ..utils import allocate_fair_budget, is_path_within, norm_rel_path, render_numbered_lines
from ..workspace import BackendSlice, GraphStore, PathNormalizer, RepoIndex
from .formatter import SliceFormatter, is_executable_kind, is_xml_snippet
from .models import (
    IMPLICIT_DIALOG_BUTTONS,
    AnomalySignal,
    PageFacts,
    UnitScope,
)

logger = logging.getLogger(__name__)
_ROUTE_ID_RE = re.compile(r"^R(\d+)$", re.IGNORECASE)
_ACTION_ID_RE = re.compile(r"^A(\d+)$", re.IGNORECASE)
MAX_UNIT_FRONTEND_SNIPPET_CHARS: int = 24_000


def action_identity_key(act: Any) -> Tuple[str, str, str, str, str, int]:
    """Canonical deterministic identity tuple for a UIActionSpec across Plan/Project/Critic."""
    return (
        re.sub(r"\s+", "", (getattr(act, "name", "") or "").strip()).lower(),
        re.sub(r"\s+", "", (getattr(act, "container", "") or "").strip()).lower(),
        (getattr(act, "widget_tag", "") or "").strip().lower(),
        re.sub(r"\s+", " ", (getattr(act, "api_ref", "") or "").strip()).lower(),
        norm_rel_path(getattr(act, "source_file", "") or "").lower(),
        int(getattr(act, "source_line", 0) or 0),
    )


def build_action_index(actions: Sequence[UIActionSpec]) -> Dict[str, UIActionSpec]:
    """Build canonical action_id ('A01'..'Ann') -> active UIActionSpec mapping."""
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


def compute_slice_exec_nodes(s: BackendSlice, max_single: int = 4000) -> Dict[Tuple[str, int, int], int]:
    """Extract deduplicated executable (non-XML) CodeGraph node char map for a single BackendSlice."""
    nodes: Dict[Tuple[str, int, int], int] = {}
    cap = max(1, int(max_single))
    for it in s.call_tree:
        if not it.code_snippet or not is_executable_kind(it.kind) or is_xml_snippet(it.file_path, it.kind):
            continue
        k = (it.file_path, it.start_line, it.end_line)
        if k not in nodes:
            nodes[k] = min(len(it.code_snippet), cap)
    return nodes


def dedup_exec_chars(slices: Sequence[BackendSlice], max_single: int = 4000) -> int:
    """Compute deduplicated executable CodeGraph node char volume across a group of BackendSlices."""
    merged: Dict[Tuple[str, int, int], int] = {}
    for s in slices or ():
        for k, sz in compute_slice_exec_nodes(s, max_single=max_single).items():
            if k not in merged:
                merged[k] = sz
    return sum(merged.values())


class UnitProjector:
    """Stateless projector turning whole-page `PageFacts` into deterministic indices and per-Task 24K `UnitScope` views."""

    MAX_TOTAL_FRONTEND_SNIPPET_CHARS = MAX_UNIT_FRONTEND_SNIPPET_CHARS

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

    compute_slice_exec_nodes = staticmethod(compute_slice_exec_nodes)
    dedup_exec_chars = staticmethod(dedup_exec_chars)

    def build_route_index(self, facts: PageFacts) -> Dict[str, BackendSlice]:
        """Return deterministic route_id ('R01'..'Rnn') -> BackendSlice mapping ordered by `entry.sections`."""
        slices = list(facts.backend_slices or ())
        if not slices:
            return {}
        normalizer = facts.route_normalizer or self.normalizer
        ordered: List[BackendSlice] = []
        used_idx: Set[int] = set()

        if facts.entry.sections:
            for sec in facts.entry.sections:
                sec_calls = [nc for nc in facts.network_calls if (nc.section_id or "") == sec.section_id]
                if not sec_calls:
                    sec_calls = list(sec.endpoints)
                for i, s in enumerate(slices):
                    if i in used_idx:
                        continue
                    rpath = s.route_path or s.route_name or ""
                    if any(
                        normalizer.routes_match(nc.path or "", rpath, method_a=nc.method, method_b=s.route_method)
                        for nc in sec_calls
                    ):
                        used_idx.add(i)
                        ordered.append(s)

        for i, s in enumerate(slices):
            if i not in used_idx:
                used_idx.add(i)
                ordered.append(s)

        return {f"R{idx:02d}": s for idx, s in enumerate(ordered, 1)}

    @staticmethod
    def build_action_index(facts: PageFacts) -> Dict[str, UIActionSpec]:
        """Return canonical action_id ('A01'..'Ann') -> active UIActionSpec mapping."""
        return build_action_index(facts.ui_rules.actions)

    def estimate_dynamic_backend_budget(self, slices: List[BackendSlice], *, ceiling: Optional[int] = None) -> int:
        """Estimate backend prompt budget from actual deduplicated executable CodeGraph node sizes."""
        eff_ceiling = self.policy.unit_backend_budget_ceiling if ceiling is None else int(ceiling)
        exec_chars = dedup_exec_chars(slices, max_single=self.formatter.max_single_snippet_chars)
        floor = self.formatter.max_backend_slice_chars
        return floor if exec_chars <= 0 else min(max(floor, eff_ceiling), max(floor, int(exec_chars * 1.15) + 4_000))

    def _render_task_frontend_blocks(
        self,
        facts: PageFacts,
        target_files: Sequence[str],
        *,
        char_budget: int = MAX_UNIT_FRONTEND_SNIPPET_CHARS,
    ) -> Tuple[List[SourceBlockSpec], List[str]]:
        """Render a Task's frontend files with its own dedicated 24K fair budget directly from disk."""
        client_abs = os.path.abspath(self.client_root)
        entry_rel = norm_rel_path(facts.entry.component_path or "")
        existing_by_rel: Dict[str, List[SourceBlockSpec]] = {}
        for sb in facts.ui_rules.source_blocks:
            k = norm_rel_path(sb.rel_path or "").lower()
            if k:
                existing_by_rel.setdefault(k, []).append(sb)

        ordered_rels = list(dict.fromkeys(norm_rel_path(f) for f in target_files if norm_rel_path(f)))
        if not ordered_rels and entry_rel:
            ordered_rels = [entry_rel]

        disk_loaded: List[Tuple[str, str, List[str]]] = []
        needs: Dict[str, int] = {}
        fallback_blocks: List[SourceBlockSpec] = []

        for rel in ordered_rels:
            full = os.path.normpath(os.path.join(client_abs, rel))
            lines: Optional[List[str]] = None
            if is_path_within(client_abs, full) and os.path.isfile(full):
                lines = self.client_index.read_lines(rel)
                if lines is None:
                    try:
                        with open(full, "r", encoding="utf-8", errors="ignore") as f:
                            lines = f.read().splitlines()
                    except OSError:
                        lines = None
            if lines:
                title = "主入口源码" if rel.lower() == entry_rel.lower() else "关联源码"
                disk_loaded.append((rel, title, lines))
                needs[rel] = min(char_budget, sum(len(ln) + 7 for ln in lines))
            elif (prev := existing_by_rel.get(rel.lower())):
                fallback_blocks.extend(prev)

        if not disk_loaded:
            blocks = fallback_blocks or list(facts.ui_rules.source_blocks)
            snips = list(dict.fromkeys(sb.rendered_snippet for sb in blocks if sb.rendered_snippet))
            return blocks, snips

        budgets = allocate_fair_budget(needs, char_budget)
        blocks: List[SourceBlockSpec] = []
        snips: List[str] = []
        for rel, title, lines in disk_loaded:
            budget = max(1, budgets.get(rel, char_budget))
            snippet, actual_end, truncated = render_numbered_lines(
                lines,
                start_line=1,
                char_budget=budget,
                truncation_hint="// ... (已截断，可按证据地图符号行号用 read_code_lines 定向补读)",
            )
            lang = fence_language_for_path(rel)
            rendered = f"### {title} ({rel})\n```{lang}\n{snippet}\n```"
            snips.append(rendered)
            blocks.append(SourceBlockSpec(
                rel_path=rel,
                title=title,
                lang=lang,
                start_line=1,
                end_line=actual_end,
                truncated=truncated,
                rendered_snippet=rendered,
            ))

        for fb in fallback_blocks:
            blocks.append(fb)
            if fb.rendered_snippet and fb.rendered_snippet not in snips:
                snips.append(fb.rendered_snippet)
        return blocks, snips

    def project_unit(
        self,
        facts: PageFacts,
        unit_plan: Optional[BehaviorUnitPlan] = None,
        *,
        is_unit_scoped: bool = False,
        sibling_summary: str = "",
    ) -> UnitScope:
        """Project `PageFacts` into a pure `UnitScope` with per-Task 24K frontend rendering and strong-ID action scoping."""
        normalizer = facts.route_normalizer or self.normalizer
        route_index = self.build_route_index(facts)
        action_index = self.build_action_index(facts)
        section_id = unit_plan.section_id if unit_plan is not None else ""
        is_primary_subtask = unit_plan.is_primary_subtask if unit_plan is not None else True

        if not is_unit_scoped or unit_plan is None:
            unit_id = unit_plan.unit_id if unit_plan is not None else "U1"
            unit_name = (unit_plan.unit_name if unit_plan is not None else "") or facts.entry.entry_title
            unit_slices = list(facts.backend_slices)
            unit_calls = list(facts.network_calls)
            route_ids = list(route_index.keys())
            assigned_action_ids = list(action_index.keys())
            assigned_action_specs = list(action_index.values())

            all_fe_files = [
                facts.entry.component_path,
                *(facts.ui_rules.aggregated_components or ()),
                *(sb.rel_path for sb in facts.ui_rules.source_blocks if sb.rel_path),
            ]
            if facts.ui_rules.source_blocks or any(
                os.path.isfile(os.path.join(self.client_root, norm_rel_path(f)))
                for f in all_fe_files if norm_rel_path(f)
            ):
                fe_blocks, fe_snips = self._render_task_frontend_blocks(facts, all_fe_files)
                unit_ui_rules = facts.ui_rules.model_copy(update={"source_blocks": fe_blocks, "raw_snippets": fe_snips})
            else:
                unit_ui_rules = facts.ui_rules

            unit_unresolved = dict(facts.unresolved_api_imports)
            unit_anomalies = list(facts.anomalies)
            if any(sb.truncated for sb in unit_ui_rules.source_blocks) and not any(
                a.code == "ANOMALY_TRUNCATED_SOURCE" for a in unit_anomalies
            ):
                unit_anomalies.append(AnomalySignal(
                    code="ANOMALY_TRUNCATED_SOURCE",
                    severity="LOW",
                    message="部分前端源码切片已按预算截断，如涉及深层校验或状态分支请用 `read_code_lines` 定向补读。",
                ))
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
            if unit_plan.route_ids and not unit_slices:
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

            target_fe_files = [
                *(unit_plan.frontend_files or ()),
                *(a.source_file for a in assigned_action_specs if (a.source_file or "").strip()),
            ]
            if not target_fe_files and facts.entry.component_path:
                target_fe_files = [facts.entry.component_path]

            unit_blocks, unit_snips = self._render_task_frontend_blocks(facts, target_fe_files)
            unit_fe_set = {
                norm_rel_path(f).lower()
                for f in [*(sb.rel_path for sb in unit_blocks if sb.rel_path), *target_fe_files]
                if norm_rel_path(f)
            }

            def _keep_by_origin_or_file(act: UIActionSpec) -> bool:
                return (
                    act.origin in ("widget", "runtime")
                    or not (act.source_file or "").strip()
                    or not unit_fe_set
                    or norm_rel_path(act.source_file).lower() in unit_fe_set
                )

            def _action_in_unit(act: UIActionSpec) -> bool:
                if act.status != "active":
                    if section_id and act.section_id:
                        return act.section_id == section_id
                    return _keep_by_origin_or_file(act)
                if action_identity_key(act) in assigned_key_set:
                    return True
                if act.origin == "runtime" or not (act.source_file or "").strip():
                    if section_id and act.section_id:
                        return act.section_id == section_id and is_primary_subtask
                    return is_primary_subtask
                if act.origin == "widget":
                    if section_id and act.section_id:
                        return act.section_id == section_id and (not is_mandatory_action(act))
                    return not is_mandatory_action(act)
                return (not is_mandatory_action(act)) and _keep_by_origin_or_file(act)

            unit_ui_rules = facts.ui_rules.model_copy(update={
                "raw_snippets": unit_snips,
                "source_blocks": unit_blocks,
                "actions": [a for a in facts.ui_rules.actions if _action_in_unit(a)],
            })

            unit_unresolved = {}
            if facts.unresolved_api_imports:
                unit_fe_rels = list(dict.fromkeys(
                    norm_rel_path(r) for r in [*(sb.rel_path for sb in unit_blocks if sb.rel_path), *target_fe_files] if norm_rel_path(r)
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
            section_id=section_id,
            is_primary_subtask=is_primary_subtask,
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
