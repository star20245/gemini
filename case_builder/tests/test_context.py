"""Tests for context layer: ProjectConfig, ProjectRule, DictCatalog, and ContextBuilder."""
from __future__ import annotations

import json
from pathlib import Path

from case_builder.config import PipelineConfig, load_project_config
from case_builder.context import (
    ContextBuilder,
    DictCatalog,
    ProjectRule,
    format_rules_prompt,
    load_catalog,
    load_rules,
    match_rules,
)


def test_project_config_and_rules_isolation(tmp_path: Path):
    (tmp_path / ".casebuilder.yml").write_text(
        "version: 1\nrouting:\n  gateway_prefixes:\n    - /custom-gw\n",
        encoding="utf-8",
    )
    cfg, src = load_project_config(str(tmp_path))
    assert src is not None
    assert "/custom-gw" in cfg.routing.gateway_prefixes
    assert cfg.fingerprint() != ""

    rules_dir = tmp_path / ".casebuilder"
    rules_dir.mkdir()
    (rules_dir / "rules.yml").write_text(
        "- id: w_java_only\n  role: writer\n  when: { ext: ['.java'], regex: 'Transactional' }\n  text: '关注事务回滚边界'\n"
        "- id: j_scope\n  role: judge\n  when: { scope: '/orders' }\n  text: '订单状态枚举由后端控制'\n",
        encoding="utf-8",
    )
    user_dir = tmp_path / "fake_home_rules"
    user_dir.mkdir()
    (user_dir / "shared.yml").write_text(
        "- id: shared_no_cond\n  role: writer\n  text: 'should be skipped'\n"
        "- id: shared_ok\n  role: writer\n  when: { ext: ['.tsx'] }\n  text: 'React rule'\n",
        encoding="utf-8",
    )

    loaded_with_user = load_rules(str(tmp_path), include_user_rules=True, user_rules_dir=user_dir)
    ids = {r.id for r in loaded_with_user}
    assert "w_java_only" in ids and "shared_ok" in ids and "shared_no_cond" not in ids

    loaded_isolated = load_rules(str(tmp_path), include_user_rules=False, user_rules_dir=user_dir)
    assert {r.id for r in loaded_isolated} == {"w_java_only", "j_scope"}

    m_writer = match_rules(loaded_isolated, role="writer", files=["OrderService.java"], source_corpus="@Transactional void save()")
    assert [r.id for r in m_writer] == ["w_java_only"]
    assert "w_java_only" in format_rules_prompt(m_writer, role="writer")

    # Non-matching regex -> zero characters injected
    assert match_rules(loaded_isolated, role="writer", files=["OrderService.java"], source_corpus="void save()") == []


def test_catalog_static_and_snapshot_loading(tmp_path: Path):
    (tmp_path / "StatusEnum.java").write_text(
        'public enum StatusEnum { ACTIVE("1", "启用"), DISABLED("0", "停用"); }',
        encoding="utf-8",
    )
    snap = tmp_path / "context.json"
    snap.write_text(
        json.dumps({
            "dictionaries": {"ORDER_TYPE": [{"value": "A", "label": "普通订单"}]},
            "menus": [{"menu_id": "1", "menu_name": "订单中心", "children": [{"menu_id": "2", "menu_name": "订单列表", "url": "/orders"}]}],
            "roles": [{"role_name": "订单管理员", "target_menus": ["/orders"]}],
        }),
        encoding="utf-8",
    )
    cat: DictCatalog = load_catalog(str(tmp_path), context_file=str(snap))
    assert cat.get("STATUS") is not None
    assert cat.get("ORDER_TYPE") is not None
    assert cat.resolve_menu_breadcrumb("/orders") == "订单中心 > 订单列表"
    assert cat.resolve_roles_for_entry("/orders") == ["订单管理员"]


def test_context_builder_end_to_end_on_generic_repo(tmp_path: Path):
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "src" / "pages" / "OrdersPage.tsx").write_text(
        "import axios from 'axios';\nexport default function OrdersPage() { axios.post('/api/orders/create'); return null; }\n",
        encoding="utf-8",
    )
    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    entries = builder.scan_entries()
    assert len(entries) == 1
    from case_builder.agent.prompts import render_stage1_user_prompt
    facts = builder.extract_page_facts(entries[0])
    scope = builder.project_unit(facts, is_unit_scoped=False)
    assert facts.entry.route_path == "/OrdersPage"
    assert len(facts.network_calls) == 1
    assert "/api/orders/create" in render_stage1_user_prompt(scope)


def _make_slice(route_id: str, method: str, path: str, ctrl_file: str, ctrl_line: int, call_tree: list, matched: bool = True):
    from case_builder.workspace import BackendSlice
    return BackendSlice(
        route_id=route_id,
        route_name=f"{method} {path}",
        route_method=method,
        route_path=path,
        controller_file=ctrl_file,
        controller_line=ctrl_line,
        call_tree=call_tree,
        matched=matched,
    )


def _make_node(depth: int, kind: str, name: str, file_path: str, start_line: int, end_line: int, code_snippet: str = ""):
    from case_builder.workspace import CallTreeNode
    return CallTreeNode(
        node_id=f"{file_path}:{start_line}:{name}",
        depth=depth, kind=kind, name=name,
        file_path=file_path, start_line=start_line, end_line=end_line,
        code_snippet=code_snippet,
    )


