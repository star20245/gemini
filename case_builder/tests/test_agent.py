"""Tests for Agent kernel: SourceLedger, Toolkit, Critic, SemanticVerifier, VerificationGate, Stages, and FeatureRunner."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel

from case_builder.agent import (
    CriticReport,
    FeatureRunner,
    LocalCodeGraphToolkit,
    SemanticEvidenceVerifier,
    SourceLedger,
    SrsSynthesizer,
    TestCaseSynthesizer,
    VerificationGate,
    compute_case_budget,
    verify_asset,
)
from case_builder.config import PipelineConfig, ProgressivePolicy
from case_builder.context import ContextBuilder
from case_builder.entities import FeatureAsset
from case_builder.llm import IModelProvider, ToolCall, TurnResponse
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
    (tmp_path / ".casebuilder").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "pages").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "pages" / "UserPage.tsx").write_text(
        "const MAX_LEN = 200;\n"
        "export function validate(name: string) {\n"
        "  if (!name || name.length > MAX_LEN) throw new Error('用户名不能超过200字符');\n"
        "}\n"
        "export default function UserPage() { return null; }\n",
        encoding="utf-8",
    )
    (tmp_path / ".casebuilder" / "entries.json").write_text(
        json.dumps({
            "version": 2,
            "entries": [{
                "entry_id": "user_page",
                "entry_title": "UserPage",
                "route_path": "/UserPage",
                "component_path": "src/pages/UserPage.tsx",
                "sections": [{
                    "section_id": "main",
                    "title": "主视图",
                    "files": ["src/pages/UserPage.tsx"],
                }],
            }],
        }, ensure_ascii=False),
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
    ctx = builder.project_unit(builder.extract_page_facts(entry), is_unit_scoped=False)
    ledger = SourceLedger(str(repo), str(repo), repo_index=builder.repo_index, graph_store=builder.graph_store)
    ledger.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")

    bad_asset = FeatureAsset.model_validate({
        "feature_name": "用户页",
        "menu_path": "/UserPage",
        "api_endpoint": "POST /user/save",
        "sub_use_cases": [
            {
                "use_case_name": "保存用户",
                "scene_type": "FORM",
                "description": "-",
                "post_condition": "保存完成",
                "flow_steps": [{"step_no": 1, "actor": "用户", "system_behavior": "提交", "business_rule": "BR_PERM_001"}],
            }
        ],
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
    assert "EMPTY_SUB_USE_CASE_FIELD" in codes
    assert "INVALID_STEP_RULE_REF" in codes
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
    ctx = builder.project_unit(builder.extract_page_facts(entry), is_unit_scoped=False)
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
    runner = FeatureRunner(provider, max_steps=3, max_critic_retries=1, semantic_critic="strict")
    asset, report = runner.run(entry, builder, mode="full")
    assert report.passed
    assert len(asset.business_rules) == 1
    assert asset.business_rules[0].verification_tier == "SEMANTIC"
    assert len(asset.test_cases) == 1
    assert asset.agent_metadata["critic_passed"] is True
    assert asset.agent_metadata["semantic_verified_ratio"] == 1.0


def test_stage2_prompt_has_schema_and_blocks_empty_cases(tmp_path: Path):
    from case_builder.agent.prompts import STAGE2_FOLLOWUP_PROMPT
    for field in ("case_id", "type", "title", "pre_condition", "input_and_steps", "expected_ui", "expected_db", "related_rules"):
        assert field in STAGE2_FOLLOWUP_PROMPT

    repo = _make_sample_repo(tmp_path)
    builder = ContextBuilder(PipelineConfig(project_root=str(repo), auto_index=False))
    entry = builder.scan_entries()[0]
    ctx = builder.project_unit(builder.extract_page_facts(entry), is_unit_scoped=False)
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
    runner = FeatureRunner(provider, max_steps=2, max_critic_retries=1, semantic_critic="off")
    _, report = runner.run(entry, builder, mode="full")
    assert not report.passed
    assert any(f.code == "STAGE2_EMPTY_CASES" for f in report.findings)


def test_draft_schema_excludes_internal_fields_and_hydrates_defaults(tmp_path: Path):
    from case_builder.entities import FeaturePatchOutput, SrsDraftOutput

    draft_schema = json.dumps(SrsDraftOutput.model_json_schema())
    patch_schema = json.dumps(FeaturePatchOutput.model_json_schema())
    for internal_field in ("verification_tier", '"anchor"'):
        assert internal_field not in draft_schema
        assert internal_field not in patch_schema

    repo = _make_sample_repo(tmp_path)
    builder = ContextBuilder(PipelineConfig(project_root=str(repo), auto_index=False))
    entry = builder.scan_entries()[0]
    ctx = builder.project_unit(builder.extract_page_facts(entry), is_unit_scoped=False)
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
    runner = FeatureRunner(provider, max_steps=2, max_critic_retries=1, semantic_critic="off")
    asset, report = runner.run(entry, builder, mode="srs")
    assert report.passed
    assert asset.feature_name
    assert asset.menu_path
    assert asset.api_endpoint
    assert len(provider.calls) == 1


def test_ledger_normalizes_internal_dotdot_and_blocks_escape(tmp_path: Path):
    from case_builder.entities import CodeAnchor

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
    from case_builder.agent.loop import AgentLoop, GateResult
    from case_builder.agent.tools import ToolRegistry
    from case_builder.entities import SrsDraftOutput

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


def test_v3_01_full_draft_after_failed_patch_replaces_stale_asset(tmp_path: Path):
    """V3-01: PATCH fails Tier-1 -> next turn sends full draft -> gate must evaluate new draft & reset sem."""
    repo = _make_sample_repo(tmp_path)
    builder = ContextBuilder(PipelineConfig(project_root=str(repo), auto_index=False))
    entry = builder.scan_entries()[0]
    ctx = builder.project_unit(builder.extract_page_facts(entry), is_unit_scoped=False)
    ledger = SourceLedger(str(repo), str(repo), repo_index=builder.repo_index, graph_store=builder.graph_store)
    ledger.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")
    toolkit = LocalCodeGraphToolkit(project_root=str(repo), client_root=str(repo), repo_index=builder.repo_index, graph_store=builder.graph_store, ledger=ledger)

    # Turn 1: Draft triggers semantic CONTRADICTED -> Turn 2: PATCH introduces out-of-range line (Tier-1 fail)
    # -> Turn 3: Model sends a clean FULL draft (bypasses patch_merger) -> must be validated & pass!
    draft1 = {
        "feature_name": "用户页", "menu_path": "/UserPage", "api_endpoint": "无", "summary": "v1",
        "sub_use_cases": [{"use_case_name": "保存", "scene_type": "FORM"}],
        "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "上限201"}],
    }
    sem_fail = {"verdicts": [{"rule_id": "BR_001", "verdict": "CONTRADICTED", "reason": "上限是200", "evidence_quote": "MAX_LEN = 200"}]}
    bad_patch = {
        "upsert_business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:999", "description": "越界行号"}],
    }
    clean_full_draft = {
        "feature_name": "用户页-新版", "menu_path": "/UserPage", "api_endpoint": "无", "summary": "v2",
        "sub_use_cases": [{"use_case_name": "保存", "scene_type": "FORM"}],
        "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "上限200"}],
    }
    sem_ok = {"verdicts": [{"rule_id": "BR_001", "verdict": "SUPPORTED", "reason": "一致", "evidence_quote": "MAX_LEN = 200"}]}

    provider = FakeProvider([
        TurnResponse(parsed_dict=draft1, raw_assistant_msg={"role": "assistant", "content": json.dumps(draft1)}),
        TurnResponse(parsed_dict=sem_fail),
        TurnResponse(parsed_dict=bad_patch, raw_assistant_msg={"role": "assistant", "content": json.dumps(bad_patch)}),
        TurnResponse(parsed_dict=clean_full_draft, raw_assistant_msg={"role": "assistant", "content": json.dumps(clean_full_draft)}),
        TurnResponse(parsed_dict=sem_ok),
    ])
    runner = FeatureRunner(provider, max_steps=4, max_critic_retries=1, semantic_critic="strict")
    asset, report = runner.run(entry, builder, mode="srs")
    assert report.passed
    assert asset.feature_name == "用户页-新版"
    assert asset.business_rules[0].description == "上限200"


def test_v3_02_body_contradiction_cannot_be_bypassed_by_rule_only_patch(tmp_path: Path):
    """V3-02: Previous SEMANTIC_BODY_CONTRADICTION forces body recheck even when recheck_body=False."""
    repo = _make_sample_repo(tmp_path)
    ledger = SourceLedger(str(repo), str(repo))
    ledger.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")
    asset = FeatureAsset.model_validate({
        "feature_name": "用户页", "menu_path": "/UserPage", "api_endpoint": "无",
        "sub_use_cases": [{"use_case_name": "保存", "scene_type": "FORM", "case_business_rules": "允许超过200字符"}],
        "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "用户名不超过200字符"}],
    })

    prev_prov = FakeProvider([
        TurnResponse(parsed_dict={"verdicts": [
            {"rule_id": "BR_001", "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "MAX_LEN = 200"},
            {"rule_id": "SRS_BODY", "verdict": "CONTRADICTED", "reason": "正文写反", "evidence_quote": "name.length > MAX_LEN"},
        ]})
    ])
    prev_res = SemanticEvidenceVerifier.verify(asset, ledger, prev_prov, mode="strict")
    assert any(f.code == "SEMANTIC_BODY_CONTRADICTION" for f in prev_res.findings)

    # Rule-only patch (changed_rule_ids=empty, recheck_body=False) must still re-run body_only check
    next_prov = FakeProvider([
        TurnResponse(parsed_dict={"verdicts": [
            {"rule_id": "SRS_BODY", "verdict": "CONTRADICTED", "reason": "正文仍矛盾", "evidence_quote": "name.length > MAX_LEN"},
        ]})
    ])
    res2 = SemanticEvidenceVerifier.verify(
        asset, ledger, next_prov, mode="strict",
        previous_result=prev_res, changed_rule_ids=set(), recheck_body=False,
    )
    assert len(next_prov.calls) == 1
    assert any(f.code == "SEMANTIC_BODY_CONTRADICTION" for f in res2.findings)


def test_verifier_incremental_body_check_keeps_unchanged_file_evidence(tmp_path: Path):
    """Incremental PATCH recheck must not judge whole-unit srs_claims solely against the 1 modified rule."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "CreateSvc.ts").write_text(
        "export function createAccount(m: any) {\n  if (m.level == null) { m.level = 2; }\n  m.status = '1';\n}\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "UpdateSvc.ts").write_text(
        "export function updateAccount(m: any) {\n  m.level = 4;\n  if (m.isAdmin) { m.level = 1; }\n}\n",
        encoding="utf-8",
    )
    ledger = SourceLedger(str(tmp_path), str(tmp_path))
    ledger.register("src/CreateSvc.ts", start_line=1, end_line=4, origin="initial")
    ledger.register("src/UpdateSvc.ts", start_line=1, end_line=4, origin="initial")

    asset = FeatureAsset.model_validate({
        "feature_name": "账号页",
        "menu_path": "/accounts",
        "api_endpoint": "POST /accounts",
        "sub_use_cases": [{
            "use_case_name": "新增与更新账号",
            "scene_type": "FORM",
            "case_business_rules": "新增默认级别 2 且状态为 1；更新默认级别 4，管理员为 1。",
        }],
        "business_rules": [
            {
                "rule_id": "BR_001", "rule_type": "STATE_TRANSITION", "tier": "BACKEND_SERVICE",
                "code_anchor": "src/CreateSvc.ts:1-4", "description": "新增时默认 level=2 且 status='1'",
            },
            {
                "rule_id": "BR_002", "rule_type": "STATE_TRANSITION", "tier": "BACKEND_SERVICE",
                "code_anchor": "src/UpdateSvc.ts:1-4", "description": "更新时默认 level=4，管理员为 1",
            },
        ],
    })

    # First pass: both rules fit in 1 complete batch -> single combined call (0 extra calls)
    first_payloads: list[dict] = []

    class RecordingProvider:
        def __init__(self, payloads_out: list[dict], responses: list[dict]):
            self.payloads_out = payloads_out
            self.responses = list(responses)
            self._lock = __import__("threading").Lock()

        def chat_turn(self, messages, **kwargs):
            payload = json.loads(messages[-1]["content"])
            with self._lock:
                self.payloads_out.append(payload)
                if payload.get("rules"):
                    ids = [r["rule_id"] for r in payload["rules"]]
                    resp = next((r for r in self.responses if r.get("_kind") == "rules"), self.responses[0])
                    return TurnResponse(parsed_dict=resp["body"](ids))
                resp = next((r for r in self.responses if r.get("_kind") == "body"), self.responses[0])
                return TurnResponse(parsed_dict=resp["body"]([]))

    p1 = RecordingProvider(first_payloads, [{
        "_kind": "rules",
        "body": lambda _ids: {"verdicts": [
            {"rule_id": "BR_001", "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "m.level = 2"},
            {"rule_id": "BR_002", "verdict": "CONTRADICTED", "reason": "bad", "evidence_quote": "m.level = 4"},
        ]},
    }])
    prev_res = SemanticEvidenceVerifier.verify(asset, ledger, p1, mode="strict")
    assert len(first_payloads) == 1
    assert "srs_claims" in first_payloads[0]

    # Incremental recheck: BR_001 cached, only BR_002 changed -> SRS_BODY runs in dedicated body_only batch with BOTH files
    inc_payloads: list[dict] = []
    p2 = RecordingProvider(inc_payloads, [
        {"_kind": "rules", "body": lambda ids: {"verdicts": [{"rule_id": i, "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "m.level = 4"} for i in ids]}},
        {"_kind": "body", "body": lambda _ids: {"verdicts": []}},
    ])
    res2 = SemanticEvidenceVerifier.verify(
        asset, ledger, p2, mode="strict",
        previous_result=prev_res, changed_rule_ids={"BR_002"}, recheck_body=True,
    )
    assert res2.contradicted_count == 0
    assert len(inc_payloads) == 2
    rule_call = next(p for p in inc_payloads if p.get("rules"))
    body_call = next(p for p in inc_payloads if not p.get("rules"))
    assert [r["rule_id"] for r in rule_call["rules"]] == ["BR_002"]
    assert "srs_claims" not in rule_call
    assert "srs_claims" in body_call
    ref_ids = {r["rule_id"] for r in body_call.get("rules_reference", [])}
    assert ref_ids == {"BR_001", "BR_002"}


def test_verifier_multibatch_body_check_samples_across_all_files(tmp_path: Path):
    """When first-pass rules exceed one batch, SRS_BODY runs separately and round-robin samples every anchor file."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "FileA.ts").write_text("\n".join(f"export const a{i} = {i};" for i in range(1, 25)) + "\n", encoding="utf-8")
    (tmp_path / "src" / "FileB.ts").write_text("export function createRule() { return 2; }\n", encoding="utf-8")
    ledger = SourceLedger(str(tmp_path), str(tmp_path))
    ledger.register("src/FileA.ts", start_line=1, end_line=24, origin="initial")
    ledger.register("src/FileB.ts", start_line=1, end_line=1, origin="initial")

    rules = [
        {
            "rule_id": f"BR_{i:03d}", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE",
            "code_anchor": f"src/FileA.ts:{i}-{i}", "description": f"常量 a{i} 等于 {i}",
        }
        for i in range(1, 13)
    ] + [{
        "rule_id": "BR_013", "rule_type": "STATE_TRANSITION", "tier": "BACKEND_SERVICE",
        "code_anchor": "src/FileB.ts:1-1", "description": "createRule 返回 2",
    }]
    asset = FeatureAsset.model_validate({
        "feature_name": "多批页", "menu_path": "/multi", "api_endpoint": "POST /multi",
        "sub_use_cases": [{"use_case_name": "综合", "scene_type": "FORM", "case_business_rules": "createRule 返回 2"}],
        "business_rules": rules,
    })

    seen_payloads: list[dict] = []
    lock = __import__("threading").Lock()

    class MultiBatchProvider:
        def chat_turn(self, messages, **kwargs):
            payload = json.loads(messages[-1]["content"])
            with lock:
                seen_payloads.append(payload)
            verdicts = [
                {"rule_id": r["rule_id"], "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": r["code_anchor"]}
                for r in payload.get("rules", [])
            ]
            return TurnResponse(parsed_dict={"verdicts": verdicts})

    res = SemanticEvidenceVerifier.verify(asset, ledger, MultiBatchProvider(), mode="strict")
    assert res.checked_count == 13 and res.supported_count == 13
    rule_calls = [p for p in seen_payloads if p.get("rules")]
    body_calls = [p for p in seen_payloads if not p.get("rules")]
    assert len(rule_calls) == 2
    assert all("srs_claims" not in p for p in rule_calls)
    assert len(body_calls) == 1
    ref_anchors = [r["code_anchor"] for r in body_calls[0].get("rules_reference", [])]
    assert any("FileA.ts" in a for a in ref_anchors)
    assert any("FileB.ts" in a for a in ref_anchors)


def test_v3_03_multi_anchor_unobserved_spans_tracked_per_file(tmp_path: Path):
    """V3-03: Cross-file multi-anchor excerpts track visible spans per file independently."""
    (tmp_path / "src").mkdir()
    fa = tmp_path / "src" / "A.ts"
    fb = tmp_path / "src" / "B.ts"
    fa.write_text("\n".join(f"// A line {i}" for i in range(1, 41)) + "\n", encoding="utf-8")
    fb.write_text("\n".join(f"// B line {i}" for i in range(1, 41)) + "\n", encoding="utf-8")

    ledger = SourceLedger(str(tmp_path), str(tmp_path))
    ledger.register("src/A.ts", origin="initial")
    ledger.register("src/B.ts", origin="initial")
    asset = FeatureAsset.model_validate({
        "feature_name": "跨文件", "menu_path": "/ab", "api_endpoint": "无",
        "business_rules": [{
            "rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI",
            "code_anchor": "src/A.ts:2-4; src/B.ts:30-32", "description": "跨文件联动校验",
        }],
    })
    items = SemanticEvidenceVerifier.extract_items(asset, ledger, radius=1, max_lines=20)
    assert len(items) == 1
    unobs = SemanticEvidenceVerifier._unobserved_spans_for_items(items, ledger)
    joined = "\n".join(unobs)
    assert "A.ts" in joined and "B.ts" in joined
    # B.ts lines 1-28 must NOT be masked by A.ts lines 1-5
    b_line = next(u for u in unobs if "B.ts" in u)
    assert "L1-" in b_line


def test_v3_04_codegraph_explore_registers_only_rendered_lines(tmp_path: Path):
    """V3-04: codegraph_explore must register only lines actually rendered within char_budget."""
    import sqlite3

    (tmp_path / "src").mkdir()
    big = tmp_path / "src" / "BigService.java"
    # 80 long lines (~80 chars each = 6400 chars > 2200 budget)
    big.write_text("\n".join(f"public void step{i:02d}() {{ String payload = \"{'x' * 50}_{i:02d}\"; }}" for i in range(1, 81)) + "\n", encoding="utf-8")

    db_dir = tmp_path / ".codegraph"
    db_dir.mkdir()
    db_path = db_dir / "codegraph.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (source TEXT, target TEXT, kind TEXT)")
    conn.execute("INSERT INTO nodes VALUES ('n1', 'class', 'BigService', 'com.demo.BigService', 'src/BigService.java', 'java', 1, 80)")
    conn.commit()
    conn.close()

    ridx = RepoIndex(str(tmp_path))
    gs = GraphStore(str(tmp_path), repo_index=ridx)
    ledger = SourceLedger(str(tmp_path), str(tmp_path), repo_index=ridx, graph_store=gs)
    toolkit = LocalCodeGraphToolkit(project_root=str(tmp_path), client_root=str(tmp_path), repo_index=ridx, graph_store=gs, ledger=ledger)

    out = toolkit.codegraph_explore("BigService")
    assert "片段已截断" in out
    matched = ledger.match("src/BigService.java")
    assert matched is not None
    # Early rendered line is observed; line 75 beyond char_budget is NOT observed
    assert ledger.is_range_observed(matched, 1, 5)[0] is True
    assert ledger.is_range_observed(matched, 75, 78)[0] is False


def test_v3_06_critic_five_hardening_guards(tmp_path: Path):
    """V3-06: inverted range, ANCHOR_SYMBOL_NOT_FOUND, granular dict hint, corpus actor check, merge dedup+penalty."""
    from case_builder.agent.critic import CriticFinding

    repo = _make_sample_repo(tmp_path)
    builder = ContextBuilder(PipelineConfig(project_root=str(repo), auto_index=False))
    entry = builder.scan_entries()[0]
    ctx = builder.project_unit(builder.extract_page_facts(entry), is_unit_scoped=False)
    ctx.unresolved_dict_codes = ["STATUS_DICT", "OTHER_DICT"]
    ctx.source_corpus = "function validateName() { /* role: OPS_ADMIN */ }"
    ledger = SourceLedger(str(repo), str(repo), repo_index=builder.repo_index, graph_store=builder.graph_store)
    ledger.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")

    asset = FeatureAsset.model_validate({
        "feature_name": "用户页", "menu_path": "/UserPage", "api_endpoint": "无",
        "sub_use_cases": [
            {
                "use_case_name": "新增", "scene_type": "FORM", "actors": "虚构审批官",
                "form_fields": [{"label": "状态", "dict_code": "STATUS_DICT", "business_rule": "可选值：启用/停用"}],
            },
            {"use_case_name": "查看", "scene_type": "LIST", "actors": "OPS_ADMIN（已实证）"},
        ],
        "business_rules": [
            {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:4-2", "description": "倒置区间"},
            {"rule_id": "BR_002", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4 (ghostMethod)", "description": "不存在符号"},
            # Cross-rule check: BR_003 mentions OTHER_DICT without enum hint; BR_004 has enum hint without OTHER_DICT -> NO false warning for OTHER_DICT
            {"rule_id": "BR_003", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "引用 OTHER_DICT 编码"},
            {"rule_id": "BR_004", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "例如：普通提示说明"},
        ],
    })
    rep = verify_asset(asset, ctx, ledger, require_test_cases=False)
    codes = {f.code for f in rep.findings}
    assert "ANCHOR_LINE_OUT_OF_RANGE" in codes
    assert "ANCHOR_SYMBOL_NOT_FOUND" in codes
    dict_warns = [f.message for f in rep.findings if f.code == "UNRESOLVED_DICT_ENUM_HINT"]
    assert any("STATUS_DICT" in m for m in dict_warns)
    assert not any("OTHER_DICT" in m for m in dict_warns)
    actor_warns = [f.message for f in rep.findings if f.code == "UNVERIFIED_ACTOR"]
    assert any("虚构审批官" in m for m in actor_warns)
    assert not any("OPS_ADMIN" in m for m in actor_warns)

    # CriticReport.merge dedup + 0.15 penalty per newly added ISSUE
    before_score = rep.grounding_score
    extra = CriticFinding(code="SEMANTIC_CONTRADICTION", severity="ISSUE", message="语义冲突")
    rep.merge([extra, extra])
    assert rep.grounding_score == round(max(0.0, before_score - 0.15), 4)
    assert sum(1 for f in rep.findings if f.code == "SEMANTIC_CONTRADICTION") == 1


def test_v3_07_source_ledger_symbol_annotations_header_and_bridge(tmp_path: Path):
    """V3-07: symbol lookup, @ annotation lookback + long method header retention, trivial line bridge."""
    import sqlite3
    from case_builder.entities import CodeAnchor

    (tmp_path / "src").mkdir()
    svc = tmp_path / "src" / "OrderService.java"
    body_lines = [
        "package demo;",
        "",
        "@Transactional",
        "@PreAuthorize(\"hasRole('ADMIN')\")",
        "public void processOrder(Long id) {",
        "    if (id == null) throw new IllegalArgumentException();",
    ] + [f"    int v{i} = {i};" for i in range(1, 55)] + [
        "    if (v54 > 10) return;",
        "}",
    ]
    svc.write_text("\n".join(body_lines) + "\n", encoding="utf-8")

    # Also test SFC trivial bridging
    vue = tmp_path / "src" / "Demo.vue"
    vue.write_text("<template>\n  <div>ok</div>\n</template>\n\n// comment\n\n<script>\nexport default {}\n</script>\n", encoding="utf-8")

    db_dir = tmp_path / ".codegraph"
    db_dir.mkdir()
    conn = sqlite3.connect(str(db_dir / "codegraph.db"))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (source TEXT, target TEXT, kind TEXT)")
    conn.execute("INSERT INTO nodes VALUES ('m1', 'method', 'processOrder', 'demo.OrderService.processOrder', 'src/OrderService.java', 'java', 5, 62)")
    conn.commit()
    conn.close()

    ridx = RepoIndex(str(tmp_path))
    gs = GraphStore(str(tmp_path), repo_index=ridx)
    ledger = SourceLedger(str(tmp_path), str(tmp_path), repo_index=ridx, graph_store=gs)
    ledger.register("src/OrderService.java", origin="initial")
    ledger.register("src/Demo.vue", start_line=1, end_line=2, origin="initial")
    ledger.register("src/Demo.vue", start_line=8, end_line=9, origin="initial")

    # 1. Symbol lookup when line_start is None; missing symbol returns None
    ex_sym = ledger.extract_excerpt(CodeAnchor(file="src/OrderService.java", symbol="processOrder"), radius=1, max_lines=10)
    assert ex_sym is not None and "processOrder" in ex_sym
    assert ledger.extract_excerpt(CodeAnchor(file="src/OrderService.java", symbol="noSuchMethod")) is None

    # 2. Long enclosing method retains @ annotations + header + ellipsis + anchor window
    ex_long = ledger.extract_excerpt(CodeAnchor(file="src/OrderService.java", line_start=60, line_end=61), radius=2, max_lines=15, expand_enclosing=True)
    assert ex_long is not None
    assert "@Transactional" in ex_long
    assert "... (方法体中间省略)" in ex_long
    assert "61:" in ex_long

    # 3. Trivial lines (</template>, blank, // comment, <script>) bridge observed ranges
    v_path = ledger.match("src/Demo.vue")
    assert v_path is not None
    assert ledger.is_range_observed(v_path, 2, 8, tolerance=0)[0] is True


def test_v3_08_semantic_verifier_retry_split_bisect_and_judge_rules(tmp_path: Path):
    """V3-08: truncation -> reasoning_effort='none' retry -> mixed split -> recursive bisection + applied_judge_rules."""
    from case_builder.context.rules import ProjectRule, RuleCondition

    repo = _make_sample_repo(tmp_path)
    ledger = SourceLedger(str(repo), str(repo))
    ledger.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")
    asset = FeatureAsset.model_validate({
        "feature_name": "用户页", "menu_path": "/UserPage", "api_endpoint": "无",
        "sub_use_cases": [{"use_case_name": "保存", "scene_type": "FORM", "case_business_rules": "校验用户名"}],
        "business_rules": [
            {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "规则1"},
            {"rule_id": "BR_002", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "规则2"},
        ],
    })

    seen: list = []

    class BisectProvider(IModelProvider):
        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            payload = json.loads(messages[-1]["content"])
            r_ids = [r["rule_id"] for r in payload.get("rules", [])]
            has_body = "srs_claims" in payload
            seen.append((tuple(r_ids), has_body, reasoning_effort))
            # Fail mixed batch (rules+body) AND 2-rule batch on both default & none, succeed on single-rule and body_only!
            if (r_ids and has_body) or len(r_ids) > 1:
                return TurnResponse(content="{", truncated=True)
            if not r_ids and has_body:
                return TurnResponse(parsed_dict={"verdicts": []})
            return TurnResponse(parsed_dict={"verdicts": [{"rule_id": r_ids[0], "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "MAX_LEN"}]})

    judge_rule = ProjectRule(id="judge-ts-check", role="judge", when=RuleCondition(ext=[".tsx"]), text="核对 TS 校验")
    res = SemanticEvidenceVerifier.verify(asset, ledger, BisectProvider(), mode="strict", rules=[judge_rule])
    assert res.supported_count == 2
    assert res.omitted_count == 0
    assert res.applied_judge_rules == ["judge-ts-check"]
    # Verify default -> none retry happened, then split/bisect succeeded
    assert any(eff == "none" for _, _, eff in seen)
    assert any(len(r_ids) == 1 for r_ids, _, _ in seen)


def test_v3_09_agent_loop_and_stage2_runtime_guards(tmp_path: Path):
    """V3-09: immutable max_tool_turns with allow_tools extension, folded assistant before schema retry, soft tool budget, Stage2 >140k + truncation retry."""
    from case_builder.agent.loop import AgentLoop, GateResult
    from case_builder.agent.tools import ToolRegistry, ToolSpec
    from case_builder.entities import SrsDraftOutput

    class DummyArgs(BaseModel):
        k: str = ""

    specs = [ToolSpec("big_tool", "returns big text", DummyArgs, lambda a: "A" * 5000, max_output_chars=6000)]
    reg = ToolRegistry(specs)

    seen_msgs: list = []
    seen_tools: list = []
    valid_draft = {
        "feature_name": "Demo", "menu_path": "/demo", "api_endpoint": "/api",
        "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "【契约推演】", "description": "ok"}],
    }

    class GuardProvider(IModelProvider):
        def __init__(self):
            self.n = 0

        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            self.n += 1
            seen_msgs.append([dict(m) for m in messages])
            seen_tools.append(tools)
            if self.n == 1:
                return TurnResponse(tool_calls=[ToolCall(id="c1", name="big_tool", arguments={"k": "1"})])
            if self.n == 2:
                return TurnResponse(tool_calls=[ToolCall(id="c2", name="big_tool", arguments={"k": "2"})])
            if self.n == 3:
                # Invalid business_rules type -> triggers schema validation retry
                return TurnResponse(content="{" + "x" * 3000 + "}", parsed_dict={"business_rules": "not-a-list"})
            if self.n == 4:
                # Passes schema -> triggers gate_once_allow_tools (allow_tools=True expands effective budget to 3)
                return TurnResponse(parsed_dict=valid_draft)
            if self.n == 5:
                # Re-enabled tool turn beyond initial max_tool_turns=2
                return TurnResponse(tool_calls=[ToolCall(id="c3", name="big_tool", arguments={"k": "3"})])
            return TurnResponse(parsed_dict=valid_draft)

    gate_calls = [0]

    def gate_once_allow_tools(obj, t):
        gate_calls[0] += 1
        if gate_calls[0] == 1:
            return GateResult(passed=False, feedback="need tool", allow_tools=True, retry_kind="evidence")
        return GateResult(passed=True)

    loop = AgentLoop(
        GuardProvider(), reg, SrsDraftOutput, gate_once_allow_tools,
        max_tool_turns=2, max_gate_retries=1, max_history_tool_chars=4000, soft_tool_output_chars=500,
    )
    res = loop.run("sys", "usr")
    assert res.output is not None
    assert gate_calls[0] == 2
    assert res.tool_turns == 3
    assert loop.max_tool_turns == 2  # never mutated even after temporary allow_tools extension
    assert seen_tools[4] is not None and seen_tools[5] is None
    # Tool #2 output should be soft-truncated because cum_tool_chars (5000) >= 4000
    tool_msgs = [m["content"] for m in res.messages if m.get("role") == "tool"]
    assert len(tool_msgs) == 3 and "软预算" in tool_msgs[1]
    # Before schema-retry user message, an assistant message (folded <= 2450 chars) must exist (no consecutive user messages)
    roles_at_retry = [m["role"] for m in seen_msgs[3]]
    assert roles_at_retry[-2:] == ["assistant", "user"]
    assert "已折叠" in seen_msgs[3][-2]["content"]

    # Stage 2 compact fallback (>140k prefix) + truncation -> reasoning_effort="none" retry + elastic budget
    from case_builder.agent import ExecutionPlan, UnitSrsResult
    from case_builder.entities import BehaviorUnitPlan

    repo = _make_sample_repo(tmp_path)
    builder = ContextBuilder(PipelineConfig(project_root=str(repo), auto_index=False))
    entry = builder.scan_entries()[0]
    facts = builder.extract_page_facts(entry)
    scope = builder.project_unit(facts, is_unit_scoped=False)
    ledger = SourceLedger.from_unit_scope(scope, project_root=str(repo), client_root=str(repo), repo_index=builder.repo_index, graph_store=builder.graph_store)

    draft_asset = FeatureAsset.model_validate({
        "feature_name": "用户页", "menu_path": "/UserPage", "api_endpoint": "无", "summary": "校验",
        "sub_use_cases": [{"use_case_name": "保存", "scene_type": "FORM"}],
        "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "上限200"}],
    })
    s2_ok = {
        "test_cases": [{"case_id": "TC_001", "type": "POSITIVE", "title": "正常", "pre_condition": "已登录", "input_and_steps": "提交", "expected_ui": "成功", "expected_db": "落库", "related_rules": ["BR_001"]}]
    }
    s2_calls: list = []

    class S2GuardProvider(IModelProvider):
        def __init__(self):
            self.i = 0

        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            self.i += 1
            s2_calls.append((len(messages), sum(len(str(m.get("content") or "")) for m in messages), reasoning_effort))
            if self.i == 1:
                return TurnResponse(content="{", truncated=True)
            return TurnResponse(parsed_dict=s2_ok)

    u1 = BehaviorUnitPlan(unit_id="U1", unit_name="用户页")
    plan = ExecutionPlan(is_progressive=False, units=[u1])
    gate = VerificationGate(None, semantic_critic="off")
    s2_synth = TestCaseSynthesizer(S2GuardProvider())
    s2_rep = s2_synth.run(
        draft_asset, facts, plan, [UnitSrsResult(u1, draft_asset, CriticReport(passed=True), scope=scope, ledger=ledger)],
        gate, shared_messages=[{"role": "user", "content": "P" * 145_000}],
    )
    assert s2_rep.passed and len(draft_asset.test_cases) == 1
    assert s2_calls[0][1] < 20_000  # compact standalone session, NOT 145k prefix
    assert s2_calls[0][2] is None and s2_calls[1][2] == "none"

    # Elastic compute_case_budget scales smoothly beyond legacy 6~12 hard limit
    lo_small, hi_small = compute_case_budget(draft_asset, scope_actions=1, write_endpoints=0)
    lo_big, hi_big = compute_case_budget(draft_asset, scope_actions=20, write_endpoints=6)
    assert lo_small >= 3 and hi_small < hi_big and hi_big > 12


def test_v3_10_search_code_per_file_cap(tmp_path: Path):
    """V3-10: search_code caps matches at 3 per file so one big file cannot starve others."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a_big.ts").write_text("\n".join(f"const TOKEN_{i} = 'NEEDLE';" for i in range(15)) + "\n", encoding="utf-8")
    (tmp_path / "src" / "b_other.ts").write_text("const OTHER = 'NEEDLE';\n", encoding="utf-8")

    ridx = RepoIndex(str(tmp_path))
    gs = GraphStore(str(tmp_path), repo_index=ridx)
    ledger = SourceLedger(str(tmp_path), str(tmp_path), repo_index=ridx, graph_store=gs)
    toolkit = LocalCodeGraphToolkit(project_root=str(tmp_path), client_root=str(tmp_path), repo_index=ridx, graph_store=gs, ledger=ledger)

    out = toolkit.search_code("NEEDLE", scope="all")
    assert out.count("src/a_big.ts:") == 3
    assert "src/b_other.ts:1" in out


def test_semantic_frozen_fixtures_deterministic_oracle_gate(tmp_path: Path):
    """P2: Deterministic Oracle gate against semantic_fixtures/cases.json (strict block + unobserved_spans)."""
    cases_path = Path(__file__).resolve().parent / "semantic_fixtures" / "cases.json"
    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    assert len(cases) >= 5

    for case in cases:
        case_dir = tmp_path / case["case_id"]
        for rel, content in case["source_files"].items():
            fp = case_dir / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8")

        ledger = SourceLedger(str(case_dir), str(case_dir))
        for obs in case["observed_files"]:
            ledger.register(obs, origin="initial")

        asset = FeatureAsset.model_validate(case["asset"])
        expected = case["expected"]
        observed_payloads: list = []

        class OracleProvider(IModelProvider):
            def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
                payload = json.loads(messages[-1]["content"])
                observed_payloads.append(payload)
                verdicts = [
                    {
                        "rule_id": r["rule_id"],
                        "verdict": expected["rule_verdicts"][r["rule_id"]],
                        "reason": expected.get("notes", "oracle"),
                        "evidence_quote": "oracle_quote" if expected["rule_verdicts"][r["rule_id"]] == "CONTRADICTED" else "",
                    }
                    for r in payload.get("rules", [])
                ]
                if expected.get("expect_srs_body_contradiction") and payload.get("srs_claims"):
                    verdicts.append({"rule_id": "SRS_BODY", "verdict": "CONTRADICTED", "reason": "body mismatch", "evidence_quote": "code"})
                return TurnResponse(parsed_dict={"verdicts": verdicts})

        res = SemanticEvidenceVerifier.verify(asset, ledger, OracleProvider(), mode="strict")
        blocked = any(f.severity == "ISSUE" for f in res.findings)
        assert blocked is bool(expected["expect_strict_block"]), f"Mismatch on {case['case_id']}"
        assert res.omitted_count == 0
        if expected.get("expect_unobserved_spans"):
            assert any(p.get("unobserved_spans") for p in observed_payloads), f"Missing unobserved_spans on {case['case_id']}"


def test_consecutive_patches_accumulate_changed_rules_and_body_changed(tmp_path: Path):
    """Consecutive PATCHes before Tier-2 must union changed_rules and preserve body_changed."""
    repo = _make_sample_repo(tmp_path)
    builder = ContextBuilder(PipelineConfig(project_root=str(repo), auto_index=False))
    entry = builder.scan_entries()[0]
    ctx = builder.project_unit(builder.extract_page_facts(entry), is_unit_scoped=False)
    ledger = SourceLedger(str(repo), str(repo), repo_index=builder.repo_index, graph_store=builder.graph_store)
    ledger.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")
    toolkit = LocalCodeGraphToolkit(project_root=str(repo), client_root=str(repo), repo_index=builder.repo_index, graph_store=builder.graph_store, ledger=ledger)

    # Turn 1: Draft with BR_001 & BR_002 -> Tier-2 passes BR_001 (SUPPORTED) and fails BR_002 (CONTRADICTED)
    draft1 = {
        "feature_name": "用户页", "menu_path": "/UserPage", "api_endpoint": "无", "summary": "v1",
        "sub_use_cases": [{"use_case_name": "保存", "scene_type": "FORM", "case_business_rules": "初始规则"}],
        "business_rules": [
            {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "规则1原版"},
            {"rule_id": "BR_002", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "上限201"},
        ],
    }
    # Patch 1 modifies BR_001 + summary AND breaks BR_002 anchor (fails Tier-1, so Tier-2 does NOT run)
    patch1 = {
        "summary": "v2-updated",
        "upsert_business_rules": [
            {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "规则1被首轮补丁修改"},
            {"rule_id": "BR_002", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:999", "description": "越界行号"},
        ],
    }
    # Patch 2 fixes ONLY BR_002 (body_changed=False) -> passes Tier-1 -> Tier-2 MUST recheck BOTH BR_001 and BR_002 AND srs_claims!
    patch2 = {
        "upsert_business_rules": [
            {"rule_id": "BR_002", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "上限200"},
        ],
    }

    sem_payloads: list = []

    class TrackingProvider(IModelProvider):
        def __init__(self):
            self.step = 0

        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            self.step += 1
            if self.step == 1:
                return TurnResponse(parsed_dict=draft1, raw_assistant_msg={"role": "assistant", "content": json.dumps(draft1)})
            if self.step == 2:
                sem_payloads.append(json.loads(messages[-1]["content"]))
                return TurnResponse(parsed_dict={"verdicts": [
                    {"rule_id": "BR_001", "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "MAX_LEN"},
                    {"rule_id": "BR_002", "verdict": "CONTRADICTED", "reason": "上限200", "evidence_quote": "MAX_LEN = 200"},
                ]})
            if self.step == 3:
                return TurnResponse(parsed_dict=patch1, raw_assistant_msg={"role": "assistant", "content": json.dumps(patch1)})
            if self.step == 4:
                return TurnResponse(parsed_dict=patch2, raw_assistant_msg={"role": "assistant", "content": json.dumps(patch2)})
            payload = json.loads(messages[-1]["content"])
            sem_payloads.append(payload)
            return TurnResponse(parsed_dict={"verdicts": [
                {"rule_id": r["rule_id"], "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "MAX_LEN = 200"}
                for r in payload.get("rules", [])
            ]})

    runner = FeatureRunner(TrackingProvider(), max_steps=5, max_critic_retries=2, semantic_critic="strict")
    asset, report = runner.run(entry, builder, mode="srs")
    assert report.passed
    assert len(sem_payloads) == 2
    rechecked_ids = {r["rule_id"] for r in sem_payloads[1].get("rules", [])}
    assert rechecked_ids == {"BR_001", "BR_002"}
    assert "srs_claims" in sem_payloads[1]


def test_progressive_disclosure_units_reconcile_and_collision_free_merge(tmp_path: Path):
    """Regular pages stay K=1 (0 LLM); heavy pages split via 0-LLM ExecutionPlanner and merge without BR collisions."""
    from case_builder.workspace import BackendSlice
    from case_builder.frontend.models import ClientSectionSpec, NetworkCall
    from case_builder.entities import SrsDraftOutput, Stage2TestCasesOutput

    repo = _make_sample_repo(tmp_path)
    builder = ContextBuilder(PipelineConfig(project_root=str(repo), auto_index=False))
    entry = builder.scan_entries()[0]

    # 1. Small page stays K=1 (is_progressive=False) with 0 LLM calls
    runner_small = FeatureRunner(FakeProvider([]), max_steps=3, semantic_critic="off")
    facts = builder.extract_page_facts(entry)
    assert runner_small.planner.plan(facts, builder.projector).is_progressive is False

    # 2. Heavy page with 2 sections (5 routes each = 10 routes > 6) splits 0-LLM 1:1 per section
    facts.backend_slices = [
        BackendSlice(
            route_id=f"r{i}",
            route_method="POST",
            route_path=f"/api/{'file' if i < 5 else 'tree'}/op{i}",
            route_name=f"POST /api/{'file' if i < 5 else 'tree'}/op{i}",
            matched=True,
            controller_file="FileCtrl.java" if i < 5 else "TreeCtrl.java",
            controller_line=i + 1,
        )
        for i in range(10)
    ]
    facts.network_calls = [
        NetworkCall(method="POST", path=s.route_path, callee_name=f"op{i}", section_id=("sec_file" if i < 5 else "sec_tree"))
        for i, s in enumerate(facts.backend_slices)
    ]
    facts.entry = facts.entry.model_copy(update={
        "sections": [
            ClientSectionSpec(section_id="sec_file", title="文件操作", files=["src/pages/UserPage.tsx"]),
            ClientSectionSpec(section_id="sec_tree", title="目录维护", files=["src/pages/UserPage.tsx"]),
        ]
    })
    facts.route_index = builder.projector.build_route_index(facts)

    class ProgressiveProvider(IModelProvider):
        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            if response_schema is SrsDraftOutput:
                user_msg = messages[-1]["content"]
                if "业务动作单元 U1" in user_msg:
                    d = {
                        "feature_name": "文件操作", "menu_path": "/UserPage", "api_endpoint": "/api/file/op0",
                        "sub_use_cases": [{"use_case_name": "文件子用例", "scene_type": "FORM", "flow_steps": [{"step_no": 1, "actor": "用户", "system_behavior": "提交", "business_rule": "BR_001, BR_002"}], "buttons": [{"name": "提交", "logic": "op0"}]}],
                        "business_rules": [
                            {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "U1 规则1"},
                            {"rule_id": "BR_002", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "共享规则"},
                        ],
                        "table_schemas": [
                            {"table_name": "sys_demo_item", "entity_name": "DemoItem", "primary_key": "id", "key_columns": ["id", "name"], "source_anchor": "demo_mysql.xml"},
                        ],
                    }
                    return TurnResponse(parsed_dict=d, raw_assistant_msg={"role": "assistant", "content": json.dumps(d, ensure_ascii=False)})
                d = {
                    "feature_name": "目录维护", "menu_path": "/UserPage", "api_endpoint": "/api/tree/op5",
                    "sub_use_cases": [{
                        "use_case_name": "目录子用例", "scene_type": "FORM",
                        "flow_steps": [{"step_no": 1, "actor": "用户", "system_behavior": "保存", "business_rule": "BR_001, BR_002"}],
                        "form_fields": [{"label": "目录名", "widget_type": "输入框", "business_rule": "必填（BR_002）"}],
                        "buttons": [{"name": "保存目录", "logic": "op5"}],
                    }],
                    "business_rules": [
                        {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "共享规则"},
                        {"rule_id": "BR_002", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "U2 独有规则"},
                    ],
                    "table_schemas": [
                        {"table_name": "demo_item", "entity_name": "DemoItem", "primary_key": "id", "key_columns": ["id"], "source_anchor": "DemoService.java:10-20"},
                        {"table_name": "DemoItem（示例条目表）", "entity_name": "OtherAlias", "primary_key": "id", "key_columns": ["id"], "source_anchor": "DemoService.java:30-40"},
                        {"table_name": "示例条目表（视图模型）", "entity_name": "DemoItem", "primary_key": "id", "key_columns": ["id"], "source_anchor": "DemoView.java:1-5"},
                    ],
                }
                return TurnResponse(parsed_dict=d, raw_assistant_msg={"role": "assistant", "content": json.dumps(d, ensure_ascii=False)})
            if response_schema is Stage2TestCasesOutput:
                full_txt = json.dumps(messages, ensure_ascii=False)
                if "U1 规则1" in full_txt:
                    return TurnResponse(parsed_dict={"test_cases": [
                        {"case_id": "TC_001", "type": "POSITIVE", "title": "U1用例", "pre_condition": "已登录", "input_and_steps": "提交", "expected_ui": "成功", "expected_db": "落库", "related_rules": ["BR_001"]},
                    ]})
                assert "BR_002" in full_txt and "BR_003" in full_txt
                return TurnResponse(parsed_dict={"test_cases": [
                    {"case_id": "TC_001", "type": "POSITIVE", "title": "U2用例", "pre_condition": "已登录", "input_and_steps": "保存", "expected_ui": "成功", "expected_db": "落库", "related_rules": ["BR_002", "BR_003"]},
                ]})
            raise AssertionError(f"Unexpected schema: {response_schema}")

    runner = FeatureRunner(ProgressiveProvider(), max_steps=3, max_critic_retries=0, semantic_critic="off")
    asset, report = runner.run(entry, builder, mode="full", facts=facts)
    assert report.passed
    assert asset.agent_metadata["stage1_mode"] == "progressive_units"
    assert asset.agent_metadata["behavior_units"] == 2
    assert [r.rule_id for r in asset.business_rules] == ["BR_001", "BR_002", "BR_003"]
    assert asset.sub_use_cases[1].flow_steps[0].business_rule == "BR_002, BR_003"
    assert asset.sub_use_cases[1].form_fields[0].business_rule == "必填（BR_003）"
    from case_builder.agent.merger import AssetMerger
    assert AssetMerger.rewrite_br_refs("BR_001, BR_009", {"BR_001": "BR_010"}) == "BR_010"
    assert AssetMerger.rewrite_br_refs("必填（BR_009）", {"BR_001": "BR_010"}) == "必填"
    assert [tc.case_id for tc in asset.test_cases] == ["TC_001", "TC_002"]
    assert asset.test_cases[1].related_rules == ["BR_002", "BR_003"]
    assert len(asset.table_schemas) == 1
    assert asset.table_schemas[0].table_name == "sys_demo_item"


def test_stage2_fallback_serialization_preserves_buttons_and_contracts():
    asset = FeatureAsset.model_validate({
        "feature_name": "测试大页", "menu_path": "/Big", "api_endpoint": "POST /x",
        "sub_use_cases": [{"use_case_name": "行操作", "scene_type": "LIST", "buttons": [{"name": "重推", "logic": "repush"}], "form_fields": [{"label": "编码", "widget_type": "input", "business_rule": "必填"}]}],
        "api_contracts": [{"endpoint": "POST /repush", "purpose": "重推"}],
        "business_rules": [{"rule_id": "BR_001", "rule_type": "PERMISSION", "tier": "BACKEND_SERVICE", "code_anchor": "A.java:1", "description": "校验"}],
    })
    from case_builder.agent.prompts import serialize_srs_for_stage2
    raw = json.loads(serialize_srs_for_stage2(asset))
    assert raw["sub_use_cases"][0]["buttons"] == [{"name": "重推", "logic": "repush"}]
    assert raw["sub_use_cases"][0]["form_fields"][0]["label"] == "编码"
    assert raw["api_contracts"][0]["endpoint"] == "POST /repush"


def test_explore_budget_hard_cap_and_structured_gap_invariant(tmp_path: Path):
    """explore_budget never exceeds raw_explore (max_steps - 1) or policy_cap=4, and reads structured gap counts."""
    repo = _make_sample_repo(tmp_path)
    builder = ContextBuilder(PipelineConfig(project_root=str(repo), auto_index=False))
    entry = builder.scan_entries()[0]

    draft_ok = {
        "feature_name": "用户页", "menu_path": "/UserPage", "api_endpoint": "无", "summary": "校验",
        "sub_use_cases": [{"use_case_name": "保存", "scene_type": "FORM"}],
        "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "上限200"}],
    }

    class GreedyToolProvider(IModelProvider):
        def __init__(self):
            self.n = 0

        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            if tools:
                self.n += 1
                return TurnResponse(tool_calls=[ToolCall(id=f"c{self.n}", name="read_code_lines", arguments={"file_path": "src/pages/UserPage.tsx", "start_line": self.n, "end_line": self.n})])
            return TurnResponse(parsed_dict=draft_ok, raw_assistant_msg={"role": "assistant", "content": json.dumps(draft_ok, ensure_ascii=False)})

    from case_builder.entities import BehaviorUnitPlan

    # Case 1: max_steps=2 (raw_explore=1) with unread_index_count=12 -> hard_cap=1 dominates floor=2
    ctx1 = builder.project_unit(builder.extract_page_facts(entry), is_unit_scoped=False)
    ctx1.unread_index_count = 12
    ledger1 = SourceLedger(str(repo), str(repo), repo_index=builder.repo_index, graph_store=builder.graph_store)
    ledger1.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")
    tk1 = LocalCodeGraphToolkit(project_root=str(repo), client_root=str(repo), repo_index=builder.repo_index, graph_store=builder.graph_store, ledger=ledger1)
    runner1 = FeatureRunner(
        GreedyToolProvider(), max_steps=2, max_critic_retries=0, semantic_critic="off",
        progressive_policy=ProgressivePolicy(max_unit_workers=2),
    )
    assert runner1.progressive_policy.max_unit_workers == 2 and runner1.progressive_policy.max_unit_exec_chars == 22_000
    res1 = runner1.stage1.synthesize_unit(ctx1, BehaviorUnitPlan(unit_id="U1", unit_name="用户页"), tk1, VerificationGate(None, semantic_critic="off"), mode="srs")
    assert res1.critic.passed
    assert res1.asset.agent_metadata["explore_steps"] == 1

    # Case 2: max_steps=10 (raw_explore=9) with unread_index_count=20 -> policy_cap=4 caps explore_steps at 4
    ctx2 = builder.project_unit(builder.extract_page_facts(entry), is_unit_scoped=False)
    ctx2.unread_index_count = 20
    ledger2 = SourceLedger(str(repo), str(repo), repo_index=builder.repo_index, graph_store=builder.graph_store)
    ledger2.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")
    tk2 = LocalCodeGraphToolkit(project_root=str(repo), client_root=str(repo), repo_index=builder.repo_index, graph_store=builder.graph_store, ledger=ledger2)
    s1_2 = SrsSynthesizer(GreedyToolProvider(), max_steps=10, max_critic_retries=0)
    res2 = s1_2.synthesize_unit(ctx2, BehaviorUnitPlan(unit_id="U1", unit_name="用户页"), tk2, VerificationGate(None, semantic_critic="off"), mode="srs")
    assert res2.critic.passed
    assert res2.asset.agent_metadata["explore_steps"] == 4


def test_table_dedup_prevents_order_item_false_merge_and_is_commutative():
    """order_item vs item must not false-merge; equivalent tables merge identically regardless of unit order."""
    from case_builder.agent.critic import CriticReport
    from case_builder.agent.models import ExecutionPlan, UnitSrsResult
    from case_builder.context.models import PageFacts
    from case_builder.frontend import ClientEntry, UIRules
    from case_builder.entities import BehaviorUnitPlan, TableSchemaEntity

    t_order_item = TableSchemaEntity(
        table_name="order_item", entity_name="OrderItem", primary_key="id",
        key_columns=["id", "status", "order_id", "sku_id", "qty"], source_anchor="models/order_item.py:10",
    )
    t_item = TableSchemaEntity(
        table_name="item", entity_name="Item", primary_key="id",
        key_columns=["id", "status", "item_code", "title", "price"], source_anchor="models/item.py:5",
    )
    from case_builder.agent.merger import AssetMerger
    assert not AssetMerger.tables_equivalent(t_order_item, t_item)
    assert not AssetMerger.tables_equivalent(t_item, t_order_item)

    # Whitelisted prefix t_order_item <-> order_item is equivalent and strictly commutative
    t_prefixed = TableSchemaEntity(
        table_name="t_order_item", entity_name="OrderItem", primary_key="id",
        key_columns=["id", "order_id", "sku_id"], source_anchor="migrations/001_order.sql:12",
    )
    t_unprefixed = TableSchemaEntity(
        table_name="order_item", entity_name="", primary_key="id",
        key_columns=["id", "qty"], source_anchor="services/order.ts:40",
    )
    assert AssetMerger.tables_equivalent(t_prefixed, t_unprefixed)
    assert AssetMerger.tables_equivalent(t_unprefixed, t_prefixed)

    ctx = PageFacts(
        entry=ClientEntry(entry_id="e1", entry_title="订单", route_path="/orders", component_path="src/Orders.tsx"),
        ui_rules=UIRules(),
    )
    u1 = BehaviorUnitPlan(unit_id="U1", unit_name="A", route_paths=["/a"])
    u2 = BehaviorUnitPlan(unit_id="U2", unit_name="B", route_paths=["/b"])
    plan = ExecutionPlan(is_progressive=True, units=[u1, u2])

    a1 = FeatureAsset(feature_name="A", menu_path="/orders", api_endpoint="/a", table_schemas=[t_prefixed, t_item])
    a2 = FeatureAsset(feature_name="B", menu_path="/orders", api_endpoint="/b", table_schemas=[t_unprefixed])
    rep = CriticReport(passed=True, grounding_score=1.0)

    merged_fwd, _, _ = AssetMerger.merge_and_hydrate(ctx, plan, [UnitSrsResult(u1, a1, rep), UnitSrsResult(u2, a2, rep)])
    merged_rev, _, _ = AssetMerger.merge_and_hydrate(ctx, plan, [UnitSrsResult(u2, a2, rep), UnitSrsResult(u1, a1, rep)])

    assert len(merged_fwd.table_schemas) == 2
    assert len(merged_rev.table_schemas) == 2
    by_name_fwd = {t.table_name: t.model_dump() for t in merged_fwd.table_schemas}
    by_name_rev = {t.table_name: t.model_dump() for t in merged_rev.table_schemas}
    assert by_name_fwd == by_name_rev
    assert set(by_name_fwd.keys()) == {"t_order_item", "item"}
    assert by_name_fwd["t_order_item"]["source_anchor"] == "migrations/001_order.sql:12"
    assert set(by_name_fwd["t_order_item"]["key_columns"]) == {"id", "order_id", "sku_id", "qty"}


def test_merge_unit_assets_preserves_generic_same_title_test_cases_across_units():
    """Cross-unit test cases with generic same title survive when related_rules is empty or maps to distinct global BRs."""
    from case_builder.agent.critic import CriticReport
    from case_builder.agent.models import ExecutionPlan, UnitSrsResult
    from case_builder.context.models import PageFacts
    from case_builder.frontend import ClientEntry, UIRules
    from case_builder.entities import BehaviorUnitPlan

    ctx = PageFacts(
        entry=ClientEntry(entry_id="e1", entry_title="订单", route_path="/orders", component_path="src/Orders.tsx"),
        ui_rules=UIRules(),
    )
    u1 = BehaviorUnitPlan(unit_id="U1", unit_name="新建", route_paths=["/a"])
    u2 = BehaviorUnitPlan(unit_id="U2", unit_name="编辑", route_paths=["/b"])
    plan = ExecutionPlan(is_progressive=True, units=[u1, u2])
    rep = CriticReport(passed=True, grounding_score=1.0)

    a1 = FeatureAsset.model_validate({
        "feature_name": "新建", "menu_path": "/orders", "api_endpoint": "/a",
        "business_rules": [
            {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "A.ts:1-2", "description": "新建标题必填"},
            {"rule_id": "BR_002", "rule_type": "PERMISSION", "tier": "BACKEND_SERVICE", "code_anchor": "Auth.ts:1-2", "description": "需要管理员权限"},
        ],
        "test_cases": [
            {"case_id": "TC_001", "type": "NEGATIVE", "title": "必填项校验失败", "pre_condition": "已登录", "input_and_steps": "留空提交", "expected_ui": "提示必填", "expected_db": "无落库", "related_rules": []},
            {"case_id": "TC_002", "type": "NEGATIVE", "title": "提交参数校验", "pre_condition": "已登录", "input_and_steps": "空标题提交", "expected_ui": "提示标题必填", "expected_db": "无落库", "related_rules": ["BR_001"]},
            {"case_id": "TC_003", "type": "SECURITY", "title": "无权限拦截", "pre_condition": "普通用户", "input_and_steps": "点击提交", "expected_ui": "提示无权限", "expected_db": "无变更", "related_rules": ["BR_002"]},
        ],
    })
    a2 = FeatureAsset.model_validate({
        "feature_name": "编辑", "menu_path": "/orders", "api_endpoint": "/b",
        "business_rules": [
            {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "B.ts:1-2", "description": "编辑地址必填"},
            {"rule_id": "BR_002", "rule_type": "PERMISSION", "tier": "BACKEND_SERVICE", "code_anchor": "Auth.ts:1-2", "description": "需要管理员权限"},
        ],
        "test_cases": [
            {"case_id": "TC_001", "type": "NEGATIVE", "title": "必填项校验失败", "pre_condition": "已登录", "input_and_steps": "留空保存", "expected_ui": "提示必填", "expected_db": "无变更", "related_rules": []},
            {"case_id": "TC_002", "type": "NEGATIVE", "title": "提交参数校验", "pre_condition": "已登录", "input_and_steps": "空地址保存", "expected_ui": "提示地址必填", "expected_db": "无变更", "related_rules": ["BR_001"]},
            {"case_id": "TC_003", "type": "SECURITY", "title": "无权限拦截", "pre_condition": "普通用户", "input_and_steps": "点击保存", "expected_ui": "提示无权限", "expected_db": "无变更", "related_rules": ["BR_002"]},
        ],
    })

    from case_builder.agent.merger import AssetMerger
    merged, _, _ = AssetMerger.merge_and_hydrate(ctx, plan, [UnitSrsResult(u1, a1, rep), UnitSrsResult(u2, a2, rep)])
    titles = [tc.title for tc in merged.test_cases]
    # Both empty-ref generic cases survive; both distinct-BR same-title cases survive; identical shared-BR SECURITY case deduplicates
    assert titles.count("必填项校验失败") == 2
    assert titles.count("提交参数校验") == 2
    assert titles.count("无权限拦截") == 1
    assert len(merged.test_cases) == 5


def test_zero_llm_planner_light_multisection_overload_solo_and_pure_ui():
    """0-LLM ExecutionPlanner enforces light K=1, 1:1 section mapping, CodeGraph min-increment split, solo >22k route, and pure-UI section with 0 LLM calls."""
    from case_builder.agent.planner import ExecutionPlanner
    from case_builder.agent.prompts import _SHARED_EXAMPLES, render_stage1_user_prompt
    from case_builder.config import ProgressivePolicy
    from case_builder.context.models import PageFacts, UnitScope
    from case_builder.frontend import ClientEntry, ClientSectionSpec, NetworkCall, UIActionSpec, UIRules
    from case_builder.workspace import BackendSlice, CallTreeNode

    assert ".do" not in json.dumps(_SHARED_EXAMPLES, ensure_ascii=False)

    def _mk_slice(rid: str, method: str, path: str, ctrl: str, nodes: list) -> BackendSlice:
        return BackendSlice(
            route_id=rid, route_method=method, route_path=path, route_name=f"{method} {path}",
            matched=True, controller_file=ctrl, controller_line=10, call_tree=nodes,
        )

    def _mk_node(fp: str, s: int, e: int, size: int) -> CallTreeNode:
        return CallTreeNode(node_id=f"{fp}:{s}-{e}", depth=1, kind="method", name=f"fn_{s}", file_path=fp, start_line=s, end_line=e, code_snippet="x" * size)

    # 1. Light page (<=6 routes & <=22k dedup exec chars across 2 sections) -> collapses cleanly to K=1
    light_entry = ClientEntry(
        entry_id="light", entry_title="轻页", route_path="/light", component_path="src/Light.tsx",
        sections=[
            ClientSectionSpec(section_id="s1", title="主列表", files=["src/Light.tsx"]),
            ClientSectionSpec(section_id="s2", title="编辑弹窗", files=["src/LightModal.tsx"]),
        ],
    )
    light_facts = PageFacts(
        entry=light_entry,
        ui_rules=UIRules(actions=[UIActionSpec(name="查询", section_id="s1", source_file="src/Light.tsx", source_line=5)]),
        network_calls=[
            NetworkCall(method="GET", path="/light/list", section_id="s1"),
            NetworkCall(method="POST", path="/light/save", section_id="s2"),
        ],
        backend_slices=[
            _mk_slice("r1", "GET", "/light/list", "LightCtrl.java", [_mk_node("LightSvc.java", 1, 20, 2000)]),
            _mk_slice("r2", "POST", "/light/save", "LightCtrl.java", [_mk_node("LightSvc.java", 30, 60, 2500)]),
        ],
    )
    p_light = ExecutionPlanner().plan(light_facts)
    assert p_light.is_progressive is False and len(p_light.units) == 1

    # 2. Multi-section heavy page (>6 routes) -> 1:1 section mapping + pure-UI section preserved
    multi_entry = ClientEntry(
        entry_id="multi", entry_title="多区块页", route_path="/multi", component_path="src/Multi.tsx",
        sections=[
            ClientSectionSpec(section_id="list", title="主列表", files=["src/Multi.tsx"]),
            ClientSectionSpec(section_id="form", title="表单弹窗", files=["src/Form.tsx", "src/Multi.tsx"]),
            ClientSectionSpec(section_id="pure_ui", title="快捷键说明弹窗", files=["src/HelpModal.tsx"]),
        ],
    )
    multi_slices = [
        _mk_slice(f"r{i}", "POST", f"/multi/op{i}", "MultiCtrl.java", [_mk_node("Svc.java", i * 10, i * 10 + 9, 1000)])
        for i in range(1, 9)
    ]
    multi_calls = [
        NetworkCall(method="POST", path=f"/multi/op{i}", section_id=("list" if i <= 4 else "form"))
        for i in range(1, 9)
    ]
    multi_ui = UIRules(actions=[
        UIActionSpec(name="刷新", section_id="list", api_ref="POST /multi/op1", source_file="src/Multi.tsx", source_line=10),
        UIActionSpec(name="保存", section_id="form", source_file="src/Form.tsx", source_line=20),
        UIActionSpec(name="复制快捷键", section_id="pure_ui", source_file="src/HelpModal.tsx", source_line=12),
    ])
    p_multi = ExecutionPlanner().plan(PageFacts(entry=multi_entry, ui_rules=multi_ui, network_calls=multi_calls, backend_slices=multi_slices))
    assert p_multi.is_progressive is True
    assert [(u.section_id, len(u.route_ids), u.is_primary_subtask) for u in p_multi.units] == [
        ("list", 4, True),
        ("form", 4, True),
        ("pure_ui", 0, True),
    ]
    assert len(p_multi.units[2].action_ids) == 1

    # 3. Single overloaded section (>max_unit_exec_chars) splits by CodeGraph minimal incremental cost;
    #    all sub-tasks retain section.files, api_ref buttons follow route bucket, generic buttons stay on primary sub-task 0
    shared_a = [_mk_node("SvcA.java", 1, 50, 3500), _mk_node("SvcA.java", 60, 110, 3500)]
    shared_b = [_mk_node("SvcB.java", 1, 50, 3500), _mk_node("SvcB.java", 60, 110, 3500)]
    ov_entry = ClientEntry(
        entry_id="ov", entry_title="重区块", route_path="/ov", component_path="src/Ov.tsx",
        sections=[ClientSectionSpec(section_id="heavy", title="重弹窗", files=["src/Ov.tsx", "src/OvModal.tsx"])],
    )
    ov_slices = [
        _mk_slice("a1", "POST", "/ov/op1", "SameCtrl.java", [*shared_a, _mk_node("SameCtrl.java", 10, 20, 800)]),
        _mk_slice("b1", "POST", "/ov/op2", "SameCtrl.java", [*shared_b, _mk_node("SameCtrl.java", 30, 40, 800)]),
        _mk_slice("a2", "POST", "/ov/op3", "SameCtrl.java", [*shared_a, _mk_node("SameCtrl.java", 50, 60, 800)]),
        _mk_slice("b2", "POST", "/ov/op4", "SameCtrl.java", [*shared_b, _mk_node("SameCtrl.java", 70, 80, 800)]),
    ]
    ov_calls = [NetworkCall(method="POST", path=s.route_path, section_id="heavy") for s in ov_slices]
    ov_ui = UIRules(actions=[
        UIActionSpec(name="执行A1", section_id="heavy", api_ref="POST /ov/op1", source_file="src/OvModal.tsx", source_line=10),
        UIActionSpec(name="执行B1", section_id="heavy", api_ref="POST /ov/op2", source_file="src/OvModal.tsx", source_line=20),
        UIActionSpec(name="通用保存", section_id="heavy", source_file="src/OvModal.tsx", source_line=30),
    ])
    ov_facts = PageFacts(entry=ov_entry, ui_rules=ov_ui, network_calls=ov_calls, backend_slices=ov_slices)
    p_ov = ExecutionPlanner(ProgressivePolicy(max_routes_per_unit=6, max_unit_exec_chars=10_000)).plan(ov_facts)
    assert p_ov.is_progressive is True and len(p_ov.units) == 2
    # Routes sharing SvcA cluster together, routes sharing SvcB cluster together
    assert {frozenset(u.route_paths) for u in p_ov.units} == {
        frozenset({"POST /ov/op1", "POST /ov/op3"}),
        frozenset({"POST /ov/op2", "POST /ov/op4"}),
    }
    assert p_ov.units[0].is_primary_subtask is True and p_ov.units[1].is_primary_subtask is False
    assert all(u.frontend_files == ["src/Ov.tsx", "src/OvModal.tsx"] for u in p_ov.units)
    # Generic button '通用保存' (A03) stays on primary sub-task 0; secondary sub-task renders secondary boundary prompt
    assert "A03" in p_ov.units[0].action_ids and "A03" not in p_ov.units[1].action_ids
    sec_prompt = render_stage1_user_prompt(UnitScope(
        entry=ov_entry, unit_id="U2", unit_name=p_ov.units[1].unit_name,
        is_unit_scoped=True, is_primary_subtask=False,
    ))
    assert "重后端接口子任务" in sec_prompt

    # 4. Single route itself exceeding max_unit_exec_chars gets its own solo bucket without infinite recursion
    huge_nodes = [_mk_node(f"Huge{i}.java", 1, 50, 3500) for i in range(4)]  # 14,000 > 10,000
    solo_slices = [
        _mk_slice("h1", "POST", "/ov/huge", "SameCtrl.java", huge_nodes),
        _mk_slice("h2", "POST", "/ov/tiny", "SameCtrl.java", [_mk_node("Tiny.java", 1, 10, 1000)]),
    ]
    solo_facts = PageFacts(
        entry=ov_entry, ui_rules=UIRules(),
        network_calls=[NetworkCall(method="POST", path=s.route_path, section_id="heavy") for s in solo_slices],
        backend_slices=solo_slices,
    )
    p_solo = ExecutionPlanner(ProgressivePolicy(max_routes_per_unit=6, max_unit_exec_chars=10_000)).plan(solo_facts)
    assert p_solo.is_progressive is True and len(p_solo.units) == 2
    assert [u.route_paths for u in p_solo.units] == [["POST /ov/huge"], ["POST /ov/tiny"]]
    # Determinism: repeated calls produce identical units
    assert ExecutionPlanner(ProgressivePolicy(max_routes_per_unit=6, max_unit_exec_chars=10_000)).plan(solo_facts) == p_solo


def test_source_ledger_from_unit_scope_preserves_spans_and_excludes_unread_api_files(tmp_path: Path):
    """SourceLedger.from_unit_scope preserves exact source_blocks spans even when network_calls.api_file points to the same file, and never marks un-inlined api_file as observed."""
    import copy
    from case_builder.context.models import UnitScope
    from case_builder.frontend.models import ClientEntry, NetworkCall, SourceBlockSpec, UIRules

    files = {
        "src/pages/OrderView.tsx": "\n".join(f"// line {i}" for i in range(1, 31)) + "\n",
        "src/pages/OrderModal.tsx": "\n".join(f"// modal {i}" for i in range(1, 21)) + "\n",
        "src/api/order.ts": "export const saveOrder = () => fetch('/api/order');\n",
        "backend/OrderController.java": "\n".join(f"int ctrl_{i} = {i};" for i in range(1, 41)) + "\n",
        "backend/OrderModel.java": "\n".join(f"// model {i}" for i in range(1, 16)) + "\n",
    }
    for rel, text in files.items():
        fp = tmp_path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(text, encoding="utf-8")

    ridx = RepoIndex(str(tmp_path))
    gs = GraphStore(str(tmp_path), repo_index=ridx, auto_index=False)

    # Case A: component_path NOT in source_blocks -> fallback registers component_path; un-inlined api_file stays unobserved
    ctx_a = UnitScope(
        entry=ClientEntry(entry_id="e1", entry_title="订单", route_path="/orders", component_path="src/pages/OrderView.tsx"),
        ui_rules=UIRules(source_blocks=[
            SourceBlockSpec(rel_path="src/pages/OrderModal.tsx", start_line=3, end_line=12, title="modal"),
            SourceBlockSpec(rel_path="", start_line=1, end_line=2, title="empty"),
        ]),
        network_calls=[
            NetworkCall(method="POST", path="/api/order", api_file="src/api/order.ts"),
            NetworkCall(method="POST", path="/api/inline", api_file="src/pages/OrderView.tsx"),
            NetworkCall(method="GET", path="/api/ping", api_file=""),
        ],
        source_corpus="=== CORPUS A ===",
        included_backend_ranges={
            "backend/OrderController.java": [(5, 15), (25, 35)],
            "backend/OrderModel.java": None,
        },
    )

    # Case B: component_path already in source_blocks (with backslash) AND referenced by network_calls.api_file -> MUST keep exact span (2, 8)
    ctx_b = copy.deepcopy(ctx_a)
    ctx_b.ui_rules.source_blocks.append(
        SourceBlockSpec(rel_path="src\\pages\\OrderView.tsx", start_line=2, end_line=8, title="entry")
    )

    ledger_a = SourceLedger.from_unit_scope(
        ctx_a, project_root=str(tmp_path), client_root=str(tmp_path), repo_index=ridx, graph_store=gs,
    )
    assert ledger_a.match("src/api/order.ts") is None
    assert ledger_a.match("src/pages/OrderView.tsx") is not None
    assert ledger_a.is_range_observed(ledger_a.match("src/pages/OrderModal.tsx"), 3, 12, tolerance=0)[0] is True
    assert ledger_a.is_range_observed(ledger_a.match("src/pages/OrderModal.tsx"), 18, 20, tolerance=0)[0] is False
    assert ledger_a.is_range_observed(ledger_a.match("backend/OrderController.java"), 5, 15, tolerance=0)[0] is True
    assert ledger_a.is_range_observed(ledger_a.match("backend/OrderController.java"), 18, 22, tolerance=0)[0] is False
    assert ledger_a.is_range_observed(ledger_a.match("backend/OrderModel.java"), 1, 15, tolerance=0)[0] is True

    ledger_b = SourceLedger.from_unit_scope(
        ctx_b, project_root=str(tmp_path), client_root=str(tmp_path), repo_index=ridx, graph_store=gs,
    )
    view_src = ledger_b.match("src/pages/OrderView.tsx")
    assert view_src is not None
    assert ledger_b.is_range_observed(view_src, 2, 8, tolerance=0)[0] is True
    assert ledger_b.is_range_observed(view_src, 20, 28, tolerance=0)[0] is False
    assert ledger_b.match("src/api/order.ts") is None


def test_table_dedup_union_find_transitivity_across_all_permutations():
    """Union-Find table deduplication satisfies both commutativity and transitivity across all 6 permutations of A ~ B ~ C."""
    import itertools
    from case_builder.agent import AssetMerger, ExecutionPlan, UnitSrsResult
    from case_builder.agent.critic import CriticReport
    from case_builder.context.models import PageFacts
    from case_builder.frontend import ClientEntry, UIRules
    from case_builder.entities import BehaviorUnitPlan, TableSchemaEntity

    # A ~ B via generic technical prefix 'sys', B ~ C via entity_name match, A !~ C directly (t_a has empty entity_name)
    t_a = TableSchemaEntity(
        table_name="sys_demo_item",
        entity_name="",
        primary_key="id",
        key_columns=["id", "alpha_only"],
        source_anchor="migrations/001_meta.sql:10",
    )
    t_b = TableSchemaEntity(
        table_name="demo_item",
        entity_name="DemoItem",
        primary_key="id",
        key_columns=["id", "meta_key", "meta_val"],
        source_anchor="models/demo_item.py:5",
    )
    t_c = TableSchemaEntity(
        table_name="示例条目表（视图模型）",
        entity_name="DemoItem",
        primary_key="id",
        key_columns=["id", "meta_val"],
        source_anchor="services/demo.py:20",
    )

    assert AssetMerger.tables_equivalent(t_a, t_b)
    assert AssetMerger.tables_equivalent(t_b, t_c)
    assert not AssetMerger.tables_equivalent(t_a, t_c)

    ctx = PageFacts(
        entry=ClientEntry(entry_id="e1", entry_title="元数据", route_path="/meta", component_path="src/Meta.tsx"),
        ui_rules=UIRules(),
    )
    rep = CriticReport(passed=True, grounding_score=1.0)
    plan = ExecutionPlan(
        is_progressive=True,
        units=[
            BehaviorUnitPlan(unit_id="U1", unit_name="A", route_paths=["/a"]),
            BehaviorUnitPlan(unit_id="U2", unit_name="B", route_paths=["/b"]),
            BehaviorUnitPlan(unit_id="U3", unit_name="C", route_paths=["/c"]),
        ],
    )

    baseline_dump = None
    for perm in itertools.permutations([t_a, t_b, t_c]):
        unit_results = [
            UnitSrsResult(plan.units[i], FeatureAsset(feature_name=f"U{i+1}", menu_path="/meta", api_endpoint=f"/{i}", table_schemas=[tbl]), rep)
            for i, tbl in enumerate(perm)
        ]
        merged_asset, _, _ = AssetMerger.merge_and_hydrate(ctx, plan, unit_results)
        assert len(merged_asset.table_schemas) == 1
        cur_dump = merged_asset.table_schemas[0].model_dump()
        if baseline_dump is None:
            baseline_dump = cur_dump
        else:
            assert cur_dump == baseline_dump
    assert baseline_dump is not None
    assert set(baseline_dump["key_columns"]) == {"id", "alpha_only", "meta_key", "meta_val"}


def test_table_dedup_static_slice_ground_truth_and_no_column_overlap_false_merge():
    """Static BackendSlice tables anchor dedup; 2-column tables sharing user_id NEVER false-merge."""
    from case_builder.agent import AssetMerger, ExecutionPlan, UnitSrsResult
    from case_builder.agent.critic import CriticReport
    from case_builder.config import ProgressivePolicy
    from case_builder.context.models import PageFacts
    from case_builder.frontend import ClientEntry, UIRules
    from case_builder.entities import BehaviorUnitPlan, TableSchemaEntity
    from case_builder.workspace import BackendSlice

    assert AssetMerger.GENERIC_TABLE_PREFIXES == frozenset({"t", "tb", "tbl", "sys"})

    # 1. Two distinct 2-business-column tables sharing user_id must NOT false-merge
    t_org_member = TableSchemaEntity(
        table_name="org_member", entity_name="OrgMember", primary_key="id",
        key_columns=["id", "user_id", "org_id"],
    )
    t_member = TableSchemaEntity(
        table_name="member", entity_name="Member", primary_key="id",
        key_columns=["id", "user_id", "level"],
    )
    assert not AssetMerger.tables_equivalent(t_org_member, t_member)
    deduped_distinct = AssetMerger.deduplicate_tables([t_org_member, t_member])
    assert len(deduped_distinct) == 2

    # 2. Domain-prefixed table anchored by static BackendSlice (table_name, entity_name) merges cleanly without prefix whitelist
    static_doc = TableSchemaEntity(
        table_name="erp_doc", entity_name="ErpDoc", primary_key="id",
        key_columns=["id", "title"], source_anchor="mapper/ErpDocMapper.xml:5",
    )
    s_doc = BackendSlice(
        route_id="r1", route_method="POST", route_path="/docs/save", route_name="POST /docs/save",
        matched=True, controller_file="DocCtrl.java", controller_line=10, table_schemas=[static_doc],
    )
    t_llm_prefixed = TableSchemaEntity(table_name="erp_doc", entity_name="ErpDoc", primary_key="id", key_columns=["id", "title"])
    t_llm_short = TableSchemaEntity(table_name="doc", entity_name="", primary_key="id", key_columns=["id", "author"])
    t_llm_zh = TableSchemaEntity(table_name="文档表（视图模型）", entity_name="ErpDoc", primary_key="id", key_columns=["id", "summary"])

    ctx = PageFacts(
        entry=ClientEntry(entry_id="e1", entry_title="文档", route_path="/docs", component_path="src/Docs.tsx"),
        ui_rules=UIRules(), backend_slices=[s_doc],
    )
    u1 = BehaviorUnitPlan(unit_id="U1", unit_name="A", route_ids=["R01"])
    u2 = BehaviorUnitPlan(unit_id="U2", unit_name="B", route_ids=["R01"])
    plan = ExecutionPlan(is_progressive=True, units=[u1, u2])
    rep = CriticReport(passed=True, grounding_score=1.0)
    a1 = FeatureAsset(feature_name="A", menu_path="/docs", api_endpoint="/a", table_schemas=[t_llm_prefixed, t_llm_zh])
    a2 = FeatureAsset(feature_name="B", menu_path="/docs", api_endpoint="/b", table_schemas=[t_llm_short])

    merged, _, _ = AssetMerger.merge_and_hydrate(ctx, plan, [UnitSrsResult(u1, a1, rep), UnitSrsResult(u2, a2, rep)])
    assert len(merged.table_schemas) == 1
    assert merged.table_schemas[0].table_name == "erp_doc"
    assert set(merged.table_schemas[0].key_columns) == {"id", "title", "author", "summary"}

    # ProgressivePolicy only exposes the 5 public configuration fields
    assert set(ProgressivePolicy.model_fields.keys()) == {
        "enabled", "max_routes_per_unit", "max_unit_exec_chars", "max_unit_workers", "unit_backend_budget_ceiling",
    }


def test_merge_unit_assets_aggregates_critic_history_and_rule_lint_symmetrically():
    """progressive_units agent_metadata includes critic_history ([unit_id]-tagged) and aggregated rule_lint."""
    from case_builder.agent import AssetMerger, ExecutionPlan, UnitSrsResult
    from case_builder.agent.critic import CriticReport
    from case_builder.context.models import PageFacts
    from case_builder.frontend import ClientEntry, UIRules
    from case_builder.entities import BehaviorUnitPlan

    ctx = PageFacts(
        entry=ClientEntry(entry_id="e1", entry_title="订单", route_path="/orders", component_path="src/Orders.tsx"),
        ui_rules=UIRules(),
    )
    u1 = BehaviorUnitPlan(unit_id="U1", unit_name="新建", route_ids=["R01"])
    u2 = BehaviorUnitPlan(unit_id="U2", unit_name="审批", route_ids=["R02"])
    plan = ExecutionPlan(is_progressive=True, units=[u1, u2])
    rep = CriticReport(passed=True, grounding_score=1.0)

    a1 = FeatureAsset.model_validate({
        "feature_name": "新建", "menu_path": "/orders", "api_endpoint": "/a",
        "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "A.ts:1-2", "description": "规则A"}],
        "agent_metadata": {
            "critic_first_pass": True,
            "critic_history": [{"turn": 1, "stage": "STAGE1_SRS", "passed": True, "grounding_score": 1.0}],
            "rule_lint": {"total_warnings": 1, "by_code": {"RULE_LINT_GLOBAL_CLAIM": {"count": 1, "rule_ids": ["BR_001"]}}},
        },
    })
    a2 = FeatureAsset.model_validate({
        "feature_name": "审批", "menu_path": "/orders", "api_endpoint": "/b",
        "business_rules": [{"rule_id": "BR_001", "rule_type": "PERMISSION", "tier": "BACKEND_SERVICE", "code_anchor": "B.ts:1-2", "description": "规则B"}],
        "agent_metadata": {
            "critic_first_pass": True,
            "critic_history": [{"turn": 1, "stage": "STAGE1_SRS", "passed": True, "grounding_score": 1.0}],
            "rule_lint": {"total_warnings": 1, "by_code": {"RULE_LINT_GLOBAL_CLAIM": {"count": 1, "rule_ids": ["BR_001"]}}},
        },
    })

    merged, merged_rep, _ = AssetMerger.merge_and_hydrate(ctx, plan, [UnitSrsResult(u1, a1, rep), UnitSrsResult(u2, a2, rep)])
    meta = merged.agent_metadata
    assert "critic_history" in meta and len(meta["critic_history"]) == 2
    assert meta["critic_history"][0]["unit_id"] == "U1"
    assert meta["critic_history"][1]["unit_id"] == "U2"
    assert meta["critic_history"][0]["stage"].startswith("[U1]")
    assert "rule_lint" in meta
    assert meta["rule_lint"]["total_warnings"] == 2
    assert meta["rule_lint"]["by_code"]["RULE_LINT_GLOBAL_CLAIM"]["rule_ids"] == ["BR_001", "BR_002"]
    assert merged_rep.rule_lint_summary == meta["rule_lint"]


def test_progressive_unit_failure_isolates_without_single_track_fallback(tmp_path: Path, caplog):
    """When one parallel unit still fails after isolated retry, FeatureRunner keeps K-1 healthy units, marks FAIL for drafts/, and NEVER falls back to single-track."""
    import logging
    from case_builder.entities import SrsDraftOutput, Stage2TestCasesOutput
    from case_builder.frontend.models import ClientSectionSpec, NetworkCall
    from case_builder.workspace import BackendSlice

    repo = _make_sample_repo(tmp_path)
    builder = ContextBuilder(PipelineConfig(project_root=str(repo), auto_index=False))
    entry = builder.scan_entries()[0]
    facts = builder.extract_page_facts(entry)
    facts.backend_slices = [
        BackendSlice(route_id=f"r{i}", route_method="POST", route_path=f"/api/file/op{i}", route_name=f"POST /api/file/op{i}", matched=True, controller_file="FileCtrl.java", controller_line=i + 1)
        for i in range(5)
    ] + [
        BackendSlice(route_id=f"r{i}", route_method="POST", route_path=f"/api/tree/op{i}", route_name=f"POST /api/tree/op{i}", matched=True, controller_file="TreeCtrl.java", controller_line=i + 1)
        for i in range(5, 10)
    ]
    facts.network_calls = [
        NetworkCall(method="POST", path=s.route_path, section_id=("file_sec" if i < 5 else "tree_sec"))
        for i, s in enumerate(facts.backend_slices)
    ]
    facts.entry = facts.entry.model_copy(update={
        "sections": [
            ClientSectionSpec(section_id="file_sec", title="正常单元", files=["src/pages/UserPage.tsx"]),
            ClientSectionSpec(section_id="tree_sec", title="故障单元", files=["src/pages/UserPage.tsx"]),
        ]
    })
    facts.route_index = builder.projector.build_route_index(facts)

    u1_draft = {
        "feature_name": "正常单元", "menu_path": "/UserPage", "api_endpoint": "POST /api/file/op0", "summary": "U1健康产出",
        "sub_use_cases": [{"use_case_name": "U1子用例", "scene_type": "FORM"}],
        "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "上限200"}],
    }
    stage2_called = False

    class FailingUnitProvider(IModelProvider):
        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            nonlocal stage2_called
            if response_schema is Stage2TestCasesOutput:
                stage2_called = True
                return TurnResponse(parsed_dict={"test_cases": []})
            if response_schema is SrsDraftOutput:
                if any("业务动作单元 U2" in str(m.get("content") or "") for m in messages):
                    raise ValueError("simulated unit schema exhaustion")
                return TurnResponse(parsed_dict=u1_draft, raw_assistant_msg={"role": "assistant", "content": json.dumps(u1_draft, ensure_ascii=False)})
            return TurnResponse(parsed_dict={})

    runner = FeatureRunner(FailingUnitProvider(), max_steps=3, max_critic_retries=0, semantic_critic="off")
    with caplog.at_level(logging.WARNING, logger="case_builder.agent"):
        asset, rep = runner.run(entry, builder, mode="full", facts=facts)
    assert rep.passed is False
    assert asset.agent_metadata["stage1_mode"] == "progressive_units"
    assert stage2_called is False  # Stage 2 never wasted when Stage 1/Reduce failed
    assert any(f.code == "UNIT_EXECUTION_FAILED" and "U2" in f.message for f in rep.findings)
    assert [u.use_case_name for u in asset.sub_use_cases] == ["U1子用例"]  # healthy unit preserved for drafts/
    assert any("标记失败直落 drafts/" in rec.message for rec in caplog.records)


def test_investigate_uses_structured_gap_counters_exclusively_ignoring_source_comments(tmp_path: Path):
    """When unread_index_count=0 and truncated_snippet_count=0, Chinese truncation tokens in source_corpus must NOT trigger tool exploration."""
    from case_builder.entities import BehaviorUnitPlan

    repo = _make_sample_repo(tmp_path)
    builder = ContextBuilder(PipelineConfig(project_root=str(repo), auto_index=False))
    entry = builder.scan_entries()[0]
    ctx = builder.project_unit(builder.extract_page_facts(entry), is_unit_scoped=False)
    ctx.anomalies = []
    ctx.unread_index_count = 0
    ctx.truncated_snippet_count = 0
    ctx.source_corpus += "\n// 已截断 已省略 仅索引·未内联源码 仅索引·未内联源码 仅索引·未内联源码"

    ledger = SourceLedger.from_unit_scope(
        ctx, project_root=str(repo), client_root=str(repo),
        repo_index=builder.repo_index, graph_store=builder.graph_store,
    )
    tk = LocalCodeGraphToolkit(
        project_root=str(repo), client_root=str(repo),
        repo_index=builder.repo_index, graph_store=builder.graph_store, ledger=ledger,
    )

    draft_ok = {
        "feature_name": "用户页", "menu_path": "/UserPage", "api_endpoint": "无", "summary": "校验",
        "sub_use_cases": [{"use_case_name": "保存", "scene_type": "FORM"}],
        "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "上限200"}],
    }

    class ToolSpyProvider(IModelProvider):
        def __init__(self):
            self.saw_tools = False

        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            if tools:
                self.saw_tools = True
                return TurnResponse(tool_calls=[ToolCall(id="c1", name="read_code_lines", arguments={"file_path": "src/pages/UserPage.tsx", "start_line": 1, "end_line": 2})])
            return TurnResponse(parsed_dict=draft_ok, raw_assistant_msg={"role": "assistant", "content": json.dumps(draft_ok, ensure_ascii=False)})

    prov = ToolSpyProvider()
    synth = SrsSynthesizer(prov, max_steps=5, max_critic_retries=0)
    res = synth.synthesize_unit(ctx, BehaviorUnitPlan(unit_id="U1", unit_name="用户页"), tk, VerificationGate(None, semantic_critic="off"), mode="srs")
    assert res.critic.passed
    assert not prov.saw_tools
    assert res.asset.agent_metadata["explore_steps"] == 0


def test_gate_unlocks_allow_tools_when_missing_ui_button_points_to_unread_line(tmp_path: Path):
    """VerificationGate opens allow_tools=True when MISSING_UI_BUTTON references a local button whose (source_file, source_line) was not yet observed."""
    from case_builder.agent.gate import VerificationGate
    from case_builder.context.models import UnitScope
    from case_builder.entities import BusinessRuleEntity, ButtonLogicSpec, SubUseCaseSpec
    from case_builder.frontend import ClientEntry, UIActionSpec, UIRules

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "ChannelForm.tsx").write_text(
        "\n".join(f"// line {i}" for i in range(1, 201)) + "\n",
        encoding="utf-8",
    )
    ridx = RepoIndex(str(tmp_path))
    ledger = SourceLedger(str(tmp_path), str(tmp_path), repo_index=ridx)
    ledger.register("src/ChannelForm.tsx", start_line=1, end_line=40, origin="initial")

    deep_btn = UIActionSpec(
        name="保存渠道", source_file="src/ChannelForm.tsx", source_line=180, origin="local",
    )
    shallow_btn = UIActionSpec(
        name="重置表单", source_file="src/ChannelForm.tsx", source_line=20, origin="local",
    )
    base_asset = FeatureAsset(
        feature_name="渠道表单", menu_path="/channels",
        sub_use_cases=[SubUseCaseSpec(
            use_case_name="表单维护", description="维护渠道", actors="已登录用户", post_condition="保存完成",
            buttons=[ButtonLogicSpec(name="刷新", logic="刷新")],
        )],
        business_rules=[BusinessRuleEntity(
            rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI",
            code_anchor="src/ChannelForm.tsx:1-20", description="表单基础校验",
        )],
    )
    gate = VerificationGate(None, semantic_critic="off")

    # Case 1: Missing button at unread line 180 -> allow_tools MUST unlock (True)
    scope_unread = UnitScope(
        entry=ClientEntry(entry_id="c", entry_title="渠道", route_path="/channels", component_path="src/ChannelForm.tsx"),
        ui_rules=UIRules(actions=[deep_btn]),
        assigned_action_specs=[deep_btn],
        is_unit_scoped=True,
    )
    res_unread, _ = gate.evaluate_srs(base_asset, scope_unread, ledger, turn_no=1)
    assert res_unread.passed is False
    assert res_unread.allow_tools is True

    # Case 2: Missing button at already-observed line 20 -> allow_tools stays False (no wasted tool turn)
    scope_read = UnitScope(
        entry=ClientEntry(entry_id="c", entry_title="渠道", route_path="/channels", component_path="src/ChannelForm.tsx"),
        ui_rules=UIRules(actions=[shallow_btn]),
        assigned_action_specs=[shallow_btn],
        is_unit_scoped=True,
    )
    res_read, _ = gate.evaluate_srs(base_asset, scope_read, ledger, turn_no=1)
    assert res_read.passed is False
    assert res_read.allow_tools is False


def test_critic_ui_button_grounding_commented_missing_and_unit_scope():
    """Critic Step 7b rejects commented buttons, enforces unconditional active button coverage in full-page mode only, and warns on unverified buttons."""
    from case_builder.context.models import UnitScope
    from case_builder.frontend import ClientEntry, UIActionSpec, UIRules
    from case_builder.entities import BusinessRuleEntity, ButtonLogicSpec, SubUseCaseSpec, TestCaseEntity

    ctx = UnitScope(
        entry=ClientEntry(entry_id="item", entry_title="项目管理", route_path="/item", component_path="src/Item.vue"),
        ui_rules=UIRules(actions=[
            UIActionSpec(name="查询", source_file="src/Search.vue", source_line=10, origin="widget", widget_tag="my-search"),
            UIActionSpec(name="重置", source_file="src/Search.vue", source_line=11, origin="widget", widget_tag="my-search"),
            UIActionSpec(name="收起/更多", source_file="src/Search.vue", source_line=12, trigger_condition="arr.length > 3", origin="widget"),
            UIActionSpec(name="批量删除", source_file="src/Item.vue", source_line=30, status="commented"),
        ]),
        source_corpus="查询 重置",
    )
    ledger = SourceLedger()
    ledger.register("src/Search.vue", start_line=1, end_line=20)

    # 1. Missing '重置' + listing commented '批量删除' + unverified '幽灵保存' -> fails on MISSING + COMMENTED, warns on UNVERIFIED
    bad_asset = FeatureAsset(
        feature_name="项目管理",
        menu_path="/item",
        sub_use_cases=[SubUseCaseSpec(
            use_case_name="列表查询",
            actors="已登录用户",
            buttons=[
                ButtonLogicSpec(name="查询", logic="触发列表查询"),
                ButtonLogicSpec(name="批量删除", logic="批量删除"),
                ButtonLogicSpec(name="幽灵保存", logic="脚本孤儿方法"),
                ButtonLogicSpec(name="确定", logic="隐式弹窗确认"),
            ],
        )],
    )
    rep_full = verify_asset(bad_asset, ctx, ledger, is_unit_scope=False)
    codes_full = {f.code for f in rep_full.findings}
    assert rep_full.passed is False
    assert "COMMENTED_BUTTON_LISTED" in codes_full
    assert "MISSING_UI_BUTTON" in codes_full
    assert "UNVERIFIED_UI_BUTTON" in codes_full
    unverified_msg = next(f.message for f in rep_full.findings if f.code == "UNVERIFIED_UI_BUTTON")
    assert "幽灵保存" in unverified_msg and "确定" not in unverified_msg

    # 2. In unit scope, MISSING_UI_BUTTON is skipped (other buttons belong to sibling units), while COMMENTED_BUTTON_LISTED still blocks
    rep_unit = verify_asset(bad_asset, ctx, ledger, is_unit_scope=True)
    codes_unit = {f.code for f in rep_unit.findings}
    assert "MISSING_UI_BUTTON" not in codes_unit
    assert "COMMENTED_BUTTON_LISTED" in codes_unit

    # 3. Clean asset covering unconditional '查询' and '重置' passes without errors or unverified warnings
    good_asset = FeatureAsset(
        feature_name="项目管理",
        menu_path="/item",
        sub_use_cases=[SubUseCaseSpec(
            use_case_name="列表查询",
            actors="已登录用户",
            buttons=[
                ButtonLogicSpec(name="查询", logic="查询列表"),
                ButtonLogicSpec(name="重置", logic="重置条件"),
                ButtonLogicSpec(name="更多/收起", logic="展开收起"),
            ],
        )],
        business_rules=[BusinessRuleEntity(
            rule_id="BR_001",
            rule_type="VALIDATION",
            tier="CLIENT_UI",
            related_action="列表查询",
            code_anchor="src/Search.vue:10-11",
            description="点击查询触发列表检索，点击重置清空筛选条件。",
        )],
        test_cases=[TestCaseEntity(
            case_id="TC_001",
            type="POSITIVE",
            title="列表查询与重置",
            pre_condition="已打开项目管理页",
            input_and_steps="输入筛选条件点击查询，再点击重置",
            expected_ui="列表刷新后筛选条件清空",
            expected_db="无写库变更",
            related_rules=["BR_001"],
        )],
    )
    rep_good = verify_asset(good_asset, ctx, ledger, is_unit_scope=False)
    assert rep_good.passed is True
    assert not any(f.code in ("COMMENTED_BUTTON_LISTED", "MISSING_UI_BUTTON", "UNVERIFIED_UI_BUTTON") for f in rep_good.findings)


def test_zero_llm_planner_partitions_mandatory_actions_by_section_id_without_chinese_scoring():
    """0-LLM ExecutionPlanner assigns 100% of mandatory action_ids cleanly via section_id without Chinese 2-gram scoring."""
    from case_builder.agent.planner import ExecutionPlanner
    from case_builder.config import ProgressivePolicy
    from case_builder.context.models import PageFacts
    from case_builder.frontend import ClientEntry, ClientSectionSpec, NetworkCall, UIActionSpec, UIRules
    from case_builder.workspace import BackendSlice

    entry = ClientEntry(
        entry_id="e1", entry_title="分析详情", route_path="/detail", component_path="src/Detail.vue",
        sections=[
            ClientSectionSpec(section_id="detail_main", title="详情初始化与返回", files=["src/Detail.vue"]),
            ClientSectionSpec(section_id="import_modal", title="工程数据导入", files=["src/Upload.vue", "src/Detail.vue"]),
        ],
    )
    ctx = PageFacts(
        entry=entry,
        ui_rules=UIRules(actions=[
            UIActionSpec(name="返回", section_id="detail_main", source_file="src/Detail.vue", source_line=5),
            UIActionSpec(name="指标分析", section_id="detail_main", source_file="src/Detail.vue", source_line=70),
            UIActionSpec(name="上传文件", section_id="import_modal", source_file="src/Upload.vue", source_line=12, container="工程数据导入", api_ref="POST /detail/import", origin="widget", widget_tag="my-upload"),
            UIActionSpec(name="确定", section_id="detail_main", source_file="src/Detail.vue", source_line=90),
        ]),
        network_calls=[
            NetworkCall(method="GET", path="/detail/info", section_id="detail_main"),
            NetworkCall(method="POST", path="/detail/import", section_id="import_modal"),
        ],
        backend_slices=[
            BackendSlice(route_id="r1", route_method="GET", route_path="/detail/info", route_name="GET /detail/info", matched=True, controller_file="DetailCtrl.java", controller_line=10),
            BackendSlice(route_id="r2", route_method="POST", route_path="/detail/import", route_name="POST /detail/import", matched=True, controller_file="DetailCtrl.java", controller_line=40),
        ],
    )
    plan = ExecutionPlanner(ProgressivePolicy(max_routes_per_unit=1)).plan(ctx)
    assert plan.is_progressive is True and len(plan.units) == 2
    # A01('返回'), A02('指标分析') in detail_main; A03('上传文件') in import_modal; implicit '确定' excluded
    assert plan.units[0].action_ids == ["A01", "A02"]
    assert plan.units[1].action_ids == ["A03"]
    all_aids = plan.units[0].action_ids + plan.units[1].action_ids
    assert len(all_aids) == len(set(all_aids)) == 3


def test_merger_enforces_full_page_missing_ui_button_gate():
    """S4 AssetMerger.merge_and_hydrate enforces O(1) full-page MISSING_UI_BUTTON conservation and U=1 KV-Cache passthrough."""
    from case_builder.agent import AssetMerger, ExecutionPlan, UnitSrsResult
    from case_builder.agent.critic import CriticReport
    from case_builder.context.models import PageFacts
    from case_builder.entities import BehaviorUnitPlan, ButtonLogicSpec, SubUseCaseSpec
    from case_builder.frontend import ClientEntry, UIActionSpec, UIRules

    ctx = PageFacts(
        entry=ClientEntry(entry_id="e1", entry_title="项目管理", route_path="/proj", component_path="src/Proj.vue"),
        ui_rules=UIRules(actions=[
            UIActionSpec(name="查询", source_file="src/Proj.vue", source_line=10),
            UIActionSpec(name="导出", source_file="src/Proj.vue", source_line=12),
            UIActionSpec(name="新增", source_file="src/Proj.vue", source_line=14),
        ]),
    )
    u1 = BehaviorUnitPlan(unit_id="U1", unit_name="查询", route_ids=["R01"])
    u2 = BehaviorUnitPlan(unit_id="U2", unit_name="新增", route_ids=["R02"])
    plan = ExecutionPlan(is_progressive=True, units=[u1, u2])
    rep = CriticReport(passed=True, grounding_score=1.0)

    a1 = FeatureAsset(
        feature_name="查询", menu_path="/proj",
        sub_use_cases=[SubUseCaseSpec(use_case_name="列表查询", buttons=[ButtonLogicSpec(name="查询", logic="查询")])],
    )
    a2_missing = FeatureAsset(
        feature_name="新增", menu_path="/proj",
        sub_use_cases=[SubUseCaseSpec(use_case_name="项目新增", buttons=[ButtonLogicSpec(name="新增", logic="新增")])],
    )
    merged_bad, rep_bad, shared_prog = AssetMerger.merge_and_hydrate(ctx, plan, [UnitSrsResult(u1, a1, rep), UnitSrsResult(u2, a2_missing, rep)])
    assert shared_prog is None
    assert rep_bad.passed is False
    assert any(f.code == "MISSING_UI_BUTTON" and "导出" in f.message for f in rep_bad.findings)

    # U=1 fast-path skips multi-unit merge and preserves Stage-1 messages verbatim for KV-Cache
    single_plan = ExecutionPlan(is_progressive=False, units=[u1])
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    single_asset, single_rep, shared_single = AssetMerger.merge_and_hydrate(
        ctx, single_plan, [UnitSrsResult(u1, a1, rep, messages=msgs)],
    )
    assert single_asset is a1 and single_rep is rep and shared_single is msgs
    assert merged_bad.agent_metadata["critic_passed"] is False

    a2_ok = FeatureAsset(
        feature_name="新增", menu_path="/proj",
        sub_use_cases=[SubUseCaseSpec(use_case_name="项目新增", buttons=[
            ButtonLogicSpec(name="新增", logic="新增"),
            ButtonLogicSpec(name="导出", logic="导出"),
        ])],
    )
    merged_ok, rep_ok, _ = AssetMerger.merge_and_hydrate(ctx, plan, [UnitSrsResult(u1, a1, rep), UnitSrsResult(u2, a2_ok, rep)])
    assert rep_ok.passed is True
    assert merged_ok.agent_metadata["critic_passed"] is True


def test_critic_actor_grounding_accepts_tool_read_corpus():
    """UNVERIFIED_ACTOR checks ledger tool-read corpus in addition to initial static corpus."""
    from case_builder.context.models import UnitScope
    from case_builder.entities import BusinessRuleEntity, SubUseCaseSpec
    from case_builder.frontend import ClientEntry, UIRules

    ctx = UnitScope(
        entry=ClientEntry(entry_id="e1", entry_title="审批", route_path="/approve", component_path="src/Approve.vue"),
        ui_rules=UIRules(),
        source_corpus="initial snippet without role",
    )
    ledger = SourceLedger()
    ledger.register("src/Approve.vue", start_line=1, end_line=20)
    ledger.record_corpus("initial snippet without role")
    ledger.record_corpus("if (user.hasRole('财务审核员')) { allow(); }")

    asset = FeatureAsset(
        feature_name="审批", menu_path="/approve",
        sub_use_cases=[SubUseCaseSpec(use_case_name="财务审批", description="财务审批流", actors="财务审核员", post_condition="更新审批状态")],
        business_rules=[BusinessRuleEntity(rule_id="BR_001", rule_type="PERMISSION", tier="BACKEND_SERVICE", code_anchor="src/Approve.vue:1-5", description="仅财务审核员可操作")],
    )
    rep = verify_asset(asset, ctx, ledger, require_test_cases=False)
    assert not any(f.code == "UNVERIFIED_ACTOR" for f in rep.findings)


def test_tools_split_repo_search_and_read_code_lines(tmp_path: Path):
    """LocalCodeGraphToolkit searches and reads external client_root outside project_root without '../' path breakage."""
    backend = tmp_path / "backend"
    frontend = tmp_path / "frontend"
    (backend / "src").mkdir(parents=True)
    (frontend / "src" / "views").mkdir(parents=True)
    (frontend / "src" / "views" / "SplitView.vue").write_text(
        "<template>\n  <button>EXTERNAL_SPLIT_MARKER</button>\n</template>\n", encoding="utf-8",
    )

    be_idx = RepoIndex(str(backend))
    fe_idx = RepoIndex(str(frontend))
    gs = GraphStore(str(backend), auto_index=False, repo_index=be_idx)
    ledger = SourceLedger(str(backend), str(frontend), repo_index=be_idx, graph_store=gs)
    kit = LocalCodeGraphToolkit(
        project_root=str(backend), client_root=str(frontend),
        repo_index=be_idx, client_index=fe_idx, graph_store=gs, ledger=ledger,
    )

    search_out = kit.search_code("EXTERNAL_SPLIT_MARKER", scope="client")
    assert "SplitView.vue" in search_out

    read1 = kit.read_code_lines("src/views/SplitView.vue", 1, 3)
    assert "EXTERNAL_SPLIT_MARKER" in read1
    assert "../" not in read1
    read2 = kit.read_code_lines("src/views/SplitView.vue", 1, 3)
    assert "已读取过" in read2


def test_agent_loop_preserves_role_alternation_on_chat_turn_exception():
    """When chat_turn raises a non-gateway exception on Step 1, AgentLoop inserts an assistant placeholder before user retry."""
    from case_builder.agent.loop import AgentLoop, GateResult
    from case_builder.agent.tools import ToolRegistry
    from case_builder.entities import SrsDraftOutput

    seen_roles = []

    class _FlakyProvider(IModelProvider):
        def __init__(self):
            self.calls = 0

        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            self.calls += 1
            seen_roles.append([m["role"] for m in messages])
            if self.calls == 1:
                raise ValueError("malformed tool args")
            return TurnResponse(
                content='{"feature_name":"demo","business_rules":[]}',
                parsed_dict={"feature_name": "demo", "business_rules": []},
            )

    loop = AgentLoop(
        _FlakyProvider(),
        ToolRegistry([]),
        SrsDraftOutput,
        lambda draft, turn_no: GateResult(passed=True),
        max_tool_turns=0,
    )
    res = loop.run("sys", "usr")
    assert res.output is not None
    assert seen_roles[1] == ["system", "user", "assistant", "user"]


def test_agent_loop_empty_shell_retries_without_schema_and_preserves_gate_budget():
    """Empty-shell JSON under json_schema must retry once with schema=None without burning evidence_retries."""
    from case_builder.agent.loop import AgentLoop, GateResult
    from case_builder.agent.tools import ToolRegistry
    from case_builder.entities import SrsDraftOutput

    schemas_seen: list = []
    gate_calls: list = []

    class _EmptyThenFixableProvider(IModelProvider):
        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            schemas_seen.append(response_schema)
            idx = len(schemas_seen)
            if idx == 1:
                return TurnResponse(content='{"feature_name":"U6","sub_use_cases":[],"business_rules":[]}', parsed_dict={"feature_name": "U6", "sub_use_cases": [], "business_rules": []})
            if idx == 2:
                return TurnResponse(parsed_dict={
                    "feature_name": "U6",
                    "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "SERVER_API", "code_anchor": "【契约推演】", "description": "bad_ref"}],
                })
            return TurnResponse(parsed_dict={
                "feature_name": "U6",
                "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "SERVER_API", "code_anchor": "【契约推演】", "description": "fixed"}],
            })

    def _gate(draft, turn_no):
        gate_calls.append((turn_no, draft.business_rules[0].description if draft.business_rules else ""))
        if len(gate_calls) == 1:
            return GateResult(passed=False, feedback="fix ref", retry_kind="evidence")
        return GateResult(passed=True)

    loop = AgentLoop(
        _EmptyThenFixableProvider(),
        ToolRegistry([]),
        SrsDraftOutput,
        _gate,
        max_tool_turns=0,
        max_gate_retries=1,
        is_empty_output=lambda out: not out.sub_use_cases and not out.business_rules,
    )
    res = loop.run("sys", "usr")
    assert res.gate_result is not None and res.gate_result.passed is True
    assert schemas_seen == [SrsDraftOutput, None, SrsDraftOutput]
    assert gate_calls == [(2, "bad_ref"), (3, "fixed")]
    assert res.evidence_retries == 1

    # Guard: repeated empty shells still fall through to gate rather than looping forever
    class _AlwaysEmptyProvider(IModelProvider):
        def __init__(self):
            self.calls = 0

        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            self.calls += 1
            return TurnResponse(content="{}", parsed_dict={"feature_name": "U6", "sub_use_cases": [], "business_rules": []})

    empty_prov = _AlwaysEmptyProvider()
    gate_seen = []
    loop2 = AgentLoop(
        empty_prov,
        ToolRegistry([]),
        SrsDraftOutput,
        lambda d, t: (gate_seen.append(t) or GateResult(passed=False, feedback="empty", retry_kind="evidence")),
        max_tool_turns=0,
        max_gate_retries=0,
        is_empty_output=lambda out: not out.sub_use_cases and not out.business_rules,
    )
    res2 = loop2.run("sys", "usr")
    assert res2.gate_result is not None and res2.gate_result.passed is False
    assert empty_prov.calls == 2
    assert gate_seen == [2]


def test_source_ledger_leading_doc_comment_and_annotation_bridge(tmp_path: Path):
    """Anchors extending upward into leading Javadoc/annotations immediately above an observed method must pass, while real code lines or non-overlapping comments fail."""
    svc = tmp_path / "src" / "ItemService.java"
    svc.parent.mkdir(parents=True, exist_ok=True)
    svc.write_text(
        "\n".join([
            "void prevMethod() {",            # L1
            "    doOther();",                 # L2
            "}",                              # L3
            "",                               # L4
            "/**",                            # L5
            " * 构建工程信息excel表格数据",      # L6
            " * @param projects 工程列表",     # L7
            " * @param path 文件路径",         # L8
            " */",                            # L9
            "@Transactional",                 # L10
            "public void buildExcel() {",     # L11
            "    writeSheet();",              # L12
            "}",                              # L13
        ]) + "\n",
        encoding="utf-8",
    )
    ridx = RepoIndex(str(tmp_path))
    ledger = SourceLedger(str(tmp_path), str(tmp_path), repo_index=ridx)
    ledger.register("src/ItemService.java", start_line=11, end_line=13, origin="initial")
    matched = ledger.match("src/ItemService.java")
    assert matched is not None

    # Extending 4..6 lines upward through pure Javadoc + annotation into observed L11-13 passes
    assert ledger.is_range_observed(matched, 7, 13)[0] is True
    assert ledger.is_range_observed(matched, 5, 13)[0] is True
    # Extending across real code line L3 ('}') fails
    assert ledger.is_range_observed(matched, 3, 13)[0] is False
    # Pure comment span L5-9 with zero overlap against observed L11-13 fails
    assert ledger.is_range_observed(matched, 5, 9)[0] is False
    # Extending past the bottom end beyond tolerance fails
    assert ledger.is_range_observed(matched, 11, 17)[0] is False


def test_agent_loop_uses_generic_default_and_custom_truncation_retry_prompt():
    """AgentLoop defaults to a domain-agnostic truncation prompt and honors caller-provided overrides."""
    from case_builder.agent.loop import AgentLoop, GateResult
    from case_builder.agent.tools import ToolRegistry
    from case_builder.entities import SrsDraftOutput

    class _TruncOnceProvider(IModelProvider):
        def __init__(self):
            self.seen_prompts: list[str] = []

        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            self.seen_prompts.append(messages[-1]["content"])
            if len(self.seen_prompts) == 1:
                return TurnResponse(content='{"feature_name": "cut', truncated=True)
            return TurnResponse(content='{"feature_name": "ok"}', parsed_dict={"feature_name": "ok"})

    p1 = _TruncOnceProvider()
    AgentLoop(p1, ToolRegistry([]), SrsDraftOutput, lambda d, t: GateResult(passed=True), max_tool_turns=0).run("sys", "usr")
    assert "核心原子规则" not in p1.seen_prompts[1]
    assert "max_tokens" in p1.seen_prompts[1]

    p2 = _TruncOnceProvider()
    AgentLoop(
        p2, ToolRegistry([]), SrsDraftOutput, lambda d, t: GateResult(passed=True),
        max_tool_turns=0, truncation_retry_prompt="CUSTOM_TRUNC_HINT",
    ).run("sys", "usr")
    assert p2.seen_prompts[1] == "CUSTOM_TRUNC_HINT"


def test_verification_gate_tier1_tier2_incremental_cache_excerpts_allow_tools_and_readonly(tmp_path: Path):
    """VerificationGate handles Tier-1 block/allow_tools routing, Tier-2 blind excerpts & incremental cache, Stage-2 cases, and strict immutability."""
    from case_builder.agent.gate import VerificationGate, compute_verification_tiers
    from case_builder.context.models import UnitScope
    from case_builder.entities import BusinessRuleEntity, SubUseCaseSpec, TestCaseEntity
    from case_builder.frontend import ClientEntry, UIRules

    repo = _make_sample_repo(tmp_path)
    ridx = RepoIndex(str(repo))
    ledger = SourceLedger(str(repo), str(repo), repo_index=ridx)
    ledger.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")
    scope = UnitScope(
        entry=ClientEntry(entry_id="u", entry_title="用户页", route_path="/UserPage", component_path="src/pages/UserPage.tsx"),
        ui_rules=UIRules(),
        source_corpus="export const MAX_LEN = 200;",
    )

    # 1. Tier-1 code-discovery gap (UNOBSERVED_ANCHOR) -> passed=False, allow_tools=True, retry_kind="evidence", never calls Tier-2
    tier2_calls: list = []

    class RecordingJudge(IModelProvider):
        def __init__(self, responses):
            self._responses = list(responses)

        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            tier2_calls.append(json.loads(messages[-1]["content"]))
            return self._responses.pop(0)

    judge = RecordingJudge([
        TurnResponse(parsed_dict={"verdicts": [
            {"rule_id": "BR_001", "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "MAX_LEN = 200"},
            {"rule_id": "BR_002", "verdict": "CONTRADICTED", "reason": "源码上限为200而非201", "evidence_quote": "name.length > MAX_LEN"},
        ]}),
        TurnResponse(parsed_dict={"verdicts": [
            {"rule_id": "BR_002", "verdict": "SUPPORTED", "reason": "已修正为200", "evidence_quote": "MAX_LEN = 200"},
        ]}),
    ])
    gate = VerificationGate(judge, semantic_critic="strict")

    bad_t1 = FeatureAsset(
        feature_name="用户页", menu_path="/UserPage",
        sub_use_cases=[SubUseCaseSpec(use_case_name="保存", description="保存用户", actors="已登录用户", post_condition="落库")],
        business_rules=[BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="Ghost.tsx:1-2", description="幽灵文件")],
    )
    snap_t1 = bad_t1.model_dump()
    res_t1, sem_t1 = gate.evaluate_srs(bad_t1, scope, ledger, turn_no=1)
    assert res_t1.passed is False
    assert res_t1.allow_tools is True
    assert res_t1.retry_kind == "evidence"
    assert sem_t1 is None and tier2_calls == []
    assert bad_t1.model_dump() == snap_t1  # strictly read-only

    # 2. Tier-1 structural error (non-code-gap) -> allow_tools=False
    bad_struct = FeatureAsset(
        feature_name="用户页", menu_path="/UserPage",
        sub_use_cases=[SubUseCaseSpec(use_case_name="保存", description="-", actors="已登录用户", post_condition="落库")],
        business_rules=[BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="src/pages/UserPage.tsx:1-4", description="非空")],
    )
    res_struct, _ = gate.evaluate_srs(bad_struct, scope, ledger, turn_no=1)
    assert res_struct.passed is False and res_struct.allow_tools is False

    # 3. Tier-2 contradiction emits verbatim disk excerpt, sets allow_tools=False + retry_kind="semantic", and stays strictly read-only
    asset_sem = FeatureAsset(
        feature_name="用户页", menu_path="/UserPage",
        sub_use_cases=[SubUseCaseSpec(use_case_name="保存", description="校验用户名", actors="已登录用户", post_condition="完成")],
        business_rules=[
            BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="src/pages/UserPage.tsx:1-4", description="用户名不能为空"),
            BusinessRuleEntity(rule_id="BR_002", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="src/pages/UserPage.tsx:1-4", description="上限201字符"),
        ],
    )
    snap_sem = asset_sem.model_dump()
    res_s1, sem_s1 = gate.evaluate_srs(asset_sem, scope, ledger, turn_no=1)
    assert res_s1.passed is False
    assert res_s1.retry_kind == "semantic"
    assert res_s1.allow_tools is False
    assert "盲审器核对到的磁盘源码原文" in res_s1.feedback and "MAX_LEN = 200" in res_s1.feedback
    assert asset_sem.model_dump() == snap_sem  # verification_tier was NOT mutated in place!
    assert sem_s1 is not None
    assert compute_verification_tiers(asset_sem, sem_s1) == {"BR_001": "SEMANTIC", "BR_002": "ANCHOR"}

    # 4. Incremental Tier-2 reuse: only BR_002 changed -> BR_001 reused from cache, only BR_002 sent to judge
    asset_fixed = asset_sem.model_copy(deep=True)
    asset_fixed.business_rules[1].description = "上限200字符"
    res_s2, sem_s2 = gate.evaluate_srs(
        asset_fixed, scope, ledger, turn_no=2,
        previous_sem=sem_s1, changed_rule_ids={"BR_002"}, recheck_body=False,
    )
    assert res_s2.passed is True
    assert len(tier2_calls) == 2
    assert [r["rule_id"] for r in tier2_calls[1]["rules"]] == ["BR_002"]
    assert compute_verification_tiers(asset_fixed, sem_s2) == {"BR_001": "SEMANTIC", "BR_002": "SEMANTIC"}

    # 5. evaluate_cases returns only STAGE2_CASES ISSUE findings and stays read-only
    asset_cases = asset_fixed.model_copy(deep=True)
    asset_cases.test_cases = [
        TestCaseEntity(
            case_id="TC_001", type="NEGATIVE", title="伪造输入", pre_condition="已登录",
            input_and_steps="将 loading 设为 true", expected_ui="提示错误", expected_db="无变更",
            related_rules=["BR_999"],
        )
    ]
    snap_cases = asset_cases.model_dump()
    s2_findings = gate.evaluate_cases(asset_cases, scope, ledger)
    assert {f.code for f in s2_findings} == {"PSEUDO_UI_INPUT", "INVALID_RULE_REF"}
    assert asset_cases.model_dump() == snap_cases


def test_include_flowchart_default_off_and_opt_in_on(tmp_path: Path):
    """Default include_flowchart=False omits flowchart fields from both prompt and response_schema; True restores them."""
    from case_builder.agent.prompts import build_srs_system_prompt
    from case_builder.cli import build_parser
    from case_builder.entities import SrsDraftOutput, SrsDraftWithFlowchartOutput
    from case_builder.store.exporters import MarkdownExporter

    prompt_off = build_srs_system_prompt(include_flowchart=False)
    prompt_on = build_srs_system_prompt(include_flowchart=True)
    assert "flow_mermaid" not in prompt_off and "need_flowchart" not in prompt_off
    assert "flow_mermaid" in prompt_on and "need_flowchart" in prompt_on

    schema_off = json.dumps(SrsDraftOutput.model_json_schema(), ensure_ascii=False)
    schema_on = json.dumps(SrsDraftWithFlowchartOutput.model_json_schema(), ensure_ascii=False)
    assert "flow_mermaid" not in schema_off and "need_flowchart" not in schema_off
    assert "flow_mermaid" in schema_on and "need_flowchart" in schema_on

    # CLI defaults to False and supports --include-flowchart opt-in
    parser = build_parser()
    assert parser.parse_args(["build", "--entry", "测试"]).include_flowchart is False
    assert parser.parse_args(["build", "--entry", "测试", "--include-flowchart"]).include_flowchart is True

    # End-to-end FeatureRunner -> SrsSynthesizer wiring verifies both prompt and response_schema sent to provider
    repo = _make_sample_repo(tmp_path)
    cfg = PipelineConfig(project_root=str(repo), client_dir=".", auto_index=False)
    cb = ContextBuilder(cfg)
    entry = cb.scan_entries()[0]

    def _run_with(flag: bool):
        captured: list[dict] = []

        class InspectProvider:
            def chat_turn(self, messages, **kwargs):
                captured.append({"system": messages[0]["content"], "schema": kwargs.get("response_schema")})
                uc: dict = {
                    "use_case_name": "用户保存",
                    "description": "校验用户名并保存",
                    "actors": "具备当前菜单访问权限的已登录用户",
                    "post_condition": "保存完成",
                    "scene_type": "FORM",
                    "buttons": [{"name": "保存", "logic": "提交保存"}],
                    "flow_steps": [{"step_no": 1, "actor": "用户", "system_behavior": "提交", "business_rule": "BR_001"}],
                }
                if flag:
                    uc["need_flowchart"] = True
                    uc["flow_mermaid"] = "flowchart TD\nA[输入] --> B[保存]"
                return TurnResponse(parsed_dict={
                    "feature_name": "用户页",
                    "menu_path": entry.route_path,
                    "api_endpoint": "POST /api/users/save",
                    "summary": "用户表单页",
                    "sub_use_cases": [uc],
                    "business_rules": [{
                        "rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI",
                        "code_anchor": "src/pages/UserPage.tsx:1-5", "description": "用户名不超过 200 字符",
                    }],
                })

        runner = FeatureRunner(InspectProvider(), max_steps=1, semantic_critic="off", include_flowchart=flag)
        asset, report = runner.run(entry, cb, mode="srs")
        assert report.passed
        return asset, captured[0]

    asset_off, call_off = _run_with(False)
    assert call_off["schema"] is SrsDraftOutput
    assert "flow_mermaid" not in call_off["system"]
    md_off = tmp_path / "off.md"
    MarkdownExporter.export_feature(asset_off, str(md_off))
    assert "```mermaid" not in md_off.read_text(encoding="utf-8")

    asset_on, call_on = _run_with(True)
    assert call_on["schema"] is SrsDraftWithFlowchartOutput
    assert "flow_mermaid" in call_on["system"]
    md_on = tmp_path / "on.md"
    MarkdownExporter.export_feature(asset_on, str(md_on))
    assert "```mermaid" in md_on.read_text(encoding="utf-8")







