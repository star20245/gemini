from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from case_builder.agent.ledger import SourceLedger
from case_builder.agent.tools import LocalCodeGraphToolkit
from case_builder.llm.provider import IModelProvider, ToolCall, TurnResponse
from case_builder.llm.schema import render_pydantic_prompt_template
from case_builder.workspace.graph_store import GraphStore
from case_builder.workspace.repo_index import RepoIndex

from poc_ledger import (
    ActionEvidenceResult,
    ActionPullTrace,
    BehaviorPlan,
    BehaviorUnit,
    DemandDrivenUiRetriever,
    EvidenceAnchor,
    FactIndex,
    FrontendSourceRef,
    PageRuleLedger,
    RuleAtom,
    UiItemAtom,
    UiPullBudget,
    UiSurfaceAtom,
    UiSurfaceExtractionOutput,
    UiSurfacePullResult,
    assemble_ledger,
    export_observed_ranges,
    load_matching_ui_surfaces,
    pull_ui_surfaces,
    validate_ledger,
)
from poc_ledger.run_poc import _cmd_s3_gate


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
            }
        )
        return self._turns.pop(0)

    def get_usage_stats(self) -> Dict[str, int]:
        return {"calls": len(self.calls), "total_tokens": 0}


def test_tools_dual_root_search_and_relative_paths(tmp_path: Path):
    """LocalCodeGraphToolkit.search_code must scan independent sibling client_root (incl. .xml/.json)
    without emitting ../ relative paths, and register spans into SourceLedger."""
    backend_root = tmp_path / "server_repo"
    frontend_root = tmp_path / "client_repo"
    (backend_root / "src").mkdir(parents=True)
    (frontend_root / "src" / "views").mkdir(parents=True)
    (frontend_root / "config").mkdir(parents=True)

    (backend_root / "src" / "OrderApi.java").write_text(
        "class OrderApi {\n  void listOrders() {}\n}\n", encoding="utf-8"
    )
    (frontend_root / "src" / "views" / "OrderView.vue").write_text(
        "<template><table data-key='OrderTableKey'></table></template>\n",
        encoding="utf-8",
    )
    (frontend_root / "src" / "views" / "OrderDetail.vue").write_text(
        "<template>\n  <div class='header'>详情标题</div>\n</template>\n",
        encoding="utf-8",
    )
    (frontend_root / "config" / "tables.xml").write_text(
        "<Tables>\n"
        "  <Grid key='OrderTableKey'>\n"
        "    <Col field='orderNo' title='订单编号'/>\n"
        "    <Col field='amount' title='订单金额'/>\n"
        "  </Grid>\n"
        "</Tables>\n",
        encoding="utf-8",
    )

    repo_index = RepoIndex(str(backend_root))
    graph_store = GraphStore(str(backend_root), repo_index=repo_index)
    ledger = SourceLedger(
        str(backend_root),
        str(frontend_root),
        repo_index=repo_index,
        graph_store=graph_store,
    )
    toolkit = LocalCodeGraphToolkit(
        project_root=str(backend_root),
        client_root=str(frontend_root),
        repo_index=repo_index,
        graph_store=graph_store,
        ledger=ledger,
    )

    search_out = toolkit.search_code("OrderTableKey", scope="all", context_lines=3)
    assert "config/tables.xml:2" in search_out
    assert "订单编号" in search_out
    assert "订单金额" in search_out
    assert "../" not in search_out

    read_out = toolkit.read_code_lines("src/views/OrderDetail.vue", 1, 10)
    assert "=== src/views/OrderDetail.vue" in read_out
    assert "../" not in read_out

    outline_out = toolkit.outline_file("src/views/OrderDetail.vue")
    assert "=== src/views/OrderDetail.vue 大纲" in outline_out
    assert "../" not in outline_out

    obs = export_observed_ranges(ledger, backend_root, frontend_root)
    assert "config/tables.xml" in obs
    assert "src/views/OrderView.vue" in obs
    assert "src/views/OrderDetail.vue" in obs


