"""Zero-LLM offline repository health audit, v5 0-read Token cost pre-estimation, baseline diff, and golden suite."""
from __future__ import annotations

import collections
import datetime
import json
import math
import os
import re
import shutil
import sqlite3
import tempfile
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from .agent.planner import ExecutionPlanner
from .budget import ModelBudgetProfile
from .config import PipelineConfig, load_project_config
from .context.builder import ContextBuilder
from .context.catalog import load_catalog
from .context.progressive import dedup_exec_chars
from .manifest import (
    ManifestLoader,
    ManifestValidator,
    has_manifest_v3,
    resolve_v3_client_root,
    resolve_v3_project_root,
)
from .planner import TaskPlanner
from .utils import atomic_write_json
from .workspace import BackendSlice, GraphStore, PathNormalizer, RepoIndex

_CTRL_RE = re.compile(r"controller\.(?:java|kt|cs|py|go|ts|js)$", re.I)
_WEIGHT = {"HIGH": 3, "MEDIUM": 2, "LOW": 1}
_RETRY_OVERHEAD_RATIO = 0.15


class AuditMetrics(BaseModel):
    total_entries: int = 0
    registered_routes: int = 0
    backend_controller_files: int = 0
    zero_call_entries: int = 0
    matched_be_entries: int = 0
    matched_unique_routes: int = 0
    entries_with_tables: int = 0
    total_unique_tables: int = 0
    unique_dict_codes: int = 0
    active_ui_actions: int = 0
    commented_ui_actions: int = 0
    unique_permissions: int = 0
    max_call_tree_nodes: int = 0
    max_prompt_slice_chars: int = 0
    total_planned_tasks: int = 0
    max_task_routes: int = 0
    max_task_exec_chars: int = 0
    controller_survival_rate: float = 1.0
    unmatched_calls_total: int = 0
    param_prefix_unmatched_calls: int = 0
    unmatched_prefix_counts: Dict[str, int] = Field(default_factory=dict)
    anomaly_counts: Dict[str, int] = Field(default_factory=dict)
    # v5 Task-First 0-read DAG topology & pre-run Token cost estimates
    light_page_features: int = 0
    light_page_ratio: float = 0.0
    max_task_frontend_tokens: int = 0
    max_task_backend_tokens: int = 0
    max_task_output_tokens: int = 0
    est_input_tokens_baseline: int = 0
    est_output_tokens_baseline: int = 0
    est_total_tokens_baseline: int = 0
    est_total_tokens_with_retry: int = 0


class SampleEvidence(BaseModel):
    entry_title: str
    route_path: str
    component_path: str
    detail: str


class RootCauseCluster(BaseModel):
    cluster_id: str
    probe_id: str
    severity: str
    impact_score: int = 0
    affected_entries: int = 0
    summary: str
    samples: List[SampleEvidence] = Field(default_factory=list)


class AuditReport(BaseModel):
    schema_version: str = "3.0"
    project_root: str
    client_root: str
    generated_at: str
    dialect_profile_used: Optional[str] = None
    budget_profile_name: str = "standard-32k"
    metrics: AuditMetrics
    clusters: List[RootCauseCluster] = Field(default_factory=list)


class MetricRegression(BaseModel):
    metric: str
    before: Any
    after: Any
    reason: str


class AuditDiffReport(BaseModel):
    passed: bool = True
    regressions: List[MetricRegression] = Field(default_factory=list)
    improvements: List[str] = Field(default_factory=list)
    summary: str = ""


def _matches_ignored_prefix(path: str, prefixes: List[str]) -> bool:
    norm = "/" + (path or "").strip().lstrip("/").lower()
    if norm == "/":
        return False
    for raw in prefixes:
        if pb := ("/" + raw.strip().strip("/").lower()).rstrip("/"):
            if pb != "/" and (norm == pb or norm.startswith(pb + "/")):
                return True
    return False


