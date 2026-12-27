"""M3-A tests: v5 AgentLoop orthogonal turns/circuit-breakers & end-to-end TaskExecutors (`run_analyze`/`run_reduce`/`run_testcase`)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel

from case_builder.agent.executors import (
    TaskExecutionRuntime,
    assemble_final_feature_asset,
    build_task_executor,
)
from case_builder.agent.loop import AgentLoop, GateResult
from case_builder.agent.tools import ToolRegistry, ToolSpec
from case_builder.budget import ModelBudgetProfile
from case_builder.context_loader import TaskContextLoader
from case_builder.entities import SrsDraftOutput, Stage2TestCasesOutput, TableSchemaEntity
from case_builder.llm.provider import IModelProvider, ToolCall, TurnResponse
from case_builder.manifest import ManifestV3
from case_builder.planner import TaskPlanner
from case_builder.scheduler import TaskScheduler
from case_builder.workspace import BackendSlice, GraphStore, ISchemaExtractor, RepoIndex


class _TinyDraft(BaseModel):
    title: str


class _ReadArgs(BaseModel):
    p: int = 1


class _SeqProvider(IModelProvider):
    def __init__(self, turns: List[TurnResponse]) -> None:
        self.turns = list(turns)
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
        response_schema: Optional[Any] = None,
    ) -> TurnResponse:
        idx = min(len(self.calls), len(self.turns) - 1)
        self.calls.append({"tools": bool(tools), "schema": response_schema, "msg_count": len(messages)})
        return self.turns[idx]


def _make_dummy_registry(output_text: str) -> ToolRegistry:
    return ToolRegistry([
        ToolSpec(
            name="read_code_lines",
            description="read lines",
            args_model=_ReadArgs,
            handler=lambda _args: output_text,
        )
    ])


def test_agent_loop_v5_tool_pool_no_progress_stop_and_dual_circuit_breakers():
    # 1. Token tool pool exhaustion immediately switches EXPLORE -> DRAFT on next turn
    p_pool = _SeqProvider([
        TurnResponse(tool_calls=[
            ToolCall(id="c1", name="read_code_lines", arguments={"p": 1}),
            ToolCall(id="c2", name="read_code_lines", arguments={"p": 2}),
        ]),
        TurnResponse(parsed_dict={"title": "done"}, content='{"title": "done"}'),
    ])
    res_pool = AgentLoop(
        p_pool,
        _make_dummy_registry("x" * 2_000),
        _TinyDraft,
        lambda _obj, _t: GateResult(passed=True),
        explore_turns=3,
        repair_turns=1,
        tool_pool_tokens=200,
        soft_tool_output_tokens=120,
    ).run("SYS", "USR")
    assert res_pool.gate_result is not None and res_pool.gate_result.passed is True
    assert res_pool.tool_turns == 1
    assert [c["tools"] for c in p_pool.calls] == [True, False]
    assert any("工具探索 Token 池已满" in str(m.get("content") or "") for m in res_pool.messages)

    # 2. No-Progress Early Stop aborts immediately when same-tier error count does not strictly shrink
    p_stall = _SeqProvider([TurnResponse(parsed_dict={"title": f"v{i}"}, content=f'{{"title": "v{i}"}}') for i in range(1, 5)])
    g_calls = [0]

    def _stall_gate(_obj, _turn):
        g_calls[0] += 1
        return GateResult(passed=False, retry_kind="evidence", issue_signatures=("ERR:a", "ERR:b"), feedback="fix")

    res_stall = AgentLoop(p_stall, ToolRegistry(), _TinyDraft, _stall_gate, explore_turns=0, repair_turns=3).run("SYS", "USR")
    assert res_stall.aborted_reason == "NO_PROGRESS_EARLY_STOP"
    assert g_calls[0] == 2
    assert len(p_stall.calls) == 2

    # 3. Tier-1 (evidence) -> Tier-2 (semantic) progression is NOT falsely stopped by No-Progress Early Stop
    p_prog = _SeqProvider([TurnResponse(parsed_dict={"title": f"v{i}"}, content=f'{{"title": "v{i}"}}') for i in range(1, 4)])
    g_prog = [0]

    def _prog_gate(_obj, _turn):
        g_prog[0] += 1
        if g_prog[0] == 1:
            return GateResult(passed=False, retry_kind="evidence", issue_signatures=("ANCHOR_LINE_UNOBSERVED:a.py:1",), feedback="fix anchor")
        if g_prog[0] == 2:
            return GateResult(passed=False, retry_kind="semantic", issue_signatures=("SEMANTIC_CONTRADICTION:BR_001",), feedback="fix sem")
        return GateResult(passed=True)

    res_prog = AgentLoop(p_prog, ToolRegistry(), _TinyDraft, _prog_gate, explore_turns=0, repair_turns=2).run("SYS", "USR")
    assert res_prog.gate_result is not None and res_prog.gate_result.passed is True
    assert res_prog.aborted_reason == ""
    assert g_prog[0] == 3

    # 4. Circuit Breaker #1: max_llm_calls hard cap
    p_calls = _SeqProvider([
        TurnResponse(tool_calls=[ToolCall(id="c1", name="read_code_lines", arguments={"p": 1})]),
        TurnResponse(tool_calls=[ToolCall(id="c2", name="read_code_lines", arguments={"p": 2})]),
        TurnResponse(parsed_dict={"title": "v1"}, content='{"title": "v1"}'),
        TurnResponse(parsed_dict={"title": "v2"}, content='{"title": "v2"}'),
    ])
    res_calls = AgentLoop(
        p_calls,
        _make_dummy_registry("ok"),
        _TinyDraft,
        lambda _obj, t: GateResult(passed=False, retry_kind="evidence", issue_signatures=(f"E:{t}",), feedback="fix"),
        explore_turns=2,
        repair_turns=2,
        max_llm_calls=3,
    ).run("SYS", "USR")
    assert res_calls.aborted_reason == "CIRCUIT_BREAKER_LLM_CALLS"
    assert res_calls.llm_calls == 3

    # 5. Circuit Breaker #2: max_task_total_tokens hard cap (via external tracker callback growing after call #1)
    p_tok = _SeqProvider([
        TurnResponse(parsed_dict={"title": "v1"}, content='{"title": "v1"}'),
        TurnResponse(parsed_dict={"title": "v2"}, content='{"title": "v2"}'),
    ])
    res_tok = AgentLoop(
        p_tok,
        ToolRegistry(),
        _TinyDraft,
        lambda _obj, t: GateResult(passed=False, retry_kind="evidence", issue_signatures=(f"E:{t}",), feedback="fix"),
        explore_turns=0,
        repair_turns=2,
        max_task_total_tokens=2_000,
        token_usage_fn=lambda: len(p_tok.calls) * 2_500,
    ).run("SYS", "USR")
    assert res_tok.aborted_reason == "CIRCUIT_BREAKER_TOKENS"
    assert res_tok.llm_calls == 1


def test_v5_end_to_end_planner_scheduler_executors_k1_warm_and_k2_reduce(tmp_path: Path):
    """Full v5 DAG run (`TaskPlanner -> TaskScheduler -> build_task_executor -> assemble_final_feature_asset`) for both K=1 and K=2."""
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "backend").mkdir(parents=True)
    (tmp_path / ".codegraph").mkdir(parents=True)

    (tmp_path / "src" / "pages" / "LightPage.tsx").write_text(
        "export function LightPage() {\n"
        "  const onSearch = () => fetch('/light/list');\n"
        "  return <button onClick={onSearch}>查询</button>;\n"
        "}\n",
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "src" / "pages" / "HeavyPage.tsx").write_text(
        "export function HeavyPage() {\n"
        "  const onSave = () => fetch('/heavy/save');\n"
        "  const onInfo = () => fetch('/light/info');\n"
        "  return (\n"
        "    <div>\n"
        "      <button onClick={onSave}>保存</button>\n"
        "      <button onClick={onInfo}>详情</button>\n"
        "    </div>\n"
        "  );\n"
        "}\n",
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "backend" / "HeavyCtrl.java").write_text(
        "class HeavyCtrl {\n"
        "  void saveHeavy() {\n"
        + "".join(f"    int h_{i} = {i};\n" for i in range(1, 25))
        + "  }\n}\n",
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "backend" / "LightCtrl.java").write_text(
        "class LightCtrl {\n"
        "  void listLight() { return; }\n"
        "  void infoLight() { return; }\n"
        "}\n",
        encoding="utf-8",
        newline="\n",
    )

    conn = sqlite3.connect(str(tmp_path / ".codegraph" / "codegraph.db"))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("r:light", "route", "GET /light/list", "GET /light/list", "backend/LightCtrl.java", "java", 2, 2),
            ("m:light", "method", "listLight", "LightCtrl.listLight", "backend/LightCtrl.java", "java", 2, 2),
            ("r:h1", "route", "POST /heavy/save", "POST /heavy/save", "backend/HeavyCtrl.java", "java", 2, 2),
            ("m:h1", "method", "saveHeavy", "HeavyCtrl.saveHeavy", "backend/HeavyCtrl.java", "java", 2, 27),
            ("r:l1", "route", "GET /light/info", "GET /light/info", "backend/LightCtrl.java", "java", 3, 3),
            ("m:l1", "method", "infoLight", "LightCtrl.infoLight", "backend/LightCtrl.java", "java", 3, 3),
        ],
    )
    conn.executemany(
        "INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)",
        [
            ("r:light", "m:light", "references", None),
            ("r:h1", "m:h1", "references", None),
            ("r:l1", "m:l1", "references", None),
        ],
    )
    conn.commit()
    conn.close()

    class _TableExtractor(ISchemaExtractor):
        def enrich_slice(self, bslice: BackendSlice, *, project_root, repo_index, project_config, controller_file=""):
            if bslice.route_id == "r:h1":
                bslice.table_schemas.append(TableSchemaEntity(table_name="t_heavy", entity_name="HeavyEntity", primary_key="id", key_columns=["id", "name"], source_anchor="mapper/HeavyMapper.xml"))

    manifest = ManifestV3.model_validate({
        "version": 3,
        "features": [
            {
                "feature_id": "light_page",
                "title": "轻量列表页",
                "entry_ref": "/light",
                "primary_file": "src/pages/LightPage.tsx",
                "permissions": ["light:view"],
                "scopes": [{
                    "scope_id": "main",
                    "files": [{"path": "src/pages/LightPage.tsx"}],
                    "actions": [{"name": "查询", "file": "src/pages/LightPage.tsx", "line": 3}],
                    "endpoints": [{"method": "GET", "path": "/light/list"}],
                }],
            },
            {
                "feature_id": "heavy_page",
                "title": "重载双任务页",
                "entry_ref": "/heavy",
                "primary_file": "src/pages/HeavyPage.tsx",
                "permissions": ["heavy:edit"],
                "scopes": [{
                    "scope_id": "main",
                    "files": [{"path": "src/pages/HeavyPage.tsx"}],
                    "actions": [
                        {"name": "保存", "api_ref": "POST /heavy/save", "file": "src/pages/HeavyPage.tsx", "line": 6},
                        {"name": "详情", "api_ref": "GET /light/info", "file": "src/pages/HeavyPage.tsx", "line": 7},
                    ],
                    "endpoints": [
                        {"method": "POST", "path": "/heavy/save"},
                        {"method": "GET", "path": "/light/info"},
                    ],
                }],
            },
        ],
    })

    ridx = RepoIndex(str(tmp_path))
    store = GraphStore(str(tmp_path), auto_index=False, repo_index=ridx, schema_extractors=[_TableExtractor()])
    # max_routes_per_task=1 forces heavy_page (2 routes) -> K=2 while light_page (1 route) stays K=1!
    profile = ModelBudgetProfile(max_routes_per_task=1, split_backend_tokens=2_000, max_backend_tokens=3_000)

    planner = TaskPlanner(project_root=str(tmp_path), client_root=str(tmp_path), graph_store=store, budget_profile=profile, repo_index=ridx, client_index=ridx)
    plans = planner.plan_manifest(manifest, include_testcases=True)
    p_light, p_heavy = plans[0], plans[1]
    assert p_light.is_light_page is True
    assert len(p_heavy.analyze_tasks) == 2

    class _MockV5Provider(IModelProvider):
        def __init__(self) -> None:
            self.stage2_msg_lens: Dict[str, int] = {}

        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            joined = "\n".join(str(m.get("content") or "") for m in messages)
            if response_schema is SrsDraftOutput:
                assert not tools  # Complete context -> explore_turns=0 -> 0 tool overhead!
                if "`light_page`" in joined:
                    d = {
                        "feature_name": "轻量列表页", "menu_path": "/light", "api_endpoint": "GET /light/list", "summary": "轻量查询",
                        "sub_use_cases": [{
                            "use_case_name": "列表查询", "description": "查询列表", "actors": "具备当前菜单访问权限的已登录用户",
                            "post_condition": "展示列表", "scene_type": "LIST",
                            "buttons": [{"name": "查询", "logic": "触发 /light/list"}],
                            "flow_steps": [{"step_no": 1, "actor": "用户", "system_behavior": "点击查询", "business_rule": "BR_001"}],
                        }],
                        "api_contracts": [{"endpoint": "GET /light/list", "purpose": "查询列表"}],
                        "business_rules": [{"rule_id": "BR_001", "rule_type": "WORKFLOW", "tier": "CLIENT_UI", "code_anchor": "src/pages/LightPage.tsx:2-3", "description": "点击查询调用 /light/list"}],
                    }
                elif "* `POST /heavy/save`" in joined:
                    d = {
                        "feature_name": "重载双任务页", "menu_path": "/heavy", "api_endpoint": "POST /heavy/save", "summary": "保存数据",
                        "sub_use_cases": [{
                            "use_case_name": "保存表单", "description": "提交保存", "actors": "具备当前菜单访问权限的已登录用户",
                            "post_condition": "落库", "scene_type": "FORM",
                            "buttons": [{"name": "保存", "logic": "调用 /heavy/save"}],
                            "flow_steps": [{"step_no": 1, "actor": "用户", "system_behavior": "提交保存", "business_rule": "BR_001"}],
                        }],
                        "table_schemas": [{"table_name": "heavy", "entity_name": "HeavyEntity", "primary_key": "id", "key_columns": ["id"]}],
                        "api_contracts": [{"endpoint": "POST /heavy/save", "purpose": "保存"}],
                        "business_rules": [{"rule_id": "BR_001", "rule_type": "WORKFLOW", "tier": "BACKEND_SERVICE", "code_anchor": "backend/HeavyCtrl.java:2-5", "description": "保存主记录"}],
                    }
                else:
                    d = {
                        "feature_name": "重载双任务页", "menu_path": "/heavy", "api_endpoint": "GET /light/info", "summary": "查看详情",
                        "sub_use_cases": [{
                            "use_case_name": "查看详情", "description": "查看详情", "actors": "具备当前菜单访问权限的已登录用户",
                            "post_condition": "展示详情", "scene_type": "FORM",
                            "buttons": [{"name": "详情", "logic": "调用 /light/info"}],
                            "flow_steps": [{"step_no": 1, "actor": "用户", "system_behavior": "点击详情", "business_rule": "BR_001"}],
                        }],
                        "api_contracts": [{"endpoint": "GET /light/info", "purpose": "详情"}],
                        "business_rules": [{"rule_id": "BR_001", "rule_type": "WORKFLOW", "tier": "BACKEND_SERVICE", "code_anchor": "backend/LightCtrl.java:3", "description": "查询详情记录"}],
                    }
                return TurnResponse(parsed_dict=d, content=json.dumps(d, ensure_ascii=False), raw_assistant_msg={"role": "assistant", "content": json.dumps(d, ensure_ascii=False)})

            if response_schema is Stage2TestCasesOutput:
                tag = "light" if "轻量列表页" in joined else ("heavy_save" if "保存表单" in joined else "heavy_info")
                self.stage2_msg_lens[tag] = len(messages)
                rule_ref = "BR_002" if ("BR_002" in joined and tag != "light") else "BR_001"
                tc = {
                    "test_cases": [{
                        "case_id": "TC_001", "type": "POSITIVE", "title": f"{tag}正向用例",
                        "pre_condition": "已登录", "input_and_steps": "点击按钮提交",
                        "expected_ui": "操作成功", "expected_db": "数据一致", "related_rules": [rule_ref],
                    }]
                }
                return TurnResponse(parsed_dict=tc, content=json.dumps(tc, ensure_ascii=False))
            raise AssertionError(f"Unexpected schema: {response_schema}")

    prov = _MockV5Provider()
    loader = TaskContextLoader(project_root=str(tmp_path), client_root=str(tmp_path), graph_store=store, repo_index=ridx, client_index=ridx, budget_profile=profile)
    runtime = TaskExecutionRuntime(
        project_root=str(tmp_path), client_root=str(tmp_path), provider=prov, graph_store=store,
        context_loader=loader, repo_index=ridx, client_index=ridx, budget_profile=profile, semantic_critic="off",
    )
    out_dir = tmp_path / "out_v5"
    sched = TaskScheduler(output_dir=str(out_dir), max_workers=3, resume=True, budget_profile=profile)
    report = sched.run(plans, build_task_executor(runtime))
    assert report.feature_statuses == {"light_page": "passed", "heavy_page": "passed"}

    # K=1 light_page reused warm_messages prefix (4 messages: sys+usr+asst+s2_usr)
    light_asset, light_rep = assemble_final_feature_asset(p_light, report.results)
    assert light_rep.passed is True
    assert light_asset.agent_metadata["stage2_shared_prefix"] is True
    assert prov.stage2_msg_lens["light"] == 4
    assert [tc.case_id for tc in light_asset.test_cases] == ["TC_001"]

    # K=2 heavy_page ran standalone Stage-2 (2 messages), renumbered BR_001/BR_002 & TC_001/TC_002, and anchored table to static `t_heavy`!
    heavy_asset, heavy_rep = assemble_final_feature_asset(p_heavy, report.results)
    assert heavy_rep.passed is True
    assert heavy_asset.agent_metadata["stage2_shared_prefix"] is False
    assert [r.rule_id for r in heavy_asset.business_rules] == ["BR_001", "BR_002"]
    assert [tc.case_id for tc in heavy_asset.test_cases] == ["TC_001", "TC_002"]
    assert [t.table_name for t in heavy_asset.table_schemas] == ["t_heavy"]
    assert "heavy:edit" in (heavy_asset.access_control.roles_or_permissions if heavy_asset.access_control else [])

    # Atomic resume: re-running immediately hits cache for ALL tasks (0 LLM calls!)
    class _ZeroCallProvider(IModelProvider):
        def chat_turn(self, *a, **kw):
            raise AssertionError("Resume run must NOT call LLM when all tasks are cached!")

    runtime_resume = TaskExecutionRuntime(
        project_root=str(tmp_path), client_root=str(tmp_path), provider=_ZeroCallProvider(), graph_store=store,
        context_loader=loader, repo_index=ridx, client_index=ridx, budget_profile=profile, semantic_critic="off",
    )
    rep_resume = sched.run(plans, build_task_executor(runtime_resume))
    assert rep_resume.counts["executed"] == 0
    assert rep_resume.counts["cached"] == rep_resume.counts["total"]