def test_chain_grouping_and_dual_channel_frontend_callsites(tmp_path: Path):
    """Issue #7 (1): Separate chains per endpoint; Channel A skips import lines; Channel B uses source_line directly."""
    from case_builder.frontend.models import NetworkCall, SourceBlockSpec, UIRules

    (tmp_path / "src" / "views").mkdir(parents=True)
    view_f = tmp_path / "src" / "views" / "DeptPage.tsx"
    view_f.write_text(
        "import { deleteDept, listDepts } from '@/api/dept';\n"
        "export function DeptPage() {\n"
        "  const onLoad = () => listDepts({});\n"
        "  const onDelete = (id: string) => deleteDept(id);\n"
        "  return null;\n"
        "}\n",
        encoding="utf-8",
    )
    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))

    s_list = _make_slice(
        "r_list", "GET", "/api/dept/list", "DeptController.java", 10,
        [_make_node(0, "method", "list", "DeptController.java", 10, 18, "public List list() { return repo.findAll(); }")],
    )
    s_del = _make_slice(
        "r_del", "POST", "/api/dept/delete", "DeptController.java", 60,
        [_make_node(0, "method", "delete", "DeptController.java", 60, 70, "public void delete(Long id) { svc.remove(id); }")],
    )
    calls = [
        # Channel A: static callee_name lookup in source_blocks (must skip line 1 import and hit line 4)
        NetworkCall(method="POST", path="/api/dept/delete", callee_name="deleteDept", api_file="src/api/dept.ts", source="static"),
        # Channel B: codegraph cross-tier direct source_line
        NetworkCall(method="GET", path="/api/dept/list", callee_name="onLoad", api_file="src/views/DeptPage.tsx", source_line=3, source="codegraph"),
    ]
    ui_rules = UIRules(source_blocks=[SourceBlockSpec(rel_path="src/views/DeptPage.tsx", start_line=1, end_line=6)])

    formatted, ranges, _, _ = builder.formatter.format_backend_slices_detailed([s_list, s_del], network_calls=calls, ui_rules=ui_rules)
    # Write endpoint (delete) prioritized as 链路 1 before read endpoint (list) as 链路 2
    assert "#### 链路 1：`POST /api/dept/delete`" in formatted
    assert "#### 链路 2：`GET /api/dept/list`" in formatted
    assert formatted.index("链路 1：`POST /api/dept/delete`") < formatted.index("链路 2：`GET /api/dept/list`")
    # Channel A skips import line 1 and tags real call line 4
    assert "`src/views/DeptPage.tsx:4` (`deleteDept`)" in formatted
    assert "`src/views/DeptPage.tsx:1`" not in formatted
    # Channel B tags direct cross-tier source_line 3
    assert "`src/views/DeptPage.tsx:3` (`onLoad`)" in formatted
    assert ranges["DeptController.java"] == [(60, 70), (10, 18)]


def test_shared_snippets_extracted_once_and_recorded_in_ranges(tmp_path: Path):
    """Issue #7 (2): Snippets referenced by >=2 chains are hoisted to 4.9 and inlined only once."""
    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    shared_xml = _make_node(2, "sql_mapper", "SysDeptMapper.xml", "mapper/SysDeptMapper.xml", 1, 40, "<mapper namespace='SysDept'>SHARED_SQL_BODY</mapper>")
    shared_svc = _make_node(1, "method", "checkDeptExists", "DeptValidator.java", 15, 30, "void checkDeptExists(Long id) { /* SHARED_VALIDATOR */ }")
    s1 = _make_slice("r1", "POST", "/dept/save", "DeptController.java", 10, [
        _make_node(0, "method", "save", "DeptController.java", 10, 20, "void save() {}"),
        shared_svc,
        shared_xml,
    ])
    s2 = _make_slice("r2", "DELETE", "/dept/delete", "DeptController.java", 80, [
        _make_node(0, "method", "delete", "DeptController.java", 80, 90, "void delete() {}"),
        shared_svc,
        shared_xml,
    ])

    formatted, ranges, _, _ = builder.formatter.format_backend_slices_detailed([s1, s2])
    assert "### 4.9 跨链路共享后端片段" in formatted
    assert formatted.count("SHARED_SQL_BODY") == 1
    assert formatted.count("SHARED_VALIDATOR") == 1
    assert formatted.count("共享片段·见 4.9") == 4
    assert "复用共享片段:" in formatted
    assert ranges["mapper/SysDeptMapper.xml"] == [(1, 40)]
    assert ranges["DeptValidator.java"] == [(15, 30)]


def test_round_robin_budget_prevents_write_starvation_by_huge_query(tmp_path: Path):
    """Issue #7 (3): Huge read query (>18K) cannot starve write endpoint depth=0/depth=1 core code."""
    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    builder.formatter.max_backend_slice_chars = 6000
    builder.formatter.max_single_snippet_chars = 2500

    # Huge read-only query slice with big depth=0, depth=1, and multiple depth=2/XML snippets (>10K total)
    huge_query = _make_slice("r_q", "GET", "/orders/queryList", "OrderController.java", 10, [
        _make_node(0, "method", "queryList", "OrderController.java", 10, 40, "public Page queryList() {\n" + ("// q0\n" * 200) + "}"),
        _make_node(1, "method", "searchOrders", "OrderQueryService.java", 1, 80, "public Page searchOrders() {\n" + ("// q1\n" * 300) + "}"),
        _make_node(2, "sql_mapper", "OrderMapper.xml", "mapper/OrderMapper.xml", 1, 200, "<select id='q'>\n" + ("SELECT col FROM t_order;\n" * 150) + "</select>"),
    ])
    write_delete = _make_slice("r_d", "DELETE", "/orders/delete", "OrderController.java", 120, [
        _make_node(0, "method", "deleteOrder", "OrderController.java", 120, 135, "public void deleteOrder(Long id) { orderSvc.remove(id); }"),
        _make_node(1, "method", "remove", "OrderWriteService.java", 50, 70, "public void remove(Long id) { if (locked) throw new BizException(); }"),
    ])

    formatted, ranges, _, _ = builder.formatter.format_backend_slices_detailed([huge_query, write_delete])
    # Write endpoint depth=0 and depth=1 MUST both be inlined despite huge_query coming first in input
    assert "#### `deleteOrder` (OrderController.java:120-135)" in formatted
    assert "#### `remove` (OrderWriteService.java:50-70)" in formatted
    assert "OrderWriteService.java" in ranges
    # Huge XML mapper at depth=2 should be starved/omitted rather than starving write core
    assert "mapper/OrderMapper.xml" not in ranges
    assert "仅索引·未内联源码·严禁直接引用" in formatted


def test_intra_chain_merge_isolation_and_controller_survival(tmp_path: Path):
    """Issue #7 (4): Adjacent methods (<=30 lines) across different chains do not merge; audit.py survival passes."""
    from case_builder.audit import _evaluate_controller_survival

    ctrl = tmp_path / "DeptController.java"
    ctrl.write_text("\n".join(f"// line {i}" for i in range(1, 51)) + "\n", encoding="utf-8")
    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))

    # save (L5-15) and delete (L20-30) are only 4 lines apart in the same file, but belong to different chains
    s_save = _make_slice("r_save", "POST", "/dept/save", "DeptController.java", 5, [
        _make_node(0, "method", "save", "DeptController.java", 5, 15, "void save() { /* save */ }"),
    ])
    s_del = _make_slice("r_del", "POST", "/dept/delete", "DeptController.java", 20, [
        _make_node(0, "method", "delete", "DeptController.java", 20, 30, "void delete() { /* delete */ }"),
    ])

    # Single-arg call (as used by AuditRunner)
    formatted, ranges, _, _ = builder.formatter.format_backend_slices_detailed([s_save, s_del])
    assert "#### `save` (DeptController.java:5-15)" in formatted
    assert "#### `delete` (DeptController.java:20-30)" in formatted
    assert "save, delete" not in formatted
    assert ranges["DeptController.java"] == [(5, 15), (20, 30)]

    has_ctrl, survived = _evaluate_controller_survival([s_save, s_del], formatted)
    assert has_ctrl is True and survived is True