def _evaluate_controller_survival(slices: List[BackendSlice], formatted: str) -> Tuple[bool, bool]:
    headers = [
        f"#### `{it.name}` ({it.file_path}:{it.start_line}-{it.end_line})"
        for s in slices if s.matched
        for it in s.call_tree
        if it.code_snippet and not (it.file_path.endswith(".xml") or it.kind in ("xml_mapper", "sql_mapper")) and it.depth <= 1
    ]
    return (False, True) if not headers else (True, any(h in formatted for h in headers))


def _build_clusters(metrics: AuditMetrics, records: List[Dict[str, Any]]) -> List[RootCauseCluster]:
    clusters: List[RootCauseCluster] = []

    def _add(cid: str, pid: str, sev: str, aff: int, summary: str, samples: List[SampleEvidence]) -> None:
        clusters.append(RootCauseCluster(
            cluster_id=cid, probe_id=pid, severity=sev,
            impact_score=max(1, aff) * _WEIGHT.get(sev, 1), affected_entries=aff, summary=summary, samples=samples[:3],
        ))

    stale_index = metrics.backend_controller_files >= 5 and metrics.registered_routes <= 2
    if stale_index:
        _add("INV02_STALE_OR_MISSING_INDEX", "INV-02", "HIGH", max(1, metrics.total_entries),
             f"后端存在 {metrics.backend_controller_files} 个 Controller，但仅索引 {metrics.registered_routes} 条路由。", [])
    if metrics.total_entries == 0 and metrics.registered_routes >= 3:
        _add("INV00_ZERO_CLIENT_ENTRIES", "INV-00", "HIGH", metrics.registered_routes,
             f"后端已索引 {metrics.registered_routes} 条路由，但前端入口为 0。", [])
    if metrics.param_prefix_unmatched_calls >= 2:
        _add("INV01_PARAM_PREFIX_URL", "INV-01", "HIGH", metrics.param_prefix_unmatched_calls,
             f"检测到 {metrics.param_prefix_unmatched_calls} 次未匹配接口以 `{{param}}` 开头。", [])
    if metrics.max_call_tree_nodes > 60 or metrics.max_prompt_slice_chars > 36000:
        _add("INV04_FANOUT_OVERFLOW", "INV-04", "MEDIUM", 1,
             f"后端切片超过预算警戒线：最大调用树 {metrics.max_call_tree_nodes} 节点，最大切片 {metrics.max_prompt_slice_chars} 字符。", [])
    if metrics.controller_survival_rate < 0.90:
        _add("INV04_CONTROLLER_STARVATION", "INV-04", "HIGH", 1,
             f"核心 Controller/Service 留存率仅 {metrics.controller_survival_rate:.0%}。", [])

    for code, sev in (
        ("ANOMALY_MANIFEST_DRIFT", "HIGH"),
        ("ANOMALY_ZERO_API", "HIGH"),
        ("ANOMALY_PARTIAL_API_LOSS", "HIGH"),
    ):
        cnt = metrics.anomaly_counts.get(code, 0)
        if cnt > 0:
            samps = [
                SampleEvidence(entry_title=r["entry_title"], route_path=r["route_path"], component_path=r["component_path"], detail=r["anomaly_messages"].get(code, code))
                for r in records if code in r.get("anomaly_codes", ())
            ]
            eff_sev = sev if (code == "ANOMALY_MANIFEST_DRIFT" or cnt >= 2) else "MEDIUM"
            _add(f"INV05_{code}", "INV-05", eff_sev, cnt, f"全仓共 {cnt} 个入口触发 `{code}`。", samps)

    clusters.sort(key=lambda c: (-c.impact_score, c.cluster_id))
    return clusters


