"""Tests for Workspace layer: RepoIndex, PathNormalizer, GraphStore (ScopeSeedSpec CTE + 0-IO meta), and ISchemaExtractor SPI."""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from case_builder.entities import TableSchemaEntity
from case_builder.manifest import ManifestV3
from case_builder.workspace import (
    BackendSlice,
    FileSpanSpec,
    GraphStore,
    ISchemaExtractor,
    PathNormalizer,
    RepoIndex,
    ScopeSeedSpec,
    estimate_merged_backend_budget,
)


def test_repo_index_and_path_normalizer(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    f = tmp_path / "src" / "Order.ts"
    f.write_text("export const A = 1;\nexport const B = 2;\n", encoding="utf-8", newline="\n")
    (tmp_path / "node_modules" / "pkg" / "skip.ts").write_text("ignored\n", encoding="utf-8")

    idx = RepoIndex(str(tmp_path))
    rels = [item.rel_path for item in idx.all_files()]
    assert "src/Order.ts" in rels and not any("node_modules" in r for r in rels)
    assert idx.line_count("src/Order.ts") == 2
    assert idx.read_lines("src/Order.ts") == ["export const A = 1;", "export const B = 2;"]
    assert len(idx.sha12("src/Order.ts") or "") == 12

    (tmp_path / "vite.config.ts").write_text("proxy: { '/gw-api': { target: 'http://localhost:8080' } }", encoding="utf-8")
    (tmp_path / "application.yml").write_text("server:\n  servlet:\n    context-path: /erp\n", encoding="utf-8")

    default_norm = PathNormalizer.from_project(str(tmp_path))
    assert default_norm.strip_suffixes == []
    assert "/order/save.do" not in default_norm.generate_candidate_paths("/order/save")

    norm = PathNormalizer.from_project(str(tmp_path), extra_strip_suffixes=[".do"])
    routes = [
        {"id": "r1", "method": "POST", "path": "/erp/order/save", "file_path": "OrderController.java", "start_line": 10},
        {"id": "r2", "method": "GET", "path": "/order/{id}/detail", "file_path": "OrderController.java", "start_line": 20},
    ]
    hit1 = norm.find_best_route_match("/gw-api/order/save.do", "POST", routes)
    assert hit1 is not None and hit1["id"] == "r1"
    hit2 = default_norm.find_best_route_match("/api/order/${orderId}/detail", "GET", routes)
    assert hit2 is not None and hit2["id"] == "r2"


def test_graph_store_scope_seeds_isolate_single_file_and_multifile_scopes(tmp_path: Path):
    """ScopeSeedSpec isolates symbols, line spans, and derived handler_symbols without cross-scope leakage."""
    db_dir = tmp_path / ".codegraph"
    db_dir.mkdir()
    conn = sqlite3.connect(str(db_dir / "codegraph.db"))
    conn.execute(
        "CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, "
        "file_path TEXT, language TEXT, start_line INT, end_line INT)"
    )
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("fe:wrap", "component", "ChannelsPage", "ChannelsPage", "src/pages/ChannelsPage.tsx", "tsx", 1, 200),
            ("fe:load", "function", "loadChannels", "ChannelsPage.loadChannels", "src/pages/ChannelsPage.tsx", "tsx", 10, 25),
            ("fe:del", "function", "handleDelete", "ChannelsPage.handleDelete", "src/pages/ChannelsPage.tsx", "tsx", 30, 50),
            ("fe:modal", "function", "openModal", "ChannelsPage.openModal", "src/pages/ChannelsPage.tsx", "tsx", 120, 150),
            ("fe:submit", "function", "handleSubmit", "ChannelForm.handleSubmit", "src/components/ChannelForm.tsx", "tsx", 10, 30),
            ("fe:api_list", "function", "apiList", "api.apiList", "src/api/channels.ts", "typescript", 1, 5),
            ("fe:api_del", "function", "apiDel", "api.apiDel", "src/api/channels.ts", "typescript", 6, 10),
            ("fe:api_modal", "function", "apiModal", "api.apiModal", "src/api/channels.ts", "typescript", 11, 15),
            ("fe:api_sub", "function", "apiSub", "api.apiSub", "src/api/channels.ts", "typescript", 16, 20),
            ("be:list", "function", "list_channels", "list_channels", "src-tauri/src/channels.rs", "rust", 1, 20),
            ("be:del", "function", "delete_channel", "delete_channel", "src-tauri/src/channels.rs", "rust", 21, 40),
            ("be:modal", "function", "get_presets", "get_presets", "src-tauri/src/channels.rs", "rust", 41, 60),
            ("be:sub", "function", "save_channel", "save_channel", "src-tauri/src/channels.rs", "rust", 61, 80),
        ],
    )
    conn.executemany(
        "INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)",
        [
            ("fe:wrap", "fe:load", "calls", None),
            ("fe:wrap", "fe:del", "calls", None),
            ("fe:wrap", "fe:modal", "calls", None),
            ("fe:load", "fe:api_list", "calls", None),
            ("fe:del", "fe:api_del", "calls", None),
            ("fe:modal", "fe:api_modal", "calls", None),
            ("fe:submit", "fe:api_sub", "calls", None),
            ("fe:api_list", "be:list", "calls", json.dumps({"tier": GraphStore.CROSS_TIER_CLIENT_TO_SERVER, "channel": "ipc", "command": "list_channels"})),
            ("fe:api_del", "be:del", "calls", json.dumps({"tier": GraphStore.CROSS_TIER_CLIENT_TO_SERVER, "channel": "ipc", "command": "delete_channel"})),
            ("fe:api_modal", "be:modal", "calls", json.dumps({"tier": GraphStore.CROSS_TIER_CLIENT_TO_SERVER, "channel": "ipc", "command": "get_presets"})),
            ("fe:api_sub", "be:sub", "calls", json.dumps({"tier": GraphStore.CROSS_TIER_CLIENT_TO_SERVER, "channel": "ipc", "command": "save_channel"})),
        ],
    )
    conn.commit()
    conn.close()

    manifest = ManifestV3.model_validate({
        "version": 3,
        "features": [{
            "feature_id": "channels_page",
            "title": "渠道管理",
            "scopes": [
                {
                    "scope_id": "main_list",
                    "files": [{"path": "src/pages/ChannelsPage.tsx", "lines": [1, 60]}],
                    "actions": [{"name": "删除", "handler": "handleDelete(row)", "file": "src/pages/ChannelsPage.tsx", "line": 40, "origin": "local"}],
                },
                {
                    "scope_id": "channel_form",
                    "files": [
                        {"path": "src/components/ChannelForm.tsx"},
                        {"path": "src/pages/ChannelsPage.tsx", "lines": [101, 200]},
                    ],
                    "symbols": ["handleSubmit"],
                },
            ],
        }],
    })
    store = GraphStore(str(tmp_path), auto_index=False)
    targets = store.discover_cross_tier_targets(scope_seeds=manifest.features[0].to_scope_seeds(), max_fe_depth=4)
    paths_by_scope: dict[str, set[str]] = {}
    for t in targets:
        paths_by_scope.setdefault(t["origin_scope_id"], set()).add(t["path"])
    assert paths_by_scope == {
        "main_list": {"list_channels", "delete_channel"},
        "channel_form": {"save_channel", "get_presets"},
    }

    # Shared unspanned file isolates cleanly via distinct handler_symbols
    shared = store.discover_cross_tier_targets(
        scope_seeds=[
            ScopeSeedSpec(scope_id="s_del", files=(FileSpanSpec("src/pages/ChannelsPage.tsx"),), handler_symbols=("handleDelete",)),
            ScopeSeedSpec(scope_id="s_mod", files=(FileSpanSpec("src/pages/ChannelsPage.tsx"),), handler_symbols=("openModal",)),
        ],
        max_fe_depth=4,
    )
    shared_by_scope: dict[str, set[str]] = {}
    for t in shared:
        shared_by_scope.setdefault(t["origin_scope_id"], set()).add(t["path"])
    assert shared_by_scope == {"s_del": {"delete_channel"}, "s_mod": {"get_presets"}}


