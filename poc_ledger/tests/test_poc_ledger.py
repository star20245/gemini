from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from poc_ledger import (
    BehaviorUnit,
    EndpointIndex,
    EvidenceAnchor,
    FactIndex,
    MethodNodeSummary,
    PageRuleLedger,
    ProbeHit,
    ProgressiveRetriever,
    RetrievalBudget,
    RuleAtom,
    SharedContextAtom,
    build_retrieval_plan,
    build_test_scenarios,
    convert_to_fact_index,
    convert_to_spec_dict,
    render_srs_markdown,
    render_tests_markdown,
    scan_method_node,
    validate_ledger,
)


def test_indexer_detects_probes_thin_wrapper_and_dto():
    controller_lines = [
        "@PostMapping(\"/kn/file/move\")",
        "public Result move(@RequestBody MoveFileDto dto) {",
        "    return fileService.move(dto);",
        "}",
    ]
    ctrl_node = scan_method_node(
        symbol="move",
        file_path="src/FileController.java",
        start_line=10,
        code_lines=controller_lines,
        depth=0,
    )
    assert ctrl_node.is_executable is True
    assert ctrl_node.is_thin_wrapper is True

    dto_node = scan_method_node(
        symbol="MoveFileDto",
        file_path="src/MoveFileDto.java",
        start_line=1,
        code_lines=["public class MoveFileDto { private String id; }"],
        depth=1,
        node_kind="class",
    )
    assert dto_node.is_executable is False

    service_lines = [
        "public void execute(MoveFileDto dto) {",
        "    if (file.getStatus() == Status.PARSING) {",
        "        throw new BizException(\"解析中禁止移动\");",
        "    }",
        "    strategyFactory.getStrategy(dto.getType()).handle(dto);",
        "    executor.submit(new ReindexTask(dto.getId()));",
        "    fileMapper.updateById(file);",
        "}",
    ]
    svc_node = scan_method_node(
        symbol="MoveFile.execute",
        file_path="src/MoveFile.java",
        start_line=50,
        code_lines=service_lines,
        depth=2,
    )
    probe_kinds = {p.kind for p in svc_node.probes}
    assert svc_node.is_thin_wrapper is False
    assert svc_node.branch_count >= 2
    assert {"state_transition", "strategy_dispatch", "async_dispatch"}.issubset(probe_kinds)


def test_retriever_prioritizes_write_ops_skips_dto_and_caps_strategies(tmp_path: Path):
    src_file = tmp_path / "src" / "MoveFile.java"
    src_file.parent.mkdir(parents=True)
    src_file.write_text("\n".join(f"line {i}" for i in range(1, 40)), encoding="utf-8")

    strategy_nodes = [
        MethodNodeSummary(
            symbol=f"Type{i}Strategy",
            file_path="src/MoveFile.java",
            start_line=1 + i * 3,
            end_line=3 + i * 3,
            depth=2,
            is_executable=True,
            branch_count=2,
            probes=[
                ProbeHit(
                    kind="strategy_dispatch",
                    file_path="src/MoveFile.java",
                    line=2 + i * 3,
                    symbol=f"Type{i}Strategy",
                    clue="getStrategy",
                )
            ],
        )
        for i in range(5)
    ]

    fact_index = FactIndex(
        entry_id="kn_file",
        page_title="知识文件库",
        endpoints=[
            EndpointIndex(
                method="GET",
                path="/kn/file/list",
                is_write_op=False,
                call_chain=[
                    MethodNodeSummary(
                        symbol="listFiles",
                        file_path="src/MoveFile.java",
                        start_line=1,
                        end_line=5,
                        depth=0,
                        is_executable=True,
                        is_thin_wrapper=True,
                    )
                ],
            ),
            EndpointIndex(
                method="POST",
                path="/kn/file/move",
                is_write_op=True,
                call_chain=[
                    MethodNodeSummary(
                        symbol="MoveFileDto",
                        file_path="src/MoveFile.java",
                        start_line=1,
                        end_line=5,
                        depth=1,
                        is_executable=False,
                    ),
                    *strategy_nodes,
                ],
            ),
        ],
    )

    packets, trace = build_retrieval_plan(
        fact_index,
        tmp_path,
        budget=RetrievalBudget(max_hops_per_action=3, max_strategy_deep_reads=2),
    )
    assert trace.skipped_dto_nodes == 1
    assert trace.folded_thin_wrappers == 1
    assert trace.strategy_capped_nodes == 3
    assert len(packets) == 2
    assert all(p.is_write_op for p in packets)


