"""Tests for TaskPlanner (0-read), TaskContextLoader (lazy), and lightweight prior metadata (DictCatalog & ProjectRule)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from case_builder.budget import ModelBudgetProfile
from case_builder.context import format_rules_prompt, load_catalog, load_rules, match_rules
from case_builder.context_loader import TaskContextLoader
from case_builder.entities import TableSchemaEntity
from case_builder.manifest import FeatureSpec, ManifestV3, ScopeSpec
from case_builder.planner import TaskPlanner
from case_builder.tasks import AnalyzePayload, FeatureDagPlan, ReducePayload, RenderSrsPayload, ResolvedTarget, TaskFileSpec, TaskSpec
from case_builder.workspace import BackendSlice, CallTreeNode, GraphStore, ISchemaExtractor, RepoIndex


def _build_planner_fixture_repo(tmp_path: Path) -> tuple[Path, ManifestV3, RepoIndex, GraphStore]:
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "src" / "components").mkdir(parents=True)
    (tmp_path / "backend").mkdir(parents=True)
    (tmp_path / ".codegraph").mkdir(parents=True)

    (tmp_path / "src" / "pages" / "LightPage.tsx").write_text(
        "export function LightPage() {\n  return <button>查询</button>;\n}\n", encoding="utf-8", newline="\n"
    )
    (tmp_path / "src" / "pages" / "HeavyPage.tsx").write_text(
        "\n".join(f"// line {i}: heavy page implementation" for i in range(1, 81)) + "\n", encoding="utf-8", newline="\n"
    )
    (tmp_path / "src" / "components" / "ConfirmDialog.tsx").write_text(
        "SECRET_WIDGET_BODY_MUST_NEVER_BE_INLINED\n" * 60, encoding="utf-8", newline="\n"
    )
    (tmp_path / "backend" / "HeavyCtrl.java").write_text(
        "\n".join(f"    int h_{i} = {i};" for i in range(1, 61)) + "\n", encoding="utf-8", newline="\n"
    )
    (tmp_path / "backend" / "LightCtrl.java").write_text(
        "\n".join(f"    int l_{i} = {i};" for i in range(1, 21)) + "\n", encoding="utf-8", newline="\n"
    )
    (tmp_path / "backend" / "SharedSvc.java").write_text(
        "\n".join(f"    int s_{i} = {i};" for i in range(1, 81)) + "\n", encoding="utf-8", newline="\n"
    )

    conn = sqlite3.connect(str(tmp_path / ".codegraph" / "codegraph.db"))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("r:light", "route", "GET /light/list", "GET /light/list", "backend/LightCtrl.java", "java", 1, 1),
            ("m:light", "method", "listLight", "LightCtrl.listLight", "backend/LightCtrl.java", "java", 1, 10),
            ("r:h1", "route", "POST /heavy/save", "POST /heavy/save", "backend/HeavyCtrl.java", "java", 1, 1),
            ("r:h2", "route", "DELETE /heavy/delete", "DELETE /heavy/delete", "backend/HeavyCtrl.java", "java", 30, 30),
            ("r:l1", "route", "GET /light/info", "GET /light/info", "backend/LightCtrl.java", "java", 11, 11),
            ("r:l2", "route", "GET /light/ping", "GET /light/ping", "backend/LightCtrl.java", "java", 16, 16),
            ("m:h1", "method", "saveHeavy", "HeavyCtrl.saveHeavy", "backend/HeavyCtrl.java", "java", 1, 29),
            ("m:h2", "method", "delHeavy", "HeavyCtrl.delHeavy", "backend/HeavyCtrl.java", "java", 30, 59),
            ("m:l1", "method", "infoLight", "LightCtrl.infoLight", "backend/LightCtrl.java", "java", 11, 15),
            ("m:l2", "method", "pingLight", "LightCtrl.pingLight", "backend/LightCtrl.java", "java", 16, 20),
            ("m:shared", "method", "sharedCore", "SharedSvc.sharedCore", "backend/SharedSvc.java", "java", 1, 70),
        ],
    )
    conn.executemany(
        "INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)",
        [
            ("r:light", "m:light", "references", None),
            ("r:h1", "m:h1", "references", None),
            ("r:h2", "m:h2", "references", None),
            ("r:l1", "m:l1", "references", None),
            ("r:l2", "m:l2", "references", None),
            ("m:h1", "m:shared", "calls", None),
            ("m:h2", "m:shared", "calls", None),
        ],
    )
    conn.commit()
    conn.close()

    manifest = ManifestV3.model_validate({
        "version": 3,
        "features": [
            {
                "feature_id": "light_feat",
                "title": "轻量页",
                "scopes": [
                    {"scope_id": "s1", "files": [{"path": "src/pages/LightPage.tsx"}], "actions": [{"name": "查询", "file": "src/pages/LightPage.tsx", "line": 2}], "endpoints": [{"method": "GET", "path": "/light/list"}]},
                    {"scope_id": "s2", "files": [{"path": "src/pages/LightPage.tsx"}], "actions": [{"name": "重置", "file": "src/pages/LightPage.tsx", "line": 2}]},
                ],
            },
            {
                "feature_id": "heavy_feat",
                "title": "重载页",
                "widget_refs": [{"tag": "confirm-dialog", "file": "src/components/ConfirmDialog.tsx", "summary": "通用确认弹窗"}],
                "scopes": [{
                    "scope_id": "overloaded",
                    "title": "主区",
                    "files": [{"path": "src/pages/HeavyPage.tsx", "lines": [1, 40]}],
                    "actions": [
                        {"name": "保存", "api_ref": "POST /heavy/save", "file": "src/pages/HeavyPage.tsx", "line": 10, "origin": "local"},
                        {"name": "二次确认", "file": "src/components/ConfirmDialog.tsx", "line": 1, "origin": "widget", "widget_tag": "confirm-dialog"},
                        {"name": "动态导出", "origin": "runtime"},
                        {"name": "通用返回", "file": "src/pages/HeavyPage.tsx", "line": 20, "origin": "local"},
                    ],
                    "endpoints": [
                        {"method": "POST", "path": "/heavy/save"},
                        {"method": "DELETE", "path": "/heavy/delete"},
                        {"method": "GET", "path": "/light/info"},
                        {"method": "GET", "path": "/light/ping"},
                    ],
                }],
            },
        ],
    })
    ridx = RepoIndex(str(tmp_path))
    store = GraphStore(str(tmp_path), auto_index=False, repo_index=ridx, schema_extractors=[])
    return tmp_path, manifest, ridx, store


def test_planner_zero_read_light_merge_overloaded_split_and_content_hash(tmp_path: Path, monkeypatch):
    repo, manifest, ridx, store = _build_planner_fixture_repo(tmp_path)

    def _forbid_source_read(*_a, **_kw):
        raise AssertionError("Plan stage must perform ZERO source reads and ZERO slice rendering")

    monkeypatch.setattr(ridx, "read_lines", _forbid_source_read)
    monkeypatch.setattr(ridx, "read_text", _forbid_source_read)
    monkeypatch.setattr(store, "slice_by_route", _forbid_source_read)
    monkeypatch.setattr(store, "slice_by_symbol", _forbid_source_read)
    monkeypatch.setattr(store, "_read_source_snippet", _forbid_source_read)

    profile = ModelBudgetProfile(max_routes_per_task=2, split_backend_tokens=1_600, max_backend_tokens=2_500)
    planner = TaskPlanner(project_root=str(repo), client_root=str(repo), graph_store=store, budget_profile=profile, repo_index=ridx, client_index=ridx)
    p_light, p_heavy = planner.plan_manifest(manifest, hash_mode="stat")

    assert p_light.is_light_page is True and len(p_light.analyze_tasks) == 1 and len(p_light.testcase_tasks) == 1
    assert p_light.render_srs_task.kind == "render_srs" and p_light.render_srs_task.deps == [p_light.reduce_task.task_id]
    p_light_fc = planner.plan_feature(manifest.features[0], include_flowchart=True, hash_mode="stat")
    assert p_light_fc.render_srs_task.input_hash != p_light.render_srs_task.input_hash
    assert p_light_fc.analyze_tasks[0].input_hash == p_light.analyze_tasks[0].input_hash
    assert p_light_fc.testcase_tasks[0].input_hash == p_light.testcase_tasks[0].input_hash
    assert len(p_heavy.analyze_tasks) == 2
    by_primary = {t.analyze.is_primary_ui: t for t in p_heavy.analyze_tasks}
    assert by_primary[True].analyze.est_backend_tokens == 120
    assert by_primary[False].analyze.est_backend_tokens == 1548
    assert {a.name for a in by_primary[True].analyze.mandatory_actions} == {"二次确认", "动态导出", "通用返回"}
    assert {a.name for a in by_primary[False].analyze.mandatory_actions} == {"保存"}
    assert all("ConfirmDialog.tsx" not in f.path for t in p_heavy.analyze_tasks for f in t.analyze.files)

    tight = ModelBudgetProfile(max_routes_per_task=2, split_backend_tokens=1_500, max_backend_tokens=2_500)
    p_heavy_3 = TaskPlanner(project_root=str(repo), client_root=str(repo), graph_store=store, budget_profile=tight, repo_index=ridx, client_index=ridx).plan_feature(manifest.features[1], hash_mode="stat")
    assert len(p_heavy_3.analyze_tasks) == 3 and sum(1 for t in p_heavy_3.analyze_tasks if t.analyze.is_primary_ui) == 1

    # Empty-shell fallback + FeatureDagPlan validator
    empty_feat = FeatureSpec(feature_id="empty_shell", title="空壳", scopes=[ScopeSpec(scope_id="empty_s", title="空")])
    tiny_out = ModelBudgetProfile(max_output_tokens=1_024, output_split_ratio=0.20)
    empty_plan = TaskPlanner(project_root=str(repo), client_root=str(repo), graph_store=store, budget_profile=tiny_out, repo_index=ridx, client_index=ridx).plan_feature(empty_feat, hash_mode="stat")
    assert len(empty_plan.analyze_tasks) == 1
    with pytest.raises(ValueError, match="至少必须包含 1 个 AnalyzeTask"):
        FeatureDagPlan(
            feature_id="bad", title="Bad", analyze_tasks=[],
            reduce_task=TaskSpec(task_id="bad::reduce", feature_id="bad", kind="reduce", input_hash="h", reduce=ReducePayload(feature_id="bad", feature_title="Bad")),
            render_srs_task=TaskSpec(task_id="bad::render_srs", feature_id="bad", kind="render_srs", deps=["bad::reduce"], input_hash="hr", render_srs=RenderSrsPayload(feature_id="bad", feature_title="Bad", reduce_task_id="bad::reduce")),
        )

    # Content hash invalidates only the edited feature
    h1_light = planner.plan_feature(manifest.features[0], hash_mode="content").analyze_tasks[0].input_hash
    h1_heavy = planner.plan_feature(manifest.features[1], hash_mode="content").analyze_tasks[0].input_hash
    (repo / "src" / "pages" / "LightPage.tsx").write_text("export function LightPage() {\n  return <button>查询V2</button>;\n}\n", encoding="utf-8", newline="\n")
    assert planner.plan_feature(manifest.features[0], hash_mode="content").analyze_tasks[0].input_hash != h1_light
    assert planner.plan_feature(manifest.features[1], hash_mode="content").analyze_tasks[0].input_hash == h1_heavy


def test_context_loader_lazy_no_widget_inline_shared_backend_and_static_tables(tmp_path: Path):
    repo, manifest, ridx, _ = _build_planner_fixture_repo(tmp_path)

    class _StaticTableExtractor(ISchemaExtractor):
        def enrich_slice(self, bslice: BackendSlice, *, project_root, repo_index, project_config, controller_file=""):
            if bslice.route_id == "r:h1":
                bslice.table_schemas.append(TableSchemaEntity(table_name="sys_channel", entity_name="ChannelEntity", primary_key="id", key_columns=["id", "name"], constraints="name NOT NULL", source_anchor="mapper/ChannelMapper.xml"))
            elif bslice.route_id == "r:h2":
                bslice.table_schemas.extend([
                    TableSchemaEntity(table_name="SYS_CHANNEL", key_columns=["status"], constraints="status IN (0,1)", source_anchor="entity/Channel.java"),
                    TableSchemaEntity(table_name="sys_channel_log", entity_name="ChannelLog", primary_key="log_id", key_columns=["log_id", "channel_id"], source_anchor="mapper/LogMapper.xml"),
                ])

    schema_store = GraphStore(str(repo), auto_index=False, repo_index=ridx, schema_extractors=[_StaticTableExtractor()])
    profile = ModelBudgetProfile(max_routes_per_task=2, split_backend_tokens=1_600, max_backend_tokens=2_500)
    planner = TaskPlanner(project_root=str(repo), client_root=str(repo), graph_store=schema_store, budget_profile=profile, repo_index=ridx, client_index=ridx)
    heavy_task = next(t for t in planner.plan_feature(manifest.features[1]).analyze_tasks if not t.analyze.is_primary_ui)

    ctx = TaskContextLoader(project_root=str(repo), client_root=str(repo), graph_store=schema_store, repo_index=ridx, client_index=ridx, budget_profile=profile).load_analyze_context(heavy_task)
    assert "SECRET_WIDGET_BODY_MUST_NEVER_BE_INLINED" not in ctx.user_prompt
    assert "ConfirmDialog.tsx" in ctx.user_prompt and "src/components/ConfirmDialog.tsx" not in ctx.observed_ranges
    assert ctx.frontend_truncated_count == 0 and ctx.observed_ranges["src/pages/HeavyPage.tsx"] == [(1, 40)]
    assert "跨链路共享后端片段" in ctx.backend_text and ctx.backend_text.count("共享片段引用（详见文末共享片段节）: `sharedCore`") == 2
    assert ctx.user_prompt.count("int s_1 = 1;") == 1 and ctx.backend_unread_count == 0
    assert "静态物理表结构定义" in ctx.backend_text and ctx.backend_text.count("`sys_channel`") == 1
    assert "id, name, status" in ctx.backend_text and "`sys_channel_log`" in ctx.backend_text

    # Tight backend budget marks un-inlined sharedCore honestly as unread
    (repo / "backend" / "HeavyCtrl.java").write_text("\n".join(f'    String p_{i} = "abcdefghijklmnopqrstuvwxyz_0123456789";' for i in range(1, 61)) + "\n", encoding="utf-8", newline="\n")
    (repo / "backend" / "SharedSvc.java").write_text("\n".join(f'    String s_{i} = "abcdefghijklmnopqrstuvwxyz_0123456789";' for i in range(1, 81)) + "\n", encoding="utf-8", newline="\n")
    fresh_store = GraphStore(str(repo), auto_index=False, repo_index=RepoIndex(str(repo)), schema_extractors=[])
    ctx_be = TaskContextLoader(
        project_root=str(repo), client_root=str(repo), graph_store=fresh_store, repo_index=fresh_store.repo_index, client_index=ridx,
        budget_profile=ModelBudgetProfile(max_backend_tokens=1_000, split_backend_tokens=1_000, max_single_snippet_tokens=1_000),
    ).load_analyze_context(heavy_task)
    assert "共享片段引用: `sharedCore`" not in ctx_be.backend_text
    assert "[仅索引·未内联源码·严禁直接引用] `sharedCore`" in ctx_be.backend_text and ctx_be.backend_unread_count >= 1 and ctx_be.has_gaps is True

    # Tight frontend budget truncates honestly and records exact kept_end
    (repo / "src" / "pages" / "HeavyPage.tsx").write_text("\n".join(f"export const longRuleLine_{i} = 'payload_padding_abcdefghij_1234567890';" for i in range(1, 200)) + "\n", encoding="utf-8", newline="\n")
    full_file_task = heavy_task.model_copy(update={"analyze": heavy_task.analyze.model_copy(update={"files": [heavy_task.analyze.files[0].model_copy(update={"lines": None})]})})
    ctx_fe = TaskContextLoader(
        project_root=str(repo), client_root=str(repo), graph_store=fresh_store, repo_index=fresh_store.repo_index, client_index=ridx,
        budget_profile=ModelBudgetProfile(max_frontend_tokens=1_000, max_backend_tokens=2_500),
    ).load_analyze_context(full_file_task)
    s_t, e_t = ctx_fe.observed_ranges["src/pages/HeavyPage.tsx"][0]
    assert ctx_fe.frontend_truncated_count == 1 and s_t == 1 and 1 <= e_t < 199 and f"{e_t + 1}:" not in ctx_fe.frontend_text


def test_context_loader_zero_line_nodes_without_false_unread(tmp_path: Path, monkeypatch):
    ridx = RepoIndex(str(tmp_path))
    store = GraphStore(str(tmp_path), auto_index=False, repo_index=ridx, schema_extractors=[])
    zero_slice = BackendSlice(
        matched=True, route_id="r:zero", route_method="POST", route_path="/zero/save",
        call_tree=[CallTreeNode(node_id="m:zero", kind="method", name="zeroLineHandler", file_path="./backend\\ZeroCtrl.java", start_line=0, end_line=0, depth=0, code_snippet="void zeroLineHandler() { return; }")],
    )
    monkeypatch.setattr(store, "slice_by_route", lambda *_a, **_kw: zero_slice)
    task = TaskSpec(
        task_id="z::analyze::01", feature_id="z", kind="analyze", input_hash="hz",
        analyze=AnalyzePayload(feature_id="z", feature_title="零行号", targets=[ResolvedTarget(target_id="r:zero", target_kind="route", method="POST", path="/zero/save", matched=True, is_write=True)]),
    )
    ctx = TaskContextLoader(project_root=str(tmp_path), client_root=str(tmp_path), graph_store=store, repo_index=ridx, client_index=ridx).load_analyze_context(task)
    assert "void zeroLineHandler()" in ctx.backend_text and "[仅索引·未内联源码" not in ctx.backend_text
    assert ctx.backend_unread_count == 0 and ctx.has_gaps is False and ctx.observed_ranges["backend/ZeroCtrl.java"] == [(1, 1)]


def test_dict_catalog_and_project_rules(tmp_path: Path):
    snap = tmp_path / "context.json"
    snap.write_text(
        json.dumps({
            "dictionaries": {"ORDER_TYPE": {"name": "订单类型", "items": [{"value": "1", "label": "普通"}, {"value": "2", "label": "加急"}]}},
            "menus": [
                {"menu_id": "m1", "parent_id": "", "menu_name": "订单中心", "url": ""},
                {"menu_id": "m2", "parent_id": "m1", "menu_name": "订单列表", "url": "/orders"},
            ],
            "roles": [{"role_name": "订单管理员", "role_code": "ORDER_ADMIN", "target_menus": ["/orders"]}],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    cat = load_catalog(str(tmp_path), context_file=str(snap))
    assert cat.get("ORDER_TYPE") is not None
    assert cat.resolve_menu_breadcrumb("/orders") == "订单中心 > 订单列表"
    assert cat.resolve_roles_for_entry("/orders", menu_name="订单列表") == ["订单管理员"]

    (tmp_path / ".casebuilder").mkdir()
    (tmp_path / ".casebuilder" / "rules.yml").write_text(
        "rules:\n"
        "  - id: rule_money\n"
        "    role: writer\n"
        "    when:\n"
        "      ext: ['.java']\n"
        "      regex: 'BigDecimal'\n"
        "    text: '金额字段必须保留两位小数。'\n",
        encoding="utf-8",
    )
    rules = load_rules(str(tmp_path), include_user_rules=False)
    hit = match_rules(rules, role="writer", files=["backend/Pay.java"], source_corpus="BigDecimal amt;", route_path="/pay", component_path="")
    miss = match_rules(rules, role="writer", files=["src/Pay.tsx"], source_corpus="const x = 1;", route_path="/pay", component_path="")
    assert [r.id for r in hit] == ["rule_money"] and miss == []
    assert "金额字段必须保留两位小数" in format_rules_prompt(hit, role="writer")


def test_planner_first_fit_atomic_scope_packing_and_sibling_summaries(tmp_path: Path, monkeypatch):
    """Heavy pages with many business-atomic scopes pack via First-Fit without exploding into N tasks."""
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "backend").mkdir(parents=True)
    (tmp_path / ".codegraph").mkdir(parents=True)

    (tmp_path / "src" / "pages" / "AtomicPage.tsx").write_text(
        "\n".join(f"// line {i}: atomic page code" for i in range(1, 31)) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "backend" / "AtomicCtrl.java").write_text(
        "\n".join(f"    int a_{i} = {i};" for i in range(1, 81)) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    conn = sqlite3.connect(str(tmp_path / ".codegraph" / "codegraph.db"))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("r:list", "route", "GET /atomic/list", "GET /atomic/list", "backend/AtomicCtrl.java", "java", 1, 1),
            ("r:detail", "route", "GET /atomic/detail", "GET /atomic/detail", "backend/AtomicCtrl.java", "java", 15, 15),
            ("r:edit", "route", "PUT /atomic/edit", "PUT /atomic/edit", "backend/AtomicCtrl.java", "java", 30, 30),
            ("r:del", "route", "DELETE /atomic/delete", "DELETE /atomic/delete", "backend/AtomicCtrl.java", "java", 45, 45),
            ("r:exp", "route", "GET /atomic/export", "GET /atomic/export", "backend/AtomicCtrl.java", "java", 60, 60),
            ("m:list", "method", "list", "AtomicCtrl.list", "backend/AtomicCtrl.java", "java", 1, 12),
            ("m:detail", "method", "detail", "AtomicCtrl.detail", "backend/AtomicCtrl.java", "java", 15, 26),
            ("m:edit", "method", "edit", "AtomicCtrl.edit", "backend/AtomicCtrl.java", "java", 30, 42),
            ("m:del", "method", "delete", "AtomicCtrl.delete", "backend/AtomicCtrl.java", "java", 45, 56),
            ("m:exp", "method", "export", "AtomicCtrl.export", "backend/AtomicCtrl.java", "java", 60, 72),
        ],
    )
    conn.executemany(
        "INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)",
        [
            ("r:list", "m:list", "references", None),
            ("r:detail", "m:detail", "references", None),
            ("r:edit", "m:edit", "references", None),
            ("r:del", "m:del", "references", None),
            ("r:exp", "m:exp", "references", None),
        ],
    )
    conn.commit()
    conn.close()

    shared_f = [{"path": "src/pages/AtomicPage.tsx"}]
    feat = FeatureSpec.model_validate({
        "feature_id": "atomic_heavy",
        "title": "原子重载页",
        "scopes": [
            {"scope_id": "list_query", "title": "列表检索", "files": shared_f, "actions": [{"name": "查询", "file": "src/pages/AtomicPage.tsx", "line": 2}], "endpoints": [{"method": "GET", "path": "/atomic/list"}]},
            {"scope_id": "reset_filter", "title": "重置筛选", "files": shared_f, "actions": [{"name": "重置", "file": "src/pages/AtomicPage.tsx", "line": 4}]},
            {"scope_id": "view_detail", "title": "查看详情", "files": shared_f, "actions": [{"name": "查看", "file": "src/pages/AtomicPage.tsx", "line": 6}], "endpoints": [{"method": "GET", "path": "/atomic/detail"}]},
            {"scope_id": "edit_item", "title": "编辑记录", "files": shared_f, "actions": [{"name": "编辑", "file": "src/pages/AtomicPage.tsx", "line": 8}], "endpoints": [{"method": "GET", "path": "/atomic/detail"}, {"method": "PUT", "path": "/atomic/edit"}]},
            {"scope_id": "delete_item", "title": "删除记录", "files": shared_f, "actions": [{"name": "删除", "file": "src/pages/AtomicPage.tsx", "line": 10}], "endpoints": [{"method": "DELETE", "path": "/atomic/delete"}]},
            {"scope_id": "export_items", "title": "导出记录", "files": shared_f, "actions": [{"name": "导出", "file": "src/pages/AtomicPage.tsx", "line": 12}], "endpoints": [{"method": "GET", "path": "/atomic/export"}]},
        ],
    })

    ridx = RepoIndex(str(tmp_path))
    store = GraphStore(str(tmp_path), auto_index=False, repo_index=ridx, schema_extractors=[])

    def _forbid_read(*_a, **_kw):
        raise AssertionError("Plan stage must perform ZERO source reads")

    monkeypatch.setattr(ridx, "read_lines", _forbid_read)
    monkeypatch.setattr(ridx, "read_text", _forbid_read)
    monkeypatch.setattr(store, "slice_by_route", _forbid_read)
    monkeypatch.setattr(store, "_read_source_snippet", _forbid_read)

    # Whole feature has 5 unique routes (> 3), so Rule ② First-Fit packs 6 atomic scopes into 2 tasks (<= 3 routes each)
    profile = ModelBudgetProfile(max_routes_per_task=3, split_backend_tokens=2_500, max_backend_tokens=3_500)
    planner = TaskPlanner(project_root=str(tmp_path), client_root=str(tmp_path), graph_store=store, budget_profile=profile, repo_index=ridx, client_index=ridx)
    plan = planner.plan_feature(feat, hash_mode="stat")

    assert len(plan.analyze_tasks) == 2
    t1, t2 = plan.analyze_tasks[0].analyze, plan.analyze_tasks[1].analyze
    assert t1 is not None and t2 is not None
    # Empty-target scope and shared-endpoint scopes are packed into the first bin without duplicating files or targets
    assert t1.scope_ids == ["list_query", "reset_filter", "view_detail", "edit_item"]
    assert t2.scope_ids == ["delete_item", "export_items"]
    assert [f.path for f in t1.files] == ["src/pages/AtomicPage.tsx"]
    assert len(t1.targets) == 3 and len({t.target_id for t in t1.targets}) == 3
    assert len(t2.targets) == 2
    # sibling_summaries preserves ALL packed atomic scope titles joined by ' / '
    assert "列表检索 / 重置筛选 / 查看详情 / 编辑记录" in t2.sibling_summaries[0]
    assert "删除记录 / 导出记录" in t1.sibling_summaries[0]


def test_planner_oversized_single_file_zero_growth_packing_and_no_false_backend_split(tmp_path: Path):
    """Oversized whole-file scopes (> max_frontend_tokens) still pack together with zero FE growth and never falsely trigger Rule ③ backend bisection."""
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "backend").mkdir(parents=True)
    (tmp_path / ".codegraph").mkdir(parents=True)

    # ~36 KB single file -> ~10,800 est frontend tokens (> standard-32k 7,500)
    (tmp_path / "src" / "pages" / "BigPage.tsx").write_text(
        "\n".join(f"export const pad_{i:04d} = 'abcdefghijklmnopqrstuvwxyz0123456789';" for i in range(600)) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "backend" / "BigCtrl.java").write_text("\n".join(f"int x_{i} = {i};" for i in range(1, 41)) + "\n", encoding="utf-8")

    conn = sqlite3.connect(str(tmp_path / ".codegraph" / "codegraph.db"))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("r:1", "route", "GET /big/list", "GET /big/list", "backend/BigCtrl.java", "java", 1, 1),
            ("r:2", "route", "GET /big/detail", "GET /big/detail", "backend/BigCtrl.java", "java", 10, 10),
            ("r:3", "route", "POST /big/save", "POST /big/save", "backend/BigCtrl.java", "java", 20, 20),
            ("r:4", "route", "DELETE /big/del", "DELETE /big/del", "backend/BigCtrl.java", "java", 30, 30),
            ("m:1", "method", "list", "BigCtrl.list", "backend/BigCtrl.java", "java", 1, 8),
            ("m:2", "method", "detail", "BigCtrl.detail", "backend/BigCtrl.java", "java", 10, 18),
            ("m:3", "method", "save", "BigCtrl.save", "backend/BigCtrl.java", "java", 20, 28),
            ("m:4", "method", "del", "BigCtrl.del", "backend/BigCtrl.java", "java", 30, 38),
        ],
    )
    conn.executemany(
        "INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)",
        [("r:1", "m:1", "references", None), ("r:2", "m:2", "references", None), ("r:3", "m:3", "references", None), ("r:4", "m:4", "references", None)],
    )
    conn.commit()
    conn.close()

    whole = [{"path": "src/pages/BigPage.tsx"}]
    feat = FeatureSpec.model_validate({
        "feature_id": "big_page",
        "title": "超大单文件页",
        "scopes": [
            {"scope_id": "list_atom", "files": whole, "endpoints": [{"method": "GET", "path": "/big/list"}]},
            {"scope_id": "save_atom", "files": whole, "endpoints": [{"method": "GET", "path": "/big/detail"}, {"method": "POST", "path": "/big/save"}]},
            {"scope_id": "del_atom", "files": whole, "endpoints": [{"method": "DELETE", "path": "/big/del"}]},
        ],
    })
    ridx = RepoIndex(str(tmp_path))
    store = GraphStore(str(tmp_path), auto_index=False, repo_index=ridx, schema_extractors=[])
    planner = TaskPlanner(project_root=str(tmp_path), client_root=str(tmp_path), graph_store=store, budget_profile=ModelBudgetProfile.from_preset("standard-32k"), repo_index=ridx, client_index=ridx)
    plan = planner.plan_feature(feat, hash_mode="stat")
    assert plan.est_frontend_tokens > 7_500
    assert len(plan.analyze_tasks) == 1
    assert plan.analyze_tasks[0].analyze.scope_ids == ["list_atom", "save_atom", "del_atom"]


def test_context_loader_bfs_depth_and_same_depth_shared_priority(tmp_path: Path, monkeypatch):
    """ContextLoader inlines strictly by depth (BFS) and prioritizes shared executable services within the same depth."""
    ridx = RepoIndex(str(tmp_path))
    store = GraphStore(str(tmp_path), auto_index=False, repo_index=ridx, schema_extractors=[])

    pad = lambda tag: "\n".join(f"    String {tag}_{i} = 'payload_padding_0123456789_abcdefghij';" for i in range(1, 18))
    n_c1 = CallTreeNode(node_id="m:c1", kind="method", name="ctrlA", file_path="backend/Ctrl.java", start_line=1, end_line=17, depth=0, code_snippet=pad("c1"))
    n_c2 = CallTreeNode(node_id="m:c2", kind="method", name="ctrlB", file_path="backend/Ctrl.java", start_line=20, end_line=36, depth=0, code_snippet=pad("c2"))
    n_d1_priv = CallTreeNode(node_id="m:p1", kind="method", name="depth1PrivateSvc", file_path="backend/Svc.java", start_line=1, end_line=17, depth=1, code_snippet=pad("p1"))
    n_d1_shared = CallTreeNode(node_id="m:s1", kind="method", name="depth1SharedSvc", file_path="backend/Shared.java", start_line=1, end_line=17, depth=1, code_snippet=pad("s1"))
    n_d2_shared = CallTreeNode(node_id="m:s2", kind="method", name="depth2SharedUtil", file_path="backend/Util.java", start_line=1, end_line=17, depth=2, code_snippet=pad("s2"))

    s1 = BackendSlice(matched=True, route_id="r:1", route_method="POST", route_path="/a/save", call_tree=[n_c1, n_d1_priv, n_d1_shared, n_d2_shared])
    s2 = BackendSlice(matched=True, route_id="r:2", route_method="POST", route_path="/b/save", call_tree=[n_c2, n_d1_shared, n_d2_shared])
    monkeypatch.setattr(store, "slice_by_route", lambda r, **_kw: s1 if r["id"] == "r:1" else s2)

    task = TaskSpec(
        task_id="bfs::analyze::01", feature_id="bfs", kind="analyze", input_hash="h",
        analyze=AnalyzePayload(
            feature_id="bfs", feature_title="BFS 测试",
            targets=[
                ResolvedTarget(target_id="r:1", target_kind="route", method="POST", path="/a/save", matched=True, is_write=True),
                ResolvedTarget(target_id="r:2", target_kind="route", method="POST", path="/b/save", matched=True, is_write=True),
            ],
        ),
    )
    # Budget fits 4 blocks (~1,450 tokens): both depth=0 entries + depth=1 shared + depth=1 private, leaving depth=2 shared unread
    ctx = TaskContextLoader(
        project_root=str(tmp_path), client_root=str(tmp_path), graph_store=store, repo_index=ridx, client_index=ridx,
        budget_profile=ModelBudgetProfile(max_backend_tokens=1_500, split_backend_tokens=1_500, max_single_snippet_tokens=1_000),
    ).load_analyze_context(task)
    assert "String s1_1 =" in ctx.backend_text and "String p1_1 =" in ctx.backend_text
    assert "[仅索引·未内联源码·严禁直接引用] `depth2SharedUtil`" in ctx.backend_text

    # Tighter budget fitting only 3 blocks (~1,050 tokens): both depth=0 entries + depth=1 SHARED beats depth=1 private
    ctx_tight = TaskContextLoader(
        project_root=str(tmp_path), client_root=str(tmp_path), graph_store=store, repo_index=ridx, client_index=ridx,
        budget_profile=ModelBudgetProfile(max_backend_tokens=1_100, split_backend_tokens=1_100, max_single_snippet_tokens=1_000),
    ).load_analyze_context(task)
    assert "String s1_1 =" in ctx_tight.backend_text
    assert "[仅索引·未内联源码·严禁直接引用] `depth1PrivateSvc`" in ctx_tight.backend_text


def test_context_loader_truncation_header_and_non_exec_depth_priority(tmp_path: Path):
    # 1. Frontend & backend truncated headers MUST match observed_ranges kept_end (never lie with original e_ln)
    fe_file = tmp_path / "src" / "BigForm.tsx"
    fe_file.parent.mkdir(parents=True, exist_ok=True)
    fe_file.write_text("\n".join(f"const field_{i} = 'value_padding_{i}_abcdefghij';" for i in range(1, 220)), encoding="utf-8")

    # 2. Alphabetically earlier depth=3 framework class (a_common/LoginUser.java) MUST NOT starve depth=1 domain class (z_domain/SysPost.java)
    fw_cls = "\n".join(f"    private String fwField{i} = \"framework_boilerplate_{i}_padding\";" for i in range(1, 85))
    dom_cls = "\n".join(f"    @NotBlank(message = \"field_{i}_required\") private String postField{i};" for i in range(1, 45))
    big_fn = "\n".join(f"    int step_{i} = compute({i}, 'long_business_logic_padding');" for i in range(1, 95))

    class _MockStore:
        def get_all_routes(self):
            return [
                {"id": "r:1", "method": "POST", "path": "/post", "file_path": "ctrl.java", "start_line": 1, "language": "java"},
                {"id": "r:2", "method": "PUT", "path": "/post", "file_path": "ctrl.java", "start_line": 10, "language": "java"},
            ]

        def slice_by_route(self, route_dict, max_depth=6):
            return BackendSlice(
                matched=True,
                route_id=route_dict["id"],
                route_method=route_dict["method"],
                route_path=route_dict["path"],
                call_tree=[
                    CallTreeNode(node_id="m1", kind="method", name="planIdentity", file_path="repo.rs", start_line=505, end_line=598, depth=0, code_snippet=big_fn),
                    CallTreeNode(node_id="c_fw", kind="class", name="LoginUser", file_path="a_common/LoginUser.java", start_line=1, end_line=84, depth=3, code_snippet=fw_cls),
                    CallTreeNode(node_id="c_dom", kind="class", name="SysPost", file_path="z_domain/SysPost.java", start_line=1, end_line=44, depth=1, code_snippet=dom_cls),
                ],
            )

    ridx = RepoIndex(str(tmp_path))
    task = TaskSpec(
        task_id="f::analyze::01", feature_id="f", kind="analyze", input_hash="h",
        analyze=AnalyzePayload(
            feature_id="f", feature_title="岗位",
            files=[TaskFileSpec(path="src/BigForm.tsx")],
            targets=[
                ResolvedTarget(target_id="r:1", target_kind="route", method="POST", path="/post", matched=True, is_write=True),
                ResolvedTarget(target_id="r:2", target_kind="route", method="PUT", path="/post", matched=True, is_write=True),
            ],
        ),
    )
    ctx = TaskContextLoader(
        project_root=str(tmp_path), client_root=str(tmp_path), graph_store=_MockStore(), repo_index=ridx, client_index=ridx,
        budget_profile=ModelBudgetProfile(max_frontend_tokens=1_000, max_backend_tokens=2_400, split_backend_tokens=2_400, max_single_snippet_tokens=600),
    ).load_analyze_context(task)

    # Frontend header end line equals observed kept_end and notes original end line
    fe_kept_end = ctx.observed_ranges["src/BigForm.tsx"][0][1]
    assert fe_kept_end < 219
    assert f"`src/BigForm.tsx` (L1-L{fe_kept_end}（已截断，原止 L219）)" in ctx.frontend_text

    # Backend truncated snippet header end line equals observed kept_end
    be_kept_end = ctx.observed_ranges["repo.rs"][0][1]
    assert be_kept_end < 598
    assert f"`planIdentity` (`repo.rs:505-{be_kept_end}`（已截断，原止 L598）)" in ctx.backend_text

    # Depth=1 z_domain/SysPost beats alphabetically-earlier depth=3 a_common/LoginUser, and shared refs are compact single-line
    assert "z_domain/SysPost.java" in ctx.observed_ranges
    assert "a_common/LoginUser.java" not in ctx.observed_ranges
    assert "- 共享片段引用（详见文末共享片段节）:" in ctx.backend_text


def test_planner_split_then_pack_overloaded_actions_repack_and_multifile_frontend(tmp_path: Path):
    from case_builder.manifest import ActionSpec, EndpointSpec, ScopeFileSpec

    # 1. Overloaded scope with 120 actions lacking api_ref actually splits across 2 targets (no 1/1 fake split)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "p.vue").write_text("<template>P</template>\n", encoding="utf-8")
    bp_compact = ModelBudgetProfile.from_preset("compact-16k")
    planner_c = TaskPlanner(project_root=str(tmp_path), client_root=str(tmp_path), graph_store=GraphStore(str(tmp_path), auto_index=False), budget_profile=bp_compact)
    feat_over = FeatureSpec(
        feature_id="f_over_act", title="超载按钮页",
        scopes=[ScopeSpec(
            scope_id="sc1", title="主区",
            files=[ScopeFileSpec(path="src/p.vue")],
            actions=[ActionSpec(name=f"Act{i}", file="src/p.vue") for i in range(120)],
            endpoints=[EndpointSpec(method="POST", path="/api/a"), EndpointSpec(method="POST", path="/api/b")],
        )],
    )
    plan_over = planner_c.plan_feature(feat_over, include_testcases=False)
    assert len(plan_over.analyze_tasks) == 2
    assert all("1/1" not in t for task in plan_over.analyze_tasks for t in task.analyze.scope_titles)
    assert sum(len(task.analyze.mandatory_actions) for task in plan_over.analyze_tasks) == 120
    assert all(task.analyze.est_output_tokens <= bp_compact.output_split_threshold_tokens for task in plan_over.analyze_tasks)

    # 2. Light sub-bucket produced by overloaded scope bisection repacks with adjacent sibling light scope
    repo, manifest, ridx, store = _build_planner_fixture_repo(tmp_path / "repack_repo")
    heavy_with_sibling = manifest.features[1].model_copy(update={
        "feature_id": "heavy_plus_sib",
        "scopes": [
            manifest.features[1].scopes[0],
            ScopeSpec(
                scope_id="light_sib", title="轻量辅区",
                files=[ScopeFileSpec(path="src/pages/LightPage.tsx")],
                actions=[ActionSpec(name="刷新", file="src/pages/LightPage.tsx", line=2)],
            ),
        ],
    })
    bp_repack = ModelBudgetProfile(max_routes_per_task=2, split_backend_tokens=1_600, max_backend_tokens=2_500)
    plan_repack = TaskPlanner(project_root=str(repo), client_root=str(repo), graph_store=store, budget_profile=bp_repack, repo_index=ridx, client_index=ridx).plan_feature(heavy_with_sibling, include_testcases=False, hash_mode="stat")
    assert len(plan_repack.analyze_tasks) == 2
    assert any("light_sib" in task.analyze.scope_ids and "overloaded" in task.analyze.scope_ids for task in plan_repack.analyze_tasks)

    # 3. Multi-file frontend overflow with <=1 backend target splits by file without duplicating files
    for idx in range(3):
        (tmp_path / "src" / f"part{idx}.tsx").write_text((f"export const part_{idx} = '" + ("x" * 60) + "';\n") * 120, encoding="utf-8")
    feat_fe = FeatureSpec(
        feature_id="f_fe_big", title="多文件大前端",
        scopes=[ScopeSpec(
            scope_id="fe_scope", title="大表单",
            files=[ScopeFileSpec(path=f"src/part{idx}.tsx") for idx in range(3)],
            actions=[ActionSpec(name=f"Btn{idx}", file=f"src/part{idx}.tsx", line=1) for idx in range(3)],
        )],
    )
    bp_fe = ModelBudgetProfile(max_frontend_tokens=4_000)
    plan_fe = TaskPlanner(project_root=str(tmp_path), client_root=str(tmp_path), graph_store=GraphStore(str(tmp_path), auto_index=False), budget_profile=bp_fe).plan_feature(feat_fe, include_testcases=False)
    assert len(plan_fe.analyze_tasks) >= 2
    all_fe_files = [f.path for task in plan_fe.analyze_tasks for f in task.analyze.files]
    assert sorted(all_fe_files) == ["src/part0.tsx", "src/part1.tsx", "src/part2.tsx"]
    assert {a.name for task in plan_fe.analyze_tasks for a in task.analyze.mandatory_actions} == {"Btn0", "Btn1", "Btn2"}


def test_ctx_llm_p0_missing_backend_file_not_observed_and_sql_mapper_gap_honest(tmp_path: Path):
    # 1. Missing backend file sentinel must NOT be inlined or recorded in observed_ranges
    ghost_dir = tmp_path / "ghost"
    (ghost_dir / ".codegraph").mkdir(parents=True)
    conn = sqlite3.connect(str(ghost_dir / ".codegraph" / "codegraph.db"))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.executemany("INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
        ("r:1", "route", "POST /ghost", "POST /ghost", "backend/GhostCtrl.java", "java", 1, 1),
        ("m:1", "method", "ghostSave", "GhostCtrl.ghostSave", "backend/GhostCtrl.java", "java", 10, 50),
    ])
    conn.execute("INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)", ("r:1", "m:1", "references", None))
    conn.commit()
    conn.close()
    ridx_g = RepoIndex(str(ghost_dir))
    store_g = GraphStore(str(ghost_dir), auto_index=False, repo_index=ridx_g, schema_extractors=[])
    t_g = TaskSpec(task_id="tg", feature_id="fg", kind="analyze", input_hash="hg", analyze=AnalyzePayload(
        feature_id="fg", feature_title="Ghost",
        targets=[ResolvedTarget(target_id="r:1", target_kind="route", method="POST", path="/ghost", matched=True, is_write=True)],
    ))
    ctx_g = TaskContextLoader(project_root=str(ghost_dir), client_root=str(ghost_dir), graph_store=store_g, repo_index=ridx_g, client_index=ridx_g).load_analyze_context(t_g)
    assert "backend/GhostCtrl.java" not in ctx_g.observed_ranges
    assert "文件未在磁盘找到" not in ctx_g.backend_text
    assert ctx_g.backend_unread_count == 1 and ctx_g.has_gaps is True

    # 2. Dropped XML sql_mapper emits unread stub + has_gaps=True, and .sql sql_mapper uses xml pass (not 25% cap)
    ridx = RepoIndex(str(tmp_path))
    store = GraphStore(str(tmp_path), auto_index=False, repo_index=ridx, schema_extractors=[])
    sl = BackendSlice(matched=True, route_id="r:1", route_method="POST", route_path="/o", call_tree=[
        CallTreeNode(node_id="m:1", kind="method", name="createOrder", file_path="backend/C.java", start_line=1, end_line=34, depth=0, code_snippet="\n".join(f'String c_{i} = "padding_0123456789_abcdefghij";' for i in range(1, 35))),
        CallTreeNode(node_id="x:1", kind="sql_mapper", name="insertOrder", file_path="mapper/M.xml", start_line=1, end_line=29, depth=1, code_snippet="\n".join(f'<select id="q{i}">SELECT * FROM orders WHERE id={i} AND tenant=1</select>' for i in range(1, 30))),
    ])
    store.slice_by_route = lambda *_a, **_kw: sl
    t_x = TaskSpec(task_id="tx", feature_id="fx", kind="analyze", input_hash="hx", analyze=AnalyzePayload(
        feature_id="fx", feature_title="Order",
        targets=[ResolvedTarget(target_id="r:1", target_kind="route", method="POST", path="/o", matched=True, is_write=True)],
    ))
    bp = ModelBudgetProfile(max_backend_tokens=1_000, split_backend_tokens=1_000, max_single_snippet_tokens=1_000)
    ctx_x = TaskContextLoader(project_root=str(tmp_path), client_root=str(tmp_path), graph_store=store, repo_index=ridx, client_index=ridx, budget_profile=bp).load_analyze_context(t_x)
    assert "mapper/M.xml" in ctx_x.backend_text and "[仅索引·未内联源码·严禁直接引用]" in ctx_x.backend_text
    assert ctx_x.backend_unread_count == 1 and ctx_x.has_gaps is True

    sl_sql = BackendSlice(matched=True, route_id="r:s", route_method="GET", route_path="/s", call_tree=[
        CallTreeNode(node_id="x:s", kind="sql_mapper", name="selectOrder", file_path="sql/order.sql", start_line=1, end_line=44, depth=0, code_snippet="\n".join(f"SELECT col_{i} FROM t_order WHERE id = #{i}; -- padding_0123456789" for i in range(1, 45))),
    ])
    store.slice_by_route = lambda *_a, **_kw: sl_sql
    t_s = TaskSpec(task_id="ts", feature_id="fs", kind="analyze", input_hash="hs", analyze=AnalyzePayload(
        feature_id="fs", feature_title="SQL",
        targets=[ResolvedTarget(target_id="r:s", target_kind="route", method="GET", path="/s", matched=True)],
    ))
    bp_s = ModelBudgetProfile(max_backend_tokens=1_600, split_backend_tokens=1_600, max_single_snippet_tokens=1_200)
    ctx_s = TaskContextLoader(project_root=str(tmp_path), client_root=str(tmp_path), graph_store=store, repo_index=ridx, client_index=ridx, budget_profile=bp_s).load_analyze_context(t_s)
    assert "sql/order.sql" in ctx_s.observed_ranges and ctx_s.backend_unread_count == 0


def test_ctx_llm_p12_context_loader_node_key_single_line_trunc_and_widget_case(tmp_path: Path):
    from case_builder.budget import est_tokens
    from case_builder.tasks import TaskWidgetRef

    ridx = RepoIndex(str(tmp_path))
    store = GraphStore(str(tmp_path), auto_index=False, repo_index=ridx, schema_extractors=[])

    # #3: Distinct methods sharing 0-0 span in the same file must both be retained
    sl = BackendSlice(matched=True, route_id="r:1", route_method="POST", route_path="/z", call_tree=[
        CallTreeNode(node_id="m:1", kind="method", name="methodA", file_path="backend/Z.java", start_line=0, end_line=0, depth=0, code_snippet="void methodA() { checkAuth(); }"),
        CallTreeNode(node_id="m:2", kind="method", name="methodB", file_path="backend/Z.java", start_line=0, end_line=0, depth=0, code_snippet="void methodB() { deductMoney(); }"),
    ])
    store.slice_by_route = lambda *_a, **_kw: sl
    t3 = TaskSpec(task_id="t3", feature_id="f3", kind="analyze", input_hash="h3", analyze=AnalyzePayload(
        feature_id="f3", feature_title="Zero",
        targets=[ResolvedTarget(target_id="r:1", target_kind="route", method="POST", path="/z", matched=True, is_write=True)],
    ))
    ctx3 = TaskContextLoader(project_root=str(tmp_path), client_root=str(tmp_path), graph_store=store, repo_index=ridx, client_index=ridx).load_analyze_context(t3)
    assert "methodA" in ctx3.backend_text and "methodB" in ctx3.backend_text

    # #4: Single-line oversized file must actually truncate within budget when marked truncated
    min_js = tmp_path / "src" / "min.js"
    min_js.parent.mkdir(parents=True, exist_ok=True)
    min_js.write_text('const x = "' + ("a" * 5000) + '";\n', encoding="utf-8")
    t4 = TaskSpec(task_id="t4", feature_id="f4", kind="analyze", input_hash="h4", analyze=AnalyzePayload(
        feature_id="f4", feature_title="Min", files=[TaskFileSpec(path="src/min.js")],
    ))
    ctx4 = TaskContextLoader(project_root=str(tmp_path), client_root=str(tmp_path), graph_store=store, repo_index=ridx, client_index=ridx, budget_profile=ModelBudgetProfile(max_frontend_tokens=1_000)).load_analyze_context(t4)
    assert ctx4.frontend_truncated_count == 1
    assert ("a" * 5000) not in ctx4.frontend_text
    assert est_tokens(ctx4.frontend_text) <= 1_050

    # #5: Widget exclusion respects OS path case normalization (Windows case-insensitive)
    wfile = tmp_path / "src" / "components" / "ConfirmDialog.tsx"
    wfile.parent.mkdir(parents=True, exist_ok=True)
    wfile.write_text("export const SECRET_WIDGET_CASE = 42;\n", encoding="utf-8")
    t5 = TaskSpec(task_id="t5", feature_id="f5", kind="analyze", input_hash="h5", analyze=AnalyzePayload(
        feature_id="f5", feature_title="WidgetCase",
        files=[TaskFileSpec(path="src/components/confirmdialog.tsx")],
        widget_refs=[TaskWidgetRef(tag="d", file="src/components/ConfirmDialog.tsx")],
    ))
    ctx5 = TaskContextLoader(project_root=str(tmp_path), client_root=str(tmp_path), graph_store=store, repo_index=ridx, client_index=ridx).load_analyze_context(t5)
    assert "SECRET_WIDGET_CASE" not in ctx5.user_prompt