def test_graph_store_query_call_tree_meta_zero_io_and_slice_parity(tmp_path: Path, monkeypatch):
    db_dir = tmp_path / ".codegraph"
    db_dir.mkdir()
    src_dir = tmp_path / "backend"
    src_dir.mkdir()
    (src_dir / "OrderCtrl.java").write_text("\n".join(f"// line {i}" for i in range(1, 31)) + "\n", encoding="utf-8")
    (src_dir / "OrderSvc.java").write_text("\n".join(f"// line {i}" for i in range(1, 51)) + "\n", encoding="utf-8")
    (src_dir / "OrderSvcImpl.java").write_text("\n".join(f"// line {i}" for i in range(1, 41)) + "\n", encoding="utf-8")
    (src_dir / "OrderDao.java").write_text("\n".join(f"// line {i}" for i in range(1, 21)) + "\n", encoding="utf-8")

    conn = sqlite3.connect(str(db_dir / "codegraph.db"))
    conn.execute(
        "CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, "
        "file_path TEXT, language TEXT, start_line INT, end_line INT)"
    )
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("route:1", "route", "POST /orders/create", "POST /orders/create", "backend/OrderCtrl.java", "java", 1, 1),
            ("route:2", "route", "POST /orders/update", "POST /orders/update", "backend/OrderCtrl.java", "java", 16, 16),
            ("m:ctrl_create", "method", "create", "OrderCtrl.create", "backend/OrderCtrl.java", "java", 2, 15),
            ("m:ctrl_update", "method", "update", "OrderCtrl.update", "backend/OrderCtrl.java", "java", 17, 26),
            ("iface:svc", "interface", "OrderSvc", "OrderSvc", "backend/OrderSvc.java", "java", 1, 5),
            ("m:svc_save", "method", "saveOrder", "OrderSvc.saveOrder", "backend/OrderSvc.java", "java", 10, 49),
            ("cls:impl", "class", "OrderSvcImpl", "OrderSvcImpl", "backend/OrderSvcImpl.java", "java", 1, 40),
            ("m:impl_save", "method", "saveOrder", "OrderSvcImpl.saveOrder", "backend/OrderSvcImpl.java", "java", 5, 34),
            ("m:dao_insert", "method", "insertOrder", "OrderDao.insertOrder", "backend/OrderDao.java", "java", 1, 15),
            ("fn:py_hook", "function", "py_hook", "hook.py_hook", "backend/hook.py", "python", 1, 10),
        ],
    )
    conn.executemany(
        "INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)",
        [
            ("route:1", "m:ctrl_create", "references", None),
            ("route:2", "m:ctrl_update", "references", None),
            ("m:ctrl_create", "m:svc_save", "calls", None),
            ("m:ctrl_update", "m:svc_save", "calls", None),
            ("m:ctrl_create", "fn:py_hook", "calls", None),
            ("cls:impl", "iface:svc", "implements", None),
            ("m:impl_save", "m:dao_insert", "calls", None),
        ],
    )
    conn.commit()
    conn.close()

    store = GraphStore(str(tmp_path), auto_index=False, schema_extractors=[])

    def _forbid_io(*_a, **_kw):
        raise AssertionError("query_call_tree_meta must perform ZERO source disk reads")

    monkeypatch.setattr(store, "_read_source_snippet", _forbid_io)
    monkeypatch.setattr(store.repo_index, "read_lines", _forbid_io)
    monkeypatch.setattr(store.repo_index, "read_text", _forbid_io)

    meta1 = store.query_call_tree_meta("route:1", target_kind="route")
    assert [n.node_id for n in meta1.nodes] == ["m:ctrl_create", "m:svc_save", "cls:impl", "m:dao_insert"]
    assert meta1.estimate_backend_lines() == 69 and meta1.estimate_backend_tokens() == 69 * 12
    assert store.query_call_tree_meta("route:1", target_kind="route", lang="java") is meta1
    meta_py = store.query_call_tree_meta("route:1", target_kind="route", lang="python")
    assert meta_py is not meta1 and "fn:py_hook" in [n.node_id for n in meta_py.nodes]

    meta2 = store.query_call_tree_meta("route:2", target_kind="route")
    assert estimate_merged_backend_budget([meta1, meta2]) == (79, 79 * 12)
    assert [n.node_id for n in store.query_call_tree_meta("m:ctrl_create", target_kind="symbol").nodes] == [n.node_id for n in meta1.nodes]

    monkeypatch.undo()
    routes = {r["id"]: r for r in store.get_all_routes()}
    full_slice = store.slice_by_route(routes["route:1"])
    assert [n.node_id for n in full_slice.call_tree] == [n.node_id for n in meta1.nodes]
    assert store.find_enclosing_node("backend/OrderCtrl.java", 5) == (2, 15)


