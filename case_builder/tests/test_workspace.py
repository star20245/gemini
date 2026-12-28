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