def test_shared_write_validator_prioritized_over_read_depth1(tmp_path: Path):
    """Shared depth<=1 non-XML validator used by write endpoints must not be starved by huge read depth=1."""
    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    builder.formatter.max_backend_slice_chars = 1800
    builder.formatter.max_single_snippet_chars = 1600

    shared_val = _make_node(
        1, "method", "validateAndSave", "DeptService.java", 40, 65,
        "public void validateAndSave(Dept d) { if (d.name == null) throw new BizException(); }",
    )
    s_save = _make_slice("r_save", "POST", "/dept/save", "DeptController.java", 10, [
        _make_node(0, "method", "save", "DeptController.java", 10, 16, "void save(Dept d) { svc.validateAndSave(d); }"),
        shared_val,
    ])
    s_upd = _make_slice("r_upd", "PUT", "/dept/update", "DeptController.java", 30, [
        _make_node(0, "method", "update", "DeptController.java", 30, 36, "void update(Dept d) { svc.validateAndSave(d); }"),
        shared_val,
    ])
    s_query = _make_slice("r_q", "GET", "/dept/queryList", "DeptController.java", 80, [
        _make_node(0, "method", "queryList", "DeptController.java", 80, 90, "Page queryList() { return querySvc.search(); }"),
        _make_node(1, "method", "searchHuge", "DeptQueryService.java", 1, 80, "Page searchHuge() {\n" + ("// huge read\n" * 180) + "}"),
    ])

    formatted, ranges, _, _ = builder.formatter.format_backend_slices_detailed([s_query, s_save, s_upd])
    # Shared depth=1 validator MUST be inlined in 4.9 while huge read depth=1 is starved
    assert "#### `validateAndSave` (DeptService.java:40-65)" in formatted
    assert "DeptService.java" in ranges
    assert "DeptQueryService.java" not in ranges


def test_shared_pointer_survives_call_tree_truncation_and_multiline_import_skipped(tmp_path: Path):
    """Shared pointers to 4.9 survive per-chain tree truncation; multi-line imports are skipped in callsite scan."""
    from case_builder.frontend.models import NetworkCall, SourceBlockSpec, UIRules

    (tmp_path / "src" / "views").mkdir(parents=True)
    (tmp_path / "src" / "views" / "MultiImport.tsx").write_text(
        "import {\n"
        "  deleteDept,\n"
        "  saveDept,\n"
        "} from '@/api/dept';\n"
        "export function MultiImport() {\n"
        "  const onDel = (id: string) => deleteDept(id);\n"
        "  return null;\n"
        "}\n",
        encoding="utf-8",
    )
    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))

    shared_xml = _make_node(2, "sql_mapper", "DeptMapper.xml", "mapper/DeptMapper.xml", 1, 30, "<mapper>SHARED_XML</mapper>")
    # Create 25 matched chains so per_chain_tree_cap drops to 2 and remaining_tree_lines exhausts before later chains
    slices = []
    for i in range(25):
        slices.append(_make_slice(f"r_{i}", "POST", f"/dept/op{i}", f"Ctrl{i}.java", 1, [
            _make_node(0, "method", f"op{i}", f"Ctrl{i}.java", 1, 5, f"void op{i}() {{}}"),
            _make_node(1, "method", f"svc{i}", f"Svc{i}.java", 1, 5, f"void svc{i}() {{}}"),
            shared_xml,
        ]))
    # Chain 0 also has a multi-line import callsite test
    calls = [NetworkCall(method="POST", path="/dept/op0", callee_name="deleteDept", api_file="src/api/dept.ts", source="static")]
    ui_rules = UIRules(source_blocks=[SourceBlockSpec(rel_path="src/views/MultiImport.tsx", start_line=1, end_line=8)])

    formatted, _, _, _ = builder.formatter.format_backend_slices_detailed(slices, network_calls=calls, ui_rules=ui_rules)
    # 1. Multi-line import line 2 MUST be skipped; real callsite line 6 MUST be tagged
    assert "`src/views/MultiImport.tsx:6` (`deleteDept`)" in formatted
    assert "`src/views/MultiImport.tsx:2`" not in formatted
    # 2. All 25 chains MUST keep their '- 复用共享片段: `mapper/DeptMapper.xml:1-30` (见 4.9 节)' pointer even when call tree is truncated
    assert formatted.count("- 复用共享片段: `mapper/DeptMapper.xml:1-30` (见 4.9 节)") == 25


def test_executable_methods_prioritized_over_dto_and_unit_context_isolation(tmp_path: Path):
    """S0 fact index stays compact, deep executable methods beat DTO classes, and build_unit_context isolates slices."""
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "src" / "pages" / "LibPage.tsx").write_text("export default function LibPage() { return null; }\n", encoding="utf-8")
    (tmp_path / "src" / "pages" / "TreeComp.tsx").write_text("export function TreeComp() { return null; }\n", encoding="utf-8")

    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    builder.formatter.max_backend_slice_chars = 650
    builder.formatter.max_single_snippet_chars = 1500

    s_move = _make_slice("r1", "POST", "/lib/moveFile", "LibCtrl.java", 10, [
        _make_node(0, "method", "moveFile", "LibCtrl.java", 10, 15, "void moveFile() {}"),
        _make_node(1, "class", "MoveFileDto", "dto/MoveFileDto.java", 1, 30, "class MoveFileDto {\n" + ("  String x;\n" * 40) + "}"),
        _make_node(1, "method", "moveFileSvc", "LibService.java", 20, 30, "void moveFileSvc() { /* svc */ }"),
        _make_node(3, "method", "execute", "action/MoveAction.java", 5, 25, "void execute() { /* leaf */ }"),
    ])
    s_tree = _make_slice("r2", "POST", "/tree/queryList", "TreeCtrl.java", 1, [
        _make_node(0, "method", "queryList", "TreeCtrl.java", 1, 10, "void queryList() {}"),
    ])

    formatted, ranges, _, _ = builder.formatter.format_backend_slices_detailed([s_move, s_tree])
    assert "LibService.java" in ranges
    assert "action/MoveAction.java" in ranges
    assert "dto/MoveFileDto.java" not in ranges
    chain1 = formatted.split("#### 链路 2：")[0]
    assert "action/MoveAction.java" in chain1

    from case_builder.agent.prompts import render_stage1_user_prompt
    from case_builder.entities import BehaviorUnitPlan

    entry = builder.scan_entries()[0]
    facts = builder.extract_page_facts(entry)
    facts.backend_slices = [s_move, s_tree]
    fact_idx = builder.projector.build_lightweight_fact_index(facts)
    assert "MoveAction.java:execute" in fact_idx
    assert "class MoveFileDto" not in fact_idx

    route_index = builder.projector.build_route_index(facts)
    move_rid = next(rid for rid, sl in route_index.items() if sl.route_path == "/lib/moveFile")
    u_scope = builder.project_unit(
        facts,
        BehaviorUnitPlan(
            unit_id="U1",
            unit_name="文件移动",
            route_ids=[move_rid],
            frontend_files=["src/pages/LibPage.tsx"],
            frontend_focus="移动弹窗",
        ),
        is_unit_scoped=True,
        shared_context="klLibId 必填",
        sibling_summary="U2:目录查询",
    )
    assert len(u_scope.backend_slices) == 1
    assert u_scope.backend_slices[0].route_path == "/lib/moveFile"
    rendered = render_stage1_user_prompt(u_scope)
    assert "业务动作单元 U1：文件移动" in rendered
    assert "klLibId 必填" in rendered