def test_graph_store_schema_extractor_spi_and_builtin_java_orm(tmp_path: Path):
    db_dir = tmp_path / ".codegraph"
    db_dir.mkdir()
    (tmp_path / "backend").mkdir()
    (tmp_path / "resources").mkdir()
    (tmp_path / "backend" / "orders.py").write_text(
        "class OrderModel:\n    __tablename__ = 't_py_orders'\ndef create_order():\n    return OrderModel()\n",
        encoding="utf-8",
    )
    (tmp_path / "backend" / "OrderController.java").write_text(
        "class OrderController { void save() { orderMapper.insert(); } }\n", encoding="utf-8"
    )
    (tmp_path / "resources" / "OrderMapper.xml").write_text(
        "<mapper namespace='com.demo.OrderMapper'><resultMap id='r' type='com.demo.OrderEntity'>"
        "<id column='id' property='id'/><result column='order_no' property='orderNo'/></resultMap>"
        "<insert id='insert'>INSERT INTO t_order(id, order_no) VALUES (#{id}, #{orderNo})</insert></mapper>\n",
        encoding="utf-8",
    )

    conn = sqlite3.connect(str(db_dir / "codegraph.db"))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("r:py", "route", "POST /py/orders", "POST /py/orders", "backend/orders.py", "python", 3, 4),
            ("fn:py", "function", "create_order", "orders.create_order", "backend/orders.py", "python", 3, 4),
            ("r:java", "route", "POST /java/orders", "POST /java/orders", "backend/OrderController.java", "java", 1, 1),
            ("m:java", "method", "save", "OrderController.save", "backend/OrderController.java", "java", 1, 1),
        ],
    )
    conn.executemany(
        "INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)",
        [("r:py", "fn:py", "references", None), ("r:java", "m:java", "references", None)],
    )
    conn.commit()
    conn.close()

    class _SqlAlchemyExtractor(ISchemaExtractor):
        def enrich_slice(self, bslice: BackendSlice, *, project_root, repo_index, project_config, controller_file=""):
            src = repo_index.read_text(controller_file) or ""
            for m in re.finditer(r"__tablename__\s*=\s*['\"]([A-Za-z0-9_]+)['\"]", src):
                bslice.table_schemas.append(TableSchemaEntity(table_name=m.group(1), entity_name="OrderModel", source_anchor=controller_file))

    py_store = GraphStore(str(tmp_path), auto_index=False, schema_extractors=[_SqlAlchemyExtractor()])
    py_route = next(r for r in py_store.get_all_routes() if r["id"] == "r:py")
    py_slice = py_store.slice_by_route(py_route)
    assert [t.table_name for t in py_slice.table_schemas] == ["t_py_orders"]

    java_store = GraphStore(str(tmp_path), auto_index=False)
    java_route = next(r for r in java_store.get_all_routes() if r["id"] == "r:java")
    java_slice = java_store.slice_by_route(java_route)
    assert [t.table_name for t in java_slice.table_schemas] == ["t_order"]
    assert java_slice.table_schemas[0].primary_key == "id"