def test_tools_nested_client_root_path_glob_matches_both_bases(tmp_path: Path):
    """When client_root is nested inside project_root, search_code path_glob must match
    both client_root-relative (e.g. 'src/views/*') and project_root-relative patterns."""
    proj_root = tmp_path / "monorepo"
    client_root = proj_root / "web-ui"
    (proj_root / "server").mkdir(parents=True)
    (client_root / "src" / "views").mkdir(parents=True)
    (client_root / "src" / "views" / "config.js").write_text(
        "export const tableCol = [{ label: '名称', prop: 'name' }];\n",
        encoding="utf-8",
    )
    (proj_root / "server" / "other.js").write_text(
        "export const tableCol = [];\n",
        encoding="utf-8",
    )

    repo_index = RepoIndex(str(proj_root))
    graph_store = GraphStore(str(proj_root), repo_index=repo_index)
    ledger = SourceLedger(
        str(proj_root),
        str(client_root),
        repo_index=repo_index,
        graph_store=graph_store,
    )
    toolkit = LocalCodeGraphToolkit(
        project_root=str(proj_root),
        client_root=str(client_root),
        repo_index=repo_index,
        graph_store=graph_store,
        ledger=ledger,
    )

    client_rel_out = toolkit.search_code("tableCol", scope="all", path_glob="src/views/*")
    assert "web-ui/src/views/config.js:1" in client_rel_out
    assert "server/other.js" not in client_rel_out

    proj_rel_out = toolkit.search_code("tableCol", scope="all", path_glob="web-ui/src/views/*")
    assert "web-ui/src/views/config.js:1" in proj_rel_out


def test_s1c_single_file_page_finishes_in_zero_tool_turns(tmp_path: Path):
    """Compact single-file page fits in Turn 0 budget -> 0 tool turns, frontend tier normalized, S3 passes."""
    (tmp_path / "src" / "views").mkdir(parents=True)
    (tmp_path / "src" / "views" / "DictPage.vue").write_text(
        "<template>\n"
        "  <input placeholder='请输入名称' />\n"
        "  <button>查询</button>\n"
        "  <table>\n"
        "    <th>字典标签</th>\n"
        "    <th>字典键值</th>\n"
        "  </table>\n"
        "</template>\n",
        encoding="utf-8",
    )
    fact_index = FactIndex(
        entry_id="dict_page",
        page_title="字典数据",
        frontend_files=[FrontendSourceRef(file_path="src/views/DictPage.vue", role="entry")],
    )
    plan = BehaviorPlan(
        entry_id="dict_page",
        page_title="字典数据",
        behaviors=[
            BehaviorUnit(
                action_id="ACT_01",
                module_group="字典管理",
                name="查询字典列表",
                trigger_type="query_filter",
                is_write_op=False,
            )
        ],
    )

    resp_dict = {
        "ui_surfaces": [
            {
                "surface_id": "TMP_1",
                "module_group": "漂移分组名",  # must be auto-aligned to 字典管理 via ACT_01
                "kind": "table",
                "name": "字典数据列表",
                "action_ids": ["ACT_01"],
                "items": [
                    {"label": "字典标签", "field_key": "dictLabel", "widget_type": None, "note": "", "anchors": []},
                    {"label": "字典键值", "field_key": "dictValue", "widget_type": None, "note": "", "anchors": []},
                ],
                "anchors": [
                    {
                        "file_path": "src/views/DictPage.vue",
                        "start_line": 4,
                        "end_line": 7,
                        "symbol": None,
                        "tier": "backend_domain",  # must be normalized to frontend
                    }
                ],
            }
        ]
    }
    provider = FakeProvider([TurnResponse(content=json.dumps(resp_dict, ensure_ascii=False), parsed_dict=resp_dict)])

    ui_res = pull_ui_surfaces(fact_index, plan, tmp_path, provider)
    assert ui_res.trace.tool_turns == 0
    assert ui_res.trace.total_llm_turns == 1
    assert len(ui_res.ui_surfaces) == 1
    s = ui_res.ui_surfaces[0]
    assert s.surface_id == "UI_01"
    assert s.module_group == "字典管理"
    assert s.anchors[0].tier == "frontend"

    ledger = assemble_ledger(plan, [], ui_result=ui_res)
    report = validate_ledger(ledger, fact_index, tmp_path, enforce_observed=True)
    assert report.passed is True
    assert report.reflow_ui is False
    assert report.metrics["ui_surface_count"] == 1.0
    assert report.metrics["ui_item_count"] == 2.0
    assert report.metrics["valid_ui_anchor_ratio"] == 1.0


