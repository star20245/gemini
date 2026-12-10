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


def test_golden_fixtures_4_of_4_pass():
    golden_dir = Path(__file__).resolve().parent / "golden_fixtures"
    passed, details = run_golden_suite(str(golden_dir))
    assert len(details) == 4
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
    from case_builder.llm.entities import FeatureAsset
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
    from case_builder.llm.entities import SrsDraftOutput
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
