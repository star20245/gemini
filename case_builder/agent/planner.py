"""0-LLM deterministic physical task planner consuming v2 `sections[]` and CodeGraph `dedup_exec_chars`."""
from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Set, Tuple

from ..config import ProgressivePolicy
from ..context.models import PageFacts
from ..context.progressive import (
    UnitProjector,
    build_action_index,
    compute_slice_exec_nodes,
    is_mandatory_action,
)
from ..entities import BehaviorUnitPlan
from ..frontend import ClientSectionSpec
from ..utils import norm_rel_path
from ..workspace import BackendSlice, PathNormalizer
from .models import ExecutionPlan

_ROUTE_NORMALIZER = PathNormalizer()
_NodeMap = Dict[Tuple[str, int, int], int]


def _format_display_route(s: BackendSlice) -> str:
    rp, rm = (s.route_path or s.route_name or "").strip(), (s.route_method or "").strip().upper()
    return f"{rm} {rp}" if (rm and rp and not rp.upper().startswith(f"{rm} ")) else (rp or rm)


def _static_path_segments(s: BackendSlice) -> List[str]:
    return [
        seg.split(".")[0].strip().lower()
        for seg in (s.route_path or s.route_name or "").strip().split("/")
        if seg and not seg.startswith((":", "{", "$"))
    ]


