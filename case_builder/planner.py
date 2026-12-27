"""Zero-LLM, zero-source-read Task Planner (`Feature/Scope -> flat 3-tier Task DAG`)."""
from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any, Dict, List, Literal, Optional, Sequence, Set, Tuple

from .budget import (
    ModelBudgetProfile,
    est_frontend_bytes_tokens,
    est_output_tokens,
)
from .manifest import ActionSpec, FeatureSpec, ManifestV3
from .tasks import (
    AnalyzePayload,
    FeatureDagPlan,
    ReducePayload,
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

DEFAULT_PROMPT_VERSION = "v5.0"
DEFAULT_GATE_VERSION = "5"
_EST_BYTES_PER_LINE = 42
_WRITE_METHODS = frozenset({"PUT", "DELETE", "PATCH"})
_WRITE_ENDPOINT_STEMS = frozenset({
    "save", "create", "add", "update", "edit", "delete", "remove", "submit",
    "publish", "approve", "reject", "export", "import", "upload", "login",
    "toggle", "reset", "enable", "disable", "set", "batch", "sync", "write",
})


def is_write_target(method: str, path: str) -> bool:
    """Classify a backend endpoint/command as write vs read using HTTP method or tail verb stem."""
    m = (method or "").strip().upper()
    if m in _WRITE_METHODS:
        return True
    raw = (path or "").strip()
    segs = [seg for seg in re.split(r"[/\\:]", raw) if seg and not seg.startswith((":", "{", "$"))]
    tail = segs[-1].split(".")[0].lower() if segs else ""
    if not tail:
        return False
    parts = [p for p in re.split(r"[-_]", tail) if p]
    lead = parts[0] if parts else tail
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
        name=act.name,
        scope_id=scope_id,
        position=act.position,
        handler=act.handler,
        permission=act.permission,
        trigger_condition=act.trigger_condition,
        api_ref=act.api_ref,
        file=act.file,
        line=act.line,
        status=act.status,
        origin=act.origin,
        widget_tag=act.widget_tag,
    )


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

    def _resolve_within(self, root: str, rel_path: str) -> Optional[str]:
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
        if index is not None:
            digest = index.sha12(abs_p)
            if digest:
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
            if not fspec.path or fspec.path in widget_files:
                continue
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
                est_bytes = min(st_size, max(1, span_lines) * _EST_BYTES_PER_LINE)
                total_tokens += est_frontend_bytes_tokens(est_bytes)
        return total_tokens

    def _dedup_files(self, files: Sequence[TaskFileSpec], widget_files: Set[str]) -> List[TaskFileSpec]:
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
                for s_ln, e_ln in merge_line_spans([sp for sp in spans if sp is not None]):
                    out.append(TaskFileSpec(path=p, lines=(s_ln, e_ln)))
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
                meta = self.graph_store.query_call_tree_meta(
                    tgt.target_id,
                    target_kind=tgt.target_kind,
                    lang=tgt.language,
                )
                meta_by_target[tgt.target_id] = meta
            lines = meta.estimate_backend_lines()
            tokens = meta.estimate_backend_tokens()
            bfiles = sorted({norm_rel_path(nd.file_path) for nd in meta.nodes if nd.file_path})
            if tgt.controller_file and tgt.controller_file not in bfiles:
                bfiles = sorted({*bfiles, tgt.controller_file})
            return tgt.model_copy(update={
                "est_backend_lines": lines,
                "est_backend_tokens": tokens,
                "backend_files": bfiles,
            })

        # Channel 1: CodeGraph symbol/line-span cross-tier CTE
        seeds = feature.to_scope_seeds(include_action_handlers=True)
        cg_hits = self.graph_store.discover_cross_tier_targets(scope_seeds=seeds, max_fe_depth=4)
        for hit in cg_hits:
            sid = hit.get("origin_scope_id") or fallback_sid
            if sid not in valid_sids:
                sid = fallback_sid
            tid = str(hit.get("target_id") or "").strip()
            if not tid:
                continue
            if any(existing.target_id == tid for existing in targets_by_scope[sid]):
                continue
            raw_kind = str(hit.get("target_kind") or "").strip().lower()
            tkind: Literal["route", "symbol"] = "route" if raw_kind == "route" else "symbol"
            method = str(hit.get("method") or "RPC").strip().upper()
            path = str(hit.get("path") or hit.get("target_name") or tid).strip()
            tgt = ResolvedTarget(
                target_id=tid,
                target_kind=tkind,
                scope_id=sid,
                method=method,
                path=path,
                matched=True,
                controller_file=str(hit.get("target_file") or ""),
                controller_line=int(hit.get("target_start_line") or 0),
                language=str(hit.get("target_language") or ""),
                source="codegraph",
                is_write=is_write_target(method, path),
                source_file=str(hit.get("source_file") or hit.get("origin_file") or ""),
                source_symbol=str(hit.get("source_symbol") or ""),
                source_line=int(hit.get("source_line") or 0),
                channel=str(hit.get("channel") or ""),
                synthesized_by=str(hit.get("synthesized_by") or ""),
                registered_at=str(hit.get("registered_at") or ""),
            )
            targets_by_scope[sid].append(_attach_meta(tgt))

        # Channel 2: Declarative scope.endpoints[] fallback via PathNormalizer
        reg_routes = self._registered_routes() if any(sc.endpoints for sc in feature.scopes) else []
        for sc in feature.scopes:
            for ep in sc.endpoints:
                if any(
                    self.normalizer.routes_match(ex.path, ep.path, method_a=ex.method, method_b=ep.method)
                    for ex in targets_by_scope[sc.scope_id]
                ):
                    continue
                route = self.normalizer.find_best_route_match(ep.path, ep.method, reg_routes) if reg_routes else None
                if route is not None:
                    rid = str(route["id"])
                    if any(ex.target_id == rid for ex in targets_by_scope[sc.scope_id]):
                        continue
                    method = str(route.get("method") or ep.method).upper()
                    rpath = str(route.get("path") or ep.path)
                    tgt = ResolvedTarget(
                        target_id=rid,
                        target_kind="route",
                        scope_id=sc.scope_id,
                        method=method,
                        path=rpath,
                        matched=True,
                        controller_file=str(route.get("file_path") or ""),
                        controller_line=int(route.get("start_line") or 0),
                        language=str(route.get("language") or ""),
                        source="manifest",
                        is_write=is_write_target(method, rpath),
                        source_file=ep.file,
                        source_symbol=ep.callee,
                        source_line=ep.line,
                    )
                    targets_by_scope[sc.scope_id].append(_attach_meta(tgt))
                else:
                    ext_id = f"ext:{ep.method.upper()}:{ep.path}"
                    if any(ex.target_id == ext_id for ex in targets_by_scope[sc.scope_id]):
                        continue
                    targets_by_scope[sc.scope_id].append(
                        ResolvedTarget(
                            target_id=ext_id,
                            target_kind="external",
                            scope_id=sc.scope_id,
                            method=ep.method.upper(),
                            path=ep.path,
                            matched=False,
                            source="manifest",
                            is_write=is_write_target(ep.method, ep.path),
                            source_file=ep.file,
                            source_symbol=ep.callee,
                            source_line=ep.line,
                        )
                    )

        return targets_by_scope, meta_by_target

    def _estimate_targets_backend_tokens(
        self,
        targets: Sequence[ResolvedTarget],
        meta_by_target: Dict[str, CallTreeMeta],
    ) -> int:
        metas = [meta_by_target[t.target_id] for t in targets if t.matched and t.target_id in meta_by_target]
        if not metas:
            return 0
        _, est_tok = estimate_merged_backend_budget(metas)
        return est_tok

    def _estimate_bucket_output_tokens(
        self,
        targets: Sequence[ResolvedTarget],
        active_action_count: int,
    ) -> int:
        write_cnt = sum(1 for t in targets if t.is_write)
        read_cnt = len(targets) - write_cnt
        return est_output_tokens(
            active_actions=active_action_count,
            write_targets=write_cnt,
            read_targets=read_cnt,
            thinking_mode=self.thinking_mode,
        )

    def _pack_groups_into_two(
        self,
        groups: Sequence[List[ResolvedTarget]],
        meta_by_target: Dict[str, CallTreeMeta],
    ) -> Tuple[List[ResolvedTarget], List[ResolvedTarget]]:
        """Pack >=2 atomic target groups into 2 balanced halves by deduplicated backend tokens."""
        ranked = sorted(
            groups,
            key=lambda g: (-self._estimate_targets_backend_tokens(g, meta_by_target), -len(g), g[0].target_id),
        )
        left: List[ResolvedTarget] = list(ranked[0])
        right: List[ResolvedTarget] = list(ranked[1])
        for grp in ranked[2:]:
            l_tok = self._estimate_targets_backend_tokens(left, meta_by_target)
            r_tok = self._estimate_targets_backend_tokens(right, meta_by_target)
            if (l_tok, len(left)) <= (r_tok, len(right)):
                left.extend(grp)
            else:
                right.extend(grp)
        return left, right

    def _bisect_by_min_line_increment(
        self,
        targets: Sequence[ResolvedTarget],
        meta_by_target: Dict[str, CallTreeMeta],
    ) -> Tuple[List[ResolvedTarget], List[ResolvedTarget]]:
        """Partition targets into 2 non-empty buckets minimizing CodeGraph deduplicated line increments."""
        ordered = sorted(targets, key=lambda t: (-t.est_backend_lines, t.target_id))
        seed_a = ordered[0]
        rest = ordered[1:]
        meta_a = [meta_by_target[seed_a.target_id]] if seed_a.target_id in meta_by_target else []
        base_a_lines = estimate_merged_backend_budget(meta_a)[0] if meta_a else 0

        def _delta_from_a(t: ResolvedTarget) -> Tuple[int, int, str]:
            tm = meta_by_target.get(t.target_id)
            if tm is None:
                return (t.est_backend_lines, 0, t.target_id)
            merged_l = estimate_merged_backend_budget([*meta_a, tm])[0]
            return (merged_l - base_a_lines, t.est_backend_lines, t.target_id)

        seed_b = max(rest, key=_delta_from_a)
        bucket_a: List[ResolvedTarget] = [seed_a]
        bucket_b: List[ResolvedTarget] = [seed_b]
        metas_a: List[CallTreeMeta] = list(meta_a)
        metas_b: List[CallTreeMeta] = [meta_by_target[seed_b.target_id]] if seed_b.target_id in meta_by_target else []

        for tgt in rest:
            if tgt.target_id == seed_b.target_id:
                continue
            tm = meta_by_target.get(tgt.target_id)
            cur_a = estimate_merged_backend_budget(metas_a)[0] if metas_a else 0
            cur_b = estimate_merged_backend_budget(metas_b)[0] if metas_b else 0
            new_a = estimate_merged_backend_budget([*metas_a, tm])[0] if tm is not None else cur_a
            new_b = estimate_merged_backend_budget([*metas_b, tm])[0] if tm is not None else cur_b
            delta_a, delta_b = new_a - cur_a, new_b - cur_b
            if (delta_a, new_a, len(bucket_a)) <= (delta_b, new_b, len(bucket_b)):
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
        scope_fe_tokens: int,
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

        left: List[ResolvedTarget] = []
        right: List[ResolvedTarget] = []

        # Priority 1: Backend controller_file boundary
        by_ctrl: Dict[str, List[ResolvedTarget]] = {}
        for t in targets:
            ck = t.controller_file or ("__ext__" if not t.matched else "__unknown__")
            by_ctrl.setdefault(ck, []).append(t)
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
            *self._split_overloaded_targets(
                left,
                scope_fe_tokens=scope_fe_tokens,
                action_count_fn=action_count_fn,
                meta_by_target=meta_by_target,
            ),
            *self._split_overloaded_targets(
                right,
                scope_fe_tokens=scope_fe_tokens,
                action_count_fn=action_count_fn,
                meta_by_target=meta_by_target,
            ),
        ]

    def _compute_analyze_hash(
        self,
        payload: AnalyzePayload,
        *,
        hash_mode: Literal["content", "stat"],
    ) -> str:
        local_hashes = sorted(
            (f.path, self._file_hash(self.client_root, f.path, index=self.client_index, hash_mode=hash_mode))
            for f in payload.files
        )
        backend_files = sorted({bf for t in payload.targets for bf in t.backend_files if bf})
        backend_hashes = [
            (bf, self._file_hash(self.project_root, bf, index=self.repo_index, hash_mode=hash_mode))
            for bf in backend_files
        ]
        canonical = json.dumps(
            {
                "kind": "analyze",
                "feature_id": payload.feature_id,
                "scope_ids": payload.scope_ids,
                "files": [f.model_dump(mode="json") for f in payload.files],
                "local_hashes": local_hashes,
                "backend_hashes": backend_hashes,
                "targets": [
                    {
                        "target_id": t.target_id,
                        "target_kind": t.target_kind,
                        "method": t.method,
                        "path": t.path,
                        "matched": t.matched,
                        "scope_id": t.scope_id,
                    }
                    for t in payload.targets
                ],
                "actions": [a.model_dump(mode="json") for a in payload.mandatory_actions],
                "commented_actions": [a.model_dump(mode="json") for a in payload.commented_actions],
                "widget_refs": [w.model_dump(mode="json") for w in payload.widget_refs],
                "permissions": payload.permissions,
                "dict_codes": payload.dict_codes,
                "is_primary_ui": payload.is_primary_ui,
                "rules_fp": self.rules_fingerprint,
                "dict_fp": self.dict_fingerprint,
                "prompt_version": self.prompt_version,
                "gate_version": self.gate_version,
                "budget_fp": self._budget_fp,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

    def _compute_downstream_hash(self, kind: str, body: Dict[str, Any]) -> str:
        canonical = json.dumps(
            {
                "kind": kind,
                **body,
                "prompt_version": self.prompt_version,
                "gate_version": self.gate_version,
                "budget_fp": self._budget_fp,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

    def plan_feature(
        self,
        feature: FeatureSpec,
        *,
        include_testcases: bool = True,
        hash_mode: Literal["content", "stat"] = "content",
    ) -> FeatureDagPlan:
        """Build a deterministic 3-tier Task sub-DAG (`AnalyzeTask[] -> ReduceTask -> TestCaseTask[]`) with 0 source reads."""
        widget_refs = [TaskWidgetRef(tag=w.tag, file=w.file, summary=w.summary) for w in feature.widget_refs]
        widget_files = {w.file for w in widget_refs}
        eff_perms = feature.effective_permissions()
        targets_by_scope, meta_by_target = self._resolve_feature_targets(feature)

        all_files = self._dedup_files(
            [TaskFileSpec(path=f.path, lines=f.lines) for sc in feature.scopes for f in sc.files],
            widget_files,
        )
        all_targets: List[ResolvedTarget] = []
        seen_tids: Set[str] = set()
        for sc in feature.scopes:
            for t in targets_by_scope[sc.scope_id]:
                if t.target_id not in seen_tids:
                    seen_tids.add(t.target_id)
                    all_targets.append(t)

        all_active_actions: List[TaskAction] = []
        all_commented_actions: List[TaskAction] = []
        for sc in feature.scopes:
            for act in sc.actions:
                ta = _scope_action_to_task_action(sc.scope_id, act)
                if ta.status == "active":
                    all_active_actions.append(ta)
                else:
                    all_commented_actions.append(ta)

        feat_fe_tokens = self._estimate_files_tokens(all_files, widget_files)
        feat_be_tokens = self._estimate_targets_backend_tokens(all_targets, meta_by_target)
        feat_out_tokens = self._estimate_bucket_output_tokens(all_targets, len(all_active_actions))

        analyze_payloads: List[AnalyzePayload] = []

        # Rule ①: Light-page auto-merge (K = 1)
        if self.budget_profile.fits_single_task(
            routes=len(all_targets),
            frontend_tokens=feat_fe_tokens,
            backend_tokens=feat_be_tokens,
            output_tokens=feat_out_tokens,
        ):
            analyze_payloads.append(
                AnalyzePayload(
                    feature_id=feature.feature_id,
                    feature_title=feature.title,
                    module=feature.module,
                    entry_ref=feature.entry_ref,
                    primary_file=feature.primary_file,
                    scope_ids=[sc.scope_id for sc in feature.scopes],
                    scope_titles=[sc.title for sc in feature.scopes],
                    files=all_files,
                    widget_refs=widget_refs,
                    targets=all_targets,
                    mandatory_actions=all_active_actions,
                    commented_actions=all_commented_actions,
                    permissions=eff_perms,
                    dict_codes=list(feature.dict_codes),
                    is_primary_ui=True,
                    est_frontend_tokens=feat_fe_tokens,
                    est_backend_tokens=feat_be_tokens,
                    est_output_tokens=feat_out_tokens,
                )
            )
        else:
            # Rule ② & Rule ③: Per-Scope mapping and overloaded Scope recursive bisection
            for sc in feature.scopes:
                sc_files = self._dedup_files(
                    [TaskFileSpec(path=f.path, lines=f.lines) for f in sc.files],
                    widget_files,
                )
                sc_targets = list(targets_by_scope[sc.scope_id])
                sc_active = [_scope_action_to_task_action(sc.scope_id, a) for a in sc.actions if a.status == "active"]
                sc_commented = [_scope_action_to_task_action(sc.scope_id, a) for a in sc.actions if a.status != "active"]
                sc_fe_tokens = self._estimate_files_tokens(sc_files, widget_files)
                sc_be_tokens = self._estimate_targets_backend_tokens(sc_targets, meta_by_target)
                sc_out_tokens = self._estimate_bucket_output_tokens(sc_targets, len(sc_active))

                if len(sc_targets) <= 1 or self.budget_profile.fits_single_task(
                    routes=len(sc_targets),
                    frontend_tokens=sc_fe_tokens,
                    backend_tokens=sc_be_tokens,
                    output_tokens=sc_out_tokens,
                ):
                    if not sc_targets and not sc_active and not sc_files:
                        continue
                    analyze_payloads.append(
                        AnalyzePayload(
                            feature_id=feature.feature_id,
                            feature_title=feature.title,
                            module=feature.module,
                            entry_ref=feature.entry_ref,
                            primary_file=feature.primary_file,
                            scope_ids=[sc.scope_id],
                            scope_titles=[sc.title],
                            files=sc_files,
                            widget_refs=widget_refs,
                            targets=sc_targets,
                            mandatory_actions=sc_active,
                            commented_actions=sc_commented,
                            permissions=eff_perms,
                            dict_codes=list(feature.dict_codes),
                            is_primary_ui=True,
                            est_frontend_tokens=sc_fe_tokens,
                            est_backend_tokens=sc_be_tokens,
                            est_output_tokens=sc_out_tokens,
                        )
                    )
                    continue

                def _est_action_cnt(sub_targets: Sequence[ResolvedTarget]) -> int:
                    return sum(
                        1
                        for a in sc_active
                        if a.api_ref
                        and any(self.normalizer.routes_match(a.api_ref, t.path, method_b=t.method) for t in sub_targets)
                    )

                buckets = self._split_overloaded_targets(
                    sc_targets,
                    scope_fe_tokens=sc_fe_tokens,
                    action_count_fn=_est_action_cnt,
                    meta_by_target=meta_by_target,
                )

                bucket_actions: List[List[TaskAction]] = [[] for _ in buckets]
                unassigned_actions: List[TaskAction] = []
                for act in sc_active:
                    placed = False
                    if act.api_ref:
                        for b_idx, b_targets in enumerate(buckets):
                            if any(self.normalizer.routes_match(act.api_ref, t.path, method_b=t.method) for t in b_targets):
                                bucket_actions[b_idx].append(act)
                                placed = True
                                break
                    if not placed:
                        unassigned_actions.append(act)

                bucket_be_tokens = [self._estimate_targets_backend_tokens(bt, meta_by_target) for bt in buckets]
                lightest_idx = min(
                    range(len(buckets)),
                    key=lambda idx: (bucket_be_tokens[idx], len(buckets[idx]), idx),
                )
                bucket_actions[lightest_idx].extend(unassigned_actions)

                for b_idx, b_targets in enumerate(buckets):
                    is_primary = b_idx == lightest_idx
                    b_acts = bucket_actions[b_idx]
                    b_comm = sc_commented if is_primary else []
                    b_be = bucket_be_tokens[b_idx]
                    b_out = self._estimate_bucket_output_tokens(b_targets, len(b_acts))
                    analyze_payloads.append(
                        AnalyzePayload(
                            feature_id=feature.feature_id,
                            feature_title=feature.title,
                            module=feature.module,
                            entry_ref=feature.entry_ref,
                            primary_file=feature.primary_file,
                            scope_ids=[sc.scope_id],
                            scope_titles=[f"{sc.title}（子任务 {b_idx + 1}/{len(buckets)}）"],
                            files=sc_files,
                            widget_refs=widget_refs,
                            targets=b_targets,
                            mandatory_actions=b_acts,
                            commented_actions=b_comm,
                            permissions=eff_perms,
                            dict_codes=list(feature.dict_codes),
                            is_primary_ui=is_primary,
                            est_frontend_tokens=sc_fe_tokens,
                            est_backend_tokens=b_be,
                            est_output_tokens=b_out,
                        )
                    )

        if len(analyze_payloads) >= 2:
            briefs = [
                f"{p.scope_titles[0] if p.scope_titles else p.scope_ids[0]}: "
                + (", ".join(t.display_endpoint for t in p.targets[:4]) or "纯界面交互")
                for p in analyze_payloads
            ]
            for idx, p in enumerate(analyze_payloads):
                p.sibling_summaries = [b for j, b in enumerate(briefs) if j != idx]

        analyze_tasks: List[TaskSpec] = []
        for idx, payload in enumerate(analyze_payloads, 1):
            tid = f"{feature.feature_id}::analyze::{idx:02d}"
            ihash = self._compute_analyze_hash(payload, hash_mode=hash_mode)
            est_total = (
                self.budget_profile.fixed_scaffold_tokens
                + payload.est_frontend_tokens
                + payload.est_backend_tokens
                + payload.est_output_tokens
            )
            analyze_tasks.append(
                TaskSpec(
                    task_id=tid,
                    feature_id=feature.feature_id,
                    kind="analyze",
                    deps=[],
                    input_hash=ihash,
                    est_tokens=est_total,
                    analyze=payload,
                )
            )

        reduce_id = f"{feature.feature_id}::reduce"
        reduce_payload = ReducePayload(
            feature_id=feature.feature_id,
            feature_title=feature.title,
            module=feature.module,
            entry_ref=feature.entry_ref,
            primary_file=feature.primary_file,
            analyze_task_ids=[t.task_id for t in analyze_tasks],
            permissions=eff_perms,
            dict_codes=list(feature.dict_codes),
            all_mandatory_actions=all_active_actions,
            all_targets=all_targets,
        )
        reduce_hash = self._compute_downstream_hash(
            "reduce",
            {
                "feature_id": feature.feature_id,
                "dep_hashes": [(t.task_id, t.input_hash) for t in analyze_tasks],
                "permissions": eff_perms,
                "dict_codes": feature.dict_codes,
            },
        )
        reduce_task = TaskSpec(
            task_id=reduce_id,
            feature_id=feature.feature_id,
            kind="reduce",
            deps=[t.task_id for t in analyze_tasks],
            input_hash=reduce_hash,
            est_tokens=0,
            reduce=reduce_payload,
        )

        testcase_tasks: List[TaskSpec] = []
        if include_testcases:
            total_shards = len(analyze_tasks)
            for idx, atask in enumerate(analyze_tasks):
                ap = atask.analyze
                assert ap is not None
                tc_id = f"{feature.feature_id}::testcase::{idx + 1:02d}"
                tc_payload = TestCasePayload(
                    feature_id=feature.feature_id,
                    feature_title=feature.title,
                    reduce_task_id=reduce_id,
                    analyze_task_id=atask.task_id,
                    shard_index=idx,
                    total_shards=total_shards,
                    scope_ids=list(ap.scope_ids),
                    scope_titles=list(ap.scope_titles),
                )
                tc_hash = self._compute_downstream_hash(
                    "testcase",
                    {
                        "feature_id": feature.feature_id,
                        "reduce_hash": reduce_hash,
                        "analyze_hash": atask.input_hash,
                        "shard_index": idx,
                        "total_shards": total_shards,
                    },
                )
                testcase_tasks.append(
                    TaskSpec(
                        task_id=tc_id,
                        feature_id=feature.feature_id,
                        kind="testcase",
                        deps=[reduce_id],
                        input_hash=tc_hash,
                        est_tokens=max(1_500, ap.est_output_tokens),
                        testcase=tc_payload,
                    )
                )

        return FeatureDagPlan(
            feature_id=feature.feature_id,
            title=feature.title,
            module=feature.module,
            analyze_tasks=analyze_tasks,
            reduce_task=reduce_task,
            testcase_tasks=testcase_tasks,
            est_frontend_tokens=feat_fe_tokens,
            est_backend_tokens=feat_be_tokens,
            est_output_tokens=feat_out_tokens,
        )

    def plan_manifest(
        self,
        manifest: ManifestV3,
        *,
        include_testcases: bool = True,
        hash_mode: Literal["content", "stat"] = "content",
    ) -> List[FeatureDagPlan]:
        """Plan every feature in a ManifestV3 into flat 3-tier Task sub-DAGs."""
        return [
            self.plan_feature(feat, include_testcases=include_testcases, hash_mode=hash_mode)
            for feat in manifest.features
        ]


__all__ = [
    "DEFAULT_GATE_VERSION",
    "DEFAULT_PROMPT_VERSION",
    "TaskPlanner",
    "is_write_target",
]
