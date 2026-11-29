import collections
import datetime
import json
import os
import shutil
import sqlite3
import tempfile
import threading
from typing import Any, Dict, List, Optional, Tuple

from .clustering import build_clusters, compare_audit_reports
from .models import AuditDiffReport, AuditMetrics, AuditReport, AuditRunOptions
from .probes import (
    analyze_post_generation_telemetry,
    count_backend_controller_files,
    evaluate_controller_survival,
    has_form_hint_in_component,
    scan_xml_mapper_stats,
)


def _matches_ignored_prefix(path: str, prefixes: List[str]) -> bool:
    """判定未匹配接口路径是否属于 `.casebuilder.yml` 声明豁免的外部平台/底座前缀"""
    norm_path = "/" + (path or "").strip().lstrip("/").lower()
    if norm_path == "/":
        return False
    for raw in (prefixes or []):
        p = (raw or "").strip().lower()
        if not p:
            continue
        if not p.startswith("/"):
            p = "/" + p
        p_base = p.rstrip("/")
        if not p_base:
            continue
        if norm_path == p_base or norm_path.startswith(p_base + "/"):
            return True
    return False


class AuditRunner:
    """
    纯离线全仓体检执行器（零 LLM 调用，绝不触发耗时 codegraph init）。
    负责采集仓库级指标、评估 INV-01..INV-06、根因聚类与基线回归对比。
    """

    @staticmethod
    def run(
        project_root: str,
        client_dir: Optional[str] = None,
        framework: Optional[str] = None,
        include_standalone: bool = False,
        include_patterns: Optional[List[str]] = None,
        exclude_patterns: Optional[List[str]] = None,
        only_menu: bool = False,
        dict_file: Optional[str] = None,
        context_file: Optional[str] = None,
        assets_json_path: Optional[str] = None,
        profile_path: Optional[str] = None,
    ) -> AuditReport:
        from ..orchestrator import PipelineOrchestrator

        with tempfile.TemporaryDirectory() as tmp_out:
            orch_kwargs: Dict[str, Any] = dict(
                project_root=project_root,
                model_provider=None,
                client_dir=client_dir,
                framework=framework,
                output_dir=tmp_out,
                auto_index=False,
                include_standalone=include_standalone,
                dict_file=dict_file,
                context_file=context_file,
                include_patterns=include_patterns,
                exclude_patterns=exclude_patterns,
                only_menu=only_menu,
                use_memory=False,
            )
            # 预留 Phase B profile_path 透传兼容
            import inspect
            if profile_path and "profile_path" in inspect.signature(PipelineOrchestrator.__init__).parameters:
                orch_kwargs["profile_path"] = profile_path

            orch = PipelineOrchestrator(**orch_kwargs)
            entries = orch.scan_entries()
            routes = orch.registered_routes
            dialect_used = getattr(orch, "profile_source_path", None)
            ignored_prefixes = list(
                getattr(getattr(orch.dialect_profile, "routing", None), "ignore_unmatched_prefixes", None) or []
            )

            anomalies = collections.Counter()
            total_fields = 0
            zero_fields = 0
            zero_field_with_hint = 0
            zero_calls = 0
            matched_be_entries = 0
            entries_with_tables = 0
            matched_route_ids = set()
            all_unique_tables = set()
            all_dict_codes = set()
            max_tree_nodes = 0
            max_prompt_chars = 0
            core_be_total = 0
            core_be_survived = 0
            unmatched_calls_total = 0
            param_prefix_unmatched = 0
            unmatched_seg1_entries: Dict[str, set] = collections.defaultdict(set)

            entry_records: List[Dict[str, Any]] = []

            for e in entries:
                ui, calls, slices, sigs = orch._extract_and_slice(e)
                anomaly_codes = set()
                anomaly_msgs: Dict[str, str] = {}
                for s in sigs:
                    anomalies[s.code] += 1
                    anomaly_codes.add(s.code)
                    anomaly_msgs[s.code] = s.message

                fields_cnt = len(ui.fields)
                total_fields += fields_cnt
                has_hint = False
                if fields_cnt == 0:
                    zero_fields += 1
                    has_hint = has_form_hint_in_component(orch.client_root, e.component_path)
                    if has_hint:
                        zero_field_with_hint += 1
                if not calls:
                    zero_calls += 1

                for f in ui.fields:
                    if f.dict_code:
                        all_dict_codes.add(f.dict_code)
                for dc in (getattr(ui, "referenced_dict_codes", None) or []):
                    if dc:
                        all_dict_codes.add(dc)

                matched_slices = [s for s in slices if s.matched]
                if matched_slices:
                    matched_be_entries += 1

                entry_tables = set()
                entry_max_tree = 0
                controller_files: List[str] = []
                for s in matched_slices:
                    matched_route_ids.add(s.route_id or s.route_name)
                    tlen = len(s.call_tree)
                    entry_max_tree = max(entry_max_tree, tlen)
                    max_tree_nodes = max(max_tree_nodes, tlen)
                    if s.controller_file and s.controller_file not in controller_files:
                        controller_files.append(s.controller_file)
                    for t in s.table_schemas:
                        tname = (
                            t.table_name
                            if hasattr(t, "table_name")
                            else (t.get("table_name", str(t)) if isinstance(t, dict) else str(t))
                        )
                        if tname:
                            entry_tables.add(tname.lower())
                            all_unique_tables.add(tname.lower())

                if entry_tables:
                    entries_with_tables += 1

                formatted_prompt = orch._format_backend_slices(slices)
                prompt_chars = len(formatted_prompt)
                max_prompt_chars = max(max_prompt_chars, prompt_chars)

                has_core_be, survived_be = evaluate_controller_survival(matched_slices, formatted_prompt)
                if has_core_be:
                    core_be_total += 1
                    if survived_be:
                        core_be_survived += 1

                unmatched_list = []
                ignored_unmatched_cnt = 0
                for s in slices:
                    if not s.matched:
                        upath = s.route_path or ""
                        if _matches_ignored_prefix(upath, ignored_prefixes):
                            ignored_unmatched_cnt += 1
                            continue
                        unmatched_calls_total += 1
                        if upath.lstrip("/").startswith("{param}"):
                            param_prefix_unmatched += 1
                        else:
                            segs = [seg for seg in upath.strip().split("/") if seg]
                            if segs and segs[0] != "{param}":
                                unmatched_seg1_entries[f"/{segs[0]}/*"].add(e.component_path or e.route_path or e.entry_title)
                        unmatched_list.append({"method": s.route_method, "path": upath})

                entry_records.append({
                    "entry_title": e.entry_title,
                    "route_path": e.route_path,
                    "component_path": e.component_path,
                    "fields_count": fields_cnt,
                    "has_form_hint": has_hint,
                    "calls_count": len(calls),
                    "matched_routes_count": len(matched_slices),
                    "tables_count": len(entry_tables),
                    "max_tree_nodes": entry_max_tree,
                    "prompt_slice_chars": prompt_chars,
                    "has_core_be": has_core_be,
                    "core_be_survived": survived_be,
                    "controller_files": controller_files,
                    "unmatched_calls": unmatched_list,
                    "all_calls_ignored": (
                        len(calls) > 0
                        and len(matched_slices) == 0
                        and len(unmatched_list) == 0
                        and ignored_unmatched_cnt > 0
                    ),
                    "anomaly_codes": anomaly_codes,
                    "anomaly_messages": anomaly_msgs,
                })

            survival_rate = round(core_be_survived / core_be_total, 4) if core_be_total > 0 else 1.0
            ctrl_files_cnt = count_backend_controller_files(orch.project_root)
            xml_stats = scan_xml_mapper_stats(orch.project_root)
            telemetry = analyze_post_generation_telemetry(assets_json_path) if assets_json_path else {}

            top_unmatched_prefixes = dict(
                sorted(
                    ((pfx, len(pset)) for pfx, pset in unmatched_seg1_entries.items()),
                    key=lambda kv: (-kv[1], kv[0]),
                )[:20]
            )
            metrics = AuditMetrics(
                total_entries=len(entries),
                registered_routes=len(routes),
                backend_controller_files=ctrl_files_cnt,
                total_fields=total_fields,
                zero_field_entries=zero_fields,
                zero_field_with_hint_entries=zero_field_with_hint,
                zero_call_entries=zero_calls,
                matched_be_entries=matched_be_entries,
                matched_unique_routes=len(matched_route_ids),
                entries_with_tables=entries_with_tables,
                total_unique_tables=len(all_unique_tables),
                unique_dict_codes=len(all_dict_codes),
                max_call_tree_nodes=max_tree_nodes,
                max_prompt_slice_chars=max_prompt_chars,
                controller_survival_rate=survival_rate,
                unmatched_calls_total=unmatched_calls_total,
                param_prefix_unmatched_calls=param_prefix_unmatched,
                unmatched_prefix_counts=top_unmatched_prefixes,
                anomaly_counts=dict(anomalies),
            )

            clusters = build_clusters(metrics, entry_records, xml_stats=xml_stats, telemetry=telemetry)
            return AuditReport(
                project_root=orch.project_root,
                client_root=orch.client_root,
                generated_at=datetime.datetime.now().isoformat(timespec="seconds"),
                dialect_profile_used=dialect_used,
                run_options=AuditRunOptions(
                    client_dir=client_dir,
                    framework=framework,
                    include_standalone=include_standalone,
                    include_patterns=list(include_patterns or []),
                    exclude_patterns=list(exclude_patterns or []),
                    only_menu=only_menu,
                    dict_file=dict_file,
                    context_file=context_file,
                    profile_path=profile_path or dialect_used,
                ),
                metrics=metrics,
                clusters=clusters,
                telemetry_hotspots=telemetry.get("hotspots") or [],
            )

    @staticmethod
    def save_report(report: AuditReport, output_path: str) -> str:
        parent = os.path.dirname(os.path.abspath(output_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{output_path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(report.model_dump_json(indent=2))
        os.replace(tmp_path, output_path)
        return output_path

    @staticmethod
    def load_report(path: str) -> AuditReport:
        with open(path, "r", encoding="utf-8") as f:
            return AuditReport.model_validate_json(f.read())

    @staticmethod
    def format_console_summary(report: AuditReport, diff: Optional[AuditDiffReport] = None) -> str:
        m = report.metrics
        lines = [
            f"\n==================== Code2Req 全仓离线体检报告 ====================",
            f"工程目录: {report.project_root}",
            f"前端目录: {report.client_root}",
            f"方言配置: {report.dialect_profile_used or '(默认配置)'}",
            f"-------------------------------------------------------------------",
            f"入口总数: {m.total_entries} | 注册路由: {m.registered_routes} | 后端 Controller 文件: {m.backend_controller_files}",
            f"前端字段: {m.total_fields} (零字段: {m.zero_field_entries}, 含线索零字段: {m.zero_field_with_hint_entries}) | 去重字典: {m.unique_dict_codes}",
            f"后端命中: {m.matched_be_entries}/{m.total_entries} 页 ({m.matched_unique_routes} 去重路由) | 抽表: {m.entries_with_tables} 页 ({m.total_unique_tables} 去重表)",
            f"预算健康: 最大调用树 {m.max_call_tree_nodes} 节点 | 最大 Prompt 切片 {m.max_prompt_slice_chars} 字符 | 核心代码留存率 {m.controller_survival_rate:.0%}",
            f"异常分布: {m.anomaly_counts or '无'}",
        ]
        if report.clusters:
            lines.append("-------------------------------------------------------------------")
            lines.append(f"根因聚类 Top-{min(5, len(report.clusters))} (按影响面排序):")
            for idx, cl in enumerate(report.clusters[:5], 1):
                lines.append(
                    f"  {idx}. [{cl.severity}] {cl.cluster_id} (影响={cl.affected_entries}, 建议={cl.recommended_layer}): {cl.summary}"
                )
        else:
            lines.append("-------------------------------------------------------------------")
            lines.append("✓ 未检测到仓库级不变量异常。")

        if diff is not None:
            lines.append("-------------------------------------------------------------------")
            lines.append(f"基线回归对比: {diff.summary}")
            for imp in diff.improvements:
                lines.append(f"  + {imp}")
            for reg in diff.regressions:
                lines.append(f"  - [REGRESSION] {reg.reason}")
        lines.append("===================================================================\n")
        return "\n".join(lines)


def _materialize_fixture_db(fixture_copy_dir: str) -> None:
    """将纯文本 fixture_graph.json 物化为 .codegraph/codegraph.db，避免仓库提交二进制 SQLite 文件"""
    graph_json = os.path.join(fixture_copy_dir, "fixture_graph.json")
    if not os.path.isfile(graph_json):
        return
    with open(graph_json, "r", encoding="utf-8") as f:
        spec = json.load(f)

    cg_dir = os.path.join(fixture_copy_dir, ".codegraph")
    os.makedirs(cg_dir, exist_ok=True)
    db_path = os.path.join(cg_dir, "codegraph.db")
    conn = sqlite3.connect(db_path)
    c = conn.cursor()
    c.execute(
        "CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, "
        "file_path TEXT, language TEXT, start_line INT, end_line INT)"
    )
    c.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT)")
    for n in spec.get("nodes", []):
        c.execute(
            "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                n["id"], n["kind"], n["name"], n.get("qualified_name", n["name"]),
                n["file_path"], n.get("language", "java"), n.get("start_line", 1), n.get("end_line", 20),
            ),
        )
    for e in spec.get("edges", []):
        c.execute(
            "INSERT INTO edges (source, target, kind) VALUES (?, ?, ?)",
            (e["source"], e["target"], e["kind"]),
        )
    conn.commit()
    conn.close()


def run_golden_suite(golden_root: str) -> Tuple[bool, Dict[str, Dict[str, Any]]]:
    """
    在脱敏黄金基准集上批量执行 audit 并校验零退化下限（expected_baseline.json）。
    返回 (all_passed, details_by_fixture)。
    """
    if not os.path.isdir(golden_root):
        return False, {"_error": {"passed": False, "summary": f"黄金基准目录不存在: {golden_root}"}}

    all_passed = True
    details: Dict[str, Dict[str, Any]] = {}

    for name in sorted(os.listdir(golden_root)):
        fixture_src = os.path.join(golden_root, name)
        expected_path = os.path.join(fixture_src, "expected_baseline.json")
        if not os.path.isdir(fixture_src) or not os.path.isfile(expected_path):
            continue

        with open(expected_path, "r", encoding="utf-8") as f:
            expected_raw = json.load(f)

        with tempfile.TemporaryDirectory() as work_tmp:
            copy_dir = os.path.join(work_tmp, name)
            shutil.copytree(fixture_src, copy_dir)
            _materialize_fixture_db(copy_dir)

            report = AuditRunner.run(
                project_root=copy_dir,
                include_standalone=bool(expected_raw.get("include_standalone", False)),
            )

        baseline_report = AuditReport(
            project_root=name,
            client_root=name,
            generated_at="expected",
            metrics=AuditMetrics(**expected_raw.get("min_metrics", {})),
            clusters=[],
        )
        diff = compare_audit_reports(
            baseline=baseline_report,
            current=report,
            max_call_tree_nodes=int(expected_raw.get("max_call_tree_nodes", 60)),
            max_prompt_slice_chars=int(expected_raw.get("max_prompt_slice_chars", 36000)),
            min_controller_survival=float(expected_raw.get("min_controller_survival", 0.90)),
            max_metrics=expected_raw.get("max_metrics"),
        )
        if not diff.passed:
            all_passed = False
        details[name] = {
            "passed": diff.passed,
            "summary": diff.summary,
            "metrics": report.metrics.model_dump(),
            "regressions": [r.model_dump() for r in diff.regressions],
            "improvements": diff.improvements,
        }

    return all_passed, details
