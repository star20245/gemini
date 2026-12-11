from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List

from poc_ledger import (
    ActionPullBudget,
    BehaviorPlan,
    BehaviorUnit,
    CodeNavigator,
    DemandDrivenActionRetriever,
    EndpointEntry,
    EvidenceAnchor,
    FactIndex,
    PageRuleLedger,
    RuleAtom,
    SharedContextAtom,
    assemble_ledger,
    build_test_scenarios,
    convert_to_fact_index,
    ensure_behavior_coverage,
    render_srs_markdown,
    render_tests_markdown,
    validate_ledger,
)


def test_s0_bridge_keeps_only_entry_coordinates_and_drops_call_tree_fanout():
    """S0 must NOT carry pre-expanded call_tree fanout like AddApp.execute into FactIndex."""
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
            table_schemas=[SimpleNamespace(table_name="kb_lib_file")],
            call_tree=[
                SimpleNamespace(
                    depth=0,
                    kind="method",
                    name="regenerateSlice",
                    file_path="src/FileController.java",
                    start_line=42,
                    end_line=46,
                    code_snippet="public void regenerateSlice(...) { actionService.regenerateSlice(...); }",
                ),
                # Simulated depth=3 execute() fanout pollution that MUST be dropped by S0
                SimpleNamespace(
                    depth=3,
                    kind="method",
                    name="execute",
                    file_path="src/action/AddApp.java",
                    start_line=60,
                    end_line=87,
                    code_snippet="public void execute(AppEmploy app) { ... }",
                ),
                SimpleNamespace(
                    depth=3,
                    kind="sql_mapper",
                    name="appemploy_mysql.xml",
                    file_path="mapper/appemploy_mysql.xml",
                    start_line=1,
                    end_line=200,
                    code_snippet="<mapper>...</mapper>",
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
    ep = fact_index.endpoints[0]
    assert ep.entry_file == "src/FileController.java"
    assert ep.entry_start_line == 42
    assert ep.tables == ["kb_lib_file"]
    assert "AddApp" not in serialized
    assert "appemploy_mysql" not in serialized


def test_s1_coverage_guard_attaches_missed_endpoints():
    fact_index = FactIndex(
        entry_id="kn_file",
        page_title="知识文件库",
        endpoints=[
            EndpointEntry(method="POST", path="/kb/file/move", is_write_op=True),
            EndpointEntry(method="POST", path="/kb/file/regenerateSlice", is_write_op=True),
        ],
    )
    partial_plan = BehaviorPlan(
        entry_id="kn_file",
        page_title="知识文件库",
        behaviors=[
            BehaviorUnit(
                action_id="ACT_01",
                module_group="文件管理",
                name="批量移动",
                trigger_type="row_action",
                ui_label="移动到",
                is_write_op=True,
                api_endpoints=["POST /kb/file/move"],
            )
        ],
    )
    guarded = ensure_behavior_coverage(partial_plan, fact_index)
    assert len(guarded.behaviors) == 2
    assert guarded.behaviors[1].api_endpoints == ["POST /kb/file/regenerateSlice"]


def test_s2_demand_driven_pull_follows_field_type_without_execute_fanout(tmp_path: Path):
    """S2 follows regenerateSliceService -> RegenerateSlice.java via generic tools, ignoring AddApp.java."""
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
        "    public void execute(Object app) {\n"
        "        throw new RuntimeException(\"unrelated app logic\");\n"
        "    }\n"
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
        trigger_type="row_action",
        ui_label="重建切片",
        is_write_op=True,
        api_endpoints=["POST /kb/file/regenerateSlice"],
    )

    # Simulated 4-turn demand-driven LLM dialogue:
    # Turn 1: inspect class header to resolve field type of regenerateSliceService
    # Turn 2: find_symbol("RegenerateSlice")
    # Turn 3: read_code_lines("src/action/RegenerateSlice.java", 1, 20)
    # Turn 4: submit grounded RuleAtoms & stop
    turns = [
        json.dumps(
            {
                "tool": "read_code_lines",
                "args": {"file_path": "src/ActionFacade.java", "start_line": 1, "end_line": 8},
                "why": "查看 regenerateSliceService 的字段声明类型",
            }
        ),
        json.dumps(
            {
                "tool": "find_symbol",
                "args": {"symbol": "RegenerateSlice"},
                "why": "定位 RegenerateSlice 类定义",
            }
        ),
        json.dumps(
            {
                "tool": "read_code_lines",
                "args": {"file_path": "src/action/RegenerateSlice.java", "start_line": 1, "end_line": 20},
                "why": "精读 RegenerateSlice.execute 核心逻辑",
            }
        ),
        json.dumps(
            {
                "done": True,
                "updated_inputs": ["fileIds(文件ID列表)", "deleteGraph(是否清理图谱)"],
                "rules": [
                    {
                        "rule_id": "R1",
                        "action_ids": ["ACT_01"],
                        "category": "validation",
                        "condition": "请求参数 fileIds 为空或未选择文件",
                        "constraint_or_logic": "拦截切片重建请求，不入队任务",
                        "outcome": "抛出业务异常并提示：请选择需要重建切片的文件",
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
                    },
                    {
                        "rule_id": "R2",
                        "action_ids": ["ACT_01"],
                        "category": "state_transition",
                        "condition": "选中有效文件且 deleteGraph 为 true",
                        "constraint_or_logic": "先清理关联知识图谱数据，再提交切片重建队列任务",
                        "outcome": "文件进入异步切片重建流程",
                        "is_negative_branch": False,
                        "anchors": [
                            {
                                "file_path": "src/action/RegenerateSlice.java",
                                "start_line": 7,
                                "end_line": 10,
                                "symbol": "execute",
                                "tier": "backend_domain",
                            }
                        ],
                    },
                ],
            }
        ),
    ]
    call_idx = {"i": 0}

    def fake_chat(messages: List[Dict[str, str]]) -> str:
        out = turns[call_idx["i"]]
        call_idx["i"] += 1
        return out

    nav = CodeNavigator(tmp_path)
    retriever = DemandDrivenActionRetriever(nav, budget=ActionPullBudget(write_max_steps=6))
    result = retriever.pull_action(
        behavior,
        {"POST /kb/file/regenerateSlice": ep},
        [],
        fake_chat,
    )

    assert result.trace.stop_reason == "done"
    assert result.trace.steps_taken == 3
    assert "src/action/RegenerateSlice.java" in result.trace.observed_ranges
    assert "src/action/AddApp.java" not in result.trace.observed_ranges
    assert len(result.rules) == 2

    plan = BehaviorPlan(entry_id="kn_file", page_title="知识文件库", behaviors=[behavior])
    ledger = assemble_ledger(plan, [result])
    fact_index = FactIndex(
        entry_id="kn_file",
        page_title="知识文件库",
        frontend_actions=[{"ui_label": "重建切片", "trigger_type": "row_action", "site": "KnFile.vue:50"}],
        endpoints=[ep],
    )
    report = validate_ledger(ledger, fact_index, tmp_path, enforce_observed=True)
    assert report.passed is True
    assert report.reflow_action_ids == []
    assert [r.rule_id for r in ledger.rules] == ["BR_001", "BR_002"]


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
                trigger_type="row_action",
                ui_label="移动到",
                is_write_op=True,
                api_endpoints=["POST /kb/file/move"],
            ),
            BehaviorUnit(
                action_id="ACT_02",
                module_group="文件操作",
                name="删除文件",
                trigger_type="row_action",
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
        # Only lines 1-10 were actually observed -> lines 20-25 must trigger ANCHOR_LINE_UNOBSERVED
        observed_ranges={"src/MoveFile.java": [(1, 10)]},
    )

    report = validate_ledger(ledger, fact_index, tmp_path, enforce_observed=True)
    codes = {f.code for f in report.findings}
    assert report.passed is False
    assert "ANCHOR_LINE_UNOBSERVED" in codes
    assert "WRITE_ACTION_NO_RULE" in codes
    assert report.reflow_action_ids == ["ACT_01", "ACT_02"]