def test_s1c_cross_file_config_and_component_chase_passes_s3_gate(tmp_path: Path):
    """S1c chases external config + custom action cell via LocalCodeGraphToolkit and passes S3 strictly."""
    (tmp_path / "ui" / "views").mkdir(parents=True)
    (tmp_path / "ui" / "cells").mkdir(parents=True)
    (tmp_path / "ui" / "cfg").mkdir(parents=True)

    (tmp_path / "ui" / "views" / "MainList.view").write_text(
        "class MainListView {\n"
        "  void init() {\n"
        "    bindGrid(table, 'MAIN_GRID_KEY');\n"
        "    bindOps(table, new CustomOpsCell());\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "ui" / "cfg" / "grids.xml").write_text(
        "<Grids>\n"
        "  <Grid id='MAIN_GRID_KEY'>\n"
        "    <Col key='code' label='编码'/>\n"
        "    <Col key='title' label='名称'/>\n"
        "    <Col key='qty' label='数量'/>\n"
        "  </Grid>\n"
        "</Grids>\n",
        encoding="utf-8",
    )
    (tmp_path / "ui" / "cells" / "CustomOpsCell.java").write_text(
        "class CustomOpsCell {\n"
        "  void render() {\n"
        "    addBtn('进入');\n"
        "    addBtn('编辑时间');\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    fact_index = FactIndex(
        entry_id="main_list",
        page_title="主列表",
        frontend_files=[FrontendSourceRef(file_path="ui/views/MainList.view", role="entry")],
    )
    plan = BehaviorPlan(
        entry_id="main_list",
        page_title="主列表",
        behaviors=[
            BehaviorUnit(
                action_id="ACT_01",
                module_group="列表区",
                name="查询主列表",
                trigger_type="query_filter",
                is_write_op=False,
            )
        ],
    )

    final_payload = {
        "ui_surfaces": [
            {
                "surface_id": "UI_01",
                "module_group": "列表区",
                "kind": "table",
                "name": "主数据表格",
                "action_ids": ["ACT_01"],
                "items": [
                    {"label": "编码", "field_key": "code", "note": ""},
                    {"label": "名称", "field_key": "title", "note": ""},
                    {"label": "数量", "field_key": "qty", "note": ""},
                ],
                "anchors": [{"file_path": "ui/cfg/grids.xml", "start_line": 2, "end_line": 6}],
            },
            {
                "surface_id": "UI_02",
                "module_group": "列表区",
                "kind": "toolbar",
                "name": "行内操作列",
                "action_ids": ["ACT_01"],
                "items": [
                    {"label": "进入", "widget_type": "按钮", "note": ""},
                    {"label": "编辑时间", "widget_type": "按钮", "note": ""},
                ],
                "anchors": [
                    {
                        "file_path": "ui/cells/CustomOpsCell.java",
                        "start_line": 2,
                        "end_line": 5,
                        "symbol": "render",
                    }
                ],
            },
        ]
    }
    provider = FakeProvider(
        [
            TurnResponse(
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="search_code",
                        arguments={"keyword": "MAIN_GRID_KEY", "scope": "all", "context_lines": 5},
                    ),
                    ToolCall(
                        id="c2",
                        name="read_code_lines",
                        arguments={"file_path": "ui/cells/CustomOpsCell.java", "start": 1, "end": 10},
                    ),
                ]
            ),
            TurnResponse(content=json.dumps(final_payload, ensure_ascii=False), parsed_dict=final_payload),
        ]
    )

    ui_res = pull_ui_surfaces(fact_index, plan, tmp_path, provider)
    assert ui_res.trace.tool_turns == 1
    assert "ui/cfg/grids.xml" in ui_res.trace.observed_ranges
    assert "ui/cells/CustomOpsCell.java" in ui_res.trace.observed_ranges

    ledger = assemble_ledger(plan, [], ui_result=ui_res)
    assert ledger.observed_ranges_by_action == {}
    assert "ui/cfg/grids.xml" in ledger.ui_observed_ranges

    report = validate_ledger(ledger, fact_index, tmp_path, enforce_observed=True)
    assert report.passed is True
    assert report.metrics["ui_surface_count"] == 2.0
    assert report.metrics["ui_item_count"] == 5.0
    assert report.metrics["valid_ui_anchor_ratio"] == 1.0


