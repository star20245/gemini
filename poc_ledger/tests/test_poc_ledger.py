from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from case_builder.llm.provider import IModelProvider, ToolCall, TurnResponse
from case_builder.llm.schema import render_pydantic_prompt_template

from poc_ledger import (
    ActionEvidenceResult,
    ActionPullBudget,
    ActionPullTrace,
    BehaviorPlan,
    BehaviorUnit,
    DemandDrivenActionRetriever,
    EndpointEntry,
    EvidenceAnchor,
    FactIndex,
    FrontendSourceRef,
    PageRuleLedger,
    RuleAtom,
    SharedContextAtom,
    UiItemAtom,
    UiSurfaceAtom,
    assemble_ledger,
    build_test_scenarios,
    build_ui_glossary,
    convert_to_fact_index,
    decompose_behaviors,
    merge_reflow_result,
    plan_s4_module_chunks,
    project_ledger_with_llm,
    render_srs_markdown,
    render_tests_markdown,
    validate_ledger,
)
from poc_ledger.decomposer import (
    FrontendRuleBatchOutput,
    _resolve_frontend_file,
    build_frontend_extraction_prompts,
    build_frontend_prefix,
    decompose_behaviors_with_diagnostics,
    extract_frontend_rules_with_shared_prefix,
)
from poc_ledger.retriever import merge_frontend_and_backend_results
from poc_ledger.run_poc import (
    build_batch_run_summary,
    clone_reused_backend_result,
    deduplicate_backend_pull_groups,
    execute_s3_reflow,
    is_entry_completed,
    load_matching_traces,
)


class FakeProvider(IModelProvider):
    def __init__(self, turns: List[TurnResponse]) -> None:
        self._turns = list(turns)
        self.calls: List[Dict[str, Any]] = []

    def chat_turn(
        self,
        messages,
        tools=None,
        tool_choice=None,
        temperature=0.2,
        max_tokens=16384,
        reasoning_effort=None,
        *,
        response_schema=None,
    ) -> TurnResponse:
        self.calls.append(
            {
                "messages": list(messages),
                "has_tools": bool(tools),
                "schema": response_schema.__name__ if response_schema else None,
                "reasoning_effort": reasoning_effort,
            }
        )
        return self._turns.pop(0)


def test_schema_template_renders_nested_literal_enums_automatically():
    """render_pydantic_prompt_template must render Literal enums natively instead of null."""
    rendered = json.loads(render_pydantic_prompt_template(BehaviorPlan))
    assert rendered["shared_contexts"][0]["kind"] == "state_var | dict_enum | permission | shared_guard"
    assert rendered["shared_contexts"][0]["anchors"][0]["tier"] == "frontend | backend_entry | backend_domain | data_access"
    assert rendered["behaviors"][0]["trigger_type"] == "user_action | form_submit | query_filter | auto_load | ui_event | logic_only"
    assert rendered["behaviors"][0]["anchors"][0]["tier"] == "frontend | backend_entry | backend_domain | data_access"


def test_s0_bridge_drops_call_tree_and_dirty_tables():
    """S0 keeps only entry coordinates, drops pre-expanded call_tree AND dirty table_schemas."""
    ui_rules = SimpleNamespace(
        source_blocks=[SimpleNamespace(rel_path="src/views/KnFile.vue", start_line=1, end_line=120)],
        buttons=["重建切片", "移动到"],
    )
    slices = [
        SimpleNamespace(
            matched=True,
            route_method="POST",
            route_path="/kb/libFile/regenerateSlice",
            route_name="POST /kb/libFile/regenerateSlice",
            controller_file="src/FileController.java",
            controller_line=42,
            table_schemas=[SimpleNamespace(table_name="kb_app_employ"), SimpleNamespace(table_name="kb_issue")],
            call_tree=[
                SimpleNamespace(
                    depth=0,
                    kind="method",
                    name="regenerateSlice",
                    file_path="src/FileController.java",
                    start_line=42,
                    end_line=46,
                    code_snippet="public void regenerateSlice(...) {}",
                ),
                SimpleNamespace(
                    depth=3,
                    kind="method",
                    name="execute",
                    file_path="src/action/AddApp.java",
                    start_line=60,
                    end_line=87,
                    code_snippet="public void execute(AppEmploy app) {}",
                ),
            ],
        )
    ]

    fact_index = convert_to_fact_index(
        "kn_file",
        "知识文件库",
        ui_rules,
        [],
        slices,
        component_path="src/views/KnFile.vue",
    )
    serialized = fact_index.model_dump_json()
    assert len(fact_index.endpoints) == 1
    assert fact_index.endpoints[0].entry_file == "src/FileController.java"
    assert fact_index.endpoints[0].tables == []
    assert "AddApp" not in serialized
    assert "kb_app_employ" not in serialized


def test_s0_bridge_scans_full_frontend_files_past_truncated_source_blocks():
    """S0 full-file callsite scan locates deep script calls past truncated source_blocks.end_line,
    skips imports, prefers invocation sites, and includes aggregated_components."""
    vue_lines = [
        "<template><button @click='onSubmit'>提交</button></template>",
        "<script>",
        "import {",
        "  submitOrderApi,",
        "} from '@/api/orderApi';",
    ]
    vue_lines += [f"// filler line {i}" for i in range(6, 520)]
    vue_lines += [
        "const configRef = { submitOrderApi };",
        "async function onSubmit() {",
        "  await submitOrderApi(this.form);",
        "}",
        "async function onReview() {",
        "  await this.$http.post('/api/orders/review.do', this.reviewForm);",
        "}",
        "</script>",
    ]
    files_map = {"src/views/OrderPage.vue": vue_lines}

    ui_rules = SimpleNamespace(
        source_blocks=[SimpleNamespace(rel_path="src/views/OrderPage.vue", start_line=1, end_line=400)],
        aggregated_components=["src/components/PreviewModal.vue"],
        buttons=[],
    )
    network_calls = [
        SimpleNamespace(
            method="POST",
            path="/api/orders/submit.do",
            callee_name="submitOrderApi",
            api_file="src/api/orderApi.js",
            source_line=2,
        ),
        SimpleNamespace(
            method="POST",
            path="/api/orders/review",
            callee_name="request",
            api_file="",
            source_line=0,
        ),
    ]
    slices = [
        SimpleNamespace(
            matched=True,
            route_method="POST",
            route_path="/api/orders/submit",
            controller_file="src/OrderController.java",
            controller_line=10,
            call_tree=[],
        ),
        SimpleNamespace(
            matched=True,
            route_method="POST",
            route_path="/api/orders/review",
            controller_file="src/OrderController.java",
            controller_line=30,
            call_tree=[],
        ),
    ]

    fact_index = convert_to_fact_index(
        "order_page",
        "订单页",
        ui_rules,
        network_calls,
        slices,
        component_path="src/views/OrderPage.vue",
        client_line_reader=lambda fp: files_map.get(fp),
    )
    ep_map = {f"{e.method} {e.path}": e for e in fact_index.endpoints}
    assert ep_map["POST /api/orders/submit"].frontend_call_sites[0] == "`src/views/OrderPage.vue:522` (`submitOrderApi`)"
    assert all(":4`" not in cs for cs in ep_map["POST /api/orders/submit"].frontend_call_sites)
    assert ep_map["POST /api/orders/review"].frontend_call_sites == ["`src/views/OrderPage.vue:525` (`orders/review`)"]
    assert any(f.file_path == "src/components/PreviewModal.vue" for f in fact_index.frontend_files)


def test_s1_decompose_and_coverage_guard(tmp_path: Path):
    (tmp_path / "src" / "views").mkdir(parents=True)
    (tmp_path / "src" / "views" / "KnFile.vue").write_text(
        "<template><button @click='move'>移动到</button></template>\n", encoding="utf-8"
    )
    fact_index = FactIndex(
        entry_id="kn_file",
        page_title="知识文件库",
        frontend_files=[{"file_path": "src/views/KnFile.vue", "start_line": 1, "end_line": 1}],
        endpoints=[
            EndpointEntry(method="POST", path="/kb/file/move", is_write_op=True),
            EndpointEntry(method="POST", path="/kb/file/regenerateSlice", is_write_op=True),
        ],
    )
    provider = FakeProvider(
        [
            TurnResponse(
                parsed_dict={
                    "entry_id": "kn_file",
                    "page_title": "知识文件库",
                    "shared_contexts": [],
                    "behaviors": [
                        {
                            "action_id": "ACT_01",
                            "module_group": "文件管理",
                            "name": "批量移动",
                            "trigger_type": "user_action",
                            "ui_label": "移动到",
                            "is_write_op": True,
                            "api_endpoints": ["POST /kb/file/move"],
                        }
                    ],
                }
            )
        ]
    )
    plan, diag = decompose_behaviors_with_diagnostics(
        fact_index, tmp_path, provider, max_coverage_retries=0
    )
    assert len(plan.behaviors) == 2
    assert plan.behaviors[1].api_endpoints == ["POST /kb/file/regenerateSlice"]
    assert diag.llm_behaviors_count == 1
    assert diag.covered_endpoints_by_llm == 1
    assert diag.auto_filled_count == 1
    assert diag.format_retries == 0
    assert diag.coverage_retries == 0
    assert provider.calls[0]["schema"] == "S1aBehaviorPlan"


def test_s1_missing_endpoint_self_correction_loop(tmp_path: Path):
    """When S1a misses endpoints on attempt 1, it runs 1 bounded coverage retry with the exact
    missing endpoint list so semantic behaviors are produced instead of ACT_AUTO_* fallbacks."""
    (tmp_path / "src" / "views").mkdir(parents=True)
    (tmp_path / "src" / "views" / "KnFile.vue").write_text(
        "<template><button @click='move'>移动到</button><button @click='start'>启用</button></template>\n",
        encoding="utf-8",
    )
    fact_index = FactIndex(
        entry_id="kn_file",
        page_title="知识文件库",
        frontend_files=[{"file_path": "src/views/KnFile.vue", "start_line": 1, "end_line": 1}],
        endpoints=[
            EndpointEntry(method="POST", path="/kb/file/move", is_write_op=True, entry_symbol="moveFile"),
            EndpointEntry(
                method="POST",
                path="/kb/file/startKnFile",
                is_write_op=True,
                entry_symbol="startKnFile",
                frontend_call_sites=["`src/views/KnFile.vue:1` (`start`)"],
            ),
        ],
    )
    provider = FakeProvider(
        [
            TurnResponse(
                parsed_dict={
                    "entry_id": "kn_file",
                    "page_title": "知识文件库",
                    "shared_contexts": [],
                    "behaviors": [
                        {
                            "action_id": "ACT_01",
                            "module_group": "文件管理",
                            "name": "批量移动",
                            "trigger_type": "user_action",
                            "ui_label": "移动到",
                            "is_write_op": True,
                            "api_endpoints": ["POST /kb/file/move"],
                        }
                    ],
                }
            ),
            TurnResponse(
                parsed_dict={
                    "entry_id": "kn_file",
                    "page_title": "知识文件库",
                    "shared_contexts": [],
                    "behaviors": [
                        {
                            "action_id": "ACT_01",
                            "module_group": "文件管理",
                            "name": "批量移动",
                            "trigger_type": "user_action",
                            "ui_label": "移动到",
                            "is_write_op": True,
                            "api_endpoints": ["POST /kb/file/move"],
                        },
                        {
                            "action_id": "ACT_02",
                            "module_group": "文件管理",
                            "name": "启用知识文件",
                            "trigger_type": "user_action",
                            "ui_label": "启用",
                            "is_write_op": True,
                            "api_endpoints": ["POST /kb/file/startKnFile"],
                        },
                    ],
                }
            ),
        ]
    )

    plan, diag = decompose_behaviors_with_diagnostics(fact_index, tmp_path, provider)
    assert len(provider.calls) == 2
    assert diag.coverage_retries == 1
    assert diag.format_retries == 0
    assert diag.covered_endpoints_by_llm == 2
    assert diag.auto_filled_count == 0
    assert [b.action_id for b in plan.behaviors] == ["ACT_01", "ACT_02"]
    assert plan.behaviors[1].name == "启用知识文件"
    retry_prompt = provider.calls[1]["messages"][-1]["content"]
    assert "POST /kb/file/startKnFile" in retry_prompt
    assert "startKnFile" in retry_prompt


def test_s1a_s1b_shared_immutable_prefix_and_pure_backend_s2_assembly(tmp_path: Path):
    """S1a owns the BehaviorPlan (including coarse pure-UI behaviors); S1b shares an immutable
    full-frontend prefix across batches without inventing duplicate UI actions; S2 runs pure backend."""
    repo_root = tmp_path / "repo"
    client_root = repo_root / "web"
    (repo_root / "src").mkdir(parents=True)
    (client_root / "src" / "views").mkdir(parents=True)

    (repo_root / "src" / "FileCtrl.java").write_text(
        "public class FileCtrl {\n"
        "    public void move(String id) {\n"
        "        if (id == null) throw new RuntimeException(\"ID不能为空\");\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    (client_root / "src" / "views" / "Page.vue").write_text(
        "<template>\n"
        "  <div>\n"
        "    <button @click='onMove'>移动到</button>\n"
        "    <PreviewPane :src='url' />\n"
        "  </div>\n"
        "</template>\n"
        "<script>\n"
        "export default { methods: { onMove() { /* move */ } } };\n"
        "</script>\n",
        encoding="utf-8",
    )

    ep = EndpointEntry(
        method="POST",
        path="/kb/file/move",
        is_write_op=True,
        entry_symbol="move",
        entry_file="src/FileCtrl.java",
        entry_start_line=2,
        entry_end_line=4,
        frontend_call_sites=["`src/views/Page.vue:8` (`onMove`)"],
    )
    fact_index = FactIndex(
        entry_id="kn_file",
        page_title="知识文件库",
        frontend_files=[FrontendSourceRef(file_path="src/views/Page.vue", role="entry")],
        endpoints=[ep],
    )

    assert "extra_ui_behaviors" not in FrontendRuleBatchOutput.model_fields

    provider = FakeProvider(
        [
            TurnResponse(
                parsed_dict={
                    "entry_id": "kn_file",
                    "page_title": "知识文件库",
                    "shared_contexts": [],
                    "behaviors": [
                        {
                            "action_id": "ACT_01",
                            "module_group": "文件操作",
                            "name": "移动文件",
                            "trigger_type": "user_action",
                            "ui_label": "移动到",
                            "is_write_op": True,
                            "api_endpoints": ["POST /kb/file/move"],
                        },
                        {
                            "action_id": "ACT_02",
                            "module_group": "预览",
                            "name": "文件预览展示",
                            "trigger_type": "auto_load",
                            "is_write_op": False,
                            "api_endpoints": [],
                        },
                    ],
                }
            ),
            TurnResponse(
                parsed_dict={
                    "rules": [
                        {
                            "rule_id": "FE_R1",
                            "action_ids": ["ACT_01"],
                            "category": "ui_interaction",
                            "condition": "点击移动到按钮",
                            "constraint_or_logic": "触发前端移动事件",
                            "outcome": "发起移动请求",
                            "is_negative_branch": False,
                            "anchors": [
                                {
                                    "file_path": "src/views/Page.vue",
                                    "start_line": 3,
                                    "end_line": 8,
                                    "symbol": "onMove",
                                    "tier": "frontend",
                                }
                            ],
                        }
                    ],
                }
            ),
            TurnResponse(
                parsed_dict={
                    "rules": [
                        {
                            "rule_id": "FE_R2",
                            "action_ids": ["ACT_02"],
                            "category": "ui_interaction",
                            "condition": "渲染预览面板",
                            "constraint_or_logic": "绑定预览地址",
                            "outcome": "展示文件内容",
                            "is_negative_branch": False,
                            "anchors": [
                                {
                                    "file_path": "src/views/Page.vue",
                                    "start_line": 4,
                                    "end_line": 4,
                                    "tier": "frontend",
                                }
                            ],
                        }
                    ]
                }
            ),
            TurnResponse(
                parsed_dict={
                    "rules": [
                        {
                            "rule_id": "BE_R1",
                            "action_ids": ["ACT_01"],
                            "category": "validation",
                            "condition": "文件 ID 为空",
                            "constraint_or_logic": "拒绝执行移动",
                            "outcome": "抛出 ID不能为空",
                            "is_negative_branch": True,
                            "anchors": [
                                {
                                    "file_path": "src/FileCtrl.java",
                                    "start_line": 2,
                                    "end_line": 4,
                                    "symbol": "move",
                                    "tier": "backend_entry",
                                }
                            ],
                        }
                    ]
                }
            ),
        ]
    )

    bundle = build_frontend_prefix(fact_index, repo_root, client_root=client_root)
    plan, _ = decompose_behaviors_with_diagnostics(
        fact_index, repo_root, provider, client_root=client_root, prefix_bundle=bundle
    )
    assert "单主归属" in provider.calls[0]["messages"][0]["content"]
    assert "粗粒度收敛" in provider.calls[0]["messages"][0]["content"]

    updated_plan, fe_results, fe_warns = extract_frontend_rules_with_shared_prefix(
        plan,
        fact_index,
        repo_root,
        provider,
        client_root=client_root,
        max_actions_per_batch=1,
        concurrent=False,
        prefix_bundle=bundle,
    )
    assert not fe_warns
    assert [b.action_id for b in updated_plan.behaviors] == ["ACT_01", "ACT_02"]
    assert all(not c["has_tools"] for c in provider.calls[:3])

    b1_usr = provider.calls[1]["messages"][1]["content"]
    b2_usr = provider.calls[2]["messages"][1]["content"]
    assert bundle.prefix_text in b1_usr and bundle.prefix_text in b2_usr

    be_retriever = DemandDrivenActionRetriever(repo_root, client_root=client_root)
    be_r1 = be_retriever.pull_action(updated_plan.behaviors[0], {"POST /kb/file/move": ep}, [], provider)
    be_r2 = be_retriever.pull_action(updated_plan.behaviors[1], {"POST /kb/file/move": ep}, [], provider)
    assert "页面关联前端文件清单" not in provider.calls[3]["messages"][1]["content"]
    assert be_r2.trace.stop_reason == "ui_only_no_backend_endpoint"
    assert len(provider.calls) == 4

    merged_all = merge_frontend_and_backend_results(fe_results, [be_r1, be_r2])
    ledger = assemble_ledger(updated_plan, merged_all)
    gate_rep = validate_ledger(
        ledger, fact_index, repo_root, client_root=client_root, enforce_observed=True
    )
    assert gate_rep.passed is True
    assert gate_rep.metrics["valid_anchor_ratio"] == 1.0