def test_s0_fact_index_filters_helpers_scans_full_callsites_and_splits_heavy_unit(tmp_path):
    from case_builder.entities import BehaviorUnitPlan, PageBehaviorPlan

    big_vue_lines = [
        '<template><div><el-dialog title="过期复核"></el-dialog></div></template>',
        "<script>",
        "import { submitExpireReview } from '@/api/expireApis'",
        "export default {",
        "  methods: {",
    ]
    big_vue_lines.extend(["    // pad line" for _ in range(220)])
    big_vue_lines.extend([
        "    handleExpireSubmit() {",
        "      return submitExpireReview(this.form)",
        "    }",
        "  }",
        "}",
        "</script>",
    ])
    comp = tmp_path / "src" / "views" / "BigExpire.vue"
    comp.parent.mkdir(parents=True, exist_ok=True)
    comp.write_text("\n".join(big_vue_lines), encoding="utf-8")
    (tmp_path / ".casebuilder.yml").write_text("version: 1\nrouting:\n  strip_suffixes: ['.do']\n", encoding="utf-8")

    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False, framework="vue"))
    s_expire = _make_slice("r_exp", "POST", "/libFile/expire/queryPage", "ExpireCtrl.java", 10, [
        _make_node(0, "method", "queryPage", "ExpireCtrl.java", 10, 20, "void queryPage() {}"),
        _make_node(2, "method", "queryPage", "ExpireService.java", 40, 70, "void queryPage() { " + ("/* core business logic */ " * 15) + "}"),
        _make_node(3, "method", "firstString", "ExpireService.java", 90, 95, "String firstString() { return \"\"; }"),
    ])
    leaf = builder.projector.select_representative_leaf(s_expire)
    assert leaf is not None and leaf.name == "queryPage"

    # Simulate truncated source_block ending at line 30 while callsite is at line 227
    from case_builder.frontend import NetworkCall, UIRules
    from case_builder.frontend.models import SourceBlockSpec
    ui = UIRules(
        aggregated_components=["src/views/BigExpire.vue"],
        source_blocks=[SourceBlockSpec(title="主文件", rel_path="src/views/BigExpire.vue", start_line=1, end_line=30)],
    )
    calls = [NetworkCall(method="POST", path="/libFile/expire/queryPage.do", callee_name="handleExpireSubmit")]
    ptrs = builder.formatter.find_frontend_callsites(s_expire, calls, ui)
    assert any("BigExpire.vue:22" in p for p in ptrs), ptrs

    # PathNormalizer strips .do suffix so locked skeleton marks it as 源码实证 (not 契约推演)
    skel = builder.formatter.format_locked_skeleton(calls, [s_expire])
    assert "[源码实证]" in skel and "[契约推演]" not in skel

    outline = builder.client_adapter.extract_component_outline(builder.client_root, "src/views/BigExpire.vue")
    assert "过期复核" in outline and "handleExpireSubmit" in outline

    # Heavy unit (>6 routes) splits when total units < max_units
    from case_builder.context.models import PageFacts
    from case_builder.frontend import ClientEntry
    facts = PageFacts(
        entry=ClientEntry(entry_id="e1", entry_title="大页", route_path="/big", component_path="src/views/BigExpire.vue"),
        ui_rules=ui,
        network_calls=[],
        backend_slices=[_make_slice(f"r{i}", "POST", f"/api/op{i}", "Ctrl.java", i + 1, []) for i in range(12)],
    )
    heavy_plan = PageBehaviorPlan(
        page_summary="测试",
        shared_context="ctx",
        units=[
            BehaviorUnitPlan(unit_id="U1", unit_name="重单元", route_ids=[f"R{i:02d}" for i in range(1, 11)]),
            BehaviorUnitPlan(unit_id="U2", unit_name="轻单元", route_ids=["R11", "R12"]),
        ],
    )
    from case_builder.agent.planner import ProgressivePlanner
    reconciled = ProgressivePlanner.reconcile_behavior_plan(heavy_plan, facts)
    assert reconciled is not None
    assert len(reconciled.units) == 3
    assert all(len(u.route_ids) <= 6 for u in reconciled.units)


