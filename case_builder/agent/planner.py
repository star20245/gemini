"""Stage 2 (Plan): unified ExecutionPlanner with 0-LLM U=1 fast-path and deterministic R+A strong-ID reconciliation."""
from __future__ import annotations

import logging
import re
from typing import Dict, List, Optional, Set, Tuple

from ..config import ProgressivePolicy
from ..context.models import IMPLICIT_DIALOG_BUTTONS, PageFacts
from ..context.progressive import UnitProjector, build_action_index, normalize_action_id
from ..entities import BehaviorUnitPlan, PageBehaviorPlan
from ..frontend import UIActionSpec
from ..llm.provider import GatewayRequestError, IModelProvider, llm_call_stage
from ..utils import norm_rel_path
from ..workspace import BackendSlice, PathNormalizer
from .models import ExecutionPlan
from .prompts import build_s1_decompose_prompt

logger = logging.getLogger(__name__)
_ROUTE_ID_RE = re.compile(r"^R(\d+)$", re.IGNORECASE)
_ROUTE_NORMALIZER = PathNormalizer()


def _format_display_route(s: BackendSlice) -> str:
    rp, rm = (s.route_path or s.route_name or "").strip(), (s.route_method or "").strip().upper()
    return f"{rm} {rp}" if (rm and rp and not rp.upper().startswith(f"{rm} ")) else (rp or rm)


def _normalize_route_id(raw_id: str, valid_ids: Dict[str, BackendSlice]) -> Optional[str]:
    tok = (raw_id or "").strip().upper()
    if tok in valid_ids:
        return tok
    if (m := _ROUTE_ID_RE.match(tok)) and (padded := f"R{int(m.group(1)):02d}") in valid_ids:
        return padded
    return None


def _is_mandatory_action(act: UIActionSpec) -> bool:
    raw = (act.name or "").strip()
    norm = re.sub(r"\s+", "", raw).lower()
    return bool(norm and norm not in IMPLICIT_DIALOG_BUTTONS and "{{" not in raw and "}}" not in raw and not (act.trigger_condition or "").strip())


def _path_segments(s: BackendSlice) -> List[str]:
    return [seg for seg in (s.route_path or s.route_name or "").strip().lower().split("/") if seg]


def _static_path_segments(s: BackendSlice) -> List[str]:
    return [seg.split(".")[0].strip().lower() for seg in (s.route_path or s.route_name or "").strip().split("/") if seg and not seg.startswith((":", "{", "$"))]


def _common_prefix_len(a: List[str], b: List[str]) -> int:
    n = 0
    for sa, sb in zip(a, b):
        if sa != sb:
            break
        n += 1
    return n


def _pack_atomic_groups(groups: List[List[str]], max_per_unit: int) -> Tuple[List[str], List[str]]:
    ordered = sorted(groups, key=len, reverse=True)
    left, right = list(ordered[0]), []
    for grp in ordered[1:]:
        if not right:
            right.extend(grp)
        elif len(left) <= len(right) and len(left) + len(grp) <= max_per_unit:
            left.extend(grp)
        else:
            right.extend(grp)
    return left, right


