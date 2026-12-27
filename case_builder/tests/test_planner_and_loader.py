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
from case_builder.tasks import AnalyzePayload, FeatureDagPlan, ReducePayload, ResolvedTarget, TaskSpec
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
    assert "跨链路共享后端片段" in ctx.backend_text and ctx.backend_text.count("共享片段引用: `sharedCore`") == 2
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
