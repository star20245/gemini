"""Progressive disclosure S1 planner: trigger gate, LLM decomposition, and deterministic plan reconciliation."""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from ..config import ProgressivePolicy
from ..context.models import EntryContext
from ..entities import BehaviorUnitPlan, PageBehaviorPlan
from ..llm.provider import GatewayRequestError, IModelProvider, llm_call_stage
from ..workspace import BackendSlice, PathNormalizer
from .prompts import build_s1_decompose_prompt

logger = logging.getLogger(__name__)
_ROUTE_ID_RE = re.compile(r"^R(\d+)$", re.IGNORECASE)
_ROUTE_NORMALIZER = PathNormalizer()


def _format_display_route(s: BackendSlice) -> str:
    rp = (s.route_path or s.route_name or "").strip()
    rm = (s.route_method or "").strip().upper()
    if rm and rp and not rp.upper().startswith(f"{rm} "):
        return f"{rm} {rp}"
    return rp or rm


def _normalize_route_id(raw_id: str, valid_ids: Dict[str, BackendSlice]) -> Optional[str]:
    tok = (raw_id or "").strip().upper()
    if not tok:
        return None
    if tok in valid_ids:
        return tok
    m = _ROUTE_ID_RE.match(tok)
    if m:
        padded = f"R{int(m.group(1)):02d}"
        if padded in valid_ids:
            return padded
    return None


def _path_segments(s: BackendSlice) -> List[str]:
    rp = (s.route_path or s.route_name or "").strip().lower()
    return [seg for seg in rp.split("/") if seg]


def _common_prefix_len(a: List[str], b: List[str]) -> int:
    common = 0
    for sa, sb in zip(a, b):
        if sa == sb:
            common += 1
        else:
            break
    return common