def test_s2_deduplicates_identical_endpoint_sets_with_zero_extra_llm_calls(tmp_path: Path):
    """Behaviors sharing the exact same api_endpoints set must be pulled once in S2 and reused
    deterministically for followers, preserving G1 observed_ranges and deduplicating shared rules."""
    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "src" / "QuerySvc.java").write_text(
        "public class QuerySvc {\n"
        "    public void query(String kbId) {\n"
        "        if (kbId == null) throw new RuntimeException(\"知识库不能为空\");\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    ep = EndpointEntry(method="POST", path="/kb/file/queryPage", is_write_op=False)
    b1 = BehaviorUnit(
        action_id="ACT_01",
        module_group="列表",
        name="文件列表查询",
        trigger_type="query_filter",
        is_write_op=False,
        api_endpoints=["POST /kb/file/queryPage"],
    )
    b2 = BehaviorUnit(
        action_id="ACT_02",
        module_group="列表",
        name="分页切换",
        trigger_type="query_filter",
        is_write_op=False,
        api_endpoints=["POST /kb/file/queryPage"],
    )
    b_ui = BehaviorUnit(
        action_id="ACT_03",
        module_group="视图",
        name="视图切换",
        trigger_type="user_action",
        is_write_op=False,
        api_endpoints=[],
    )

    primaries, followers = deduplicate_backend_pull_groups([b1, b2, b_ui])
    assert [b.action_id for b in primaries] == ["ACT_01", "ACT_03"]
    assert [b.action_id for b in followers["ACT_01"]] == ["ACT_02"]

    primary_res = ActionEvidenceResult(
        action_id="ACT_01",
        rules=[
            RuleAtom(
                rule_id="R1",
                action_ids=["ACT_01"],
                category="validation",
                condition="知识库标识为空",
                constraint_or_logic="拒绝查询",
                outcome="提示知识库不能为空",
                is_negative_branch=True,
                anchors=[
                    EvidenceAnchor(
                        file_path="src/QuerySvc.java",
                        start_line=2,
                        end_line=4,
                        symbol="query",
                        tier="backend_domain",
                    )
                ],
            )
        ],
        trace=ActionPullTrace(
            action_id="ACT_01",
            api_endpoints=["POST /kb/file/queryPage"],
            tool_turns=2,
            total_llm_turns=3,
            observed_ranges={"src/QuerySvc.java": [(1, 5)]},
            stop_reason="done",
        ),
    )
    reused_res = clone_reused_backend_result(primary_res, b2)
    assert reused_res.action_id == "ACT_02"
    assert reused_res.trace.tool_turns == 0
    assert reused_res.trace.total_llm_turns == 0
    assert reused_res.trace.stop_reason == "reused_from:ACT_01"
    assert reused_res.trace.observed_ranges == {"src/QuerySvc.java": [(1, 5)]}

    plan = BehaviorPlan(entry_id="kn_file", page_title="知识文件库", behaviors=[b1, b2, b_ui])
    ledger = assemble_ledger(plan, [primary_res, reused_res])
    assert len(ledger.rules) == 1
    assert ledger.rules[0].action_ids == ["ACT_01", "ACT_02"]

    fact_index = FactIndex(entry_id="kn_file", page_title="知识文件库", endpoints=[ep])
    report = validate_ledger(ledger, fact_index, tmp_path, enforce_observed=True)
    assert report.passed is True
    assert report.metrics["valid_anchor_ratio"] == 1.0


def test_s1_validation_error_self_correction_loop(tmp_path: Path):
    """On Pydantic validation error, S1 feeds exact error back to LLM to self-correct without heuristics."""
    fact_index = FactIndex(
        entry_id="kn_file",
        page_title="知识文件库",
        endpoints=[
            EndpointEntry(method="POST", path="/kb/file/regenerateSlice", is_write_op=True),
        ],
    )
    provider = FakeProvider(
        [
            TurnResponse(
                parsed_dict={
                    "entry_id": "kn_file",
                    "page_title": "知识文件库",
                    "shared_contexts": [],
                    "behaviors": [
                        {
                            "action_id": "ACT_01",
                            "module_group": "切片管理",
                            "name": "重建切片",
                            "trigger_type": "user_action",
                            "ui_label": "重建切片",
                            "is_write_op": True,
                            "api_endpoints": ["POST /kb/file/regenerateSlice"],
                            "anchors": [
                                {
                                    "file_path": "src/views/KnFile.vue",
                                    "start_line": 10,
                                    "end_line": 12,
                                    "tier": "ui",
                                }
                            ],
                        }
                    ],
                }
            ),
            TurnResponse(
                parsed_dict={
                    "entry_id": "kn_file",
                    "page_title": "知识文件库",
                    "shared_contexts": [],
                    "behaviors": [
                        {
                            "action_id": "ACT_01",
                            "module_group": "切片管理",
                            "name": "重建切片",
                            "trigger_type": "user_action",
                            "ui_label": "重建切片",
                            "is_write_op": True,
                            "api_endpoints": ["POST /kb/file/regenerateSlice"],
                            "anchors": [
                                {
                                    "file_path": "src/views/KnFile.vue",
                                    "start_line": 10,
                                    "end_line": 12,
                                    "tier": "frontend",
                                }
                            ],
                        }
                    ],
                }
            ),
        ]
    )

    plan, diag = decompose_behaviors_with_diagnostics(fact_index, tmp_path, provider)
    assert diag.format_retries == 1
    assert diag.llm_behaviors_count == 1
    assert diag.covered_endpoints_by_llm == 1
    assert diag.auto_filled_count == 0
    assert plan.behaviors[0].anchors[0].tier == "frontend"
    assert len(provider.calls) == 2
    retry_prompt = provider.calls[1]["messages"][-1]["content"]
    assert "anchors[0].tier" in retry_prompt


def test_s1_strict_schema_and_partial_salvage_without_heuristics(tmp_path: Path):
    """When retries are exhausted, S1 salvages only strictly valid items without guessing tiers or stripping anchors."""
    fact_index = FactIndex(
        entry_id="kn_file",
        page_title="知识文件库",
        endpoints=[
            EndpointEntry(method="POST", path="/kb/file/regenerateSlice", is_write_op=True),
            EndpointEntry(method="POST", path="/kb/file/queryList", is_write_op=False),
        ],
    )
    provider = FakeProvider(
        [
            TurnResponse(
                parsed_dict={
                    "entry_id": "kn_file",
                    "page_title": "知识文件库",
                    "shared_contexts": [
                        {
                            "context_id": "CTX_01",
                            "name": "切分策略",
                            "kind": "dict_enum",
                            "summary": "TYPICAL / SOFTWARE_HIS",
                        }
                    ],
                    "behaviors": [
                        {
                            "action_id": "ACT_01",
                            "module_group": "切片管理",
                            "name": "重建切片",
                            "trigger_type": "user_action",
                            "ui_label": "重建切片",
                            "is_write_op": True,
                            "api_endpoints": ["POST /kb/file/regenerateSlice"],
                        },
                        {
                            "id": "INVALID_SCHEMA_ITEM",
                            "name": "坏条目",
                        },
                    ],
                }
            )
        ]
    )
    plan, diag = decompose_behaviors_with_diagnostics(
        fact_index, tmp_path, provider, max_format_retries=0, max_coverage_retries=0
    )
    sys_msg = provider.calls[0]["messages"][0]["content"]
    assert "action_id" in sys_msg and "module_group" in sys_msg and "user_action" in sys_msg
    assert "frontend | backend_entry | backend_domain | data_access" in sys_msg

    assert len(plan.shared_contexts) == 1
    assert plan.shared_contexts[0].context_id == "CTX_01"
    assert diag.llm_behaviors_count == 1
    assert diag.covered_endpoints_by_llm == 1
    assert diag.auto_filled_count == 1
    assert any(b.action_id == "ACT_01" for b in plan.behaviors)
    assert any(b.api_endpoints == ["POST /kb/file/queryList"] for b in plan.behaviors)


def test_s2_uses_real_codegraph_toolkit_and_native_tools_without_fanout(tmp_path: Path):
    """S2 uses real GraphStore (.codegraph/codegraph.db) + LocalCodeGraphToolkit + SourceLedger."""
    (tmp_path / "src" / "action").mkdir(parents=True)
    (tmp_path / "src" / "ActionFacade.java").write_text(
        "package com.demo;\n"
        "public class ActionFacade {\n"
        "    private RegenerateSlice regenerateSliceService;\n"
        "    private AddApp addAppService;\n"
        "    public void regenerateSlice(List<String> fileIds, Boolean deleteGraph) {\n"
        "        regenerateSliceService.execute(fileIds, deleteGraph);\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "action" / "AddApp.java").write_text(
        "package com.demo.action;\n"
        "public class AddApp {\n"
        "    public void execute(Object app) { throw new RuntimeException(); }\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "action" / "RegenerateSlice.java").write_text(
        "package com.demo.action;\n"
        "public class RegenerateSlice {\n"
        "    public void execute(List<String> fileIds, Boolean deleteGraph) {\n"
        "        if (fileIds == null || fileIds.isEmpty()) {\n"
        "            throw new BizException(\"请选择需要重建切片的文件\");\n"
        "        }\n"
        "        if (Boolean.TRUE.equals(deleteGraph)) {\n"
        "            graphService.clearByFiles(fileIds);\n"
        "        }\n"
        "        sliceQueue.enqueue(fileIds);\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    db_dir = tmp_path / ".codegraph"
    db_dir.mkdir()
    conn = sqlite3.connect(str(db_dir / "codegraph.db"))
    conn.execute(
        "CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, "
        "file_path TEXT, language TEXT, start_line INT, end_line INT)"
    )
    conn.execute("CREATE TABLE edges (source TEXT, target TEXT, kind TEXT)")
    conn.execute(
        "INSERT INTO nodes VALUES ('n1', 'method', 'regenerateSlice', 'com.demo.ActionFacade.regenerateSlice', "
        "'src/ActionFacade.java', 'java', 5, 7)"
    )
    conn.execute(
        "INSERT INTO nodes VALUES ('n2', 'class', 'RegenerateSlice', 'com.demo.action.RegenerateSlice', "
        "'src/action/RegenerateSlice.java', 'java', 2, 12)"
    )
    conn.commit()
    conn.close()

    ep = EndpointEntry(
        method="POST",
        path="/kb/file/regenerateSlice",
        is_write_op=True,
        entry_symbol="regenerateSlice",
        entry_file="src/ActionFacade.java",
        entry_start_line=5,
        entry_end_line=7,
    )
    behavior = BehaviorUnit(
        action_id="ACT_01",
        module_group="切片处理",
        name="重新生成切片",
        trigger_type="user_action",
        ui_label="重建切片",
        is_write_op=True,
        api_endpoints=["POST /kb/file/regenerateSlice"],
    )

    provider = FakeProvider(
        [
            TurnResponse(
                tool_calls=[
                    ToolCall(
                        id="tc1",
                        name="search_code",
                        arguments={"keyword": "regenerateSliceService", "scope": "backend", "path_glob": "*ActionFacade.java"},
                    ),
                    ToolCall(
                        id="tc2",
                        name="codegraph_explore",
                        arguments={"query": "RegenerateSlice"},
                    ),
                ]
            ),
            TurnResponse(content="{", truncated=True),
            TurnResponse(
                parsed_dict={
                    "updated_inputs": ["fileIds", "deleteGraph"],
                    "affected_tables": ["kb_lib_file"],
                    "rules": [
                        {
                            "rule_id": "R1",
                            "action_ids": ["ACT_01"],
                            "category": "validation",
                            "condition": "fileIds 为空列表",
                            "constraint_or_logic": "拦截切片重建请求",
                            "outcome": "抛出业务异常：请选择需要重建切片的文件",
                            "is_negative_branch": True,
                            "anchors": [
                                {
                                    "file_path": "src/action/RegenerateSlice.java",
                                    "start_line": 4,
                                    "end_line": 6,
                                    "symbol": "execute",
                                    "tier": "backend_domain",
                                }
                            ],
                        }
                    ],
                }
            ),
        ]
    )

    retriever = DemandDrivenActionRetriever(
        tmp_path,
        budget=ActionPullBudget(write_max_tool_turns=4),
    )
    result = retriever.pull_action(
        behavior,
        {"POST /kb/file/regenerateSlice": ep},
        [],
        provider,
    )

    assert result.trace.codegraph_indexed is True
    assert result.trace.api_endpoints == ["POST /kb/file/regenerateSlice"]
    assert result.trace.tool_turns == 1
    assert result.trace.format_retries == 1
    assert any("truncated" in e for e in result.trace.draft_errors)
    assert result.trace.stop_reason == "done"
    assert len(result.trace.tool_calls) == 2
    assert "src/action/RegenerateSlice.java" in result.trace.observed_ranges
    assert "src/action/AddApp.java" not in result.trace.observed_ranges
    sys_content = provider.calls[0]["messages"][0]["content"]
    assert "permission_guard" in sys_content and "backend_domain" in sys_content
    assert "NEW_CTX_01" in sys_content and "语义自包含" in sys_content
    assert "排除纯框架样板" in sys_content
    assert "无需检索或读取前端文件" in sys_content
    assert provider.calls[0]["has_tools"] is True
    assert provider.calls[2]["has_tools"] is False
    assert provider.calls[2]["schema"] == "ActionExtractionOutput"
    assert provider.calls[2]["reasoning_effort"] == "none"

    plan = BehaviorPlan(entry_id="kn_file", page_title="知识文件库", behaviors=[behavior])
    ledger = assemble_ledger(plan, [result])
    fact_index = FactIndex(
        entry_id="kn_file",
        page_title="知识文件库",
        frontend_actions=[{"ui_label": "重建切片", "trigger_type": "user_action", "site": "KnFile.vue:50"}],
        endpoints=[ep],
    )
    report = validate_ledger(ledger, fact_index, tmp_path, enforce_observed=True)
    assert report.passed is True
    assert ledger.rules[0].rule_id == "BR_001"


def test_s2_read_code_lines_not_post_truncated_while_search_is_soft_trimmed_and_dup_guarded(tmp_path: Path):
    """read_code_lines must never be post-truncated after SourceLedger registration, even past soft budget,
    and exact re-reads of already-delivered spans are short-circuited."""
    (tmp_path / "src").mkdir(parents=True)
    entry_f = tmp_path / "src" / "Entry.java"
    entry_f.write_text("public class Entry {\n    void run() { target.execute(); }\n}\n", encoding="utf-8")

    target_f = tmp_path / "src" / "LongAction.java"
    target_lines = [f"    String line_{i:03d} = \"{'x' * 45}_END_{i:03d}\";" for i in range(1, 121)]
    target_f.write_text("\n".join(target_lines) + "\n", encoding="utf-8")

    ep = EndpointEntry(
        method="POST",
        path="/kb/file/run",
        is_write_op=True,
        entry_symbol="run",
        entry_file="src/Entry.java",
        entry_start_line=1,
        entry_end_line=3,
    )
    behavior = BehaviorUnit(
        action_id="ACT_01",
        module_group="文件操作",
        name="执行长动作",
        trigger_type="user_action",
        is_write_op=True,
        api_endpoints=["POST /kb/file/run"],
    )

    provider = FakeProvider(
        [
            TurnResponse(
                tool_calls=[
                    ToolCall(
                        id="tc_read",
                        name="read_code_lines",
                        arguments={"file_path": "src/LongAction.java", "start": 1, "end": 120},
                    ),
                    ToolCall(
                        id="tc_dup",
                        name="read_code_lines",
                        arguments={"file_path": "src/LongAction.java", "start": 1, "end": 120},
                    ),
                    ToolCall(
                        id="tc_search",
                        name="search_code",
                        arguments={"keyword": "END_", "scope": "all", "context_lines": 2},
                    ),
                ]
            ),
            TurnResponse(
                parsed_dict={
                    "rules": [
                        {
                            "rule_id": "R1",
                            "action_ids": ["ACT_01"],
                            "category": "state_transition",
                            "condition": "执行到尾部 L120",
                            "constraint_or_logic": "完成处理",
                            "outcome": "返回成功",
                            "is_negative_branch": False,
                            "anchors": [
                                {
                                    "file_path": "src/LongAction.java",
                                    "start_line": 118,
                                    "end_line": 120,
                                    "tier": "backend_domain",
                                }
                            ],
                        }
                    ]
                }
            ),
        ]
    )

    retriever = DemandDrivenActionRetriever(
        tmp_path,
        budget=ActionPullBudget(
            write_max_tool_turns=4,
            max_chars_per_action=50,
            soft_tool_output_chars=400,
        ),
    )
    result = retriever.pull_action(behavior, {"POST /kb/file/run": ep}, [], provider)

    turn2_msgs = {m["tool_call_id"]: m["content"] for m in provider.calls[1]["messages"] if m.get("role") == "tool"}
    assert "END_001" in turn2_msgs["tc_read"] and "END_120" in turn2_msgs["tc_read"]
    assert "已截断" not in turn2_msgs["tc_read"]
    assert "已读取过" in turn2_msgs["tc_dup"]
    assert "已达字符软预算" in turn2_msgs["tc_search"]
    assert result.trace.observed_ranges["src/LongAction.java"] == [(1, 120)]


def test_s2_resilient_list_salvages_valid_rules_and_records_draft_errors(tmp_path: Path):
    """One malformed RuleAtom enum must NOT discard valid RuleAtoms or silently yield rules=[]."""
    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "src" / "Entry.java").write_text(
        'public class Entry {\n  static final String T = "kb_knowledge_file"; void run() {}\n}\n',
        encoding="utf-8",
    )

    ep = EndpointEntry(
        method="POST",
        path="/kb/file/run",
        is_write_op=True,
        entry_symbol="run",
        entry_file="src/Entry.java",
        entry_start_line=1,
        entry_end_line=3,
    )
    behavior = BehaviorUnit(
        action_id="ACT_01",
        module_group="文件操作",
        name="执行动作",
        trigger_type="user_action",
        is_write_op=True,
        api_endpoints=["POST /kb/file/run"],
    )

    provider = FakeProvider(
        [
            TurnResponse(
                parsed_dict={
                    "affected_tables": ["kb_knowledge_file"],
                    "rules": [
                        {
                            "rule_id": "R1",
                            "action_ids": ["ACT_01"],
                            "category": "validation",
                            "condition": "参数为空",
                            "constraint_or_logic": "拦截请求",
                            "outcome": "返回失败",
                            "is_negative_branch": True,
                            "anchors": [
                                {"file_path": "src/Entry.java", "start_line": 1, "end_line": 3, "tier": "backend_domain"}
                            ],
                        },
                        {
                            "rule_id": "R2",
                            "action_ids": ["ACT_01"],
                            "category": "INVALID_ENUM_VALUE",
                            "condition": "坏规则",
                            "constraint_or_logic": "坏规则",
                            "outcome": "坏规则",
                            "is_negative_branch": False,
                            "anchors": [],
                        },
                    ],
                }
            )
        ]
    )

    retriever = DemandDrivenActionRetriever(tmp_path)
    result = retriever.pull_action(behavior, {"POST /kb/file/run": ep}, [], provider)

    assert len(result.rules) == 1
    assert result.rules[0].rule_id == "R1"
    assert result.affected_tables == ["kb_knowledge_file"]
    assert result.trace.stop_reason == "done"
    assert len(result.trace.draft_errors) == 1
    assert "rules[1]" in result.trace.draft_errors[0]


def test_s3_gate_enforces_observed_ranges_and_emits_single_action_reflow(tmp_path: Path):
    svc = tmp_path / "src" / "MoveFile.java"
    svc.parent.mkdir(parents=True)
    svc.write_text("\n".join(f"// line {i}" for i in range(1, 31)), encoding="utf-8")

    fact_index = FactIndex(
        entry_id="kn_file",
        page_title="知识文件库",
        endpoints=[
            EndpointEntry(method="POST", path="/kb/file/move", is_write_op=True),
            EndpointEntry(method="POST", path="/kb/file/delete", is_write_op=True),
        ],
    )
    ledger = PageRuleLedger(
        entry_id="kn_file",
        page_title="知识文件库",
        behaviors=[
            BehaviorUnit(
                action_id="ACT_01",
                module_group="文件操作",
                name="移动文件",
                trigger_type="user_action",
                ui_label="移动到",
                is_write_op=True,
                api_endpoints=["POST /kb/file/move"],
            ),
            BehaviorUnit(
                action_id="ACT_02",
                module_group="文件操作",
                name="删除文件",
                trigger_type="user_action",
                ui_label="删除",
                is_write_op=True,
                api_endpoints=["POST /kb/file/delete"],
            ),
        ],
        rules=[
            RuleAtom(
                rule_id="BR_001",
                action_ids=["ACT_01"],
                category="validation",
                condition="目标目录与原目录一致",
                constraint_or_logic="跳过移动",
                outcome="提示无需移动",
                is_negative_branch=True,
                anchors=[
                    EvidenceAnchor(
                        file_path="src/MoveFile.java",
                        start_line=20,
                        end_line=25,
                        tier="backend_domain",
                    )
                ],
            )
        ],
        observed_ranges={"src/MoveFile.java": [(1, 10)]},
    )

    report = validate_ledger(ledger, fact_index, tmp_path, enforce_observed=True)
    codes = {f.code for f in report.findings}
    assert report.passed is False
    assert "ANCHOR_LINE_UNOBSERVED" in codes
    assert "WRITE_ACTION_NO_RULE" in codes
    assert report.reflow_action_ids == ["ACT_01", "ACT_02"]


def test_s3_gate_isolates_observed_ranges_by_action_and_reflows_only_missing_action(tmp_path: Path):
    """Per-action observed_ranges_by_action prevents ACT_01's reads from masking ACT_02's unobserved anchor
    and only marks ACT_02 (not ACT_01) for reflow."""
    svc = tmp_path / "src" / "SharedService.java"
    svc.parent.mkdir(parents=True)
    svc.write_text("\n".join(f"// line {i}" for i in range(1, 61)), encoding="utf-8")

    fact_index = FactIndex(
        entry_id="kn_file",
        page_title="知识文件库",
        endpoints=[
            EndpointEntry(method="POST", path="/kb/file/move", is_write_op=True),
            EndpointEntry(method="POST", path="/kb/file/delete", is_write_op=True),
        ],
    )
    b1 = BehaviorUnit(
        action_id="ACT_01",
        module_group="文件操作",
        name="移动文件",
        trigger_type="user_action",
        is_write_op=True,
        api_endpoints=["POST /kb/file/move"],
    )
    b2 = BehaviorUnit(
        action_id="ACT_02",
        module_group="文件操作",
        name="删除文件",
        trigger_type="user_action",
        is_write_op=True,
        api_endpoints=["POST /kb/file/delete"],
    )
    ledger = PageRuleLedger(
        entry_id="kn_file",
        page_title="知识文件库",
        behaviors=[b1, b2],
        rules=[
            RuleAtom(
                rule_id="BR_001",
                action_ids=["ACT_01", "ACT_02"],
                category="permission_guard",
                condition="文档处于处理中",
                constraint_or_logic="禁止并发修改",
                outcome="抛出处理中异常",
                is_negative_branch=True,
                anchors=[
                    EvidenceAnchor(
                        file_path="src/SharedService.java",
                        start_line=20,
                        end_line=25,
                        tier="backend_domain",
                    )
                ],
            )
        ],
        observed_ranges={"src/SharedService.java": [(1, 50)]},
        observed_ranges_by_action={
            "ACT_01": {"src/SharedService.java": [(1, 50)]},
            "ACT_02": {"src/SharedService.java": [(1, 10)]},
        },
    )

    report = validate_ledger(ledger, fact_index, tmp_path, enforce_observed=True)
    assert report.passed is False
    unobs = [f for f in report.findings if f.code == "ANCHOR_LINE_UNOBSERVED"]
    assert len(unobs) == 1
    assert "ACT_02" in unobs[0].message and "ACT_01" not in unobs[0].message
    assert report.reflow_action_ids == ["ACT_02"]


def test_s3_gate_normalizes_dual_root_paths_for_observed_ranges_and_overlap(tmp_path: Path):
    """Paths relative to repo_root vs client_root (any directory name) resolve to the same physical file."""
    repo_root = tmp_path / "repo"
    client_root = repo_root / "frontend_ui"
    vue_file = client_root / "src" / "views" / "Page.vue"
    vue_file.parent.mkdir(parents=True)
    vue_file.write_text("\n".join(f"// vue line {i}" for i in range(1, 36)), encoding="utf-8")

    ep = EndpointEntry(method="POST", path="/kb/file/upload", is_write_op=True)
    fact_index = FactIndex(entry_id="kn_file", page_title="知识文件库", endpoints=[ep])
    behavior = BehaviorUnit(
        action_id="ACT_01",
        module_group="文件操作",
        name="上传文件",
        trigger_type="user_action",
        is_write_op=True,
        api_endpoints=["POST /kb/file/upload"],
    )

    r_observed = RuleAtom(
        rule_id="BR_001",
        action_ids=["ACT_01"],
        category="ui_interaction",
        condition="未选择上传文件",
        constraint_or_logic="阻止提交并提示选择文件",
        outcome="提示请先选择文件",
        is_negative_branch=True,
        anchors=[
            EvidenceAnchor(
                file_path="src/views/Page.vue",
                start_line=10,
                end_line=15,
                tier="frontend",
            )
        ],
    )
    r_dup_cross_root = RuleAtom(
        rule_id="BR_002",
        action_ids=["ACT_01"],
        category="ui_interaction",
        condition="文件列表为空时点击确认",
        constraint_or_logic="校验文件列表",
        outcome="提示请先选择文件",
        is_negative_branch=True,
        anchors=[
            EvidenceAnchor(
                file_path="frontend_ui/src/views/Page.vue",
                start_line=12,
                end_line=16,
                tier="frontend",
            )
        ],
    )
    r_unobserved = RuleAtom(
        rule_id="BR_003",
        action_ids=["ACT_01"],
        category="validation",
        condition="文件大小超限",
        constraint_or_logic="拒绝上传",
        outcome="提示文件过大",
        is_negative_branch=True,
        anchors=[
            EvidenceAnchor(
                file_path="src/views/Page.vue",
                start_line=30,
                end_line=35,
                tier="frontend",
            )
        ],
    )

    ledger = PageRuleLedger(
        entry_id="kn_file",
        page_title="知识文件库",
        behaviors=[behavior],
        rules=[r_observed, r_dup_cross_root, r_unobserved],
        observed_ranges={"frontend_ui/src/views/Page.vue": [(1, 20)]},
        observed_ranges_by_action={
            "ACT_01": {"frontend_ui/src/views/Page.vue": [(1, 20)]}
        },
    )

    report = validate_ledger(
        ledger, fact_index, repo_root, client_root=client_root, enforce_observed=True
    )
    unobs_targets = [f.target_id for f in report.findings if f.code == "ANCHOR_LINE_UNOBSERVED"]
    dup_targets = [f.target_id for f in report.findings if f.code == "POTENTIAL_DUPLICATE_RULE"]
    assert unobs_targets == ["BR_003"]
    assert dup_targets == ["BR_002"]


def test_s3_reflow_merge_preserves_r1_observed_ranges_metadata_and_contexts(tmp_path: Path):
    """Incremental S3->S2 reflow must accumulate R1+R2 observed ranges, preserve R1 metadata/contexts,
    and let R2 pass gate without amnesia."""
    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "src" / "ServiceA.java").write_text("\n".join(f"// a {i}" for i in range(1, 41)), encoding="utf-8")
    (tmp_path / "src" / "Query.xml").write_text("\n".join(f"<!-- x {i} -->" for i in range(1, 31)), encoding="utf-8")

    ep = EndpointEntry(method="POST", path="/kb/file/queryList", is_write_op=False)
    fact_index = FactIndex(entry_id="kn_file", page_title="知识文件库", endpoints=[ep])
    behavior = BehaviorUnit(
        action_id="ACT_02",
        module_group="列表",
        name="筛选查询",
        trigger_type="query_filter",
        is_write_op=False,
        api_endpoints=["POST /kb/file/queryList"],
    )
    plan = BehaviorPlan(
        entry_id="kn_file",
        page_title="知识文件库",
        shared_contexts=[
            SharedContextAtom(context_id="CTX_01", name="路由上下文", kind="state_var", summary="S1 上下文")
        ],
        behaviors=[behavior],
    )

    r1_res = ActionEvidenceResult(
        action_id="ACT_02",
        updated_inputs=["quickTag"],
        affected_tables=["kb_knowledge_file"],
        new_shared_contexts=[
            SharedContextAtom(
                context_id="NEW_CTX_01",
                name="快捷标签覆盖口径",
                kind="state_var",
                summary="quickTag 覆盖下拉筛选",
                anchors=[EvidenceAnchor(file_path="src/ServiceA.java", start_line=10, end_line=20, tier="backend_domain")],
            )
        ],
        rules=[
            RuleAtom(
                rule_id="R1",
                action_ids=["ACT_02"],
                category="calculation",
                condition="携带 quickTag",
                constraint_or_logic="覆盖下拉条件",
                outcome="返回标签过滤结果",
                is_negative_branch=False,
                shared_context_refs=["CTX_01", "NEW_CTX_01"],
                anchors=[EvidenceAnchor(file_path="src/ServiceA.java", start_line=10, end_line=20, tier="backend_domain")],
            ),
            RuleAtom(
                rule_id="R2",
                action_ids=["ACT_02"],
                category="calculation",
                condition="分页查询",
                constraint_or_logic="按上传时间倒序分页",
                outcome="返回分页列表",
                is_negative_branch=False,
                anchors=[EvidenceAnchor(file_path="src/Query.xml", start_line=5, end_line=16, tier="data_access")],
            ),
        ],
        trace=ActionPullTrace(
            action_id="ACT_02",
            api_endpoints=["POST /kb/file/queryList"],
            observed_ranges={"src/ServiceA.java": [(1, 30)]},
        ),
    )

    r1_ledger = assemble_ledger(plan, [r1_res])
    g1 = validate_ledger(r1_ledger, fact_index, tmp_path, enforce_observed=True)
    assert g1.passed is False
    assert g1.reflow_action_ids == ["ACT_02"]

    r2_raw = ActionEvidenceResult(
        action_id="ACT_02",
        rules=list(r1_ledger.rules),
        trace=ActionPullTrace(
            action_id="ACT_02",
            api_endpoints=["POST /kb/file/queryList"],
            observed_ranges={"src/Query.xml": [(1, 25)]},
        ),
    )
    merged = merge_reflow_result(
        None,
        r2_raw,
        prev_observed=r1_ledger.observed_ranges_by_action.get("ACT_02"),
        prev_behavior=r1_ledger.behaviors[0],
        fallback_shared_contexts=r1_ledger.shared_contexts,
        plan_ctx_ids={"CTX_01"},
    )
    r2_ledger = assemble_ledger(plan, [merged])
    g2 = validate_ledger(r2_ledger, fact_index, tmp_path, enforce_observed=True)
    assert g2.passed is True
    assert g2.metrics["valid_anchor_ratio"] == 1.0
    assert "kb_knowledge_file" in r2_ledger.behaviors[0].affected_tables
    assert len(r2_ledger.shared_contexts) == 2