def test_gate_catches_errors_and_accepts_valid_ledger(tmp_path: Path):
    svc = tmp_path / "src" / "MoveFile.java"
    svc.parent.mkdir(parents=True)
    svc.write_text(
        "class MoveFile {\n"
        "  void execute() {\n"
        "    if (status == PARSING) throw new RuntimeException();\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    fact_index = FactIndex(
        entry_id="kn_file",
        page_title="知识文件库",
        frontend_actions=[{"ui_label": "移动到", "trigger_type": "row_action", "site": "index.vue:120"}],
        endpoints=[EndpointIndex(method="POST", path="/kn/file/move", is_write_op=True)],
    )

    bad_ledger = PageRuleLedger(
        entry_id="kn_file",
        page_title="知识文件库",
        behaviors=[
            BehaviorUnit(
                action_id="ACT_01",
                module_group="文件操作",
                name="删除文件",
                trigger_type="row_action",
                ui_label="删除",
                is_write_op=True,
                api_endpoints=[],
            )
        ],
        rules=[
            RuleAtom(
                rule_id="BR_001",
                action_ids=["ACT_999"],
                category="validation",
                condition="无",
                constraint_or_logic="拦截",
                outcome="报错",
                is_negative_branch=True,
                anchors=[
                    EvidenceAnchor(
                        file_path="src/MoveFile.java",
                        start_line=10,
                        end_line=2,
                        tier="backend_domain",
                    )
                ],
            )
        ],
    )
    bad_report = validate_ledger(bad_ledger, fact_index, tmp_path)
    codes = {f.code for f in bad_report.findings}
    assert bad_report.passed is False
    assert {
        "INVALID_LINE_RANGE",
        "MISSING_VALID_EVIDENCE",
        "INCOMPLETE_RULE_FIELD",
        "DANGLING_ACTION_REF",
        "UNCOVERED_FRONTEND_ACTION",
        "UNASSIGNED_API",
        "WRITE_ACTION_NO_RULE",
    }.issubset(codes)

    good_ledger = PageRuleLedger(
        entry_id="kn_file",
        page_title="知识文件库",
        shared_contexts=[
            SharedContextAtom(
                context_id="CTX_01",
                name="解析状态枚举",
                kind="dict_enum",
                summary="区分待解析/解析中/已完成",
            )
        ],
        behaviors=[
            BehaviorUnit(
                action_id="ACT_01",
                module_group="文件操作",
                name="批量移动文件",
                trigger_type="row_action",
                ui_label="移动到",
                is_write_op=True,
                inputs=["fileIds", "targetCatalogId"],
                api_endpoints=["POST /kn/file/move"],
                shared_context_refs=["CTX_01"],
            )
        ],
        rules=[
            RuleAtom(
                rule_id="BR_001",
                action_ids=["ACT_01"],
                category="permission_guard",
                condition="选中文件状态为 PARSING（解析中）",
                constraint_or_logic="拒绝执行移动并保持原目录不变",
                outcome="抛出业务异常提示解析中文件禁止移动",
                is_negative_branch=True,
                shared_context_refs=["CTX_01"],
                anchors=[
                    EvidenceAnchor(
                        file_path="src/MoveFile.java",
                        start_line=2,
                        end_line=4,
                        symbol="MoveFile.execute",
                        tier="backend_domain",
                    )
                ],
            )
        ],
    )
    good_report = validate_ledger(good_ledger, fact_index, tmp_path)
    assert good_report.passed is True
    assert good_report.metrics["write_action_rule_coverage"] == 1.0
    assert good_report.metrics["valid_anchor_ratio"] == 1.0

    retriever = ProgressiveRetriever(tmp_path)
    called = []
    final_ledger, r1, r2 = retriever.run_gated_single_patch(
        good_ledger, fact_index, llm_fn=lambda s, u: called.append(1) or ""
    )
    assert r1.passed is True
    assert r2 is None
    assert called == []
    assert final_ledger.entry_id == "kn_file"