def test_s3_assemble_deduplicates_shared_rules_and_s4_projects_views():
    b1 = BehaviorUnit(
        action_id="ACT_01",
        module_group="文件操作",
        name="批量移动",
        trigger_type="row_action",
        ui_label="移动到",
        is_write_op=True,
        api_endpoints=["POST /kb/file/move"],
    )
    b2 = BehaviorUnit(
        action_id="ACT_02",
        module_group="文件操作",
        name="删除文件",
        trigger_type="row_action",
        ui_label="删除",
        is_write_op=True,
        api_endpoints=["POST /kb/file/delete"],
    )
    shared_anchor = EvidenceAnchor(
        file_path="src/FileGuard.java", start_line=12, end_line=18, tier="backend_domain"
    )
    from poc_ledger import ActionEvidenceResult, ActionPullTrace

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
    # Shared rule across ACT_01 and ACT_02 should deduplicate into 1 shared BR_001
    assert len(ledger.rules) == 1
    assert ledger.rules[0].rule_id == "BR_001"
    assert ledger.rules[0].action_ids == ["ACT_01", "ACT_02"]

    srs_md = render_srs_markdown(ledger)
    assert "[跨动作共享]" in srs_md
    tests_md = render_tests_markdown(ledger)
    scenarios = build_test_scenarios(ledger)
    assert len(scenarios) == 3  # 2 positive action cases + 1 deduplicated negative guard case
    assert "动作覆盖率**: 100.0%" in tests_md
    assert "规则覆盖率**: 100.0%" in tests_md