def test_s3_ui_gate_strict_isolation_no_empty_shell_and_ui_only_reflow(tmp_path: Path, monkeypatch):
    """Verify:
    1. UI anchors NEVER borrow page-level S2 observed_ranges when ui_observed_ranges is empty;
    2. Empty surface.anchors fails G1 (no shelling);
    3. _cmd_s3_gate triggers S1c reflow even when reflow_action_ids == [] (only reflow_ui == True) and passes R2.
    """
    repo_root = tmp_path / "repo"
    work_dir = tmp_path / "work"
    (repo_root / "src").mkdir(parents=True)
    (repo_root / "ui").mkdir(parents=True)
    work_dir.mkdir(parents=True)

    (repo_root / "src" / "Svc.java").write_text(
        "class Svc {\n  void save() {\n    validate();\n  }\n}\n", encoding="utf-8"
    )
    (repo_root / "ui" / "Page.vue").write_text(
        "<template>\n  <table><th>标题</th></table>\n</template>\n", encoding="utf-8"
    )

    fact_index = FactIndex(
        entry_id="p_ui_reflow",
        page_title="回流测试页",
        frontend_files=[FrontendSourceRef(file_path="ui/Page.vue", role="entry")],
    )
    plan = BehaviorPlan(
        entry_id="p_ui_reflow",
        page_title="回流测试页",
        behaviors=[
            BehaviorUnit(
                action_id="ACT_01",
                module_group="主区",
                name="保存数据",
                trigger_type="form_submit",
                is_write_op=True,
            )
        ],
    )
    valid_rule = RuleAtom(
        rule_id="BR_001",
        action_ids=["ACT_01"],
        category="validation",
        condition="点击保存",
        constraint_or_logic="执行必填校验",
        outcome="校验通过后保存",
        is_negative_branch=False,
        anchors=[EvidenceAnchor(file_path="src/Svc.java", start_line=2, end_line=4, symbol="save")],
    )

    # Case A: ui_observed_ranges empty while observed_ranges contains ui/Page.vue (must NOT borrow!)
    bad_iso_ledger = PageRuleLedger(
        entry_id="p_ui_reflow",
        page_title="回流测试页",
        behaviors=plan.behaviors,
        rules=[valid_rule],
        ui_surfaces=[
            UiSurfaceAtom(
                surface_id="UI_01",
                module_group="主区",
                kind="table",
                name="主表",
                action_ids=["ACT_01"],
                items=[UiItemAtom(label="标题")],
                anchors=[EvidenceAnchor(file_path="ui/Page.vue", start_line=2, end_line=2, tier="frontend")],
            )
        ],
        observed_ranges={"src/Svc.java": [(1, 5)], "ui/Page.vue": [(1, 3)]},
        observed_ranges_by_action={"ACT_01": {"src/Svc.java": [(1, 5)]}},
        ui_observed_ranges={},
    )
    rep_iso = validate_ledger(bad_iso_ledger, fact_index, repo_root, enforce_observed=True)
    assert rep_iso.passed is False
    assert rep_iso.reflow_action_ids == []
    assert rep_iso.reflow_ui is True
    assert any(f.code == "ANCHOR_LINE_UNOBSERVED" and f.target_id == "UI_01" for f in rep_iso.findings)

    # Case B: empty surface.anchors must be rejected (no shelling)
    bad_shell_ledger = bad_iso_ledger.model_copy(
        update={
            "ui_observed_ranges": {"ui/Page.vue": [(1, 3)]},
            "ui_surfaces": [
                UiSurfaceAtom(
                    surface_id="UI_01",
                    module_group="主区",
                    kind="table",
                    name="空壳表",
                    action_ids=["ACT_01"],
                    items=[UiItemAtom(label="伪造列")],
                    anchors=[],
                )
            ],
        }
    )
    rep_shell = validate_ledger(bad_shell_ledger, fact_index, repo_root, enforce_observed=True)
    assert rep_shell.passed is False
    assert rep_shell.reflow_ui is True
    assert any(f.code == "MISSING_VALID_EVIDENCE" and f.target_id == "UI_01" for f in rep_shell.findings)

    # Case C: end-to-end _cmd_s3_gate triggers UI-only reflow (reflow_action_ids==[], reflow_ui==True)
    (work_dir / "01_fact_index.json").write_text(fact_index.model_dump_json(indent=2), encoding="utf-8")
    (work_dir / "02_behavior_plan.json").write_text(plan.model_dump_json(indent=2), encoding="utf-8")
    (work_dir / "04_ledger_raw.json").write_text(bad_shell_ledger.model_dump_json(indent=2), encoding="utf-8")
    (work_dir / "03_action_traces").mkdir()
    be_res = ActionEvidenceResult(
        action_id="ACT_01",
        rules=[valid_rule],
        trace=ActionPullTrace(
            action_id="ACT_01",
            api_endpoints=[],
            observed_ranges={"src/Svc.java": [(1, 5)]},
        ),
    )
    (work_dir / "03_action_traces" / "ACT_01.json").write_text(be_res.model_dump_json(indent=2), encoding="utf-8")
    bad_ui_res = UiSurfacePullResult(
        entry_id="p_ui_reflow",
        ui_surfaces=bad_shell_ledger.ui_surfaces,
        trace=ActionPullTrace(action_id="UI_SURFACES", observed_ranges={"ui/Page.vue": [(1, 3)]}),
    )
    (work_dir / "03_ui_surfaces.json").write_text(bad_ui_res.model_dump_json(indent=2), encoding="utf-8")

    fixed_ui_payload = {
        "ui_surfaces": [
            {
                "surface_id": "UI_01",
                "module_group": "主区",
                "kind": "table",
                "name": "主表",
                "action_ids": ["ACT_01"],
                "items": [{"label": "标题"}],
                "anchors": [{"file_path": "ui/Page.vue", "start_line": 2, "end_line": 2}],
            }
        ]
    }
    fake_provider = FakeProvider(
        [TurnResponse(content=json.dumps(fixed_ui_payload, ensure_ascii=False), parsed_dict=fixed_ui_payload)]
    )
    monkeypatch.setattr("poc_ledger.run_poc._build_provider", lambda _args: fake_provider)

    args = SimpleNamespace(
        dir=str(work_dir),
        repo_root=str(repo_root),
        client_dir=None,
        client_root=None,
        reflow=True,
    )
    _cmd_s3_gate(args)

    assert len(fake_provider.calls) == 1
    r2 = json.loads((work_dir / "05_gate_report_r2.json").read_text(encoding="utf-8"))
    assert r2["passed"] is True
    assert r2["reflow_ui"] is False
    assert r2["metrics"]["valid_ui_anchor_ratio"] == 1.0
    final_ledger = PageRuleLedger.model_validate_json((work_dir / "06_ledger_final.json").read_text(encoding="utf-8"))
    assert len(final_ledger.ui_surfaces) == 1
    assert final_ledger.ui_surfaces[0].anchors[0].start_line == 2