def test_s3_assemble_remaps_colliding_contexts_dedups_overlapping_s2_anchors_and_keeps_full_condition_distinct():
    """Concurrent actions emitting NEW_CTX_01 are cleanly renumbered; S2 contexts sharing >=50% anchor overlap
    deduplicate deterministically; rules sharing >30-char condition prefix on same anchor are NOT falsely merged."""
    b1 = BehaviorUnit(
        action_id="ACT_01",
        module_group="切片",
        name="重切",
        trigger_type="user_action",
        is_write_op=True,
        api_endpoints=["POST /kb/file/regenerateSlice"],
    )
    b2 = BehaviorUnit(
        action_id="ACT_02",
        module_group="图谱",
        name="重推",
        trigger_type="user_action",
        is_write_op=True,
        api_endpoints=["POST /kb/graph/repush"],
    )
    plan = BehaviorPlan(
        entry_id="kn_file",
        page_title="知识文件库",
        shared_contexts=[
            SharedContextAtom(
                context_id="CTX_01",
                name="路由策略上下文",
                kind="state_var",
                summary="S1 路由变量",
            )
        ],
        behaviors=[b1, b2],
    )
    shared_anchor = EvidenceAnchor(
        file_path="src/Dispatch.java", start_line=10, end_line=25, tier="backend_domain"
    )
    guard_anchor = EvidenceAnchor(
        file_path="src/RecycleAccessGuard.java", start_line=27, end_line=58, tier="backend_domain"
    )
    res1 = ActionEvidenceResult(
        action_id="ACT_01",
        new_shared_contexts=[
            SharedContextAtom(
                context_id="NEW_CTX_01",
                name="切片队列在队守卫",
                kind="shared_guard",
                summary="防止重切重复入队",
                anchors=[EvidenceAnchor(file_path="src/Queue.java", start_line=1, end_line=20, tier="backend_domain")],
            ),
            SharedContextAtom(
                context_id="NEW_CTX_02",
                name="回收站操作人上下文",
                kind="state_var",
                summary="RecycleOperator",
                anchors=[guard_anchor],
            ),
        ],
        rules=[
            RuleAtom(
                rule_id="R1",
                action_ids=["ACT_01"],
                category="state_transition",
                condition="知识库切分策略 kb.getSplitStrategy() == SplitStrategyEnum.TYPICAL",
                constraint_or_logic="走 TYPICAL 清理重建路径",
                outcome="重建 TYPICAL 图谱",
                is_negative_branch=False,
                shared_context_refs=["CTX_01", "NEW_CTX_01"],
                anchors=[shared_anchor],
            ),
            RuleAtom(
                rule_id="R2",
                action_ids=["ACT_01"],
                category="state_transition",
                condition="知识库切分策略 kb.getSplitStrategy() == SplitStrategyEnum.SOFTWARE_HIS",
                constraint_or_logic="走 SOFTWARE_HIS 退役重建路径",
                outcome="重建 SOFTWARE_HIS 图谱",
                is_negative_branch=False,
                shared_context_refs=["NEW_CTX_02"],
                anchors=[shared_anchor],
            ),
        ],
        trace=ActionPullTrace(
            action_id="ACT_01",
            api_endpoints=["POST /kb/file/regenerateSlice"],
            observed_ranges={"src/Dispatch.java": [(1, 30)]},
        ),
    )
    res2 = ActionEvidenceResult(
        action_id="ACT_02",
        new_shared_contexts=[
            SharedContextAtom(
                context_id="NEW_CTX_01",
                name="Neo4j 图谱同步锁",
                kind="shared_guard",
                summary="防止并发推送冲突",
                anchors=[EvidenceAnchor(file_path="src/SyncLock.java", start_line=1, end_line=15, tier="backend_domain")],
            ),
            SharedContextAtom(
                context_id="NEW_CTX_02",
                name="当前登录操作人 RecycleOperator",
                kind="shared_guard",
                summary="同源操作人守卫",
                anchors=[guard_anchor],
            ),
        ],
        rules=[
            RuleAtom(
                rule_id="R1",
                action_ids=["ACT_02"],
                category="permission_guard",
                condition="推送锁已占用",
                constraint_or_logic="拒绝并发重推",
                outcome="返回锁定提示",
                is_negative_branch=True,
                shared_context_refs=["CTX_01", "NEW_CTX_01", "NEW_CTX_02"],
                anchors=[
                    EvidenceAnchor(
                        file_path="src/Repush.java", start_line=5, end_line=12, tier="backend_domain"
                    )
                ],
            )
        ],
        trace=ActionPullTrace(
            action_id="ACT_02",
            api_endpoints=["POST /kb/graph/repush"],
            observed_ranges={"src/Repush.java": [(1, 20)]},
        ),
    )

    ledger = assemble_ledger(plan, [res1, res2])
    ctx_by_id = {c.context_id: c.name for c in ledger.shared_contexts}
    assert ctx_by_id == {
        "CTX_01": "路由策略上下文",
        "CTX_02": "切片队列在队守卫",
        "CTX_03": "回收站操作人上下文",
        "CTX_04": "Neo4j 图谱同步锁",
    }
    assert len(ledger.rules) == 3
    assert ledger.rules[0].shared_context_refs == ["CTX_01", "CTX_02"]
    assert ledger.rules[1].shared_context_refs == ["CTX_03"]
    assert ledger.rules[2].shared_context_refs == ["CTX_01", "CTX_04", "CTX_03"]
    assert set(ledger.observed_ranges_by_action.keys()) == {"ACT_01", "ACT_02"}
    assert "src/Dispatch.java" not in ledger.observed_ranges_by_action["ACT_02"]


def test_run_poc_skips_stale_and_legacy_traces_on_plan_change(tmp_path: Path):
    """load_matching_traces skips stale traces from an earlier fallback plan and untagged legacy traces."""
    traces_dir = tmp_path / "03_action_traces"
    traces_dir.mkdir()

    plan = BehaviorPlan(
        entry_id="kn_file",
        page_title="知识文件库",
        behaviors=[
            BehaviorUnit(
                action_id="ACT_03",
                module_group="目录树",
                name="目录树加载",
                trigger_type="ui_event",
                is_write_op=False,
                api_endpoints=["POST /kb/catalogTree/queryList"],
            ),
            BehaviorUnit(
                action_id="ACT_13",
                module_group="切片",
                name="重新生成切片",
                trigger_type="user_action",
                is_write_op=True,
                api_endpoints=["POST /kb/libFile/regenerateSlice"],
            ),
        ],
    )

    legacy = ActionEvidenceResult(
        action_id="ACT_03",
        trace=ActionPullTrace(action_id="ACT_03", api_endpoints=[]),
    )
    (traces_dir / "ACT_03.json").write_text(legacy.model_dump_json(), encoding="utf-8")

    orphan = ActionEvidenceResult(
        action_id="ACT_99",
        trace=ActionPullTrace(action_id="ACT_99", api_endpoints=["POST /kb/old"]),
    )
    (traces_dir / "ACT_99.json").write_text(orphan.model_dump_json(), encoding="utf-8")

    valid = ActionEvidenceResult(
        action_id="ACT_13",
        trace=ActionPullTrace(
            action_id="ACT_13", api_endpoints=["POST /kb/libFile/regenerateSlice"]
        ),
    )
    (traces_dir / "ACT_13.json").write_text(valid.model_dump_json(), encoding="utf-8")

    matched, skipped = load_matching_traces(traces_dir, plan)
    assert list(matched.keys()) == ["ACT_13"]
    assert len(skipped) == 2