def test_graph_store_shared_file_priority2_does_not_steal_precise_targets(tmp_path: Path):
    """Priority-2 whole-file fallback must not steal targets claimed by Priority-0/1 sibling scopes in the same file."""
    db_dir = tmp_path / ".codegraph"
    db_dir.mkdir()
    conn = sqlite3.connect(str(db_dir / "codegraph.db"))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("fe:init", "function", "anonymousEffect", "OrderPage.anonymousEffect", "src/pages/OrderPage.tsx", "typescript", 5, 10),
            ("fe:del", "function", "handleDelete", "OrderPage.handleDelete", "src/pages/OrderPage.tsx", "typescript", 12, 18),
            ("fe:save", "function", "handleSave", "OrderPage.handleSave", "src/pages/OrderPage.tsx", "typescript", 20, 28),
            ("fe:view", "function", "handleView", "OrderPage.handleView", "src/pages/OrderPage.tsx", "typescript", 30, 36),
            ("cmd:list", "function", "list_orders", "orders::list_orders", "src-tauri/src/orders.rs", "rust", 1, 15),
            ("cmd:del", "function", "delete_order", "orders::delete_order", "src-tauri/src/orders.rs", "rust", 17, 30),
            ("cmd:save", "function", "save_order", "orders::save_order", "src-tauri/src/orders.rs", "rust", 32, 50),
            ("cmd:detail", "function", "get_order_detail", "orders::get_order_detail", "src-tauri/src/orders.rs", "rust", 52, 65),
        ],
    )
    meta = lambda cmd: json.dumps({"tier": "client\u2192server", "channel": "ipc", "command": cmd})
    conn.executemany(
        "INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)",
        [
            ("fe:init", "cmd:list", "calls", meta("list_orders")),
            ("fe:del", "cmd:del", "calls", meta("delete_order")),
            ("fe:save", "cmd:save", "calls", meta("save_order")),
            ("fe:save", "cmd:detail", "calls", meta("get_order_detail")),
            ("fe:view", "cmd:detail", "calls", meta("get_order_detail")),
        ],
    )
    conn.commit()
    conn.close()

    store = GraphStore(str(tmp_path), auto_index=False, schema_extractors=[])
    shared_file = (FileSpanSpec(path="src/pages/OrderPage.tsx"),)
    hits = store.discover_cross_tier_targets(
        scope_seeds=[
            ScopeSeedSpec(scope_id="list_atom", files=shared_file),
            ScopeSeedSpec(scope_id="delete_atom", files=shared_file, symbols=("handleDelete",)),
            ScopeSeedSpec(scope_id="save_atom", files=shared_file, handler_symbols=("handleSave",)),
            ScopeSeedSpec(scope_id="view_atom", files=shared_file, symbols=("handleView",)),
        ]
    )
    by_scope: dict[str, set[str]] = {}
    for h in hits:
        by_scope.setdefault(h["origin_scope_id"], set()).add(h["target_id"])

    assert by_scope["delete_atom"] == {"cmd:del"}
    assert by_scope["save_atom"] == {"cmd:save", "cmd:detail"}
    assert by_scope["view_atom"] == {"cmd:detail"}
    # Fallback scope only collects the unclaimed anonymous target, never stealing sibling targets
    assert by_scope["list_atom"] == {"cmd:list"}


def test_graph_store_sibling_seed_boundary_stop_without_breaking_multihop_hooks(tmp_path: Path):
    """Recursive CTE stops at sibling explicit/handler seeds (prio<=1) but does NOT block shared helpers inside line spans (prio=2)."""
    db_dir = tmp_path / ".codegraph"
    db_dir.mkdir()
    conn = sqlite3.connect(str(db_dir / "codegraph.db"))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("fe:load", "function", "load", "Page.load", "src/pages/Page.tsx", "typescript", 10, 20),
            ("fe:del", "function", "handleDelete", "Page.handleDelete", "src/pages/Page.tsx", "typescript", 22, 30),
            ("fe:helper", "function", "useEditHook", "Page.useEditHook", "src/pages/Page.tsx", "typescript", 32, 42),
            ("fe:fetch", "function", "fetchDetail", "Page.fetchDetail", "src/pages/Page.tsx", "typescript", 44, 50),
            ("fe:view", "function", "ViewDialog", "Page.ViewDialog", "src/pages/Page.tsx", "typescript", 55, 70),
            ("fe:edit", "function", "EditForm", "Page.EditForm", "src/pages/Page.tsx", "typescript", 75, 110),
            ("cmd:list", "function", "list_orders", "orders::list_orders", "src-tauri/src/orders.rs", "rust", 1, 12),
            ("cmd:del", "function", "delete_order", "orders::delete_order", "src-tauri/src/orders.rs", "rust", 14, 24),
            ("cmd:detail", "function", "get_order_detail", "orders::get_order_detail", "src-tauri/src/orders.rs", "rust", 26, 40),
        ],
    )
    meta = lambda cmd: json.dumps({"tier": "client\u2192server", "channel": "ipc", "command": cmd})
    conn.executemany(
        "INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)",
        [
            ("fe:load", "cmd:list", "calls", meta("list_orders")),
            ("fe:del", "cmd:del", "calls", meta("delete_order")),
            ("fe:del", "fe:load", "calls", None),  # refresh callback into sibling explicit seed
            ("fe:view", "cmd:detail", "calls", meta("get_order_detail")),
            ("fe:edit", "fe:helper", "calls", None),
            ("fe:helper", "fe:fetch", "calls", None),
            ("fe:fetch", "cmd:detail", "calls", meta("get_order_detail")),
        ],
    )
    conn.commit()
    conn.close()

    store = GraphStore(str(tmp_path), auto_index=False, schema_extractors=[])
    f_all = (FileSpanSpec(path="src/pages/Page.tsx"),)
    hits = store.discover_cross_tier_targets(
        scope_seeds=[
            ScopeSeedSpec(scope_id="list_atom", files=f_all, symbols=("load",)),
            ScopeSeedSpec(scope_id="delete_atom", files=f_all, symbols=("handleDelete",)),
            ScopeSeedSpec(scope_id="view_atom", files=f_all, symbols=("ViewDialog",)),
            ScopeSeedSpec(scope_id="edit_atom", files=f_all, symbols=("EditForm",)),
            # Line-span-only sibling covering useEditHook (seed_priority=2) must NOT block EditForm traversal
            ScopeSeedSpec(scope_id="span_other", files=(FileSpanSpec(path="src/pages/Page.tsx", start_line=31, end_line=43),)),
        ]
    )
    by_scope: dict[str, set[str]] = {}
    for h in hits:
        by_scope.setdefault(h["origin_scope_id"], set()).add(h["target_id"])

    assert by_scope["list_atom"] == {"cmd:list"}
    assert by_scope["delete_atom"] == {"cmd:del"}
    assert by_scope["view_atom"] == {"cmd:detail"}
    assert by_scope["edit_atom"] == {"cmd:detail"}


