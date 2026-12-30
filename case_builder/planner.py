"""Zero-LLM, zero-source-read Task Planner (`Feature/Scope -> flat 3-tier Task DAG`)."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, Optional, Sequence, Set, Tuple

from .budget import ModelBudgetProfile, est_frontend_bytes_tokens, est_output_tokens
from .manifest import ActionSpec, FeatureSpec, ManifestV3, ScopeSpec
from .tasks import (
    AnalyzePayload,
    FeatureDagPlan,
    ReducePayload,
    RenderSrsPayload,
    ResolvedTarget,
    TaskAction,
    TaskFileSpec,
    TaskSpec,
    TaskWidgetRef,
    TestCasePayload,
)
from .utils import is_path_within, norm_rel_path
from .workspace.graph_store import GraphStore
from .workspace.models import CallTreeMeta, estimate_merged_backend_budget, merge_line_spans
from .workspace.normalizer import PathNormalizer
from .workspace.repo_index import RepoIndex

DEFAULT_PROMPT_VERSION = "v5.1"
DEFAULT_GATE_VERSION = "6"
_EST_BYTES_PER_LINE = 42
_WRITE_METHODS = frozenset({"PUT", "DELETE", "PATCH"})
_WRITE_ENDPOINT_STEMS = frozenset({
    "save", "create", "add", "update", "edit", "delete", "remove", "submit",
    "publish", "approve", "reject", "export", "import", "upload", "login",
    "toggle", "reset", "enable", "disable", "set", "batch", "sync", "write",
})


def is_write_target(method: str, path: str) -> bool:
    """Classify a backend endpoint/command as write vs read using HTTP method or tail verb stem."""
    if (method or "").strip().upper() in _WRITE_METHODS:
        return True
    segs = [seg for seg in re.split(r"[/\\:]", (path or "").strip()) if seg and not seg.startswith((":", "{", "$"))]
    tail = segs[-1].split(".")[0].lower() if segs else ""
    if not tail:
        return False
    lead = next((p for p in re.split(r"[-_]", tail) if p), tail)
    return any(tail == st or tail.startswith(st) or lead == st for st in _WRITE_ENDPOINT_STEMS)


def _static_path_segments(raw_path: str) -> List[str]:
    clean = re.sub(r"^[A-Z]+\s+", "", (raw_path or "").strip())
    return [
        seg.lower()
        for seg in re.split(r"[/\\:]", clean)
        if seg and not seg.startswith((":", "{", "$")) and not seg.endswith("}")
    ]


def _scope_action_to_task_action(scope_id: str, act: ActionSpec) -> TaskAction:
    return TaskAction(
        name=act.name, scope_id=scope_id, position=act.position, handler=act.handler,
        permission=act.permission, trigger_condition=act.trigger_condition, api_ref=act.api_ref,
        file=act.file, line=act.line, status=act.status, origin=act.origin, widget_tag=act.widget_tag,
    )


@dataclass(frozen=True)
class _PartitionUnit:
    order: Tuple[int, int]
    scope_id: str
    title: str
    files: Tuple[TaskFileSpec, ...]
    targets: Tuple[ResolvedTarget, ...]
    active_actions: Tuple[TaskAction, ...]
    commented_actions: Tuple[TaskAction, ...]
    is_primary: bool
    fe_tokens: int
    be_tokens: int
    out_tokens: int


@dataclass
class _TaskBin:
    order: Tuple[int, int]
    scope_ids: List[str]
    scope_titles: List[str]
    files: List[TaskFileSpec]
    targets: List[ResolvedTarget]
    active_actions: List[TaskAction]
    commented_actions: List[TaskAction]
    target_ids: Set[str]
    file_paths: Set[str]
    is_primary: bool
    fe_tokens: int
    be_tokens: int
    out_tokens: int


class TaskPlanner:
    """Deterministic 0-LLM, 0-source-read planner producing flat v5 Task DAGs and content-addressed hashes."""

    def __init__(
        self,
        *,
        project_root: str,
        client_root: str,
        graph_store: GraphStore,
        normalizer: Optional[PathNormalizer] = None,
        budget_profile: Optional[ModelBudgetProfile] = None,
        repo_index: Optional[RepoIndex] = None,
        client_index: Optional[RepoIndex] = None,
        thinking_mode: bool = False,
        prompt_version: str = DEFAULT_PROMPT_VERSION,
        gate_version: str = DEFAULT_GATE_VERSION,
        rules_fingerprint: str = "",
        dict_fingerprint: str = "",
    ) -> None:
        self.project_root = os.path.abspath(project_root)
        self.client_root = os.path.abspath(client_root)
        self.graph_store = graph_store
        self.normalizer = normalizer or PathNormalizer()
        self.budget_profile = budget_profile or ModelBudgetProfile()
        self.repo_index = repo_index
        self.client_index = client_index
        self.thinking_mode = bool(thinking_mode)
        self.prompt_version = prompt_version
        self.gate_version = gate_version
        self.rules_fingerprint = rules_fingerprint
        self.dict_fingerprint = dict_fingerprint
        self._routes_cache: Optional[List[Dict[str, Any]]] = None
        self._budget_fp = hashlib.sha256(
            json.dumps(self.budget_profile.model_dump(mode="json"), sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:12]

    def _registered_routes(self) -> List[Dict[str, Any]]:
        if self._routes_cache is None:
            self._routes_cache = self.graph_store.get_all_routes()
        return self._routes_cache

    @staticmethod
    def _resolve_within(root: str, rel_path: str) -> Optional[str]:
        norm = norm_rel_path(rel_path)
        if not norm:
            return None
        cand = os.path.normpath(os.path.join(root, norm))
        return cand if is_path_within(root, cand) and os.path.isfile(cand) else None

    def _file_hash(self, root: str, rel_path: str, *, index: Optional[RepoIndex], hash_mode: Literal["content", "stat"]) -> str:
        abs_p = self._resolve_within(root, rel_path)
        if not abs_p:
            return "missing"
        if hash_mode == "stat":
            try:
                st = os.stat(abs_p)
                return f"stat:{st.st_mtime_ns}:{st.st_size}"
            except OSError:
                return "missing"
        if index is not None and (digest := index.sha12(abs_p)):
            return digest
        try:
            h = hashlib.sha256()
            with open(abs_p, "rb") as f:
                while chunk := f.read(65536):
                    h.update(chunk)
            return h.hexdigest()[:12]
        except OSError:
            return "missing"

    def _estimate_files_tokens(self, files: Sequence[TaskFileSpec], widget_files: Set[str]) -> int:
        """Zero-content-read frontend token estimate via `os.stat()` + deduplicated line spans."""
        spans_by_file: Dict[str, List[Optional[Tuple[int, int]]]] = {}
        for fspec in files:
            if fspec.path and fspec.path not in widget_files:
                spans_by_file.setdefault(fspec.path, []).append(fspec.lines)

        total_tokens = 0
        for rel, span_list in spans_by_file.items():
            abs_p = self._resolve_within(self.client_root, rel)
            if not abs_p:
                continue
            try:
                st_size = os.stat(abs_p).st_size
            except OSError:
                continue
            if any(sp is None for sp in span_list):
                total_tokens += est_frontend_bytes_tokens(st_size)
            else:
                merged = merge_line_spans([sp for sp in span_list if sp is not None])
                span_lines = sum((e - s + 1) for s, e in merged)
                total_tokens += est_frontend_bytes_tokens(min(st_size, max(1, span_lines) * _EST_BYTES_PER_LINE))
        return total_tokens

    @staticmethod
    def _dedup_files(files: Sequence[TaskFileSpec], widget_files: Set[str]) -> List[TaskFileSpec]:
        """Deduplicate private files (excluding widget_refs), collapsing spans when whole file is present."""
        by_path: Dict[str, List[Optional[Tuple[int, int]]]] = {}
        order: List[str] = []
        for fspec in files:
            if not fspec.path or fspec.path in widget_files:
                continue
            if fspec.path not in by_path:
                order.append(fspec.path)
            by_path.setdefault(fspec.path, []).append(fspec.lines)
        out: List[TaskFileSpec] = []
        for p in order:
            spans = by_path[p]
            if any(sp is None for sp in spans):
                out.append(TaskFileSpec(path=p, lines=None))
            else:
                out.extend(TaskFileSpec(path=p, lines=sp) for sp in merge_line_spans([s for s in spans if s is not None]))
        return out

    def _resolve_feature_targets(
        self,
        feature: FeatureSpec,
    ) -> Tuple[Dict[str, List[ResolvedTarget]], Dict[str, CallTreeMeta]]:
        """Two-channel alignment: CodeGraph scope-seeded cross-tier CTE (primary) + manifest endpoints[] (fallback)."""
        targets_by_scope: Dict[str, List[ResolvedTarget]] = {sc.scope_id: [] for sc in feature.scopes}
        meta_by_target: Dict[str, CallTreeMeta] = {}
        valid_sids = set(targets_by_scope.keys())
        fallback_sid = feature.scopes[0].scope_id

        def _attach_meta(tgt: ResolvedTarget) -> ResolvedTarget:
            if not tgt.matched:
                return tgt
            meta = meta_by_target.get(tgt.target_id)
            if meta is None:
                meta = self.graph_store.query_call_tree_meta(tgt.target_id, target_kind=tgt.target_kind, lang=tgt.language)
                meta_by_target[tgt.target_id] = meta
            bfiles = {norm_rel_path(nd.file_path) for nd in meta.nodes if nd.file_path}
            if tgt.controller_file:
                bfiles.add(tgt.controller_file)
            return tgt.model_copy(update={
                "est_backend_lines": meta.estimate_backend_lines(),
                "est_backend_tokens": meta.estimate_backend_tokens(),
                "backend_files": sorted(bfiles),
            })

        # Channel 1: CodeGraph symbol/line-span cross-tier CTE
        for hit in self.graph_store.discover_cross_tier_targets(scope_seeds=feature.to_scope_seeds(include_action_handlers=True), max_fe_depth=4):
            sid = hit.get("origin_scope_id") or fallback_sid
            sid = sid if sid in valid_sids else fallback_sid
            tid = str(hit.get("target_id") or "").strip()
            if not tid or any(ex.target_id == tid for ex in targets_by_scope[sid]):
                continue
            tkind: Literal["route", "symbol"] = "route" if str(hit.get("target_kind") or "").strip().lower() == "route" else "symbol"
            method = str(hit.get("method") or "RPC").strip().upper()
            path = str(hit.get("path") or hit.get("target_name") or tid).strip()
            tgt = ResolvedTarget(
                target_id=tid, target_kind=tkind, scope_id=sid, method=method, path=path, matched=True,
                controller_file=str(hit.get("target_file") or ""), controller_line=int(hit.get("target_start_line") or 0),
                language=str(hit.get("target_language") or ""), source="codegraph", is_write=is_write_target(method, path),
                source_file=str(hit.get("source_file") or hit.get("origin_file") or ""),
                source_symbol=str(hit.get("source_symbol") or ""), source_line=int(hit.get("source_line") or 0),
                channel=str(hit.get("channel") or ""), synthesized_by=str(hit.get("synthesized_by") or ""),
                registered_at=str(hit.get("registered_at") or ""),
            )
            targets_by_scope[sid].append(_attach_meta(tgt))

        # Channel 2: Declarative scope.endpoints[] fallback via PathNormalizer
        reg_routes = self._registered_routes() if any(sc.endpoints for sc in feature.scopes) else []
        for sc in feature.scopes:
            for ep in sc.endpoints:
                if any(self.normalizer.routes_match(ex.path, ep.path, method_a=ex.method, method_b=ep.method) for ex in targets_by_scope[sc.scope_id]):
                    continue
                route = self.normalizer.find_best_route_match(ep.path, ep.method, reg_routes) if reg_routes else None
                if route is not None:
                    rid = str(route["id"])
                    if any(ex.target_id == rid for ex in targets_by_scope[sc.scope_id]):
                        continue
                    method, rpath = str(route.get("method") or ep.method).upper(), str(route.get("path") or ep.path)
                    tgt = ResolvedTarget(
                        target_id=rid, target_kind="route", scope_id=sc.scope_id, method=method, path=rpath, matched=True,
                        controller_file=str(route.get("file_path") or ""), controller_line=int(route.get("start_line") or 0),
                        language=str(route.get("language") or ""), source="manifest", is_write=is_write_target(method, rpath),
                        source_file=ep.file, source_symbol=ep.callee, source_line=ep.line,
                    )
                    targets_by_scope[sc.scope_id].append(_attach_meta(tgt))
                else:
                    ext_id = f"ext:{ep.method.upper()}:{ep.path}"
                    if not any(ex.target_id == ext_id for ex in targets_by_scope[sc.scope_id]):
                        targets_by_scope[sc.scope_id].append(ResolvedTarget(
                            target_id=ext_id, target_kind="external", scope_id=sc.scope_id,
                            method=ep.method.upper(), path=ep.path, matched=False, source="manifest",
                            is_write=is_write_target(ep.method, ep.path),
                            source_file=ep.file, source_symbol=ep.callee, source_line=ep.line,
                        ))

        return targets_by_scope, meta_by_target

    @staticmethod
    def _estimate_targets_backend_tokens(targets: Sequence[ResolvedTarget], meta_by_target: Dict[str, CallTreeMeta]) -> int:
        metas = [meta_by_target[t.target_id] for t in targets if t.matched and t.target_id in meta_by_target]
        return estimate_merged_backend_budget(metas)[1] if metas else 0

    def _estimate_bucket_output_tokens(self, targets: Sequence[ResolvedTarget], active_action_count: int) -> int:
        write_cnt = sum(1 for t in targets if t.is_write)
        return est_output_tokens(
            active_actions=active_action_count,
            write_targets=write_cnt,
            read_targets=len(targets) - write_cnt,
            thinking_mode=self.thinking_mode,
        )

    def _pack_groups_into_two(
        self,
        groups: Sequence[List[ResolvedTarget]],
        meta_by_target: Dict[str, CallTreeMeta],
    ) -> Tuple[List[ResolvedTarget], List[ResolvedTarget]]:
        """Pack >=2 atomic target groups into 2 balanced halves by deduplicated backend tokens."""
        ranked = sorted(groups, key=lambda g: (-self._estimate_targets_backend_tokens(g, meta_by_target), -len(g), g[0].target_id))
        left, right = list(ranked[0]), list(ranked[1])
        for grp in ranked[2:]:
            l_tok = self._estimate_targets_backend_tokens(left, meta_by_target)
            r_tok = self._estimate_targets_backend_tokens(right, meta_by_target)
            (left if (l_tok, len(left)) <= (r_tok, len(right)) else right).extend(grp)
        return left, right

    @staticmethod
    def _bisect_by_min_line_increment(
        targets: Sequence[ResolvedTarget],
        meta_by_target: Dict[str, CallTreeMeta],
    ) -> Tuple[List[ResolvedTarget], List[ResolvedTarget]]:
        """Partition targets into 2 non-empty buckets minimizing CodeGraph deduplicated line increments."""
        ordered = sorted(targets, key=lambda t: (-t.est_backend_lines, t.target_id))
        seed_a, rest = ordered[0], ordered[1:]
        meta_a = [meta_by_target[seed_a.target_id]] if seed_a.target_id in meta_by_target else []
        base_a_lines = estimate_merged_backend_budget(meta_a)[0] if meta_a else 0

        def _delta_from_a(t: ResolvedTarget) -> Tuple[int, int, str]:
            tm = meta_by_target.get(t.target_id)
            if tm is None:
                return (t.est_backend_lines, 0, t.target_id)
            return (estimate_merged_backend_budget([*meta_a, tm])[0] - base_a_lines, t.est_backend_lines, t.target_id)

        seed_b = max(rest, key=_delta_from_a)
        bucket_a, bucket_b = [seed_a], [seed_b]
        metas_a = list(meta_a)
        metas_b = [meta_by_target[seed_b.target_id]] if seed_b.target_id in meta_by_target else []

        for tgt in rest:
            if tgt.target_id == seed_b.target_id:
                continue
            tm = meta_by_target.get(tgt.target_id)
            cur_a = estimate_merged_backend_budget(metas_a)[0] if metas_a else 0
            cur_b = estimate_merged_backend_budget(metas_b)[0] if metas_b else 0
            new_a = estimate_merged_backend_budget([*metas_a, tm])[0] if tm is not None else cur_a
            new_b = estimate_merged_backend_budget([*metas_b, tm])[0] if tm is not None else cur_b
            if (new_a - cur_a, new_a, len(bucket_a)) <= (new_b - cur_b, new_b, len(bucket_b)):
                bucket_a.append(tgt)
                if tm is not None:
                    metas_a.append(tm)
            else:
                bucket_b.append(tgt)
                if tm is not None:
                    metas_b.append(tm)
        return bucket_a, bucket_b

    def _split_overloaded_targets(
        self,
        targets: List[ResolvedTarget],
        *,
        action_count_fn: Any,
        meta_by_target: Dict[str, CallTreeMeta],
    ) -> List[List[ResolvedTarget]]:
        """Rule ③ recursive bisection: ① controller_file -> ② static path sub-segment -> ③ min merged-line increment."""
        if len(targets) <= 1:
            return [targets]
        t_be = self._estimate_targets_backend_tokens(targets, meta_by_target)
        t_out = self._estimate_bucket_output_tokens(targets, action_count_fn(targets))
        if (
            len(targets) <= self.budget_profile.max_routes_per_task
            and t_be <= self.budget_profile.split_backend_tokens
            and t_out <= self.budget_profile.output_split_threshold_tokens
        ):
            return [targets]

        # Priority 1: Backend controller_file boundary
        by_ctrl: Dict[str, List[ResolvedTarget]] = {}
        for t in targets:
            by_ctrl.setdefault(t.controller_file or ("__ext__" if not t.matched else "__unknown__"), []).append(t)
        if len(by_ctrl) >= 2:
            left, right = self._pack_groups_into_two(list(by_ctrl.values()), meta_by_target)
        else:
            # Priority 2: Static path sub-segment after stripping common prefix
            seg_lists = [_static_path_segments(t.path) for t in targets]
            common_len = 0
            if seg_lists and all(seg_lists):
                min_len = min(len(s) for s in seg_lists)
                while common_len < min_len and len({s[common_len] for s in seg_lists}) == 1:
                    common_len += 1
            by_sub: Dict[str, List[ResolvedTarget]] = {}
            for t, segs in zip(targets, seg_lists):
                key = segs[common_len] if common_len < len(segs) else (segs[-1] if segs else t.target_id)
                by_sub.setdefault(key, []).append(t)
            if 2 <= len(by_sub) < len(targets):
                left, right = self._pack_groups_into_two(list(by_sub.values()), meta_by_target)
            else:
                # Priority 3: CodeGraph deduplicated merged-line minimal increment
                left, right = self._bisect_by_min_line_increment(targets, meta_by_target)

        if not left or not right:
            mid = len(targets) // 2
            left, right = targets[:mid], targets[mid:]

        return [
            *self._split_overloaded_targets(left, action_count_fn=action_count_fn, meta_by_target=meta_by_target),
            *self._split_overloaded_targets(right, action_count_fn=action_count_fn, meta_by_target=meta_by_target),
        ]

    def _fits_be_out(self, routes: int, be_tok: int, out_tok: int) -> bool:
        return (
            int(routes) <= self.budget_profile.max_routes_per_task
            and int(be_tok) <= self.budget_profile.split_backend_tokens
            and int(out_tok) <= self.budget_profile.output_split_threshold_tokens
        )

    @staticmethod
    def _merge_targets(left: Sequence[ResolvedTarget], right: Sequence[ResolvedTarget]) -> List[ResolvedTarget]:
        out = list(left)
        seen = {t.target_id for t in out}
        for t in right:
            if t.target_id not in seen:
                seen.add(t.target_id)
                out.append(t)
        return out

    def _split_frontend_files(
        self,
        sc_idx: int,
        sc: ScopeSpec,
        sc_files: List[TaskFileSpec],
        sc_targets: List[ResolvedTarget],
        sc_active: List[TaskAction],
        sc_commented: List[TaskAction],
        widget_files: Set[str],
        meta_by_target: Dict[str, CallTreeMeta],
    ) -> List[_PartitionUnit]:
        file_groups: List[List[TaskFileSpec]] = []
        cur: List[TaskFileSpec] = []
        for fspec in sc_files:
            cand = [*cur, fspec]
            if cur and self._estimate_files_tokens(cand, widget_files) > self.budget_profile.max_frontend_tokens:
                file_groups.append(cur)
                cur = [fspec]
            else:
                cur = cand
        if cur:
            file_groups.append(cur)
        if len(file_groups) <= 1:
            sc_fe = self._estimate_files_tokens(sc_files, widget_files)
            sc_be = self._estimate_targets_backend_tokens(sc_targets, meta_by_target)
            sc_out = self._estimate_bucket_output_tokens(sc_targets, len(sc_active))
            return [_PartitionUnit(
                order=(sc_idx, 0), scope_id=sc.scope_id, title=sc.title,
                files=tuple(sc_files), targets=tuple(sc_targets),
                active_actions=tuple(sc_active), commented_actions=tuple(sc_commented),
                is_primary=True, fe_tokens=sc_fe, be_tokens=sc_be, out_tokens=sc_out,
            )]

        group_paths = [{f.path for f in grp} for grp in file_groups]
        group_acts: List[List[TaskAction]] = [[] for _ in file_groups]
        for act in sc_active:
            hit = next((i for i, ps in enumerate(group_paths) if act.file and act.file in ps), 0)
            group_acts[hit].append(act)
        group_tgts: List[List[ResolvedTarget]] = [[] for _ in file_groups]
        for tgt in sc_targets:
            hit = next((i for i, ps in enumerate(group_paths) if tgt.source_file and tgt.source_file in ps), 0)
            group_tgts[hit].append(tgt)

        units: List[_PartitionUnit] = []
        for idx, grp in enumerate(file_groups):
            is_primary = idx == 0
            g_tgts = group_tgts[idx]
            g_acts = group_acts[idx]
            g_fe = self._estimate_files_tokens(grp, widget_files)
            g_be = self._estimate_targets_backend_tokens(g_tgts, meta_by_target)
            g_out = self._estimate_bucket_output_tokens(g_tgts, len(g_acts))
            units.append(_PartitionUnit(
                order=(sc_idx, idx), scope_id=sc.scope_id,
                title=f"{sc.title}（子任务 {idx + 1}/{len(file_groups)}）",
                files=tuple(grp), targets=tuple(g_tgts),
                active_actions=tuple(g_acts), commented_actions=tuple(sc_commented if is_primary else ()),
                is_primary=is_primary, fe_tokens=g_fe, be_tokens=g_be, out_tokens=g_out,
            ))
        return units

    def _decompose_scope(
        self,
        sc_idx: int,
        sc: ScopeSpec,
        raw_targets: Sequence[ResolvedTarget],
        widget_files: Set[str],
        meta_by_target: Dict[str, CallTreeMeta],
    ) -> List[_PartitionUnit]:
        sc_files = self._dedup_files([TaskFileSpec(path=f.path, lines=f.lines) for f in sc.files], widget_files)
        sc_targets = list(raw_targets)
        sc_active = [_scope_action_to_task_action(sc.scope_id, a) for a in sc.actions if a.status == "active"]
        sc_commented = [_scope_action_to_task_action(sc.scope_id, a) for a in sc.actions if a.status != "active"]
        if not (sc_targets or sc_active or sc_files):
            return []

        sc_fe = self._estimate_files_tokens(sc_files, widget_files)
        sc_be = self._estimate_targets_backend_tokens(sc_targets, meta_by_target)
        sc_out = self._estimate_bucket_output_tokens(sc_targets, len(sc_active))

        if len(sc_targets) <= 1 or self._fits_be_out(len(sc_targets), sc_be, sc_out):
            if len(sc_files) >= 2 and sc_fe > self.budget_profile.max_frontend_tokens:
                return self._split_frontend_files(
                    sc_idx, sc, sc_files, sc_targets, sc_active, sc_commented, widget_files, meta_by_target,
                )
            return [_PartitionUnit(
                order=(sc_idx, 0), scope_id=sc.scope_id, title=sc.title,
                files=tuple(sc_files), targets=tuple(sc_targets),
                active_actions=tuple(sc_active), commented_actions=tuple(sc_commented),
                is_primary=True, fe_tokens=sc_fe, be_tokens=sc_be, out_tokens=sc_out,
            )]

        unassigned_total = sum(
            1 for a in sc_active
            if not (a.api_ref and any(self.normalizer.routes_match(a.api_ref, t.path, method_b=t.method) for t in sc_targets))
        )
        total_t = len(sc_targets)

        def _est_action_cnt(sub_targets: Sequence[ResolvedTarget]) -> int:
            matched = sum(
                1 for a in sc_active
                if a.api_ref and any(self.normalizer.routes_match(a.api_ref, t.path, method_b=t.method) for t in sub_targets)
            )
            if not unassigned_total:
                return matched
            if len(sub_targets) >= total_t:
                return matched + unassigned_total
            return matched + math.ceil(unassigned_total * len(sub_targets) / total_t)

        buckets = self._split_overloaded_targets(sc_targets, action_count_fn=_est_action_cnt, meta_by_target=meta_by_target)
        bucket_actions: List[List[TaskAction]] = [[] for _ in buckets]
        unassigned: List[TaskAction] = []
        for act in sc_active:
            placed = False
            if act.api_ref:
                for b_idx, b_targets in enumerate(buckets):
                    if any(self.normalizer.routes_match(act.api_ref, t.path, method_b=t.method) for t in b_targets):
                        bucket_actions[b_idx].append(act)
                        placed = True
                        break
            if not placed:
                unassigned.append(act)

        bucket_be = [self._estimate_targets_backend_tokens(bt, meta_by_target) for bt in buckets]
        lightest_idx = min(range(len(buckets)), key=lambda idx: (bucket_be[idx], len(buckets[idx]), idx))
        if len(buckets) >= 2 and unassigned:
            cand_out = self._estimate_bucket_output_tokens(buckets[lightest_idx], len(bucket_actions[lightest_idx]) + len(unassigned))
            if cand_out <= self.budget_profile.output_split_threshold_tokens:
                bucket_actions[lightest_idx].extend(unassigned)
            else:
                for act in unassigned:
                    best_i = min(
                        range(len(buckets)),
                        key=lambda i: (self._estimate_bucket_output_tokens(buckets[i], len(bucket_actions[i])), len(bucket_actions[i]), i),
                    )
                    bucket_actions[best_i].append(act)
        else:
            bucket_actions[lightest_idx].extend(unassigned)

        units: List[_PartitionUnit] = []
        for b_idx, b_targets in enumerate(buckets):
            is_primary = b_idx == lightest_idx
            b_acts = bucket_actions[b_idx]
            title = f"{sc.title}（子任务 {b_idx + 1}/{len(buckets)}）" if len(buckets) >= 2 else sc.title
            units.append(_PartitionUnit(
                order=(sc_idx, b_idx), scope_id=sc.scope_id, title=title,
                files=tuple(sc_files), targets=tuple(b_targets),
                active_actions=tuple(b_acts), commented_actions=tuple(sc_commented if is_primary else ()),
                is_primary=is_primary, fe_tokens=sc_fe, be_tokens=bucket_be[b_idx],
                out_tokens=self._estimate_bucket_output_tokens(b_targets, len(b_acts)),
            ))
        return units

    def _pack_units(
        self,
        units: Sequence[_PartitionUnit],
        widget_files: Set[str],
        meta_by_target: Dict[str, CallTreeMeta],
    ) -> List[_TaskBin]:
        bins: List[_TaskBin] = []
        for u in units:
            u_tids = {t.target_id for t in u.targets}
            u_fpaths = {f.path for f in u.files}
            best_choice: Optional[Tuple[Tuple[int, int, int], int, List[TaskFileSpec], List[ResolvedTarget], int, int, int]] = None
            for b_idx, b in enumerate(bins):
                m_files = self._dedup_files([*b.files, *u.files], widget_files)
                m_targets = self._merge_targets(b.targets, u.targets)
                m_fe = self._estimate_files_tokens(m_files, widget_files)
                m_be = self._estimate_targets_backend_tokens(m_targets, meta_by_target)
                m_out = self._estimate_bucket_output_tokens(m_targets, len(b.active_actions) + len(u.active_actions))
                if not self._fits_be_out(len(m_targets), m_be, m_out):
                    continue
                if m_fe > self.budget_profile.max_frontend_tokens:
                    if not (b.file_paths & u_fpaths) or m_fe > max(b.fe_tokens, u.fe_tokens):
                        continue
                shared_t = len(b.target_ids & u_tids)
                shared_f = len(b.file_paths & u_fpaths)
                rank = (-shared_t, -shared_f, b_idx)
                if best_choice is None or rank < best_choice[0]:
                    best_choice = (rank, b_idx, m_files, m_targets, m_fe, m_be, m_out)

            if best_choice is not None:
                _, b_idx, m_files, m_targets, m_fe, m_be, m_out = best_choice
                b = bins[b_idx]
                if u.scope_id not in b.scope_ids:
                    b.scope_ids.append(u.scope_id)
                b.scope_titles.append(u.title)
                b.files = m_files
                b.targets = m_targets
                b.active_actions.extend(u.active_actions)
                b.commented_actions.extend(u.commented_actions)
                b.target_ids.update(u_tids)
                b.file_paths.update(u_fpaths)
                b.is_primary = b.is_primary or u.is_primary
                b.fe_tokens, b.be_tokens, b.out_tokens = m_fe, m_be, m_out
            else:
                bins.append(_TaskBin(
                    order=u.order, scope_ids=[u.scope_id], scope_titles=[u.title],
                    files=list(u.files), targets=list(u.targets),
                    active_actions=list(u.active_actions), commented_actions=list(u.commented_actions),
                    target_ids=set(u_tids), file_paths=set(u_fpaths),
                    is_primary=u.is_primary, fe_tokens=u.fe_tokens, be_tokens=u.be_tokens, out_tokens=u.out_tokens,
                ))
        bins.sort(key=lambda b: b.order)
        return bins

    def _compute_analyze_hash(self, payload: AnalyzePayload, *, hash_mode: Literal["content", "stat"]) -> str:
        local_hashes = sorted(
            (f.path, self._file_hash(self.client_root, f.path, index=self.client_index, hash_mode=hash_mode))
            for f in payload.files
        )
        backend_files = sorted({bf for t in payload.targets for bf in t.backend_files if bf})
        backend_hashes = [(bf, self._file_hash(self.project_root, bf, index=self.repo_index, hash_mode=hash_mode)) for bf in backend_files]
        canonical = json.dumps(
            {
                "kind": "analyze", "feature_id": payload.feature_id, "feature_title": payload.feature_title,
                "module": payload.module, "entry_ref": payload.entry_ref, "primary_file": payload.primary_file,
                "scope_ids": payload.scope_ids, "scope_titles": payload.scope_titles,
                "sibling_summaries": payload.sibling_summaries,
                "files": [f.model_dump(mode="json") for f in payload.files],
                "local_hashes": local_hashes, "backend_hashes": backend_hashes,
                "targets": [
                    {"target_id": t.target_id, "target_kind": t.target_kind, "method": t.method, "path": t.path, "matched": t.matched, "scope_id": t.scope_id}
                    for t in payload.targets
                ],
                "actions": [a.model_dump(mode="json") for a in payload.mandatory_actions],
                "commented_actions": [a.model_dump(mode="json") for a in payload.commented_actions],
                "widget_refs": [w.model_dump(mode="json") for w in payload.widget_refs],
                "permissions": payload.permissions, "dict_codes": payload.dict_codes, "is_primary_ui": payload.is_primary_ui,
                "rules_fp": self.rules_fingerprint, "dict_fp": self.dict_fingerprint,
                "prompt_version": self.prompt_version, "gate_version": self.gate_version, "budget_fp": self._budget_fp,
            },
            sort_keys=True, ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

    def _compute_downstream_hash(self, kind: str, body: Dict[str, Any]) -> str:
        canonical = json.dumps(
            {"kind": kind, **body, "prompt_version": self.prompt_version, "gate_version": self.gate_version, "budget_fp": self._budget_fp},
            sort_keys=True, ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

    def plan_feature(
        self,
        feature: FeatureSpec,
        *,
        include_testcases: bool = True,
        include_flowchart: bool = False,
        hash_mode: Literal["content", "stat"] = "content",
    ) -> FeatureDagPlan:
        """Build a deterministic 3-tier Task sub-DAG (`AnalyzeTask[] -> ReduceTask -> RenderSrsTask || TestCaseTask[]`) with 0 source reads."""
        widget_refs = [TaskWidgetRef(tag=w.tag, file=w.file, summary=w.summary) for w in feature.widget_refs]
        widget_files = {w.file for w in widget_refs}
        eff_perms = feature.effective_permissions()
        targets_by_scope, meta_by_target = self._resolve_feature_targets(feature)

        all_files = self._dedup_files([TaskFileSpec(path=f.path, lines=f.lines) for sc in feature.scopes for f in sc.files], widget_files)
        all_targets: List[ResolvedTarget] = []
        seen_tids: Set[str] = set()
        for sc in feature.scopes:
            for t in targets_by_scope[sc.scope_id]:
                if t.target_id not in seen_tids:
                    seen_tids.add(t.target_id)
                    all_targets.append(t)

        all_active = [_scope_action_to_task_action(sc.scope_id, a) for sc in feature.scopes for a in sc.actions if a.status == "active"]
        all_commented = [_scope_action_to_task_action(sc.scope_id, a) for sc in feature.scopes for a in sc.actions if a.status != "active"]
        feat_fe = self._estimate_files_tokens(all_files, widget_files)
        feat_be = self._estimate_targets_backend_tokens(all_targets, meta_by_target)
        feat_out = self._estimate_bucket_output_tokens(all_targets, len(all_active))

        def _make_payload(
            scope_ids: List[str], scope_titles: List[str], files: List[TaskFileSpec], targets: List[ResolvedTarget],
            mandatory: List[TaskAction], commented: List[TaskAction], *, is_primary: bool, fe_tok: int, be_tok: int, out_tok: int,
        ) -> AnalyzePayload:
            return AnalyzePayload(
                feature_id=feature.feature_id, feature_title=feature.title, module=feature.module,
                entry_ref=feature.entry_ref, primary_file=feature.primary_file,
                scope_ids=scope_ids, scope_titles=scope_titles, files=files, widget_refs=widget_refs,
                targets=targets, mandatory_actions=mandatory, commented_actions=commented,
                permissions=eff_perms, dict_codes=list(feature.dict_codes), is_primary_ui=is_primary,
                est_frontend_tokens=fe_tok, est_backend_tokens=be_tok, est_output_tokens=out_tok,
            )

        analyze_payloads: List[AnalyzePayload] = []

        # Rule ①: Light-page auto-merge (K = 1)
        if self.budget_profile.fits_single_task(routes=len(all_targets), frontend_tokens=feat_fe, backend_tokens=feat_be, output_tokens=feat_out):
            analyze_payloads.append(_make_payload(
                [sc.scope_id for sc in feature.scopes], [sc.title for sc in feature.scopes],
                all_files, all_targets, all_active, all_commented,
                is_primary=True, fe_tok=feat_fe, be_tok=feat_be, out_tok=feat_out,
            ))
        else:
            units: List[_PartitionUnit] = []
            for sc_idx, sc in enumerate(feature.scopes):
                units.extend(self._decompose_scope(
                    sc_idx, sc, targets_by_scope[sc.scope_id], widget_files, meta_by_target,
                ))
            bins = self._pack_units(units, widget_files, meta_by_target)
            for b in bins:
                analyze_payloads.append(_make_payload(
                    b.scope_ids, b.scope_titles, b.files, b.targets, b.active_actions, b.commented_actions,
                    is_primary=b.is_primary, fe_tok=b.fe_tokens, be_tok=b.be_tokens, out_tok=b.out_tokens,
                ))

        # Defensive fallback: guarantee at least 1 AnalyzeTask even if all scopes were empty shells
        if not analyze_payloads:
            analyze_payloads.append(_make_payload(
                [sc.scope_id for sc in feature.scopes], [sc.title for sc in feature.scopes],
                all_files, all_targets, all_active, all_commented,
                is_primary=True, fe_tok=feat_fe, be_tok=feat_be, out_tok=feat_out,
            ))

        if len(analyze_payloads) >= 2:
            briefs = [
                f"{' / '.join(p.scope_titles or p.scope_ids)}: "
                + (", ".join(t.display_endpoint for t in p.targets[:4]) or "纯界面交互")
                for p in analyze_payloads
            ]
            for idx, p in enumerate(analyze_payloads):
                p.sibling_summaries = [b for j, b in enumerate(briefs) if j != idx]

        analyze_tasks = [
            TaskSpec(
                task_id=f"{feature.feature_id}::analyze::{idx:02d}",
                feature_id=feature.feature_id,
                kind="analyze",
                deps=[],
                input_hash=self._compute_analyze_hash(payload, hash_mode=hash_mode),
                est_tokens=self.budget_profile.fixed_scaffold_tokens + payload.est_frontend_tokens + payload.est_backend_tokens + payload.est_output_tokens,
                analyze=payload,
            )
            for idx, payload in enumerate(analyze_payloads, 1)
        ]

        reduce_id = f"{feature.feature_id}::reduce"
        reduce_hash = self._compute_downstream_hash(
            "reduce",
            {"feature_id": feature.feature_id, "dep_hashes": [(t.task_id, t.input_hash) for t in analyze_tasks], "permissions": eff_perms, "dict_codes": feature.dict_codes},
        )
        reduce_task = TaskSpec(
            task_id=reduce_id,
            feature_id=feature.feature_id,
            kind="reduce",
            deps=[t.task_id for t in analyze_tasks],
            input_hash=reduce_hash,
            est_tokens=0,
            reduce=ReducePayload(
                feature_id=feature.feature_id, feature_title=feature.title, module=feature.module,
                entry_ref=feature.entry_ref, primary_file=feature.primary_file,
                analyze_task_ids=[t.task_id for t in analyze_tasks],
                permissions=eff_perms, dict_codes=list(feature.dict_codes),
                all_mandatory_actions=all_active, all_targets=all_targets,
            ),
        )

        render_srs_est_in = max(1_800, feat_out)
        render_srs_est_out = min(self.budget_profile.max_output_tokens, max(1_500, int(feat_out * 1.1)))
        render_srs_task = TaskSpec(
            task_id=f"{feature.feature_id}::render_srs",
            feature_id=feature.feature_id,
            kind="render_srs",
            deps=[reduce_id],
            input_hash=self._compute_downstream_hash(
                "render_srs",
                {
                    "feature_id": feature.feature_id,
                    "reduce_hash": reduce_hash,
                    "include_flowchart": bool(include_flowchart),
                },
            ),
            est_tokens=render_srs_est_in + render_srs_est_out,
            render_srs=RenderSrsPayload(
                feature_id=feature.feature_id,
                feature_title=feature.title,
                reduce_task_id=reduce_id,
                include_flowchart=bool(include_flowchart),
            ),
        )

        testcase_tasks: List[TaskSpec] = []
        if include_testcases:
            total_shards = len(analyze_tasks)
            for idx, atask in enumerate(analyze_tasks):
                ap = atask.analyze
                assert ap is not None
                testcase_tasks.append(TaskSpec(
                    task_id=f"{feature.feature_id}::testcase::{idx + 1:02d}",
                    feature_id=feature.feature_id,
                    kind="testcase",
                    deps=[reduce_id],
                    input_hash=self._compute_downstream_hash(
                        "testcase",
                        {"feature_id": feature.feature_id, "reduce_hash": reduce_hash, "analyze_hash": atask.input_hash, "shard_index": idx, "total_shards": total_shards},
                    ),
                    est_tokens=max(1_500, ap.est_output_tokens),
                    testcase=TestCasePayload(
                        feature_id=feature.feature_id, feature_title=feature.title,
                        reduce_task_id=reduce_id, analyze_task_id=atask.task_id,
                        shard_index=idx, total_shards=total_shards,
                        scope_ids=list(ap.scope_ids), scope_titles=list(ap.scope_titles),
                    ),
                ))

        return FeatureDagPlan(
            feature_id=feature.feature_id, title=feature.title, module=feature.module,
            analyze_tasks=analyze_tasks, reduce_task=reduce_task,
            render_srs_task=render_srs_task, testcase_tasks=testcase_tasks,
            est_frontend_tokens=feat_fe, est_backend_tokens=feat_be, est_output_tokens=feat_out,
        )

    def plan_manifest(
        self,
        manifest: ManifestV3,
        *,
        include_testcases: bool = True,
        include_flowchart: bool = False,
        hash_mode: Literal["content", "stat"] = "content",
    ) -> List[FeatureDagPlan]:
        """Plan every feature in a ManifestV3 into flat 3-tier Task sub-DAGs."""
        return [
            self.plan_feature(
                feat,
                include_testcases=include_testcases,
                include_flowchart=include_flowchart,
                hash_mode=hash_mode,
            )
            for feat in manifest.features
        ]


__all__ = [
    "DEFAULT_GATE_VERSION",
    "DEFAULT_PROMPT_VERSION",
    "TaskPlanner",
    "is_write_target",
]
