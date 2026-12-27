"""Unit tests for v5 M1 GraphStore upgrades: ScopeSeedSpec cross-tier isolation and zero-disk-IO query_call_tree_meta."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from case_builder.manifest import ManifestV3
from case_builder.workspace import (
    FileSpanSpec,
    GraphStore,
    ScopeSeedSpec,
    estimate_merged_backend_budget,
)


def test_discover_cross_tier_targets_scope_seeds_isolate_single_file_sections(tmp_path: Path):
    """ScopeSeedSpec isolates symbols[] and files[].lines within a single giant page file even with an outer wrapper component."""
    db_dir = tmp_path / ".codegraph"
    db_dir.mkdir()
    conn = sqlite3.connect(str(db_dir / "codegraph.db"))
    conn.execute(
        "CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, "
        "file_path TEXT, language TEXT, start_line INT, end_line INT)"
    )
    conn.execute(
        "CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)"
    )
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            # Outer page component spans L1-200 and calls both inner handlers; line-span seeds must NOT leak through it
            ("fe:wrap", "component", "ChannelsPage", "ChannelsPage", "src/pages/ChannelsPage.tsx", "tsx", 1, 200),
            ("fe:list", "function", "loadChannels", "ChannelsPage.loadChannels", "src/pages/ChannelsPage.tsx", "tsx", 20, 40),
            ("fe:save", "function", "handleSave", "ChannelsPage.handleSave", "src/pages/ChannelsPage.tsx", "tsx", 120, 150),
            ("fe:api_list", "function", "apiList", "api.apiList", "src/api/channels.ts", "typescript", 1, 5),
            ("fe:api_save", "function", "apiSave", "api.apiSave", "src/api/channels.ts", "typescript", 10, 15),
            ("be:list", "function", "list_channels", "list_channels", "src-tauri/src/channels.rs", "rust", 10, 40),
            ("be:save", "function", "save_channel", "save_channel", "src-tauri/src/channels.rs", "rust", 50, 95),
        ],
    )
    conn.executemany(
        "INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)",
        [
            ("fe:wrap", "fe:list", "calls", None),
            ("fe:wrap", "fe:save", "calls", None),
            ("fe:list", "fe:api_list", "calls", None),
            ("fe:save", "fe:api_save", "calls", None),
            (
                "fe:api_list",
                "be:list",
                "calls",
                json.dumps({"tier": GraphStore.CROSS_TIER_CLIENT_TO_SERVER, "channel": "ipc", "command": "list_channels"}),
            ),
            (
                "fe:api_save",
                "be:save",
                "calls",
                json.dumps({"tier": GraphStore.CROSS_TIER_CLIENT_TO_SERVER, "channel": "ipc", "command": "save_channel"}),
            ),
        ],
    )
    conn.commit()
    conn.close()

    store = GraphStore(str(tmp_path), auto_index=False)
    seeds = [
        # Scope 1: explicit symbol-level seed (priority 0)
        ScopeSeedSpec(
            scope_id="main_list",
            files=(FileSpanSpec(path="src/pages/ChannelsPage.tsx"),),
            symbols=("loadChannels",),
        ),
        # Scope 2: line-span seed on the same file (priority 1, strictly contained -> excludes outer fe:wrap)
        ScopeSeedSpec(
            scope_id="edit_modal",
            files=(FileSpanSpec(path="src/pages/ChannelsPage.tsx", start_line=101, end_line=200),),
        ),
    ]
    targets = store.discover_cross_tier_targets(scope_seeds=seeds, max_fe_depth=4)
    assert len(targets) == 2
    by_scope = {t["origin_scope_id"]: t for t in targets}
    assert set(by_scope.keys()) == {"main_list", "edit_modal"}
    assert by_scope["main_list"]["path"] == "list_channels"
    assert by_scope["main_list"]["seed_priority"] == 0
    assert by_scope["main_list"]["origin_file"] == "src/pages/ChannelsPage.tsx"
    assert by_scope["edit_modal"]["path"] == "save_channel"
    assert by_scope["edit_modal"]["seed_priority"] == 1
    assert by_scope["edit_modal"]["origin_file"] == "src/pages/ChannelsPage.tsx"

    # Unmatched explicit symbols[] cleanly falls back to explicit line span (priority 1)
    fallback_targets = store.discover_cross_tier_targets(
        scope_seeds=[
            ScopeSeedSpec(
                scope_id="fallback_modal",
                files=(FileSpanSpec(path="src/pages/ChannelsPage.tsx", start_line=101, end_line=200),),
                symbols=("nonExistentSymbol",),
            )
        ],
        max_fe_depth=4,
    )
    assert len(fallback_targets) == 1
    assert fallback_targets[0]["origin_scope_id"] == "fallback_modal"
    assert fallback_targets[0]["path"] == "save_channel"
    assert fallback_targets[0]["seed_priority"] == 1

    # Legacy entry_files call stays 100% compatible (priority 2, empty origin_scope_id)
    legacy = store.discover_cross_tier_targets(["src/pages/ChannelsPage.tsx"], max_fe_depth=4)
    assert {t["path"] for t in legacy} == {"list_channels", "save_channel"}
    assert all(t["origin_scope_id"] == "" and t["seed_priority"] == 2 for t in legacy)


def test_discover_cross_tier_targets_unions_line_spans_and_handler_symbols_and_keeps_multifile_scopes(tmp_path: Path):
    """P1 regression: derived handler_symbols NEVER suppress mount/query calls inside files[].lines, and multi-file scopes never drop sibling files."""
    db_dir = tmp_path / ".codegraph"
    db_dir.mkdir()
    conn = sqlite3.connect(str(db_dir / "codegraph.db"))
    conn.execute(
        "CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, "
        "file_path TEXT, language TEXT, start_line INT, end_line INT)"
    )
    conn.execute(
        "CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)"
    )
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("fe:wrap", "component", "ChannelsPage", "ChannelsPage", "src/pages/ChannelsPage.tsx", "tsx", 1, 200),
            # Mounted query function inside [1, 60] (NOT attached to any button)
            ("fe:load", "function", "loadChannels", "ChannelsPage.loadChannels", "src/pages/ChannelsPage.tsx", "tsx", 10, 25),
            # Button handler inside [1, 60]
            ("fe:del", "function", "handleDelete", "ChannelsPage.handleDelete", "src/pages/ChannelsPage.tsx", "tsx", 30, 50),
            # Sibling section [101, 200] in the same file
            ("fe:modal", "function", "openModal", "ChannelsPage.openModal", "src/pages/ChannelsPage.tsx", "tsx", 120, 150),
            # Separate modal component file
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

    # Build ScopeSeedSpecs via ManifestV3.to_scope_seeds() (the real production pipeline path)
    manifest = ManifestV3.model_validate({
        "version": 3,
        "features": [{
            "feature_id": "channels_page",
            "title": "渠道管理",
            "scopes": [
                {
                    "scope_id": "main_list",
                    "files": [{"path": "src/pages/ChannelsPage.tsx", "lines": [1, 60]}],
                    # symbols[] intentionally empty: has button handleDelete + mounted loadChannels in [1, 60]
                    "actions": [{
                        "name": "删除",
                        "handler": "handleDelete(row)",
                        "file": "src/pages/ChannelsPage.tsx",
                        "line": 40,
                        "origin": "local",
                    }],
                },
                {
                    "scope_id": "channel_form",
                    # Spans 2 files, with explicit symbols[] matching ONLY ChannelForm.tsx -> ChannelsPage.tsx[101,200] MUST NOT be dropped
                    "files": [
                        {"path": "src/components/ChannelForm.tsx"},
                        {"path": "src/pages/ChannelsPage.tsx", "lines": [101, 200]},
                    ],
                    "symbols": ["handleSubmit"],
                },
            ],
        }],
    })
    seeds = manifest.features[0].to_scope_seeds()
    assert seeds[0].symbols == () and seeds[0].handler_symbols == ("handleDelete",)
    assert seeds[1].symbols == ("handleSubmit",)

    store = GraphStore(str(tmp_path), auto_index=False)
    targets = store.discover_cross_tier_targets(scope_seeds=seeds, max_fe_depth=4)
    paths_by_scope: dict[str, set[str]] = {}
    for t in targets:
        paths_by_scope.setdefault(t["origin_scope_id"], set()).add(t["path"])

    # Both mount-triggered list_channels AND button-triggered delete_channel are discovered (and modal get_presets does NOT leak in)
    assert paths_by_scope["main_list"] == {"list_channels", "delete_channel"}
    # Both ChannelForm.tsx (via explicit symbol) AND ChannelsPage.tsx[101, 200] (via line span) are discovered
    assert paths_by_scope["channel_form"] == {"save_channel", "get_presets"}

    # Shared unspanned file without lines isolates cleanly via distinct handler_symbols
    shared_targets = store.discover_cross_tier_targets(
        scope_seeds=[
            ScopeSeedSpec(scope_id="s_del", files=(FileSpanSpec("src/pages/ChannelsPage.tsx"),), handler_symbols=("handleDelete",)),
            ScopeSeedSpec(scope_id="s_mod", files=(FileSpanSpec("src/pages/ChannelsPage.tsx"),), handler_symbols=("openModal",)),
        ],
        max_fe_depth=4,
    )
    shared_by_scope: dict[str, set[str]] = {}
    for t in shared_targets:
        shared_by_scope.setdefault(t["origin_scope_id"], set()).add(t["path"])
    assert shared_by_scope == {"s_del": {"delete_channel"}, "s_mod": {"get_presets"}}


def test_query_call_tree_meta_is_zero_disk_io_and_matches_slice_topology(tmp_path: Path, monkeypatch):
    """query_call_tree_meta reads SQLite only (0 source disk reads), keys cache by normalized eff_lang, and matches slice_by_route."""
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
    conn.execute(
        "CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)"
    )
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("route:1", "route", "POST /orders/create", "POST /orders/create", "backend/OrderCtrl.java", "java", 1, 1),
            ("route:2", "route", "POST /orders/update", "POST /orders/update", "backend/OrderCtrl.java", "java", 16, 16),
            ("m:ctrl_create", "method", "create", "OrderCtrl.create", "backend/OrderCtrl.java", "java", 2, 15),   # 14 lines
            ("m:ctrl_update", "method", "update", "OrderCtrl.update", "backend/OrderCtrl.java", "java", 17, 26),  # 10 lines
            ("iface:svc", "interface", "OrderSvc", "OrderSvc", "backend/OrderSvc.java", "java", 1, 5),
            ("m:svc_save", "method", "saveOrder", "OrderSvc.saveOrder", "backend/OrderSvc.java", "java", 10, 49), # 40 lines
            ("cls:impl", "class", "OrderSvcImpl", "OrderSvcImpl", "backend/OrderSvcImpl.java", "java", 1, 40),
            ("m:impl_save", "method", "saveOrder", "OrderSvcImpl.saveOrder", "backend/OrderSvcImpl.java", "java", 5, 34),
            ("m:dao_insert", "method", "insertOrder", "OrderDao.insertOrder", "backend/OrderDao.java", "java", 1, 15), # 15 lines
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

    # Guard: Plan-stage query_call_tree_meta MUST NEVER read source files from disk
    def _forbid_io(*_args, **_kwargs):
        raise AssertionError("query_call_tree_meta must never perform disk source reads")

    monkeypatch.setattr(store, "_read_source_snippet", _forbid_io)
    monkeypatch.setattr(store.repo_index, "read_lines", _forbid_io)
    monkeypatch.setattr(store.repo_index, "read_text", _forbid_io)

    meta1 = store.query_call_tree_meta("route:1", target_kind="route")
    assert [n.node_id for n in meta1.nodes] == ["m:ctrl_create", "m:svc_save", "cls:impl", "m:dao_insert"]
    # Executable non-XML lines: 14 (ctrl_create) + 40 (svc_save) + 15 (dao_insert) = 69 (cls:impl is class, excluded)
    assert meta1.estimate_backend_lines() == 69
    assert meta1.estimate_backend_tokens() == 69 * 12
    # P2-2: explicit lang="java" matches the normalized cache entry, while lang="python" is isolated in _meta_cache
    assert store.query_call_tree_meta("route:1", target_kind="route", lang="java") is meta1
    meta_py = store.query_call_tree_meta("route:1", target_kind="route", lang="python")
    assert meta_py is not meta1
    assert "fn:py_hook" in [n.node_id for n in meta_py.nodes]

    # Shared svc_save + dao_insert are deduplicated across route:1 and route:2
    meta2 = store.query_call_tree_meta("route:2", target_kind="route")
    merged_lines, merged_tokens = estimate_merged_backend_budget([meta1, meta2])
    assert merged_lines == 69 + 10
    assert merged_tokens == 79 * 12

    # Symbol target query also works with zero disk IO
    meta_sym = store.query_call_tree_meta("m:ctrl_create", target_kind="symbol")
    assert [n.node_id for n in meta_sym.nodes] == ["m:ctrl_create", "m:svc_save", "cls:impl", "m:dao_insert"]

    # Restore IO and verify exact topology parity with full slice_by_route
    monkeypatch.undo()
    routes = {r["id"]: r for r in store.get_all_routes()}
    full_slice = store.slice_by_route(routes["route:1"])
    assert [n.node_id for n in full_slice.call_tree] == [n.node_id for n in meta1.nodes]