class ProgressivePlanner:
    """Decides when to decompose a heavy entry, invokes S1 LLM planning, and reconciles route ID assignments."""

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
        if len(ctx.network_calls) >= policy.MIN_NETWORK_CALLS:
            return True
        if len(matched) < policy.MIN_MATCHED_SLICES:
            return False
        if hasattr(context_builder, "compute_fact_clusters"):
            clusters = context_builder.compute_fact_clusters(ctx)
            matched_clusters = [
                [s for s, _ in items if s.matched]
                for items in clusters.values()
            ]
            matched_clusters = [c for c in matched_clusters if c]
            max_cluster_size = max((len(c) for c in matched_clusters), default=0)
            if max_cluster_size >= policy.LARGE_CLUSTER_MIN:
                return True
            if len(matched_clusters) >= 2:
                return True
        elif len(matched) >= policy.LARGE_CLUSTER_MIN:
            return True
        if len(matched) >= policy.ALT_MIN_SLICES:
            d0_chars = sum(
                len(it.code_snippet or "")
                for s in matched
                for it in s.call_tree
                if it.depth == 0 and it.code_snippet
            )
            return d0_chars >= policy.ALT_MIN_D0_CHARS
        return False

    @staticmethod
    def reconcile_behavior_plan(
        plan: PageBehaviorPlan,
        ctx: EntryContext,
        *,
        route_index: Optional[Dict[str, BackendSlice]] = None,
        policy: Optional[ProgressivePolicy] = None,
        normalizer: Optional[PathNormalizer] = None,
    ) -> Optional[PageBehaviorPlan]:
        """Deterministically guarantee 100% non-overlapping S0 route_id assignment and balanced non-empty units."""
        route_norm = normalizer or ctx.route_normalizer or _ROUTE_NORMALIZER
        effective_index: Dict[str, BackendSlice] = (
            dict(route_index)
            if route_index is not None
            else {f"R{idx:02d}": s for idx, s in enumerate(ctx.backend_slices, 1)}
        )
        if not effective_index:
            return None

        ctrl_by_id = {
            rid: (s.controller_file or "").strip().lower()
            for rid, s in effective_index.items()
        }
        segs_by_id = {
            rid: _path_segments(s)
            for rid, s in effective_index.items()
        }

        assigned: Set[str] = set()
        clean_units: List[BehaviorUnitPlan] = []
        default_fe = [ctx.entry.component_path] if ctx.entry.component_path else []

        for u in plan.units:
            kept_ids: List[str] = []
            for raw_rid in u.route_ids or []:
                norm_rid = _normalize_route_id(raw_rid, effective_index)
                if norm_rid and norm_rid not in assigned:
                    assigned.add(norm_rid)
                    kept_ids.append(norm_rid)
            if not kept_ids:
                continue
            fe_files = [f.strip() for f in (u.frontend_files or []) if f and f.strip()] or list(default_fe)
            clean_units.append(BehaviorUnitPlan(
                unit_id=f"U{len(clean_units) + 1}",
                unit_name=(u.unit_name or f"动作单元{len(clean_units) + 1}").strip(),
                route_ids=kept_ids,
                frontend_files=fe_files,
                frontend_focus=(u.frontend_focus or "").strip(),
            ))

        if len(clean_units) < 2:
            return None

        # Assign omitted route_ids by (has_same_ctrl, max_common_prefix, -len(unit.route_ids))
        for rid in effective_index:
            if rid in assigned:
                continue
            c_ctrl = ctrl_by_id.get(rid, "")
            segs_a = segs_by_id.get(rid, [])

            def _omitted_score(unit: BehaviorUnitPlan) -> Tuple[int, int, int]:
                has_same_ctrl = int(
                    bool(c_ctrl)
                    and any(ctrl_by_id.get(ur, "") == c_ctrl for ur in unit.route_ids)
                )
                max_prefix = max(
                    (_common_prefix_len(segs_a, segs_by_id.get(ur, [])) for ur in unit.route_ids),
                    default=0,
                )
                return (has_same_ctrl, max_prefix, -len(unit.route_ids))

            best_u = max(clean_units, key=_omitted_score)
            best_u.route_ids.append(rid)
            assigned.add(rid)

        max_units, max_per_unit = ProgressivePlanner.unit_capacity_bounds(len(effective_index), policy=policy)

        # Cap at max_units by preferring same-controller adjacent pairs first, then smallest adjacent pair
        while len(clean_units) > max_units:
            def _merge_cost(i: int) -> Tuple[int, int]:
                c_a = {ctrl_by_id.get(r, "") for r in clean_units[i].route_ids} - {""}
                c_b = {ctrl_by_id.get(r, "") for r in clean_units[i + 1].route_ids} - {""}
                diff_ctrl_penalty = 0 if (c_a & c_b) else 1
                return (diff_ctrl_penalty, len(clean_units[i].route_ids) + len(clean_units[i + 1].route_ids))

            min_idx = min(range(len(clean_units) - 1), key=_merge_cost)
            a_u = clean_units[min_idx]
            b_u = clean_units.pop(min_idx + 1)
            a_u.unit_name = f"{a_u.unit_name}与{b_u.unit_name}"
            a_u.route_ids.extend(b_u.route_ids)
            a_u.frontend_files = list(dict.fromkeys([*a_u.frontend_files, *b_u.frontend_files]))
            a_u.frontend_focus = "；".join(filter(None, [a_u.frontend_focus, b_u.frontend_focus]))

        # Split any overloaded unit (> max_per_unit) along controller boundary first
        while len(clean_units) < max_units:
            heavy_idx = next(
                (i for i, u in enumerate(clean_units) if len(u.route_ids) > max_per_unit),
                None,
            )
            if heavy_idx is None:
                break
            hu = clean_units[heavy_idx]
            by_ctrl: Dict[str, List[str]] = {}
            for rid in hu.route_ids:
                ck = ctrl_by_id.get(rid, "") or "default"
                by_ctrl.setdefault(ck, []).append(rid)
            if len(by_ctrl) >= 2:
                ordered_groups = sorted(by_ctrl.values(), key=len, reverse=True)
                left_ids: List[str] = list(ordered_groups[0])
                right_ids: List[str] = []
                for grp in ordered_groups[1:]:
                    if len(left_ids) + len(grp) <= max_per_unit and len(right_ids) > 0:
                        left_ids.extend(grp)
                    else:
                        right_ids.extend(grp)
            else:
                mid = len(hu.route_ids) // 2
                left_ids, right_ids = hu.route_ids[:mid], hu.route_ids[mid:]
            if not left_ids or not right_ids:
                break
            hu.route_ids = left_ids
            orig_name = hu.unit_name
            orig_focus = hu.frontend_focus

            def _split_focus_for_routes(
                focus_text: str,
                own_rids: List[str],
                other_rids: List[str],
            ) -> str:
                own_routes = [_format_display_route(effective_index[r]) for r in own_rids]
                other_routes = [_format_display_route(effective_index[r]) for r in other_rids]

                def _static_tail(rp: str) -> str:
                    segs = [seg for seg in rp.split("/") if seg and not seg.startswith((":", "{", "$"))]
                    raw_t = segs[-1] if segs else rp.rsplit("/", 1)[-1]
                    return raw_t.split(".")[0].strip().lower()

                def _tok_hits(tok: str, text_low: str) -> bool:
                    if tok.isascii():
                        return bool(re.search(rf"(?<![a-z0-9_]){re.escape(tok)}(?![a-z0-9_])", text_low))
                    return tok in text_low

                def _tokens_for(rids: List[str], rpaths: List[str]) -> Set[str]:
                    toks: Set[str] = {r.lower() for r in rids}
                    for rp in rpaths:
                        tail = _static_tail(rp)
                        if len(tail) >= 3:
                            toks.add(tail)
                    for a in (ctx.ui_rules.actions or []):
                        if a.status == "active" and (a.api_ref or "").strip():
                            if any(route_norm.routes_match(a.api_ref, rp) for rp in rpaths):
                                nm = re.sub(r"\s+", "", (a.name or "").strip()).lower()
                                if len(nm) >= 2:
                                    toks.add(nm)
                    return toks

                own_toks = _tokens_for(own_rids, own_routes)
                other_toks = _tokens_for(other_rids, other_routes) - own_toks
                kept_clauses: List[str] = []
                for clause in re.split(r"[；;]+", focus_text or ""):
                    c = clause.strip()
                    if not c:
                        continue
                    cl = c.lower()
                    hit_own = any(_tok_hits(t, cl) for t in own_toks)
                    hit_other = any(_tok_hits(t, cl) for t in other_toks)
                    if hit_other and not hit_own:
                        continue
                    kept_clauses.append(c)
                own_tails = [rp.rsplit("/", 1)[-1] for rp in own_routes]
                scope_note = f"仅覆盖本分片归属路由（{', '.join(own_tails)}）对应交互，严禁重复编写兄弟分片路由及弹窗"
                return "；".join([*kept_clauses, scope_note]) if kept_clauses else scope_note

            hu.unit_name = f"{orig_name}（A）"
            hu.frontend_focus = _split_focus_for_routes(orig_focus, left_ids, right_ids)
            clean_units.insert(heavy_idx + 1, BehaviorUnitPlan(
                unit_id="",
                unit_name=f"{orig_name}（B）",
                route_ids=right_ids,
                frontend_files=list(hu.frontend_files),
                frontend_focus=_split_focus_for_routes(orig_focus, right_ids, left_ids),
            ))

        for idx, u in enumerate(clean_units, 1):
            u.unit_id = f"U{idx}"
            u.route_paths = [_format_display_route(effective_index[rid]) for rid in u.route_ids]

        # Deterministically assign all unconditional business UI buttons to units so both pure-navigation and api-bound buttons are structurally owned and enforced inside each unit
        active_actions = [a for a in (ctx.ui_rules.actions or []) if a.status == "active" and (a.name or "").strip()]
        if active_actions:
            generic_dlg = {"确定", "确认", "取消", "关闭", "ok", "cancel", "close", "confirm"}
            all_focus_norm = "".join(
                re.sub(r"\s+", "", f"{u.unit_name} {u.frontend_focus}").lower()
                for u in clean_units
            )
            extra_by_unit: Dict[int, List[str]] = {}
            seen_assigned: Set[Tuple[str, str]] = set()
            for a in active_actions:
                raw_name = a.name.strip()
                norm_name = re.sub(r"\s+", "", raw_name).lower()
                api_ref = (a.api_ref or "").strip()
                assign_key = (norm_name, api_ref.lower())
                if not norm_name or norm_name in generic_dlg or assign_key in seen_assigned or "{{" in raw_name or "}}" in raw_name or a.trigger_condition:
                    continue
                seen_assigned.add(assign_key)
                c_full = re.sub(r"^插槽:", "", (a.container or "")).strip()
                c_clean = c_full.split(">")[0].strip()
                c_tokens = [t for t in re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9_]{3,}", c_full)]
                name_tokens = [t for t in re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9_]{3,}", raw_name)]
                name_bigrams = list(dict.fromkeys(
                    raw_name[k : k + 2]
                    for k in range(max(0, len(raw_name) - 1))
                    if all("\u4e00" <= ch <= "\u9fff" for ch in raw_name[k : k + 2])
                ))
                sym_stems: List[str] = []
                if a.handler:
                    h0 = re.split(r"[\s(]", a.handler, maxsplit=1)[0].strip().split(".")[-1]
                    h_stem = re.sub(r"(?:Handler|Fn|Click|Action)$", "", h0, flags=re.IGNORECASE).lower()
                    if len(h_stem) >= 4:
                        sym_stems.append(h_stem)
                if a.permission:
                    p_tail = re.split(r"[:_./-]", a.permission.strip())[-1].lower()
                    if len(p_tail) >= 4 and p_tail not in sym_stems:
                        sym_stems.append(p_tail)
                src_l = (a.source_file or "").replace("\\", "/").lower()

                def _btn_unit_score(pair: Tuple[int, BehaviorUnitPlan]) -> Tuple[int, int, int, int, int, int]:
                    uidx, u = pair
                    api_hit = 1 if (
                        api_ref
                        and any(route_norm.routes_match(api_ref, rp) for rp in (u.route_paths or []))
                    ) else 0
                    route_tails = " ".join(
                        rp.rsplit("/", 1)[-1].lower() for rp in (u.route_paths or [])
                    )
                    utxt = f"{u.unit_name} {u.frontend_focus}".lower()
                    sym_hit = 1 if (
                        sym_stems
                        and any(st in route_tails or st in utxt for st in sym_stems)
                    ) else 0
                    container_hit = sum(1 for tok in c_tokens if tok.lower() in utxt) if c_tokens else 0
                    # Match 2-char Chinese bi-grams of container title (e.g. '导入工程数据' <-> '导入')
                    if not container_hit and len(c_clean) >= 2:
                        container_hit = sum(
                            1 for bi in (c_clean[k : k + 2] for k in range(len(c_clean) - 1))
                            if bi in utxt
                        )
                    name_hit = sum(2 for tok in name_tokens if tok.lower() in utxt)
                    if name_bigrams:
                        name_hit += sum(1 for bi in name_bigrams if bi in utxt)
                    file_hit = 1 if (src_l and any(f.replace("\\", "/").lower() == src_l for f in u.frontend_files)) else 0
                    return (api_hit, sym_hit, container_hit, name_hit, file_hit, -uidx)

                best_idx, _ = max(enumerate(clean_units), key=_btn_unit_score)
                if raw_name not in clean_units[best_idx].assigned_actions:
                    clean_units[best_idx].assigned_actions.append(raw_name)
                parts = [p for p in norm_name.split("/") if p]
                if not (norm_name in all_focus_norm or (len(parts) >= 2 and any(p in all_focus_norm for p in parts))):
                    label = f"{raw_name}({c_clean})" if c_clean else raw_name
                    extra_by_unit.setdefault(best_idx, []).append(label)
            for uidx, labels in extra_by_unit.items():
                u = clean_units[uidx]
                note = f"须覆盖前端按钮：{'、'.join(labels)}"
                u.frontend_focus = f"{u.frontend_focus}；{note}" if u.frontend_focus else note

        return PageBehaviorPlan(
            page_summary=(plan.page_summary or "").strip(),
            shared_context=(plan.shared_context or "").strip(),
            units=clean_units,
        )

    def decompose_behavior_units(self, ctx: EntryContext, context_builder: Any) -> Tuple[Optional[PageBehaviorPlan], str]:
        fact_index = context_builder.build_lightweight_fact_index(ctx)
        route_index = (
            context_builder.progressive.build_route_index(ctx)
            if hasattr(context_builder, "progressive")
            else None
        )
        system_prompt = build_s1_decompose_prompt(self.policy.max_routes_per_unit)
        msgs = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": fact_index},
        ]
        try:
            turn = None
            for attempt in range(2):
                with llm_call_stage("EXPLORE"):
                    turn = self.provider.chat_turn(
                        msgs,
                        temperature=0.1,
                        max_tokens=4096,
                        reasoning_effort="none",
                        response_schema=PageBehaviorPlan,
                    )
                if not turn.truncated and isinstance(turn.parsed_dict, dict):
                    break
                if attempt == 0:
                    msgs = list(msgs) + [
                        {"role": "assistant", "content": (turn.content or "")[:400]},
                        {
                            "role": "user",
                            "content": (
                                "上轮输出未解析为合法 JSON 对象，请仅输出单个以 `{` 开头、`}` 结尾且符合模板字段名的合法 JSON 对象，"
                                "严禁输出任何解释文本或 Markdown 说明。"
                            ),
                        },
                    ]
            if turn is None or turn.truncated or not isinstance(turn.parsed_dict, dict):
                logger.warning(
                    "[S1-Decompose] 拆解输出截断或非 JSON (truncated=%s)，回退单单元模式",
                    getattr(turn, "truncated", None),
                )
                return None, fact_index
            raw_plan = PageBehaviorPlan.model_validate(turn.parsed_dict)
            return self.reconcile_behavior_plan(
                raw_plan,
                ctx,
                route_index=route_index,
                policy=self.policy,
                normalizer=getattr(context_builder, "normalizer", None),
            ), fact_index
        except GatewayRequestError:
            raise
        except Exception as exc:
            logger.warning("[S1-Decompose] 拆解失败，回退单单元模式: %s", exc)
            return None, fact_index
