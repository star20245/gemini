"""Tests for v5 Agent kernel: SourceLedger, Toolkit, Critic, SemanticVerifier, VerificationGate, AgentLoop, and Reducers."""
from __future__ import annotations

import itertools
import json
import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel

from case_builder.agent import (
    AgentLoop,
    CriticFinding,
    CriticReport,
    GateResult,
    LocalCodeGraphToolkit,
    SemanticEvidenceVerifier,
    SourceLedger,
    ToolRegistry,
    ToolSpec,
    VerificationGate,
    compute_case_budget,
    compute_verification_tiers,
    deduplicate_tables,
    rewrite_br_refs,
    verify_asset,
)
from case_builder.agent.prompts import (
    STAGE2_FOLLOWUP_PROMPT,
    build_srs_system_prompt,
    serialize_srs_for_stage2,
)
from case_builder.cli import build_parser
from case_builder.config import PipelineConfig
from case_builder.context.rules import ProjectRule, RuleCondition
from case_builder.entities import (
    BusinessRuleEntity,
    ButtonLogicSpec,
    CodeAnchor,
    FeatureAsset,
    FeaturePatchOutput,
    SrsDraftOutput,
    SrsDraftWithFlowchartOutput,
    SubUseCaseSpec,
    TableSchemaEntity,
    TestCaseEntity,
)
from case_builder.llm import IModelProvider, ToolCall, TurnResponse
from case_builder.scheduler import TaskEngine
from case_builder.store.exporters import MarkdownExporter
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


@dataclass
class _EntryStub:
    entry_title: str = "UserPage"
    route_path: str = "/UserPage"
    component_path: str = "src/pages/UserPage.tsx"


@dataclass
class _ActionStub:
    name: str
    source_file: str = ""
    source_line: int = 0
    status: str = "active"
    origin: str = "local"
    trigger_condition: str = ""
    widget_tag: str = ""
    api_ref: str = ""
    container: str = ""


@dataclass
class _UIStub:
    actions: List[_ActionStub] = field(default_factory=list)


