"""Tests for v5 TaskEngine, AssetRepository drafts isolation, 6 golden fixtures, Provider, Exporters, and CLI."""
from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel

from case_builder import cli
from case_builder.audit import AuditRunner, compare_audit_reports, run_golden_suite
from case_builder.cli import _configure_logging, build_parser
from case_builder.config import PipelineConfig
from case_builder.llm import IModelProvider, TurnResponse
from case_builder.scheduler import TaskEngine
from case_builder.store import rejection_draft_path


class ScriptedProvider(IModelProvider):
    def __init__(self, responses: List[Dict[str, Any]]):
        self._responses = list(responses)
        self.call_count = 0

    def chat_turn(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 16384,
        reasoning_effort: Optional[str] = None,
        *,
        response_schema: Optional[type[BaseModel]] = None,
    ) -> TurnResponse:
        self.call_count += 1
        data = self._responses.pop(0)
        return TurnResponse(parsed_dict=data, raw_assistant_msg={"role": "assistant", "content": json.dumps(data, ensure_ascii=False)})

    def get_usage_stats(self) -> Dict[str, int]:
        return {"calls": self.call_count, "prompt_tokens": 100 * self.call_count, "completion_tokens": 50 * self.call_count, "total_tokens": 150 * self.call_count}


def test_golden_fixtures_6_of_6_pass():
    golden_dir = Path(__file__).resolve().parent / "golden_fixtures"
    passed, details = run_golden_suite(str(golden_dir))
    assert set(details.keys()) == {
        "fixture_kb_dialect",
        "fixture_legacy_extend",
        "fixture_manifest_desktop",
        "fixture_precision_guard",
        "fixture_ui_action_grounding",
        "fixture_vue3_modern",
    }
    assert passed, f"Golden suite failed: {details}"


def _write_single_orders_manifest_v3(tmp_path: Path, extra_files: List[str] | None = None) -> None:
    (tmp_path / ".casebuilder").mkdir(parents=True, exist_ok=True)
    files = [{"path": "src/pages/Orders.tsx"}, *({"path": f} for f in (extra_files or []))]
    (tmp_path / ".casebuilder" / "manifest.json").write_text(
        json.dumps({
            "version": 3,
            "features": [{
                "feature_id": "orders",
                "title": "Orders",
                "entry_ref": "/Orders",
                "primary_file": "src/pages/Orders.tsx",
                "scopes": [{
                    "scope_id": "main",
                    "title": "主视图",
                    "files": files,
                }],
            }],
        }),
        encoding="utf-8",
    )


