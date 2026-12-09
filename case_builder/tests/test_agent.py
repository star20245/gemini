"""Tests for Agent kernel: SourceLedger, Toolkit, Critic, SemanticVerifier, and FeatureInvestigator."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel

from case_builder.agent import (
    FeatureInvestigator,
    LocalCodeGraphToolkit,
    SemanticEvidenceVerifier,
    SourceLedger,
    verify_asset,
)
from case_builder.config import PipelineConfig
from case_builder.context import ContextBuilder
from case_builder.llm import FeatureAsset, IModelProvider, ToolCall, TurnResponse
from case_builder.workspace import GraphStore, RepoIndex


class FakeProvider(IModelProvider):
    """Deterministic scripted provider for testing ReAct tool calls, Critic retries, and SemanticVerifier."""

    def __init__(self, turns: List[TurnResponse]):
        self._turns = list(turns)
        self.calls: List[Dict[str, Any]] = []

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
        self.calls.append({"messages": list(messages), "tools": tools, "response_schema": response_schema})
        assert self._turns, "FakeProvider ran out of scripted turns"
        return self._turns.pop(0)


def _make_sample_repo(tmp_path: Path) -> Path:
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "src" / "pages" / "UserPage.tsx").write_text(
        "const MAX_LEN = 200;\n"
        "export function validate(name: string) {\n"
        "  if (!name || name.length > MAX_LEN) throw new Error('用户名不能超过200字符');\n"
        "}\n"
        "export default function UserPage() { return null; }\n",
        encoding="utf-8",
    )
    return tmp_path


def test_source_ledger_span_honesty_and_toolkit_dedup(tmp_path: Path):
    repo = _make_sample_repo(tmp_path)
    idx = RepoIndex(str(repo))
    gs = GraphStore(str(repo), auto_index=False, repo_index=idx)
    ledger = SourceLedger(str(repo), str(repo), repo_index=idx, graph_store=gs)
    toolkit = LocalCodeGraphToolkit(project_root=str(repo), client_root=str(repo), repo_index=idx, graph_store=gs, ledger=ledger)

    out1 = toolkit.read_code_lines("src/pages/UserPage.tsx", 1, 3)
    assert "MAX_LEN = 200" in out1
    # Re-reading same range returns dedup notice
    out2 = toolkit.read_code_lines("src/pages/UserPage.tsx", 1, 3)
    assert "已读取过" in out2

    matched = ledger.match("src/pages/UserPage.tsx")
    assert matched is not None
    ok, _ = ledger.is_range_observed(matched, 1, 3)
    assert ok

    unobs = ledger.compute_unobserved_spans({"src/pages/UserPage.tsx": [(1, 3)]})
    assert any("L4-5" in u for u in unobs)


def test_critic_grounding_and_rule_lint(tmp_path: Path):
    repo = _make_sample_repo(tmp_path)
    builder = ContextBuilder(PipelineConfig(project_root=str(repo), auto_index=False))
    entry = builder.scan_entries()[0]
    ctx = builder.build_entry_context(entry)
    ledger = SourceLedger(str(repo), str(repo), repo_index=builder.repo_index, graph_store=builder.graph_store)
    ledger.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")

    bad_asset = FeatureAsset.model_validate({
        "feature_name": "用户页",
        "menu_path": "/UserPage",
        "api_endpoint": "POST /user/save",
        "business_rules": [
            {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "Ghost.java:10-20", "description": "所有接口均校验长度不超过200"},
        ],
        "test_cases": [
            {"case_id": "TC_001", "type": "POSITIVE", "title": "测试", "pre_condition": "已登录", "input_and_steps": "将 loading 设为 true", "expected_ui": "ok", "expected_db": "ok", "related_rules": ["BR_999"]},
        ],
    })
    rep = verify_asset(bad_asset, ctx, ledger, require_test_cases=True)
    codes = {f.code for f in rep.findings}
    assert not rep.passed
    assert "UNOBSERVED_ANCHOR" in codes
    assert "PSEUDO_UI_INPUT" in codes
    assert "INVALID_RULE_REF" in codes
    assert "RULE_LINT_GLOBAL_CLAIM" in codes


def test_semantic_verifier_strict_vs_warn_and_omitted_backfill(tmp_path: Path):
    repo = _make_sample_repo(tmp_path)
    idx = RepoIndex(str(repo))
    ledger = SourceLedger(str(repo), str(repo), repo_index=idx)
    ledger.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")

    asset = FeatureAsset.model_validate({
        "feature_name": "用户校验",
        "menu_path": "/UserPage",
        "api_endpoint": "POST /user/save",
        "business_rules": [
            {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:2-4", "description": "用户名长度上限为 201 字符"},
            {"rule_id": "BR_002", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-3", "description": "用户名不能为空"},
        ],
    })

    # Return verdict only for BR_001 (CONTRADICTED) -> BR_002 should be backfilled as omitted UNVERIFIABLE
    provider = FakeProvider([
        TurnResponse(parsed_dict={
            "verdicts": [
                {"rule_id": "BR_001", "verdict": "CONTRADICTED", "reason": "源码 length > 200 表示上限 200 而非 201", "evidence_quote": "if (!name || name.length > MAX_LEN)"},
            ]
        })
    ])
    res = SemanticEvidenceVerifier.verify(asset, ledger, provider, mode="strict")
    assert res.contradicted_count == 1
    assert res.omitted_count == 1
    assert res.omitted_rule_ids == ["BR_002"]
    assert any(f.code == "SEMANTIC_CONTRADICTION" and f.severity == "ISSUE" for f in res.findings)

    # Warn mode downgrades CONTRADICTED to WARNING
    provider2 = FakeProvider([
        TurnResponse(parsed_dict={
            "verdicts": [
                {"rule_id": "BR_001", "verdict": "CONTRADICTED", "reason": "边界冲突", "evidence_quote": "name.length > MAX_LEN"},
                {"rule_id": "BR_002", "verdict": "SUPPORTED", "reason": "非空校验", "evidence_quote": "!name"},
            ]
        })
    ])
    res_warn = SemanticEvidenceVerifier.verify(asset, ledger, provider2, mode="warn")
    assert all(f.severity == "WARNING" for f in res_warn.findings)


def test_investigator_tool_explore_and_stage2_fallback(tmp_path: Path):
    repo = _make_sample_repo(tmp_path)
    builder = ContextBuilder(PipelineConfig(project_root=str(repo), auto_index=False))
    entry = builder.scan_entries()[0]
    ctx = builder.build_entry_context(entry)
    ledger = SourceLedger(str(repo), str(repo), repo_index=builder.repo_index, graph_store=builder.graph_store)
    ledger.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")
    toolkit = LocalCodeGraphToolkit(project_root=str(repo), client_root=str(repo), repo_index=builder.repo_index, graph_store=builder.graph_store, ledger=ledger)

    # Turn 1: Draft SRS without test_cases -> Turn 2: Semantic verifier SUPPORTED -> Turn 3: Stage 2 fallback test_cases
    draft_dict = {
        "feature_name": "用户管理",
        "menu_path": "/UserPage",
        "api_endpoint": "无显式网络调用",
        "summary": "校验用户名非空且不超过200字符",
        "sub_use_cases": [{"use_case_name": "保存用户", "scene_type": "FORM", "case_business_rules": "用户名必填且不超过200字符"}],
        "business_rules": [
            {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "用户名不能为空且长度不超过200字符"},
        ],
        "test_cases": [],
    }
    sem_dict = {"verdicts": [{"rule_id": "BR_001", "verdict": "SUPPORTED", "reason": "源码直接支持", "evidence_quote": "name.length > MAX_LEN"}]}
    s2_dict = {
        "test_cases": [
            {"case_id": "TC_001", "type": "NEGATIVE", "title": "超长用户名被拒", "pre_condition": "进入用户页", "input_and_steps": "输入201字符用户名", "expected_ui": "提示不能超过200字符", "expected_db": "无落库", "related_rules": ["BR_001"]},
        ]
    }
    provider = FakeProvider([
        TurnResponse(parsed_dict=draft_dict, raw_assistant_msg={"role": "assistant", "content": json.dumps(draft_dict, ensure_ascii=False)}),
        TurnResponse(parsed_dict=sem_dict),
        TurnResponse(parsed_dict=s2_dict),
    ])
    inv = FeatureInvestigator(provider, max_steps=3, max_critic_retries=1, semantic_critic="strict")
    asset, report = inv.investigate(ctx, toolkit, mode="full")
    assert report.passed
    assert len(asset.business_rules) == 1
    assert asset.business_rules[0].verification_tier == "SEMANTIC"
    assert len(asset.test_cases) == 1
    assert asset.agent_metadata["critic_passed"] is True
    assert asset.agent_metadata["semantic_verified_ratio"] == 1.0


def test_stage2_prompt_has_schema_and_blocks_empty_cases(tmp_path: Path):
    from case_builder.agent.runner import STAGE2_FOLLOWUP_PROMPT
    for field in ("case_id", "type", "title", "pre_condition", "input_and_steps", "expected_ui", "expected_db", "related_rules"):
        assert field in STAGE2_FOLLOWUP_PROMPT

    repo = _make_sample_repo(tmp_path)
    builder = ContextBuilder(PipelineConfig(project_root=str(repo), auto_index=False))
    entry = builder.scan_entries()[0]
    ctx = builder.build_entry_context(entry)
    ledger = SourceLedger(str(repo), str(repo), repo_index=builder.repo_index, graph_store=builder.graph_store)
    ledger.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")
    toolkit = LocalCodeGraphToolkit(project_root=str(repo), client_root=str(repo), repo_index=builder.repo_index, graph_store=builder.graph_store, ledger=ledger)

    draft_dict = {
        "feature_name": "用户管理", "menu_path": "/UserPage", "api_endpoint": "无", "summary": "校验用户名",
        "sub_use_cases": [{"use_case_name": "保存用户", "scene_type": "FORM"}],
        "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "用户名不超过200字符"}],
    }
    provider = FakeProvider([
        TurnResponse(parsed_dict=draft_dict, raw_assistant_msg={"role": "assistant", "content": json.dumps(draft_dict)}),
        TurnResponse(parsed_dict={"test_cases": [{"wrong_field": 1}]}),
        TurnResponse(parsed_dict={"test_cases": [{"wrong_field": 2}]}),
    ])
    inv = FeatureInvestigator(provider, max_steps=2, max_critic_retries=1, semantic_critic="off")
    _, report = inv.investigate(ctx, toolkit, mode="full")
    assert not report.passed
    assert any(f.code == "STAGE2_EMPTY_CASES" for f in report.findings)


def test_semantic_frozen_fixtures_schema_integrity():
    cases_path = Path(__file__).resolve().parent / "semantic_fixtures" / "cases.json"
    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    assert len(cases) >= 5
    for case in cases:
        asset = FeatureAsset.model_validate(case["asset"])
        assert asset.feature_name
        assert "expected" in case


def test_draft_schema_excludes_internal_fields_and_hydrates_defaults(tmp_path: Path):
    from case_builder.llm.entities import FeaturePatchOutput, SrsDraftOutput

    draft_schema = json.dumps(SrsDraftOutput.model_json_schema())
    patch_schema = json.dumps(FeaturePatchOutput.model_json_schema())
    for internal_field in ("verification_tier", '"anchor"'):
        assert internal_field not in draft_schema
        assert internal_field not in patch_schema

    repo = _make_sample_repo(tmp_path)
    builder = ContextBuilder(PipelineConfig(project_root=str(repo), auto_index=False))
    entry = builder.scan_entries()[0]
    ctx = builder.build_entry_context(entry)
    ledger = SourceLedger(str(repo), str(repo), repo_index=builder.repo_index, graph_store=builder.graph_store)
    ledger.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")
    toolkit = LocalCodeGraphToolkit(project_root=str(repo), client_root=str(repo), repo_index=builder.repo_index, graph_store=builder.graph_store, ledger=ledger)

    # Omit feature_name, menu_path, api_endpoint completely -> must not trigger schema retry
    minimal_draft = {
        "summary": "校验用户名",
        "sub_use_cases": [{"use_case_name": "保存用户", "scene_type": "FORM"}],
        "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "用户名不超过200字符"}],
    }
    provider = FakeProvider([TurnResponse(parsed_dict=minimal_draft, raw_assistant_msg={"role": "assistant", "content": json.dumps(minimal_draft)})])
    inv = FeatureInvestigator(provider, max_steps=2, max_critic_retries=1, semantic_critic="off")
    asset, report = inv.investigate(ctx, toolkit, mode="srs")
    assert report.passed
    assert asset.feature_name
    assert asset.menu_path
    assert asset.api_endpoint
    assert len(provider.calls) == 1


def test_ledger_normalizes_internal_dotdot_and_blocks_escape(tmp_path: Path):
    from case_builder.llm.entities import CodeAnchor

    repo = _make_sample_repo(tmp_path)
    ledger = SourceLedger(str(repo), str(repo))
    ledger.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")

    # Internal redundant .. segments resolve cleanly
    assert ledger.match("src/pages/sub/../UserPage.tsx") is not None
    refs = CodeAnchor.references("src/pages/sub/../UserPage.tsx:1-4")
    assert refs and refs[0].file == "src/pages/UserPage.tsx"

    # Escaping repo root is still blocked
    assert ledger.match("../../etc/passwd") is None
    assert ledger.match("../outside.tsx") is None


def test_semantic_verifier_parallel_batches_preserve_all_verdicts(tmp_path: Path):
    repo = _make_sample_repo(tmp_path)
    ledger = SourceLedger(str(repo), str(repo))
    ledger.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")

    rules = [
        {"rule_id": f"BR_{i:03d}", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": f"规则 {i} 校验用户名不超过200字符"}
        for i in range(1, 13)
    ]
    asset = FeatureAsset.model_validate({
        "feature_name": "用户管理", "menu_path": "/UserPage", "api_endpoint": "无",
        "business_rules": rules,
    })

    class DynamicBatchProvider(IModelProvider):
        def __init__(self):
            self.calls = 0

        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            self.calls += 1
            payload = json.loads(messages[-1]["content"])
            verdicts = [{"rule_id": r["rule_id"], "verdict": "SUPPORTED", "reason": "支持", "evidence_quote": "MAX_LEN = 200"} for r in payload.get("rules", [])]
            return TurnResponse(parsed_dict={"verdicts": verdicts})

    prov = DynamicBatchProvider()
    res = SemanticEvidenceVerifier.verify(asset, ledger, prov, mode="strict")
    assert prov.calls == 2
    assert res.checked_count == 12
    assert res.supported_count == 12
    assert res.omitted_count == 0
    assert [v.rule_id for v in res.verdicts] == [f"BR_{i:03d}" for i in range(1, 13)]


def test_agent_loop_truncation_retry_disables_reasoning():
    from case_builder.agent.runner import AgentLoop, GateResult
    from case_builder.agent.tools import ToolRegistry
    from case_builder.llm.entities import SrsDraftOutput

    efforts: list = []

    class TruncThenOkProvider(IModelProvider):
        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            efforts.append(reasoning_effort)
            if len(efforts) == 1:
                return TurnResponse(content="{", truncated=True)
            return TurnResponse(parsed_dict={
                "feature_name": "Demo", "menu_path": "/demo", "api_endpoint": "/api",
                "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "【契约推演】", "description": "ok"}],
            })

    loop = AgentLoop(TruncThenOkProvider(), ToolRegistry(), SrsDraftOutput, lambda obj, t: GateResult(passed=True), max_tool_turns=0)
    res = loop.run("sys", "usr")
    assert res.output is not None
    assert efforts == [None, "none"]