def compare_audit_reports(
    baseline: AuditReport,
    current: AuditReport,
    *,
    max_call_tree_nodes: int = 60,
    max_prompt_slice_chars: int = 36000,
    min_controller_survival: float = 0.90,
    max_metrics: Optional[Dict[str, int]] = None,
) -> AuditDiffReport:
    b, c = baseline.metrics, current.metrics
    regressions: List[MetricRegression] = []
    improvements: List[str] = []

    for fname, lbl in [
        ("matched_be_entries", "命中后端路由入口数"),
        ("matched_unique_routes", "命中去重后端路由数"),
        ("entries_with_tables", "成功抽表入口数"),
        ("total_unique_tables", "抽取去重数据表总数"),
        ("unique_dict_codes", "提取去重字典编码数"),
        ("active_ui_actions", "活跃 UI 按钮数"),
        ("commented_ui_actions", "已注释 UI 按钮数"),
        ("unique_permissions", "提取去重权限标识数"),
    ]:
        bv, cv = getattr(b, fname), getattr(c, fname)
        if cv < bv:
            regressions.append(MetricRegression(metric=fname, before=bv, after=cv, reason=f"{lbl}退化: {bv} -> {cv}"))
        elif cv > bv:
            improvements.append(f"{lbl}提升: {bv} -> {cv} (+{cv - bv})")

    if c.max_call_tree_nodes > max(b.max_call_tree_nodes, max_call_tree_nodes):
        regressions.append(MetricRegression(metric="max_call_tree_nodes", before=b.max_call_tree_nodes, after=c.max_call_tree_nodes, reason=f"最大调用树节点超限: {c.max_call_tree_nodes}"))
    if c.max_prompt_slice_chars > max(b.max_prompt_slice_chars, max_prompt_slice_chars):
        regressions.append(MetricRegression(metric="max_prompt_slice_chars", before=b.max_prompt_slice_chars, after=c.max_prompt_slice_chars, reason=f"最大 Prompt 切片超限: {c.max_prompt_slice_chars}"))
    if c.controller_survival_rate < min(b.controller_survival_rate, min_controller_survival):
        regressions.append(MetricRegression(metric="controller_survival_rate", before=b.controller_survival_rate, after=c.controller_survival_rate, reason=f"核心代码留存率下降: {c.controller_survival_rate:.0%}"))

    for code in ("ANOMALY_MANIFEST_DRIFT", "ANOMALY_ZERO_API", "ANOMALY_PARTIAL_API_LOSS"):
        bv, cv = b.anomaly_counts.get(code, 0), c.anomaly_counts.get(code, 0)
        if cv > bv:
            regressions.append(MetricRegression(metric=f"anomaly:{code}", before=bv, after=cv, reason=f"高危异常 `{code}` 增加: {bv} -> {cv}"))

    for mk, ub in (max_metrics or {}).items():
        if ub is not None and hasattr(c, mk) and isinstance(cv := getattr(c, mk), (int, float)) and cv > int(ub):
            regressions.append(MetricRegression(metric=f"max:{mk}", before=int(ub), after=cv, reason=f"{mk} 过提取膨胀: {cv} > {int(ub)}"))

    passed = len(regressions) == 0
    summary = f"PASS: 无指标退化，共 {len(improvements)} 项正向改善。" if passed else f"FAIL: 检测到 {len(regressions)} 项指标退化 ({'; '.join(r.reason for r in regressions[:3])})"
    return AuditDiffReport(passed=passed, regressions=regressions, improvements=improvements, summary=summary)