class ExecutionPlanner:
    """0-LLM physical task planner: 3 deterministic rules over `entry.sections` + CodeGraph `dedup_exec_chars`."""

    def __init__(self, policy: Optional[ProgressivePolicy] = None) -> None:
        self.policy = policy or ProgressivePolicy()

    @staticmethod
    def _union_nodes(rids: Sequence[str], nodes_by_rid: Dict[str, _NodeMap]) -> _NodeMap:
        merged: _NodeMap = {}
        for rid in rids:
            for k, sz in nodes_by_rid.get(rid, {}).items():
                if k not in merged:
                    merged[k] = sz
        return merged

    @classmethod
    def _exec_chars(cls, rids: Sequence[str], nodes_by_rid: Dict[str, _NodeMap]) -> int:
        return sum(cls._union_nodes(rids, nodes_by_rid).values())

    @classmethod
    def _pack_two_groups(
        cls,
        groups: List[List[str]],
        nodes_by_rid: Dict[str, _NodeMap],
    ) -> Tuple[List[str], List[str]]:
        """Greedily pack atomic route groups into two non-empty balanced halves minimizing CodeGraph duplication."""
        ordered = sorted(groups, key=lambda g: (-cls._exec_chars(g, nodes_by_rid), -len(g)))
        left, right = list(ordered[0]), []
        left_nodes, right_nodes = cls._union_nodes(left, nodes_by_rid), {}
        for grp in ordered[1:]:
            g_nodes = cls._union_nodes(grp, nodes_by_rid)
            if not right:
                right.extend(grp)
                right_nodes.update(g_nodes)
                continue
            l_inc = sum(sz for k, sz in g_nodes.items() if k not in left_nodes)
            r_inc = sum(sz for k, sz in g_nodes.items() if k not in right_nodes)
            l_key = (l_inc, sum(left_nodes.values()), len(left))
            r_key = (r_inc, sum(right_nodes.values()), len(right))
            if l_key <= r_key:
                left.extend(grp)
                left_nodes.update(g_nodes)
            else:
                right.extend(grp)
                right_nodes.update(g_nodes)
        return left, right

    @classmethod
    def _pack_by_minimal_marginal_cost(
        cls,
        rids: List[str],
        nodes_by_rid: Dict[str, _NodeMap],
        max_routes: int,
        max_chars: int,
    ) -> List[List[str]]:
        """Bin-pack routes by descending single-route exec_chars into buckets minimizing marginal CodeGraph increase."""
        order_idx = {rid: i for i, rid in enumerate(rids)}
        sorted_rids = sorted(rids, key=lambda r: (-sum(nodes_by_rid.get(r, {}).values()), order_idx[r]))
        buckets: List[List[str]] = []
        bucket_nodes: List[_NodeMap] = []
        bucket_totals: List[int] = []

        for rid in sorted_rids:
            r_nodes = nodes_by_rid.get(rid, {})
            best_i: Optional[int] = None
            best_key: Optional[Tuple[int, int, int, int]] = None
            for i, b in enumerate(buckets):
                if len(b) >= max_routes:
                    continue
                inc = sum(sz for k, sz in r_nodes.items() if k not in bucket_nodes[i])
                new_tot = bucket_totals[i] + inc
                if new_tot <= max_chars:
                    cand_key = (inc, new_tot, len(b), i)
                    if best_key is None or cand_key < best_key:
                        best_key = cand_key
                        best_i = i
            if best_i is not None:
                buckets[best_i].append(rid)
                bucket_nodes[best_i].update(r_nodes)
                bucket_totals[best_i] = sum(bucket_nodes[best_i].values())
            else:
                buckets.append([rid])
                bn = dict(r_nodes)
                bucket_nodes.append(bn)
                bucket_totals.append(sum(bn.values()))

        for b in buckets:
            b.sort(key=lambda r: order_idx[r])
        buckets.sort(key=lambda b: order_idx[b[0]])
        return buckets

    def _split_section_routes(
        self,
        rids: List[str],
        route_index: Dict[str, BackendSlice],
        nodes_by_rid: Dict[str, _NodeMap],
    ) -> List[List[str]]:
        """Recursively split an overloaded section's routes: controller -> static path sub-segment -> CodeGraph min-increment."""
        max_routes = self.policy.max_routes_per_unit
        max_chars = self.policy.max_unit_exec_chars
        if len(rids) <= 1 or (len(rids) <= max_routes and self._exec_chars(rids, nodes_by_rid) <= max_chars):
            return [rids]

        # Priority 1: backend controller_file grouping
        by_ctrl: Dict[str, List[str]] = {}
        for rid in rids:
            ctrl = norm_rel_path(route_index[rid].controller_file or "").lower() or "__external__"
            by_ctrl.setdefault(ctrl, []).append(rid)
        if len(by_ctrl) >= 2:
            left, right = self._pack_two_groups(list(by_ctrl.values()), nodes_by_rid)
            if left and right:
                return self._split_section_routes(left, route_index, nodes_by_rid) + self._split_section_routes(right, route_index, nodes_by_rid)

        # Priority 2: static path sub-segment after stripping common prefix
        seg_lists = {rid: _static_path_segments(route_index[rid]) for rid in rids}
        first_segs, clen = seg_lists[rids[0]], 0
        while clen < len(first_segs) and all(clen < len(seg_lists[r]) and seg_lists[r][clen] == first_segs[clen] for r in rids):
            clen += 1
        by_pfx: Dict[str, List[str]] = {}
        has_sub = False
        for rid in rids:
            segs = seg_lists[rid]
            has_sub = has_sub or len(segs) > clen + 1
            by_pfx.setdefault(segs[clen] if len(segs) > clen + 1 else "__root__", []).append(rid)
        if has_sub and len(by_pfx) >= 2:
            left, right = self._pack_two_groups(list(by_pfx.values()), nodes_by_rid)
            if left and right:
                return self._split_section_routes(left, route_index, nodes_by_rid) + self._split_section_routes(right, route_index, nodes_by_rid)

        # Priority 3: CodeGraph deduplicated minimal incremental bin-packing
        return self._pack_by_minimal_marginal_cost(rids, nodes_by_rid, max_routes, max_chars)

    @staticmethod
    def build_single_unit_plan(
        facts: PageFacts,
        projector: Optional[UnitProjector] = None,
    ) -> ExecutionPlan:
        """Build a single-unit (K=1) ExecutionPlan preserving Stage-2 KV-Cache fast-path."""
        route_index = projector.build_route_index(facts) if projector is not None else (
            dict(facts.route_index) if facts.route_index else {f"R{i:02d}": s for i, s in enumerate(facts.backend_slices, 1)}
        )
        action_index = dict(facts.action_index) if facts.action_index else build_action_index(facts.ui_rules.actions)
        fe_files = list(dict.fromkeys(
            norm_rel_path(f) for f in [facts.entry.component_path, *(facts.ui_rules.aggregated_components or ())] if norm_rel_path(f)
        ))
        u1 = BehaviorUnitPlan(
            unit_id="U1",
            unit_name=facts.entry.entry_title or "主流程",
            section_id=facts.entry.sections[0].section_id if len(facts.entry.sections) == 1 else "",
            is_primary_subtask=True,
            route_ids=list(route_index.keys()),
            route_paths=[_format_display_route(s) for s in route_index.values()],
            frontend_files=fe_files,
            action_ids=[aid for aid, act in action_index.items() if is_mandatory_action(act)],
        )
        return ExecutionPlan(is_progressive=False, units=[u1])

    def plan(self, facts: PageFacts, projector: Optional[UnitProjector] = None) -> ExecutionPlan:
        """0-LLM deterministic physical task plan: Rule 1 (light page K=1) -> Rule 2 (1 section = 1 Task) -> Rule 3 (overload split)."""
        route_index = projector.build_route_index(facts) if projector is not None else (
            dict(facts.route_index) if facts.route_index else {f"R{i:02d}": s for i, s in enumerate(facts.backend_slices, 1)}
        )
        action_index = dict(facts.action_index) if facts.action_index else build_action_index(facts.ui_rules.actions)
        mandatory_aids = [aid for aid, act in action_index.items() if is_mandatory_action(act)]
        max_single = projector.formatter.max_single_snippet_chars if projector is not None else 4000
        nodes_by_rid = {rid: compute_slice_exec_nodes(sl, max_single=max_single) for rid, sl in route_index.items()}
        all_rids = list(route_index.keys())

        # Rule 1: Light page -> K=1 fast-path (zero ThreadPool, 98%+ Stage-2 KV-Cache)
        if not self.policy.enabled or (
            len(all_rids) <= self.policy.max_routes_per_unit
            and self._exec_chars(all_rids, nodes_by_rid) <= self.policy.max_unit_exec_chars
        ):
            return self.build_single_unit_plan(facts, projector)

        route_norm = (projector.normalizer if projector is not None else None) or facts.route_normalizer or _ROUTE_NORMALIZER
        default_fe = list(dict.fromkeys(
            norm_rel_path(f) for f in [facts.entry.component_path, *(facts.ui_rules.aggregated_components or ())] if norm_rel_path(f)
        ))
        sections: List[ClientSectionSpec] = list(facts.entry.sections) if facts.entry.sections else [
            ClientSectionSpec(
                section_id="main",
                title=facts.entry.entry_title or "主视图",
                files=default_fe,
                actions=list(facts.ui_rules.actions),
                endpoints=list(facts.network_calls),
            )
        ]
        sec_ids = [s.section_id for s in sections]
        sec_id_set = set(sec_ids)
        entry_comp_l = norm_rel_path(facts.entry.component_path or "").lower()

        # Partition 100% of route_ids to their owning section (zero loss, zero duplication)
        rids_by_sec: Dict[str, List[str]] = {sid: [] for sid in sec_ids}
        calls_by_sec: Dict[str, List] = {sid: [] for sid in sec_ids}
        for nc in facts.network_calls:
            if nc.section_id in sec_id_set:
                calls_by_sec[nc.section_id].append(nc)
        for sec in sections:
            if not calls_by_sec[sec.section_id] and sec.endpoints:
                calls_by_sec[sec.section_id] = list(sec.endpoints)

        for rid, sl in route_index.items():
            rpath = sl.route_path or sl.route_name or ""
            owner: Optional[str] = None
            for sec in sections:
                if any(
                    route_norm.routes_match(nc.path or "", rpath, method_a=nc.method, method_b=sl.route_method)
                    for nc in calls_by_sec[sec.section_id]
                ):
                    owner = sec.section_id
                    break
            if owner is None:
                matched_nc = next(
                    (
                        nc for nc in facts.network_calls
                        if nc.api_file and route_norm.routes_match(nc.path or "", rpath, method_a=nc.method, method_b=sl.route_method)
                    ),
                    None,
                )
                if matched_nc and matched_nc.api_file:
                    af_l = norm_rel_path(matched_nc.api_file).lower()
                    for sec in sections:
                        sf_set = {norm_rel_path(f).lower() for f in sec.files}
                        if af_l in sf_set and af_l != entry_comp_l:
                            owner = sec.section_id
                            break
            rids_by_sec[owner or sec_ids[0]].append(rid)

        # Partition 100% of mandatory action_ids to their owning section
        aids_by_sec: Dict[str, List[str]] = {sid: [] for sid in sec_ids}
        rid_to_sec = {rid: sid for sid, rlist in rids_by_sec.items() for rid in rlist}
        for aid in mandatory_aids:
            act = action_index[aid]
            owner_sid = act.section_id if (act.section_id in sec_id_set) else None
            if owner_sid is None and (act.api_ref or "").strip():
                for rid, sl in route_index.items():
                    if route_norm.routes_match(act.api_ref, sl.route_path or sl.route_name or "", method_b=sl.route_method):
                        owner_sid = rid_to_sec.get(rid)
                        break
            if owner_sid is None and (act.source_file or "").strip():
                sf_l = norm_rel_path(act.source_file).lower()
                for sec in sections:
                    if sf_l in {norm_rel_path(f).lower() for f in sec.files}:
                        owner_sid = sec.section_id
                        break
            aids_by_sec[owner_sid or sec_ids[0]].append(aid)

        # Rule 2 & Rule 3: 1 section = 1 Task, or split overloaded section internally into primary + secondary sub-tasks
        units: List[BehaviorUnitPlan] = []
        for sec in sections:
            sec_rids = rids_by_sec[sec.section_id]
            sec_aids = aids_by_sec[sec.section_id]
            sec_files = list(dict.fromkeys(norm_rel_path(f) for f in sec.files if norm_rel_path(f)))
            if not sec_files and facts.entry.component_path:
                sec_files = [norm_rel_path(facts.entry.component_path)]
            sec_title = (sec.title or sec.section_id).strip()

            if not sec_rids:
                if sec_aids:
                    units.append(BehaviorUnitPlan(
                        unit_id="",
                        unit_name=sec_title,
                        section_id=sec.section_id,
                        is_primary_subtask=True,
                        route_ids=[],
                        route_paths=[],
                        frontend_files=sec_files,
                        frontend_focus=sec_title,
                        action_ids=list(sec_aids),
                    ))
                continue

            sub_buckets = self._split_section_routes(sec_rids, route_index, nodes_by_rid)
            if len(sub_buckets) == 1:
                b_rids = sub_buckets[0]
                units.append(BehaviorUnitPlan(
                    unit_id="",
                    unit_name=sec_title,
                    section_id=sec.section_id,
                    is_primary_subtask=True,
                    route_ids=list(b_rids),
                    route_paths=[_format_display_route(route_index[r]) for r in b_rids],
                    frontend_files=sec_files,
                    frontend_focus=sec_title,
                    action_ids=list(sec_aids),
                ))
                continue

            # Split overloaded section: api_ref buttons follow their route bucket; generic buttons stay on primary sub-task 0
            sub_actions: List[List[str]] = [[] for _ in sub_buckets]
            bucket_route_displays = [[_format_display_route(route_index[r]) for r in b] for b in sub_buckets]
            for aid in sec_aids:
                api_ref = (action_index[aid].api_ref or "").strip()
                hit_idx: Optional[int] = None
                if api_ref:
                    for bi, disp_routes in enumerate(bucket_route_displays):
                        if any(route_norm.routes_match(api_ref, rp) for rp in disp_routes):
                            hit_idx = bi
                            break
                sub_actions[hit_idx if hit_idx is not None else 0].append(aid)

            for bi, b_rids in enumerate(sub_buckets):
                is_primary = bi == 0
                uname = f"{sec_title}（主）" if is_primary else f"{sec_title}（接口组{bi + 1}）"
                units.append(BehaviorUnitPlan(
                    unit_id="",
                    unit_name=uname,
                    section_id=sec.section_id,
                    is_primary_subtask=is_primary,
                    route_ids=list(b_rids),
                    route_paths=bucket_route_displays[bi],
                    frontend_files=list(sec_files),
                    frontend_focus=sec_title,
                    action_ids=sub_actions[bi],
                ))

        if len(units) <= 1:
            return self.build_single_unit_plan(facts, projector)

        for idx, u in enumerate(units, 1):
            u.unit_id = f"U{idx}"
        return ExecutionPlan(is_progressive=True, units=units)