def test_progressive_restful_isolation_method_preservation_and_cluster_gate(tmp_path: Path):
    """RESTful prefix paths never bleed across units, same-path different-method routes never collide, and 1-cluster<=6 stays single-pass."""
    from case_builder.agent.runner import FeatureInvestigator
    from case_builder.context.models import PageFacts
    from case_builder.frontend import ClientEntry, NetworkCall, UIRules
    from case_builder.frontend.models import SourceBlockSpec
    from case_builder.entities import BehaviorUnitPlan, PageBehaviorPlan

    comp = tmp_path / "src" / "views" / "Plans.vue"
    comp.parent.mkdir(parents=True, exist_ok=True)
    comp.write_text(
        "<template><div/></template>\n<script>\nexport default {\n  methods: {\n"
        "    createPlan() { return apiCreatePlan(); },\n"
        "    deletePlan() { return apiDeletePlan(); },\n"
        "  }\n}\n</script>\n",
        encoding="utf-8",
    )
    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False, framework="vue"))
    ui = UIRules(
        aggregated_components=["src/views/Plans.vue"],
        source_blocks=[SourceBlockSpec(title="主文件", rel_path="src/views/Plans.vue", start_line=1, end_line=10)],
    )
    s_create = _make_slice("r_create", "POST", "/kbHealth/plans", "PlanCtrl.java", 10, [])
    s_update = _make_slice("r_update", "PUT", "/kbHealth/plans", "PlanCtrl.java", 20, [])
    s_delete = _make_slice("r_delete", "POST", "/kbHealth/plans/{id}/delete", "PlanCtrl.java", 30, [])
    s_list = _make_slice("r_list", "GET", "/kbHealth/plans/list", "PlanCtrl.java", 40, [])
    calls = [
        NetworkCall(method="POST", path="/kbHealth/plans", callee_name="apiCreatePlan"),
        NetworkCall(method="PUT", path="/kbHealth/plans", callee_name="apiUpdatePlan"),
        NetworkCall(method="POST", path="/kbHealth/plans/{id}/delete", callee_name="apiDeletePlan"),
        NetworkCall(method="GET", path="/kbHealth/plans/list", callee_name="apiListPlans"),
    ]

    # 1. _find_frontend_callsites must NOT leak apiCreatePlan (/kbHealth/plans) onto /kbHealth/plans/{id}/delete
    del_ptrs = builder.formatter.find_frontend_callsites(s_delete, calls, ui)
    assert any("apiDeletePlan" in p for p in del_ptrs), del_ptrs
    assert not any("apiCreatePlan" in p for p in del_ptrs), del_ptrs

    # 2. reconcile_behavior_plan preserves BOTH POST /kbHealth/plans and PUT /kbHealth/plans without collision
    facts = PageFacts(
        entry=ClientEntry(entry_id="e1", entry_title="方案", route_path="/plans", component_path="src/views/Plans.vue"),
        ui_rules=ui,
        network_calls=calls,
        backend_slices=[s_create, s_update, s_delete, s_list],
    )
    route_index = builder.projector.build_route_index(facts)
    rid_by_ep = {(s.route_method, s.route_path): rid for rid, s in route_index.items()}
    plan = PageBehaviorPlan(
        page_summary="方案管理",
        shared_context="共享状态",
        units=[
            BehaviorUnitPlan(
                unit_id="U1",
                unit_name="新建与修改",
                route_ids=[rid_by_ep[("POST", "/kbHealth/plans")], rid_by_ep[("PUT", "/kbHealth/plans")]],
            ),
            BehaviorUnitPlan(
                unit_id="U2",
                unit_name="列表与删除",
                route_ids=[rid_by_ep[("GET", "/kbHealth/plans/list")], rid_by_ep[("POST", "/kbHealth/plans/{id}/delete")]],
            ),
        ],
    )
    from case_builder.agent.planner import ProgressivePlanner
    rec = ProgressivePlanner.reconcile_behavior_plan(plan, facts, route_index=route_index)
    assert rec is not None
    all_assigned = [r for u in rec.units for r in u.route_paths]
    assert "POST /kbHealth/plans" in all_assigned
    assert "PUT /kbHealth/plans" in all_assigned
    assert len(all_assigned) == 4

    # 3. project_unit isolates U2 so POST /kbHealth/plans NEVER leaks into U2
    u2_scope = builder.project_unit(
        facts,
        BehaviorUnitPlan(unit_id="U2", unit_name="列表与删除", route_ids=rec.units[1].route_ids, frontend_files=["src/views/Plans.vue"]),
        is_unit_scoped=True,
    )
    u2_endpoints = {(s.route_method, s.route_path) for s in u2_scope.backend_slices}
    assert u2_endpoints == {("GET", "/kbHealth/plans/list"), ("POST", "/kbHealth/plans/{id}/delete")}, u2_endpoints

    # 4. S0 structural cluster gate: 6 routes in 1 single controller does NOT decompose; 6 routes across 2 controllers DOES
    inv = FeatureInvestigator(None, max_steps=3, semantic_critic="off")
    facts_single_6 = PageFacts(
        entry=facts.entry, ui_rules=ui, network_calls=[],
        backend_slices=[_make_slice(f"s{i}", "POST", f"/single/op{i}", "SingleCtrl.java", i + 1, []) for i in range(6)],
    )
    assert not inv._should_decompose(facts_single_6, builder)

    facts_dual_6 = PageFacts(
        entry=facts.entry, ui_rules=ui, network_calls=[],
        backend_slices=[
            _make_slice(f"d{i}", "POST", f"/dual/op{i}", "CtrlA.java" if i < 3 else "CtrlB.java", i + 1, [])
            for i in range(6)
        ],
    )
    assert inv._should_decompose(facts_dual_6, builder)

    # 5. Range-based dynamic backend budget scales smoothly with executable snippet volume and respects floor/ceiling
    small_budget = builder.projector.estimate_dynamic_backend_budget([s_create], ceiling=32_000)
    assert small_budget == builder.formatter.max_backend_slice_chars
    big_slices = [
        _make_slice(f"big{i}", "POST", f"/big/op{i}", "BigCtrl.java", 10, [
            _make_node(2, "method", f"exec{i}", f"BigSvc{i}.java", 10, 120, "x" * 3500),
        ])
        for i in range(6)
    ]
    big_budget = builder.projector.estimate_dynamic_backend_budget(big_slices, ceiling=32_000)
    assert builder.formatter.max_backend_slice_chars < big_budget <= 32_000


def test_fact_clusters_use_normalized_paths_and_compact_module_labels(tmp_path: Path):
    """Same-basename route files (Next.js route.ts / FastAPI views.py) must not collide in compute_fact_clusters."""
    from case_builder.context.models import PageFacts
    from case_builder.frontend import ClientEntry, UIRules

    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    s_orders = _make_slice("r1", "POST", "/orders/create", "app/api/orders/route.ts", 10, [
        _make_node(0, "function", "POST", "app/api/orders/route.ts", 10, 20, "export async function POST() {}"),
    ])
    s_users = _make_slice("r2", "GET", "/users/list", "app/api/users/route.ts", 5, [
        _make_node(0, "function", "GET", "app/api/users/route.ts", 5, 15, "export async function GET() {}"),
    ])
    facts = PageFacts(
        entry=ClientEntry(entry_id="e1", entry_title="工作台", route_path="/home", component_path="src/pages/Home.tsx"),
        ui_rules=UIRules(),
        network_calls=[],
        backend_slices=[s_orders, s_users],
    )
    clusters = builder.projector.compute_fact_clusters(facts)
    assert len(clusters) == 2
    assert ("src/pages/Home.tsx", "app/api/orders/route.ts") in clusters
    assert ("src/pages/Home.tsx", "app/api/users/route.ts") in clusters

    fact_idx = builder.projector.build_lightweight_fact_index(facts)
    assert "`orders/route.ts`" in fact_idx
    assert "`users/route.ts`" in fact_idx
    assert "后端模块预聚簇" in fact_idx


