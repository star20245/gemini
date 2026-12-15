"""Tests for workspace layer: RepoIndex, PathNormalizer, and GraphStore."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from case_builder.workspace import GraphStore, PathNormalizer, RepoIndex


def test_repo_index_caching_and_freshness(tmp_path: Path):
    f = tmp_path / "src" / "app.ts"
    f.parent.mkdir(parents=True)
    f.write_text("line1\nline2\n", encoding="utf-8")

    idx = RepoIndex(str(tmp_path))
    assert idx.line_count("src/app.ts") == 2
    hashes = idx.compute_hashes(["src/app.ts"])
    assert "src/app.ts" in hashes
    assert idx.is_fresh(hashes)

    # Modify file and verify freshness invalidates
    f.write_text("line1\nline2\nline3\n", encoding="utf-8")
    assert not idx.is_fresh(hashes)
    assert idx.line_count("src/app.ts") == 3


def test_path_normalizer_prefixes_suffixes_and_params(tmp_path: Path):
    (tmp_path / "vite.config.ts").write_text(
        "export default { server: { proxy: { '/gw-api': { target: 'http://localhost:8080' } } } }",
        encoding="utf-8",
    )
    (tmp_path / "application.yml").write_text("server:\n  servlet:\n    context-path: /erp\n", encoding="utf-8")

    norm = PathNormalizer.from_project(str(tmp_path))
    routes = [
        {"id": "r1", "method": "POST", "path": "/erp/order/save", "file_path": "OrderController.java", "start_line": 10},
        {"id": "r2", "method": "GET", "path": "/order/{id}/detail", "file_path": "OrderController.java", "start_line": 20},
    ]

    hit1 = norm.find_best_route_match("/gw-api/order/save.do", "POST", routes)
    assert hit1 is not None and hit1["id"] == "r1"

    hit2 = norm.find_best_route_match("/api/order/${orderId}/detail", "GET", routes)
    assert hit2 is not None and hit2["id"] == "r2"


def test_graph_store_route_cte_cross_tier_and_enclosing(tmp_path: Path):
    cg_dir = tmp_path / ".codegraph"
    cg_dir.mkdir()
    db_path = cg_dir / "codegraph.db"

    src_dir = tmp_path / "src"
    (src_dir / "pages").mkdir(parents=True)
    (src_dir / "backend").mkdir(parents=True)
    (src_dir / "pages" / "Orders.tsx").write_text("import { invoke } from '@tauri-apps/api';\nexport function load() { return invoke('list_orders'); }\n", encoding="utf-8")
    (src_dir / "backend" / "orders.rs").write_text("pub fn list_orders() {\n    query_db();\n}\npub fn query_db() {\n    // SELECT * FROM t_orders\n}\n", encoding="utf-8")

    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("fe:1", "function", "load", "load", "src/pages/Orders.tsx", "tsx", 2, 2),
            ("be:1", "function", "list_orders", "list_orders", "src/backend/orders.rs", "rust", 1, 3),
            ("be:2", "function", "query_db", "query_db", "src/backend/orders.rs", "rust", 4, 6),
        ],
    )
    conn.execute(
        "INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)",
        ("fe:1", "be:1", "calls", json.dumps({"tier": "client→server", "channel": "ipc", "command": "list_orders"})),
    )
    conn.execute("INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)", ("be:1", "be:2", "calls", None))
    conn.commit()
    conn.close()

    store = GraphStore(str(tmp_path), auto_index=False)
    targets = store.discover_cross_tier_targets(["src/pages/Orders.tsx"])
    assert len(targets) == 1
    assert targets[0]["method"] == "IPC"
    assert targets[0]["path"] == "list_orders"

    bslice = store.slice_by_symbol(targets[0])
    assert bslice.matched
    names = {n.name for n in bslice.call_tree}
    assert {"list_orders", "query_db"} <= names

    enc = store.find_enclosing_node("src/backend/orders.rs", 2)
    assert enc == (1, 3)


def test_budget_primitives_hard_cap_and_fair_conservation():
    from case_builder.utils import allocate_fair_budget, clamp_budget

    # Hard cap always dominates floor & desired
    assert clamp_budget(3, hard_cap=1, policy_cap=4, floor=2) == 1
    assert clamp_budget(6, hard_cap=9, policy_cap=4, floor=2) == 4
    assert clamp_budget(1, hard_cap=9, policy_cap=4, floor=2) == 2
    assert clamp_budget(3, hard_cap=0, policy_cap=4, floor=2) == 0

    # Max-min fair water-filling never exceeds total_cap (even for >=9 components)
    needs_10 = {f"c{i}": 2000 for i in range(10)}
    alloc_10 = allocate_fair_budget(needs_10, 8000)
    assert sum(alloc_10.values()) == 8000
    assert all(v == 800 for v in alloc_10.values())

    # Small consumer gets 100% of need, surplus flows to larger consumers
    alloc_mix = allocate_fair_budget({"small": 500, "mid": 3000, "big": 5000}, 4000)
    assert alloc_mix == {"small": 500, "mid": 1750, "big": 1750}
    assert sum(alloc_mix.values()) <= 4000


def test_path_normalizer_route_ssot_protocols_and_custom_suffixes():
    norm = PathNormalizer(context_paths=["/erp"], strip_suffixes=[".act"])

    assert PathNormalizer.split_route_spec("RPC OrderService.create") == ("RPC", "OrderService.create")
    assert PathNormalizer.split_route_spec("EVENT order:paid") == ("EVENT", "order:paid")
    assert norm.routes_match("POST /api/order/save.act", "POST /erp/order/save")
    assert norm.routes_match("POST /order/save/", "POST /order/save")
    assert not norm.routes_match("POST /order/save", "PUT /order/save")
    assert not norm.routes_match("POST /orders", "POST /orders/{id}/delete")
    assert norm.routes_match("IPC list_orders", "list_orders", method_b="IPC")
    # Custom strip_suffixes must NOT force-inject legacy .do
    assert "/order/save.do" not in norm.generate_candidate_paths("/order/save")


def test_graph_store_prunes_leaf_accessors_but_preserves_delegating_wrappers(tmp_path: Path):
    cg_dir = tmp_path / ".codegraph"
    cg_dir.mkdir()
    db_path = cg_dir / "codegraph.db"

    src_dir = tmp_path / "src"
    (src_dir / "vo").mkdir(parents=True)
    (src_dir / "order_controller.ts").write_text(
        "export class OrderController {\n"
        "  createOrder() {\n"
        "    const u = getCurrentUser();\n"
        "    return orderService.createOrder(u);\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    (src_dir / "order_model.ts").write_text(
        "export class OrderModel {\n"
        "  getName() { return this.name; }\n"
        "  isDraft() { return this.status === 'draft'; }\n"
        "}\n",
        encoding="utf-8",
    )
    (src_dir / "order_vo.ts").write_text(
        "export class OrderVO {\n"
        "  toSummary() {\n"
        "    return { ok: true };\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    (src_dir / "vo" / "order_view.ts").write_text(
        "export function renderVo() {\n"
        "  return 'ok';\n"
        "}\n",
        encoding="utf-8",
    )
    (src_dir / "auth_context.ts").write_text(
        "export function getCurrentUser() {\n"
        "  return loadAuthenticatedUser();\n"
        "}\n"
        "export function loadAuthenticatedUser() {\n"
        "  return { id: 1, role: 'admin' };\n"
        "}\n",
        encoding="utf-8",
    )
    (src_dir / "order_service.ts").write_text("export interface OrderService { createOrder(): void; }\n", encoding="utf-8")
    (src_dir / "order_service_impl.ts").write_text(
        "export class OrderServiceImpl implements OrderService {\n"
        "  createOrder() {\n"
        "    persistOrder();\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    (src_dir / "order_repo.ts").write_text("export function persistOrder() {\n  return true;\n}\n", encoding="utf-8")

    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("route:1", "route", "POST /orders", "POST /orders", "src/order_controller.ts", "typescript", 1, 1),
            ("ctrl:create", "method", "createOrder", "OrderController.createOrder", "src/order_controller.ts", "typescript", 2, 5),
            ("leaf:getName", "method", "getName", "OrderModel.getName", "src/order_model.ts", "typescript", 2, 2),
            ("leaf:isDraft", "method", "isDraft", "OrderModel.isDraft", "src/order_model.ts", "typescript", 3, 3),
            ("vo:toSummary", "method", "toSummary", "OrderVO.toSummary", "src/order_vo.ts", "typescript", 2, 4),
            ("vo:renderVo", "function", "renderVo", "renderVo", "src/vo/order_view.ts", "typescript", 1, 3),
            ("wrap:getCurrentUser", "function", "getCurrentUser", "getCurrentUser", "src/auth_context.ts", "typescript", 1, 3),
            ("auth:loadUser", "function", "loadAuthenticatedUser", "loadAuthenticatedUser", "src/auth_context.ts", "typescript", 4, 6),
            ("iface:OrderService", "interface", "OrderService", "OrderService", "src/order_service.ts", "typescript", 1, 1),
            ("impl:OrderServiceImpl", "class", "OrderServiceImpl", "OrderServiceImpl", "src/order_service_impl.ts", "typescript", 1, 5),
            ("impl:createOrder", "method", "createOrder", "OrderServiceImpl.createOrder", "src/order_service_impl.ts", "typescript", 2, 4),
            ("repo:persistOrder", "function", "persistOrder", "persistOrder", "src/order_repo.ts", "typescript", 1, 3),
        ],
    )
    conn.executemany(
        "INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)",
        [
            ("route:1", "ctrl:create", "references", None),
            ("ctrl:create", "leaf:getName", "calls", None),
            ("ctrl:create", "vo:toSummary", "calls", None),
            ("ctrl:create", "wrap:getCurrentUser", "calls", None),
            ("wrap:getCurrentUser", "auth:loadUser", "calls", None),
            ("ctrl:create", "iface:OrderService", "references", None),
            ("impl:OrderServiceImpl", "iface:OrderService", "implements", None),
            ("impl:createOrder", "leaf:isDraft", "calls", None),
            ("impl:createOrder", "vo:renderVo", "calls", None),
            ("impl:createOrder", "repo:persistOrder", "calls", None),
        ],
    )
    conn.commit()
    conn.close()

    store = GraphStore(str(tmp_path), auto_index=False)
    routes = store.get_all_routes()
    assert len(routes) == 1

    bslice = store.slice_by_route(routes[0])
    names = {n.name for n in bslice.call_tree}

    # Pure leaf accessors & cross-language VO methods/functions must be pruned (both CTE and implements expansion)
    assert "getName" not in names
    assert "isDraft" not in names
    assert "toSummary" not in names
    assert "renderVo" not in names

    # 3-line delegating wrapper with outgoing calls edge & its downstream callee must be preserved
    assert {"createOrder", "getCurrentUser", "loadAuthenticatedUser", "OrderServiceImpl", "persistOrder"} <= names


def test_graph_store_prunes_snake_case_leaf_accessors_and_preserves_wrappers(tmp_path: Path):
    """GraphStore prunes <=4-line zero-outdegree snake_case accessors while preserving delegating wrappers and longer queries."""
    import sqlite3

    db_dir = tmp_path / ".codegraph"
    db_dir.mkdir()
    db_path = db_dir / "codegraph.db"

    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "orders.py").write_text(
        "def create_order(req):\n"
        "    user = get_current_user()\n"
        "    return get_order_summary(user)\n\n"
        "def get_name(obj):\n"
        "    return obj.name\n\n"
        "def set_status(obj, v):\n"
        "    obj.status = v\n\n"
        "def is_draft(obj):\n"
        "    return obj.status == 'draft'\n\n"
        "def get_current_user():\n"
        "    return load_authenticated_user()\n\n"
        "def load_authenticated_user():\n"
        "    return {'id': 1}\n\n"
        "def get_order_summary(user):\n"
        "    total = 0\n"
        "    count = 0\n"
        "    if user:\n"
        "        count += 1\n"
        "    return {'total': total, 'count': count}\n",
        encoding="utf-8",
    )

    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("route:py", "route", "POST /orders", "POST /orders", "app/orders.py", "python", 1, 1),
            ("fn:create", "function", "create_order", "orders.create_order", "app/orders.py", "python", 1, 3),
            ("leaf:get_name", "function", "get_name", "orders.get_name", "app/orders.py", "python", 5, 6),
            ("leaf:set_status", "function", "set_status", "orders.set_status", "app/orders.py", "python", 8, 9),
            ("leaf:is_draft", "function", "is_draft", "orders.is_draft", "app/orders.py", "python", 11, 12),
            ("wrap:get_current_user", "function", "get_current_user", "orders.get_current_user", "app/orders.py", "python", 14, 15),
            ("fn:load_user", "function", "load_authenticated_user", "orders.load_authenticated_user", "app/orders.py", "python", 17, 18),
            ("fn:get_order_summary", "function", "get_order_summary", "orders.get_order_summary", "app/orders.py", "python", 20, 26),
        ],
    )
    conn.executemany(
        "INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)",
        [
            ("route:py", "fn:create", "references", None),
            ("fn:create", "leaf:get_name", "calls", None),
            ("fn:create", "leaf:set_status", "calls", None),
            ("fn:create", "leaf:is_draft", "calls", None),
            ("fn:create", "wrap:get_current_user", "calls", None),
            ("wrap:get_current_user", "fn:load_user", "calls", None),
            ("fn:create", "fn:get_order_summary", "calls", None),
        ],
    )
    conn.commit()
    conn.close()

    store = GraphStore(str(tmp_path), auto_index=False)
    routes = store.get_all_routes()
    assert len(routes) == 1

    bslice = store.slice_by_route(routes[0])
    names = {n.name for n in bslice.call_tree}

    # Pure leaf snake_case accessors (<= 4 lines, zero outgoing calls) must be pruned
    assert "get_name" not in names
    assert "set_status" not in names
    assert "is_draft" not in names

    # Thin delegating wrapper (+ downstream callee) and >4-line business query must be preserved
    assert {"create_order", "get_current_user", "load_authenticated_user", "get_order_summary"} <= names