def test_s3_gate_enclosing_symbol_and_disjoint_branch_dedup_no_false_warnings(tmp_path: Path):
    """G1 resolves enclosing method symbol via CodeGraph/upward scan; G4 does not truncate shared condition prefixes."""
    (tmp_path / "src").mkdir(parents=True)
    action_f = tmp_path / "src" / "RegenerateSlice.java"
    lines = [
        "package com.demo;",
        "public class RegenerateSlice {",
        "    public void execute(List<String> fileIds, Boolean deleteGraph) {",
    ]
    lines += [f"        int filler_{i} = {i};" for i in range(4, 25)]
    lines += [
        "        if (kb.getSplitStrategy() == SplitStrategyEnum.TYPICAL) {",
        "            docDeleteService.deleteDocumentGraphForRegenerate(fileId);",
        "            typicalGraphDictSeeder.ensureProfessionAndDomain(file);",
        "        }",
        "        // separator",
        "        if (kb.getSplitStrategy() == SplitStrategyEnum.SOFTWARE_HIS) {",
        "            projectGraphDeleteService.deleteDocumentGraphForRegenerate(fileId);",
        "            projectFileGraphService.ensureForFiles(fileIds);",
        "        }",
        "    }",
        "}",
    ]
    action_f.write_text("\n".join(lines) + "\n", encoding="utf-8")

    db_dir = tmp_path / ".codegraph"
    db_dir.mkdir()
    conn = sqlite3.connect(str(db_dir / "codegraph.db"))
    conn.execute(
        "CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, "
        "file_path TEXT, language TEXT, start_line INT, end_line INT)"
    )
    conn.execute("CREATE TABLE edges (source TEXT, target TEXT, kind TEXT)")
    conn.execute(
        "INSERT INTO nodes VALUES ('m_exec', 'method', 'execute', 'com.demo.RegenerateSlice.execute', "
        "'src/RegenerateSlice.java', 'java', 3, 34)"
    )
    conn.commit()
    conn.close()

    ep = EndpointEntry(method="POST", path="/kb/file/regenerateSlice", is_write_op=True)
    fact_index = FactIndex(entry_id="kn_file", page_title="知识文件库", endpoints=[ep])
    behavior = BehaviorUnit(
        action_id="ACT_03",
        module_group="切片处理",
        name="重新切片",
        trigger_type="user_action",
        is_write_op=True,
        api_endpoints=["POST /kb/file/regenerateSlice"],
    )

    r_typical = RuleAtom(
        rule_id="BR_005",
        action_ids=["ACT_03"],
        category="state_transition",
        condition="知识库切分策略 kb.getSplitStrategy() == SplitStrategyEnum.TYPICAL 且 deleteGraph 为 true",
        constraint_or_logic="先删图谱再调用 typicalGraphDictSeeder 重建",
        outcome="TYPICAL 图谱完成重建",
        is_negative_branch=False,
        anchors=[
            EvidenceAnchor(
                file_path="src/RegenerateSlice.java",
                start_line=25,
                end_line=28,
                symbol="execute",
                tier="backend_domain",
            )
        ],
    )
    r_his = RuleAtom(
        rule_id="BR_006",
        action_ids=["ACT_03"],
        category="state_transition",
        condition="知识库切分策略 kb.getSplitStrategy() == SplitStrategyEnum.SOFTWARE_HIS",
        constraint_or_logic="退役旧图谱并调用 projectFileGraphService 重建",
        outcome="SOFTWARE_HIS 图谱完成重建",
        is_negative_branch=False,
        anchors=[
            EvidenceAnchor(
                file_path="src/RegenerateSlice.java",
                start_line=30,
                end_line=33,
                symbol="execute",
                tier="backend_domain",
            )
        ],
    )
    r_bad_sym = RuleAtom(
        rule_id="BR_007",
        action_ids=["ACT_03"],
        category="validation",
        condition="测试无效符号告警",
        constraint_or_logic="核验未知符号仍会被检出",
        outcome="产生告警",
        is_negative_branch=True,
        anchors=[
            EvidenceAnchor(
                file_path="src/RegenerateSlice.java",
                start_line=25,
                end_line=28,
                symbol="nonExistentMethod",
                tier="backend_domain",
            )
        ],
    )
    r_real_dup = r_his.model_copy(update={"rule_id": "BR_008"})

    ledger = PageRuleLedger(
        entry_id="kn_file",
        page_title="知识文件库",
        behaviors=[behavior],
        rules=[r_typical, r_his, r_bad_sym, r_real_dup],
        observed_ranges={"src/RegenerateSlice.java": [(1, 35)]},
    )

    report = validate_ledger(ledger, fact_index, tmp_path, enforce_observed=True)
    assert report.passed is True
    sym_warns = [f.target_id for f in report.findings if f.code == "ANCHOR_SYMBOL_MISMATCH"]
    dup_warns = [f.target_id for f in report.findings if f.code == "POTENTIAL_DUPLICATE_RULE"]
    assert sym_warns == ["BR_007"]
    assert dup_warns == ["BR_008"]


def test_s3_assemble_deduplicates_shared_rules_and_s4_projects_views():
    b1 = BehaviorUnit(
        action_id="ACT_01",
        module_group="文件操作",
        name="批量移动",
        trigger_type="user_action",
        ui_label="移动到",
        is_write_op=True,
        api_endpoints=["POST /kb/file/move"],
    )
    b2 = BehaviorUnit(
        action_id="ACT_02",
        module_group="文件操作",
        name="删除文件",
        trigger_type="user_action",
        ui_label="删除",
        is_write_op=True,
        api_endpoints=["POST /kb/file/delete"],
    )
    shared_anchor = EvidenceAnchor(
        file_path="src/FileGuard.java", start_line=12, end_line=18, tier="backend_domain"
    )

    res1 = ActionEvidenceResult(
        action_id="ACT_01",
        rules=[
            RuleAtom(
                rule_id="R1",
                action_ids=["ACT_01"],
                category="permission_guard",
                condition="文件处于解析中状态",
                constraint_or_logic="拒绝变更操作",
                outcome="提示处理中文件禁止操作",
                is_negative_branch=True,
                anchors=[shared_anchor],
            )
        ],
        trace=ActionPullTrace(action_id="ACT_01", observed_ranges={"src/FileGuard.java": [(1, 30)]}),
    )
    res2 = ActionEvidenceResult(
        action_id="ACT_02",
        rules=[
            RuleAtom(
                rule_id="R1",
                action_ids=["ACT_02"],
                category="permission_guard",
                condition="文件处于解析中状态",
                constraint_or_logic="拒绝变更操作",
                outcome="提示处理中文件禁止操作",
                is_negative_branch=True,
                anchors=[shared_anchor],
            )
        ],
        trace=ActionPullTrace(action_id="ACT_02", observed_ranges={"src/FileGuard.java": [(1, 30)]}),
    )

    plan = BehaviorPlan(
        entry_id="kn_file",
        page_title="知识文件库",
        shared_contexts=[
            SharedContextAtom(
                context_id="CTX_01",
                name="文件状态",
                kind="dict_enum",
                summary="待解析/解析中/已完成",
            )
        ],
        behaviors=[b1, b2],
    )
    ledger = assemble_ledger(plan, [res1, res2])
    assert len(ledger.rules) == 1
    assert ledger.rules[0].rule_id == "BR_001"
    assert ledger.rules[0].action_ids == ["ACT_01", "ACT_02"]

    srs_md = render_srs_markdown(ledger)
    assert "[跨动作共享]" in srs_md
    tests_md = render_tests_markdown(ledger)
    scenarios = build_test_scenarios(ledger)
    assert len(scenarios) == 3
    assert "动作覆盖率**: 100.0%" in tests_md
    assert "规则覆盖率**: 100.0%" in tests_md


def test_s4_toolless_llm_map_reduce_projector_validates_provenance_and_renumbers():
    """S4 Map-Reduce projector shares RuleCategory with ledger, runs Header + bounded per-module SRS/Test chunks
    with zero tools, catches fabricated BR_xxx via provenance retry, and formats summaries/design_notes cleanly."""
    ledger = PageRuleLedger(
        entry_id="kn_file",
        page_title="知识文件库",
        shared_contexts=[
            SharedContextAtom(
                context_id="CTX_01",
                name="处理状态",
                kind="dict_enum",
                summary="启用/停用",
                code_key="StatusEnum",
            )
        ],
        behaviors=[
            BehaviorUnit(
                action_id="ACT_01",
                module_group="切片管理",
                name="启停文件",
                trigger_type="user_action",
                ui_label="开始/停止处理",
                is_write_op=True,
                api_endpoints=["POST /kb/file/start", "POST /kb/file/stop"],
            ),
            BehaviorUnit(
                action_id="ACT_02",
                module_group="切片管理",
                name="重切文件",
                trigger_type="user_action",
                ui_label="重新切片",
                is_write_op=True,
                api_endpoints=["POST /kb/file/regenerateSlice"],
            ),
        ],
        rules=[
            RuleAtom(
                rule_id="BR_001",
                action_ids=["ACT_01"],
                category="state_transition",
                condition="点击开始处理",
                constraint_or_logic="将文件与切片启用",
                outcome="状态变为启用",
                is_negative_branch=False,
                anchors=[EvidenceAnchor(file_path="src/Start.java", start_line=10, end_line=20)],
            ),
            RuleAtom(
                rule_id="BR_002",
                action_ids=["ACT_01"],
                category="state_transition",
                condition="点击停止处理",
                constraint_or_logic="将文件与切片停用",
                outcome="状态变为停用",
                is_negative_branch=False,
                anchors=[EvidenceAnchor(file_path="src/Stop.java", start_line=10, end_line=20)],
            ),
            RuleAtom(
                rule_id="BR_003",
                action_ids=["ACT_01"],
                category="validation",
                condition="执行异常",
                constraint_or_logic="统一捕获返回操作失败",
                outcome="返回失败提示",
                is_negative_branch=True,
                anchors=[EvidenceAnchor(file_path="src/Ctrl.java", start_line=5, end_line=12)],
            ),
            RuleAtom(
                rule_id="BR_004",
                action_ids=["ACT_02"],
                category="state_transition",
                condition="触发重新切片",
                constraint_or_logic="清理旧切片并入队",
                outcome="状态置为待处理",
                is_negative_branch=False,
                anchors=[EvidenceAnchor(file_path="src/Regen.java", start_line=10, end_line=20)],
            ),
            RuleAtom(
                rule_id="BR_005",
                action_ids=["ACT_02"],
                category="permission_guard",
                condition="文档处理中",
                constraint_or_logic="拒绝重试",
                outcome="提示处理中无法重试",
                is_negative_branch=True,
                anchors=[EvidenceAnchor(file_path="src/Regen.java", start_line=5, end_line=8)],
            ),
            RuleAtom(
                rule_id="BR_006",
                action_ids=["ACT_02"],
                category="validation",
                condition="文档不存在",
                constraint_or_logic="拦截重切",
                outcome="提示文档不存在",
                is_negative_branch=True,
                anchors=[EvidenceAnchor(file_path="src/Regen.java", start_line=1, end_line=4)],
            ),
        ],
    )

    chunks = plan_s4_module_chunks(ledger, max_rules_per_chunk=5)
    assert len(chunks) == 2
    assert [b.action_id for b in chunks[0].behaviors] == ["ACT_01"]
    assert [b.action_id for b in chunks[1].behaviors] == ["ACT_02"]

    provider = FakeProvider(
        [
            TurnResponse(
                parsed_dict={
                    "page_summary": "知识文件切片与启停管理",
                    "shared_contexts": [
                        {
                            "context_id": "CTX_01",
                            "name": "处理状态",
                            "kind": "dict_enum",
                            "summary": "启用/停用状态",
                            "source_ctx_ids": ["CTX_01"],
                        }
                    ],
                    "common_error_handling": "入口统一捕获异常并回滚事务",
                }
            ),
            TurnResponse(
                parsed_dict={
                    "folded_boilerplate_rule_ids": ["BR_003"],
                    "scenarios": [
                        {
                            "scenario_id": "SC_01",
                            "module_group": "切片管理",
                            "title": "知识文件启停切换",
                            "action_ids": ["ACT_01"],
                            "trigger_and_precondition": "在知识文件列表点击操作列「开始/停止处理」",
                            "main_flow": ["1. 用户点击启停按钮", "2. 系统更新文件与切片生效状态"],
                            "rules": [
                                {
                                    "spec_id": "SPEC_01",
                                    "title": "启停切换",
                                    "category": "state_transition",
                                    "is_negative_branch": False,
                                    "action_ids": ["ACT_01"],
                                    "description": "支持启用与停用切换",
                                    "source_rule_ids": ["BR_001", "BR_999"],
                                }
                            ],
                        }
                    ],
                }
            ),
            TurnResponse(
                parsed_dict={
                    "folded_boilerplate_rule_ids": ["BR_003"],
                    "scenarios": [
                        {
                            "scenario_id": "SC_01",
                            "module_group": "切片管理",
                            "title": "知识文件启停切换",
                            "action_ids": ["ACT_01"],
                            "trigger_and_precondition": "在知识文件列表点击操作列「开始/停止处理」",
                            "main_flow": ["1. 用户点击启停按钮", "2. 系统更新文件与切片生效状态"],
                            "rules": [
                                {
                                    "spec_id": "SPEC_01",
                                    "title": "启用文件与切片",
                                    "category": "state_transition",
                                    "is_negative_branch": False,
                                    "action_ids": ["ACT_01"],
                                    "description": "启用后文件及关联切片同步生效",
                                    "source_rule_ids": ["BR_001"],
                                },
                                {
                                    "spec_id": "SPEC_02",
                                    "title": "停用文件与切片",
                                    "category": "state_transition",
                                    "is_negative_branch": False,
                                    "action_ids": ["ACT_01"],
                                    "description": "停用后文件及关联切片不再参与检索",
                                    "source_rule_ids": ["BR_002"],
                                },
                            ],
                        }
                    ],
                }
            ),
            TurnResponse(
                parsed_dict={
                    "folded_boilerplate_rule_ids": [],
                    "scenarios": [
                        {
                            "scenario_id": "SC_01",
                            "module_group": "切片管理",
                            "title": "知识文件重新切片",
                            "action_ids": ["ACT_02"],
                            "trigger_and_precondition": "选中已完成解析文件并点击「重新切片」",
                            "main_flow": ["1. 用户触发重新切片", "2. 系统校验状态后清理旧切片并重新入队"],
                            "rules": [
                                {
                                    "spec_id": "SPEC_01",
                                    "title": "重新切片主流程与拦截",
                                    "category": "state_transition",
                                    "is_negative_branch": False,
                                    "action_ids": ["ACT_02"],
                                    "description": "校验文档存在且非处理中后重建切片",
                                    "source_rule_ids": ["BR_004", "BR_005", "BR_006"],
                                }
                            ],
                        }
                    ],
                }
            ),
            TurnResponse(
                parsed_dict={
                    "design_notes": "将启用与停用拆为独立正向用例。",
                    "excluded_non_testable_rule_ids": ["BR_003"],
                    "cases": [
                        {
                            "case_id": "TC_01",
                            "module_group": "切片管理",
                            "title": "启用知识文件-正常生效",
                            "case_type": "positive",
                            "priority": "P0",
                            "action_ids": ["ACT_01"],
                            "precondition": "存在已停用的知识文件",
                            "steps": ["进入列表页", "点击目标行「开始处理」"],
                            "expected_results": ["文件状态变为启用", "关联切片同步启用"],
                            "source_rule_ids": ["BR_001"],
                        },
                        {
                            "case_id": "TC_02",
                            "module_group": "切片管理",
                            "title": "停用知识文件-正常停用",
                            "case_type": "positive",
                            "priority": "P0",
                            "action_ids": ["ACT_01"],
                            "precondition": "存在已启用的知识文件",
                            "steps": ["进入列表页", "点击目标行「停止处理」"],
                            "expected_results": ["文件状态变为停用", "关联切片不再参与检索"],
                            "source_rule_ids": ["BR_002"],
                        },
                    ],
                }
            ),
            TurnResponse(
                parsed_dict={
                    "design_notes": "覆盖重切主流程与异常拦截。",
                    "excluded_non_testable_rule_ids": [],
                    "cases": [
                        {
                            "case_id": "TC_01",
                            "module_group": "切片管理",
                            "title": "重新切片-正常重建",
                            "case_type": "positive",
                            "priority": "P0",
                            "action_ids": ["ACT_02"],
                            "precondition": "存在已完成解析的文件",
                            "steps": ["点击「重新切片」"],
                            "expected_results": ["状态置为待处理"],
                            "source_rule_ids": ["BR_004"],
                        },
                        {
                            "case_id": "TC_02",
                            "module_group": "切片管理",
                            "title": "重新切片-处理中或文档不存在拦截",
                            "case_type": "negative",
                            "priority": "P1",
                            "action_ids": ["ACT_02"],
                            "precondition": "文件处于处理中或已删除",
                            "steps": ["点击「重新切片」"],
                            "expected_results": ["拦截并提示对应错误文案"],
                            "source_rule_ids": ["BR_005", "BR_006"],
                        },
                    ],
                }
            ),
        ]
    )

    bundle = project_ledger_with_llm(
        ledger, provider, max_rules_per_chunk=5, concurrent=False
    )
    assert bundle.report.passed is True
    assert bundle.report.metrics["srs_rule_accountability"] == 1.0
    assert bundle.report.metrics["srs_action_coverage"] == 1.0
    assert bundle.report.metrics["test_rule_accountability"] == 1.0
    assert bundle.report.metrics["test_action_coverage"] == 1.0
    assert all(not c["has_tools"] for c in provider.calls)
    assert [sc.scenario_id for sc in bundle.srs.scenarios] == ["SC_01", "SC_02"]
    assert [
        r.spec_id for sc in bundle.srs.scenarios for r in sc.rules
    ] == ["SPEC_001", "SPEC_002", "SPEC_003"]
    assert [c.case_id for c in bundle.tests.cases] == ["TC_001", "TC_002", "TC_003", "TC_004"]
    srs_sys_prompt = provider.calls[1]["messages"][0]["content"]
    assert "validation | permission_guard | state_transition | calculation | ui_interaction" in srs_sys_prompt
    assert "branch_type" not in srs_sys_prompt
    assert "BR_999" in provider.calls[2]["messages"][-1]["content"]
    # Clean edition (07_srs_view.md) has zero trace IDs / source paths / appendix
    assert "## 1. 页面概述与功能全景" in bundle.srs_markdown
    assert "## 2. 全局规则：权限、状态与共享口径" in bundle.srs_markdown
    assert "## 3. 核心业务场景与规则" in bundle.srs_markdown
    assert "### 3.1 知识文件启停切换" in bundle.srs_markdown
    assert "**主流程**：" in bundle.srs_markdown
    assert "SPEC_001" not in bundle.srs_markdown
    assert "BR_001" not in bundle.srs_markdown
    assert "src/Start.java" not in bundle.srs_markdown
    assert "<!-- trace -->" not in bundle.srs_markdown
    # Verified edition (07_srs_verified.md) preserves full collapsible trace & appendix
    assert "<!-- trace -->" in bundle.srs_verified_markdown
    assert "`src/Start.java:10-20`" in bundle.srs_verified_markdown
    assert "附录：接口与数据实体索引" in bundle.srs_verified_markdown
    # Self-contained JSON contract binds entry_id/page_title/anchors/api_index
    assert bundle.srs.entry_id == "kn_file"
    assert bundle.srs.page_title == "知识文件库"
    assert bundle.srs.scenarios[0].rules[0].anchors[0].file_path == "src/Start.java"
    assert bundle.tests.entry_id == "kn_file"
    assert "<details>" in bundle.tests_markdown
    assert "- **切片管理**：将启用与停用拆为独立正向用例。" in bundle.tests_markdown