def test_load_matching_ui_surfaces_rejects_stale_plan(tmp_path: Path):
    plan = BehaviorPlan(
        entry_id="page_a",
        page_title="A",
        behaviors=[
            BehaviorUnit(
                action_id="ACT_01",
                module_group="G1",
                name="查询",
                trigger_type="query_filter",
                is_write_op=False,
            )
        ],
    )
    ui_file = tmp_path / "03_ui_surfaces.json"

    # Stale action_id ACT_99
    stale = UiSurfacePullResult(
        entry_id="page_a",
        ui_surfaces=[
            UiSurfaceAtom(
                surface_id="UI_01",
                module_group="G1",
                kind="table",
                name="表格",
                action_ids=["ACT_99"],
                anchors=[EvidenceAnchor(file_path="a.vue", start_line=1, end_line=2, tier="frontend")],
            )
        ],
        trace=ActionPullTrace(action_id="UI_SURFACES"),
    )
    ui_file.write_text(stale.model_dump_json(), encoding="utf-8")
    loaded, reason = load_matching_ui_surfaces(ui_file, plan)
    assert loaded is None
    assert reason and "ACT_99" in reason

    # Wrong entry_id
    wrong_id = stale.model_copy(
        update={
            "entry_id": "page_other",
            "ui_surfaces": [stale.ui_surfaces[0].model_copy(update={"action_ids": ["ACT_01"]})],
        }
    )
    ui_file.write_text(wrong_id.model_dump_json(), encoding="utf-8")
    loaded2, reason2 = load_matching_ui_surfaces(ui_file, plan)
    assert loaded2 is None
    assert reason2 and "entry_id mismatch" in reason2

    # Valid match
    valid = wrong_id.model_copy(update={"entry_id": "page_a"})
    ui_file.write_text(valid.model_dump_json(), encoding="utf-8")
    loaded3, reason3 = load_matching_ui_surfaces(ui_file, plan)
    assert loaded3 is not None and reason3 is None