class ExecutionPlanner:
    """Produces an ExecutionPlan: U=1 fast-path (0 LLM) for regular pages, U=K R+A partitioned plan for heavy pages."""

    DEFAULT_MAX_UNITS = 8
    DEFAULT_MAX_ROUTES_PER_UNIT = 6

    def __init__(self, provider: Optional[IModelProvider], policy: Optional[ProgressivePolicy] = None) -> None:
        self.provider = provider
        self.policy = policy or ProgressivePolicy()

    @classmethod
    def unit_capacity_bounds(cls, total_routes: int, policy: Optional[ProgressivePolicy] = None) -> Tuple[int, int]:
        max_units_cap = policy.max_units if policy is not None else cls.DEFAULT_MAX_UNITS
        max_per_unit = policy.max_routes_per_unit if policy is not None else cls.DEFAULT_MAX_ROUTES_PER_UNIT
        return max(2, min(max_units_cap, max(2, (max(1, total_routes) + 1) // 2))), max_per_unit

    def should_decompose(self, facts: PageFacts, projector: Optional[UnitProjector], *, max_steps: int) -> bool:
        policy = self.policy
        if not policy.enabled or projector is None or max_steps <= 1:
            return False
        matched = [s for s in facts.backend_slices if s.matched]
        if len(facts.network_calls) >= policy.MIN_NETWORK_CALLS:
            return True
        if len(matched) < policy.MIN_MATCHED_SLICES:
            return False
        clusters = projector.compute_fact_clusters(facts)
        matched_clusters = [c for items in clusters.values() if (c := [s for s, _ in items if s.matched])]
        if max((len(c) for c in matched_clusters), default=0) >= policy.LARGE_CLUSTER_MIN or len(matched_clusters) >= 2:
            return True
        if len(matched) >= policy.ALT_MIN_SLICES:
            return sum(len(it.code_snippet or "") for s in matched for it in s.call_tree if it.depth == 0 and it.code_snippet) >= policy.ALT_MIN_D0_CHARS
        return False

    @staticmethod
    def build_single_unit_plan(
        facts: PageFacts, projector: Optional[UnitProjector] = None, *, fact_index_markdown: str = "",
    ) -> ExecutionPlan:
        route_index = projector.build_route_index(facts) if projector is not None else (
            dict(facts.route_index) if facts.route_index else {f"R{i:02d}": s for i, s in enumerate(facts.backend_slices, 1)}
        )
        action_index = dict(facts.action_index) if facts.action_index else build_action_index(facts.ui_rules.actions)
        u1 = BehaviorUnitPlan(
            unit_id="U1",
            unit_name=facts.entry.entry_title or "主流程",
            route_ids=list(route_index.keys()),
            route_paths=[_format_display_route(s) for s in route_index.values()],
            frontend_files=[facts.entry.component_path] if facts.entry.component_path else [],
            action_ids=[aid for aid, act in action_index.items() if _is_mandatory_action(act)],
        )
        return ExecutionPlan(is_progressive=False, page_summary="", shared_context="", units=[u1], fact_index_markdown=fact_index_markdown)

    @staticmethod
    def reconcile_plan(
        plan: PageBehaviorPlan,
        facts: PageFacts,
        *,
        route_index: Optional[Dict[str, BackendSlice]] = None,
        action_index: Optional[Dict[str, UIActionSpec]] = None,
        policy: Optional[ProgressivePolicy] = None,
        normalizer: Optional[PathNormalizer] = None,
    ) -> Optional[PageBehaviorPlan]:
        """Deterministically enforce 100% mutually exclusive R+A coverage with zero Chinese tokenization/2-gram scoring."""
        route_norm = normalizer or facts.route_normalizer or _ROUTE_NORMALIZER
        eff_actions = dict(action_index) if action_index is not None else (dict(facts.action_index) if facts.action_index else build_action_index(facts.ui_rules.actions))
        eff_routes = dict(route_index) if route_index is not None else (dict(facts.route_index) if facts.route_index else {f"R{i:02d}": s for i, s in enumerate(facts.backend_slices, 1)})
        if not eff_routes:
            return None

        mandatory_aids: Set[str] = {aid for aid, a in eff_actions.items() if _is_mandatory_action(a)}
        ctrl_by_id = {rid: (s.controller_file or "").strip().lower() for rid, s in eff_routes.items()}
        segs_by_id = {rid: _path_segments(s) for rid, s in eff_routes.items()}
        default_fe = [facts.entry.component_path] if facts.entry.component_path else []

        assigned_r, assigned_a, clean_units = set(), set(), []
        for u in plan.units:
            kept_r = []
            for raw_rid in u.route_ids or []:
                if (nrid := _normalize_route_id(raw_rid, eff_routes)) and nrid not in assigned_r:
                    assigned_r.add(nrid)
                    kept_r.append(nrid)
            if not kept_r:
                continue
            kept_a = []
            for raw_aid in u.action_ids or []:
                if (naid := normalize_action_id(raw_aid, eff_actions)) and naid in mandatory_aids and naid not in assigned_a:
                    assigned_a.add(naid)
                    kept_a.append(naid)
            clean_units.append(BehaviorUnitPlan(
                unit_id=f"U{len(clean_units) + 1}",
                unit_name=(u.unit_name or f"动作单元{len(clean_units) + 1}").strip(),
                route_ids=kept_r,
                frontend_files=[f.strip() for f in (u.frontend_files or []) if f and f.strip()] or list(default_fe),
                frontend_focus=(u.frontend_focus or "").strip(),
                action_ids=kept_a,
            ))
        if len(clean_units) < 2:
            return None

        # 1. Assign omitted route_ids deterministically
        for rid in eff_routes:
            if rid in assigned_r:
                continue
            c_ctrl, segs_a = ctrl_by_id.get(rid, ""), segs_by_id.get(rid, [])
            best_u = max(
                clean_units,
                key=lambda unit: (
                    int(bool(c_ctrl) and any(ctrl_by_id.get(ur, "") == c_ctrl for ur in unit.route_ids)),
                    max((_common_prefix_len(segs_a, segs_by_id.get(ur, [])) for ur in unit.route_ids), default=0),
                    -len(unit.route_ids),
                ),
            )
            best_u.route_ids.append(rid)
            assigned_r.add(rid)

        max_units, max_per_unit = ExecutionPlanner.unit_capacity_bounds(len(eff_routes), policy=policy)

        # 2. Merge excess units (> max_units) preferring same-controller adjacent pairs
        while len(clean_units) > max_units:
            mi = min(
                range(len(clean_units) - 1),
                key=lambda i: (
                    0 if (({ctrl_by_id.get(r, "") for r in clean_units[i].route_ids} - {""}) & ({ctrl_by_id.get(r, "") for r in clean_units[i + 1].route_ids} - {""})) else 1,
                    len(clean_units[i].route_ids) + len(clean_units[i + 1].route_ids),
                ),
            )
            a_u, b_u = clean_units[mi], clean_units.pop(mi + 1)
            a_u.unit_name = f"{a_u.unit_name}与{b_u.unit_name}"
            a_u.route_ids.extend(b_u.route_ids)
            a_u.action_ids = list(dict.fromkeys([*a_u.action_ids, *b_u.action_ids]))
            a_u.frontend_files = list(dict.fromkeys([*a_u.frontend_files, *b_u.frontend_files]))
            a_u.frontend_focus = "；".join(filter(None, [a_u.frontend_focus, b_u.frontend_focus]))

        api_bound = [a for a in eff_actions.values() if (a.api_ref or "").strip()]

        def _container_for_route(rid: str) -> str:
            sl = eff_routes[rid]
            rpath = sl.route_path or sl.route_name or ""
            for act in api_bound:
                if route_norm.routes_match(act.api_ref, rpath, method_b=sl.route_method):
                    raw_c = re.sub(r"^插槽:", "", (act.container or "").strip()).strip()
                    return raw_c or (f"<{act.widget_tag.strip()}>" if (act.widget_tag or "").strip() else "")
            return ""

        def _partition_overloaded(rids: List[str]) -> Tuple[List[str], List[str]]:
            by_ctrl: Dict[str, List[str]] = {}
            for rid in rids:
                by_ctrl.setdefault(ctrl_by_id.get(rid, "") or "default", []).append(rid)
            if len(by_ctrl) >= 2:
                return _pack_atomic_groups(list(by_ctrl.values()), max_per_unit)

            raw_c = {rid: _container_for_route(rid) for rid in rids}
            named = [c for c in raw_c.values() if c]
            if named:
                use_full = len({c.split(">")[0].strip().lower() for c in named}) == 1 and len({c.lower() for c in named}) >= 2
                by_c: Dict[str, List[str]] = {}
                for rid in rids:
                    rc = raw_c[rid]
                    by_c.setdefault((rc.lower() if use_full else rc.split(">")[0].strip().lower()) if rc else "__unassigned__", []).append(rid)
                if len(by_c) >= 2:
                    ordered = [grp for _, grp in sorted(by_c.items(), key=lambda kv: (1 if kv[0] == "__unassigned__" else 0, -len(kv[1])))]
                    return _pack_atomic_groups(ordered, max_per_unit)

            seg_lists = {rid: _static_path_segments(eff_routes[rid]) for rid in rids}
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
                return _pack_atomic_groups(list(by_pfx.values()), max_per_unit)
            return rids[: len(rids) // 2], rids[len(rids) // 2 :]

        # 3. Split overloaded units (> max_per_unit), partitioning both route_ids and action_ids cleanly
        while len(clean_units) < max_units:
            heavy_idx = next((i for i, u in enumerate(clean_units) if len(u.route_ids) > max_per_unit), None)
            if heavy_idx is None:
                break
            hu = clean_units[heavy_idx]
            left_r, right_r = _partition_overloaded(hu.route_ids)
            if not left_r or not right_r:
                break
            left_routes = [_format_display_route(eff_routes[r]) for r in left_r]
            right_routes = [_format_display_route(eff_routes[r]) for r in right_r]
            left_a, right_a = [], []
            for aid in hu.action_ids:
                api_ref = (eff_actions[aid].api_ref or "").strip() if aid in eff_actions else ""
                if api_ref and any(route_norm.routes_match(api_ref, rp) for rp in left_routes):
                    left_a.append(aid)
                elif api_ref and any(route_norm.routes_match(api_ref, rp) for rp in right_routes):
                    right_a.append(aid)
                elif len(left_a) <= len(right_a):
                    left_a.append(aid)
                else:
                    right_a.append(aid)
            orig_name = hu.unit_name
            hu.unit_name, hu.route_ids, hu.action_ids = f"{orig_name}（A）", left_r, left_a
            clean_units.insert(heavy_idx + 1, BehaviorUnitPlan(
                unit_id="", unit_name=f"{orig_name}（B）", route_ids=right_r,
                frontend_files=list(hu.frontend_files), frontend_focus=hu.frontend_focus, action_ids=right_a,
            ))

        for idx, u in enumerate(clean_units, 1):
            u.unit_id = f"U{idx}"
            u.route_paths = [_format_display_route(eff_routes[rid]) for rid in u.route_ids]

        # 4. Enforce 100% mutually exclusive coverage of all mandatory action_ids (api_ref -> source_file -> min-load)
        for aid, act in eff_actions.items():
            if aid not in mandatory_aids or aid in assigned_a:
                continue
            api_ref, src_l = (act.api_ref or "").strip(), norm_rel_path(act.source_file or "").lower()
            best_idx, _ = max(
                enumerate(clean_units),
                key=lambda pair: (
                    int(bool(api_ref) and any(route_norm.routes_match(api_ref, rp) for rp in (pair[1].route_paths or ()))),
                    int(bool(src_l) and any(norm_rel_path(f).lower() == src_l for f in (pair[1].frontend_files or ()))),
                    -len(pair[1].action_ids), -len(pair[1].route_ids), -pair[0],
                ),
            )
            clean_units[best_idx].action_ids.append(aid)
            assigned_a.add(aid)

        return PageBehaviorPlan(page_summary=(plan.page_summary or "").strip(), shared_context=(plan.shared_context or "").strip(), units=clean_units)

    def plan(self, facts: PageFacts, projector: Optional[UnitProjector], *, max_steps: int = 5) -> ExecutionPlan:
        """Unified Stage-2 entry: returns U=1 fast-path (0 LLM) or U=K reconciled progressive ExecutionPlan."""
        if not self.should_decompose(facts, projector, max_steps=max_steps) or self.provider is None or projector is None:
            return self.build_single_unit_plan(facts, projector)

        fact_index = projector.build_lightweight_fact_index(facts)
        route_index, action_index = projector.build_route_index(facts), projector.build_action_index(facts)
        msgs = [{"role": "system", "content": build_s1_decompose_prompt(self.policy.max_routes_per_unit)}, {"role": "user", "content": fact_index}]
        try:
            turn = None
            for attempt in range(2):
                with llm_call_stage("EXPLORE"):
                    turn = self.provider.chat_turn(msgs, temperature=0.1, max_tokens=4096, reasoning_effort="none", response_schema=PageBehaviorPlan)
                if not turn.truncated and isinstance(turn.parsed_dict, dict):
                    break
                if attempt == 0:
                    msgs = list(msgs) + [
                        {"role": "assistant", "content": (turn.content or "")[:400]},
                        {"role": "user", "content": "上轮输出未解析为合法 JSON 对象，请仅输出单个以 `{` 开头、`}` 结尾且符合模板字段名的合法 JSON 对象，严禁输出任何解释文本或 Markdown 说明。"},
                    ]
            if turn is None or turn.truncated or not isinstance(turn.parsed_dict, dict):
                logger.warning("[ExecutionPlanner] S1 拆解输出截断或非 JSON (truncated=%s)，走 U=1 单单元计划", getattr(turn, "truncated", None))
                return self.build_single_unit_plan(facts, projector, fact_index_markdown=fact_index)
            reconciled = self.reconcile_plan(
                PageBehaviorPlan.model_validate(turn.parsed_dict), facts,
                route_index=route_index, action_index=action_index, policy=self.policy, normalizer=projector.normalizer,
            )
            if reconciled is None or len(reconciled.units) < 2:
                return self.build_single_unit_plan(facts, projector, fact_index_markdown=fact_index)
            return ExecutionPlan(
                is_progressive=True, page_summary=reconciled.page_summary, shared_context=reconciled.shared_context,
                units=reconciled.units, fact_index_markdown=fact_index,
            )
        except GatewayRequestError:
            raise
        except Exception as exc:
            logger.warning("[ExecutionPlanner] S1 拆解失败，走 U=1 单单元计划: %s", exc)
            return self.build_single_unit_plan(facts, projector, fact_index_markdown=fact_index)