def test_s4_error_surfaces_diagnostics_on_exhausted_truncation():
    """When all S4 retries fail (e.g. repeated truncation), ValueError must include diagnostic reasons."""
    ledger = PageRuleLedger(
        entry_id="kn_file",
        page_title="知识文件库",
        behaviors=[
            BehaviorUnit(
                action_id="ACT_01",
                module_group="列表",
                name="查询",
                trigger_type="auto_load",
                is_write_op=False,
                api_endpoints=["POST /kb/file/list"],
            )
        ],
    )
    provider = FakeProvider(
        [
            TurnResponse(content="{", truncated=True),
            TurnResponse(content="{", truncated=True),
        ]
    )
    with pytest.raises(ValueError, match="truncated"):
        project_ledger_with_llm(ledger, provider, max_retries=1, concurrent=False)
    assert provider.calls[1]["reasoning_effort"] == "none"
    assert provider.calls[1]["messages"][-2]["role"] == "assistant"
    assert provider.calls[1]["messages"][-1]["role"] == "user"


def test_batch_run_summary_and_resume_skip_detection(tmp_path: Path):
    """batch-run detects completed pages for --resume and aggregates run_summary.json metrics."""
    done_dir = tmp_path / "page_a"
    done_dir.mkdir()
    assert is_entry_completed(done_dir, use_s4_llm=True) is False

    (done_dir / "06_ledger_final.json").write_text("{}", encoding="utf-8")
    (done_dir / "07_srs_view.md").write_text("# SRS", encoding="utf-8")
    (done_dir / "08_tests_view.md").write_text("# Tests", encoding="utf-8")
    (done_dir / "05_gate_report_r1.json").write_text('{"passed": true}', encoding="utf-8")
    assert is_entry_completed(done_dir, use_s4_llm=False) is True
    assert is_entry_completed(done_dir, use_s4_llm=True) is False

    (done_dir / "09_s4_projection_report.json").write_text('{"passed": true}', encoding="utf-8")
    assert is_entry_completed(done_dir, use_s4_llm=True) is True

    summary = build_batch_run_summary(
        [
            {
                "entry_id": "p1",
                "page_title": "页面A",
                "status": "succeeded",
                "elapsed_ms": 120000,
                "endpoints": 8,
                "with_callsites": 8,
                "behaviors": 9,
                "rules": 70,
                "s3_r1_passed": True,
                "s3_final_passed": True,
                "s3_reflow_used": False,
                "s3_warnings": 1,
                "valid_anchor_ratio": 1.0,
                "s4_passed": True,
                "projected_srs_rules": 65,
                "projected_test_cases": 42,
                "srs_accountability": 1.0,
                "test_accountability": 1.0,
                "test_action_coverage": 1.0,
                "usage": {"calls": 50, "prompt_tokens": 400000, "completion_tokens": 50000, "total_tokens": 450000},
            },
            {
                "entry_id": "p2",
                "page_title": "页面B",
                "status": "skipped_resume",
                "elapsed_ms": 0,
                "endpoints": 5,
                "with_callsites": 5,
                "behaviors": 5,
                "rules": 30,
                "s3_r1_passed": False,
                "s3_final_passed": True,
                "s3_reflow_used": True,
                "s3_warnings": 0,
                "valid_anchor_ratio": 1.0,
                "s4_passed": True,
                "projected_srs_rules": 28,
                "projected_test_cases": 20,
                "srs_accountability": 1.0,
                "test_accountability": 0.95,
                "test_action_coverage": 1.0,
                "usage": {},
            },
        ],
        repo_root="/repo",
        framework="generic",
        model="workbuddy-dsf-4.1",
        total_elapsed_ms=125000,
    )
    assert summary["entries"]["total"] == 2
    assert summary["entries"]["succeeded"] == 1
    assert summary["entries"]["skipped_resume"] == 1
    assert summary["entries"]["s3_final_passed"] == 2
    assert summary["quality"]["total_rules"] == 100
    assert summary["quality"]["total_projected_test_cases"] == 62
    assert summary["usage"]["total_tokens"] == 450000
    assert [e["entry_id"] for e in summary["top_slow_entries"]] == ["p1"]


def test_write_endpoint_classifier_http_method_priority_and_word_boundaries():
    """HTTP method takes priority over path stems, and path stems use word boundaries (no prefix collisions)."""
    from case_builder.context.builder import ContextBuilder
    from poc_ledger import default_is_write_endpoint

    cases = [
        ("GET", "/api/user/address", False),
        ("GET", "/api/startPage", False),
        ("GET", "/api/edition", False),
        ("GET", "/api/loginInfo", False),
        ("GET", "/api/exportHistory", False),
        ("PUT", "/api/user/info", True),
        ("DELETE", "/api/user/{id}", True),
        ("PATCH", "/api/user/status", True),
        ("POST", "/api/user/queryList", False),
        ("POST", "/api/user/userList", False),
        ("POST", "/api/user/getDetail", False),
        ("POST", "/api/user/downloadTemplate", False),
        ("POST", "/api/config/app.list", False),
        ("POST", "/api/user/queryList.do", False),
        ("POST", "/api/user/saveInfo", True),
        ("POST", "/api/user/address", True),
        ("POST", "/kb/file/regenerateSlice", True),
        ("ANY", "/api/user/address", False),
        ("ANY", "/api/user/edition", False),
        ("ANY", "/api/user/startPage", False),
        ("ANY", "/api/user/loginInfo", False),
        ("ANY", "/api/user/addUser", True),
        ("ANY", "/api/user/batchDelete", True),
        ("ANY", "/api/v1/user.delete", True),
    ]
    for method, path, expected in cases:
        assert default_is_write_endpoint(method, path) is expected, f"default_is_write_endpoint({method}, {path})"
        fake_slice = SimpleNamespace(route_method=method, route_path=path, route_name=f"{method} {path}")
        assert ContextBuilder.is_write_slice(fake_slice) is expected, f"ContextBuilder.is_write_slice({method}, {path})"


def test_ctx_scoping_across_s1b_batches_fe_be_merge_and_s2_endpoint_dedup(tmp_path: Path):
    """Local NEW_CTX_01 across multi-batch S1b, FE/BE merge, and S2 endpoint-dedup followers
    must never produce DANGLING_CTX_REF or silently overwrite sibling contexts."""
    (tmp_path / "src" / "views").mkdir(parents=True)
    (tmp_path / "src" / "views" / "Page.vue").write_text(
        "\n".join(f"// vue line {i}" for i in range(1, 21)), encoding="utf-8"
    )
    (tmp_path / "src" / "Svc.java").write_text(
        "\n".join(f"// java line {i}" for i in range(1, 21)), encoding="utf-8"
    )

    ep1 = EndpointEntry(method="POST", path="/api/item/save", is_write_op=True)
    ep2 = EndpointEntry(method="POST", path="/api/item/audit", is_write_op=True)
    fact_index = FactIndex(
        entry_id="item_page",
        page_title="条目页",
        frontend_files=[FrontendSourceRef(file_path="src/views/Page.vue", role="entry")],
        endpoints=[ep1, ep2],
    )
    b1 = BehaviorUnit(
        action_id="ACT_01", module_group="基础", name="保存条目", trigger_type="user_action", is_write_op=True,
        api_endpoints=["POST /api/item/save"],
    )
    b2 = BehaviorUnit(
        action_id="ACT_02", module_group="审批", name="审批条目", trigger_type="user_action", is_write_op=True,
        api_endpoints=["POST /api/item/audit"],
    )
    b3 = BehaviorUnit(
        action_id="ACT_03", module_group="基础", name="批量保存", trigger_type="user_action", is_write_op=True,
        api_endpoints=["POST /api/item/save"],
    )
    plan = BehaviorPlan(entry_id="item_page", page_title="条目页", behaviors=[b1, b2, b3])

    # 3 S1b batches (max_actions_per_batch=1): Batch 1 & Batch 2 BOTH emit NEW_CTX_01 with different meanings!
    provider = FakeProvider(
        [
            TurnResponse(
                parsed_dict={
                    "new_shared_contexts": [
                        {
                            "context_id": "NEW_CTX_01",
                            "name": "前端表单脏标记",
                            "kind": "state_var",
                            "summary": "标识表单是否已修改",
                        }
                    ],
                    "rules": [
                        {
                            "rule_id": "FE_R1",
                            "action_ids": ["ACT_01"],
                            "category": "ui_interaction",
                            "condition": "点击保存时表单未改动",
                            "constraint_or_logic": "提示无需保存",
                            "outcome": "阻止提交",
                            "is_negative_branch": True,
                            "shared_context_refs": ["NEW_CTX_01"],
                            "anchors": [{"file_path": "src/views/Page.vue", "start_line": 2, "end_line": 5, "tier": "frontend"}],
                        }
                    ],
                }
            ),
            TurnResponse(parsed_dict={"rules": [], "new_shared_contexts": []}),
            TurnResponse(
                parsed_dict={
                    "new_shared_contexts": [
                        {
                            "context_id": "NEW_CTX_01",
                            "name": "前端审批确认弹窗状态",
                            "kind": "state_var",
                            "summary": "控制审批意见输入框可见性",
                        }
                    ],
                    "rules": [
                        {
                            "rule_id": "FE_R2",
                            "action_ids": ["ACT_02"],
                            "category": "validation",
                            "condition": "驳回时审批意见为空",
                            "constraint_or_logic": "拦截确认",
                            "outcome": "提示请填写驳回原因",
                            "is_negative_branch": True,
                            "shared_context_refs": ["NEW_CTX_01"],
                            "anchors": [{"file_path": "src/views/Page.vue", "start_line": 8, "end_line": 12, "tier": "frontend"}],
                        }
                    ],
                }
            ),
        ]
    )

    _, fe_results, warns = extract_frontend_rules_with_shared_prefix(
        plan, fact_index, tmp_path, provider, max_actions_per_batch=1, concurrent=False
    )
    assert not warns

    # S2 on ACT_01 ALSO emits NEW_CTX_01 (backend meaning), and ACT_03 clones ACT_01 via endpoint dedup
    be_r1 = ActionEvidenceResult(
        action_id="ACT_01",
        new_shared_contexts=[
            SharedContextAtom(
                context_id="NEW_CTX_01",
                name="后端分布式写锁",
                kind="shared_guard",
                summary="同一条目禁止并发保存",
                anchors=[EvidenceAnchor(file_path="src/Svc.java", start_line=1, end_line=10, tier="backend_domain")],
            )
        ],
        rules=[
            RuleAtom(
                rule_id="BE_R1",
                action_ids=["ACT_01"],
                category="permission_guard",
                condition="条目写锁已被占用",
                constraint_or_logic="拒绝并发保存",
                outcome="返回处理中提示",
                is_negative_branch=True,
                shared_context_refs=["NEW_CTX_01"],
                anchors=[EvidenceAnchor(file_path="src/Svc.java", start_line=3, end_line=8, tier="backend_domain")],
            )
        ],
        trace=ActionPullTrace(
            action_id="ACT_01",
            api_endpoints=["POST /api/item/save"],
            observed_ranges={"src/Svc.java": [(1, 15)]},
        ),
    )
    be_r2 = ActionEvidenceResult(
        action_id="ACT_02",
        rules=[],
        trace=ActionPullTrace(
            action_id="ACT_02",
            api_endpoints=["POST /api/item/audit"],
            observed_ranges={"src/Svc.java": [(1, 15)]},
        ),
    )
    be_r3 = clone_reused_backend_result(be_r1, b3)

    merged = merge_frontend_and_backend_results(fe_results, [be_r1, be_r2, be_r3])
    ledger = assemble_ledger(plan, merged)
    report = validate_ledger(ledger, fact_index, tmp_path, enforce_observed=True)

    assert report.passed is True, f"Unexpected gate findings: {report.findings}"
    ctx_by_name = {c.name: c.context_id for c in ledger.shared_contexts}
    assert set(ctx_by_name.keys()) == {"前端表单脏标记", "前端审批确认弹窗状态", "后端分布式写锁"}

    rule_by_cond = {r.condition: r for r in ledger.rules}
    assert rule_by_cond["点击保存时表单未改动"].shared_context_refs == [ctx_by_name["前端表单脏标记"]]
    assert rule_by_cond["驳回时审批意见为空"].shared_context_refs == [ctx_by_name["前端审批确认弹窗状态"]]
    assert rule_by_cond["条目写锁已被占用"].shared_context_refs == [ctx_by_name["后端分布式写锁"]]
    assert rule_by_cond["条目写锁已被占用"].action_ids == ["ACT_01", "ACT_03"]


def test_s1a_merged_ui_labels_and_frontend_action_coverage_align_with_s3_g2(tmp_path: Path):
    """When S1a merges multiple buttons into one BehaviorUnit, S1a coverage retry asks for missing
    frontend_actions to be listed in covered_ui_labels, and S3 G2 recognizes covered_ui_labels cleanly."""
    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "src" / "Save.java").write_text("\n".join(f"// s {i}" for i in range(1, 15)), encoding="utf-8")

    ep = EndpointEntry(method="POST", path="/api/item/save", is_write_op=True)
    fact_index = FactIndex(
        entry_id="item_page",
        page_title="条目页",
        frontend_actions=[
            {"ui_label": "新增", "trigger_type": "user_action", "site": "Page.vue:5"},
            {"ui_label": "编辑", "trigger_type": "user_action", "site": "Page.vue:12"},
            {"ui_label": "重置", "trigger_type": "user_action", "site": "Page.vue:18"},
        ],
        endpoints=[ep],
    )
    provider = FakeProvider(
        [
            # Attempt 1: merged ui_label without covered_ui_labels -> triggers S1a coverage self-correction
            TurnResponse(
                parsed_dict={
                    "entry_id": "item_page",
                    "page_title": "条目页",
                    "shared_contexts": [],
                    "behaviors": [
                        {
                            "action_id": "ACT_01",
                            "module_group": "条目管理",
                            "name": "新增或编辑条目",
                            "trigger_type": "form_submit",
                            "ui_label": "新增/编辑",
                            "is_write_op": True,
                            "api_endpoints": ["POST /api/item/save"],
                        }
                    ],
                }
            ),
            # Attempt 2: lists all absorbed static labels in covered_ui_labels
            TurnResponse(
                parsed_dict={
                    "entry_id": "item_page",
                    "page_title": "条目页",
                    "shared_contexts": [],
                    "behaviors": [
                        {
                            "action_id": "ACT_01",
                            "module_group": "条目管理",
                            "name": "新增或编辑条目",
                            "trigger_type": "form_submit",
                            "ui_label": "新增/编辑",
                            "covered_ui_labels": ["新增", "编辑", "重置"],
                            "is_write_op": True,
                            "api_endpoints": ["POST /api/item/save"],
                        }
                    ],
                }
            ),
        ]
    )

    plan, diag = decompose_behaviors_with_diagnostics(fact_index, tmp_path, provider)
    assert diag.coverage_retries == 1
    assert len(provider.calls) == 2
    retry_msg = provider.calls[1]["messages"][-1]["content"]
    assert "新增" in retry_msg and "编辑" in retry_msg and "重置" in retry_msg
    assert plan.behaviors[0].covered_ui_labels == ["新增", "编辑", "重置"]

    be_res = ActionEvidenceResult(
        action_id="ACT_01",
        rules=[
            RuleAtom(
                rule_id="R1",
                action_ids=["ACT_01"],
                category="validation",
                condition="名称为空",
                constraint_or_logic="拦截保存",
                outcome="提示名称必填",
                is_negative_branch=True,
                anchors=[EvidenceAnchor(file_path="src/Save.java", start_line=1, end_line=5, tier="backend_domain")],
            )
        ],
        trace=ActionPullTrace(action_id="ACT_01", api_endpoints=["POST /api/item/save"], observed_ranges={"src/Save.java": [(1, 10)]}),
    )
    ledger = assemble_ledger(plan, [be_res])
    report = validate_ledger(ledger, fact_index, tmp_path, enforce_observed=True)
    assert report.passed is True
    assert not any(f.code == "UNCOVERED_FRONTEND_ACTION" for f in report.findings)

    # Removing "重置" from covered_ui_labels must still trigger G2 ERROR
    plan_missing = plan.model_copy(
        update={"behaviors": [plan.behaviors[0].model_copy(update={"covered_ui_labels": ["新增", "编辑"]})]}
    )
    rep_missing = validate_ledger(assemble_ledger(plan_missing, [be_res]), fact_index, tmp_path, enforce_observed=True)
    assert rep_missing.passed is False
    assert [f.target_id for f in rep_missing.findings if f.code == "UNCOVERED_FRONTEND_ACTION"] == ["重置"]


def test_s1b_kv_prefix_order_validation_retry_and_action_id_guard(tmp_path: Path):
    """S1b places static frontend source BEFORE dynamic target_items for KV Prefix Cache,
    and performs Pydantic schema + batch action_id self-correction instead of silent drops."""
    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "src" / "Page.vue").write_text(
        "<template><button>保存</button><button>导出</button></template>\n"
        "<script>export default { methods: { save() {}, exp() {} } };</script>\n",
        encoding="utf-8",
    )
    fact_index = FactIndex(
        entry_id="demo",
        page_title="演示页",
        frontend_files=[FrontendSourceRef(file_path="src/Page.vue", role="entry")],
    )
    b1 = BehaviorUnit(action_id="ACT_01", module_group="M", name="保存", trigger_type="user_action", is_write_op=True)
    b2 = BehaviorUnit(action_id="ACT_02", module_group="M", name="导出", trigger_type="user_action", is_write_op=False)
    plan = BehaviorPlan(entry_id="demo", page_title="演示页", behaviors=[b1, b2])
    bundle = build_frontend_prefix(fact_index, tmp_path)

    _, usr1 = build_frontend_extraction_prompts(plan, fact_index, [b1], bundle)
    _, usr2 = build_frontend_extraction_prompts(plan, fact_index, [b2], bundle)

    # Static prefix_text MUST precede per-batch target section and match byte-for-byte across batches
    marker = "## 本批重点提取的目标动作"
    assert usr1.index(bundle.prefix_text) < usr1.index(marker)
    assert usr2.index(bundle.prefix_text) < usr2.index(marker)
    assert usr1[: usr1.index(marker)] == usr2[: usr2.index(marker)]

    # S1b attempt 1: invalid category enum -> schema self-correction retry
    # S1b attempt 2: cross-batch/fabricated action_id ACT_99 -> semantic self-correction retry
    # S1b attempt 3: valid FrontendRuleBatchOutput
    provider = FakeProvider(
        [
            TurnResponse(
                parsed_dict={
                    "rules": [
                        {
                            "rule_id": "FE_R1",
                            "action_ids": ["ACT_01"],
                            "category": "INVALID_CAT",
                            "condition": "未填写名称",
                            "constraint_or_logic": "前端校验拦截",
                            "outcome": "提示必填",
                            "is_negative_branch": True,
                            "anchors": [{"file_path": "src/Page.vue", "start_line": 1, "end_line": 2, "tier": "frontend"}],
                        }
                    ]
                }
            ),
            TurnResponse(
                parsed_dict={
                    "rules": [
                        {
                            "rule_id": "FE_R1",
                            "action_ids": ["ACT_99"],
                            "category": "validation",
                            "condition": "未填写名称",
                            "constraint_or_logic": "前端校验拦截",
                            "outcome": "提示必填",
                            "is_negative_branch": True,
                            "anchors": [{"file_path": "src/Page.vue", "start_line": 1, "end_line": 2, "tier": "frontend"}],
                        }
                    ]
                }
            ),
            TurnResponse(
                parsed_dict={
                    "rules": [
                        {
                            "rule_id": "FE_R1",
                            "action_ids": ["ACT_01"],
                            "category": "validation",
                            "condition": "未填写名称",
                            "constraint_or_logic": "前端校验拦截",
                            "outcome": "提示必填",
                            "is_negative_branch": True,
                            "anchors": [{"file_path": "src/Page.vue", "start_line": 1, "end_line": 2, "tier": "frontend"}],
                        }
                    ]
                }
            ),
            TurnResponse(parsed_dict={"rules": []}),
        ]
    )

    _, fe_results, _ = extract_frontend_rules_with_shared_prefix(
        plan, fact_index, tmp_path, provider, max_actions_per_batch=1, concurrent=False, prefix_bundle=bundle
    )
    assert len(fe_results[0].rules) == 1
    assert fe_results[0].rules[0].category == "validation"
    assert fe_results[0].trace.total_llm_turns == 3
    assert fe_results[0].trace.format_retries == 1
    assert "INVALID_CAT" in provider.calls[1]["messages"][-1]["content"] or "category" in provider.calls[1]["messages"][-1]["content"]
    assert "ACT_99" in provider.calls[2]["messages"][-1]["content"]


