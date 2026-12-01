import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from case_builder.audit.probes import analyze_post_generation_telemetry
from case_builder.client.base import ClientEntry
from case_builder.model.entities import CRITIC_GATE_VERSION, FeatureAsset
from case_builder.orchestrator import PipelineOrchestrator


class TestDeliveryGate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name, "assets")
        self.orch = PipelineOrchestrator(
            project_root=tmp.name, model_provider=None, output_dir=str(self.out),
            auto_index=False, use_memory=False,
        )
        self.entry = ClientEntry(entry_id="order", entry_title="Order", route_path="/orders", component_path="Order.vue")
        scan = patch.object(self.orch, "scan_entries", return_value=[self.entry])
        scan.start()
        self.addCleanup(scan.stop)

    def asset(self, passed=True):
        return FeatureAsset(
            feature_name=self.entry.entry_title, menu_path=self.entry.route_path, api_endpoint="GET /orders",
            test_cases=[dict(case_id="TC_1", type="POSITIVE", title="Shipment lookup", pre_condition="Open",
                             input_and_steps="Lookup order", expected_ui="Visible", expected_db="OK")],
            agent_metadata={"critic_passed": passed, "critic_gate_version": CRITIC_GATE_VERSION,
                            "critic_issues": [] if passed else ["order.vue:50 out of range"]},
        )

    def run_asset(self, asset, resume=False):
        with patch.object(self.orch, "build_feature", return_value=asset) as build:
            result = self.orch.run_pipeline(resume=resume)
        return result, build.call_count

    def read(self, filename):
        return json.loads((self.out / filename).read_text(encoding="utf-8"))

    def test_failed_refresh_withdraws_page_and_clean_retry_republishes(self):
        self.run_asset(self.asset())
        (self.out / "DATA_DICTIONARY.md").write_text("Order stale reference", encoding="utf-8")
        delivered, _ = self.run_asset(self.asset(False))
        self.assertEqual(delivered, [])
        summary = self.read("run_summary.json")
        self.assertEqual(summary["entries"], dict(total=1, skipped_resume=0, succeeded=0, failed=1))
        self.assertEqual(summary["quality"]["critic_rejected"], 1)
        draft = summary["failed_entries"][0]["draft_file"]
        self.assertIn("order.vue:50", self.read(draft)["agent_metadata"]["delivery_rejection"])
        self.assertFalse(list((self.out / "features").iterdir()))
        self.assertEqual(self.read("all_test_cases.json"), [])
        self.assertNotIn("Order", (self.out / "README.md").read_text(encoding="utf-8"))
        self.assertNotIn("Shipment lookup", (self.out / "test_cases_matrix.csv").read_text(encoding="utf-8-sig"))
        self.assertFalse((self.out / "DATA_DICTIONARY.md").exists())
        self.assertEqual(self.orch.reexport_assets(), [])
        self.assertTrue((self.out / draft).exists())
        self.assertEqual(self.run_asset(self.asset(), resume=True)[1], 1)
        self.assertFalse((self.out / draft).exists())
        self.assertEqual(len(self.read("all_test_cases.json")), 1)
        self.assertEqual(self.run_asset(self.asset(), resume=True)[1], 0)
        self.assertEqual(self.orch.last_failed_entries, [])

    def test_history_migration_and_legacy_resume(self):
        self.out.mkdir()
        failed = self.asset(False)
        failed.agent_metadata["feature_file"] = "features/Order.md"
        legacy = self.asset()
        legacy.menu_path = "/legacy"
        legacy.feature_name = "Legacy"
        legacy.agent_metadata.clear()
        (self.out / "features").mkdir()
        (self.out / "features/Order.md").write_text("Old rejected page", encoding="utf-8")
        (self.out / "features/Order.json").write_text(failed.model_dump_json(), encoding="utf-8")
        (self.out / "all_test_cases.json").write_text(
            json.dumps([legacy.model_dump(), failed.model_dump()]), encoding="utf-8"
        )
        restored = self.orch.reexport_assets()
        self.assertEqual([a.menu_path for a in restored], ["/legacy"])
        self.assertFalse((self.out / "features/Order.md").exists())
        self.assertEqual(len(list((self.out / "drafts").glob("*.json"))), 1)
        self.assertIn("历史资产未验", (self.out / "README.md").read_text(encoding="utf-8"))
        self.entry.route_path = "/legacy"
        self.entry.entry_title = "Legacy"
        self.assertEqual(self.run_asset(self.asset(), resume=True)[1], 1)
        self.assertTrue(self.read("all_test_cases.json")[0]["agent_metadata"]["critic_passed"])

    def test_interrupted_rejection_does_not_resurrect_previous_summary(self):
        self.run_asset(self.asset())
        original = (self.out / "all_test_cases.json").read_bytes()
        self.run_asset(self.asset(False))
        (self.out / "all_test_cases.json").write_bytes(original)
        self.assertEqual(self.orch.reexport_assets(), [])
        self.assertEqual(self.read("all_test_cases.json"), [])

    def test_resume_rechecks_older_or_unversioned_pass(self):
        for version in (None, "1"):
            with self.subTest(old_version=version):
                previous = self.asset()
                if version is None:
                    previous.agent_metadata.pop("critic_gate_version")
                else:
                    previous.agent_metadata["critic_gate_version"] = version
                self.out.mkdir(exist_ok=True)
                (self.out / "all_test_cases.json").write_text(json.dumps([previous.model_dump()]), encoding="utf-8")
                self.orch.reexport_assets()
                self.assertTrue(self.read("all_test_cases.json")[0]["agent_metadata"]["critic_passed"])
                self.assertIn("旧版 PASS", (self.out / "README.md").read_text(encoding="utf-8"))
                self.assertIn("旧版 PASS", (self.out / "features/Order.md").read_text(encoding="utf-8"))
                self.assertEqual(self.run_asset(self.asset(False), resume=True)[1], 1)
                self.assertEqual(self.read("all_test_cases.json"), [])
                self.assertEqual(self.run_asset(self.asset(), resume=True)[1], 1)
                self.assertEqual(self.run_asset(self.asset(), resume=True)[1], 0)
                # Seed the next historical snapshot without a newer per-page record.
                (self.out / "features/Order.json").unlink()

    def test_audit_counts_active_drafts_once_without_adding_them_to_delivery(self):
        self.run_asset(self.asset())
        accepted = self.read("all_test_cases.json")[0]
        self.run_asset(self.asset(False))
        path = self.out / "all_test_cases.json"
        first = analyze_post_generation_telemetry(str(path))
        self.assertEqual((first["total_assets"], first["pending_drafts"], first["critic_failed_count"]), (1, 1, 1))
        self.assertEqual(self.read("all_test_cases.json"), [])
        legacy = self.asset().model_dump()
        legacy.update(menu_path="/legacy", agent_metadata={})
        valid = dict(accepted, menu_path="/paid")
        path.write_text(json.dumps([legacy, accepted, valid]), encoding="utf-8")
        (self.out / "drafts/copy.json").write_text(json.dumps(accepted), encoding="utf-8")
        audit = analyze_post_generation_telemetry(str(path))
        self.assertEqual((audit["total_assets"], audit["critic_evaluated_count"], audit["pending_drafts"]), (3, 2, 1))
        self.assertEqual(audit["critic_rejection_rate"], 0.5)
        self.assertIn({"reason": "order.vue:50 out of range", "count": 1}, audit["rejection_reasons"])
        alternate = self.out / "other.json"
        alternate.write_text(json.dumps([valid]), encoding="utf-8")
        self.assertEqual(analyze_post_generation_telemetry(str(alternate))["pending_drafts"], 0)
        self.run_asset(self.asset(), resume=True)
        audit = analyze_post_generation_telemetry(str(path))
        self.assertEqual((audit["total_assets"], audit["critic_failed_count"], audit["pending_drafts"]), (3, 0, 0))

    def test_provider_error_without_new_verdict_keeps_last_confirmed_page(self):
        self.run_asset(self.asset())
        with patch.object(self.orch, "build_feature", side_effect=RuntimeError("gateway unavailable")):
            self.assertEqual(self.orch.run_pipeline(), [])
        self.assertEqual(self.read("all_test_cases.json")[0]["menu_path"], "/orders")
        self.assertEqual(self.read("run_summary.json")["entries"]["failed"], 1)
        self.assertFalse((self.out / "drafts").exists())

    def test_cli_mixed_delivery_exit_codes_and_resume(self):
        project = self.out.parent / "project"
        router = project / "src/router/index.js"
        router.parent.mkdir(parents=True)
        (project / "package.json").write_text("{}", encoding="utf-8")
        routes = []
        for page in ("orders", "ledger"):
            component = project / f"src/views/{page}/index.vue"
            component.parent.mkdir(parents=True)
            component.write_text(f"<template><div>{page}</div></template>\n", encoding="utf-8")
            routes.append(f"{{ path: '/{page}', meta: {{title: '{page}'}}, component: () => import('@/views/{page}/index.vue') }}")
        router.write_text("export default [" + ", ".join(routes) + "]", encoding="utf-8")
        rejected = {"orders"}
        requested = []

        class Model(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                page = "ledger" if "src/views/ledger/index.vue" in str(request["messages"][-1]) else "orders"
                requested.append(page)
                anchor = "missing.vue:1" if page in rejected else f"src/views/{page}/index.vue:1"
                asset = {"feature_name": page, "menu_path": "/" + page, "api_endpoint": "none",
                         "business_rules": [{"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI",
                                             "description": f"Page displays {page}", "code_anchor": anchor}]}
                message = {"role": "assistant", "content": json.dumps(asset)}
                data = json.dumps({"choices": [{"message": message, "finish_reason": "stop"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def run(command, *args):
                proc = subprocess.run([
                    sys.executable, "-B", "-m", "case_builder.cli", command,
                    "--project", str(project), "--output", str(self.out), "--no-auto-index", "--no-memory",
                    "--mode", "srs", "--max-steps", "1", "--semantic-critic", "off",
                    "--base-url", f"http://127.0.0.1:{server.server_port}/v1",
                    "--model", "local-test", "--api-key", "local-test", *args,
                ], cwd=Path(__file__).resolve().parents[2], capture_output=True, encoding="utf-8",
                    timeout=30, env={**os.environ, "PYTHONUTF8": "1"})
                return proc.returncode, proc.stderr

            try:
                code, stderr = run("build", "--entry", "orders")
                self.assertEqual(code, 1, stderr)
                self.assertIn("draft_file", self.read("run_summary.json")["failed_entries"][0])
                code, stderr = run("all")
                self.assertEqual(code, 1, stderr)
                self.assertEqual([a["menu_path"] for a in self.read("all_test_cases.json")], ["/ledger"])
                self.assertEqual(self.read("all_test_cases.json")[0]["agent_metadata"]["critic_gate_version"], CRITIC_GATE_VERSION)
                draft_count = len(list((self.out / "drafts").glob("*.json")))
                self.assertEqual(draft_count, 1)
                requested.clear()
                rejected.clear()
                code, stderr = run("all", "--resume")
                self.assertEqual(code, 0, stderr)
                self.assertEqual(requested, ["orders"])
                self.assertEqual(self.read("run_summary.json")["entries"]["skipped_resume"], 1)
                self.assertFalse(list((self.out / "drafts").glob("*.json")))
                requested.clear()
                code, stderr = run("all", "--resume")
                self.assertEqual(code, 0, stderr)
                self.assertEqual(requested, [])
            finally:
                server.shutdown()
                thread.join()