def test_projector_renders_srs_and_concise_tests():
    ledger = PageRuleLedger(
        entry_id="kn_file",
        page_title="知识文件库",
        shared_contexts=[
            SharedContextAtom(
                context_id="CTX_01",
                name="切分策略联动",
                kind="state_var",
                summary="上传与重建切片共用当前知识库默认策略",
            )
        ],
        behaviors=[
            BehaviorUnit(
                action_id="ACT_01",
                module_group="文件操作",
                name="批量移动文件",
                trigger_type="row_action",
                ui_label="移动到",
                is_write_op=True,
                inputs=["fileIds", "targetCatalogId"],
                api_endpoints=["POST /kn/file/move"],
                shared_context_refs=["CTX_01"],
            )
        ],
        rules=[
            RuleAtom(
                rule_id="BR_001",
                action_ids=["ACT_01"],
                category="state_transition",
                condition="选中已完成解析的文件并选择目标目录",
                constraint_or_logic="更新文件目录归属并刷新列表",
                outcome="提示移动成功",
                is_negative_branch=False,
                anchors=[
                    EvidenceAnchor(
                        file_path="src/MoveFile.java",
                        start_line=10,
                        end_line=20,
                        tier="backend_domain",
                    )
                ],
            ),
            RuleAtom(
                rule_id="BR_002",
                action_ids=["ACT_01"],
                category="permission_guard",
                condition="选中文件处于解析中状态",
                constraint_or_logic="拦截移动请求",
                outcome="提示解析中文件不允许移动",
                is_negative_branch=True,
                anchors=[
                    EvidenceAnchor(
                        file_path="src/MoveFile.java",
                        start_line=2,
                        end_line=8,
                        tier="backend_domain",
                    )
                ],
            ),
        ],
    )

    srs_md = render_srs_markdown(ledger)
    assert "页面级共享上下文与联动说明" in srs_md
    assert "移动到" in srs_md
    assert "`BR_001`" in srs_md and "`BR_002`" in srs_md

    scenarios = build_test_scenarios(ledger)
    assert len(scenarios) == 2
    assert scenarios[0]["type"] == "正向主流程"
    assert scenarios[0]["rule_ids"] == ["BR_001"]
    assert scenarios[1]["rule_ids"] == ["BR_002"]

    tests_md = render_tests_markdown(ledger)
    assert "动作覆盖率**: 100.0%" in tests_md
    assert "规则覆盖率**: 100.0%" in tests_md


def test_bridge_converts_case_builder_slices_to_probed_fact_index():
    ui_rules = SimpleNamespace(
        buttons=["移动到", {"label": "重建切片", "trigger_type": "row_action", "site": "index.vue:155"}],
    )
    slices = [
        SimpleNamespace(
            matched=True,
            route_method="POST",
            route_path="/kn/file/move",
            route_name="POST /kn/file/move",
            call_tree=[
                SimpleNamespace(
                    depth=0,
                    kind="method",
                    name="move",
                    file_path="src\\FileController.java",
                    start_line=10,
                    end_line=13,
                    code_snippet=(
                        "@PostMapping(\"/kn/file/move\")\n"
                        "public Result move(MoveFileDto dto) {\n"
                        "    return svc.move(dto);\n"
                        "}"
                    ),
                ),
                SimpleNamespace(
                    depth=1,
                    kind="class",
                    name="MoveFileDto",
                    file_path="src\\MoveFileDto.java",
                    start_line=1,
                    end_line=4,
                    code_snippet="public class MoveFileDto { String id; }",
                ),
                SimpleNamespace(
                    depth=2,
                    kind="method",
                    name="MoveFile.execute",
                    file_path="src\\MoveFile.java",
                    start_line=40,
                    end_line=45,
                    code_snippet=(
                        "public void execute(MoveFileDto dto) {\n"
                        "    if (file.getStatus() == Status.PARSING) throw new BizException();\n"
                        "    executor.submit(new ReindexTask());\n"
                        "}"
                    ),
                ),
            ],
        ),
        SimpleNamespace(
            matched=False,
            route_method="GET",
            route_path="/external/ping",
            route_name="GET /external/ping",
            call_tree=[],
        ),
    ]

    spec = convert_to_spec_dict("kn_file", "知识文件库", ui_rules, [], slices)
    assert len(spec["endpoints"]) == 1  # unmatched skipped by default
    assert spec["endpoints"][0]["is_write_op"] is True
    assert len(spec["frontend_actions"]) == 2

    fact_index = convert_to_fact_index(
        "kn_file",
        "知识文件库",
        ui_rules,
        [],
        slices,
        callsite_finder=lambda bs, calls, ui: ["`src/views/index.vue:132` (`moveFile`)"],
    )
    assert len(fact_index.endpoints) == 1
    ep = fact_index.endpoints[0]
    assert ep.frontend_call_sites == ["`src/views/index.vue:132` (`moveFile`)"]
    assert ep.call_chain[0].is_thin_wrapper is True
    assert ep.call_chain[1].is_executable is False
    probe_kinds = {p.kind for p in ep.call_chain[2].probes}
    assert {"state_transition", "async_dispatch"}.issubset(probe_kinds)
