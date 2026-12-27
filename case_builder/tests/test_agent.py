"""Tests for pure v5 Agent kernel: SourceLedger, Toolkit, Critic, SemanticVerifier, VerificationGate, AgentLoop, and Reducers."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel

from case_builder.agent import (
    AgentLoop,
    GateResult,
    LocalCodeGraphToolkit,
    SemanticEvidenceVerifier,
    SourceLedger,
    ToolRegistry,
    ToolSpec,
    VerificationGate,
    compute_verification_tiers,
    deduplicate_tables,
    rewrite_br_refs,
    verify_asset,
)
from case_builder.budget import ModelBudgetProfile
from case_builder.entities import (
    BusinessRuleEntity,
    ButtonLogicSpec,
    FeatureAsset,
    FeaturePatchOutput,
    PageElementSpec,
    SrsDraftOutput,
    SubUseCaseSpec,
    TableSchemaEntity,
    TestCaseEntity,
    UseCaseFlowStep,
    apply_feature_patch,
)
from case_builder.llm import IModelProvider, ToolCall, TurnResponse
from case_builder.tasks import AnalyzePayload, TaskAction
from case_builder.workspace import GraphStore, RepoIndex


class _SeqProvider(IModelProvider):
    def __init__(self, turns: List[TurnResponse]) -> None:
        self.turns = list(turns)
        self.calls: List[Dict[str, Any]] = []

    def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None) -> TurnResponse:
        idx = min(len(self.calls), len(self.turns) - 1)
        self.calls.append({"messages": messages, "tools": bool(tools), "schema": response_schema, "effort": reasoning_effort})
        return self.turns[idx]


def test_source_ledger_and_toolkit_rendered_line_accounting(tmp_path: Path):
    """codegraph_explore registers only actually rendered lines; search_code guides non-Web client queries."""
    (tmp_path / "src").mkdir()
    big = tmp_path / "src" / "BigService.java"
    big.write_text("\n".join(f'public void step{i:02d}() {{ String payload = "{"x" * 50}_{i:02d}"; }}' for i in range(1, 81)) + "\n", encoding="utf-8")

    db_dir = tmp_path / ".codegraph"
    db_dir.mkdir()
    conn = sqlite3.connect(str(db_dir / "codegraph.db"))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (source TEXT, target TEXT, kind TEXT)")
    conn.execute("INSERT INTO nodes VALUES ('n1', 'class', 'BigService', 'com.demo.BigService', 'src/BigService.java', 'java', 1, 80)")
    conn.commit()
    conn.close()

    ridx = RepoIndex(str(tmp_path))
    gs = GraphStore(str(tmp_path), auto_index=False, repo_index=ridx)
    ledger = SourceLedger(str(tmp_path), str(tmp_path), repo_index=ridx, graph_store=gs)
    kit = LocalCodeGraphToolkit(project_root=str(tmp_path), client_root=str(tmp_path), repo_index=ridx, graph_store=gs, ledger=ledger)

    out = kit.codegraph_explore("BigService")
    assert "片段已截断" in out
    matched = ledger.match("src/BigService.java")
    assert matched is not None
    assert ledger.is_range_observed(matched, 1, 5)[0] is True
    assert ledger.is_range_observed(matched, 75, 78)[0] is False

    assert "scope='all'" in kit.search_code("step01", scope="client")
    assert "BigService.java:1" in kit.search_code("step01", scope="all", path_glob="*.java")


def test_critic_grounding_buttons_unresolved_dict_and_rule_lint(tmp_path: Path):
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "src" / "pages" / "UserPage.tsx").write_text(
        "export const MAX_LEN = 200;\nexport function validateName(name: string) {\n  if (name.length > MAX_LEN) return false;\n  return true;\n}\n",
        encoding="utf-8",
    )
    ridx = RepoIndex(str(tmp_path))
    ledger = SourceLedger(str(tmp_path), str(tmp_path), repo_index=ridx)
    ledger.register("src/pages/UserPage.tsx", start_line=1, end_line=5, origin="initial")
    ledger.record_corpus("OPS_ADMIN 查询 重置")

    payload = AnalyzePayload(
        feature_id="user_page", feature_title="用户页", entry_ref="/UserPage",
        mandatory_actions=[
            TaskAction(name="查询", file="src/pages/UserPage.tsx", line=2, origin="widget", widget_tag="my-search"),
            TaskAction(name="重置", file="src/pages/UserPage.tsx", line=3, origin="widget", widget_tag="my-search"),
            TaskAction(name="收起/更多", file="src/pages/UserPage.tsx", line=4, trigger_condition="arr.length > 3", origin="widget"),
        ],
        commented_actions=[TaskAction(name="批量删除", file="src/pages/UserPage.tsx", line=5, status="commented")],
    )
    bad_asset = FeatureAsset.model_validate({
        "feature_name": "用户页", "menu_path": "/UserPage", "api_endpoint": "无",
        "sub_use_cases": [{
            "use_case_name": "保存用户", "description": "—", "actors": "OPS_ADMIN", "post_condition": "完成", "scene_type": "FORM",
            "form_fields": [{"label": "状态", "widget_type": "select", "dict_code": "STATUS_DICT", "business_rule": "可选值：1启用、2禁用"}],
            "buttons": [{"name": "查询", "logic": "查"}, {"name": "批量删除", "logic": "删"}, {"name": "幻觉按钮", "logic": "无"}],
            "flow_steps": [{"step_no": 1, "actor": "用户", "system_behavior": "提交", "business_rule": "BR_404"}],
        }],
        "business_rules": [
            {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/NotRead.tsx:10", "description": "所有接口统一校验"},
            {"rule_id": "BR_002", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-999", "description": "越界行号"},
            {"rule_id": "BR_003", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-5 (ghostFn)", "description": "缺符号"},
            {"rule_id": "BR_004", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "STATUS_DICT 包括：草稿、完成"},
        ],
        "test_cases": [
            {"case_id": "TC_001", "type": "POSITIVE", "title": "测试", "pre_condition": "已登录", "input_and_steps": "将 loading 设为 true", "expected_ui": "ok", "expected_db": "ok", "related_rules": ["BR_999"]},
        ],
    })
    rep = verify_asset(bad_asset, ledger, payload=payload, unresolved_dict_codes=["STATUS_DICT"], source_corpus="OPS_ADMIN", require_test_cases=True)
    codes = {f.code for f in rep.findings}
    assert not rep.passed
    assert {
        "UNOBSERVED_ANCHOR", "ANCHOR_LINE_OUT_OF_RANGE", "ANCHOR_SYMBOL_NOT_FOUND",
        "EMPTY_SUB_USE_CASE_FIELD", "INVALID_STEP_RULE_REF", "PSEUDO_UI_INPUT", "INVALID_RULE_REF",
        "COMMENTED_BUTTON_LISTED", "MISSING_UI_BUTTON", "UNVERIFIED_UI_BUTTON",
        "UNRESOLVED_DICT_ENUM_HINT", "RULE_LINT_GLOBAL_CLAIM",
    } <= codes
    assert "UNVERIFIED_ACTOR" not in codes


def test_semantic_verifier_token_batching_incremental_body_and_multi_anchor(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "Svc.java").write_text("\n".join(f"int line_{i} = {i}; // " + ("x" * 60) for i in range(1, 80)) + "\n", encoding="utf-8")
    (tmp_path / "src" / "B.ts").write_text("\n".join(f"// B line {i}" for i in range(1, 41)) + "\n", encoding="utf-8")

    ledger = SourceLedger(str(tmp_path), str(tmp_path))
    ledger.register("src/Svc.java", start_line=1, end_line=80, origin="initial")
    ledger.register("src/B.ts", start_line=1, end_line=40, origin="initial")

    # 1. Token-budget batching respects verifier_batch_max_rules / verifier_batch_tokens
    rules = [
        BusinessRuleEntity(rule_id=f"BR_{i:03d}", rule_type="VALIDATION", tier="BACKEND_SERVICE", code_anchor=f"src/Svc.java:{i * 5}-{i * 5 + 4}", description=f"规则 {i}: 边界校验")
        for i in range(1, 9)
    ]
    asset = FeatureAsset(feature_name="测试", menu_path="/test", business_rules=rules)
    seen_counts: List[int] = []
    lock = threading.Lock()

    class _BatchProvider(IModelProvider):
        def chat_turn(self, messages, **_kw):
            batch_rules = json.loads(messages[-1]["content"]).get("rules") or []
            with lock:
                seen_counts.append(len(batch_rules))
            return TurnResponse(parsed_dict={"verdicts": [{"rule_id": r["rule_id"], "verdict": "SUPPORTED", "reason": "ok"} for r in batch_rules]})

    res = SemanticEvidenceVerifier.verify(asset, ledger, _BatchProvider(), mode="strict", recheck_body=False, budget_profile=ModelBudgetProfile(verifier_batch_max_rules=3, verifier_batch_tokens=2_000))
    assert res.checked_count == 8 and res.supported_count == 8 and len(seen_counts) >= 3 and all(c <= 3 for c in seen_counts)

    # 2. Previous SEMANTIC_BODY_CONTRADICTION forces body recheck even with recheck_body=False
    body_asset = FeatureAsset(
        feature_name="测试", menu_path="/test",
        sub_use_cases=[SubUseCaseSpec(use_case_name="保存", scene_type="FORM", case_business_rules="写反了")],
        business_rules=[BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="src/Svc.java:2-4; src/B.ts:30-32", description="跨文件校验")],
    )
    items = SemanticEvidenceVerifier.extract_items(body_asset, ledger, radius=1, max_lines=20)
    unobs = SemanticEvidenceVerifier._unobserved_spans_for_items(items, ledger)
    assert any("B.ts" in u and "L1-" in u for u in unobs)

    prev = SemanticEvidenceVerifier.verify(
        body_asset, ledger,
        _SeqProvider([TurnResponse(parsed_dict={"verdicts": [{"rule_id": "BR_001", "verdict": "SUPPORTED", "reason": "ok"}, {"rule_id": "SRS_BODY", "verdict": "CONTRADICTED", "reason": "正文矛盾"}]})]),
        mode="strict",
    )
    assert any(f.code == "SEMANTIC_BODY_CONTRADICTION" for f in prev.findings)
    next_prov = _SeqProvider([TurnResponse(parsed_dict={"verdicts": [{"rule_id": "SRS_BODY", "verdict": "CONTRADICTED", "reason": "仍矛盾"}]})])
    res2 = SemanticEvidenceVerifier.verify(body_asset, ledger, next_prov, mode="strict", previous_result=prev, changed_rule_ids=set(), recheck_body=False)
    assert len(next_prov.calls) == 1 and any(f.code == "SEMANTIC_BODY_CONTRADICTION" for f in res2.findings)


def test_verification_gate_readonly_unread_button_unlock_and_stage2_cases(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "ChannelForm.tsx").write_text("\n".join(f"// line {i}" for i in range(1, 201)) + "\n", encoding="utf-8")
    ridx = RepoIndex(str(tmp_path))
    ledger = SourceLedger(str(tmp_path), str(tmp_path), repo_index=ridx)
    ledger.register("src/ChannelForm.tsx", start_line=1, end_line=40, origin="initial")

    deep_btn = TaskAction(name="保存渠道", file="src/ChannelForm.tsx", line=180, origin="local")
    shallow_btn = TaskAction(name="重置表单", file="src/ChannelForm.tsx", line=20, origin="local")
    base_asset = FeatureAsset(
        feature_name="渠道表单", menu_path="/channels",
        sub_use_cases=[SubUseCaseSpec(use_case_name="表单维护", description="维护渠道", actors="已登录用户", post_condition="完成", buttons=[ButtonLogicSpec(name="刷新", logic="刷新")])],
        business_rules=[BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="src/ChannelForm.tsx:1-20", description="表单校验")],
    )
    gate = VerificationGate(None, semantic_critic="off")
    snap = base_asset.model_dump()

    res_unread, _ = gate.evaluate_srs(base_asset, AnalyzePayload(feature_id="c", feature_title="渠道", entry_ref="/channels", primary_file="src/ChannelForm.tsx", mandatory_actions=[deep_btn]), ledger, turn_no=1)
    assert res_unread.passed is False and res_unread.allow_tools is True

    res_read, _ = gate.evaluate_srs(base_asset, AnalyzePayload(feature_id="c", feature_title="渠道", entry_ref="/channels", primary_file="src/ChannelForm.tsx", mandatory_actions=[shallow_btn]), ledger, turn_no=1)
    assert res_read.passed is False and res_read.allow_tools is False
    assert base_asset.model_dump() == snap
    assert compute_verification_tiers(base_asset, None) == {"BR_001": "ANCHOR"}

    tc_asset = base_asset.model_copy(update={"test_cases": [TestCaseEntity(case_id="TC_001", type="NEGATIVE", title="伪造输入", pre_condition="已登录", input_and_steps="将 loading 设为 true", expected_ui="错", expected_db="无", related_rules=["BR_999"])]})
    assert {f.code for f in VerificationGate.evaluate_cases(tc_asset)} == {"PSEUDO_UI_INPUT", "INVALID_RULE_REF"}


def test_agent_loop_orthogonal_turns_tool_pool_early_stop_and_circuit_breakers():
    class _TinyDraft(BaseModel):
        title: str

    class _ReadArgs(BaseModel):
        p: int = 1

    def _reg(output_text: str) -> ToolRegistry:
        return ToolRegistry([ToolSpec(name="read_code_lines", description="read", args_model=_ReadArgs, handler=lambda _a: output_text)])

    # 1. Token tool pool exhaustion immediately switches EXPLORE -> DRAFT + soft truncation
    p_pool = _SeqProvider([
        TurnResponse(tool_calls=[ToolCall(id="c1", name="read_code_lines", arguments={"p": 1}), ToolCall(id="c2", name="read_code_lines", arguments={"p": 2})]),
        TurnResponse(parsed_dict={"title": "done"}, content='{"title": "done"}'),
    ])
    res_pool = AgentLoop(p_pool, _reg("x" * 2_000), _TinyDraft, lambda _o, _t: GateResult(passed=True), explore_turns=3, repair_turns=1, tool_pool_tokens=200, soft_tool_output_tokens=120).run("SYS", "USR")
    assert res_pool.gate_result is not None and res_pool.gate_result.passed is True and res_pool.tool_turns == 1
    assert [c["tools"] for c in p_pool.calls] == [True, False]
    assert any("Token 软顶" in str(m.get("content") or "") for m in res_pool.messages if m.get("role") == "tool")
    assert any("工具探索 Token 池已满" in str(m.get("content") or "") for m in res_pool.messages)

    # 2. No-Progress Early Stop aborts when same-tier error count does not shrink
    p_stall = _SeqProvider([TurnResponse(parsed_dict={"title": f"v{i}"}, content=f'{{"title": "v{i}"}}') for i in range(1, 5)])
    res_stall = AgentLoop(p_stall, ToolRegistry(), _TinyDraft, lambda _o, _t: GateResult(passed=False, retry_kind="evidence", issue_signatures=("ERR:a", "ERR:b"), feedback="fix"), explore_turns=0, repair_turns=3).run("SYS", "USR")
    assert res_stall.aborted_reason == "NO_PROGRESS_EARLY_STOP" and len(p_stall.calls) == 2

    # 3. Tier-1 (evidence) -> Tier-2 (semantic) progression is NOT falsely stopped
    p_prog = _SeqProvider([TurnResponse(parsed_dict={"title": f"v{i}"}, content=f'{{"title": "v{i}"}}') for i in range(1, 4)])
    g_cnt = [0]

    def _prog_gate(_o, _t):
        g_cnt[0] += 1
        if g_cnt[0] == 1:
            return GateResult(passed=False, retry_kind="evidence", issue_signatures=("ANCHOR:a:1",), feedback="fix")
        if g_cnt[0] == 2:
            return GateResult(passed=False, retry_kind="semantic", issue_signatures=("SEM:BR_001",), feedback="fix")
        return GateResult(passed=True)

    res_prog = AgentLoop(p_prog, ToolRegistry(), _TinyDraft, _prog_gate, explore_turns=0, repair_turns=2).run("SYS", "USR")
    assert res_prog.gate_result is not None and res_prog.gate_result.passed is True and res_prog.aborted_reason == ""

    # 4. Dual circuit breakers: max_llm_calls & max_task_total_tokens
    p_calls = _SeqProvider([
        TurnResponse(tool_calls=[ToolCall(id="c1", name="read_code_lines", arguments={"p": 1})]),
        TurnResponse(tool_calls=[ToolCall(id="c2", name="read_code_lines", arguments={"p": 2})]),
        TurnResponse(parsed_dict={"title": "v1"}, content='{"title": "v1"}'),
        TurnResponse(parsed_dict={"title": "v2"}, content='{"title": "v2"}'),
    ])
    res_calls = AgentLoop(p_calls, _reg("ok"), _TinyDraft, lambda _o, t: GateResult(passed=False, retry_kind="evidence", issue_signatures=(f"E:{t}",), feedback="fix"), explore_turns=2, repair_turns=2, max_llm_calls=3).run("SYS", "USR")
    assert res_calls.aborted_reason == "CIRCUIT_BREAKER_LLM_CALLS" and res_calls.llm_calls == 3

    p_tok = _SeqProvider([TurnResponse(parsed_dict={"title": "v1"}, content='{"title": "v1"}'), TurnResponse(parsed_dict={"title": "v2"}, content='{"title": "v2"}')])
    res_tok = AgentLoop(p_tok, ToolRegistry(), _TinyDraft, lambda _o, t: GateResult(passed=False, retry_kind="evidence", issue_signatures=(f"E:{t}",), feedback="fix"), explore_turns=0, repair_turns=2, max_task_total_tokens=2_000, token_usage_fn=lambda: len(p_tok.calls) * 2_500).run("SYS", "USR")
    assert res_tok.aborted_reason == "CIRCUIT_BREAKER_TOKENS" and res_tok.llm_calls == 1


def test_agent_loop_truncation_retry_role_alternation_and_empty_shell():
    # 1. Truncation auto-degrades reasoning_effort to "none"
    p_trunc = _SeqProvider([
        TurnResponse(content='{"feature_name": "cut', truncated=True),
        TurnResponse(parsed_dict={"feature_name": "ok", "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "【契约推演】", "description": "ok"}]}),
    ])
    res_t = AgentLoop(p_trunc, ToolRegistry(), SrsDraftOutput, lambda _o, _t: GateResult(passed=True), explore_turns=0).run("sys", "usr")
    assert res_t.output is not None and [c["effort"] for c in p_trunc.calls] == [None, "none"]

    # 2. Exception retry maintains strict user/assistant role alternation
    seen_roles: List[List[str]] = []

    class _FlakyProvider(IModelProvider):
        def chat_turn(self, messages, **_kw):
            seen_roles.append([m["role"] for m in messages])
            if len(seen_roles) == 1:
                raise ValueError("malformed args")
            return TurnResponse(content='{"feature_name":"demo","business_rules":[]}', parsed_dict={"feature_name": "demo", "business_rules": []})

    res_f = AgentLoop(_FlakyProvider(), ToolRegistry(), SrsDraftOutput, lambda _o, _t: GateResult(passed=True), explore_turns=0).run("sys", "usr")
    assert res_f.output is not None and seen_roles[1] == ["system", "user", "assistant", "user"]

    # 3. Empty-shell retry drops response_schema without burning repair turns
    p_empty = _SeqProvider([
        TurnResponse(parsed_dict={"feature_name": "empty", "sub_use_cases": [], "business_rules": []}),
        TurnResponse(parsed_dict={"feature_name": "ok", "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "【契约推演】", "description": "ok"}]}),
    ])
    res_e = AgentLoop(p_empty, ToolRegistry(), SrsDraftOutput, lambda _o, _t: GateResult(passed=True), explore_turns=0, is_empty_output=lambda out: not out.sub_use_cases and not out.business_rules).run("sys", "usr")
    assert res_e.gate_result is not None and res_e.gate_result.passed is True
    assert [c["schema"] for c in p_empty.calls] == [SrsDraftOutput, None]


def test_deduplicate_tables_and_apply_feature_patch():
    assert rewrite_br_refs("BR_001, BR_009", {"BR_001": "BR_010"}) == "BR_010"
    assert rewrite_br_refs("必填（BR_009）", {"BR_001": "BR_010"}) == "必填"

    assert len(deduplicate_tables([
        TableSchemaEntity(table_name="org_member", entity_name="OrgMember", primary_key="id", key_columns=["id", "org_id"]),
        TableSchemaEntity(table_name="member", entity_name="Member", primary_key="id", key_columns=["id", "level"]),
    ])) == 2

    static_doc = TableSchemaEntity(table_name="erp_doc", entity_name="ErpDoc", primary_key="id", key_columns=["id", "title"], source_anchor="mapper/ErpDoc.xml:5")
    t_short = TableSchemaEntity(table_name="doc", entity_name="", primary_key="id", key_columns=["id", "author"])
    t_zh = TableSchemaEntity(table_name="文档表", entity_name="ErpDoc", primary_key="id", key_columns=["id", "summary"])
    merged = deduplicate_tables([t_zh, t_short, static_doc], static_tables=[static_doc])
    assert len(merged) == 1 and merged[0].table_name == "erp_doc" and set(merged[0].key_columns) == {"id", "title", "author", "summary"}

    base = FeatureAsset(
        feature_name="详情", menu_path="/detail",
        sub_use_cases=[SubUseCaseSpec(
            use_case_name="列表查询", description="查询列表", actors="已登录用户",
            page_elements=[PageElementSpec(element="数据表", description="分页展示")],
            buttons=[ButtonLogicSpec(name="查询", logic="查数据")],
            flow_steps=[UseCaseFlowStep(step_no=1, actor="用户", system_behavior="点击查询", business_rule="BR_001")],
        )],
    )
    patch = FeaturePatchOutput.model_validate({
        "upsert_sub_use_cases": [{"use_case_name": "列表查询", "description": "", "page_elements": [], "buttons": [], "flow_steps": [{"step_no": 1, "actor": "用户", "system_behavior": "刷新", "business_rule": "BR_001"}]}]
    })
    patched, _, body_changed = apply_feature_patch(base, patch)
    uc = patched.sub_use_cases[0]
    assert body_changed is True and uc.description == "查询列表" and uc.flow_steps[0].system_behavior == "刷新"
    assert len(uc.page_elements) == 1 and [b.name for b in uc.buttons] == ["查询"]