def test_workspace_hardening_graph_store_repo_index_schema_and_normalizer(tmp_path: Path):
    from case_builder.config import ProjectConfig
    from case_builder.workspace.models import BackendSlice, CallTreeNode
    from case_builder.workspace.normalizer import PathNormalizer
    from case_builder.workspace.repo_index import RepoIndex
    from case_builder.workspace.schema_extractor import JavaOrmSchemaExtractor

    # 1. RepoIndex sandboxing + extra_roots precedence consistency
    outer = tmp_path / "outer"
    repo_dir, extra_dir = outer / "repo", outer / "extra"
    (repo_dir / "src").mkdir(parents=True)
    (extra_dir / "src").mkdir(parents=True)
    (outer / "secret.txt").write_text("SECRET\n", encoding="utf-8")
    (repo_dir / "src" / "a.ts").write_text("repo\n", encoding="utf-8")
    (extra_dir / "src" / "a.ts").write_text("extra\n", encoding="utf-8")
    (extra_dir / "src" / "only_extra.ts").write_text("only_extra\n", encoding="utf-8")
    ri = RepoIndex(str(repo_dir))
    assert ri.read_text("../secret.txt") is None
    assert ri.read_text(str(outer / "secret.txt")) is None
    assert ri.sha12("../secret.txt") == ""
    h = ri.compute_hashes(["src/a.ts", "src/only_extra.ts"], extra_roots=[str(extra_dir)])
    assert ri.is_fresh(h, extra_roots=[str(extra_dir)]) is True

    # 2. GraphStore: empty-string metadata resilience, boundary-safe DTO filter, null route name/start_line safety
    db_dir = repo_dir / ".codegraph"
    db_dir.mkdir()
    conn = sqlite3.connect(str(db_dir / "codegraph.db"))
    conn.executescript(
        "CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, start_line INT, end_line INT, language TEXT);"
        "CREATE TABLE edges (source TEXT, target TEXT, kind TEXT, metadata TEXT);"
    )
    conn.executemany("INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?)", [
        ("fe1", "function", "onSubmit", "onSubmit", "src/form.ts", 1, 10, "typescript"),
        ("r1", "route", "POST /cart", "POST /cart", "src/cart_ctrl.ts", None, None, "typescript"),
        ("r_null", "route", None, None, "src/bad.ts", 1, 5, "typescript"),
        ("r2", "route", "GET /ping", "GET /ping", "src/ping.ts", 1, 5, "typescript"),
        ("m1", "method", "handle", "handle", "src/cart_ctrl.ts", 1, 10, "typescript"),
        ("m2", "function", "add", "add", "src/addToCart.ts", 1, 40, "typescript"),
        ("m3", "function", "verify", "verify", "src/readToken.ts", 1, 40, "typescript"),
        ("m4", "function", "chat", "chat", "src/convo.ts", 1, 40, "typescript"),
        ("m_dto", "method", "toMap", "toMap", "src/dto/User.ts", 1, 20, "typescript"),
    ])
    conn.executemany("INSERT INTO edges VALUES (?,?,?,?)", [
        ("fe1", "r1", "calls", json.dumps({"tier": "client\u2192server", "channel": "http", "method": "POST", "href": "/cart"})),
        ("m1", "m2", "calls", ""),
        ("r1", "m1", "references", None),
        ("m1", "m3", "calls", None),
        ("m1", "m4", "calls", None),
        ("m1", "m_dto", "calls", None),
    ])
    conn.commit()
    conn.close()

    gs = GraphStore(str(repo_dir), auto_index=False, schema_extractors=[])
    assert [(h["method"], h["path"]) for h in gs.discover_cross_tier_targets(["src/form.ts"])] == [("POST", "/cart")]
    meta_ids = {n.node_id for n in gs.query_call_tree_meta("r1", target_kind="route", lang="typescript").nodes}
    assert {"m1", "m2", "m3", "m4"} <= meta_ids and "m_dto" not in meta_ids
    routes = gs.get_all_routes()
    assert {r["id"] for r in routes} == {"r1", "r2"}
    r1_route = next(r for r in routes if r["id"] == "r1")
    assert gs.slice_by_route(r1_route).controller_line == 0

    # 3. JavaOrmSchemaExtractor: JpaRepository<Entity, ID>, MyBatis XML comment/tag hygiene, @TableName(value=...) / @Table(schema=..., name=...)
    assert [m.group(1) or m.group(2) for m in JavaOrmSchemaExtractor._GENERIC_ENTITY_RE.finditer("JpaRepository<Invoice, Long> ServiceImpl<OrderMapper, Order>")] == ["Invoice", "Order"]
    xml = (
        '<mapper namespace="com.acme.OrderMapper">'
        '<!-- <resultMap id="Old" type="OldOrder"><id column="legacy_pk" property="id"/></resultMap> -->'
        '<resultMap id="Base" type="com.acme.Order"><id column="order_id" property="id"/></resultMap>'
        '<update parameterType="com.acme.Order" id="u">UPDATE t_order SET name=#{name}</update>'
        "</mapper>"
    )
    bs = BackendSlice(endpoint="POST /orders", call_tree=[
        CallTreeNode(node_id="x1", kind="sql_mapper", name="OrderMapper.xml", file_path="OrderMapper.xml", start_line=1, end_line=5, depth=2, code_snippet=xml),
        CallTreeNode(node_id="e1", kind="class", name="Order", file_path="Order.java", start_line=1, end_line=2, depth=3, code_snippet='@TableName(value = "t_order_v2", autoResultMap = true)\npublic class Order {}'),
        CallTreeNode(node_id="e2", kind="class", name="User", file_path="User.java", start_line=1, end_line=2, depth=3, code_snippet='@Table(schema = "public", name = "t_user")\npublic class User {}'),
    ])
    JavaOrmSchemaExtractor._extract_table_schemas(bs)
    by_tbl = {t.table_name: t for t in bs.table_schemas}
    assert "parameterType" not in by_tbl
    assert by_tbl["t_order"].primary_key == "order_id"
    assert "t_order_v2" in by_tbl and "t_user" in by_tbl

    # 4. PathNormalizer: stacked prefixes, ANY priority, method=None safety, wildcard overlap rejection, Spring regex braces
    norm = PathNormalizer()
    assert norm.routes_match("/backend/api/users", "/users") is True
    assert norm.routes_match("/gateway/api/users", "/users") is True
    assert PathNormalizer._normalize_path_params("/files/{code:[a-z]{2,4}}") == "/files/{param}"
    assert norm.find_best_route_match("/users/{id}", "GET", [{"method": "DELETE", "path": "/users/{id}"}, {"method": "ANY", "path": "/users/{id}"}])["method"] == "ANY"
    assert norm.find_best_route_match("/users", "GET", [{"method": None, "path": "/users"}]) is not None
    assert norm.find_best_route_match("/orders/{id}/{action}", "GET", [{"method": "GET", "path": "/{tenant}/{resource}"}]) is None


