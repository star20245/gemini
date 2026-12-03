import collections
import datetime
import json
import os
import shutil
import sqlite3
import tempfile
from typing import Any, Dict, List, Optional, Tuple

from ..utils import atomic_write_json
from .clustering import build_clusters, compare_audit_reports
from .models import AuditDiffReport, AuditMetrics, AuditReport, AuditRunOptions
from .probes import analyze_post_generation_telemetry, count_backend_controller_files, evaluate_controller_survival, scan_xml_mapper_stats


def _matches_ignored_prefix(path: str, prefixes: List[str]) -> bool:
    norm = "/" + (path or "").strip().lstrip("/").lower()
    if norm == "/":
        return False
    for raw in (prefixes or []):
        if pb := ("/" + raw.strip().strip("/").lower()).rstrip("/"):
            if pb != "/" and (norm == pb or norm.startswith(pb + "/")):
                return True
    return False


class AuditRunner:
    @staticmethod
    def run(
        project_root: str, client_dir: Optional[str] = None, framework: Optional[str] = None,
        include_standalone: bool = False, include_patterns: Optional[List[str]] = None,
        exclude_patterns: Optional[List[str]] = None, only_menu: bool = False,
        dict_file: Optional[str] = None, context_file: Optional[str] = None,
        assets_json_path: Optional[str] = None, profile_path: Optional[str] = None,
    ) -> AuditReport:
        from ..analyzer import ProjectAnalyzer

        analyzer = ProjectAnalyzer(
            project_root=project_root, client_dir=client_dir, framework=framework, auto_index=False,
            include_standalone=include_standalone, dict_file=dict_file, context_file=context_file,
            include_patterns=include_patterns, exclude_patterns=exclude_patterns, only_menu=only_menu, profile_path=profile_path,
        )
        entries, routes = analyzer.scan_entries(), analyzer.registered_routes
        ignored_pfxs = list(analyzer.dialect_profile.routing.ignore_unmatched_prefixes or [])
        anomalies, matched_routes, all_tables, all_dicts = collections.Counter(), set(), set(), set()
        zero_calls = matched_be = with_tables = max_nodes = max_chars = core_tot = core_surv = unmatched_tot = param_unmatched = 0
        unmatched_seg1: Dict[str, set] = collections.defaultdict(set)
        records: List[Dict[str, Any]] = []

        with analyzer.slicer.db_session():
            for e in entries:
                ui, calls, slices, sigs, _ = analyzer.extract_and_slice(e)
                acodes, amsgs = set(), {}
                for s in sigs:
                    anomalies[s.code] += 1
                    acodes.add(s.code)
                    amsgs[s.code] = s.message
                if not calls:
                    zero_calls += 1
                all_dicts.update(f.dict_code for f in ui.fields if f.dict_code)
                all_dicts.update(dc for dc in (getattr(ui, "referenced_dict_codes", None) or ()) if dc)

                mslices = [s for s in slices if s.matched]
                if mslices:
                    matched_be += 1
                etables, emax, ctrls = set(), 0, []
                for s in mslices:
                    matched_routes.add(s.route_id or s.route_name)
                    emax = max(emax, len(s.call_tree))
                    max_nodes = max(max_nodes, len(s.call_tree))
                    if s.controller_file and s.controller_file not in ctrls:
                        ctrls.append(s.controller_file)
                    for t in s.table_schemas:
                        tn = t.table_name if hasattr(t, "table_name") else (t.get("table_name", str(t)) if isinstance(t, dict) else str(t))
                        if tn:
                            etables.add(tn.lower())
                            all_tables.add(tn.lower())
                if etables:
                    with_tables += 1

                fmt = analyzer.format_backend_slices(slices)
                max_chars = max(max_chars, len(fmt))
                has_cb, surv_cb = evaluate_controller_survival(mslices, fmt)
                if has_cb:
                    core_tot += 1
                    core_surv += int(surv_cb)

                ulist, ign_cnt = [], 0
                for s in slices:
                    if not s.matched:
                        up = s.route_path or ""
                        if _matches_ignored_prefix(up, ignored_pfxs):
                            ign_cnt += 1
                            continue
                        unmatched_tot += 1
                        if up.lstrip("/").startswith("{param}"):
                            param_unmatched += 1
                        elif (segs := [seg for seg in up.strip().split("/") if seg]) and segs[0] != "{param}":
                            unmatched_seg1[f"/{segs[0]}/*"].add(e.component_path or e.route_path or e.entry_title)
                        ulist.append({"method": s.route_method, "path": up})

                records.append({
                    "entry_title": e.entry_title, "route_path": e.route_path, "component_path": e.component_path,
                    "calls_count": len(calls), "matched_routes_count": len(mslices), "tables_count": len(etables),
                    "max_tree_nodes": emax, "prompt_slice_chars": len(fmt), "has_core_be": has_cb,
                    "core_be_survived": surv_cb, "controller_files": ctrls, "unmatched_calls": ulist,
                    "all_calls_ignored": bool(calls) and not mslices and not ulist and ign_cnt > 0,
                    "anomaly_codes": acodes, "anomaly_messages": amsgs,
                })

        ridx = getattr(analyzer, "repo_index", None)
        ctrl_cnt = count_backend_controller_files(analyzer.project_root, repo_index=ridx)
        xml_stats = scan_xml_mapper_stats(analyzer.project_root, repo_index=ridx)
        telemetry = analyze_post_generation_telemetry(assets_json_path) if assets_json_path else {}
        metrics = AuditMetrics(
            total_entries=len(entries), registered_routes=len(routes), backend_controller_files=ctrl_cnt,
            zero_call_entries=zero_calls, matched_be_entries=matched_be, matched_unique_routes=len(matched_routes),
            entries_with_tables=with_tables, total_unique_tables=len(all_tables), unique_dict_codes=len(all_dicts),
            max_call_tree_nodes=max_nodes, max_prompt_slice_chars=max_chars,
            controller_survival_rate=round(core_surv / core_tot, 4) if core_tot > 0 else 1.0,
            unmatched_calls_total=unmatched_tot, param_prefix_unmatched_calls=param_unmatched,
            unmatched_prefix_counts=dict(sorted(((k, len(v)) for k, v in unmatched_seg1.items()), key=lambda kv: (-kv[1], kv[0]))[:20]),
            anomaly_counts=dict(anomalies),
        )
        return AuditReport(
            project_root=analyzer.project_root, client_root=analyzer.client_root,
            generated_at=datetime.datetime.now().isoformat(timespec="seconds"),
            dialect_profile_used=analyzer.profile_source_path,
            run_options=AuditRunOptions(
                client_dir=client_dir, framework=framework, include_standalone=include_standalone,
                include_patterns=list(include_patterns or []), exclude_patterns=list(exclude_patterns or []),
                only_menu=only_menu, dict_file=dict_file, context_file=context_file,
                profile_path=profile_path or analyzer.profile_source_path,
            ),
            metrics=metrics, clusters=build_clusters(metrics, records, xml_stats=xml_stats, telemetry=telemetry),
            telemetry_hotspots=telemetry.get("hotspots") or [],
            generation_telemetry={k: v for k, v in telemetry.items() if k != "hotspots"},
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
            f"工程目录: {report.project_root} | 前端: {report.client_root} | 方言: {report.dialect_profile_used or '(默认)'}",
            f"入口: {m.total_entries} | 注册路由: {m.registered_routes} | 字典: {m.unique_dict_codes} | 零接口: {m.zero_call_entries}",
            f"后端命中: {m.matched_be_entries}/{m.total_entries} ({m.matched_unique_routes} 路由) | 抽表: {m.entries_with_tables} 页 ({m.total_unique_tables} 表) | 留存率: {m.controller_survival_rate:.0%}",
        ]
        if report.clusters:
            lines.append(f"根因聚类 Top-{min(5, len(report.clusters))}:")
            for idx, cl in enumerate(report.clusters[:5], 1):
                lines.append(f"  {idx}. [{cl.severity}] {cl.cluster_id} (影响={cl.affected_entries}): {cl.summary}")
        if diff is not None:
            lines.append(f"基线回归对比: {diff.summary}")
            lines.extend(f"  + {imp}" for imp in diff.improvements)
            lines.extend(f"  - [REGRESSION] {reg.reason}" for reg in diff.regressions)
        lines.append("===================================================================\n")
        return "\n".join(lines)


