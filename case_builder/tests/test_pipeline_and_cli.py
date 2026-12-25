"""Tests for PipelineOrchestrator, AssetRepository drafts isolation, Audit golden suite, and CLI."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel

from case_builder.audit import run_golden_suite
from case_builder.cli import build_parser
from case_builder.config import PipelineConfig
from case_builder.llm import IModelProvider, TurnResponse
from case_builder.pipeline import PipelineOrchestrator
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


def test_pipeline_build_resume_and_draft_rejection(tmp_path: Path):
    (tmp_path / "src" / "pages").mkdir(parents=True)
    page_file = tmp_path / "src" / "pages" / "Orders.tsx"
    page_file.write_text("export default function Orders() { return <div>Orders</div>; }\n", encoding="utf-8")
    out_dir = tmp_path / "out"

    valid_payload = {
        "feature_name": "Orders",
        "menu_path": "/Orders",
        "api_endpoint": "无显式网络调用",
        "summary": "订单列表页",
        "sub_use_cases": [{"use_case_name": "查看订单", "scene_type": "LIST"}],
        "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/Orders.tsx:1-1", "description": "渲染订单视图"}],
        "test_cases": [{"case_id": "TC_001", "type": "POSITIVE", "title": "打开订单页", "pre_condition": "已登录", "input_and_steps": "访问订单页", "expected_ui": "显示Orders", "expected_db": "无", "related_rules": ["BR_001"]}],
    }

    s2_payload = {
        "test_cases": [{"case_id": "TC_001", "type": "POSITIVE", "title": "打开订单页", "pre_condition": "已登录", "input_and_steps": "访问订单页", "expected_ui": "显示Orders", "expected_db": "无", "related_rules": ["BR_001"]}],
    }

    provider = ScriptedProvider([valid_payload, s2_payload])
    cfg = PipelineConfig(project_root=str(tmp_path), output_dir=str(out_dir), auto_index=False, semantic_critic="off")
    orch = PipelineOrchestrator(cfg, model_provider=provider)
    assets = orch.run_pipeline(workers=1)
    assert len(assets) == 1
    assert not orch.last_failed_entries
    assert (out_dir / "README.md").is_file()
    assert (out_dir / "all_test_cases.json").is_file()
    assert (out_dir / "test_cases_matrix.csv").is_file()
    assert (out_dir / "run_summary.json").is_file()
    assert (out_dir / "run.log").is_file()

    # Resume with unchanged source -> 0 new LLM calls
    provider2 = ScriptedProvider([])
    orch2 = PipelineOrchestrator(cfg, model_provider=provider2)
    resumed = orch2.run_pipeline(resume=True, workers=1)
    assert len(resumed) == 1
    assert provider2.call_count == 0

    # Modify source file -> resume invalidates cache; rejected draft is quarantined into drafts/ and withdrawn from features/
    page_file.write_text("export default function Orders() { return <div>Orders v2</div>; }\n", encoding="utf-8")
    bad_payload = {**valid_payload, "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "Missing.tsx:99", "description": "伪造锚点"}]}
    provider3 = ScriptedProvider([bad_payload, bad_payload])
    orch3 = PipelineOrchestrator(cfg, model_provider=provider3)
    orch3.run_pipeline(resume=True, workers=1)
    assert len(orch3.last_failed_entries) == 1
    assert rejection_draft_path(out_dir, "/Orders").is_file()
    assert json.loads((out_dir / "all_test_cases.json").read_text(encoding="utf-8")) == []


def test_cli_minimal_5_commands():
    parser = build_parser()
    for cmd in (["scan"], ["build", "--entry", "foo"], ["all", "--limit", "5"], ["export"], ["audit", "--golden-dir", "x"]):
        ns = parser.parse_args(cmd)
        assert ns.command == cmd[0]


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

    # 1. tools XOR response_format
    _, p_tools = prov._build_payload([{"role": "user", "content": "hi"}], [{"type": "function"}], "auto", 0.2, 1024, None, SrsDraftOutput)
    assert "tools" in p_tools and "response_format" not in p_tools
    _, p_schema = prov._build_payload([{"role": "user", "content": "hi"}], None, None, 0.2, 1024, None, SrsDraftOutput)
    assert "response_format" in p_schema and "tools" not in p_schema

    # 2. HTTP 429 retry -> success with <think> stripping + RunTelemetry zero billing gap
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
        # Pseudo-stop truncation: finish_reason="stop" but completion_tokens >= max_tokens & broken JSON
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
    """V3-10: -q mode still writes INFO to run.log and restores logger level; run_summary includes enriched quality & top_slow_entries."""
    import logging
    from case_builder.cli import _configure_logging

    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "src" / "pages" / "Orders.tsx").write_text("export default function Orders() { return <div>Orders</div>; }\n", encoding="utf-8")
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
    orch = PipelineOrchestrator(cfg, model_provider=provider)
    assets = orch.run_pipeline(workers=1)
    assert len(assets) == 1
    assert pkg_logger.level == logging.WARNING  # restored after run

    run_log = (out_dir / "run.log").read_text(encoding="utf-8")
    assert "分析中:" in run_log and "完成:" in run_log

    summary = json.loads((out_dir / "run_summary.json").read_text(encoding="utf-8"))
    q = summary["quality"]
    assert q["avg_steps"] >= 1.0
    assert q["semantic_checked_rules"] == 1
    assert q["semantic_supported_rules"] == 1
    assert q["semantic_verified_ratio"] == 1.0
    assert q["semantic_incomplete_pages"] == 0
    assert len(summary["top_slow_entries"]) == 1
    assert summary["top_slow_entries"][0]["entry"] == "Orders"


def test_cli_progressive_args_propagate_to_config_and_runner(tmp_path: Path, monkeypatch):
    """CLI progressive flags parse, clamp lower bounds, and propagate through PipelineConfig to FeatureRunner."""
    from case_builder import cli

    captured: List[PipelineOrchestrator] = []

    class CapturingOrch(PipelineOrchestrator):
        def run_pipeline(self, *args, **kwargs):
            captured.append(self)
            return []

        def scan_entries(self):
            captured.append(self)
            return []

        def reexport_assets(self):
            captured.append(self)
            return []

    monkeypatch.setattr(cli, "PipelineOrchestrator", CapturingOrch)

    # 1. Explicit valid progressive args propagate to PipelineConfig.progressive & FeatureRunner
    cli.main([
        "build",
        "--project", str(tmp_path),
        "--entry", "Orders",
        "--no-auto-index",
        "--max-unit-workers", "2",
        "--max-units", "6",
    ])
    assert len(captured) == 1
    orch = captured[-1]
    assert orch.config.progressive.max_unit_workers == 2
    assert orch.config.progressive.max_units == 6
    assert orch.runner is not None
    assert orch.runner.progressive_policy.max_unit_workers == 2
    assert orch.runner.progressive_policy.max_units == 6

    # 1b. ProgressivePolicy loads from .casebuilder.yml and CLI flags selectively override it
    (tmp_path / ".casebuilder.yml").write_text(
        "version: 1\nprogressive:\n  enabled: false\n  max_units: 5\n  max_routes_per_unit: 4\n  max_unit_workers: 3\n  unit_backend_budget_ceiling: 20000\n",
        encoding="utf-8",
    )
    cli.main([
        "build",
        "--project", str(tmp_path),
        "--entry", "Orders",
        "--no-auto-index",
        "--max-units", "7",
    ])
    orch_yml = captured[-1]
    assert orch_yml.runner is not None
    assert orch_yml.runner.progressive_policy.enabled is False
    assert orch_yml.runner.progressive_policy.max_units == 7
    assert orch_yml.runner.progressive_policy.max_routes_per_unit == 4
    assert orch_yml.runner.progressive_policy.max_unit_workers == 3
    assert orch_yml.runner.progressive_policy.unit_backend_budget_ceiling == 20000
    (tmp_path / ".casebuilder.yml").unlink()

    # 2. Out-of-range low values clamp to lower bounds (max_unit_workers >= 1, max_units >= 2)
    cli.main([
        "all",
        "--project", str(tmp_path),
        "--no-auto-index",
        "--max-unit-workers", "0",
        "--max-units", "1",
    ])
    orch_clamped = captured[-1]
    assert orch_clamped.config.progressive.max_unit_workers == 1
    assert orch_clamped.config.progressive.max_units == 2
    assert orch_clamped.runner is not None
    assert orch_clamped.runner.progressive_policy.max_unit_workers == 1
    assert orch_clamped.runner.progressive_policy.max_units == 2

    # 3. scan / export subcommands do not fail when build-only progressive flags are absent
    cli.main(["scan", "--project", str(tmp_path)])
    assert captured[-1].config.progressive.max_unit_workers == 4
    assert captured[-1].config.progressive.max_units == 8
    cli.main(["export", "--project", str(tmp_path)])
    assert captured[-1].config.progressive.max_unit_workers == 4


def test_pipeline_writes_progressive_index_via_callback_without_metadata_sidechannel(tmp_path: Path, monkeypatch):
    """progressive_index/<entry>.md is persisted via on_progressive_plan callback with no progressive_debug in agent_metadata."""
    from case_builder.workspace import BackendSlice
    from case_builder.frontend.models import NetworkCall
    from case_builder.entities import PageBehaviorPlan, SrsDraftOutput, Stage2TestCasesOutput

    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "src" / "pages" / "Orders.tsx").write_text(
        "export default function Orders() {\n  return <div>Orders</div>;\n}\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "out"

    class ProgressivePipelineProvider(IModelProvider):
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
            if response_schema is PageBehaviorPlan:
                return TurnResponse(parsed_dict={
                    "page_summary": "订单综合工作台",
                    "shared_context": "共享租户ID与订单状态枚举",
                    "units": [
                        {
                            "unit_id": "U1",
                            "unit_name": "订单查询",
                            "route_ids": ["R01", "R02", "R03", "R04", "R05"],
                            "frontend_files": ["src/pages/Orders.tsx"],
                            "frontend_focus": "列表筛选区",
                        },
                        {
                            "unit_id": "U2",
                            "unit_name": "订单审批",
                            "route_ids": ["R06", "R07", "R08", "R09", "R10"],
                            "frontend_files": ["src/pages/Orders.tsx"],
                            "frontend_focus": "审批弹窗",
                        },
                    ],
                })
            if response_schema is SrsDraftOutput:
                user_msg = messages[-1]["content"]
                is_u1 = "业务动作单元 U1" in user_msg
                payload = {
                    "feature_name": "订单查询" if is_u1 else "订单审批",
                    "menu_path": "/Orders",
                    "api_endpoint": "POST /api/order/op0" if is_u1 else "POST /api/audit/op5",
                    "sub_use_cases": [{"use_case_name": "查询" if is_u1 else "审批", "scene_type": "LIST" if is_u1 else "FORM"}],
                    "business_rules": [{
                        "rule_id": "BR_001",
                        "rule_type": "VALIDATION",
                        "tier": "CLIENT_UI",
                        "code_anchor": "src/pages/Orders.tsx:1-3",
                        "description": "订单查询规则" if is_u1 else "订单审批规则",
                    }],
                }
                return TurnResponse(parsed_dict=payload, raw_assistant_msg={"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)})
            if response_schema is Stage2TestCasesOutput:
                return TurnResponse(parsed_dict={
                    "test_cases": [{
                        "case_id": "TC_001",
                        "type": "POSITIVE",
                        "title": "主流程验证",
                        "pre_condition": "已登录",
                        "input_and_steps": "执行操作",
                        "expected_ui": "成功",
                        "expected_db": "落库",
                        "related_rules": ["BR_001"],
                    }]
                })
            raise AssertionError(f"Unexpected schema: {response_schema}")

    cfg = PipelineConfig(
        project_root=str(tmp_path),
        output_dir=str(out_dir),
        auto_index=False,
        semantic_critic="off",
        max_steps=3,
        max_critic_retries=0,
    )
    orch = PipelineOrchestrator(cfg, model_provider=ProgressivePipelineProvider())
    orig_extract_facts = orch.context.extract_page_facts

    def _heavy_facts(entry):
        facts = orig_extract_facts(entry)
        facts.backend_slices = [
            BackendSlice(
                route_id=f"r{i}",
                route_method="POST",
                route_path=f"/api/{'order' if i < 5 else 'audit'}/op{i}",
                route_name=f"POST /api/{'order' if i < 5 else 'audit'}/op{i}",
                matched=True,
                controller_file="OrderCtrl.java" if i < 5 else "AuditCtrl.java",
                controller_line=i + 1,
            )
            for i in range(10)
        ]
        facts.network_calls = [
            NetworkCall(method="POST", path=s.route_path, callee_name=f"op{i}")
            for i, s in enumerate(facts.backend_slices)
        ]
        facts.route_index = orch.context.projector.build_route_index(facts)
        return facts

    monkeypatch.setattr(orch.context, "extract_page_facts", _heavy_facts)

    entry = orch.scan_entries()[0]
    asset = orch.build_feature(entry)

    assert asset.agent_metadata["stage1_mode"] == "progressive_units"
    assert "progressive_debug" not in asset.agent_metadata

    idx_file = out_dir / "progressive_index" / "Orders.md"
    assert idx_file.is_file()
    content = idx_file.read_text(encoding="utf-8")
    assert "## S1 业务动作拆解结果" in content
    assert "共享租户ID与订单状态枚举" in content
    assert "`U1` **订单查询**" in content
    assert "`U2` **订单审批**" in content
    assert "前端聚焦: 列表筛选区" in content


def test_manifest_auto_anchors_project_root_with_sibling_web_dir_and_audit_drift_gate(tmp_path: Path):
    """Manifest repos with a sibling backend `web/` dir auto-anchor client_root to project_root and enforce HIGH drift gate."""
    import sqlite3
    from case_builder.audit import AuditRunner, compare_audit_reports
    from case_builder.context.builder import ContextBuilder

    # Backend under `web/` (would mislead Web resolve_client_root if manifest wasn't prioritized)
    (tmp_path / "web" / "src" / "main" / "java").mkdir(parents=True)
    (tmp_path / "web" / "src" / "main" / "java" / "OrderController.java").write_text(
        "class OrderController {\n"
        "  @PostMapping(\"/orders/list\")\n"
        "  public List list() { return repo.findAll(); }\n"
        "}\n",
        encoding="utf-8",
    )
    # Non-Web client under `tool/`
    (tmp_path / "tool" / "views").mkdir(parents=True)
    (tmp_path / "tool" / "views" / "OrderView.fxml").write_text("<VBox><TableView /></VBox>\n", encoding="utf-8")
    (tmp_path / "tool" / "OrderCtrl.java").write_text(
        "class OrderCtrl {\n"
        "  void loadOrders() { http.post(\"/orders/list\"); }\n"
        "}\n",
        encoding="utf-8",
    )
    # CodeGraph SQLite with 1 route
    (tmp_path / ".codegraph").mkdir()
    conn = sqlite3.connect(tmp_path / ".codegraph" / "codegraph.db")
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT)")
    conn.execute(
        "INSERT INTO nodes VALUES ('r1', 'route', 'POST /orders/list', 'OrderController.list', 'web/src/main/java/OrderController.java', 'java', 2, 3)"
    )
    conn.commit()
    conn.close()

    # Clean manifest at project root
    cb_dir = tmp_path / ".casebuilder"
    cb_dir.mkdir()
    manifest_file = cb_dir / "entries.json"
    manifest_file.write_text(
        json.dumps({
            "version": 2,
            "entries": [{
                "entry_id": "orders",
                "entry_title": "订单管理",
                "route_path": "/orders",
                "component_path": "tool/views/OrderView.fxml",
                "sections": [{
                    "section_id": "main",
                    "title": "主视图",
                    "files": ["tool/views/OrderView.fxml", "tool/OrderCtrl.java"],
                    "endpoints": [{
                        "method": "POST",
                        "path": "/orders/list",
                        "callee_name": "loadOrders",
                        "api_file": "tool/OrderCtrl.java",
                        "source_line": 2,
                    }],
                }],
            }],
        }),
        encoding="utf-8",
    )

    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    assert builder.framework == "manifest"
    assert Path(builder.client_root).resolve() == tmp_path.resolve()

    # Explicit --framework generic still overrides manifest when requested
    override_builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), framework="generic", auto_index=False))
    assert override_builder.framework == "generic"

    clean_report = AuditRunner.run(str(tmp_path))
    assert clean_report.metrics.total_entries == 1
    assert clean_report.metrics.matched_be_entries == 1
    assert clean_report.metrics.matched_unique_routes == 1
    assert clean_report.metrics.anomaly_counts.get("ANOMALY_MANIFEST_DRIFT", 0) == 0
    assert not any(c.severity == "HIGH" for c in clean_report.clusters)

    # Introduce drift (missing file + bad line) -> single entry still escalates to HIGH cluster & fails diff
    manifest_file.write_text(
        json.dumps({
            "version": 2,
            "entries": [{
                "entry_id": "orders",
                "entry_title": "订单管理",
                "route_path": "/orders",
                "component_path": "tool/views/OrderView.fxml",
                "sections": [{
                    "section_id": "main",
                    "title": "主视图",
                    "files": ["tool/views/OrderView.fxml", "tool/DeletedCtrl.java"],
                    "endpoints": [{
                        "method": "POST",
                        "path": "/orders/list",
                        "callee_name": "loadOrders",
                        "api_file": "tool/OrderCtrl.java",
                        "source_line": 99,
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


def test_manifest_resume_invalidates_when_entries_json_changes(tmp_path: Path):
    """Editing `.casebuilder/entries.json` changes profile_hash so `--resume` re-runs affected entries."""
    (tmp_path / ".casebuilder").mkdir()
    (tmp_path / "views").mkdir()
    (tmp_path / "views" / "App.fxml").write_text("<VBox><Label text='Hello'/></VBox>\n", encoding="utf-8")
    (tmp_path / "views" / "Helper.java").write_text("class Helper { int limit = 30; }\n", encoding="utf-8")
    manifest_file = tmp_path / ".casebuilder" / "entries.json"
    out_dir = tmp_path / "out"

    def _write_manifest(extra_files):
        manifest_file.write_text(
            json.dumps({
                "version": 2,
                "entries": [{
                    "entry_id": "app",
                    "entry_title": "应用主页",
                    "route_path": "/app",
                    "component_path": "views/App.fxml",
                    "sections": [{
                        "section_id": "main",
                        "title": "主视图",
                        "files": ["views/App.fxml", *extra_files],
                    }],
                }],
            }),
            encoding="utf-8",
        )

    def _make_provider():
        valid_payload = {
            "feature_name": "应用主页", "menu_path": "/app", "api_endpoint": "无", "summary": "桌面主页",
            "sub_use_cases": [{"use_case_name": "查看主页", "scene_type": "LIST"}],
            "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "views/App.fxml:1-1", "description": "渲染 Hello 标签"}],
        }
        s2_payload = {
            "test_cases": [{"case_id": "TC_001", "type": "POSITIVE", "title": "打开主页", "pre_condition": "已启动", "input_and_steps": "进入主页", "expected_ui": "显示 Hello", "expected_db": "无", "related_rules": ["BR_001"]}]
        }
        return ScriptedProvider([valid_payload, s2_payload])

    _write_manifest([])
    cfg = PipelineConfig(project_root=str(tmp_path), output_dir=str(out_dir), auto_index=False, semantic_critic="off")
    orch1 = PipelineOrchestrator(cfg, model_provider=_make_provider())
    first_hash = orch1.context.profile_hash
    assert first_hash != ""
    res1 = orch1.run_pipeline(resume=True, workers=1)
    assert len(res1) == 1

    # Unchanged manifest -> resume skips cleanly with 0 LLM calls
    p_skip = ScriptedProvider([])
    orch2 = PipelineOrchestrator(cfg, model_provider=p_skip)
    assert orch2.context.profile_hash == first_hash
    orch2.run_pipeline(resume=True, workers=1)
    assert p_skip.get_usage_stats()["calls"] == 0

    # Manifest edited (new companion file added) -> profile_hash changes -> resume re-runs
    _write_manifest(["views/Helper.java"])
    p_rerun = _make_provider()
    orch3 = PipelineOrchestrator(cfg, model_provider=p_rerun)
    assert orch3.context.profile_hash != first_hash
    res3 = orch3.run_pipeline(resume=True, workers=1)
    assert len(res3) == 1
    assert p_rerun.get_usage_stats()["calls"] == 2


def test_manifest_client_dir_fallback_to_project_root_and_search_client_hint(tmp_path: Path):
    """Explicit framework='manifest' with client_dir falls back to project_root when manifest is at repo root; search_code guides non-Web client queries."""
    from case_builder.agent.ledger import SourceLedger
    from case_builder.agent.tools import LocalCodeGraphToolkit
    from case_builder.context.builder import ContextBuilder

    (tmp_path / ".casebuilder").mkdir()
    (tmp_path / "tool" / "views").mkdir(parents=True)
    (tmp_path / "tool" / "views" / "Main.fxml").write_text("<VBox />\n", encoding="utf-8")
    (tmp_path / "tool" / "MainCtrl.java").write_text("class MainCtrl { void onRun() {} }\n", encoding="utf-8")
    (tmp_path / ".casebuilder" / "entries.json").write_text(
        json.dumps({
            "version": 2,
            "entries": [{
                "entry_id": "main",
                "entry_title": "主界面",
                "route_path": "/main",
                "component_path": "tool/views/Main.fxml",
                "sections": [{
                    "section_id": "main",
                    "title": "主视图",
                    "files": ["tool/views/Main.fxml", "tool/MainCtrl.java"],
                }],
            }],
        }),
        encoding="utf-8",
    )

    builder = ContextBuilder(PipelineConfig(
        project_root=str(tmp_path),
        client_dir="tool",
        framework="manifest",
        auto_index=False,
    ))
    assert builder.framework == "manifest"
    assert Path(builder.client_root).resolve() == tmp_path.resolve()
    entries = builder.scan_entries()
    assert len(entries) == 1 and entries[0].entry_id == "main"

    ledger = SourceLedger(str(tmp_path), str(tmp_path), repo_index=builder.repo_index, graph_store=builder.graph_store)
    kit = LocalCodeGraphToolkit(
        project_root=str(tmp_path),
        client_root=str(tmp_path),
        repo_index=builder.repo_index,
        graph_store=builder.graph_store,
        ledger=ledger,
    )
    miss_msg = kit.search_code("onRun", scope="client")
    assert "scope='all'" in miss_msg and "path_glob" in miss_msg
    hit_msg = kit.search_code("onRun", scope="all", path_glob="*.java")
    assert "MainCtrl.java:1" in hit_msg


