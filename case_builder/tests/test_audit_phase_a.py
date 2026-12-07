import json
import os
import tempfile
import unittest

from case_builder.audit import (
    AuditMetrics,
    AuditReport,
    AuditRunner,
    build_clusters,
    compare_audit_reports,
    run_golden_suite,
)
from case_builder.audit.probes import analyze_post_generation_telemetry
from case_builder.cli import build_parser, main as cli_main


class TestPhaseAAuditAndGoldenFixtures(unittest.TestCase):
    def test_golden_benchmark_suite_passes_all_three_fixtures(self):
        golden_dir = os.path.join(os.path.dirname(__file__), "golden_fixtures")
        passed, details = run_golden_suite(golden_dir)
        self.assertTrue(passed, f"Golden suite failed: {json.dumps(details, ensure_ascii=False, indent=2)}")
        self.assertEqual(
            set(details.keys()),
            {"fixture_kb_dialect", "fixture_legacy_extend", "fixture_precision_guard", "fixture_vue3_modern"},
        )
        self.assertEqual(details["fixture_precision_guard"]["metrics"]["unique_dict_codes"], 0)

    def test_probes_inv01_to_inv06_and_root_cause_clustering(self):
        metrics = AuditMetrics(
            total_entries=10,
            registered_routes=1,
            backend_controller_files=8,
            zero_call_entries=1,
            matched_be_entries=4,
            matched_unique_routes=4,
            entries_with_tables=0,
            total_unique_tables=0,
            max_call_tree_nodes=85,
            max_prompt_slice_chars=42000,
            controller_survival_rate=0.5,
            unmatched_calls_total=10,
            param_prefix_unmatched_calls=4,
            anomaly_counts={"ANOMALY_SHELL_COMPONENT": 3},
        )
        entry_records = [
            {
                "entry_title": "页面A",
                "route_path": "/a",
                "component_path": "src/views/a.vue",
                "calls_count": 2,
                "matched_routes_count": 1,
                "tables_count": 0,
                "max_tree_nodes": 85,
                "prompt_slice_chars": 42000,
                "has_core_be": True,
                "core_be_survived": False,
                "controller_files": ["AController.java"],
                "unmatched_calls": [{"method": "POST", "path": "{param}/detail"}],
                "anomaly_codes": {"ANOMALY_SHELL_COMPONENT"},
                "anomaly_messages": {"ANOMALY_SHELL_COMPONENT": "薄壳未穿透"},
            }
        ]
        telemetry = {
            "total_assets": 5,
            "critic_failed_count": 2,
            "critic_rejection_rate": 0.4,
            "hotspots": [{"file": "src/utils/dict.js", "queried_entries": 4}],
        }
        clusters = build_clusters(
            metrics,
            entry_records,
            telemetry=telemetry,
        )
        cids = {c.cluster_id for c in clusters}
        self.assertIn("INV02_STALE_OR_MISSING_INDEX", cids)
        self.assertIn("INV01_PARAM_PREFIX_URL", cids)
        self.assertNotIn("INV03_ZERO_TABLE_CONVERSION", cids)
        self.assertIn("INV04_FANOUT_OR_BUDGET_OVERFLOW", cids)
        self.assertIn("INV04_CONTROLLER_STARVATION", cids)
        starv = next(c for c in clusters if c.cluster_id == "INV04_CONTROLLER_STARVATION")
        self.assertEqual(starv.recommended_layer, "MANUAL")
        self.assertIn("INV05_ANOMALY_SHELL_COMPONENT", cids)
        self.assertIn("INV06_TELEMETRY_HOTSPOT_FILES", cids)
        self.assertIn("INV06_HIGH_CRITIC_REJECTION", cids)
        # 确认无栈特化目标残留
        for cl in clusters:
            self.assertNotIn("vue_adapter", cl.suggested_targets)
        # 确认按 impact_score 降序排列
        scores = [c.impact_score for c in clusters]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_cross_stack_zero_tables_does_not_trigger_inv03(self):
        metrics = AuditMetrics(
            total_entries=10,
            registered_routes=35,
            backend_controller_files=0,
            zero_call_entries=0,
            matched_be_entries=10,
            matched_unique_routes=157,
            entries_with_tables=0,
            total_unique_tables=0,
            controller_survival_rate=1.0,
        )
        clusters = build_clusters(metrics, [])
        self.assertEqual(clusters, [])

    def test_compare_audit_reports_detects_regressions_and_improvements(self):
        base = AuditReport(
            project_root="demo",
            client_root="demo",
            generated_at="2026-01-01",
            metrics=AuditMetrics(
                total_entries=5,
                matched_be_entries=4,
                matched_unique_routes=6,
                entries_with_tables=4,
                total_unique_tables=5,
                unique_dict_codes=3,
                controller_survival_rate=1.0,
            ),
        )
        better = base.model_copy(deep=True)
        better.metrics.matched_be_entries = 5
        better.metrics.total_unique_tables = 7
        diff_ok = compare_audit_reports(base, better)
        self.assertTrue(diff_ok.passed)
        self.assertGreaterEqual(len(diff_ok.improvements), 2)

        worse = base.model_copy(deep=True)
        worse.metrics.entries_with_tables = 2
        worse.metrics.controller_survival_rate = 0.75
        worse.metrics.anomaly_counts = {"ANOMALY_ZERO_API": 1}
        diff_bad = compare_audit_reports(base, worse)
        self.assertFalse(diff_bad.passed)
        reg_metrics = {r.metric for r in diff_bad.regressions}
        self.assertIn("entries_with_tables", reg_metrics)
        self.assertIn("controller_survival_rate", reg_metrics)
        self.assertIn("anomaly:ANOMALY_ZERO_API", reg_metrics)

    def test_telemetry_probe_and_cli_audit_fail_on_regression(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1. 产后遥测解析
            assets_path = os.path.join(tmp, "all_test_cases.json")
            with open(assets_path, "w", encoding="utf-8") as f:
                json.dump([
                    {"feature_name": f"M{i}", "agent_metadata": {
                        "critic_passed": i != 0,
                        "tool_calls_count": 2,
                        "tool_queried_files": ["src/common/constants.js", f"src/views/m{i}.vue"],
                        "critic_warnings": ["缺少删除按钮覆盖"],
                    }}
                    for i in range(4)
                ], f, ensure_ascii=False)
            tel = analyze_post_generation_telemetry(assets_path)
            self.assertEqual(tel["total_assets"], 4)
            self.assertEqual(tel["hotspots"][0]["file"], "src/common/constants.js")
            self.assertEqual(tel["hotspots"][0]["queried_entries"], 4)

            # 2. CLI audit 子命令参数与 --fail-on-regression 行为
            parser = build_parser()
            args = parser.parse_args(["audit", "--project", tmp, "--fail-on-regression", "--assets", assets_path])
            self.assertEqual(args.command, "audit")
            self.assertTrue(args.fail_on_regression)

            # 构造高于现状的基线报告，触发 --fail-on-regression 退出码 1
            base_path = os.path.join(tmp, "base.json")
            high_base = AuditReport(
                project_root=tmp,
                client_root=tmp,
                generated_at="2026-01-01",
                metrics=AuditMetrics(matched_be_entries=99, matched_unique_routes=10),
            )
            AuditRunner.save_report(high_base, base_path)
            out_path = os.path.join(tmp, "curr_audit.json")
            with self.assertRaises(SystemExit) as ctx:
                cli_main(["audit", "--project", tmp, "--baseline", base_path, "--output", out_path, "--fail-on-regression"])
            self.assertEqual(ctx.exception.code, 1)
            self.assertTrue(os.path.isfile(out_path))

    def test_precision_guard_max_metrics_and_ignore_unmatched_prefixes(self):
        from case_builder.profile import ProjectDialectProfile, save_project_profile

        base = AuditReport(
            project_root="demo",
            client_root="demo",
            generated_at="2026-01-01",
            metrics=AuditMetrics(total_entries=1, unique_dict_codes=0, controller_survival_rate=1.0),
        )
        inflated = base.model_copy(deep=True)
        inflated.metrics.unique_dict_codes = 8
        diff_over = compare_audit_reports(base, inflated, max_metrics={"unique_dict_codes": 0})
        self.assertFalse(diff_over.passed)
        self.assertEqual(diff_over.regressions[0].metric, "max:unique_dict_codes")

        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "router"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "p"), exist_ok=True)
            os.makedirs(os.path.join(tmp, ".codegraph"), exist_ok=True)
            import sqlite3
            conn = sqlite3.connect(os.path.join(tmp, ".codegraph", "codegraph.db"))
            c = conn.cursor()
            c.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
            c.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT)")
            for i in range(6):
                c.execute("INSERT INTO nodes VALUES (?, 'route', ?, 'q', 'Ctrl.java', 'java', 1, 1)", (f"r:{i}", f"POST /biz/m{i}"))
            conn.commit()
            conn.close()

            with open(os.path.join(tmp, "src", "router", "index.js"), "w", encoding="utf-8") as f:
                routes = ", ".join(
                    f"{{ path: '/p{i}', meta: {{ title: 'P{i}' }}, component: () => import('@/views/p/p{i}.vue') }}"
                    for i in range(4)
                )
                f.write(f"export default [{routes}]")
            for i in range(4):
                with open(os.path.join(tmp, "src", "views", "p", f"p{i}.vue"), "w", encoding="utf-8") as f:
                    f.write(f"<template><div/></template><script>request({{ url: '/common/workflow/step{i}', method: 'post' }})</script>")

            rep_raw = AuditRunner.run(project_root=tmp)
            self.assertEqual(rep_raw.metrics.unmatched_calls_total, 4)
            self.assertIn("INV01_LOW_ROUTE_MATCH_RATE", {cl.cluster_id for cl in rep_raw.clusters})

            prof = ProjectDialectProfile()
            prof.routing.ignore_unmatched_prefixes = ["/common/"]
            save_project_profile(prof, os.path.join(tmp, ".casebuilder.yml"))
            rep_ign = AuditRunner.run(project_root=tmp)
            self.assertEqual(rep_ign.metrics.unmatched_calls_total, 0)
            self.assertNotIn("INV01_LOW_ROUTE_MATCH_RATE", {cl.cluster_id for cl in rep_ign.clusters})


if __name__ == "__main__":
    unittest.main()