def test_s3_reflow_routes_frontend_to_s1b_and_backend_to_s2_without_zombie_rules(tmp_path: Path):
    """Frontend errors (on both pure-UI and mixed actions) must reflow to S1b and overwrite fe_by_id
    so broken FE rules never resurrect in R2; backend reflow receives ONLY backend previous_rules."""
    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "src" / "Page.vue").write_text(
        "<template><button>保存</button><button>切换视图</button></template>\n"
        "<script>export default {};</script>\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "Svc.java").write_text(
        "public class Svc {\n    void save() {\n        // check\n    }\n}\n",
        encoding="utf-8",
    )

    ep = EndpointEntry(
        method="POST",
        path="/api/save",
        is_write_op=True,
        entry_symbol="save",
        entry_file="src/Svc.java",
        entry_start_line=2,
        entry_end_line=4,
    )
    fact_index = FactIndex(
        entry_id="demo",
        page_title="演示页",
        frontend_files=[FrontendSourceRef(file_path="src/Page.vue", role="entry")],
        endpoints=[ep],
    )
    b_mixed = BehaviorUnit(
        action_id="ACT_01", module_group="核心", name="保存", trigger_type="user_action", is_write_op=True,
        api_endpoints=["POST /api/save"],
    )
    b_pure_fe = BehaviorUnit(
        action_id="ACT_02", module_group="视图", name="纯前端写状态切换", trigger_type="user_action", is_write_op=True,
        api_endpoints=[],
    )
    plan = BehaviorPlan(entry_id="demo", page_title="演示页", behaviors=[b_mixed, b_pure_fe])

    # Guard: DemandDrivenActionRetriever must skip pure-frontend actions EVEN when reflow_findings is passed
    retriever = DemandDrivenActionRetriever(tmp_path)
    empty_provider = FakeProvider([])
    skipped = retriever.pull_action(
        b_pure_fe,
        {"POST /api/save": ep},
        [],
        empty_provider,
        reflow_findings=[SimpleNamespace(gate="G2", severity="ERROR", code="WRITE_ACTION_NO_RULE", target_id="ACT_02", message="missing")],
    )
    assert skipped.trace.stop_reason == "ui_only_no_backend_endpoint"
    assert len(empty_provider.calls) == 0

    # R1 state: ACT_01 has an out-of-bounds FE anchor (L999) + valid BE rule; ACT_02 (pure FE) has 0 rules
    fe_by_id = {
        "ACT_01": ActionEvidenceResult(
            action_id="ACT_01",
            rules=[
                RuleAtom(
                    rule_id="FE_BAD",
                    action_ids=["ACT_01"],
                    category="ui_interaction",
                    condition="点击保存",
                    constraint_or_logic="校验必填",
                    outcome="弹出提示",
                    is_negative_branch=True,
                    anchors=[EvidenceAnchor(file_path="src/Page.vue", start_line=999, end_line=1000, tier="frontend")],
                )
            ],
            trace=ActionPullTrace(action_id="ACT_01", api_endpoints=["POST /api/save"], observed_ranges={"src/Page.vue": [(1, 2)]}),
        ),
        "ACT_02": ActionEvidenceResult(
            action_id="ACT_02",
            rules=[],
            trace=ActionPullTrace(action_id="ACT_02", api_endpoints=[], observed_ranges={"src/Page.vue": [(1, 2)]}),
        ),
    }
    be_by_id = {
        "ACT_01": ActionEvidenceResult(
            action_id="ACT_01",
            rules=[
                RuleAtom(
                    rule_id="BE_OK",
                    action_ids=["ACT_01"],
                    category="validation",
                    condition="后端参数校验",
                    constraint_or_logic="校验非空",
                    outcome="保存成功",
                    is_negative_branch=False,
                    anchors=[EvidenceAnchor(file_path="src/Svc.java", start_line=2, end_line=4, tier="backend_entry")],
                )
            ],
            trace=ActionPullTrace(action_id="ACT_01", api_endpoints=["POST /api/save"], observed_ranges={"src/Svc.java": [(1, 5)]}),
        )
    }

    r1_ledger = assemble_ledger(plan, merge_frontend_and_backend_results(list(fe_by_id.values()), list(be_by_id.values())))
    r1_report = validate_ledger(r1_ledger, fact_index, tmp_path, enforce_observed=True)
    assert r1_report.passed is False
    assert r1_report.reflow_action_ids == ["ACT_01", "ACT_02"]

    reflow_provider = FakeProvider(
        [
            # S1b reflow for ACT_01 fixes L999 -> L1-2
            TurnResponse(
                parsed_dict={
                    "rules": [
                        {
                            "rule_id": "FE_FIXED",
                            "action_ids": ["ACT_01"],
                            "category": "ui_interaction",
                            "condition": "点击保存",
                            "constraint_or_logic": "校验必填",
                            "outcome": "弹出提示",
                            "is_negative_branch": True,
                            "anchors": [{"file_path": "src/Page.vue", "start_line": 1, "end_line": 2, "tier": "frontend"}],
                        }
                    ]
                }
            ),
            # S1b reflow for ACT_02 (pure-FE) supplies missing UI rule
            TurnResponse(
                parsed_dict={
                    "rules": [
                        {
                            "rule_id": "FE_UI_1",
                            "action_ids": ["ACT_02"],
                            "category": "ui_interaction",
                            "condition": "点击切换视图",
                            "constraint_or_logic": "切换前端本地视图状态",
                            "outcome": "更新当前展示视图",
                            "is_negative_branch": False,
                            "anchors": [{"file_path": "src/Page.vue", "start_line": 1, "end_line": 1, "tier": "frontend"}],
                        }
                    ]
                }
            ),
        ]
    )

    fe_dir = tmp_path / "03_fe_traces"
    traces_dir = tmp_path / "03_action_traces"
    r2_ledger, r2_report = execute_s3_reflow(
        plan=plan,
        fact_index=fact_index,
        ledger=r1_ledger,
        r1_report=r1_report,
        fe_by_id=fe_by_id,
        be_by_id=be_by_id,
        repo_root=tmp_path,
        client_dir=None,
        retriever=retriever,
        provider=reflow_provider,
        fe_dir=fe_dir,
        traces_dir=traces_dir,
    )

    assert r2_report.passed is True, f"R2 failed: {r2_report.findings}"
    assert len(reflow_provider.calls) == 2
    assert all(not c["has_tools"] and c["schema"] == "FrontendRuleBatchOutput" for c in reflow_provider.calls)
    assert all(a.start_line != 999 for r in r2_ledger.rules for a in r.anchors)
    assert (fe_dir / "ACT_01.json").is_file() and (fe_dir / "ACT_02.json").is_file()


def test_s2_draft_schema_mode_fallback_and_no_private_case_builder_monkey_patches(tmp_path: Path):
    """S2 DRAFT degrades gracefully when a gateway rejects response_schema, and poc_ledger uses public
    case_builder APIs without accessing SourceLedger._lock/_observed_ranges or private ContextBuilder hooks."""
    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "src" / "Entry.java").write_text("public class Entry {\n  void go() {}\n}\n", encoding="utf-8")

    class SchemaRejectOnceProvider(IModelProvider):
        def __init__(self) -> None:
            self.calls: List[Dict[str, Any]] = []

        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            self.calls.append({"has_tools": bool(tools), "schema": response_schema.__name__ if response_schema else None})
            if tools:
                return TurnResponse(content="探索结束，准备输出")
            if response_schema is not None:
                raise RuntimeError("HTTP 400: response_format json_schema unsupported")
            return TurnResponse(
                parsed_dict={
                    "rules": [
                        {
                            "rule_id": "R1",
                            "action_ids": ["ACT_01"],
                            "category": "state_transition",
                            "condition": "调用入口",
                            "constraint_or_logic": "执行动作",
                            "outcome": "返回成功",
                            "is_negative_branch": False,
                            "anchors": [{"file_path": "src/Entry.java", "start_line": 1, "end_line": 3, "tier": "backend_entry"}],
                        }
                    ]
                }
            )

    ep = EndpointEntry(method="POST", path="/api/go", is_write_op=True, entry_symbol="go", entry_file="src/Entry.java", entry_start_line=1, entry_end_line=3)
    beh = BehaviorUnit(action_id="ACT_01", module_group="M", name="执行", trigger_type="user_action", is_write_op=True, api_endpoints=["POST /api/go"])
    prov = SchemaRejectOnceProvider()
    res = DemandDrivenActionRetriever(tmp_path).pull_action(beh, {"POST /api/go": ep}, [], prov)
    assert len(res.rules) == 1
    assert any("schema_mode_fallback" in e for e in res.trace.draft_errors)
    assert [c["schema"] for c in prov.calls] == [None, "ActionExtractionOutput", None]

    # Mechanical architecture guards: no private SourceLedger/ContextBuilder access or project hardcoding in poc_ledger
    poc_root = Path(__file__).resolve().parents[1]
    retriever_src = (poc_root / "retriever.py").read_text(encoding="utf-8")
    bridge_src = (poc_root / "bridge.py").read_text(encoding="utf-8")
    assert "ledger._lock" not in retriever_src
    assert "ledger._observed_ranges" not in retriever_src
    assert "read_spec.handler =" not in retriever_src
    assert "cg_spec.handler =" not in retriever_src
    assert "_is_write_slice" not in bridge_src
    assert "_find_frontend_callsites" not in bridge_src

    forbidden_tokens = (
        "Qoder-dsf",
        "RuoYi",
        "dict_code",
        "row_action",
        "tree_event",
        "filter_query",
        "other_ui",
        "ColumnConfig",
        "JavaFX",
        "TableViewUtil",
        "el-table",
        "ItemController",
        "ItemTableCell",
        "qh-wz-yjbid",
    )
    for py_file in sorted(poc_root.glob("*.py")):
        src = py_file.read_text(encoding="utf-8")
        for tok in forbidden_tokens:
            assert tok not in src, f"Non-generic / obsolete token {tok!r} found in {py_file.name}"

    # Provider builder must require explicit base_url & model (no hardcoded private defaults)
    from poc_ledger.run_poc import _build_provider

    with pytest.MonkeyPatch.context() as mp:
        for k in ("CODEGRAPH_LLM_BASE_URL", "OPENAI_BASE_URL", "CODEGRAPH_LLM_MODEL", "OPENAI_MODEL"):
            mp.delenv(k, raising=False)
        with pytest.raises(ValueError, match="Base URL"):
            _build_provider(SimpleNamespace(base_url=None, model=None, api_key=None))
        with pytest.raises(ValueError, match="模型名"):
            _build_provider(SimpleNamespace(base_url="https://example.invalid/v1", model=None, api_key=None))


def test_s4_missing_rule_accountability_retry_gate_and_single_behavior_chunk_split():
    """S4 splits single oversized behaviors cleanly, triggers provenance retry on omitted BR_xxx,
    and marks passed=False when rules remain unaccounted."""
    beh = BehaviorUnit(action_id="ACT_01", module_group="重模块", name="大表单保存", trigger_type="form_submit", is_write_op=True)
    many_rules = [
        RuleAtom(
            rule_id=f"BR_{i:03d}",
            action_ids=["ACT_01"],
            category="validation",
            condition=f"条件 {i}",
            constraint_or_logic=f"约束 {i}",
            outcome=f"提示 {i}",
            is_negative_branch=True,
            anchors=[EvidenceAnchor(file_path="src/Big.java", start_line=i, end_line=i)],
        )
        for i in range(1, 13)
    ]
    big_ledger = PageRuleLedger(entry_id="big", page_title="大页", behaviors=[beh], rules=many_rules)
    chunks = plan_s4_module_chunks(big_ledger, max_rules_per_chunk=5)
    assert [len(c.rules) for c in chunks] == [5, 5, 2]
    assert [r.rule_id for c in chunks for r in c.rules] == [r.rule_id for r in many_rules]

    # Omitted rule triggers retry; exhausting retries with omitted rule fails report.passed
    small_ledger = PageRuleLedger(entry_id="sm", page_title="小页", behaviors=[beh], rules=many_rules[:2])
    provider = FakeProvider(
        [
            # Header
            TurnResponse(parsed_dict={"page_summary": "小页概述", "shared_contexts": [], "common_error_handling": ""}),
            # SRS attempt 1 omits BR_002 -> triggers provenance retry
            TurnResponse(
                parsed_dict={
                    "folded_boilerplate_rule_ids": [],
                    "scenarios": [
                        {
                            "scenario_id": "SC_01",
                            "module_group": "重模块",
                            "title": "大表单保存",
                            "action_ids": ["ACT_01"],
                            "trigger_and_precondition": "点击保存",
                            "main_flow": ["1. 提交表单"],
                            "rules": [
                                {
                                    "spec_id": "SPEC_01", "title": "规则1", "category": "validation",
                                    "is_negative_branch": True, "action_ids": ["ACT_01"], "description": "仅覆盖1",
                                    "source_rule_ids": ["BR_001"],
                                }
                            ],
                        }
                    ],
                }
            ),
            # SRS attempt 2 still omits BR_002 -> exhausted, returns partial model, gate MUST fail
            TurnResponse(
                parsed_dict={
                    "folded_boilerplate_rule_ids": [],
                    "scenarios": [
                        {
                            "scenario_id": "SC_01",
                            "module_group": "重模块",
                            "title": "大表单保存",
                            "action_ids": ["ACT_01"],
                            "trigger_and_precondition": "点击保存",
                            "main_flow": ["1. 提交表单"],
                            "rules": [
                                {
                                    "spec_id": "SPEC_01", "title": "规则1", "category": "validation",
                                    "is_negative_branch": True, "action_ids": ["ACT_01"], "description": "仅覆盖1",
                                    "source_rule_ids": ["BR_001"],
                                }
                            ],
                        }
                    ],
                }
            ),
            # Tests covers both BR_001 and BR_002
            TurnResponse(
                parsed_dict={
                    "design_notes": "全覆盖",
                    "excluded_non_testable_rule_ids": [],
                    "cases": [
                        {
                            "case_id": "TC_01", "module_group": "重模块", "title": "用例1",
                            "case_type": "negative", "priority": "P1", "action_ids": ["ACT_01"],
                            "precondition": "前置", "steps": ["步骤"], "expected_results": ["结果"],
                            "source_rule_ids": ["BR_001", "BR_002"],
                        }
                    ],
                }
            ),
        ]
    )
    bundle = project_ledger_with_llm(small_ledger, provider, max_retries=1, concurrent=False)
    assert bundle.report.passed is False
    assert bundle.report.uncovered_srs_rule_ids == ["BR_002"]
    assert "BR_002" in provider.calls[2]["messages"][-1]["content"]


def test_dual_root_sibling_paths_and_traversal_guard(tmp_path: Path):
    """_resolve_frontend_file blocks ../ traversal; S3 gate aligns sibling client_root prefixed paths."""
    server_root = tmp_path / "server"
    web_root = tmp_path / "web"
    (server_root / "src").mkdir(parents=True)
    (web_root / "src").mkdir(parents=True)
    secret = tmp_path / "outside.txt"
    secret.write_text("secret\n", encoding="utf-8")
    (web_root / "src" / "View.vue").write_text("\n".join(f"// l{i}" for i in range(1, 10)), encoding="utf-8")

    # Path traversal outside roots MUST be blocked
    assert _resolve_frontend_file("../outside.txt", server_root, web_root) is None
    # Sibling client_root prefix (web/src/View.vue) MUST resolve cleanly in both S1 and S3 gate
    assert _resolve_frontend_file("web/src/View.vue", server_root, web_root) == (web_root / "src" / "View.vue").resolve()

    fact_index = FactIndex(entry_id="v", page_title="视图")
    beh = BehaviorUnit(action_id="ACT_01", module_group="M", name="操作", trigger_type="user_action", is_write_op=True)
    ledger = PageRuleLedger(
        entry_id="v",
        page_title="视图",
        behaviors=[beh],
        rules=[
            RuleAtom(
                rule_id="BR_001",
                action_ids=["ACT_01"],
                category="ui_interaction",
                condition="点击操作",
                constraint_or_logic="触发视图更新",
                outcome="展示结果",
                is_negative_branch=False,
                anchors=[EvidenceAnchor(file_path="web/src/View.vue", start_line=1, end_line=4, tier="frontend")],
            )
        ],
        observed_ranges={"src/View.vue": [(1, 8)]},
        observed_ranges_by_action={"ACT_01": {"src/View.vue": [(1, 8)]}},
    )
    report = validate_ledger(ledger, fact_index, server_root, client_root=web_root, enforce_observed=True)
    assert report.passed is True, f"Sibling dual-root failed: {report.findings}"