class AuditRunner:
    @staticmethod
    def run_v3(
        project_root: str,
        *,
        client_dir: Optional[str] = None,
        include_patterns: Optional[List[str]] = None,
        exclude_patterns: Optional[List[str]] = None,
        only_menu: bool = False,
        dict_file: Optional[str] = None,
        context_file: Optional[str] = None,
        profile_path: Optional[str] = None,
        budget_profile: Optional[ModelBudgetProfile] = None,
        include_testcases: bool = True,
    ) -> AuditReport:
        """Zero-source-render v5 Manifest v3 offline health audit + DAG topology + pre-run Token cost estimator."""
        proj_root = resolve_v3_project_root(project_root)
        proj_cfg, cfg_src = load_project_config(proj_root, explicit_path=profile_path)
        eff_client_dir = client_dir or proj_cfg.project.client_dir
        cli_root = resolve_v3_client_root(proj_root, eff_client_dir, manifest_path=proj_cfg.project.manifest_path)
        profile = budget_profile or proj_cfg.budget

        repo_index = RepoIndex(proj_root, extra_ignore_patterns=proj_cfg.project.ignore_path_patterns)
        client_index = repo_index if os.path.abspath(cli_root) == os.path.abspath(proj_root) else RepoIndex(cli_root)
        normalizer = PathNormalizer(
            global_prefixes=proj_cfg.routing.gateway_prefixes,
            context_paths=proj_cfg.routing.context_paths,
            strip_suffixes=proj_cfg.routing.strip_suffixes,
        )
        graph_store = GraphStore(proj_root, auto_index=False, repo_index=repo_index, project_config=proj_cfg)
        catalog = load_catalog(proj_root, dict_file=dict_file, context_file=context_file, repo_index=repo_index)
        loader = ManifestLoader(manifest_path=proj_cfg.project.manifest_path)
        manifest, _ = loader.load(cli_root)
        features = list(manifest.features) if manifest is not None else []

        inc = include_patterns if include_patterns is not None else proj_cfg.project.include_patterns
        exc = exclude_patterns if exclude_patterns is not None else proj_cfg.project.exclude_patterns
        if inc:
            features = [f for f in features if any(p in f.entry_ref or p in f.title or p in f.feature_id for p in inc)]
        if exc:
            features = [f for f in features if not any(p in f.entry_ref or p in f.title or p in f.feature_id for p in exc)]
        if only_menu and catalog.menus:
            features = [
                f for f in features
                if catalog.match_menu_node(f.entry_ref, menu_code=str((f.meta or {}).get("menu_code", "")), entry_title=f.title) is not None
            ]

        validator = ManifestValidator(normalizer=normalizer)
        planner = TaskPlanner(
            project_root=proj_root,
            client_root=cli_root,
            graph_store=graph_store,
            normalizer=normalizer,
            budget_profile=profile,
            repo_index=repo_index,
            client_index=client_index,
        )
        routes = graph_store.get_all_routes()
        ignored_pfxs = list(proj_cfg.routing.ignore_unmatched_prefixes)

        anomalies: collections.Counter[str] = collections.Counter()
        matched_routes, all_dicts, all_perms = set(), set(), set()
        active_actions_seen, commented_actions_seen = set(), set()
        zero_calls = matched_be = max_nodes = total_planned_tasks = max_task_routes = 0
        light_features = max_fe_tok = max_be_tok = max_out_tok = 0
        unmatched_tot = param_unmatched = 0
        est_in_base = est_out_base = 0
        unmatched_seg1: Dict[str, set] = collections.defaultdict(set)
        records: List[Dict[str, Any]] = []

        with graph_store.db_session():
            for feat in features:
                acodes: set[str] = set()
                amsgs: Dict[str, str] = {}
                drift_issues = validator.validate_feature(cli_root, feat)
                if drift_issues:
                    anomalies["ANOMALY_MANIFEST_DRIFT"] += 1
                    acodes.add("ANOMALY_MANIFEST_DRIFT")
                    amsgs["ANOMALY_MANIFEST_DRIFT"] = "; ".join(drift_issues[:3])

                all_dicts.update(d for d in feat.dict_codes if d)
                all_perms.update(p for p in feat.effective_permissions() if p)
                for sc in feat.scopes:
                    for act in sc.actions:
                        if act.status == "commented":
                            commented_actions_seen.add((feat.feature_id, act.name, act.file, act.line))
                        elif act.status == "active":
                            active_actions_seen.add((feat.feature_id, act.name, act.position, act.widget_tag))

                plan = planner.plan_feature(feat, include_testcases=include_testcases, hash_mode="stat")
                total_planned_tasks += len(plan.analyze_tasks)
                if plan.is_light_page:
                    light_features += 1

                all_targets = plan.reduce_task.reduce.all_targets if plan.reduce_task.reduce else []
                if not all_targets:
                    zero_calls += 1
                matched_targets = [t for t in all_targets if t.matched]
                if matched_targets:
                    matched_be += 1
                for t in matched_targets:
                    matched_routes.add(t.target_id or t.display_endpoint)
                    meta = graph_store.query_call_tree_meta(t.target_id, target_kind=t.target_kind, lang=t.language)
                    max_nodes = max(max_nodes, len(meta.nodes))
                for t in all_targets:
                    if not t.matched:
                        up = t.path or ""
                        if _matches_ignored_prefix(up, ignored_pfxs):
                            continue
                        unmatched_tot += 1
                        if up.lstrip("/").startswith("{param}"):
                            param_unmatched += 1
                        elif (segs := [seg for seg in up.strip().split("/") if seg]) and segs[0] != "{param}":
                            unmatched_seg1[f"/{segs[0]}/*"].add(feat.primary_file or feat.entry_ref or feat.title)

                for at in plan.analyze_tasks:
                    ap = at.analyze
                    if ap is None:
                        continue
                    max_task_routes = max(max_task_routes, len(ap.targets))
                    max_fe_tok = max(max_fe_tok, ap.est_frontend_tokens)
                    max_be_tok = max(max_be_tok, ap.est_backend_tokens)
                    max_out_tok = max(max_out_tok, ap.est_output_tokens)
                    t_in = profile.fixed_scaffold_tokens + min(ap.est_frontend_tokens, profile.max_frontend_tokens) + min(ap.est_backend_tokens, profile.max_backend_tokens)
                    est_in_base += t_in
                    est_out_base += ap.est_output_tokens
                    est_in_base += min(profile.verifier_batch_tokens, max(800, ap.est_backend_tokens // 3 + 600))
                    est_out_base += 400

                for tct in plan.testcase_tasks:
                    est_in_base += 1_000 if plan.is_light_page else 2_200
                    est_out_base += max(800, min(3_000, tct.est_tokens // 2))

                records.append({
                    "entry_title": feat.title,
                    "route_path": feat.entry_ref,
                    "component_path": feat.primary_file,
                    "anomaly_codes": acodes,
                    "anomaly_messages": amsgs,
                })

        total_base = est_in_base + est_out_base
        total_retry = math.ceil(total_base * (1.0 + _RETRY_OVERHEAD_RATIO))
        ctrl_cnt = sum(1 for f in repo_index.all_files() if _CTRL_RE.search(f.name_lower))
        metrics = AuditMetrics(
            total_entries=len(features),
            registered_routes=len(routes),
            backend_controller_files=ctrl_cnt,
            zero_call_entries=zero_calls,
            matched_be_entries=matched_be,
            matched_unique_routes=len(matched_routes),
            unique_dict_codes=len(all_dicts),
            active_ui_actions=len(active_actions_seen),
            commented_ui_actions=len(commented_actions_seen),
            unique_permissions=len(all_perms),
            max_call_tree_nodes=max_nodes,
            total_planned_tasks=total_planned_tasks,
            max_task_routes=max_task_routes,
            unmatched_calls_total=unmatched_tot,
            param_prefix_unmatched_calls=param_unmatched,
            unmatched_prefix_counts=dict(sorted(((k, len(v)) for k, v in unmatched_seg1.items()), key=lambda kv: (-kv[1], kv[0]))[:20]),
            anomaly_counts=dict(anomalies),
            light_page_features=light_features,
            light_page_ratio=round(light_features / len(features), 4) if features else 0.0,
            max_task_frontend_tokens=max_fe_tok,
            max_task_backend_tokens=max_be_tok,
            max_task_output_tokens=max_out_tok,
            est_input_tokens_baseline=est_in_base,
            est_output_tokens_baseline=est_out_base,
            est_total_tokens_baseline=total_base,
            est_total_tokens_with_retry=total_retry,
        )
        return AuditReport(
            project_root=proj_root,
            client_root=cli_root,
            generated_at=datetime.datetime.now().isoformat(timespec="seconds"),
            dialect_profile_used=cfg_src,
            budget_profile_name=profile.profile_name,
            metrics=metrics,
            clusters=_build_clusters(metrics, records),
        )

    @staticmethod
    def run(
        project_root: str,
        *,
        client_dir: Optional[str] = None,
        include_patterns: Optional[List[str]] = None,
        exclude_patterns: Optional[List[str]] = None,
        only_menu: bool = False,
        dict_file: Optional[str] = None,
        context_file: Optional[str] = None,
        profile_path: Optional[str] = None,
        budget_profile: Optional[ModelBudgetProfile] = None,
    ) -> AuditReport:
        proj_root_v3 = resolve_v3_project_root(project_root)
        proj_cfg_v3, _ = load_project_config(proj_root_v3, explicit_path=profile_path)
        cli_root_v3 = resolve_v3_client_root(
            proj_root_v3,
            client_dir or proj_cfg_v3.project.client_dir,
            manifest_path=proj_cfg_v3.project.manifest_path,
        )
        if has_manifest_v3(cli_root_v3, manifest_path=proj_cfg_v3.project.manifest_path):
            return AuditRunner.run_v3(
                project_root,
                client_dir=client_dir,
                include_patterns=include_patterns,
                exclude_patterns=exclude_patterns,
                only_menu=only_menu,
                dict_file=dict_file,
                context_file=context_file,
                profile_path=profile_path,
                budget_profile=budget_profile,
            )

        cfg = PipelineConfig(
            project_root=project_root, client_dir=client_dir, auto_index=False,
            include_patterns=include_patterns, exclude_patterns=exclude_patterns,
            only_menu=only_menu, dict_file=dict_file, context_file=context_file, profile_path=profile_path,
        )
        builder = ContextBuilder(cfg)
        planner = ExecutionPlanner(builder.progressive_policy)
        entries, routes = builder.scan_entries(), builder.registered_routes
        ignored_pfxs = list(builder.project_config.routing.ignore_unmatched_prefixes)

        anomalies = collections.Counter()
        matched_routes, all_tables, all_dicts, all_perms = set(), set(), set(), set()
        active_actions_seen, commented_actions_seen = set(), set()
        zero_calls = matched_be = with_tables = max_nodes = max_chars = core_tot = core_surv = unmatched_tot = param_unmatched = 0
        total_planned_tasks = max_task_routes = max_task_exec_chars = 0
        unmatched_seg1: Dict[str, set] = collections.defaultdict(set)
        records: List[Dict[str, Any]] = []
        max_single = builder.formatter.max_single_snippet_chars

        with builder.graph_store.db_session():
            for e in entries:
                facts = builder.extract_page_facts(e)
                ui, calls, slices, sigs = facts.ui_rules, facts.network_calls, facts.backend_slices, facts.anomalies
                acodes, amsgs = set(), {}
                for s in sigs:
                    anomalies[s.code] += 1
                    acodes.add(s.code)
                    amsgs[s.code] = s.message
                if not calls:
                    zero_calls += 1
                all_dicts.update(ContextBuilder.collect_dict_codes(ui))
                all_perms.update(p.strip() for p in (ui.permissions or []) if p and p.strip())
                for act in (ui.actions or []):
                    aname = (act.name or "").strip()
                    if not aname:
                        continue
                    if act.status == "commented":
                        commented_actions_seen.add((e.entry_id, aname, act.source_file, act.source_line))
                    elif act.status == "active":
                        active_actions_seen.add((e.entry_id, aname, act.container.strip(), act.widget_tag.strip()))

                mslices = [s for s in slices if s.matched]
                if mslices:
                    matched_be += 1
                etables = set()
                for s in mslices:
                    matched_routes.add(s.route_id or s.route_name)
                    for t in s.table_schemas:
                        if t.table_name:
                            etables.add(t.table_name.lower())
                            all_tables.add(t.table_name.lower())
                if etables:
                    with_tables += 1

                plan = planner.plan(facts, builder.projector)
                total_planned_tasks += len(plan.units)
                for unit in plan.units:
                    u_slices = [facts.route_index[rid] for rid in unit.route_ids if rid in facts.route_index]
                    u_matched = [s for s in u_slices if s.matched]
                    max_task_routes = max(max_task_routes, len(u_slices))
                    max_task_exec_chars = max(max_task_exec_chars, dedup_exec_chars(u_slices, max_single=max_single))
                    for s in u_matched:
                        max_nodes = max(max_nodes, len(s.call_tree))
                    u_budget = builder.projector.estimate_dynamic_backend_budget(u_slices)
                    fmt, _, _, _ = builder.formatter.format_backend_slices_detailed(u_slices, max_slice_chars=u_budget)
                    max_chars = max(max_chars, len(fmt))
                    has_cb, surv_cb = _evaluate_controller_survival(u_matched, fmt)
                    if has_cb:
                        core_tot += 1
                        core_surv += int(surv_cb)

                for s in slices:
                    if not s.matched:
                        up = s.route_path or ""
                        if _matches_ignored_prefix(up, ignored_pfxs):
                            continue
                        unmatched_tot += 1
                        if up.lstrip("/").startswith("{param}"):
                            param_unmatched += 1
                        elif (segs := [seg for seg in up.strip().split("/") if seg]) and segs[0] != "{param}":
                            unmatched_seg1[f"/{segs[0]}/*"].add(e.component_path or e.route_path or e.entry_title)

                records.append({
                    "entry_title": e.entry_title, "route_path": e.route_path, "component_path": e.component_path,
                    "anomaly_codes": acodes, "anomaly_messages": amsgs,
                })

        ctrl_cnt = sum(1 for f in builder.repo_index.all_files() if _CTRL_RE.search(f.name_lower))
        metrics = AuditMetrics(
            total_entries=len(entries), registered_routes=len(routes), backend_controller_files=ctrl_cnt,
            zero_call_entries=zero_calls, matched_be_entries=matched_be, matched_unique_routes=len(matched_routes),
            entries_with_tables=with_tables, total_unique_tables=len(all_tables), unique_dict_codes=len(all_dicts),
            active_ui_actions=len(active_actions_seen), commented_ui_actions=len(commented_actions_seen),
            unique_permissions=len(all_perms),
            max_call_tree_nodes=max_nodes, max_prompt_slice_chars=max_chars,
            total_planned_tasks=total_planned_tasks, max_task_routes=max_task_routes, max_task_exec_chars=max_task_exec_chars,
            controller_survival_rate=round(core_surv / core_tot, 4) if core_tot > 0 else 1.0,
            unmatched_calls_total=unmatched_tot, param_prefix_unmatched_calls=param_unmatched,
            unmatched_prefix_counts=dict(sorted(((k, len(v)) for k, v in unmatched_seg1.items()), key=lambda kv: (-kv[1], kv[0]))[:20]),
            anomaly_counts=dict(anomalies),
        )
        return AuditReport(
            project_root=builder.project_root, client_root=builder.client_root,
            generated_at=datetime.datetime.now().isoformat(timespec="seconds"),
            dialect_profile_used=builder.profile_source_path, metrics=metrics,
            clusters=_build_clusters(metrics, records),
        )

    @staticmethod
    def save_report(report: AuditReport, output_path: str) -> str:
        return atomic_write_json(output_path, report.model_dump())

    @staticmethod
    def load_report(path: str) -> AuditReport:
        with open(path, "r", encoding="utf-8") as f:
            return AuditReport.model_validate_json(f.read())

    @staticmethod
    def format_console_summary(report: AuditReport, diff: Optional[AuditDiffReport] = None) -> str:
        m = report.metrics
        lines = [
            "\n==================== Code2Req 全仓离线体检报告 ====================",
            f"工程目录: {report.project_root} | 前端: {report.client_root} | 配置: {report.dialect_profile_used or '(默认)'} | 预算档位: {report.budget_profile_name}",
            f"功能数: {m.total_entries} | 注册路由: {m.registered_routes} | 字典: {m.unique_dict_codes} | 零接口: {m.zero_call_entries}",
            f"后端命中: {m.matched_be_entries}/{m.total_entries} ({m.matched_unique_routes} 路由) | 规划任务: {m.total_planned_tasks} (单任务<= {m.max_task_routes} 路由) | 抽表: {m.entries_with_tables} 页 ({m.total_unique_tables} 表) | 留存率: {m.controller_survival_rate:.0%}",
        ]
        if m.est_total_tokens_baseline > 0:
            lines.append(
                f"规划拓扑: 轻页 K=1 占比 {m.light_page_features}/{m.total_entries} ({m.light_page_ratio:.0%}) | "
                f"单任务峰值 T_fe={m.max_task_frontend_tokens:,} / T_be={m.max_task_backend_tokens:,} / T_out={m.max_task_output_tokens:,}"
            )
            lines.append(
                f"预计 Token 消耗: 基线 {m.est_total_tokens_baseline:,} (Input {m.est_input_tokens_baseline:,} + Output {m.est_output_tokens_baseline:,}) "
                f"~ 含 15% 重试上限 {m.est_total_tokens_with_retry:,}"
            )
        if report.clusters:
            lines.append(f"根因聚类 Top-{min(5, len(report.clusters))}:")
            for idx, cl in enumerate(report.clusters[:5], 1):
                lines.append(f"  {idx}. [{cl.severity}] {cl.cluster_id} (影响={cl.affected_entries}): {cl.summary}")
        if diff is not None:
            lines.append(f"基线对比: {diff.summary}")
            lines.extend(f"  + {imp}" for imp in diff.improvements)
            lines.extend(f"  - [REGRESSION] {reg.reason}" for reg in diff.regressions)
        lines.append("===================================================================\n")
        return "\n".join(lines)


def _materialize_fixture_db(fixture_dir: str) -> None:
    graph_json = os.path.join(fixture_dir, "fixture_graph.json")
    if not os.path.isfile(graph_json):
        return
    with open(graph_json, "r", encoding="utf-8") as f:
        spec = json.load(f)
    cg_dir = os.path.join(fixture_dir, ".codegraph")
    os.makedirs(cg_dir, exist_ok=True)
    conn = sqlite3.connect(os.path.join(cg_dir, "codegraph.db"))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [(n["id"], n["kind"], n["name"], n.get("qualified_name", n["name"]), n["file_path"], n.get("language", "java"), n.get("start_line", 1), n.get("end_line", 20)) for n in spec.get("nodes", [])],
    )
    conn.executemany(
        "INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)",
        [(e["source"], e["target"], e["kind"], json.dumps(e["metadata"]) if isinstance(e.get("metadata"), dict) else e.get("metadata")) for e in spec.get("edges", [])],
    )
    conn.commit()
    conn.close()


def run_golden_suite(golden_root: str) -> Tuple[bool, Dict[str, Dict[str, Any]]]:
    if not os.path.isdir(golden_root):
        return False, {"_error": {"passed": False, "summary": f"黄金基准目录不存在: {golden_root}"}}
    all_passed, details = True, {}
    for name in sorted(os.listdir(golden_root)):
        fsrc = os.path.join(golden_root, name)
        epath = os.path.join(fsrc, "expected_baseline.json")
        if not os.path.isdir(fsrc) or not os.path.isfile(epath):
            continue
        with open(epath, "r", encoding="utf-8") as f:
            exp = json.load(f)
        with tempfile.TemporaryDirectory() as tmp:
            cdir = os.path.join(tmp, name)
            shutil.copytree(fsrc, cdir)
            _materialize_fixture_db(cdir)
            report = AuditRunner.run(project_root=cdir)
        diff = compare_audit_reports(
            AuditReport(project_root=name, client_root=name, generated_at="expected", metrics=AuditMetrics(**exp.get("min_metrics", {}))),
            report,
            max_call_tree_nodes=int(exp.get("max_call_tree_nodes", 60)),
            max_prompt_slice_chars=int(exp.get("max_prompt_slice_chars", 36000)),
            min_controller_survival=float(exp.get("min_controller_survival", 0.90)),
            max_metrics=exp.get("max_metrics"),
        )
        all_passed = all_passed and diff.passed
        details[name] = {
            "passed": diff.passed, "summary": diff.summary,
            "metrics": report.metrics.model_dump(),
            "regressions": [r.model_dump() for r in diff.regressions],
            "improvements": diff.improvements,
        }
    return all_passed, details