def test_representative_leaf_two_tier_vs_three_tier_and_api_file_deprioritization(tmp_path: Path):
    """Linear depth + volume scoring works for 2-tier stacks; callsite scan deprioritizes matched api_file; cross-lang VO noise filtered."""
    from case_builder.frontend.models import NetworkCall, SourceBlockSpec, UIRules

    (tmp_path / "src" / "services").mkdir(parents=True)
    (tmp_path / "src" / "views").mkdir(parents=True)
    # Non-/api/ directory API definition module vs real view component
    (tmp_path / "src" / "services" / "orderClient.ts").write_text(
        "export function submitOrder(p: any) { return fetch('/orders/create', { method: 'POST', body: p }); }\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "OrderView.tsx").write_text(
        "import { submitOrder } from '../services/orderClient';\n"
        "export function OrderView() { return submitOrder({}); }\n",
        encoding="utf-8",
    )
    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))

    # 2-tier stack: rich depth=1 service beats thin depth=2 utility helper
    s_two_tier = _make_slice("r_py", "POST", "/orders/create", "orders/views.py", 10, [
        _make_node(0, "function", "create_order_view", "orders/views.py", 10, 18, "def create_order_view(req): return create_order(req)"),
        _make_node(1, "function", "create_order", "orders/order_service.py", 1, 35, "def create_order(req):\n" + ("    # validate & persist order\n" * 18)),
        _make_node(2, "function", "format_ts", "common/time_util.py", 1, 4, "def format_ts(dt): return dt.isoformat()"),
    ])
    leaf = builder.projector.select_representative_leaf(s_two_tier)
    assert leaf is not None and leaf.name == "create_order"

    # find_frontend_callsites prefers OrderView.tsx over matched_calls api_file (src/services/orderClient.ts)
    ui = UIRules(source_blocks=[
        SourceBlockSpec(rel_path="src/services/orderClient.ts", start_line=1, end_line=1),
        SourceBlockSpec(rel_path="src/views/OrderView.tsx", start_line=1, end_line=2),
    ])
    calls = [NetworkCall(method="POST", path="/orders/create", callee_name="submitOrder", api_file="src/services/orderClient.ts")]
    ptrs = builder.formatter.find_frontend_callsites(s_two_tier, calls, ui)
    assert ptrs and ptrs[0].startswith("`src/views/OrderView.tsx:2`"), ptrs


def test_unit_scope_structured_gap_counters(tmp_path: Path):
    """format_backend_slices_detailed and project_unit track unread_index_count & truncated_snippet_count."""
    from case_builder.context.models import PageFacts
    from case_builder.entities import BehaviorUnitPlan
    from case_builder.frontend import ClientEntry, UIRules

    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    builder.formatter.max_backend_slice_chars = 600
    builder.formatter.max_single_snippet_chars = 200

    s_big = _make_slice("r1", "POST", "/orders/save", "OrderCtrl.java", 10, [
        _make_node(0, "method", "save", "OrderCtrl.java", 10, 40, "void save() {\n" + ("// line\n" * 50) + "}"),
        _make_node(1, "method", "persist", "OrderSvc.java", 1, 60, "void persist() {\n" + ("// persist\n" * 60) + "}"),
        _make_node(2, "sql_mapper", "OrderMapper.xml", "mapper/OrderMapper.xml", 1, 100, "<select>" + ("SELECT 1;\n" * 60) + "</select>"),
    ])

    facts = PageFacts(
        entry=ClientEntry(entry_id="e1", entry_title="订单", route_path="/orders", component_path="src/Orders.vue"),
        ui_rules=UIRules(),
        network_calls=[],
        backend_slices=[s_big],
    )
    _, _, unread_cnt, trunc_cnt = builder.formatter.format_backend_slices_detailed([s_big], max_slice_chars=500)
    assert unread_cnt >= 1
    assert trunc_cnt >= 2

    u_scope = builder.project_unit(
        facts,
        BehaviorUnitPlan(unit_id="U1", unit_name="保存", route_ids=["R01"], frontend_files=[]),
        is_unit_scoped=True,
    )
    assert u_scope.truncated_snippet_count >= 1


def test_unit_context_projects_unresolved_api_imports_and_warns_on_empty_fallback(tmp_path: Path, caplog):
    """project_unit filters unresolved_api_imports by unit frontend usage and logs warning on empty-slice fallback."""
    import logging
    from case_builder.agent.prompts import render_stage1_user_prompt
    from case_builder.context.models import PageFacts
    from case_builder.entities import BehaviorUnitPlan
    from case_builder.frontend import ClientEntry, UIRules
    from case_builder.frontend.models import SourceBlockSpec

    (tmp_path / "src" / "views").mkdir(parents=True)
    (tmp_path / "src" / "views" / "OrderPanel.vue").write_text(
        "<script>import { submitOrder } from '@/api/order'; export default { methods: { go() { submitOrder(); } } }</script>\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "ReportModal.vue").write_text(
        "<script>import { exportReport } from '@/api/report'; export default { methods: { exp() { exportReport(); } } }</script>\n",
        encoding="utf-8",
    )
    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False, framework="vue"))
    s_order = _make_slice("r1", "POST", "/orders/submit", "OrderCtrl.java", 10, [])
    ui = UIRules(
        aggregated_components=["src/views/ReportModal.vue"],
        source_blocks=[
            SourceBlockSpec(
                rel_path="src/views/OrderPanel.vue",
                start_line=1,
                end_line=1,
                rendered_snippet="### 组件脚本 (src/views/OrderPanel.vue)\n```javascript\nsubmitOrder()\n```",
            ),
            SourceBlockSpec(
                rel_path="src/views/ReportModal.vue",
                start_line=1,
                end_line=1,
                rendered_snippet="### 组件脚本 (src/views/ReportModal.vue)\n```javascript\nexportReport()\n```",
            ),
        ],
        raw_snippets=[
            "### 组件脚本 (src/views/OrderPanel.vue)\n```javascript\nsubmitOrder()\n```",
            "### 组件脚本 (src/views/ReportModal.vue)\n```javascript\nexportReport()\n```",
        ],
    )
    facts = PageFacts(
        entry=ClientEntry(entry_id="e1", entry_title="订单", route_path="/orders", component_path="src/views/OrderPanel.vue"),
        ui_rules=ui,
        network_calls=[],
        backend_slices=[s_order],
        unresolved_api_imports={
            "src/api/order.ts": ["submitOrder"],
            "src/api/report.ts": ["exportReport"],
        },
    )

    u1 = builder.project_unit(
        facts,
        BehaviorUnitPlan(unit_id="U1", unit_name="订单提交", route_ids=["R01"], frontend_files=["src/views/OrderPanel.vue"]),
        is_unit_scoped=True,
    )
    assert u1.unresolved_api_imports == {"src/api/order.ts": ["submitOrder"]}
    assert any(a.code == "ANOMALY_PARTIAL_API_LOSS" and "submitOrder" in a.message for a in u1.anomalies)
    assert "exportReport" not in render_stage1_user_prompt(u1)

    with caplog.at_level(logging.WARNING, logger="case_builder.context"):
        u_miss = builder.project_unit(
            facts,
            BehaviorUnitPlan(unit_id="U2", unit_name="空路由无回退", route_ids=["R99"], frontend_files=["src/views/OrderPanel.vue"]),
            is_unit_scoped=True,
        )
    assert len(u_miss.backend_slices) == 0
    assert any("保留空切片上下文" in rec.message for rec in caplog.records)