def test_s4_scenario_srs_renders_ui_surfaces_appendix_injects_glossary_and_groups_chunks():
    """S4 deterministically renders Section 2 (ui_surfaces) & Section 4 (API/table appendix with optional
    fact_index), injects read-only ui_glossary into both SRS & Test prompts, stably groups read/init/nav
    behaviors before writes on oversized modules, and enforces scenario action coverage."""
    behaviors = [
        BehaviorUnit(
            action_id="ACT_01",
            module_group="单据明细",
            name="加载明细视图",
            trigger_type="ui_event",
            ui_label="进入",
            is_write_op=False,
            inputs=["recordId"],
            outputs=["明细头部信息"],
            api_endpoints=["POST /api/doc/detail"],
            affected_tables=["t_doc_main"],
        ),
        BehaviorUnit(
            action_id="ACT_02",
            module_group="单据明细",
            name="提交审核操作",
            trigger_type="user_action",
            ui_label="提交审核",
            is_write_op=True,
            inputs=["recordIds"],
            outputs=["审核结果提示"],
            api_endpoints=["POST /api/doc/submit"],
            affected_tables=["t_doc_main", "t_doc_log"],
        ),
        BehaviorUnit(
            action_id="ACT_03",
            module_group="单据明细",
            name="返回上级列表",
            trigger_type="ui_event",
            ui_label="返回",
            is_write_op=False,
        ),
    ]
    rules = [
        RuleAtom(
            rule_id=f"BR_{i:03d}",
            action_ids=["ACT_01"],
            category="calculation",
            condition=f"加载条件{i}",
            constraint_or_logic=f"逻辑{i}",
            outcome=f"输出{i}",
            is_negative_branch=False,
            anchors=[EvidenceAnchor(file_path="src/DocSvc.java", start_line=i, end_line=i + 1)],
        )
        for i in range(1, 5)
    ] + [
        RuleAtom(
            rule_id=f"BR_{i:03d}",
            action_ids=["ACT_02"],
            category="validation",
            condition=f"提交校验{i}",
            constraint_or_logic=f"拦截{i}",
            outcome=f"提示{i}",
            is_negative_branch=True,
            anchors=[EvidenceAnchor(file_path="src/DocSvc.java", start_line=20 + i, end_line=21 + i)],
        )
        for i in range(5, 8)
    ] + [
        RuleAtom(
            rule_id="BR_008",
            action_ids=["ACT_03"],
            category="ui_interaction",
            condition="点击返回按钮",
            constraint_or_logic="切回上级列表视图",
            outcome="返回上级页面",
            is_negative_branch=False,
            anchors=[EvidenceAnchor(file_path="src/DocView.xml", start_line=10, end_line=12, tier="frontend")],
        )
    ]
    ui_surfaces = [
        UiSurfaceAtom(
            surface_id="UI_01",
            module_group="单据明细",
            kind="table",
            name="明细清单表格",
            action_ids=["ACT_01"],
            items=[
                UiItemAtom(label="单据编号", field_key="docNo", widget_type="文本列", note="宽120只读"),
                UiItemAtom(label="所属大区", field_key="regionName", widget_type="文本列", note="只读"),
            ],
            anchors=[EvidenceAnchor(file_path="src/DocCols.xml", start_line=1, end_line=10, tier="frontend")],
        ),
        UiSurfaceAtom(
            surface_id="UI_02",
            module_group="单据明细",
            kind="toolbar",
            name="明细顶部按钮栏",
            action_ids=["ACT_02", "ACT_03"],
            items=[
                UiItemAtom(label="提交审核", widget_type="主按钮"),
                UiItemAtom(
                    label="返回",
                    widget_type="按钮",
                    anchors=[EvidenceAnchor(file_path="src/DocView.xml", start_line=10, end_line=12, tier="frontend")],
                ),
            ],
            anchors=[EvidenceAnchor(file_path="src/DocView.xml", start_line=5, end_line=15, tier="frontend")],
        ),
    ]
    ledger = PageRuleLedger(
        entry_id="doc_page",
        page_title="单据管理",
        behaviors=behaviors,
        rules=rules,
        ui_surfaces=ui_surfaces,
    )
    fact_index = FactIndex(
        entry_id="doc_page",
        page_title="单据管理",
        endpoints=[
            EndpointEntry(
                method="POST",
                path="/api/doc/detail",
                is_write_op=False,
                entry_symbol="getDetail",
                entry_file="src/DocCtrl.java",
                entry_start_line=12,
                entry_end_line=25,
                frontend_call_sites=["`src/DocVm.ts:40` (`loadDetail`)"],
            ),
            EndpointEntry(
                method="POST",
                path="/api/doc/submit",
                is_write_op=True,
                entry_symbol="submitDoc",
                entry_file="src/DocCtrl.java",
                entry_start_line=30,
                entry_end_line=50,
            ),
        ],
    )

    # Oversized multi-behavior group (8 rules > cap=5) stably groups ACT_01 (ui_event, 4r) + ACT_03 (ui_event, 1r) = 5
    # ahead of ACT_02 (write user_action, 3r) -> 2 cohesive chunks instead of 3!
    chunks = plan_s4_module_chunks(ledger, max_rules_per_chunk=5)
    assert len(chunks) == 2
    assert [b.action_id for b in chunks[0].behaviors] == ["ACT_01", "ACT_03"]
    assert [b.action_id for b in chunks[1].behaviors] == ["ACT_02"]

    glossary = build_ui_glossary(ledger, chunks[0])
    assert len(glossary) == 2
    assert any("所属大区（文本列 / regionName）" in it for g in glossary for it in g["items"])

    provider = FakeProvider(
        [
            # Header
            TurnResponse(parsed_dict={"page_summary": "单据明细查看与审核提交。", "shared_contexts": [], "common_error_handling": "统一异常提示。"}),
            # Chunk 1 SRS attempt 1 omits ACT_03 -> triggers action-coverage retry
            TurnResponse(
                parsed_dict={
                    "folded_boilerplate_rule_ids": [],
                    "scenarios": [
                        {
                            "scenario_id": "SC_01",
                            "module_group": "单据明细",
                            "title": "查看单据明细",
                            "action_ids": ["ACT_01"],
                            "trigger_and_precondition": "点击「进入」打开明细视图",
                            "main_flow": ["1. 打开单据明细", "2. 展示单据编号与所属大区"],
                            "rules": [
                                {
                                    "spec_id": "SPEC_01", "title": "加载口径", "category": "calculation",
                                    "is_negative_branch": False, "action_ids": ["ACT_01"], "description": "按单据编号加载明细",
                                    "source_rule_ids": ["BR_001", "BR_002", "BR_003", "BR_004", "BR_008"],
                                }
                            ],
                        }
                    ],
                }
            ),
            # Chunk 1 SRS attempt 2 groups ACT_01 + ACT_03 together; also accidentally duplicates BR_001 in folded -> stripped cleanly
            TurnResponse(
                parsed_dict={
                    "folded_boilerplate_rule_ids": ["BR_001"],
                    "scenarios": [
                        {
                            "scenario_id": "SC_01",
                            "module_group": "单据明细",
                            "title": "查看单据明细与返回导航",
                            "action_ids": ["ACT_01", "ACT_03"],
                            "trigger_and_precondition": "点击「进入」查看明细，点击「返回」回到上级列表",
                            "main_flow": ["1. 进入单据明细并加载所属大区等字段", "2. 点击「返回」切回上级列表"],
                            "rules": [
                                {
                                    "spec_id": "SPEC_01", "title": "明细加载与返回导航", "category": "calculation",
                                    "is_negative_branch": False, "action_ids": ["ACT_01", "ACT_03"],
                                    "description": "展示单据编号与所属大区，支持返回上级页面",
                                    "source_rule_ids": ["BR_001", "BR_002", "BR_003", "BR_004", "BR_008"],
                                }
                            ],
                        }
                    ],
                }
            ),
            # Chunk 2 SRS (ACT_02)
            TurnResponse(
                parsed_dict={
                    "folded_boilerplate_rule_ids": [],
                    "scenarios": [
                        {
                            "scenario_id": "SC_01",
                            "module_group": "单据明细",
                            "title": "提交单据审核",
                            "action_ids": ["ACT_02"],
                            "trigger_and_precondition": "勾选单据后点击「提交审核」",
                            "main_flow": ["1. 点击「提交审核」", "2. 系统校验并写入审核日志"],
                            "rules": [
                                {
                                    "spec_id": "SPEC_01", "title": "审核前校验", "category": "validation",
                                    "is_negative_branch": True, "action_ids": ["ACT_02"], "description": "不满足审核条件时拦截并提示",
                                    "source_rule_ids": ["BR_005", "BR_006", "BR_007"],
                                }
                            ],
                        }
                    ],
                }
            ),
            # Chunk 1 Tests
            TurnResponse(
                parsed_dict={
                    "design_notes": "覆盖明细查看与返回。",
                    "excluded_non_testable_rule_ids": [],
                    "cases": [
                        {
                            "case_id": "TC_01", "module_group": "单据明细", "title": "查看单据明细并验证列展示",
                            "case_type": "positive", "priority": "P0", "action_ids": ["ACT_01", "ACT_03"],
                            "precondition": "存在有效单据", "steps": ["点击「进入」", "核对「单据编号」「所属大区」", "点击「返回」"],
                            "expected_results": ["正常展示明细并成功返回上级列表"],
                            "source_rule_ids": ["BR_001", "BR_002", "BR_003", "BR_004", "BR_008"],
                        }
                    ],
                }
            ),
            # Chunk 2 Tests
            TurnResponse(
                parsed_dict={
                    "design_notes": "覆盖提交审核拦截。",
                    "excluded_non_testable_rule_ids": [],
                    "cases": [
                        {
                            "case_id": "TC_01", "module_group": "单据明细", "title": "提交审核异常拦截",
                            "case_type": "negative", "priority": "P1", "action_ids": ["ACT_02"],
                            "precondition": "存在不合规单据", "steps": ["点击「提交审核」"],
                            "expected_results": ["拦截并弹出错误提示"],
                            "source_rule_ids": ["BR_005", "BR_006", "BR_007"],
                        }
                    ],
                }
            ),
        ]
    )

    bundle = project_ledger_with_llm(
        ledger, provider, max_rules_per_chunk=5, concurrent=False, fact_index=fact_index
    )
    assert bundle.report.passed is True
    assert bundle.report.metrics["srs_action_coverage"] == 1.0
    assert bundle.report.metrics["projected_srs_scenario_count"] == 2.0
    assert bundle.srs.folded_boilerplate_rule_ids == []  # duplicate BR_001 stripped cleanly
    assert "ACT_03" in provider.calls[2]["messages"][-1]["content"]  # action-coverage retry worked

    # Verify read-only ui_glossary was injected into BOTH SRS and Test chunk user prompts
    assert '"ui_glossary"' in provider.calls[1]["messages"][1]["content"]
    assert '"ui_glossary"' in provider.calls[4]["messages"][1]["content"]
    assert "所属大区" in provider.calls[4]["messages"][1]["content"]

    # Verify self-contained SRS JSON contract & dual-edition rendering (clean vs verified)
    assert bundle.srs.schema_version == "1.0"
    assert bundle.srs.entry_id == "doc_page"
    assert bundle.srs.page_title == "单据管理"
    assert len(bundle.srs.ui_surfaces) == 2
    assert bundle.srs.scenarios[0].api_endpoints == ["POST /api/doc/detail"]
    assert bundle.srs.scenarios[1].affected_tables == ["t_doc_main", "t_doc_log"]
    assert any(a.file_path == "src/DocSvc.java" for a in bundle.srs.scenarios[0].rules[0].anchors)
    assert any(e.backend_entry == "src/DocCtrl.java:12-25 (getDetail)" for e in bundle.srs.api_index)
    assert any(t.table_name == "t_doc_main" and t.access_mode == "read_write" for t in bundle.srs.table_index)

    # Clean edition (07_srs_view.md) strips all trace markers, source paths, SPEC/BR/ACT IDs & appendix
    clean_md = bundle.srs_markdown
    assert "## 1. 页面概述与功能全景" in clean_md
    assert "功能场景一览表" in clean_md
    assert "## 2. 全局规则：权限、状态与共享口径" in clean_md
    assert "## 3. 页面界面与数据要素" in clean_md
    assert "## 4. 核心业务场景与规则" in clean_md
    assert "明细清单表格" in clean_md and "所属大区" in clean_md
    assert "校验与异常拦截" in clean_md
    assert "<!-- trace -->" not in clean_md
    assert "SPEC_001" not in clean_md
    assert "BR_001" not in clean_md
    assert "ACT_01" not in clean_md
    assert "src/DocCols.xml" not in clean_md
    assert "src/DocCtrl.java" not in clean_md
    assert "附录：接口与数据实体索引" not in clean_md

    # Verified edition (07_srs_verified.md) keeps block-level <!-- trace --> collapsible evidence & appendix
    ver_md = bundle.srs_verified_markdown
    assert "<!-- trace -->" in ver_md and "<!-- /trace -->" in ver_md
    assert "`src/DocCols.xml:1-10`" in ver_md
    assert "`src/DocView.xml:10-12`" in ver_md
    assert "`src/DocCtrl.java:12-25 (getDetail)`" in ver_md
    assert "`src/DocVm.ts:40` (`loadDetail`)" in ver_md
    assert "| `t_doc_main` | 读写 |" in ver_md

    # Strict self-containment & strip equivalence: renderer takes ONLY ProjectedSrsDocument!
    from poc_ledger import (
        SRS_RENDER_STRATEGIES,
        export_contract_schemas,
        render_projected_srs_markdown,
        strip_srs_trace_markers,
    )

    assert set(SRS_RENDER_STRATEGIES.keys()) == {"clean", "verified"}
    assert render_projected_srs_markdown(bundle.srs, strategy="verified") == ver_md
    assert render_projected_srs_markdown(bundle.srs, strategy="clean") == clean_md
    assert strip_srs_trace_markers(ver_md) == clean_md

    # Graceful degradation when fact_index=None (api_index/table_index still populated purely from ledger)
    srs_no_fact = bundle.srs.model_copy(
        update={
            "api_index": [
                e.model_copy(update={"backend_entry": "", "frontend_call_sites": []})
                for e in bundle.srs.api_index
            ]
        }
    )
    ver_no_fact = render_projected_srs_markdown(srs_no_fact, strategy="verified")
    assert "附录：接口与数据实体索引" in ver_no_fact
    assert "后端入口坐标" not in ver_no_fact
    assert "`POST /api/doc/submit`" in ver_no_fact
    assert "| `t_doc_log` | 写 |" in ver_no_fact