def _materialize_fixture_db(fixture_copy_dir: str) -> None:
    graph_json = os.path.join(fixture_copy_dir, "fixture_graph.json")
    if not os.path.isfile(graph_json):
        return
    with open(graph_json, "r", encoding="utf-8") as f:
        spec = json.load(f)
    cg_dir = os.path.join(fixture_copy_dir, ".codegraph")
    os.makedirs(cg_dir, exist_ok=True)
    conn = sqlite3.connect(os.path.join(cg_dir, "codegraph.db"))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT)")
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [(n["id"], n["kind"], n["name"], n.get("qualified_name", n["name"]), n["file_path"], n.get("language", "java"), n.get("start_line", 1), n.get("end_line", 20)) for n in spec.get("nodes", [])],
    )
    conn.executemany("INSERT INTO edges (source, target, kind) VALUES (?, ?, ?)", [(e["source"], e["target"], e["kind"]) for e in spec.get("edges", [])])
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
            report = AuditRunner.run(project_root=cdir, include_standalone=bool(exp.get("include_standalone", False)))
        diff = compare_audit_reports(
            AuditReport(project_root=name, client_root=name, generated_at="expected", metrics=AuditMetrics(**exp.get("min_metrics", {}))),
            report,
            max_call_tree_nodes=int(exp.get("max_call_tree_nodes", 60)),
            max_prompt_slice_chars=int(exp.get("max_prompt_slice_chars", 36000)),
            min_controller_survival=float(exp.get("min_controller_survival", 0.90)),
            max_metrics=exp.get("max_metrics"),
        )
        all_passed = all_passed and diff.passed
        details[name] = {"passed": diff.passed, "summary": diff.summary, "metrics": report.metrics.model_dump(), "regressions": [r.model_dump() for r in diff.regressions], "improvements": diff.improvements}
    return all_passed, details
