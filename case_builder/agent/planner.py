"""Progressive disclosure S1 planner: trigger gate, LLM decomposition, and deterministic plan reconciliation."""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Set, Tuple

from ..config import ProgressivePolicy
from ..context.models import EntryContext
from ..llm.entities import BehaviorUnitPlan, PageBehaviorPlan
from ..llm.provider import GatewayRequestError, IModelProvider, llm_call_stage
from ..workspace.normalizer import PathNormalizer
from .prompts import _S1_DECOMPOSE_SYSTEM_PROMPT

logger = logging.getLogger(__name__)


class ProgressivePlanner:
    """Decides when to decompose a heavy entry, invokes S1 LLM planning, and reconciles route assignments."""

    DEFAULT_MAX_UNITS = 8
    DEFAULT_MAX_ROUTES_PER_UNIT = 6

    def __init__(self, provider: IModelProvider, policy: Optional[ProgressivePolicy] = None) -> None:
        self.provider = provider
        self.policy = policy or ProgressivePolicy()

    @classmethod
    def unit_capacity_bounds(
        cls,
        total_routes: int,
        policy: Optional[ProgressivePolicy] = None,
    ) -> Tuple[int, int]:
        max_units_cap = policy.max_units if policy is not None else cls.DEFAULT_MAX_UNITS
        max_per_unit = policy.max_routes_per_unit if policy is not None else cls.DEFAULT_MAX_ROUTES_PER_UNIT
        max_units = max(2, min(max_units_cap, max(2, (max(1, total_routes) + 1) // 2)))
        return max_units, max_per_unit

    def should_decompose(
        self,
        ctx: EntryContext,
        context_builder: Optional[Any],
        *,
        max_steps: int,
    ) -> bool:
        policy = self.policy
        if not policy.enabled or context_builder is None or max_steps <= 1:
            return False
        matched = [s for s in ctx.backend_slices if s.matched]
        if len(ctx.network_calls) >= policy.min_network_calls:
            return True
        if len(matched) < policy.min_matched_slices:
            return False
        if hasattr(context_builder, "compute_fact_clusters"):
            clusters = context_builder.compute_fact_clusters(ctx)
            matched_clusters = [
                [s for s, _ in items if s.matched]
                for items in clusters.values()
            ]
            matched_clusters = [c for c in matched_clusters if c]
            max_cluster_size = max((len(c) for c in matched_clusters), default=0)
            if max_cluster_size >= policy.large_cluster_min:
                return True
            if len(matched_clusters) >= 2:
                return True
        elif len(matched) >= policy.large_cluster_min:
            return True
        if len(matched) >= policy.alt_min_slices:
            d0_chars = sum(
                len(it.code_snippet or "")
                for s in matched
                for it in s.call_tree
                if it.depth == 0 and it.code_snippet
            )
            return d0_chars >= policy.alt_min_d0_chars
        return False

    @staticmethod
    def reconcile_behavior_plan(
        plan: PageBehaviorPlan,
        ctx: EntryContext,
        *,
        normalizer: Optional[PathNormalizer] = None,
        policy: Optional[ProgressivePolicy] = None,
    ) -> Optional[PageBehaviorPlan]:
        """Deterministically guarantee 100% non-overlapping (method, path) route assignment and balanced non-empty units."""
        eff_norm = normalizer or PathNormalizer()
        all_slices = list(ctx.backend_slices)
        canon_specs: List[Tuple[str, str, str, str]] = []
        seen_canon: Set[str] = set()
        for s in all_slices:
            rp = (s.route_path or s.route_name or "").strip()
            if not rp:
                continue
            rm = (s.route_method or "").strip().upper()
            canon = f"{rm} {rp}" if rm and not rp.upper().startswith(f"{rm} ") else rp
            ck = canon.lower()
            if ck in seen_canon:
                continue
            seen_canon.add(ck)
            canon_specs.append((canon, rm, rp.lower(), (s.controller_file or "").lower()))
        if not canon_specs:
            return None

        canon_by_exact = {canon.lower(): canon for canon, _, _, _ in canon_specs}
        ctrl_by_canon = {canon.lower(): ctrl for canon, _, _, ctrl in canon_specs}
        assigned_lower: Set[str] = set()
        clean_units: List[BehaviorUnitPlan] = []
        default_fe = [ctx.entry.component_path] if ctx.entry.component_path else []

        def _match_unassigned(raw_rp: str) -> Optional[str]:
            txt = (raw_rp or "").strip()
            if not txt:
                return None
            tl = txt.lower()
            if tl in canon_by_exact and tl not in assigned_lower:
                return canon_by_exact[tl]
            for canon, sm, sp_l, _ in canon_specs:
                if canon.lower() in assigned_lower:
                    continue
                if eff_norm.routes_match(txt, sp_l, method_b=sm) or eff_norm.routes_match(txt, canon):
                    return canon
            return None

        for u in plan.units:
            kept_routes: List[str] = []
            for raw_rp in u.route_paths or []:
                matched_canon = _match_unassigned(raw_rp)
                if matched_canon and matched_canon.lower() not in assigned_lower:
                    assigned_lower.add(matched_canon.lower())
                    kept_routes.append(matched_canon)
            if not kept_routes:
                continue
            fe_files = [f.strip() for f in (u.frontend_files or []) if f and f.strip()] or list(default_fe)
            clean_units.append(BehaviorUnitPlan(
                unit_id=f"U{len(clean_units) + 1}",
                unit_name=(u.unit_name or f"动作单元{len(clean_units) + 1}").strip(),
                route_paths=kept_routes,
                frontend_files=fe_files,
                frontend_focus=(u.frontend_focus or "").strip(),
            ))

        if len(clean_units) < 2:
            return None

        # Assign any omitted routes to the best matching unit (same controller file or longest shared path prefix)
        for canon, _, sp_l, c_ctrl in canon_specs:
            cl = canon.lower()
            if cl in assigned_lower:
                continue
            best_u = clean_units[0]
            best_score = -1
            for u in clean_units:
                score = 0
                for ur in u.route_paths:
                    if c_ctrl and ctrl_by_canon.get(ur.lower(), "") == c_ctrl:
                        score += 10
                    _, ur_p = PathNormalizer.split_route_spec(ur)
                    segs_a = [seg for seg in sp_l.split("/") if seg]
                    segs_b = [seg for seg in ur_p.lower().split("/") if seg]
                    common = 0
                    for sa, sb in zip(segs_a, segs_b):
                        if sa == sb:
                            common += 1
                        else:
                            break
                    score = max(score, common)
                if score > best_score:
                    best_score = score
                    best_u = u
            best_u.route_paths.append(canon)
            assigned_lower.add(cl)

        max_units, max_per_unit = ProgressivePlanner.unit_capacity_bounds(len(canon_specs), policy=policy)

        # Cap at max_units by preferring same-controller adjacent pairs first, then smallest adjacent pair
        while len(clean_units) > max_units:
            def _merge_cost(i: int) -> Tuple[int, int]:
                c_a = {ctrl_by_canon.get(r.lower(), "") for r in clean_units[i].route_paths} - {""}
                c_b = {ctrl_by_canon.get(r.lower(), "") for r in clean_units[i + 1].route_paths} - {""}
                diff_ctrl_penalty = 0 if (c_a & c_b) else 1
                return (diff_ctrl_penalty, len(clean_units[i].route_paths) + len(clean_units[i + 1].route_paths))

            min_idx = min(range(len(clean_units) - 1), key=_merge_cost)
            a_u = clean_units[min_idx]
            b_u = clean_units.pop(min_idx + 1)
            a_u.unit_name = f"{a_u.unit_name}与{b_u.unit_name}"
            a_u.route_paths.extend(b_u.route_paths)
            a_u.frontend_files = list(dict.fromkeys([*a_u.frontend_files, *b_u.frontend_files]))
            a_u.frontend_focus = "；".join(filter(None, [a_u.frontend_focus, b_u.frontend_focus]))

        # Split any overloaded unit (> max_per_unit) along controller boundary first
        while len(clean_units) < max_units:
            heavy_idx = next(
                (i for i, u in enumerate(clean_units) if len(u.route_paths) > max_per_unit),
                None,
            )
            if heavy_idx is None:
                break
            hu = clean_units[heavy_idx]
            by_ctrl: Dict[str, List[str]] = {}
            for rp in hu.route_paths:
                ck = ctrl_by_canon.get(rp.lower(), "") or "default"
                by_ctrl.setdefault(ck, []).append(rp)
            if len(by_ctrl) >= 2:
                ordered_groups = sorted(by_ctrl.values(), key=len, reverse=True)
                left_routes: List[str] = list(ordered_groups[0])
                right_routes: List[str] = []
                for grp in ordered_groups[1:]:
                    if len(left_routes) + len(grp) <= max_per_unit and len(right_routes) > 0:
                        left_routes.extend(grp)
                    else:
                        right_routes.extend(grp)
            else:
                mid = len(hu.route_paths) // 2
                left_routes, right_routes = hu.route_paths[:mid], hu.route_paths[mid:]
            if not left_routes or not right_routes:
                break
            hu.route_paths = left_routes
            orig_name = hu.unit_name
            hu.unit_name = f"{orig_name}（A）"
            clean_units.insert(heavy_idx + 1, BehaviorUnitPlan(
                unit_id="",
                unit_name=f"{orig_name}（B）",
                route_paths=right_routes,
                frontend_files=list(hu.frontend_files),
                frontend_focus=hu.frontend_focus,
            ))

        # Final invariant guard: every surviving unit must match >= 1 real BackendSlice via routes_match
        def _matches_any_slice(rp: str) -> bool:
            for s in all_slices:
                sp = (s.route_path or s.route_name or "").strip()
                sm = (s.route_method or "").strip().upper()
                if sp and (
                    eff_norm.routes_match(rp, sp, method_b=sm)
                    or (s.route_name and eff_norm.routes_match(rp, s.route_name, method_b=sm))
                ):
                    return True
            return False

        clean_units = [
            u for u in clean_units
            if u.route_paths and any(_matches_any_slice(rp) for rp in u.route_paths)
        ]
        if len(clean_units) < 2:
            return None

        for idx, u in enumerate(clean_units, 1):
            u.unit_id = f"U{idx}"

        return PageBehaviorPlan(
            page_summary=(plan.page_summary or "").strip(),
            shared_context=(plan.shared_context or "").strip(),
            units=clean_units,
        )

    def decompose_behavior_units(self, ctx: EntryContext, context_builder: Any) -> Tuple[Optional[PageBehaviorPlan], str]:
        fact_index = context_builder.build_lightweight_fact_index(ctx)
        msgs = [
            {"role": "system", "content": _S1_DECOMPOSE_SYSTEM_PROMPT},
            {"role": "user", "content": fact_index},
        ]
        try:
            turn = None
            for attempt in range(2):
                with llm_call_stage("EXPLORE"):
                    turn = self.provider.chat_turn(
                        msgs, temperature=0.1, max_tokens=4096, reasoning_effort="none", response_schema=PageBehaviorPlan,
                    )
                if not turn.truncated and isinstance(turn.parsed_dict, dict):
                    break
                if attempt == 0:
                    msgs = list(msgs) + [
                        {"role": "assistant", "content": (turn.content or "")[:400]},
                        {"role": "user", "content": "上轮输出未解析为合法 JSON 对象，请仅输出单个以 `{` 开头、`}` 结尾且符合模板字段名的合法 JSON 对象，严禁输出任何解释文本或 Markdown 说明。"},
                    ]
            if turn is None or turn.truncated or not isinstance(turn.parsed_dict, dict):
                logger.warning("[S1-Decompose] 拆解输出截断或非 JSON (truncated=%s)，回退单单元模式", getattr(turn, "truncated", None))
                return None, fact_index
            raw_plan = PageBehaviorPlan.model_validate(turn.parsed_dict)
            return self.reconcile_behavior_plan(
                raw_plan,
                ctx,
                normalizer=getattr(context_builder, "normalizer", None),
                policy=self.policy,
            ), fact_index
        except GatewayRequestError:
            raise
        except Exception as exc:
            logger.warning("[S1-Decompose] 拆解失败，回退单单元模式: %s", exc)
            return None, fact_index
