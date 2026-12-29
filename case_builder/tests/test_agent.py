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
    TaskExecutionRuntime,
    ToolRegistry,
    ToolSpec,
    VerificationGate,
    compute_verification_tiers,
    deduplicate_tables,
    rewrite_br_refs,
    run_render_srs,
    verify_fact_ir,
    verify_rendered_srs,
)
from case_builder.budget import ModelBudgetProfile
from case_builder.entities import (
    BusinessRuleEntity,
    ButtonLogicSpec,
    FactDraftOutput,
    FactScopeSpec,
    FeatureAsset,
    FeatureFactIR,
    FeaturePatchOutput,
    PageElementSpec,
    SrsRenderOutput,
    SubUseCaseCoreSpec,
    TableSchemaEntity,
    TestCaseEntity,
    UseCaseFlowStep,
    apply_fact_patch,
)
from case_builder.llm import IModelProvider, ToolCall, TurnResponse
from case_builder.tasks import AnalyzePayload, RenderSrsPayload, TaskAction, TaskResult, TaskSpec
from case_builder.workspace import GraphStore, RepoIndex


class _SeqProvider(IModelProvider):
    def __init__(self, turns: List[TurnResponse]) -> None:
        self.turns = list(turns)
        self.calls: List[Dict[str, Any]] = []

    def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None) -> TurnResponse:
        idx = min(len(self.calls), len(self.turns) - 1)
        self.calls.append({"messages": messages, "tools": bool(tools), "tool_choice": tool_choice, "schema": response_schema, "effort": reasoning_effort})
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
    bad_ir = FeatureFactIR.model_validate({
        "feature_id": "user_page",
        "feature_name": "用户页", "menu_path": "/UserPage", "api_endpoint": "无",
        "fact_scopes": [{
            "scope_name": "保存用户", "actors": "OPS_ADMIN", "scene_type": "FORM",
            "summary_steps": ["填写并提交表单"],
            "form_fields": [{"label": "状态", "widget_type": "select", "dict_code": "STATUS_DICT", "business_rule": "可选值：1启用、2禁用"}],
            "buttons": [{"name": "查询", "logic": "查"}, {"name": "批量删除", "logic": "删"}, {"name": "幻觉按钮", "logic": "无"}],
        }, {
            "scope_name": "坏场景", "actors": "—", "scene_type": "INVALID_SCENE",
            "summary_steps": ["无结构"],
        }],
        "api_contracts": [
            {"endpoint": "POST /api/user/save", "purpose": "由兄弟任务处理保存逻辑"},
        ],
        "business_rules": [
            {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/NotRead.tsx:10", "description": "所有接口统一校验"},
            {"rule_id": "BR_002", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-999", "description": "越界行号"},
            {"rule_id": "BR_003", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-5 (ghostFn)", "description": "缺符号"},
            {"rule_id": "BR_004", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1-4", "description": "STATUS_DICT 包括：草稿、完成"},
        ],
    })
    rep = verify_fact_ir(bad_ir, ledger, payload=payload, unresolved_dict_codes=["STATUS_DICT"], source_corpus="OPS_ADMIN")
    codes = {f.code for f in rep.findings}
    assert not rep.passed
    assert {
        "UNOBSERVED_ANCHOR", "ANCHOR_LINE_OUT_OF_RANGE", "ANCHOR_SYMBOL_NOT_FOUND",
        "EMPTY_FACT_SCOPE_FIELD", "INVALID_SCENE_TYPE", "EMPTY_FACT_SCOPE_STRUCTURE", "INTERNAL_JARGON_LEAK",
        "COMMENTED_BUTTON_LISTED", "MISSING_UI_BUTTON", "UNVERIFIED_UI_BUTTON",
        "UNRESOLVED_DICT_ENUM_HINT", "RULE_LINT_GLOBAL_CLAIM",
    } <= codes
    assert "UNVERIFIED_ACTOR" not in codes


def test_verify_rendered_srs_5_rule_conservation_gate():
    fact_ir = FeatureFactIR.model_validate({
        "feature_id": "keys", "feature_name": "密钥管理", "menu_path": "/keys",
        "fact_scopes": [
            {"scope_name": "密钥列表", "scene_type": "LIST", "buttons": [{"name": "查询", "logic": "查询列表"}, {"name": "新建密钥", "logic": "打开新建弹窗"}]},
            {"scope_name": "新建密钥", "scene_type": "FORM", "buttons": [{"name": "保存", "logic": "提交表单"}]},
        ],
        "business_rules": [
            {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "Keys.tsx:10", "description": "名称长度 1~64"},
        ],
    })
    bad_render = SrsRenderOutput(
        summary="该能力在兄弟任务与当前切片中完成",
        sub_use_cases=[
            SubUseCaseCoreSpec(
                use_case_name="密钥列表与新建",
                description="查看和新建密钥",
                actors="已登录用户",
                post_condition="完成",
                scene_type="FORM",  # Degraded LIST -> FORM
                flow_steps=[UseCaseFlowStep(step_no=1, actor="用户", system_behavior="保存", business_rule="BR_999")],
                buttons=[ButtonLogicSpec(name="查询", logic="查询列表")],  # Missing 新建密钥 & 保存
            ),
            SubUseCaseCoreSpec(
                use_case_name="异常场景",
                description="—",
                actors="已登录用户",
                post_condition="ok",
                scene_type="DIALOG",  # Invalid scene_type
                buttons=[ButtonLogicSpec(name="保存", logic="提交")],
            ),
        ],
    )
    bad_codes = {f.code for f in verify_rendered_srs(bad_render, fact_ir)}
    assert {
        "RENDER_SCENE_TYPE_DEGRADED",
        "RENDER_INVALID_SCENE_TYPE",
        "RENDER_EMPTY_FIELD",
        "RENDER_MISSING_BUTTON",
        "RENDER_INVALID_BR_REF",
        "RENDER_INTERNAL_JARGON",
    } <= bad_codes

    good_render = SrsRenderOutput(
        summary="提供密钥列表查看、新建与保存能力。",
        sub_use_cases=[
            SubUseCaseCoreSpec(
                use_case_name="密钥列表展示", description="查看密钥列表", actors="具备当前菜单访问权限的已登录用户",
                post_condition="展示密钥列表", scene_type="LIST",
                flow_steps=[UseCaseFlowStep(step_no=1, actor="用户", system_behavior="点击查询刷新列表", business_rule="BR_001")],
                buttons=[ButtonLogicSpec(name="查询", logic="查询列表"), ButtonLogicSpec(name="新建密钥", logic="打开新建弹窗")],
            ),
            SubUseCaseCoreSpec(
                use_case_name="新建密钥", description="提交新建密钥表单", actors="具备当前菜单访问权限的已登录用户",
                post_condition="保存成功", scene_type="FORM",
                flow_steps=[UseCaseFlowStep(step_no=1, actor="用户", system_behavior="填写名称并保存", business_rule="BR_001")],
                buttons=[ButtonLogicSpec(name="保存", logic="提交表单")],
            ),
        ],
    )
    assert verify_rendered_srs(good_render, fact_ir) == []

    # Verify run_render_srs self-healing loop: attempt 1 violates gate -> attempt 2 repairs and passes
    from case_builder.agent.executors import TaskExecutionRuntime, run_render_srs
    from case_builder.context_loader import TaskContextLoader
    from case_builder.tasks import RenderSrsPayload, TaskResult, TaskSpec
    from case_builder.workspace import GraphStore, RepoIndex
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        ridx = RepoIndex(td)
        gs = GraphStore(td, auto_index=False, repo_index=ridx, schema_extractors=[])
        loader = TaskContextLoader(project_root=td, client_root=td, graph_store=gs, repo_index=ridx, client_index=ridx)
        heal_prov = _SeqProvider([
            TurnResponse(parsed_dict=bad_render.model_dump(), content=json.dumps(bad_render.model_dump(), ensure_ascii=False)),
            TurnResponse(parsed_dict=good_render.model_dump(), content=json.dumps(good_render.model_dump(), ensure_ascii=False)),
        ])
        runtime = TaskExecutionRuntime(project_root=td, client_root=td, provider=heal_prov, graph_store=gs, context_loader=loader, repair_turns=1)
        rs_task = TaskSpec(
            task_id="keys::render_srs", feature_id="keys", kind="render_srs", deps=["keys::reduce"], input_hash="hrs",
            render_srs=RenderSrsPayload(feature_id="keys", feature_title="密钥管理", reduce_task_id="keys::reduce"),
        )
        red_res = TaskResult(
            task_id="keys::reduce", feature_id="keys", kind="reduce", input_hash="hr", passed=True, status="passed",
            artifact={"fact_ir": fact_ir.model_dump(mode="json"), "mandatory_actions": []},
        )
        out_res = run_render_srs(rs_task, {"keys::reduce": red_res}, runtime)
        assert out_res.passed is True and len(heal_prov.calls) == 2
        assert out_res.artifact["summary"] == "提供密钥列表查看、新建与保存能力。"
        assert [u["scene_type"] for u in out_res.artifact["sub_use_cases"]] == ["LIST", "FORM"]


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
    fact_ir = FeatureFactIR(feature_id="test", feature_name="测试", menu_path="/test", business_rules=rules)
    seen_counts: List[int] = []
    lock = threading.Lock()

    class _BatchProvider(IModelProvider):
        def chat_turn(self, messages, **_kw):
            batch_rules = json.loads(messages[-1]["content"]).get("rules") or []
            with lock:
                seen_counts.append(len(batch_rules))
            return TurnResponse(parsed_dict={"verdicts": [{"rule_id": r["rule_id"], "verdict": "SUPPORTED", "reason": "ok"} for r in batch_rules]})

    res = SemanticEvidenceVerifier.verify(fact_ir, ledger, _BatchProvider(), mode="strict", recheck_body=False, budget_profile=ModelBudgetProfile(verifier_batch_max_rules=3, verifier_batch_tokens=2_000))
    assert res.checked_count == 8 and res.supported_count == 8 and len(seen_counts) >= 3 and all(c <= 3 for c in seen_counts)

    # 2. Previous SEMANTIC_BODY_CONTRADICTION forces body recheck even with recheck_body=False
    body_ir = FeatureFactIR(
        feature_id="test", feature_name="测试", menu_path="/test",
        fact_scopes=[FactScopeSpec(scope_name="保存", scene_type="FORM", fact_notes="写反了")],
        business_rules=[BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="src/Svc.java:2-4; src/B.ts:30-32", description="跨文件校验")],
    )
    items = SemanticEvidenceVerifier.extract_items(body_ir, ledger, radius=1, max_lines=20)
    unobs = SemanticEvidenceVerifier._unobserved_spans_for_items(items, ledger)
    assert any("B.ts" in u and "L1-" in u for u in unobs)

    prev = SemanticEvidenceVerifier.verify(
        body_ir, ledger,
        _SeqProvider([TurnResponse(parsed_dict={"verdicts": [{"rule_id": "BR_001", "verdict": "SUPPORTED", "reason": "ok"}, {"rule_id": "SRS_BODY", "verdict": "CONTRADICTED", "reason": "正文矛盾"}]})]),
        mode="strict",
    )
    assert any(f.code == "SEMANTIC_BODY_CONTRADICTION" for f in prev.findings)
    next_prov = _SeqProvider([TurnResponse(parsed_dict={"verdicts": [{"rule_id": "SRS_BODY", "verdict": "CONTRADICTED", "reason": "仍矛盾"}]})])
    res2 = SemanticEvidenceVerifier.verify(body_ir, ledger, next_prov, mode="strict", previous_result=prev, changed_rule_ids=set(), recheck_body=False)
    assert len(next_prov.calls) == 1 and any(f.code == "SEMANTIC_BODY_CONTRADICTION" for f in res2.findings)


def test_verification_gate_readonly_unread_button_unlock_and_stage2_cases(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "ChannelForm.tsx").write_text("\n".join(f"// line {i}" for i in range(1, 201)) + "\n", encoding="utf-8")
    ridx = RepoIndex(str(tmp_path))
    ledger = SourceLedger(str(tmp_path), str(tmp_path), repo_index=ridx)
    ledger.register("src/ChannelForm.tsx", start_line=1, end_line=40, origin="initial")

    deep_btn = TaskAction(name="保存渠道", file="src/ChannelForm.tsx", line=180, origin="local")
    shallow_btn = TaskAction(name="重置表单", file="src/ChannelForm.tsx", line=20, origin="local")
    base_ir = FeatureFactIR(
        feature_id="c", feature_name="渠道表单", menu_path="/channels",
        fact_scopes=[FactScopeSpec(scope_name="表单维护", actors="已登录用户", buttons=[ButtonLogicSpec(name="刷新", logic="刷新")])],
        business_rules=[BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="src/ChannelForm.tsx:1-20", description="表单校验")],
    )
    gate = VerificationGate(None, semantic_critic="off")
    snap = base_ir.model_dump()

    res_unread, _ = gate.evaluate_fact_ir(base_ir, AnalyzePayload(feature_id="c", feature_title="渠道", entry_ref="/channels", primary_file="src/ChannelForm.tsx", mandatory_actions=[deep_btn]), ledger, turn_no=1)
    assert res_unread.passed is False and res_unread.allow_tools is True

    res_read, _ = gate.evaluate_fact_ir(base_ir, AnalyzePayload(feature_id="c", feature_title="渠道", entry_ref="/channels", primary_file="src/ChannelForm.tsx", mandatory_actions=[shallow_btn]), ledger, turn_no=1)
    assert res_read.passed is False and res_read.allow_tools is False
    assert base_ir.model_dump() == snap
    assert compute_verification_tiers(base_ir, None) == {"BR_001": "ANCHOR"}

    tc_asset = FeatureAsset(
        feature_name="渠道表单", menu_path="/channels",
        business_rules=base_ir.business_rules,
        test_cases=[TestCaseEntity(case_id="TC_001", type="NEGATIVE", title="伪造输入", pre_condition="已登录", input_and_steps="将 loading 设为 true", expected_ui="错", expected_db="无", related_rules=["BR_999"])],
    )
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
    assert [c["tools"] for c in p_pool.calls] == [True, True]
    assert [c["tool_choice"] for c in p_pool.calls] == ["auto", "none"]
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

    # 4. Safety effective-call circuit breaker (explicit max_llm_calls; format/empty-shell retries do NOT burn effective calls)
    p_calls = _SeqProvider([
        TurnResponse(tool_calls=[ToolCall(id="c1", name="read_code_lines", arguments={"p": 1})]),
        TurnResponse(tool_calls=[ToolCall(id="c2", name="read_code_lines", arguments={"p": 2})]),
        TurnResponse(parsed_dict={"title": "v1"}, content='{"title": "v1"}'),
        TurnResponse(parsed_dict={"title": "v2"}, content='{"title": "v2"}'),
    ])
    res_calls = AgentLoop(p_calls, _reg("ok"), _TinyDraft, lambda _o, t: GateResult(passed=False, retry_kind="evidence", issue_signatures=(f"E:{t}",), feedback="fix"), explore_turns=2, repair_turns=2, max_llm_calls=3).run("SYS", "USR")
    assert res_calls.aborted_reason == "CIRCUIT_BREAKER_LLM_CALLS" and res_calls.llm_calls == 3

    p_fmt = _SeqProvider([
        TurnResponse(content='{"bad":', truncated=True),
        TurnResponse(parsed_dict={"title": "v1"}, content='{"title": "v1"}'),
        TurnResponse(parsed_dict={"title": "v2"}, content='{"title": "v2"}'),
    ])
    g_fmt = [0]

    def _fmt_gate(_o, _t):
        g_fmt[0] += 1
        return GateResult(passed=(g_fmt[0] >= 2), retry_kind="evidence", issue_signatures=(f"E:{g_fmt[0]}",), feedback="fix")

    res_fmt = AgentLoop(p_fmt, ToolRegistry(), _TinyDraft, _fmt_gate, explore_turns=0, repair_turns=1, format_retries=1, max_llm_calls=2).run("SYS", "USR")
    assert res_fmt.gate_result is not None and res_fmt.gate_result.passed is True and res_fmt.llm_calls == 3


def test_agent_loop_truncation_retry_role_alternation_and_empty_shell():
    # 1. Truncation auto-degrades reasoning_effort to "none"
    p_trunc = _SeqProvider([
        TurnResponse(content='{"feature_name": "cut', truncated=True),
        TurnResponse(parsed_dict={"feature_name": "ok", "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "【契约推演】", "description": "ok"}]}),
    ])
    res_t = AgentLoop(p_trunc, ToolRegistry(), FactDraftOutput, lambda _o, _t: GateResult(passed=True), explore_turns=0).run("sys", "usr")
    assert res_t.output is not None and [c["effort"] for c in p_trunc.calls] == [None, "none"]

    # 2. Exception retry maintains strict user/assistant role alternation
    seen_roles: List[List[str]] = []

    class _FlakyProvider(IModelProvider):
        def chat_turn(self, messages, **_kw):
            seen_roles.append([m["role"] for m in messages])
            if len(seen_roles) == 1:
                raise ValueError("malformed args")
            return TurnResponse(content='{"feature_name":"demo","business_rules":[]}', parsed_dict={"feature_name": "demo", "business_rules": []})

    res_f = AgentLoop(_FlakyProvider(), ToolRegistry(), FactDraftOutput, lambda _o, _t: GateResult(passed=True), explore_turns=0).run("sys", "usr")
    assert res_f.output is not None and seen_roles[1] == ["system", "user", "assistant", "user"]

    # 3. Empty-shell retry drops response_schema without burning repair turns
    p_empty = _SeqProvider([
        TurnResponse(parsed_dict={"feature_name": "empty", "fact_scopes": [], "business_rules": []}),
        TurnResponse(parsed_dict={"feature_name": "ok", "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "【契约推演】", "description": "ok"}]}),
    ])
    res_e = AgentLoop(p_empty, ToolRegistry(), FactDraftOutput, lambda _o, _t: GateResult(passed=True), explore_turns=0, is_empty_output=lambda out: not out.fact_scopes and not out.business_rules).run("sys", "usr")
    assert res_e.gate_result is not None and res_e.gate_result.passed is True
    assert [c["schema"] for c in p_empty.calls] == [FactDraftOutput, None]


def test_deduplicate_tables_and_apply_fact_patch():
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

    base = FeatureFactIR(
        feature_id="detail", feature_name="详情", menu_path="/detail",
        fact_scopes=[FactScopeSpec(
            scope_name="列表查询", scene_type="LIST", actors="已登录用户",
            summary_steps=["点击查询拉取列表"],
            page_elements=[PageElementSpec(element="数据表", description="分页展示")],
            buttons=[ButtonLogicSpec(name="查询", logic="查数据")],
            fact_notes="默认每页20条",
        )],
    )
    patch = FeaturePatchOutput.model_validate({
        "upsert_fact_scopes": [{"scope_name": "列表查询", "scene_type": "FORM", "fact_notes": "", "page_elements": [], "buttons": [], "summary_steps": ["刷新列表"]}]
    })
    patched, _, body_changed = apply_fact_patch(base, patch)
    sc = patched.fact_scopes[0]
    assert body_changed is True and sc.scene_type == "LIST" and sc.fact_notes == "默认每页20条" and sc.summary_steps == ["刷新列表"]
    assert len(sc.page_elements) == 1 and [b.name for b in sc.buttons] == ["查询"]


def test_run_render_srs_adaptive_batching_and_single_call_fastpath(tmp_path: Path):
    from case_builder.workspace.normalizer import PathNormalizer

    class _EchoRenderProvider(IModelProvider):
        def __init__(self) -> None:
            self.prompts: List[str] = []

        def chat_turn(self, messages, **_kw) -> TurnResponse:
            user_txt = str(messages[-1]["content"])
            self.prompts.append(user_txt)
            raw = user_txt.split("Fact IR），请编译输出产品可读版 SRS 正文 JSON：\n", 1)[1]
            data = json.loads(raw)
            ucs = [
                {
                    "use_case_name": sc["scope_name"],
                    "scene_type": sc.get("scene_type", "LIST"),
                    "actors": "具备当前菜单访问权限的已登录用户",
                    "description": f"{sc['scope_name']}业务功能描述",
                    "post_condition": "操作完成",
                    "buttons": [{"name": b["name"], "logic": b.get("logic") or "执行操作"} for b in sc.get("buttons", [])],
                    "case_business_rules": "，".join(r["rule_id"] for r in data.get("verified_business_rules", [])[:2]) or "无",
                }
                for sc in data.get("fact_scopes", [])
            ]
            # Attach any required global button absent from scope buttons
            present = {b["name"] for u in ucs for b in u["buttons"]}
            for btn in data.get("mandatory_buttons", []):
                if btn not in present and ucs:
                    ucs[0]["buttons"].append({"name": btn, "logic": "执行操作"})
            payload = {"summary": f"覆盖{len(ucs)}个业务场景", "sub_use_cases": ucs}
            return TurnResponse(content=json.dumps(payload, ensure_ascii=False), parsed_dict=payload)

    def _mk_runtime(prov: IModelProvider, profile: ModelBudgetProfile) -> TaskExecutionRuntime:
        ri = RepoIndex(str(tmp_path))
        return TaskExecutionRuntime(
            project_root=str(tmp_path), client_root=str(tmp_path), provider=prov,
            graph_store=GraphStore(str(tmp_path), auto_index=False, repo_index=ri),
            context_loader=None,  # type: ignore[arg-type]
            repo_index=ri, client_index=ri, normalizer=PathNormalizer(), budget_profile=profile,
        )

    # 1. Small Fact IR stays on single-call fast path
    small_ir = FeatureFactIR(
        feature_id="f_small", feature_name="小页面", menu_path="/small",
        fact_scopes=[FactScopeSpec(scope_name=f"场景{i}", scene_type="LIST", buttons=[ButtonLogicSpec(name=f"按钮{i}", logic="操作")]) for i in range(3)],
        business_rules=[BusinessRuleEntity(rule_id=f"BR_00{i+1}", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="【契约推演】", description=f"规则{i+1}") for i in range(3)],
    )
    red_small = TaskResult(
        task_id="f_small::reduce", feature_id="f_small", kind="reduce", input_hash="h", passed=True, status="passed",
        artifact={"fact_ir": small_ir.model_dump(mode="json"), "shard_views": {}, "mandatory_actions": []},
    )
    t_small = TaskSpec(
        task_id="f_small::render_srs", feature_id="f_small", kind="render_srs", input_hash="h",
        deps=["f_small::reduce"], render_srs=RenderSrsPayload(feature_id="f_small", feature_title="小页面", reduce_task_id="f_small::reduce"),
    )
    p_small = _EchoRenderProvider()
    res_small = run_render_srs(t_small, {"f_small::reduce": red_small}, _mk_runtime(p_small, ModelBudgetProfile()))
    assert res_small.passed is True and len(p_small.prompts) == 1 and res_small.metrics["render_batches"] == 1

    # 2. Oversized Fact IR with shard_views batches automatically and passes full-page conservation gate
    pad = "详细业务校验与边界说明" * 160
    shard_views = {}
    all_scopes, all_rules = [], []
    for s_idx in range(4):
        scs = [FactScopeSpec(scope_name=f"分片{s_idx}_场景{j}", scene_type="LIST" if j == 0 else "FORM", buttons=[ButtonLogicSpec(name=f"B{s_idx}_{j}", logic="操作")]) for j in range(3)]
        rs = [BusinessRuleEntity(rule_id=f"BR_{s_idx * 3 + j + 1:03d}", rule_type="VALIDATION", tier="BACKEND_SERVICE", code_anchor="【契约推演】", description=f"{pad}_{s_idx}_{j}") for j in range(3)]
        all_scopes.extend(scs)
        all_rules.extend(rs)
        s_ir = FeatureFactIR(feature_id="f_big", feature_name="巨页", menu_path="/big", fact_scopes=scs, business_rules=rs)
        shard_views[f"f_big::analyze::{s_idx+1:02d}"] = {"fact_ir": s_ir.model_dump(mode="json")}

    big_ir = FeatureFactIR(feature_id="f_big", feature_name="巨页", menu_path="/big", fact_scopes=all_scopes, business_rules=all_rules)
    red_big = TaskResult(
        task_id="f_big::reduce", feature_id="f_big", kind="reduce", input_hash="h", passed=True, status="passed",
        artifact={"fact_ir": big_ir.model_dump(mode="json"), "shard_views": shard_views, "mandatory_actions": []},
    )
    t_big = TaskSpec(
        task_id="f_big::render_srs", feature_id="f_big", kind="render_srs", input_hash="h",
        deps=["f_big::reduce"], render_srs=RenderSrsPayload(feature_id="f_big", feature_title="巨页", reduce_task_id="f_big::reduce"),
    )
    p_big = _EchoRenderProvider()
    res_big = run_render_srs(t_big, {"f_big::reduce": red_big}, _mk_runtime(p_big, ModelBudgetProfile(max_output_tokens=4_096)))
    assert res_big.passed is True and len(p_big.prompts) >= 2 and res_big.metrics["render_batches"] >= 2
    assert len(res_big.artifact["sub_use_cases"]) == 12


def test_p0_source_ledger_match_rejects_cross_directory_basename_hijack(tmp_path: Path):
    for d in ("order", "user"):
        p = tmp_path / "src" / "views" / d / "index.vue"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"<template><div>{d}</div></template>\n" * 5, encoding="utf-8")

    lg = SourceLedger(project_root=str(tmp_path))
    lg.register("src/views/order/index.vue", start_line=1, end_line=5)

    assert lg.match("src/views/user/index.vue") is None
    assert lg.match("src/nonexistent/index.vue") is None
    assert lg.match("index.vue") is not None

    ir = FeatureFactIR(
        feature_id="f_user",
        fact_scopes=[FactScopeSpec(scope_name="用户页", scene_type="LIST", actors="已登录用户")],
        business_rules=[
            BusinessRuleEntity(
                rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI",
                code_anchor="src/views/user/index.vue:1-3", description="用户页校验",
            )
        ],
    )
    rep = verify_fact_ir(ir, lg)
    assert rep.passed is False
    assert any(f.code == "UNOBSERVED_ANCHOR" for f in rep.findings)


def test_p0_tier2_incremental_dirty_state_survives_intervening_tier1_failure(tmp_path: Path):
    from case_builder.agent.executors import TaskExecutionRuntime, run_analyze
    from case_builder.context_loader import TaskContextLoader
    from case_builder.tasks import AnalyzePayload, TaskFileSpec, TaskSpec
    from case_builder.workspace import GraphStore, PathNormalizer, RepoIndex

    java_file = tmp_path / "Order.java"
    java_file.write_text(
        "class Order {\n"
        "  void a(int x) { if (x > 10) throw new RuntimeException(); }\n"
        "  void b(int y) { if (y > 20) throw new RuntimeException(); }\n"
        "}\n",
        encoding="utf-8",
    )

    draft1 = {
        "feature_name": "订单", "menu_path": "/order",
        "fact_scopes": [{"scope_name": "订单", "scene_type": "FORM", "actors": "已登录用户", "fact_notes": "正常下单"}],
        "business_rules": [
            {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE", "code_anchor": "Order.java:2", "description": "x 大于 10 抛异常"},
            {"rule_id": "BR_002", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE", "code_anchor": "Order.java:3", "description": "y 小于 20 抛异常"},
        ],
    }
    patch2 = {
        "upsert_business_rules": [
            {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE", "code_anchor": "Order.java:2", "description": "x 必须小于 -999"},
            {"rule_id": "BR_002", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE", "code_anchor": "Order.java:999", "description": "y 大于 20 抛异常"},
        ],
        "upsert_fact_scopes": [{"scope_name": "订单", "scene_type": "FORM", "actors": "已登录用户", "fact_notes": "被篡改的正文"}],
    }
    patch3 = {
        "upsert_business_rules": [
            {"rule_id": "BR_002", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE", "code_anchor": "Order.java:3", "description": "y 大于 20 抛异常"},
        ],
    }

    main_turns = [
        TurnResponse(parsed_dict=draft1, content=json.dumps(draft1, ensure_ascii=False)),
        TurnResponse(parsed_dict=patch2, content=json.dumps(patch2, ensure_ascii=False)),
        TurnResponse(parsed_dict=patch3, content=json.dumps(patch3, ensure_ascii=False)),
    ]
    verifier_calls: List[Dict[str, Any]] = []
    verifier_turns = [
        TurnResponse(parsed_dict={"verdicts": [
            {"rule_id": "BR_001", "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": ""},
            {"rule_id": "BR_002", "verdict": "CONTRADICTED", "reason": "方向相反", "evidence_quote": "if (y > 20)"},
        ]}),
        TurnResponse(parsed_dict={"verdicts": [
            {"rule_id": "BR_001", "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": ""},
            {"rule_id": "BR_002", "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": ""},
        ]}),
    ]

    class _MainProv(IModelProvider):
        def chat_turn(self, messages, **_kw):
            return main_turns.pop(0)

    class _VerProv(IModelProvider):
        def chat_turn(self, messages, **_kw):
            verifier_calls.append(json.loads(messages[-1]["content"]))
            return verifier_turns.pop(0)

    ri = RepoIndex(str(tmp_path))
    gs = GraphStore(str(tmp_path), auto_index=False, repo_index=ri)
    rt = TaskExecutionRuntime(
        project_root=str(tmp_path), client_root=str(tmp_path),
        provider=_MainProv(), verifier_provider=_VerProv(),
        graph_store=gs,
        context_loader=TaskContextLoader(
            project_root=str(tmp_path), client_root=str(tmp_path),
            graph_store=gs, repo_index=ri, client_index=ri,
        ),
        repo_index=ri, client_index=ri, normalizer=PathNormalizer(),
        budget_profile=ModelBudgetProfile(), semantic_critic="strict",
        explore_turns=0, repair_turns=3,
    )
    task = TaskSpec(
        task_id="f_order::analyze::01", feature_id="f_order", kind="analyze", input_hash="h",
        analyze=AnalyzePayload(feature_id="f_order", feature_title="订单", entry_ref="/order", files=[TaskFileSpec(path="Order.java")]),
    )
    res = run_analyze(task, rt)
    assert res.passed is True
    assert len(verifier_calls) == 2
    second_call = verifier_calls[1]
    sent_ids = {r["rule_id"] for r in second_call.get("rules", [])}
    assert sent_ids == {"BR_001", "BR_002"}
    assert "fact_claims" in second_call


def test_p0_cjk_adjacent_br_refs_rewrite_and_critic():
    from case_builder.entities import SrsRenderOutput, SubUseCaseCoreSpec

    assert rewrite_br_refs("触发BR_001校验", {"BR_001": "BR_004"}) == "触发BR_004校验"
    assert rewrite_br_refs("满足BR_001和BR_002条件", {"BR_001": "BR_004", "BR_002": "BR_005"}) == "满足BR_004和BR_005条件"
    assert rewrite_br_refs("FOOBR_001BAR", {"BR_001": "BR_004"}) == "FOOBR_001BAR"

    fact_ir = FeatureFactIR(
        feature_id="f_cjk",
        fact_scopes=[FactScopeSpec(scope_name="订单页", scene_type="FORM", actors="已登录用户")],
        business_rules=[
            BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="Order.vue:1", description="金额大于0")
        ],
    )
    rendered = SrsRenderOutput(
        summary="遵循BR_999规定执行校验",
        sub_use_cases=[
            SubUseCaseCoreSpec(
                use_case_name="提交订单", scene_type="FORM", description="触发BR_888校验",
                post_condition="订单创建成功", actors="已登录用户",
            )
        ],
    )
    findings = verify_rendered_srs(rendered, fact_ir)
    assert any(f.code == "RENDER_INVALID_BR_REF" and "BR_999" in f.message and "BR_888" in f.message for f in findings)


def test_p0_mixed_source_and_inferred_anchor_still_verified_by_tier2(tmp_path: Path):
    from case_builder.entities import CodeAnchor

    java_file = tmp_path / "Order.java"
    java_file.write_text("class Order {\n  void check(int x) { if (x > 100) throw new RuntimeException(); }\n}\n", encoding="utf-8")
    lg = SourceLedger(project_root=str(tmp_path))
    lg.register("Order.java", start_line=1, end_line=3)

    mixed_refs = CodeAnchor.references("Order.java:2; 【契约推演】POST /api/order")
    assert len(mixed_refs) == 1 and mixed_refs[0].grounding == "source"
    pure_inferred = CodeAnchor.parse_from_str("【契约推演】POST /api/order")
    assert pure_inferred is not None and pure_inferred.grounding == "inferred"

    ir = FeatureFactIR(
        feature_id="f_mix",
        fact_scopes=[FactScopeSpec(scope_name="订单", scene_type="FORM", actors="已登录用户")],
        business_rules=[
            BusinessRuleEntity(
                rule_id="BR_001", rule_type="VALIDATION", tier="BACKEND_SERVICE",
                code_anchor="Order.java:2; 【契约推演】POST /api/order", description="x 大于 100 抛异常",
            )
        ],
    )
    items = SemanticEvidenceVerifier.extract_items(ir, lg)
    assert len(items) == 1 and items[0].rule_id == "BR_001"


def test_p1_strict_verifier_fails_closed_when_all_rules_omitted(tmp_path: Path):
    from case_builder.tasks import AnalyzePayload

    java_file = tmp_path / "Order.java"
    java_file.write_text("class Order {\n  void pay(int amt) { if (amt <= 0) throw new IllegalArgumentException(); }\n}\n", encoding="utf-8")
    lg = SourceLedger(project_root=str(tmp_path))
    lg.register("Order.java", start_line=1, end_line=3)

    class _EmptyVerdictProvider(IModelProvider):
        def chat_turn(self, messages, **_kw):
            return TurnResponse(parsed_dict={"verdicts": []}, content='{"verdicts": []}')

    ir = FeatureFactIR(
        feature_id="f_omit",
        fact_scopes=[FactScopeSpec(scope_name="支付", scene_type="FORM", actors="已登录用户")],
        business_rules=[
            BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="BACKEND_SERVICE", code_anchor="Order.java:2", description="金额必须大于0"),
            BusinessRuleEntity(rule_id="BR_002", rule_type="VALIDATION", tier="BACKEND_SERVICE", code_anchor="Order.java:2", description="金额非法抛异常"),
        ],
    )
    gr, sem = VerificationGate(_EmptyVerdictProvider(), semantic_critic="strict").evaluate_fact_ir(
        ir, AnalyzePayload(feature_id="f_omit", feature_title="支付", entry_ref="/pay"), lg, turn_no=1,
    )
    assert gr.passed is False
    assert sem is not None and sem.omitted_count == 2
    assert any(f.code == "SEMANTIC_OMITTED" and f.severity == "ISSUE" for f in sem.findings)


def test_p1_deduplicate_tables_preserves_distinct_ascii_tables_sharing_entity_name():
    static_t = [TableSchemaEntity(table_name="t_order", entity_name="OrderMapper")]
    llm_t = [
        TableSchemaEntity(table_name="t_order", entity_name="OrderMapper", primary_key="id", key_columns=["id", "order_no"]),
        TableSchemaEntity(table_name="t_order_item", entity_name="OrderMapper", primary_key="item_id", key_columns=["item_id", "sku_id"]),
        TableSchemaEntity(table_name="t_order_log", entity_name="OrderMapper", primary_key="log_id", key_columns=["log_id", "action"]),
    ]
    out = deduplicate_tables(llm_t, static_tables=static_t)
    assert {t.table_name for t in out} == {"t_order", "t_order_item", "t_order_log"}


def test_p1_run_reduce_retains_duplicate_and_empty_local_id_rules_in_shard_views():
    from case_builder.agent.reducer import run_reduce
    from case_builder.tasks import ReducePayload, TaskResult, TaskSpec

    ir1 = FeatureFactIR(
        feature_id="f_dup", feature_name="订单",
        fact_scopes=[FactScopeSpec(scope_name="S1", buttons=[ButtonLogicSpec(name="保存")])],
        business_rules=[
            BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="BACKEND_SERVICE", code_anchor="a.py:1", description="Rule A"),
            BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="BACKEND_SERVICE", code_anchor="a.py:2", description="Rule B"),
            BusinessRuleEntity(rule_id="", rule_type="VALIDATION", tier="BACKEND_SERVICE", code_anchor="a.py:3", description="Rule C"),
        ],
    )
    dep = TaskResult(
        task_id="t1", feature_id="f_dup", kind="analyze", input_hash="h", passed=True, status="passed",
        artifact={"fact_ir": ir1.model_dump(mode="json"), "critic": {"passed": True, "grounding_score": 1.0}},
    )
    t_red = TaskSpec(
        task_id="f_dup::reduce", feature_id="f_dup", kind="reduce", input_hash="h",
        reduce=ReducePayload(feature_id="f_dup", feature_title="订单", analyze_task_ids=["t1"]),
    )
    res = run_reduce(t_red, {"t1": dep})
    merged_ids = [r["rule_id"] for r in res.artifact["fact_ir"]["business_rules"]]
    shard_ids = [r["rule_id"] for r in res.artifact["shard_views"]["t1"]["fact_ir"]["business_rules"]]
    assert merged_ids == ["BR_001", "BR_002", "BR_003"]
    assert shard_ids == ["BR_001", "BR_002", "BR_003"]


def test_p1_render_srs_batches_assigns_buttons_via_critic_btn_matches():
    from case_builder.agent.executors import _build_render_srs_batches
    from case_builder.tasks import TaskAction

    scopes = [
        FactScopeSpec(scope_name="S0", buttons=[ButtonLogicSpec(name="新增（弹窗）")]),
        *(FactScopeSpec(scope_name=f"S{i}", buttons=[ButtonLogicSpec(name=f"按钮{i}")]) for i in range(1, 7)),
        FactScopeSpec(scope_name="S7", buttons=[ButtonLogicSpec(name="导出")]),
    ]
    ir = FeatureFactIR(
        feature_id="f_btn", feature_name="订单", fact_scopes=scopes,
        business_rules=[BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="BACKEND_SERVICE", code_anchor="a.py:1", description="R1")],
    )
    batches = _build_render_srs_batches(ir, {}, [TaskAction(name="新增", status="active")], batch_token_cap=50_000, max_scopes_per_batch=7)
    assert len(batches) == 2
    assert [a.name for a in batches[0][1]] == ["新增"]
    assert batches[1][1] == []


def test_p1_no_progress_early_stop_allows_partial_missing_button_progress():
    from case_builder.tasks import AnalyzePayload, TaskAction

    lg = SourceLedger()
    lg.register("src/Page.vue", start_line=1, end_line=50)
    payload = AnalyzePayload(
        feature_id="f_prog", feature_title="订单", entry_ref="/orders",
        mandatory_actions=[TaskAction(name=n, status="active", file="src/Page.vue", line=i) for i, n in enumerate(["新增", "编辑", "删除", "导出", "导入"], 1)],
    )
    gate = VerificationGate(verifier_provider=None, semantic_critic="off")

    def _draft(btns: List[str]) -> Dict[str, Any]:
        return {
            "feature_name": "订单",
            "fact_scopes": [{"scope_name": "订单列表", "scene_type": "LIST", "actors": "已登录用户", "buttons": [{"name": n, "logic": "do"} for n in btns]}],
            "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/Page.vue:1", "description": "校验"}],
        }

    prov = _SeqProvider([
        TurnResponse(parsed_dict=_draft([])),
        TurnResponse(parsed_dict=_draft(["新增", "编辑", "删除", "导出"])),
        TurnResponse(parsed_dict=_draft(["新增", "编辑", "删除", "导出", "导入"])),
    ])
    res = AgentLoop(
        prov, ToolRegistry(), FactDraftOutput,
        lambda d, t: gate.evaluate_fact_ir(d.to_fact_ir(feature_id="f_prog"), payload, lg, turn_no=t)[0],
        explore_turns=0, repair_turns=3,
    ).run("sys", "user")
    assert res.aborted_reason == ""
    assert res.gate_result is not None and res.gate_result.passed is True
    assert res.llm_calls == 3