def test_project_unit_handles_nested_parentheses_in_frontend_paths_and_s0_dynamic_threshold(tmp_path: Path):
    """SourceBlockSpec.rendered_snippet isolates frontend paths with nested parentheses; S0 tag reads policy.max_routes_per_unit."""
    from case_builder.agent.prompts import render_stage1_user_prompt
    from case_builder.config import ProgressivePolicy
    from case_builder.context.models import PageFacts
    from case_builder.entities import BehaviorUnitPlan
    from case_builder.frontend import ClientEntry, UIRules
    from case_builder.frontend.models import SourceBlockSpec

    p_order = "src/views/(admin)/Order(v2).vue"
    p_modal = "src/views/(admin)/Modal(extra(1)).vue"
    ui = UIRules(
        aggregated_components=[p_modal],
        source_blocks=[
            SourceBlockSpec(
                rel_path=p_order,
                title="组件模板",
                start_line=1,
                end_line=2,
                rendered_snippet=f"### 组件模板 ({p_order})\n```html\n<div>ORDER_ONLY_MARKER</div>\n```",
            ),
            SourceBlockSpec(
                rel_path=p_modal,
                title="组件模板",
                start_line=1,
                end_line=2,
                rendered_snippet=f"### 组件模板 ({p_modal})\n```html\n<div>MODAL_ONLY_MARKER</div>\n```",
            ),
        ],
    )
    slices = [_make_slice(f"r{i}", "POST", f"/orders/op{i}", "OrderCtrl.java", i * 10, []) for i in range(1, 5)]
    facts = PageFacts(
        entry=ClientEntry(entry_id="e1", entry_title="订单", route_path="/orders", component_path=p_order),
        ui_rules=ui,
        network_calls=[],
        backend_slices=slices,
    )
    builder = ContextBuilder(PipelineConfig(
        project_root=str(tmp_path),
        auto_index=False,
        progressive=ProgressivePolicy(max_routes_per_unit=3),
    ))
    fact_idx = builder.projector.build_lightweight_fact_index(facts)
    # 4 routes > max_routes_per_unit(3) -> tagged as 大模块簇
    assert "大模块簇" in fact_idx

    u_scope = builder.project_unit(
        facts,
        BehaviorUnitPlan(unit_id="U1", unit_name="弹窗", route_ids=["R01"], frontend_files=[p_modal]),
        is_unit_scoped=True,
    )
    rendered = render_stage1_user_prompt(u_scope)
    assert "MODAL_ONLY_MARKER" in rendered
    assert "ORDER_ONLY_MARKER" not in rendered


def test_context_module_exports_and_formatter_config(tmp_path: Path):
    """Verify PageFacts/UnitScope identity, public exports, direct formatter config, and ProgressivePolicy ceiling."""
    from case_builder.config import ProgressivePolicy
    from case_builder.context import PageFacts as PkgPageFacts, UnitScope as PkgUnitScope
    from case_builder.context import SliceFormatter, UnitProjector, is_write_slice
    from case_builder.context.formatter import is_write_slice as formatter_is_write_slice
    from case_builder.context.models import PageFacts as ModelsPageFacts, UnitScope as ModelsUnitScope

    assert ModelsPageFacts is PkgPageFacts
    assert ModelsUnitScope is PkgUnitScope
    assert is_write_slice is formatter_is_write_slice

    s_post = _make_slice("r1", "POST", "/orders/create", "OrderCtrl.java", 10, [])
    s_get = _make_slice("r2", "GET", "/orders/list", "OrderCtrl.java", 20, [])
    assert is_write_slice(s_post) is True
    assert is_write_slice(s_get) is False

    cfg = PipelineConfig(
        project_root=str(tmp_path),
        auto_index=False,
        progressive=ProgressivePolicy(unit_backend_budget_ceiling=24_000),
    )
    builder = ContextBuilder(cfg)
    assert isinstance(builder.formatter, SliceFormatter)
    assert isinstance(builder.projector, UnitProjector)

    # Direct formatter config mutation without ContextBuilder property proxy
    builder.formatter.max_backend_slice_chars = 6_000
    builder.formatter.max_single_snippet_chars = 2_500
    assert builder.formatter.max_backend_slice_chars == 6_000
    assert builder.formatter.max_single_snippet_chars == 2_500
    assert not hasattr(builder, "max_backend_slice_chars")
    assert not hasattr(builder, "max_single_snippet_chars")

    # ProgressivePolicy.unit_backend_budget_ceiling is respected by estimate_dynamic_backend_budget
    huge_slices = [
        _make_slice(f"h{i}", "POST", f"/huge/op{i}", "HugeCtrl.java", 10, [
            _make_node(1, "method", f"exec{i}", f"HugeSvc{i}.java", 1, 150, "x" * 2_400),
        ])
        for i in range(12)
    ]
    assert builder.projector.estimate_dynamic_backend_budget(huge_slices) == 24_000


def test_slice_formatter_noise_only_uses_explicit_symbol_set_and_preserves_domain_models(tmp_path: Path):
    """SliceFormatter.is_noise_call_item only filters noise_backend_symbols and never kills model/ domain methods."""
    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    fmt = builder.formatter

    # Explicit noise symbols are filtered
    assert fmt.is_noise_call_item(_make_node(1, "method", "success", "app/resp.py", 1, 5, "def success(): pass")) is True
    assert fmt.is_noise_call_item(_make_node(1, "method", "fail", "app/resp.py", 1, 5, "def fail(): pass")) is True

    # Rich domain models under model/ are NOT mis-filtered
    assert fmt.is_noise_call_item(
        _make_node(1, "method", "calculate_total", "model/order.py", 1, 25, "def calculate_total(self):\n    return sum(i.price for i in self.items)")
    ) is False
    assert fmt.is_noise_call_item(
        _make_node(1, "method", "approve", "app/model/order.py", 10, 30, "def approve(self):\n    self.status = 'APPROVED'")
    ) is False
    assert fmt.is_noise_call_item(
        _make_node(1, "function", "get_current_user", "app/auth.py", 1, 3, "def get_current_user():\n    return load_user()")
    ) is False