@dataclass
class _ScopeStub:
    entry: _EntryStub = field(default_factory=_EntryStub)
    ui_rules: _UIStub = field(default_factory=_UIStub)
    assigned_action_specs: List[_ActionStub] = field(default_factory=list)
    network_calls: List[Any] = field(default_factory=list)
    backend_slices: List[Any] = field(default_factory=list)
    anomalies: List[Any] = field(default_factory=list)
    unresolved_dict_codes: List[str] = field(default_factory=list)
    known_roles: List[str] = field(default_factory=list)
    source_corpus: str = ""
    supplemental_context: str = ""
    is_unit_scoped: bool = False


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
    (tmp_path / ".casebuilder" / "manifest.json").write_text(
        json.dumps({
            "version": 3,
            "features": [{
                "feature_id": "user_page",
                "title": "UserPage",
                "entry_ref": "/UserPage",
                "primary_file": "src/pages/UserPage.tsx",
                "scopes": [{
                    "scope_id": "main",
                    "title": "主视图",
                    "files": [{"path": "src/pages/UserPage.tsx"}],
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
    out2 = toolkit.read_code_lines("src/pages/UserPage.tsx", 1, 3)
    assert "已读取过" in out2

    matched = ledger.match("src/pages/UserPage.tsx")
    assert matched is not None
    assert ledger.is_range_observed(matched, 1, 3)[0] is True
    unobs = ledger.compute_unobserved_spans({"src/pages/UserPage.tsx": [(1, 3)]})
    assert any("L4-5" in u for u in unobs)


def test_critic_grounding_and_rule_lint(tmp_path: Path):
    repo = _make_sample_repo(tmp_path)
    idx = RepoIndex(str(repo))
    ledger = SourceLedger(str(repo), str(repo), repo_index=idx)
    ledger.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")

    bad_asset = FeatureAsset.model_validate({
        "feature_name": "用户页", "menu_path": "/UserPage", "api_endpoint": "POST /user/save",
        "sub_use_cases": [{
            "use_case_name": "保存用户", "scene_type": "FORM", "description": "-", "post_condition": "保存完成",
            "flow_steps": [{"step_no": 1, "actor": "用户", "system_behavior": "提交", "business_rule": "BR_PERM_001"}],
        }],
        "business_rules": [
            {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "Ghost.java:10-20", "description": "所有接口均校验长度不超过200"},
        ],
        "test_cases": [
            {"case_id": "TC_001", "type": "POSITIVE", "title": "测试", "pre_condition": "已登录", "input_and_steps": "将 loading 设为 true", "expected_ui": "ok", "expected_db": "ok", "related_rules": ["BR_999"]},
        ],
    })
    rep = verify_asset(bad_asset, _ScopeStub(), ledger, require_test_cases=True)
    codes = {f.code for f in rep.findings}
    assert not rep.passed
    assert {"UNOBSERVED_ANCHOR", "PSEUDO_UI_INPUT", "INVALID_RULE_REF", "EMPTY_SUB_USE_CASE_FIELD", "INVALID_STEP_RULE_REF", "RULE_LINT_GLOBAL_CLAIM"} <= codes


def test_semantic_verifier_strict_vs_warn_and_omitted_backfill(tmp_path: Path):
    repo = _make_sample_repo(tmp_path)
    idx = RepoIndex(str(repo))
    ledger = SourceLedger(str(repo), str(repo), repo_index=idx)
    ledger.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")

    asset = FeatureAsset.model_validate({
        "feature_name": "用户校验", "menu_path": "/UserPage", "api_endpoint": "POST /user/save",
        "business_rules": [
            {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:2-4", "description": "用户名长度上限为 201 字符"},
            {"rule_id": "BR_002", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-3", "description": "用户名不能为空"},
        ],
    })

    provider = FakeProvider([TurnResponse(parsed_dict={"verdicts": [
        {"rule_id": "BR_001", "verdict": "CONTRADICTED", "reason": "上限 200 而非 201", "evidence_quote": "name.length > MAX_LEN"},
    ]})])
    res = SemanticEvidenceVerifier.verify(asset, ledger, provider, mode="strict")
    assert res.contradicted_count == 1 and res.omitted_count == 1 and res.omitted_rule_ids == ["BR_002"]
    assert any(f.code == "SEMANTIC_CONTRADICTION" and f.severity == "ISSUE" for f in res.findings)

    provider2 = FakeProvider([TurnResponse(parsed_dict={"verdicts": [
        {"rule_id": "BR_001", "verdict": "CONTRADICTED", "reason": "边界冲突", "evidence_quote": "name.length > MAX_LEN"},
        {"rule_id": "BR_002", "verdict": "SUPPORTED", "reason": "非空校验", "evidence_quote": "!name"},
    ]})])
    res_warn = SemanticEvidenceVerifier.verify(asset, ledger, provider2, mode="warn")
    assert all(f.severity == "WARNING" for f in res_warn.findings)


def test_task_engine_semantic_tier_stage2_schema_and_empty_case_block(tmp_path: Path):
    for field_name in ("case_id", "type", "title", "pre_condition", "input_and_steps", "expected_ui", "expected_db", "related_rules"):
        assert field_name in STAGE2_FOLLOWUP_PROMPT

    draft_schema = json.dumps(SrsDraftOutput.model_json_schema())
    patch_schema = json.dumps(FeaturePatchOutput.model_json_schema())
    for internal_field in ("verification_tier", '"anchor"'):
        assert internal_field not in draft_schema and internal_field not in patch_schema

    repo = _make_sample_repo(tmp_path)
    draft_dict = {
        "summary": "校验用户名非空且不超过200字符",
        "sub_use_cases": [{"use_case_name": "保存用户", "scene_type": "FORM", "case_business_rules": "用户名必填且不超过200字符"}],
        "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "用户名不能为空且长度不超过200字符"}],
    }
    sem_dict = {"verdicts": [{"rule_id": "BR_001", "verdict": "SUPPORTED", "reason": "支持", "evidence_quote": "MAX_LEN"}]}
    s2_dict = {"test_cases": [{"case_id": "TC_001", "type": "NEGATIVE", "title": "超长被拒", "pre_condition": "已登录", "input_and_steps": "输入201字符", "expected_ui": "提示超长", "expected_db": "无", "related_rules": ["BR_001"]}]}

    eng = TaskEngine(
        PipelineConfig(project_root=str(repo), output_dir=str(tmp_path / "out_ok"), auto_index=False, semantic_critic="strict"),
        model_provider=FakeProvider([
            TurnResponse(parsed_dict=draft_dict, raw_assistant_msg={"role": "assistant", "content": json.dumps(draft_dict, ensure_ascii=False)}),
            TurnResponse(parsed_dict=sem_dict),
            TurnResponse(parsed_dict=s2_dict),
        ]),
    )
    delivered = eng.run_pipeline(resume=False, workers=1)
    assert len(delivered) == 1
    assert delivered[0].business_rules[0].verification_tier == "SEMANTIC"
    assert delivered[0].feature_name and delivered[0].menu_path and delivered[0].api_endpoint

    # Empty/bad Stage-2 cases block delivery cleanly
    eng_bad = TaskEngine(
        PipelineConfig(project_root=str(repo), output_dir=str(tmp_path / "out_bad"), auto_index=False, semantic_critic="off"),
        model_provider=FakeProvider([
            TurnResponse(parsed_dict=draft_dict, raw_assistant_msg={"role": "assistant", "content": json.dumps(draft_dict)}),
            TurnResponse(parsed_dict={"test_cases": [{"wrong_field": 1}]}),
            TurnResponse(parsed_dict={"test_cases": [{"wrong_field": 2}]}),
        ]),
    )
    assert eng_bad.run_pipeline(resume=False, workers=1) == []
    assert eng_bad.last_failed_entries == ["user_page"]


def test_ledger_normalizes_internal_dotdot_and_blocks_escape(tmp_path: Path):
    repo = _make_sample_repo(tmp_path)
    ledger = SourceLedger(str(repo), str(repo))
    ledger.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")

    assert ledger.match("src/pages/sub/../UserPage.tsx") is not None
    refs = CodeAnchor.references("src/pages/sub/../UserPage.tsx:1-4")
    assert refs and refs[0].file == "src/pages/UserPage.tsx"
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
    asset = FeatureAsset.model_validate({"feature_name": "用户管理", "menu_path": "/UserPage", "api_endpoint": "无", "business_rules": rules})

    class DynamicBatchProvider(IModelProvider):
        def __init__(self):
            self.calls = 0

        def chat_turn(self, messages, **_kw):
            self.calls += 1
            payload = json.loads(messages[-1]["content"])
            verdicts = [{"rule_id": r["rule_id"], "verdict": "SUPPORTED", "reason": "支持", "evidence_quote": "MAX_LEN = 200"} for r in payload.get("rules", [])]
            return TurnResponse(parsed_dict={"verdicts": verdicts})

    prov = DynamicBatchProvider()
    res = SemanticEvidenceVerifier.verify(asset, ledger, prov, mode="strict")
    assert prov.calls == 2 and res.checked_count == 12 and res.supported_count == 12 and res.omitted_count == 0
    assert [v.rule_id for v in res.verdicts] == [f"BR_{i:03d}" for i in range(1, 13)]


def test_agent_loop_truncation_retry_disables_reasoning():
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

    res = AgentLoop(TruncThenOkProvider(), ToolRegistry(), SrsDraftOutput, lambda obj, t: GateResult(passed=True), max_tool_turns=0).run("sys", "usr")
    assert res.output is not None and efforts == [None, "none"]


def test_v3_02_body_contradiction_and_incremental_multibatch_verifier(tmp_path: Path):
    """V3-02 + incremental & multi-batch SRS_BODY sampling across all anchor files."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "CreateSvc.ts").write_text("export function createAccount(m: any) {\n  if (m.level == null) { m.level = 2; }\n}\n", encoding="utf-8")
    (tmp_path / "src" / "UpdateSvc.ts").write_text("export function updateAccount(m: any) {\n  m.level = 4;\n}\n", encoding="utf-8")
    ledger = SourceLedger(str(tmp_path), str(tmp_path))
    ledger.register("src/CreateSvc.ts", start_line=1, end_line=3, origin="initial")
    ledger.register("src/UpdateSvc.ts", start_line=1, end_line=3, origin="initial")

    asset = FeatureAsset.model_validate({
        "feature_name": "账号页", "menu_path": "/accounts", "api_endpoint": "POST /accounts",
        "sub_use_cases": [{"use_case_name": "账号维护", "scene_type": "FORM", "case_business_rules": "新增默认2；更新默认4"}],
        "business_rules": [
            {"rule_id": "BR_001", "rule_type": "STATE_TRANSITION", "tier": "BACKEND_SERVICE", "code_anchor": "src/CreateSvc.ts:1-3", "description": "新增默认2"},
            {"rule_id": "BR_002", "rule_type": "STATE_TRANSITION", "tier": "BACKEND_SERVICE", "code_anchor": "src/UpdateSvc.ts:1-3", "description": "更新默认4"},
        ],
    })

    prev_res = SemanticEvidenceVerifier.verify(
        asset, ledger,
        FakeProvider([TurnResponse(parsed_dict={"verdicts": [
            {"rule_id": "BR_001", "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "2"},
            {"rule_id": "BR_002", "verdict": "CONTRADICTED", "reason": "bad", "evidence_quote": "4"},
            {"rule_id": "SRS_BODY", "verdict": "CONTRADICTED", "reason": "正文写反", "evidence_quote": "4"},
        ]})]),
        mode="strict",
    )
    assert any(f.code == "SEMANTIC_BODY_CONTRADICTION" for f in prev_res.findings)

    # Incremental recheck with recheck_body=False still forces body check because previous had body issue, and includes BOTH files
    seen_inc: list[dict] = []
    lock = threading.Lock()

    class _RecProv(IModelProvider):
        def chat_turn(self, messages, **_kw):
            payload = json.loads(messages[-1]["content"])
            with lock:
                seen_inc.append(payload)
            if payload.get("rules"):
                return TurnResponse(parsed_dict={"verdicts": [{"rule_id": r["rule_id"], "verdict": "SUPPORTED", "reason": "ok"} for r in payload["rules"]]})
            return TurnResponse(parsed_dict={"verdicts": []})

    res2 = SemanticEvidenceVerifier.verify(
        asset, ledger, _RecProv(), mode="strict",
        previous_result=prev_res, changed_rule_ids={"BR_002"}, recheck_body=False,
    )
    assert res2.contradicted_count == 0
    body_call = next(p for p in seen_inc if not p.get("rules"))
    assert {r["rule_id"] for r in body_call.get("rules_reference", [])} == {"BR_001", "BR_002"}


def test_v3_03_multi_anchor_unobserved_spans_tracked_per_file(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "A.ts").write_text("\n".join(f"// A line {i}" for i in range(1, 41)) + "\n", encoding="utf-8")
    (tmp_path / "src" / "B.ts").write_text("\n".join(f"// B line {i}" for i in range(1, 41)) + "\n", encoding="utf-8")
    ledger = SourceLedger(str(tmp_path), str(tmp_path))
    ledger.register("src/A.ts", origin="initial")
    ledger.register("src/B.ts", origin="initial")
    asset = FeatureAsset.model_validate({
        "feature_name": "跨文件", "menu_path": "/ab", "api_endpoint": "无",
        "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/A.ts:2-4; src/B.ts:30-32", "description": "跨文件校验"}],
    })
    items = SemanticEvidenceVerifier.extract_items(asset, ledger, radius=1, max_lines=20)
    unobs = SemanticEvidenceVerifier._unobserved_spans_for_items(items, ledger)
    b_line = next(u for u in unobs if "B.ts" in u)
    assert "L1-" in b_line


def test_v3_04_codegraph_explore_registers_only_rendered_lines(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "BigService.java").write_text(
        "\n".join(f"public void step{i:02d}() {{ String payload = \"{'x' * 50}_{i:02d}\"; }}" for i in range(1, 81)) + "\n",
        encoding="utf-8",
    )
    db_dir = tmp_path / ".codegraph"
    db_dir.mkdir()
    conn = sqlite3.connect(str(db_dir / "codegraph.db"))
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
    assert ledger.is_range_observed(matched, 1, 5)[0] is True
    assert ledger.is_range_observed(matched, 75, 78)[0] is False


def test_v3_06_critic_five_hardening_guards(tmp_path: Path):
    repo = _make_sample_repo(tmp_path)
    idx = RepoIndex(str(repo))
    ledger = SourceLedger(str(repo), str(repo), repo_index=idx)
    ledger.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")
    ctx = _ScopeStub(
        unresolved_dict_codes=["STATUS_DICT", "OTHER_DICT"],
        source_corpus="function validateName() { /* role: OPS_ADMIN */ }",
    )
    asset = FeatureAsset.model_validate({
        "feature_name": "用户页", "menu_path": "/UserPage", "api_endpoint": "无",
        "sub_use_cases": [
            {"use_case_name": "新增", "scene_type": "FORM", "actors": "虚构审批官", "form_fields": [{"label": "状态", "dict_code": "STATUS_DICT", "business_rule": "可选值：启用/停用"}]},
            {"use_case_name": "查看", "scene_type": "LIST", "actors": "OPS_ADMIN（已实证）"},
        ],
        "business_rules": [
            {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:4-2", "description": "倒置区间"},
            {"rule_id": "BR_002", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4 (ghostMethod)", "description": "不存在符号"},
            {"rule_id": "BR_003", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "引用 OTHER_DICT 编码"},
            {"rule_id": "BR_004", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "例如：普通提示说明"},
        ],
    })
    rep = verify_asset(asset, ctx, ledger, require_test_cases=False)
    codes = {f.code for f in rep.findings}
    assert {"ANCHOR_LINE_OUT_OF_RANGE", "ANCHOR_SYMBOL_NOT_FOUND"} <= codes
    dict_warns = [f.message for f in rep.findings if f.code == "UNRESOLVED_DICT_ENUM_HINT"]
    assert any("STATUS_DICT" in m for m in dict_warns) and not any("OTHER_DICT" in m for m in dict_warns)
    actor_warns = [f.message for f in rep.findings if f.code == "UNVERIFIED_ACTOR"]
    assert any("虚构审批官" in m for m in actor_warns) and not any("OPS_ADMIN" in m for m in actor_warns)

    before_score = rep.grounding_score
    extra = CriticFinding(code="SEMANTIC_CONTRADICTION", severity="ISSUE", message="语义冲突")
    rep.merge([extra, extra])
    assert rep.grounding_score == round(max(0.0, before_score - 0.15), 4)
    assert sum(1 for f in rep.findings if f.code == "SEMANTIC_CONTRADICTION") == 1


def test_v3_07_source_ledger_symbol_annotations_header_and_bridge(tmp_path: Path):
    (tmp_path / "src").mkdir()
    svc = tmp_path / "src" / "OrderService.java"
    body_lines = [
        "package demo;", "", "@Transactional", "@PreAuthorize(\"hasRole('ADMIN')\")",
        "public void processOrder(Long id) {", "    if (id == null) throw new IllegalArgumentException();",
    ] + [f"    int v{i} = {i};" for i in range(1, 55)] + ["    if (v54 > 10) return;", "}"]
    svc.write_text("\n".join(body_lines) + "\n", encoding="utf-8")

    (tmp_path / "src" / "Demo.vue").write_text("<template>\n  <div>ok</div>\n</template>\n\n// comment\n\n<script>\nexport default {}\n</script>\n", encoding="utf-8")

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

    ex_sym = ledger.extract_excerpt(CodeAnchor(file="src/OrderService.java", symbol="processOrder"), radius=1, max_lines=10)
    assert ex_sym is not None and "processOrder" in ex_sym
    assert ledger.extract_excerpt(CodeAnchor(file="src/OrderService.java", symbol="noSuchMethod")) is None

    ex_long = ledger.extract_excerpt(CodeAnchor(file="src/OrderService.java", line_start=60, line_end=61), radius=2, max_lines=15, expand_enclosing=True)
    assert ex_long is not None and "@Transactional" in ex_long and "... (方法体中间省略)" in ex_long and "61:" in ex_long
    assert ledger.is_range_observed(ledger.match("src/Demo.vue"), 2, 8, tolerance=0)[0] is True


def test_v3_08_semantic_verifier_retry_split_bisect_and_judge_rules(tmp_path: Path):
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
            if (r_ids and has_body) or len(r_ids) > 1:
                return TurnResponse(content="{", truncated=True)
            if not r_ids and has_body:
                return TurnResponse(parsed_dict={"verdicts": []})
            return TurnResponse(parsed_dict={"verdicts": [{"rule_id": r_ids[0], "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "MAX_LEN"}]})

    judge_rule = ProjectRule(id="judge-ts-check", role="judge", when=RuleCondition(ext=[".tsx"]), text="核对 TS 校验")
    res = SemanticEvidenceVerifier.verify(asset, ledger, BisectProvider(), mode="strict", rules=[judge_rule])
    assert res.supported_count == 2 and res.omitted_count == 0 and res.applied_judge_rules == ["judge-ts-check"]
    assert any(eff == "none" for _, _, eff in seen) and any(len(r_ids) == 1 for r_ids, _, _ in seen)


def test_v3_09_agent_loop_guards_and_stage2_helpers():
    class DummyArgs(BaseModel):
        k: str = ""

    reg = ToolRegistry([ToolSpec("big_tool", "returns big text", DummyArgs, lambda a: "A" * 5000, max_output_chars=6000)])
    seen_msgs: list = []
    seen_tools: list = []
    valid_draft = {
        "feature_name": "Demo", "menu_path": "/demo", "api_endpoint": "/api",
        "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "【契约推演】", "description": "ok"}],
    }

    class GuardProvider(IModelProvider):
        def __init__(self):
            self.n = 0

        def chat_turn(self, messages, tools=None, **_kw):
            self.n += 1
            seen_msgs.append([dict(m) for m in messages])
            seen_tools.append(tools)
            if self.n == 1:
                return TurnResponse(tool_calls=[ToolCall(id="c1", name="big_tool", arguments={"k": "1"})])
            if self.n == 2:
                return TurnResponse(tool_calls=[ToolCall(id="c2", name="big_tool", arguments={"k": "2"})])
            if self.n == 3:
                return TurnResponse(content="{" + "x" * 3000 + "}", parsed_dict={"business_rules": "not-a-list"})
            if self.n == 4:
                return TurnResponse(parsed_dict=valid_draft)
            if self.n == 5:
                return TurnResponse(tool_calls=[ToolCall(id="c3", name="big_tool", arguments={"k": "3"})])
            return TurnResponse(parsed_dict=valid_draft)

    gate_calls = [0]

    def gate_once_allow_tools(obj, t):
        gate_calls[0] += 1
        return GateResult(passed=False, feedback="need tool", allow_tools=True, retry_kind="evidence") if gate_calls[0] == 1 else GateResult(passed=True)

    loop = AgentLoop(
        GuardProvider(), reg, SrsDraftOutput, gate_once_allow_tools,
        max_tool_turns=2, max_gate_retries=1, max_history_tool_chars=4000, soft_tool_output_chars=500,
    )
    res = loop.run("sys", "usr")
    assert res.output is not None and gate_calls[0] == 2 and res.tool_turns == 3 and loop.max_tool_turns == 2
    assert seen_tools[4] is not None and seen_tools[5] is None
    assert "软预算" in [m["content"] for m in res.messages if m.get("role") == "tool"][1]
    assert [m["role"] for m in seen_msgs[3]][-2:] == ["assistant", "user"] and "已折叠" in seen_msgs[3][-2]["content"]

    asset = FeatureAsset.model_validate({
        "feature_name": "测试大页", "menu_path": "/Big", "api_endpoint": "POST /x",
        "sub_use_cases": [{"use_case_name": "行操作", "scene_type": "LIST", "buttons": [{"name": "重推", "logic": "repush"}], "form_fields": [{"label": "编码", "widget_type": "input", "business_rule": "必填"}]}],
        "api_contracts": [{"endpoint": "POST /repush", "purpose": "重推"}],
        "business_rules": [{"rule_id": "BR_001", "rule_type": "PERMISSION", "tier": "BACKEND_SERVICE", "code_anchor": "A.java:1", "description": "校验"}],
    })
    raw = json.loads(serialize_srs_for_stage2(asset))
    assert raw["sub_use_cases"][0]["buttons"] == [{"name": "重推", "logic": "repush"}]
    assert raw["api_contracts"][0]["endpoint"] == "POST /repush"
    lo_s, hi_s = compute_case_budget(asset, scope_actions=1, write_endpoints=0)
    lo_b, hi_b = compute_case_budget(asset, scope_actions=20, write_endpoints=6)
    assert lo_s >= 3 and hi_s < hi_b and hi_b > 12


def test_v3_10_search_code_per_file_cap_and_split_repo(tmp_path: Path):
    backend = tmp_path / "backend"
    frontend = tmp_path / "frontend"
    (backend / "src").mkdir(parents=True)
    (frontend / "src" / "views").mkdir(parents=True)
    (backend / "src" / "a_big.ts").write_text("\n".join(f"const TOKEN_{i} = 'NEEDLE';" for i in range(15)) + "\n", encoding="utf-8")
    (backend / "src" / "b_other.ts").write_text("const OTHER = 'NEEDLE';\n", encoding="utf-8")
    (frontend / "src" / "views" / "SplitView.vue").write_text("<template>\n  <button>EXTERNAL_SPLIT_MARKER</button>\n</template>\n", encoding="utf-8")

    be_idx, fe_idx = RepoIndex(str(backend)), RepoIndex(str(frontend))
    gs = GraphStore(str(backend), auto_index=False, repo_index=be_idx)
    ledger = SourceLedger(str(backend), str(frontend), repo_index=be_idx, graph_store=gs)
    kit = LocalCodeGraphToolkit(project_root=str(backend), client_root=str(frontend), repo_index=be_idx, client_index=fe_idx, graph_store=gs, ledger=ledger)

    out = kit.search_code("NEEDLE", scope="all")
    assert out.count("src/a_big.ts:") == 3 and "src/b_other.ts:1" in out
    assert "SplitView.vue" in kit.search_code("EXTERNAL_SPLIT_MARKER", scope="client")
    r1 = kit.read_code_lines("src/views/SplitView.vue", 1, 3)
    assert "EXTERNAL_SPLIT_MARKER" in r1 and "../" not in r1
    assert "已读取过" in kit.read_code_lines("src/views/SplitView.vue", 1, 3)


def test_semantic_frozen_fixtures_deterministic_oracle_gate(tmp_path: Path):
    cases = json.loads((Path(__file__).resolve().parent / "semantic_fixtures" / "cases.json").read_text(encoding="utf-8"))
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
            def chat_turn(self, messages, **_kw):
                payload = json.loads(messages[-1]["content"])
                observed_payloads.append(payload)
                verdicts = [
                    {"rule_id": r["rule_id"], "verdict": expected["rule_verdicts"][r["rule_id"]], "reason": "oracle", "evidence_quote": "q" if expected["rule_verdicts"][r["rule_id"]] == "CONTRADICTED" else ""}
                    for r in payload.get("rules", [])
                ]
                if expected.get("expect_srs_body_contradiction") and payload.get("srs_claims"):
                    verdicts.append({"rule_id": "SRS_BODY", "verdict": "CONTRADICTED", "reason": "body mismatch", "evidence_quote": "code"})
                return TurnResponse(parsed_dict={"verdicts": verdicts})

        res = SemanticEvidenceVerifier.verify(asset, ledger, OracleProvider(), mode="strict")
        assert any(f.severity == "ISSUE" for f in res.findings) is bool(expected["expect_strict_block"])
        assert res.omitted_count == 0
        if expected.get("expect_unobserved_spans"):
            assert any(p.get("unobserved_spans") for p in observed_payloads)


def test_deduplicate_tables_commutativity_transitivity_static_anchor_and_br_rewrite():
    assert rewrite_br_refs("BR_001, BR_009", {"BR_001": "BR_010"}) == "BR_010"
    assert rewrite_br_refs("必填（BR_009）", {"BR_001": "BR_010"}) == "必填"

    # Non-equivalent distinct tables stay separate
    t_org_member = TableSchemaEntity(table_name="org_member", entity_name="OrgMember", primary_key="id", key_columns=["id", "user_id", "org_id"])
    t_member = TableSchemaEntity(table_name="member", entity_name="Member", primary_key="id", key_columns=["id", "user_id", "level"])
    assert len(deduplicate_tables([t_org_member, t_member])) == 2

    # Transitivity & permutation invariance across all 6 permutations of A ~ B ~ C
    t_a = TableSchemaEntity(table_name="sys_demo_item", entity_name="", primary_key="id", key_columns=["id", "alpha"], source_anchor="migrations/001.sql:10")
    t_b = TableSchemaEntity(table_name="demo_item", entity_name="DemoItem", primary_key="id", key_columns=["id", "meta_key"], source_anchor="models/demo.py:5")
    t_c = TableSchemaEntity(table_name="示例条目表", entity_name="DemoItem", primary_key="id", key_columns=["id", "meta_val"], source_anchor="svc/demo.py:20")
    baseline = None
    for perm in itertools.permutations([t_a, t_b, t_c]):
        out = deduplicate_tables(list(perm))
        assert len(out) == 1
        dump = out[0].model_dump()
        if baseline is None:
            baseline = dump
        else:
            assert dump == baseline
    assert baseline is not None and baseline["table_name"] == "sys_demo_item"
    assert set(baseline["key_columns"]) == {"id", "alpha", "meta_key", "meta_val"}

    # Static anchor wins for domain-prefixed tables
    static_doc = TableSchemaEntity(table_name="erp_doc", entity_name="ErpDoc", primary_key="id", key_columns=["id", "title"], source_anchor="mapper/ErpDoc.xml:5")
    t_short = TableSchemaEntity(table_name="doc", entity_name="", primary_key="id", key_columns=["id", "author"])
    t_zh = TableSchemaEntity(table_name="文档表", entity_name="ErpDoc", primary_key="id", key_columns=["id", "summary"])
    merged = deduplicate_tables([t_short, t_zh, static_doc], static_tables=[static_doc])
    assert len(merged) == 1 and merged[0].table_name == "erp_doc"
    assert set(merged[0].key_columns) == {"id", "title", "author", "summary"}


def test_gate_unlocks_allow_tools_on_unread_missing_button_and_strict_readonly(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "ChannelForm.tsx").write_text("\n".join(f"// line {i}" for i in range(1, 201)) + "\n", encoding="utf-8")
    ridx = RepoIndex(str(tmp_path))
    ledger = SourceLedger(str(tmp_path), str(tmp_path), repo_index=ridx)
    ledger.register("src/ChannelForm.tsx", start_line=1, end_line=40, origin="initial")

    deep_btn = _ActionStub(name="保存渠道", source_file="src/ChannelForm.tsx", source_line=180, origin="local")
    shallow_btn = _ActionStub(name="重置表单", source_file="src/ChannelForm.tsx", source_line=20, origin="local")
    base_asset = FeatureAsset(
        feature_name="渠道表单", menu_path="/channels",
        sub_use_cases=[SubUseCaseSpec(use_case_name="表单维护", description="维护渠道", actors="已登录用户", post_condition="完成", buttons=[ButtonLogicSpec(name="刷新", logic="刷新")])],
        business_rules=[BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="src/ChannelForm.tsx:1-20", description="基础校验")],
    )
    gate = VerificationGate(None, semantic_critic="off")
    snap = base_asset.model_dump()

    res_unread, _ = gate.evaluate_srs(base_asset, _ScopeStub(ui_rules=_UIStub([deep_btn]), assigned_action_specs=[deep_btn], is_unit_scoped=True), ledger, turn_no=1)
    assert res_unread.passed is False and res_unread.allow_tools is True

    res_read, _ = gate.evaluate_srs(base_asset, _ScopeStub(ui_rules=_UIStub([shallow_btn]), assigned_action_specs=[shallow_btn], is_unit_scoped=True), ledger, turn_no=1)
    assert res_read.passed is False and res_read.allow_tools is False
    assert base_asset.model_dump() == snap  # strictly read-only
    assert compute_verification_tiers(base_asset, None) == {"BR_001": "ANCHOR"}


def test_critic_ui_button_grounding_and_actor_tool_read_corpus():
    ctx = _ScopeStub(
        ui_rules=_UIStub(actions=[
            _ActionStub(name="查询", source_file="src/Search.vue", source_line=10, origin="widget", widget_tag="my-search"),
            _ActionStub(name="重置", source_file="src/Search.vue", source_line=11, origin="widget", widget_tag="my-search"),
            _ActionStub(name="收起/更多", source_file="src/Search.vue", source_line=12, trigger_condition="arr.length > 3", origin="widget"),
            _ActionStub(name="批量删除", source_file="src/Item.vue", source_line=30, status="commented"),
        ]),
        source_corpus="查询 重置",
    )
    ledger = SourceLedger()
    ledger.register("src/Search.vue", start_line=1, end_line=20)
    ledger.record_corpus("if (user.hasRole('财务审核员')) { allow(); }")

    bad_asset = FeatureAsset(
        feature_name="项目管理", menu_path="/item",
        sub_use_cases=[SubUseCaseSpec(
            use_case_name="列表查询", actors="财务审核员",
            buttons=[
                ButtonLogicSpec(name="查询", logic="查"), ButtonLogicSpec(name="批量删除", logic="删"),
                ButtonLogicSpec(name="幽灵保存", logic="孤儿"), ButtonLogicSpec(name="确定", logic="隐式"),
            ],
        )],
    )
    rep = verify_asset(bad_asset, ctx, ledger, is_unit_scope=False)
    codes = {f.code for f in rep.findings}
    assert {"COMMENTED_BUTTON_LISTED", "MISSING_UI_BUTTON", "UNVERIFIED_UI_BUTTON"} <= codes
    assert "UNVERIFIED_ACTOR" not in codes  # verified via tool-read corpus


def test_agent_loop_role_alternation_empty_shell_and_truncation_prompt():
    seen_roles: list = []

    class _FlakyProvider(IModelProvider):
        def __init__(self):
            self.calls = 0

        def chat_turn(self, messages, **_kw):
            self.calls += 1
            seen_roles.append([m["role"] for m in messages])
            if self.calls == 1:
                raise ValueError("malformed tool args")
            return TurnResponse(content='{"feature_name":"demo","business_rules":[]}', parsed_dict={"feature_name": "demo", "business_rules": []})

    res = AgentLoop(_FlakyProvider(), ToolRegistry([]), SrsDraftOutput, lambda d, t: GateResult(passed=True), max_tool_turns=0).run("sys", "usr")
    assert res.output is not None and seen_roles[1] == ["system", "user", "assistant", "user"]

    # Empty shell retry with schema=None without burning gate retries
    schemas_seen: list = []

    class _EmptyThenOk(IModelProvider):
        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            schemas_seen.append(response_schema)
            if len(schemas_seen) == 1:
                return TurnResponse(content='{"feature_name":"U","sub_use_cases":[],"business_rules":[]}', parsed_dict={"feature_name": "U", "sub_use_cases": [], "business_rules": []})
            return TurnResponse(parsed_dict={"feature_name": "U", "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "SERVER_API", "code_anchor": "【契约推演】", "description": "ok"}]})

    res_e = AgentLoop(
        _EmptyThenOk(), ToolRegistry([]), SrsDraftOutput, lambda d, t: GateResult(passed=True),
        max_tool_turns=0, is_empty_output=lambda out: not out.sub_use_cases and not out.business_rules,
    ).run("sys", "usr")
    assert res_e.gate_result is not None and res_e.gate_result.passed is True and schemas_seen == [SrsDraftOutput, None]


def test_source_ledger_leading_doc_comment_and_annotation_bridge(tmp_path: Path):
    svc = tmp_path / "src" / "ItemService.java"
    svc.parent.mkdir(parents=True, exist_ok=True)
    svc.write_text(
        "\n".join(["void prevMethod() {", "    doOther();", "}", "", "/**", " * 注释", " */", "@Transactional", "public void buildExcel() {", "    writeSheet();", "}"]) + "\n",
        encoding="utf-8",
    )
    ledger = SourceLedger(str(tmp_path), str(tmp_path), repo_index=RepoIndex(str(tmp_path)))
    ledger.register("src/ItemService.java", start_line=9, end_line=11, origin="initial")
    matched = ledger.match("src/ItemService.java")
    assert matched is not None
    assert ledger.is_range_observed(matched, 5, 11)[0] is True
    assert ledger.is_range_observed(matched, 3, 11)[0] is False
    assert ledger.is_range_observed(matched, 5, 7)[0] is False


def test_include_flowchart_default_off_and_opt_in_on(tmp_path: Path):
    assert "flow_mermaid" not in build_srs_system_prompt(include_flowchart=False)
    assert "flow_mermaid" in build_srs_system_prompt(include_flowchart=True)
    assert "flow_mermaid" not in json.dumps(SrsDraftOutput.model_json_schema())
    assert "flow_mermaid" in json.dumps(SrsDraftWithFlowchartOutput.model_json_schema())

    parser = build_parser()
    assert parser.parse_args(["build", "--entry", "测试"]).include_flowchart is False
    assert parser.parse_args(["build", "--entry", "测试", "--include-flowchart"]).include_flowchart is True

    repo = _make_sample_repo(tmp_path)
    for flag, expect_mermaid in ((False, False), (True, True)):
        captured: list[dict] = []

        class InspectProvider(IModelProvider):
            def chat_turn(self, messages, **kwargs):
                captured.append({"system": messages[0]["content"], "schema": kwargs.get("response_schema")})
                uc: dict = {
                    "use_case_name": "用户保存", "description": "校验用户名", "actors": "具备当前菜单访问权限的已登录用户",
                    "post_condition": "保存完成", "scene_type": "FORM", "buttons": [{"name": "保存", "logic": "提交"}],
                    "flow_steps": [{"step_no": 1, "actor": "用户", "system_behavior": "提交", "business_rule": "BR_001"}],
                }
                if flag:
                    uc["need_flowchart"] = True
                    uc["flow_mermaid"] = "flowchart TD\nA[输入] --> B[保存]"
                return TurnResponse(parsed_dict={
                    "feature_name": "用户页", "menu_path": "/UserPage", "api_endpoint": "POST /api/users/save",
                    "summary": "用户表单页", "sub_use_cases": [uc],
                    "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-5", "description": "用户名不超过 200 字符"}],
                })

        eng = TaskEngine(
            PipelineConfig(project_root=str(repo), output_dir=str(tmp_path / f"out_{flag}"), auto_index=False, mode="srs", semantic_critic="off", include_flowchart=flag),
            model_provider=InspectProvider(),
        )
        assets = eng.run_pipeline(resume=False, workers=1)
        assert len(assets) == 1
        assert captured[0]["schema"] is (SrsDraftWithFlowchartOutput if flag else SrsDraftOutput)
        md_path = tmp_path / f"feat_{flag}.md"
        MarkdownExporter.export_feature(assets[0], str(md_path))
        assert ("```mermaid" in md_path.read_text(encoding="utf-8")) is expect_mermaid