def test_workspace_round2_hardening_regressions(tmp_path: Path):
    """Covers all 15 Round-2 interrogation findings across schema_extractor, normalizer, and graph_store."""
    from case_builder.config import ProjectConfig
    from case_builder.workspace.models import BackendSlice, CallTreeNode
    from case_builder.workspace.normalizer import PathNormalizer
    from case_builder.workspace.repo_index import RepoIndex
    from case_builder.workspace.schema_extractor import JavaOrmSchemaExtractor

    def _extract(code: str, file_path: str, kind: str = "sql_mapper", name: str = "M"):
        bs = BackendSlice(
            route_path="/t",
            controller_file="Ctrl.java",
            call_tree=[CallTreeNode(node_id="n1", kind=kind, name=name, file_path=file_path, start_line=1, end_line=20, depth=1, code_snippet=code)],
        )
        JavaOrmSchemaExtractor._extract_table_schemas(bs)
        return bs.table_schemas

    # #1 CDATA SQL preserved (including < and > comparisons inside CDATA)
    xml_cdata = '<mapper namespace="M"><select id="s"><![CDATA[ SELECT id FROM t_orders WHERE amount < 100 AND qty > 0 ]]></select></mapper>'
    assert [t.table_name for t in _extract(xml_cdata, "OrderMapper.xml")] == ["t_orders"]

    # #9 Nested parentheses in @Table / @TableName
    java_idx = '@Table(indexes = {@Index(name = "idx_user_email", columnList = "email")}, name = "t_users")\npublic class User {}'
    java_uc = '@Table(uniqueConstraints = {@UniqueConstraint(columnNames = {"code"})}, name = "t_roles")\npublic class Role {}'
    assert [t.table_name for t in _extract(java_idx, "User.java", kind="class", name="User")] == ["t_users"]
    assert [t.table_name for t in _extract(java_uc, "Role.java", kind="class", name="Role")] == ["t_roles"]

    # #10 Long license header (>1024 bytes) still indexed for Entity and XML namespace
    cat_root = tmp_path / "cat"
    (cat_root / "entity").mkdir(parents=True)
    (cat_root / "mapper").mkdir(parents=True)
    long_hdr = "/*\n" + (" * Copyright header line 1234567890\n" * 45) + " */\n"
    (cat_root / "entity" / "OrderEntity.java").write_text(long_hdr + '@Table(name = "t_big")\npublic class OrderEntity {}\n', encoding="utf-8")
    (cat_root / "mapper" / "OrderMapper.xml").write_text(
        '<?xml version="1.0"?>\n<!--\n' + ("license line 1234567890\n" * 50) + '-->\n<mapper namespace="com.acme.CustomNs"><select id="s">SELECT * FROM t_late</select></mapper>\n',
        encoding="utf-8",
    )
    ext = JavaOrmSchemaExtractor()
    _, by_ns, _, entity_idx = ext._ensure_xml_catalog(str(cat_root), RepoIndex(str(cat_root)), ProjectConfig(), ext._DB_VENDOR_RE)
    assert "orderentity" in entity_idx and "com.acme.customns" in by_ns

    # #11 JOIN tables extracted; #15 EXTRACT(YEAR FROM col) does not create phantom table
    xml_join_ext = (
        '<mapper namespace="M"><select id="s">'
        'SELECT EXTRACT(YEAR FROM created_at), o.id FROM t_orders o LEFT JOIN t_users u ON o.uid=u.id INNER JOIN t_items i ON o.id=i.oid'
        "</select></mapper>"
    )
    assert [t.table_name for t in _extract(xml_join_ext, "JoinMapper.xml")] == ["t_orders", "t_users", "t_items"]

    # #12 Multi-table XML does not cross-pollute resultMap onto unrelated tables
    xml_multi = (
        '<mapper namespace="M">'
        '<resultMap id="OrderMap" type="com.acme.OrderEntity"><id column="order_id" property="orderId"/><result column="total" property="total"/></resultMap>'
        '<select id="s" resultMap="OrderMap">SELECT order_id FROM t_orders</select>'
        '<insert id="log">INSERT INTO t_audit_log (msg) VALUES (\'ok\')</insert>'
        "</mapper>"
    )
    multi = {t.table_name: t for t in _extract(xml_multi, "MultiMapper.xml")}
    assert multi["t_orders"].entity_name == "OrderEntity" and multi["t_orders"].primary_key == "order_id"
    assert multi["t_audit_log"].entity_name == "" and multi["t_audit_log"].primary_key == "" and multi["t_audit_log"].key_columns == []

    # #7 Exact HTTP method beats ANY/ALL even when prefix stripping is required; #8 {param}+generic overlap rejected; #14 case-insensitive prefix stripping
    norm = PathNormalizer(global_prefixes=["/api"])
    assert norm.find_best_route_match("/orders", "POST", [{"method": "ANY", "path": "/api/orders"}, {"method": "POST", "path": "/api/orders"}])["method"] == "POST"
    assert norm.find_best_route_match("/orders", "POST", [{"method": "ANY", "path": "/orders"}, {"method": "POST", "path": "/api/orders"}])["method"] == "POST"
    assert norm.find_best_route_match("/orders/{id}/list", "GET", [{"method": "GET", "path": "/{id}/list"}]) is None
    assert "/orders" in norm.generate_candidate_paths("/API/orders")

    # #13 Proxy regex discovers ^/prod-api, nested rewrite {}, and 3-segment prefixes
    proxy_root = tmp_path / "proxy"
    proxy_root.mkdir()
    (proxy_root / "vite.config.ts").write_text(
        "export default { server: { proxy: {\n"
        "  '^/prod-api': { target: 'http://localhost:8080' },\n"
        "  '/nested': { rewrite: (p) => { return p.replace(/^\\/nested/, ''); }, target: 'http://localhost:8080' },\n"
        "  '/v1/tenant/api': { target: 'http://localhost:8080' },\n"
        "} } }",
        encoding="utf-8",
    )
    discovered = set(PathNormalizer.from_project(str(proxy_root)).prefixes)
    assert {"/prod-api", "/nested", "/v1/tenant/api"} <= discovered

    # #2, #3, #4, #5, #6 GraphStore regressions
    # #6 matches_ignore_patterns exact glob & segment semantics
    assert GraphStore.matches_ignore_patterns("src/nested/app.ts", ("/*.ts",)) is False
    assert GraphStore.matches_ignore_patterns("app.ts", ("/*.ts",)) is True
    assert GraphStore.matches_ignore_patterns("src/case_builder/a.py", ("/build",)) is False
    assert GraphStore.matches_ignore_patterns("build/out.py", ("/build",)) is True
    assert GraphStore.matches_ignore_patterns("src/contest/a.py", ("test",)) is False
    assert GraphStore.matches_ignore_patterns("src/test/a.py", ("test",)) is True
    assert GraphStore.matches_ignore_patterns("src/gen/a.ts", ("src/**/gen/*.ts",)) is True
    assert GraphStore.matches_ignore_patterns("src/x/y/gen/a.ts", ("src/**/gen/*.ts",)) is True

    # #2 (file_path=None + whitespace), #3 (enclosing basename isolation), #4 (mixed-case language), #5 (SQL LIMIT starvation)
    gs_root = tmp_path / "gs"
    db_dir = gs_root / ".codegraph"
    db_dir.mkdir(parents=True)
    conn = sqlite3.connect(str(db_dir / "codegraph.db"))
    conn.executescript(
        "CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT);"
        "CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT);"
        "CREATE VIRTUAL TABLE nodes_fts USING fts5(id UNINDEXED, name, qualified_name, file_path);"
    )
    nodes = [
        ("n_a", "function", "foo", "a.foo", "src/a/index.ts", "typescript", 1, 10),
        ("n_b", "function", "bar", "b.bar", "src/b/index.ts", "typescript", 40, 80),
        ("r_nullfp", "route", "GET /nullfp", "GET /nullfp", None, "Java", 1, 1),
        ("r_spaces", "route", "POST  /api/orders", "POST  /api/orders", "src/OrderCtrl.java", "Java", 1, 1),
        ("r_tab", "route", "POST\t/api/tab", "POST\t/api/tab", "src/TabCtrl.java", "Java", 1, 1),
        ("m_ctrl", "method", "create", "OrderCtrl.create", "src/OrderCtrl.java", "Java", 2, 20),
        ("m_svc", "method", "save", "OrderSvc.save", "src/OrderSvc.java", "Java", 5, 30),
        ("i_svc", "interface", "OrderSvc", "OrderSvc", "src/OrderSvc.java", "Java", 1, 4),
        ("c_impl", "class", "OrderSvcImpl", "OrderSvcImpl", "src/OrderSvcImpl.java", "Java", 1, 40),
        ("r_lim", "route", "GET /items", "GET /items", "src/Ctrl.ts", "typescript", 1, 1),
        ("m_lim0", "function", "handler", "Ctrl.handler", "src/Ctrl.ts", "typescript", 2, 20),
        ("t_lim1", "function", "mockA", "mockA", "__tests__/a.ts", "typescript", 1, 20),
        ("t_lim2", "function", "mockB", "mockB", "__tests__/b.ts", "typescript", 1, 20),
        ("m_real", "function", "realSvc", "realSvc", "src/svc.ts", "typescript", 1, 20),
        ("real_srch", "function", "createOrder", "orders.createOrder", "src/orders/service.ts", "typescript", 1, 20),
    ] + [
        (f"ign_impl_{k}", "class", f"M{k}", f"M{k}", f"node_modules/p/M{k}.java", "Java", 1, 10) for k in range(8)
    ] + [
        (f"ign_srch_{k}", "function", "createOrder", "createOrder", f"node_modules/a{k}/f.ts", "typescript", 1, 10) for k in range(50)
    ]
    edges = [
        ("r_spaces", "m_ctrl", "references", None),
        ("m_ctrl", "m_svc", "calls", None),
        ("c_impl", "i_svc", "implements", None),
        ("r_lim", "m_lim0", "references", None),
        ("m_lim0", "t_lim1", "calls", None),
        ("m_lim0", "t_lim2", "calls", None),
        ("m_lim0", "m_real", "calls", None),
    ] + [(f"ign_impl_{k}", "i_svc", "implements", None) for k in range(8)]
    conn.executemany("INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?)", nodes)
    conn.executemany("INSERT INTO edges (source, target, kind, metadata) VALUES (?,?,?,?)", edges)
    conn.executemany("INSERT INTO nodes_fts VALUES (?,?,?,?)", [(n[0], n[2] or "", n[3] or "", n[4] or "") for n in nodes])
    conn.commit()
    conn.close()

    cfg = ProjectConfig.model_validate({"backend_slicing": {"max_slice_nodes": 2}})
    gs = GraphStore(str(gs_root), auto_index=False, project_config=cfg, schema_extractors=[])

    # #3 find_enclosing_node does not leak across directories with same basename
    assert gs.find_enclosing_node("src/a/index.ts", 50) is None
    assert gs.find_enclosing_node("src/a/index.ts", 5) == (1, 10)

    # #2 routes normalize file_path=None -> "", trim spaces, handle tabs, and slice_by_route does not crash
    routes_by_id = {r["id"]: r for r in gs.get_all_routes()}
    assert routes_by_id["r_nullfp"]["file_path"] == ""
    assert gs.slice_by_route(routes_by_id["r_nullfp"]).controller_file == ""
    assert routes_by_id["r_spaces"]["method"] == "POST" and routes_by_id["r_spaces"]["path"] == "/api/orders"
    assert routes_by_id["r_tab"]["method"] == "POST" and routes_by_id["r_tab"]["path"] == "/api/tab"

    # #4 mixed-case "Java" language traversed in call_tree & explore_node_graph
    assert [n.node_id for n in gs.query_call_tree_meta("r_spaces", target_kind="route").nodes] == ["m_ctrl", "m_svc", "c_impl"]
    explored = gs.explore_node_graph({"id": "m_ctrl", "kind": "method", "file_path": "src/OrderCtrl.java", "language": "Java"})
    assert [x["id"] for x in explored["outgoing"]] == ["m_svc"]
    assert [x["id"] for x in explored["implementations"]] == ["c_impl"]

    # #5 SQL LIMIT does not starve real nodes behind ignored/test paths
    assert [n.node_id for n in gs.query_call_tree_meta("r_lim", target_kind="route", lang="typescript").nodes] == ["m_lim0", "m_real"]
    srch_hits, used_fts = gs.search_nodes("createOrder", limit=5)
    assert used_fts is True and [h["id"] for h in srch_hits] == ["real_srch"]