def test_ui_action_skeleton_evidence_manifest_and_progressive_projection(tmp_path: Path):
    """UIActionSpec renders into Stage-1 skeleton, Evidence Manifest widget_refs, S0 fact index, and S2 unit scope."""
    from case_builder.agent.prompts import render_stage1_user_prompt
    from case_builder.context.formatter import SliceFormatter
    from case_builder.context.models import PageFacts
    from case_builder.entities import BehaviorUnitPlan
    from case_builder.frontend import ClientEntry, NetworkCall, UIActionSpec, UIRules

    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    ui = UIRules(
        actions=[
            UIActionSpec(name="新建", handler="openAdd", permission="item_add", source_file="src/Item.vue", source_line=12, container="插槽:btns"),
            UIActionSpec(name="查询", handler="onSearch", source_file="src/Search.vue", source_line=20, origin="widget", widget_tag="my-search"),
            UIActionSpec(name="查询", handler="onSearch", source_file="src/Search.vue", source_line=20, origin="widget", widget_tag="my-search"),
            UIActionSpec(name="批量删除", handler="batchDel", source_file="src/Item.vue", source_line=15, status="commented"),
        ],
        widget_refs=[{"tag": "my-search", "rel_path": "src/Search.vue", "lines": "120"}],
        permissions=["item_add"],
    )

    skeleton = SliceFormatter.format_ui_action_skeleton(ui)
    assert skeleton.count("「查询」") == 1
    assert "「新建」" in skeleton and "权限=item_add" in skeleton
    assert "已注释/隐藏按钮" in skeleton and "「批量删除」" in skeleton

    entry = ClientEntry(entry_id="item", entry_title="项目管理", route_path="/item", component_path="src/Item.vue")
    manifest = builder.formatter.build_evidence_manifest(entry, ui, [], [], {}, set())
    assert "`<my-search>` -> `src/Search.vue` (120 行)" in manifest

    s_list = _make_slice("r1", "POST", "/item/list", "ItemCtrl.java", 10, [])
    s_add = _make_slice("r2", "POST", "/item/add", "ItemCtrl.java", 20, [])
    facts = PageFacts(
        entry=entry,
        ui_rules=ui,
        network_calls=[
            NetworkCall(method="POST", path="/item/list"),
            NetworkCall(method="POST", path="/item/add"),
        ],
        backend_slices=[s_list, s_add],
    )
    s0 = builder.projector.build_lightweight_fact_index(facts)
    assert "### 前端活跃交互入口清单" in s0
    assert "「新建」" in s0 and "「查询」" in s0
    # Commented-out buttons must NOT pollute S0 active planning index, but MUST appear in S2 anti-hallucination skeleton
    assert "「批量删除」" not in s0

    unit_scope = builder.project_unit(
        facts,
        BehaviorUnitPlan(unit_id="U1", unit_name="项目新增", route_ids=["R01"], frontend_files=["src/Item.vue"], frontend_focus="新建项目弹窗提交", action_ids=["A01"]),
        is_unit_scoped=True,
    )
    assert any(a.name == "新建" for a in unit_scope.ui_rules.actions)
    rendered = render_stage1_user_prompt(unit_scope)
    assert "前端真实交互按钮清单" in rendered
    assert "严禁把兄弟单元按钮塞入本单元" in rendered
    assert "「批量删除」" in rendered


def test_backend_slice_numbered_lines_and_honest_truncation_range(tmp_path: Path):
    """Backend slices render numbered lines and record exact truncated kept_end without over-reporting observed lines."""
    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    builder.formatter.max_single_snippet_chars = 400
    builder.formatter.max_backend_slice_chars = 10000

    body = "\n".join(f"    int v{i} = {i}; // rule_body_padding_text_1234567890" for i in range(10, 50))
    big_slice = _make_slice(
        "r_big", "POST", "/order/submit", "OrderService.java", 10,
        [_make_node(0, "method", "submit", "OrderService.java", 10, 49, body)],
    )

    formatted, ranges, unread_cnt, trunc_cnt = builder.formatter.format_backend_slices_detailed([big_slice])
    assert unread_cnt == 0
    assert trunc_cnt == 1
    assert "10:     int v10 = 10;" in formatted
    assert "单文件切片已截断" in formatted
    assert "OrderService.java" in ranges
    s_ln, kept_end = ranges["OrderService.java"][0]
    assert s_ln == 10 and 10 <= kept_end < 49
    assert f"{kept_end + 1}:" not in formatted

    # Raising max_single_snippet_chars renders full method without any hidden 3500-char ceiling
    builder.formatter.max_single_snippet_chars = 8000
    full_fmt, full_ranges, _, full_trunc = builder.formatter.format_backend_slices_detailed([big_slice])
    assert full_trunc == 0
    assert "49:     int v49 = 49;" in full_fmt
    assert full_ranges["OrderService.java"] == [(10, 49)]


def test_compute_fact_clusters_caches_per_context_and_invalidates_on_mutation(tmp_path: Path, monkeypatch):
    """UnitProjector.compute_fact_clusters avoids redundant callsite scans and refreshes when slices change."""
    from case_builder.context.models import PageFacts
    from case_builder.frontend.models import ClientEntry, NetworkCall, UIRules

    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    call_count = 0
    orig_find = builder.formatter.find_frontend_callsites

    def _counting_find(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return orig_find(*args, **kwargs)

    monkeypatch.setattr(builder.formatter, "find_frontend_callsites", _counting_find)
    s1 = _make_slice("r1", "POST", "/order/save", "OrderController.java", 10, [])
    facts = PageFacts(
        entry=ClientEntry(entry_id="e1", entry_title="订单", route_path="/order", component_path="src/views/order.vue"),
        ui_rules=UIRules(),
        network_calls=[NetworkCall(method="POST", path="/order/save")],
        backend_slices=[s1],
    )

    c1 = builder.projector.compute_fact_clusters(facts)
    c2 = builder.projector.compute_fact_clusters(facts)
    assert c1 == c2
    assert call_count == 1

    # Mutating facts.backend_slices invalidates cache cleanly
    s2 = _make_slice("r2", "GET", "/order/list", "OrderController.java", 20, [])
    facts.backend_slices.append(s2)
    c3 = builder.projector.compute_fact_clusters(facts)
    assert sum(len(v) for v in c3.values()) == 2
    assert call_count == 3