def test_task_engine_build_resume_invalidation_and_draft_rejection(tmp_path: Path):
    (tmp_path / "src" / "pages").mkdir(parents=True)
    page_file = tmp_path / "src" / "pages" / "Orders.tsx"
    page_file.write_text("export default function Orders() { return <div>Orders</div>; }\n", encoding="utf-8")
    _write_single_orders_manifest_v3(tmp_path)
    out_dir = tmp_path / "out"

    valid_payload = {
        "feature_name": "Orders",
        "menu_path": "/Orders",
        "api_endpoint": "无显式网络调用",
        "summary": "订单列表页",
        "sub_use_cases": [{"use_case_name": "查看订单", "scene_type": "LIST"}],
        "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/Orders.tsx:1-1", "description": "渲染订单视图"}],
    }
    s2_payload = {
        "test_cases": [{"case_id": "TC_001", "type": "POSITIVE", "title": "打开订单页", "pre_condition": "已登录", "input_and_steps": "访问订单页", "expected_ui": "显示Orders", "expected_db": "无", "related_rules": ["BR_001"]}],
    }

    provider = ScriptedProvider([valid_payload, s2_payload])
    cfg = PipelineConfig(project_root=str(tmp_path), output_dir=str(out_dir), auto_index=False, semantic_critic="off")
    engine = TaskEngine(cfg, model_provider=provider)
    assets = engine.run_pipeline(workers=1)
    assert len(assets) == 1
    assert not engine.last_failed_entries
    assert (out_dir / "README.md").is_file()
    assert (out_dir / "all_test_cases.json").is_file()
    assert (out_dir / "test_cases_matrix.csv").is_file()
    assert (out_dir / "run_summary.json").is_file()
    assert (out_dir / "run.log").is_file()

    # Resume with unchanged source -> 0 new LLM calls
    provider2 = ScriptedProvider([])
    engine2 = TaskEngine(cfg, model_provider=provider2)
    resumed = engine2.run_pipeline(resume=True, workers=1)
    assert len(resumed) == 1
    assert provider2.call_count == 0

    # Modify source file -> content-addressed input_hash invalidates cache; rejected draft is quarantined into drafts/ and withdrawn from features/
    page_file.write_text("export default function Orders() { return <div>Orders v2</div>; }\n", encoding="utf-8")
    bad_payload = {**valid_payload, "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "Missing.tsx:99", "description": "伪造锚点"}]}
    provider3 = ScriptedProvider([bad_payload, bad_payload])
    engine3 = TaskEngine(cfg, model_provider=provider3, repair_turns=0)
    engine3.run_pipeline(resume=True, workers=1)
    assert len(engine3.last_failed_entries) == 1
    assert rejection_draft_path(out_dir, "/Orders").is_file()
    assert json.loads((out_dir / "all_test_cases.json").read_text(encoding="utf-8")) == []


def test_cli_minimal_5_commands_and_v5_flags():
    parser = build_parser()
    for cmd in (["scan"], ["build", "--entry", "foo"], ["all", "--limit", "5"], ["export"], ["audit", "--golden-dir", "x"]):
        ns = parser.parse_args(cmd)
        assert ns.command == cmd[0]
    ns_v5 = parser.parse_args([
        "build", "--entry", "foo", "--budget-preset", "compact-16k",
        "--explore-turns", "1", "--repair-turns", "2", "--format-retries", "1",
    ])
    assert ns_v5.budget_preset == "compact-16k"
    assert ns_v5.explore_turns == 1 and ns_v5.repair_turns == 2 and ns_v5.format_retries == 1


def test_v3_05_markdown_exporter_page_elements_and_dict_catalog(tmp_path: Path):
    """V3-05: MarkdownExporter renders page_elements and wires DictCatalog inline hints."""
    from case_builder.context.catalog import DictCatalog, DictDefinition, DictItem
    from case_builder.entities import FeatureAsset
    from case_builder.store.exporters import MarkdownExporter

    catalog = DictCatalog(dictionaries={
        "ORDER_STATUS": DictDefinition(
            dict_code="ORDER_STATUS",
            dict_name="订单状态",
            items=[DictItem(value="0", label="待支付"), DictItem(value="1", label="已支付")],
        ),
        "BIG_REGION": DictDefinition(
            dict_code="BIG_REGION",
            dict_name="大区",
            items=[DictItem(value=str(i), label=f"区{i}") for i in range(10)],
        ),
    })
    asset = FeatureAsset.model_validate({
        "feature_name": "概览看板",
        "menu_path": "/dashboard",
        "api_endpoint": "GET /api/dash",
        "sub_use_cases": [{
            "use_case_name": "看板展示",
            "scene_type": "CUSTOM_PAGE",
            "form_fields": [{"label": "状态", "widget_type": "select", "dict_code": "ORDER_STATUS", "business_rule": "必填"}],
            "list_columns": [{"label": "区域", "dict_code": "BIG_REGION", "display_rule": "按编码映射"}],
            "filters": [{"label": "未知项", "widget_type": "select", "dict_code": "MISSING_DICT", "description": "按字典筛选"}],
            "page_elements": [{"element": "指标卡片", "description": "展示近7日订单总量"}],
        }],
    })
    md_path = tmp_path / "dash.md"
    dict_path = tmp_path / "DATA_DICTIONARY.md"
    MarkdownExporter.export_feature(asset, str(md_path), dict_catalog=catalog)
    MarkdownExporter.export_data_dictionary(catalog, str(dict_path))

    md = md_path.read_text(encoding="utf-8")
    assert "**页面元素**" in md
    assert "指标卡片" in md and "展示近7日订单总量" in md
    assert "0=待支付、1=已支付" in md
    assert "../DATA_DICTIONARY.md#big_region" in md
    assert "[待补录字典: MISSING_DICT]" in md
    assert '<a id="big_region"></a>' in dict_path.read_text(encoding="utf-8")


def test_provider_xor_429_retry_pseudo_stop_think_and_telemetry(monkeypatch):
    """P2: UniversalOpenAICompatibleProvider tools XOR response_format, 429 retry, pseudo-stop truncation, <think> strip, RunTelemetry."""
    import requests
    from case_builder.entities import SrsDraftOutput
    from case_builder.llm.provider import (
        RunTelemetry,
        UniversalOpenAICompatibleProvider,
        bind_run_telemetry,
        llm_call_stage,
        telemetry_entry_scope,
    )

    monkeypatch.setattr("case_builder.llm.provider.time.sleep", lambda _s: None)
    prov = UniversalOpenAICompatibleProvider("http://mock.local/v1", "k", "m", max_retries=3)

    _, p_tools = prov._build_payload([{"role": "user", "content": "hi"}], [{"type": "function"}], "auto", 0.2, 1024, None, SrsDraftOutput)
    assert "tools" in p_tools and "response_format" not in p_tools
    _, p_schema = prov._build_payload([{"role": "user", "content": "hi"}], None, None, 0.2, 1024, None, SrsDraftOutput)
    assert "response_format" in p_schema and "tools" not in p_schema

    class FakeResp:
        def __init__(self, status_code, body):
            self.status_code = status_code
            self._body = body
            self.text = json.dumps(body)

        def raise_for_status(self):
            if self.status_code >= 400:
                err = requests.exceptions.HTTPError(f"HTTP {self.status_code}")
                err.response = self
                raise err

        def json(self):
            return self._body

    seq = iter([
        FakeResp(429, {"error": "rate_limit"}),
        FakeResp(200, {
            "choices": [{"finish_reason": "stop", "message": {"content": '<think>internal</think>{"ok": 1}'}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        }),
        FakeResp(200, {
            "choices": [{"finish_reason": "stop", "message": {"content": '{"truncated": '}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 256},
        }),
    ])

    class FakeSession:
        def post(self, *args, **kwargs):
            return next(seq)

    monkeypatch.setattr(prov, "_get_session", lambda: FakeSession())

    tel = RunTelemetry()
    with bind_run_telemetry(tel), telemetry_entry_scope("entry_1"):
        with llm_call_stage("SYNTHESIZE"):
            t1 = prov.chat_turn([{"role": "user", "content": "x"}], max_tokens=1024)
        with llm_call_stage("STAGE2"):
            t2 = prov.chat_turn([{"role": "user", "content": "y"}], max_tokens=256)

    assert t1.parsed_dict == {"ok": 1} and not t1.truncated
    assert t2.truncated is True and t2.parsed_dict is None
    stats = prov.get_usage_stats()
    assert stats["retries"] == 1
    assert stats["length_truncations"] == 1
    assert stats["calls"] == len(tel.all_timings()) == 2
    assert sum(x["prompt_tokens"] for x in tel.all_timings()) == stats["prompt_tokens"]


def test_v3_10_quiet_mode_run_log_and_enriched_run_summary(tmp_path: Path):
    """-q mode writes INFO to run.log and restores logger level; run_summary includes semantic quality stats."""
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "src" / "pages" / "Orders.tsx").write_text("export default function Orders() { return <div>Orders</div>; }\n", encoding="utf-8")
    _write_single_orders_manifest_v3(tmp_path)
    out_dir = tmp_path / "out"

    valid_payload = {
        "feature_name": "Orders", "menu_path": "/Orders", "api_endpoint": "无", "summary": "订单列表页",
        "sub_use_cases": [{"use_case_name": "查看订单", "scene_type": "LIST"}],
        "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/Orders.tsx:1-1", "description": "渲染订单视图"}],
    }
    sem_payload = {"verdicts": [{"rule_id": "BR_001", "verdict": "SUPPORTED", "reason": "匹配", "evidence_quote": "Orders"}]}
    s2_payload = {
        "test_cases": [{"case_id": "TC_001", "type": "POSITIVE", "title": "打开", "pre_condition": "已登录", "input_and_steps": "访问", "expected_ui": "显示", "expected_db": "无", "related_rules": ["BR_001"]}]
    }

    _configure_logging(verbose=False, quiet=True)
    pkg_logger = logging.getLogger("case_builder")
    assert pkg_logger.level == logging.WARNING

    provider = ScriptedProvider([valid_payload, sem_payload, s2_payload])
    cfg = PipelineConfig(project_root=str(tmp_path), output_dir=str(out_dir), auto_index=False, semantic_critic="strict")
    engine = TaskEngine(cfg, model_provider=provider)
    assets = engine.run_pipeline(workers=1)
    assert len(assets) == 1
    assert pkg_logger.level == logging.WARNING

    run_log = (out_dir / "run.log").read_text(encoding="utf-8")
    assert "分析中:" in run_log and "完成:" in run_log

    summary = json.loads((out_dir / "run_summary.json").read_text(encoding="utf-8"))
    q = summary["quality"]
    assert q["semantic_checked_rules"] == 1
    assert q["semantic_supported_rules"] == 1
    assert q["semantic_verified_ratio"] == 1.0


def test_cli_v5_budget_and_turn_flags_propagate_to_task_engine(tmp_path: Path, monkeypatch):
    """CLI v5 flags (--budget-preset, --explore-turns, --repair-turns, --format-retries) propagate cleanly to TaskEngine."""
    captured: List[TaskEngine] = []

    class CapturingEngine(TaskEngine):
        def run_pipeline(self, *args, **kwargs):
            captured.append(self)
            return []

        def scan_features(self):
            captured.append(self)
            return []

        def reexport_assets(self):
            captured.append(self)
            return []

    monkeypatch.setattr(cli, "TaskEngine", CapturingEngine)

    cli.main([
        "build", "--project", str(tmp_path), "--entry", "Orders", "--no-auto-index",
        "--budget-preset", "compact-16k", "--explore-turns", "1", "--repair-turns", "2", "--format-retries", "0",
    ])
    eng = captured[-1]
    assert eng.budget_profile.profile_name == "compact-16k"
    assert eng.explore_turns == 1 and eng.repair_turns == 2 and eng.format_retries == 0

    cli.main(["scan", "--project", str(tmp_path)])
    cli.main(["export", "--project", str(tmp_path)])
    assert len(captured) == 3


def test_manifest_v3_auto_anchors_project_root_with_sibling_web_dir_and_audit_drift_gate(tmp_path: Path):
    """Manifest v3 repos with a sibling backend `web/` dir auto-anchor client_root to project_root and enforce HIGH drift gate."""
    (tmp_path / "web" / "src" / "main" / "java").mkdir(parents=True)
    (tmp_path / "web" / "src" / "main" / "java" / "OrderController.java").write_text(
        "class OrderController {\n"
        "  @PostMapping(\"/orders/list\")\n"
        "  public List list() { return repo.findAll(); }\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "tool" / "views").mkdir(parents=True)
    (tmp_path / "tool" / "views" / "OrderView.fxml").write_text("<VBox><TableView /></VBox>\n", encoding="utf-8")
    (tmp_path / "tool" / "OrderCtrl.java").write_text(
        "class OrderCtrl {\n"
        "  void loadOrders() { http.post(\"/orders/list\"); }\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / ".codegraph").mkdir()
    conn = sqlite3.connect(tmp_path / ".codegraph" / "codegraph.db")
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.execute(
        "INSERT INTO nodes VALUES ('r1', 'route', 'POST /orders/list', 'OrderController.list', 'web/src/main/java/OrderController.java', 'java', 2, 3)"
    )
    conn.commit()
    conn.close()

    cb_dir = tmp_path / ".casebuilder"
    cb_dir.mkdir()
    manifest_file = cb_dir / "manifest.json"
    manifest_file.write_text(
        json.dumps({
            "version": 3,
            "features": [{
                "feature_id": "orders",
                "title": "订单管理",
                "entry_ref": "/orders",
                "primary_file": "tool/views/OrderView.fxml",
                "scopes": [{
                    "scope_id": "main",
                    "title": "主视图",
                    "files": [{"path": "tool/views/OrderView.fxml"}, {"path": "tool/OrderCtrl.java"}],
                    "endpoints": [{
                        "method": "POST", "path": "/orders/list", "callee": "loadOrders",
                        "file": "tool/OrderCtrl.java", "line": 2,
                    }],
                }],
            }],
        }),
        encoding="utf-8",
    )

    clean_report = AuditRunner.run(str(tmp_path))
    assert Path(clean_report.client_root).resolve() == tmp_path.resolve()
    assert clean_report.metrics.total_entries == 1
    assert clean_report.metrics.matched_be_entries == 1
    assert clean_report.metrics.matched_unique_routes == 1
    assert clean_report.metrics.anomaly_counts.get("ANOMALY_MANIFEST_DRIFT", 0) == 0
    assert not any(c.severity == "HIGH" for c in clean_report.clusters)

    # Introduce drift -> escalates to HIGH cluster & fails diff
    manifest_file.write_text(
        json.dumps({
            "version": 3,
            "features": [{
                "feature_id": "orders",
                "title": "订单管理",
                "entry_ref": "/orders",
                "primary_file": "tool/views/OrderView.fxml",
                "scopes": [{
                    "scope_id": "main",
                    "title": "主视图",
                    "files": [{"path": "tool/views/OrderView.fxml"}, {"path": "tool/DeletedCtrl.java"}],
                    "endpoints": [{
                        "method": "POST", "path": "/orders/list", "callee": "loadOrders",
                        "file": "tool/OrderCtrl.java", "line": 99,
                    }],
                }],
            }],
        }),
        encoding="utf-8",
    )
    drifted_report = AuditRunner.run(str(tmp_path))
    assert drifted_report.metrics.anomaly_counts.get("ANOMALY_MANIFEST_DRIFT", 0) == 1
    drift_clusters = [c for c in drifted_report.clusters if c.cluster_id == "INV05_ANOMALY_MANIFEST_DRIFT"]
    assert len(drift_clusters) == 1 and drift_clusters[0].severity == "HIGH"
    diff = compare_audit_reports(clean_report, drifted_report)
    assert diff.passed is False
    assert any(r.metric == "anomaly:ANOMALY_MANIFEST_DRIFT" for r in diff.regressions)


def test_manifest_v3_client_dir_fallback_and_search_client_hint(tmp_path: Path):
    """Explicit client_dir falls back to project_root when manifest is at repo root; search_code guides non-Web client queries."""
    from case_builder.agent.ledger import SourceLedger
    from case_builder.agent.tools import LocalCodeGraphToolkit

    (tmp_path / ".casebuilder").mkdir()
    (tmp_path / "tool" / "views").mkdir(parents=True)
    (tmp_path / "tool" / "views" / "Main.fxml").write_text("<VBox />\n", encoding="utf-8")
    (tmp_path / "tool" / "MainCtrl.java").write_text("class MainCtrl { void onRun() {} }\n", encoding="utf-8")
    (tmp_path / ".casebuilder" / "manifest.json").write_text(
        json.dumps({
            "version": 3,
            "features": [{
                "feature_id": "main",
                "title": "主界面",
                "entry_ref": "/main",
                "primary_file": "tool/views/Main.fxml",
                "scopes": [{
                    "scope_id": "main",
                    "title": "主视图",
                    "files": [{"path": "tool/views/Main.fxml"}, {"path": "tool/MainCtrl.java"}],
                }],
            }],
        }),
        encoding="utf-8",
    )

    engine = TaskEngine(PipelineConfig(project_root=str(tmp_path), client_dir="tool", auto_index=False))
    assert Path(engine.client_root).resolve() == tmp_path.resolve()
    feats = engine.scan_features()
    assert len(feats) == 1 and feats[0].feature_id == "main"

    ledger = SourceLedger(str(tmp_path), str(tmp_path), repo_index=engine.repo_index, graph_store=engine.graph_store)
    kit = LocalCodeGraphToolkit(
        project_root=str(tmp_path),
        client_root=str(tmp_path),
        repo_index=engine.repo_index,
        graph_store=engine.graph_store,
        ledger=ledger,
    )
    miss_msg = kit.search_code("onRun", scope="client")
    assert "scope='all'" in miss_msg and "path_glob" in miss_msg
    hit_msg = kit.search_code("onRun", scope="all", path_glob="*.java")
    assert "MainCtrl.java:1" in hit_msg