def test_ui_surface_prompt_template_renders_literal_enums():
    rendered = json.loads(render_pydantic_prompt_template(UiSurfaceExtractionOutput))
    assert (
        rendered["ui_surfaces"][0]["kind"]
        == "table | filter_bar | form | toolbar | tree | detail_panel"
    )


def test_search_code_reserves_config_slots_under_heavy_source_matches(tmp_path: Path):
    """search_code(scope='all', path_glob='') must still surface config/schema hits even when
    20+ source code files match the same keyword earlier alphabetically."""
    (tmp_path / "a_docs").mkdir(parents=True)
    for idx in range(4):
        (tmp_path / "a_docs" / f"doc_{idx}.md").write_text(
            f"# Doc {idx}\nMention GridOwnerKey here.\nMention GridOwnerKey again.\n",
            encoding="utf-8",
        )
    (tmp_path / "a_src").mkdir(parents=True)
    (tmp_path / "z_cfg").mkdir(parents=True)
    for idx in range(12):
        (tmp_path / "a_src" / f"File{idx:02d}.java").write_text(
            f"// ref GridOwnerKey\n// ref GridOwnerKey\nclass File{idx:02d} {{}}\n",
            encoding="utf-8",
        )
    (tmp_path / "z_cfg" / "schema.xml").write_text(
        "<Defs>\n  <Table id='GridOwnerKey'>\n    <Col name='真实列A'/>\n  </Table>\n</Defs>\n",
        encoding="utf-8",
    )
    repo_index = RepoIndex(str(tmp_path))
    graph_store = GraphStore(str(tmp_path), repo_index=repo_index)
    ledger = SourceLedger(str(tmp_path), str(tmp_path), repo_index=repo_index, graph_store=graph_store)
    toolkit = LocalCodeGraphToolkit(
        project_root=str(tmp_path),
        client_root=str(tmp_path),
        repo_index=repo_index,
        graph_store=graph_store,
        ledger=ledger,
    )
    out = toolkit.search_code("GridOwnerKey", scope="all", context_lines=3)
    assert "z_cfg/schema.xml:2" in out
    assert "真实列A" in out
    # Must exclude prose .md survey docs by default
    assert "a_docs/doc_0.md" not in out
    # Must survive even a tight 1500-char downstream truncation (interleaved near front, not buried at tail)
    assert "z_cfg/schema.xml:2" in out[:1500]
    # Explicit path_glob targeting .md still works when intentionally requested
    md_out = toolkit.search_code("GridOwnerKey", scope="all", path_glob="*.md", context_lines=1)
    assert "a_docs/doc_0.md" in md_out


def test_search_code_emits_explicit_truncation_hint_when_clamped(tmp_path: Path):
    """When context_lines exceeds cap (5) or ends mid-block before EOF, search_code must emit
    an explicit truncation warning guiding the caller to read_code_lines."""
    (tmp_path / "src").mkdir(parents=True)
    body = "\n".join(
        [
            "class Svc {",
            "  boolean checkFlag(String id) {",
            "    if (id == null)",
            "    {",
            "      return false;",
            "    }",
            "    if (id.isEmpty())",
            "    {",
            "      return false;",
            "    }",
            "    return true;",
            "  }",
            "}",
        ]
    )
    (tmp_path / "src" / "Svc.java").write_text(body + "\n", encoding="utf-8")
    repo_index = RepoIndex(str(tmp_path))
    graph_store = GraphStore(str(tmp_path), repo_index=repo_index)
    ledger = SourceLedger(str(tmp_path), str(tmp_path), repo_index=repo_index, graph_store=graph_store)
    toolkit = LocalCodeGraphToolkit(
        project_root=str(tmp_path),
        client_root=str(tmp_path),
        repo_index=repo_index,
        graph_store=graph_store,
        ledger=ledger,
    )
    out = toolkit.search_code("checkFlag", scope="backend", context_lines=10)
    assert "已截断" in out
    assert "read_code_lines('src/Svc.java'" in out


