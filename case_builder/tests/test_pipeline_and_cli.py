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