def test_s4_self_contained_as_is_contract_schemas_open_issues_and_colocation(tmp_path: Path):
    """Verify As-Is header elements (layout/permissions/states), logic_only auto open_issue,
    write-modal auto_load co-location in chunking, entry_id fact_index guard, JSON Schema export,
    and S4 default reasoning_effort='none' with env override."""
    from poc_ledger import (
        export_contract_schemas,
        render_projected_srs_markdown,
    )
    from poc_ledger.projector import build_ui_glossary
    from poc_ledger.run_poc import load_matching_fact_index

    # 1. Verify write-modal auto_load helper co-locates next to its host write action via shared UiSurfaceAtom
    beh_query = BehaviorUnit(
        action_id="ACT_01", module_group="文件", name="查询列表", trigger_type="query_filter", is_write_op=False
    )
    beh_move = BehaviorUnit(
        action_id="ACT_02", module_group="文件", name="移动文件", trigger_type="user_action", is_write_op=True
    )
    beh_sort_hidden = BehaviorUnit(
        action_id="ACT_03", module_group="文件", name="排序置顶", trigger_type="logic_only", ui_label=None, is_write_op=True
    )
    beh_move_tree = BehaviorUnit(
        action_id="ACT_04", module_group="文件", name="加载移动目标目录树", trigger_type="auto_load", is_write_op=False
    )
    rules = [
        RuleAtom(
            rule_id=f"BR_{i:03d}",
            action_ids=[aid],
            category="state_transition" if i == 1 else "validation",
            condition=f"条件{i}",
            constraint_or_logic=f"逻辑{i}",
            outcome=f"结果{i}",
            is_negative_branch=(i > 2),
            anchors=[EvidenceAnchor(file_path="src/Svc.java", start_line=i, end_line=i)],
        )
        for i, aid in enumerate(
            ["ACT_01", "ACT_01", "ACT_01", "ACT_01", "ACT_02", "ACT_02", "ACT_03", "ACT_03", "ACT_04", "ACT_04"],
            start=1,
        )
    ]
    ui_move_modal = UiSurfaceAtom(
        surface_id="UI_01",
        module_group="文件",
        kind="tree",
        name="移动到目录弹窗",
        action_ids=["ACT_02", "ACT_04"],
        items=[UiItemAtom(label="目标目录", widget_type="树选择")],
        anchors=[EvidenceAnchor(file_path="src/View.vue", start_line=1, end_line=10, tier="frontend")],
    )
    ui_table = UiSurfaceAtom(
        surface_id="UI_02",
        module_group="文件",
        kind="table",
        name="文件列表表格",
        action_ids=["ACT_01"],
        items=[UiItemAtom(label="文件名", widget_type="文本列")],
        anchors=[EvidenceAnchor(file_path="src/View.vue", start_line=11, end_line=20, tier="frontend")],
    )
    ui_move_toolbar = UiSurfaceAtom(
        surface_id="UI_03",
        module_group="文件",
        kind="toolbar",
        name="移动操作工具栏",
        action_ids=["ACT_02"],
        items=[UiItemAtom(label="移动到", widget_type="按钮")],
        anchors=[EvidenceAnchor(file_path="src/View.vue", start_line=21, end_line=25, tier="frontend")],
    )
    ledger = PageRuleLedger(
        entry_id="file_mgr",
        page_title="文件管理",
        shared_contexts=[
            SharedContextAtom(context_id="CTX_01", name="文件权限", kind="permission", summary="管理员全量")
        ],
        behaviors=[beh_query, beh_move, beh_sort_hidden, beh_move_tree],
        rules=rules,
        ui_surfaces=[ui_move_modal, ui_table, ui_move_toolbar],
    )
    # Cap=5: Chunk 1 = ACT_01 (4r); Chunk 2 = ACT_02 (2r) + ACT_04 (2r, co-located!) = 4r; Chunk 3 = ACT_03 (2r)
    chunks = plan_s4_module_chunks(ledger, max_rules_per_chunk=5)
    assert [b.action_id for b in chunks[0].behaviors] == ["ACT_01"]
    assert [b.action_id for b in chunks[1].behaviors] == ["ACT_02", "ACT_04"]
    assert [b.action_id for b in chunks[2].behaviors] == ["ACT_03"]
    # Multi-chunk UI glossary scoping: chunk 0 (ACT_01) must NOT see chunk 1's interactive toolbar UI_03,
    # while shared display containers (table/tree) stay available across sibling chunks.
    g0_ids = {item["surface_id"] for item in build_ui_glossary(ledger, chunks[0])}
    g1_ids = {item["surface_id"] for item in build_ui_glossary(ledger, chunks[1])}
    assert "UI_02" in g0_ids and "UI_03" not in g0_ids
    assert {"UI_01", "UI_02", "UI_03"} <= g1_ids

    # 2. Verify assemble_ledger strips logic_only actions from ui_surfaces, S4 derives entry_mode & unmounted_ui
    # deterministically, permission_guard cannot be folded, excluded_non_testable deduplicates covered rules,
    # and default reasoning_effort='none'.
    from poc_ledger.schema import ActionPullTrace, UiSurfacePullResult
    from poc_ledger.retriever import assemble_ledger

    ui_with_stray_logic_only = ui_move_modal.model_copy(update={"action_ids": ["ACT_02", "ACT_03"]})
    assembled_small = assemble_ledger(
        BehaviorPlan(
            entry_id="file_mgr",
            page_title="文件管理",
            shared_contexts=ledger.shared_contexts,
            behaviors=[beh_sort_hidden],
        ),
        [],
        ui_result=UiSurfacePullResult(
            entry_id="file_mgr",
            ui_surfaces=[ui_with_stray_logic_only],
            trace=ActionPullTrace(action_id="UI_SURFACES"),
        ),
    )
    assert "ACT_03" not in assembled_small.ui_surfaces[0].action_ids

    perm_rule = rules[6].model_copy(update={"category": "permission_guard"})
    small_ledger = assembled_small.model_copy(update={"rules": [perm_rule, rules[7]]})
    provider = FakeProvider(
        [
            TurnResponse(
                parsed_dict={
                    "page_summary": "管理文件目录与排序。",
                    "page_layout_and_navigation": "主视图为文件列表，操作弹出目录选择弹窗。",
                    "role_permissions": [
                        {
                            "role_or_permission": "管理员",
                            "data_scope": "全量文件",
                            "allowed_actions": ["排序置顶"],
                            "guard_summary": "非管理员禁止操作",
                            "source_ctx_ids": ["CTX_01"],
                            "source_rule_ids": ["BR_007"],
                        }
                    ],
                    "state_lifecycles": [
                        {
                            "subject": "文件排序态",
                            "states": ["默认排序", "置顶"],
                            "transitions": "触发置顶后排到列表首位",
                            "source_ctx_ids": [],
                            "source_rule_ids": ["BR_007"],
                        }
                    ],
                    "shared_contexts": [],
                    "common_error_handling": "异常回滚并提示。",
                }
            ),
            # Attempt 1 wrongly folds permission_guard BR_007 -> rejected by _check_srs_chunk_provenance!
            TurnResponse(
                parsed_dict={
                    "folded_boilerplate_rule_ids": ["BR_007"],
                    "scenarios": [
                        {
                            "scenario_id": "SC_01",
                            "module_group": "文件",
                            "title": "排序置顶",
                            "action_ids": ["ACT_03"],
                            "trigger_and_precondition": "界面未显式挂载操作按钮，仅接口层支持置顶。",
                            "main_flow": ["1. 调用置顶接口", "2. 重排顺序"],
                            "rules": [
                                {
                                    "spec_id": "SPEC_01", "title": "置顶校验", "category": "validation",
                                    "is_negative_branch": True, "action_ids": ["ACT_03"],
                                    "description": "主键为空时拦截", "source_rule_ids": ["BR_008"],
                                }
                            ],
                        }
                    ],
                    "open_issues": [],
                }
            ),
            # Attempt 2 keeps BR_007 as a real rule (and note: NO entry_mode / NO open_issues from LLM!)
            TurnResponse(
                parsed_dict={
                    "folded_boilerplate_rule_ids": [],
                    "scenarios": [
                        {
                            "scenario_id": "SC_01",
                            "module_group": "文件",
                            "title": "排序置顶",
                            "action_ids": ["ACT_03"],
                            "trigger_and_precondition": "界面未显式挂载操作按钮，仅接口层支持置顶。",
                            "main_flow": ["1. 调用置顶接口", "2. 重排顺序"],
                            "rules": [
                                {
                                    "spec_id": "SPEC_01", "title": "置顶权限与校验", "category": "permission_guard",
                                    "is_negative_branch": True, "action_ids": ["ACT_03"],
                                    "description": "非管理员或主键为空时拦截", "source_rule_ids": ["BR_007", "BR_008"],
                                }
                            ],
                        }
                    ],
                    "open_issues": [],
                }
            ),
            TurnResponse(
                parsed_dict={
                    "design_notes": "覆盖排序置顶。",
                    # Intentionally include already-covered BR_007 to verify deterministic dedup!
                    "excluded_non_testable_rule_ids": ["BR_007"],
                    "cases": [
                        {
                            "case_id": "TC_01", "module_group": "文件", "title": "排序置顶校验",
                            "case_type": "negative", "priority": "P1", "action_ids": ["ACT_03"],
                            "precondition": "无界面按钮，直接接口触发", "steps": ["通过后端接口调用置顶"],
                            "expected_results": ["拦截并提示"], "source_rule_ids": ["BR_007", "BR_008"],
                        }
                    ],
                }
            ),
        ]
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("CODEGRAPH_LLM_REASONING_EFFORT", raising=False)
        bundle = project_ledger_with_llm(small_ledger, provider, concurrent=False)

    assert bundle.report.passed is True
    assert all(c["reasoning_effort"] == "none" for c in provider.calls)
    # Header received compact item_labels in ui_surface_outlines
    assert "item_labels" in provider.calls[0]["messages"][1]["content"]
    # Permission guard folding triggered semantic retry on SRS chunk
    assert any("permission_guard" in w for w in bundle.report.warnings)
    # entry_mode and unmounted_ui derived 0-LLM from trigger_type='logic_only'
    assert bundle.srs.scenarios[0].entry_mode == "logic_only"
    assert len(bundle.srs.open_issues) == 1
    assert bundle.srs.open_issues[0].kind == "unmounted_ui"
    # Covered BR_007 stripped from excluded_non_testable_rule_ids
    assert bundle.tests.excluded_non_testable_rule_ids == []
    assert "## 5. 现存实现差异与待产品确认项" in bundle.srs_markdown
    assert "角色与权限矩阵" in bundle.srs_markdown
    assert "核心业务状态与流转" in bundle.srs_markdown
    assert "页面结构与视图流转" in bundle.srs_markdown
    assert "`[仅接口/逻辑层，界面未挂载]`" in bundle.srs_markdown
    assert "BR_007" not in bundle.srs_markdown
    assert "BR_007" in bundle.srs_verified_markdown

    # 3. Verify export_contract_schemas writes valid JSON Schema documents for all 3 contracts
    schema_dir = tmp_path / "schemas"
    written = export_contract_schemas(schema_dir)
    assert set(written.keys()) == {"fact_index", "srs_output", "tests_output"}
    for path in written.values():
        doc = json.loads(path.read_text(encoding="utf-8"))
        assert "properties" in doc and "title" in doc
    srs_schema = json.loads(written["srs_output"].read_text(encoding="utf-8"))
    for req_key in ("entry_id", "ui_surfaces", "scenarios", "role_permissions", "state_lifecycles", "open_issues", "api_index", "table_index"):
        assert req_key in srs_schema["properties"]

    # 4. Verify load_matching_fact_index rejects mismatched entry_id cleanly
    fi_bad = FactIndex(entry_id="other_page", page_title="另一页")
    (tmp_path / "01_fact_index.json").write_text(fi_bad.model_dump_json(), encoding="utf-8")
    loaded, warn = load_matching_fact_index(tmp_path, "file_mgr")
    assert loaded is None and warn is not None and "mismatch" in warn

    fi_ok = FactIndex(entry_id="file_mgr", page_title="文件管理")
    (tmp_path / "01_fact_index.json").write_text(fi_ok.model_dump_json(), encoding="utf-8")
    loaded_ok, warn_ok = load_matching_fact_index(tmp_path, "file_mgr")
    assert loaded_ok is not None and loaded_ok.entry_id == "file_mgr" and warn_ok is None


def test_s3_gate_rejects_cross_endpoint_anchor_and_allows_own_endpoint(tmp_path: Path):
    """S3 G2 must reject a backend rule anchor that lands inside a sibling FactIndex endpoint's
    entry line span (not belonging to the rule's action), and pass when anchored in its own endpoint."""
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True)
    ctrl_lines = [
        "class OrderController {",
        "  // ep1: lines 3-9",
        "  public Object getOrder(String id) {",
        "    if (id == null) throw new RuntimeException();",
        "    return repo.findById(id);",
        "  }",
        "  // ep2: lines 8-13",
        "  public boolean checkClosed(String id) {",
        "    Order o = repo.findById(id);",
        "    if (o == null) return false;",
        "    return o.isClosed();",
        "  }",
        "}",
    ]
    (src_dir / "OrderController.java").write_text("\n".join(ctrl_lines) + "\n", encoding="utf-8")

    ep_get = EndpointEntry(
        method="POST",
        path="/order/get",
        is_write_op=False,
        entry_symbol="getOrder",
        entry_file="src/OrderController.java",
        entry_start_line=3,
        entry_end_line=6,
    )
    ep_check = EndpointEntry(
        method="POST",
        path="/order/check",
        is_write_op=False,
        entry_symbol="checkClosed",
        entry_file="src/OrderController.java",
        entry_start_line=8,
        entry_end_line=12,
    )
    fact_index = FactIndex(entry_id="order_page", page_title="订单", endpoints=[ep_get, ep_check])
    b_get = BehaviorUnit(
        action_id="ACT_01", module_group="订单", name="查询订单", trigger_type="user_action",
        is_write_op=False, api_endpoints=["POST /order/get"],
    )
    b_check = BehaviorUnit(
        action_id="ACT_02", module_group="订单", name="校验关闭", trigger_type="auto_load",
        is_write_op=False, api_endpoints=["POST /order/check"],
    )
    obs = {"src/OrderController.java": [(1, 13)]}

    # ACT_01 drifts into ep_check (lines 8-12) -> must trigger CROSS_ENDPOINT_ANCHOR & reflow ACT_01
    bad_ledger = PageRuleLedger(
        entry_id="order_page",
        page_title="订单",
        behaviors=[b_get, b_check],
        rules=[
            RuleAtom(
                rule_id="BR_001", action_ids=["ACT_01"], category="validation",
                condition="订单为空", constraint_or_logic="校验关闭状态", outcome="返回未关闭",
                is_negative_branch=True,
                anchors=[EvidenceAnchor(file_path="src/OrderController.java", start_line=8, end_line=10, tier="backend_entry")],
            ),
            RuleAtom(
                rule_id="BR_002", action_ids=["ACT_02"], category="calculation",
                condition="订单存在", constraint_or_logic="按关闭字段判断", outcome="返回状态",
                is_negative_branch=False,
                anchors=[EvidenceAnchor(file_path="src/OrderController.java", start_line=8, end_line=11, tier="backend_entry")],
            ),
        ],
        observed_ranges=obs,
        observed_ranges_by_action={"ACT_01": obs, "ACT_02": obs},
    )
    rep_bad = validate_ledger(bad_ledger, fact_index, tmp_path, enforce_observed=True)
    assert rep_bad.passed is False
    cross_errs = [f for f in rep_bad.findings if f.code == "CROSS_ENDPOINT_ANCHOR"]
    assert len(cross_errs) == 1 and cross_errs[0].target_id == "BR_001"
    assert rep_bad.reflow_action_ids == ["ACT_01"]

    # Fixing BR_001 back to ACT_01's own endpoint (lines 3-5) passes cleanly
    good_ledger = bad_ledger.model_copy(
        update={
            "rules": [
                bad_ledger.rules[0].model_copy(
                    update={"anchors": [EvidenceAnchor(file_path="src/OrderController.java", start_line=3, end_line=5, tier="backend_entry")]}
                ),
                bad_ledger.rules[1],
            ]
        }
    )
    rep_good = validate_ledger(good_ledger, fact_index, tmp_path, enforce_observed=True)
    assert rep_good.passed is True
    assert not any(f.code == "CROSS_ENDPOINT_ANCHOR" for f in rep_good.findings)


def test_affected_tables_isolated_from_s1a_grounded_in_s2_and_deduped_case_insensitively(tmp_path: Path):
    """S1a never emits affected_tables; S2 omits prior affected_tables from prompt, grounds emitted
    tables against observed non-markdown source files, and S3/projector ignore S1a/FE guesses with
    case-insensitive lowercase deduplication."""
    from poc_ledger.decomposer import S1aBehaviorPlan, build_decompose_prompts
    from poc_ledger.projector import _build_api_and_table_indices
    from poc_ledger.retriever import merge_frontend_and_backend_results

    (tmp_path / "src" / "views").mkdir(parents=True)
    (tmp_path / "src" / "views" / "Order.vue").write_text(
        "<template><button @click='save'>保存</button></template>\n", encoding="utf-8"
    )
    (tmp_path / "src" / "OrderRepo.java").write_text(
        "class OrderRepo {\n"
        "  // DTO only: OrderDraftDto (no snake-case table literal)\n"
        '  String sql = "INSERT INTO T_ORDER_MAIN(id) SELECT id FROM t_order_main";\n'
        "  void save(OrderDraftDto dto) {}\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "README.md").write_text("Mentions fake_doc_table in prose.\n", encoding="utf-8")

    ep = EndpointEntry(
        method="POST",
        path="/api/order/save",
        is_write_op=True,
        entry_symbol="save",
        entry_file="src/OrderRepo.java",
        entry_start_line=1,
        entry_end_line=5,
        tables=["UNVERIFIED_S0_TABLE"],
    )
    ep_extra = EndpointEntry(
        method="GET",
        path="/api/order/list",
        is_write_op=False,
        entry_symbol="list",
        entry_file="src/OrderRepo.java",
        entry_start_line=1,
        entry_end_line=5,
        tables=["UNVERIFIED_S0_TABLE"],
    )
    fact_index = FactIndex(
        entry_id="order_page",
        page_title="订单页",
        frontend_files=[FrontendSourceRef(file_path="src/views/Order.vue", role="entry")],
        frontend_actions=[{"ui_label": "保存", "trigger_type": "user_action", "site": "Order.vue:1"}],
        endpoints=[ep, ep_extra],
    )

    # 1. S1a prompt & schema hide affected_tables; even if LLM injects it, it is stripped to [].
    assert "affected_tables" not in json.dumps(S1aBehaviorPlan.model_json_schema())
    sys_p, _ = build_decompose_prompts(fact_index, tmp_path)
    assert "affected_tables" not in sys_p

    s1_provider = FakeProvider(
        [
            TurnResponse(
                parsed_dict={
                    "entry_id": "order_page",
                    "page_title": "订单页",
                    "shared_contexts": [],
                    "behaviors": [
                        {
                            "action_id": "ACT_01",
                            "module_group": "订单管理",
                            "name": "保存订单",
                            "trigger_type": "user_action",
                            "ui_label": "保存",
                            "is_write_op": True,
                            "api_endpoints": ["POST /api/order/save"],
                            "affected_tables": ["s1a_guessed_table"],
                        }
                    ],
                }
            )
        ]
    )
    plan, _ = decompose_behaviors_with_diagnostics(
        fact_index, tmp_path, s1_provider, max_coverage_retries=0
    )
    assert s1_provider.calls[0]["schema"] == "S1aBehaviorPlan"
    assert all(b.affected_tables == [] for b in plan.behaviors)

    # 2. S2 hides stale behavior.affected_tables from prompt, drops ungrounded/CamelCase-only tables,
    #    and canonicalizes mixed-case + backticked observed tables to lowercase.
    stale_behavior = plan.behaviors[0].model_copy(update={"affected_tables": ["stale_s1a_anchor"]})
    s2_provider = FakeProvider(
        [
            TurnResponse(
                parsed_dict={
                    "affected_tables": [
                        "T_ORDER_MAIN",
                        "`t_order_main`",
                        "order_draft_dto",
                        "tb_invented_file",
                        "fake_doc_table",
                    ],
                    "rules": [],
                }
            )
        ]
    )
    retriever = DemandDrivenActionRetriever(tmp_path)
    s2_res = retriever.pull_action(stale_behavior, {"POST /api/order/save": ep}, [], s2_provider)
    s2_user_msg = s2_provider.calls[0]["messages"][1]["content"]
    assert "stale_s1a_anchor" not in s2_user_msg
    assert '"affected_tables"' not in s2_user_msg
    assert s2_res.affected_tables == ["t_order_main"]

    # Markdown files are ignored even when explicitly registered as observed in SourceLedger.
    from case_builder.agent.ledger import SourceLedger
    from poc_ledger.retriever import filter_observed_tables

    md_ledger = SourceLedger(str(tmp_path), str(tmp_path))
    md_ledger.register("README.md", start_line=1, end_line=1, origin="tool")
    kept_md, dropped_md = filter_observed_tables(["fake_doc_table"], md_ledger)
    assert kept_md == [] and dropped_md == ["fake_doc_table"]

    # 3. FE/BE merge & assemble_ledger ignore FE/S1a guesses and deduplicate case-insensitively.
    fe_res = ActionEvidenceResult(
        action_id="ACT_01",
        affected_tables=["fe_leaked_table"],
        trace=ActionPullTrace(action_id="ACT_01"),
    )
    fe_only = ActionEvidenceResult(
        action_id="ACT_UI",
        affected_tables=["fe_only_leaked"],
        trace=ActionPullTrace(action_id="ACT_UI"),
    )
    be_mixed = s2_res.model_copy(update={"affected_tables": ["T_ORDER_MAIN", "t_order_main", "T_ORDER_LOG"]})
    combined = merge_frontend_and_backend_results([fe_res, fe_only], [be_mixed])
    by_id = {r.action_id: r for r in combined}
    assert by_id["ACT_01"].affected_tables == ["t_order_main", "t_order_log"]
    assert by_id["ACT_UI"].affected_tables == []

    stale_plan = BehaviorPlan(
        entry_id="order_page",
        page_title="订单页",
        behaviors=[
            stale_behavior,
            BehaviorUnit(
                action_id="ACT_NO_RES",
                module_group="订单管理",
                name="仅前端动作",
                trigger_type="ui_event",
                is_write_op=False,
                affected_tables=["stale_unmatched_table"],
            ),
        ],
    )
    ledger = assemble_ledger(stale_plan, combined)
    beh_by_id = {b.action_id: b for b in ledger.behaviors}
    assert beh_by_id["ACT_01"].affected_tables == ["t_order_main", "t_order_log"]
    assert beh_by_id["ACT_NO_RES"].affected_tables == []

    # 4. Projector index deduplicates mixed-case tables and ignores unverified S0 fact_index.endpoints[].tables.
    mixed_ledger = ledger.model_copy(
        update={
            "behaviors": [
                beh_by_id["ACT_01"].model_copy(update={"affected_tables": ["T_ORDER_MAIN", "t_order_main"]}),
            ]
        }
    )
    api_idx, table_idx = _build_api_and_table_indices(mixed_ledger, fact_index=fact_index)
    assert [t.table_name for t in table_idx] == ["t_order_main"]
    assert all("unverified_s0_table" not in e.affected_tables for e in api_idx)
    assert api_idx[0].affected_tables == ["t_order_main"]

    # 5. Fully-qualified quoted/bracketed table names normalize and ground cleanly.
    (tmp_path / "src" / "Qualified.sql").write_text(
        "SELECT * FROM `db`.`T_ORDER` JOIN [dbo].[t_item] ON 1=1;\n", encoding="utf-8"
    )
    q_ledger = SourceLedger(str(tmp_path), str(tmp_path))
    q_ledger.register("src/Qualified.sql", start_line=1, end_line=1, origin="tool")
    kept_q, dropped_q = filter_observed_tables(["db.t_order", "[dbo].[T_ITEM]", "db.missing"], q_ledger)
    assert kept_q == ["db.t_order", "dbo.t_item"]
    assert dropped_q == ["db.missing"]



