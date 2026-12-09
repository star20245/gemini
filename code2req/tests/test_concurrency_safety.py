"""Zero-LLM concurrency stress tests for all shared components under --workers ThreadPoolExecutor."""
from __future__ import annotations

import logging
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List
from unittest.mock import patch

from pydantic import BaseModel

from code2req.deliver.schema import CriticReport, FeatureAsset
from code2req.deliver.store import AssetStore
from code2req.runtime.engine import Engine, GateResult, LoopConfig, _BoundedLoop
from code2req.runtime.llm import (
    IModelProvider,
    ToolCall,
    TurnResponse,
    _cached_json_schema,
    current_entry_label,
    telemetry_entry_scope,
)
from code2req.runtime.tools import ToolRegistry, ToolSpec
from code2req.substrate.codegraph import CodeGraphStore
from code2req.substrate.discovery import ClientDiscoverer, ClientEntry
from code2req.verify.critic import EvidenceContext, ObservedSourceIndex


def test_observed_source_index_concurrent_legacy_match_and_read_lines(tmp_path: Path):
    (tmp_path / "pkg").mkdir()
    target = tmp_path / "pkg" / "DemoSvc.java"
    target.write_text("class DemoSvc {\n  int x = 1;\n}\n", encoding="utf-8")

    # Basename-only observed file triggers _resolve_legacy_names() lazily inside match()
    ctx = EvidenceContext(observed_files={"DemoSvc.java"}, project_root=str(tmp_path))
    sources = ObservedSourceIndex(ctx)
    barrier = threading.Barrier(8)

    def _worker(_i: int):
        barrier.wait(timeout=5)
        with sources:
            matched = sources.match("DemoSvc.java")
            assert matched == target.resolve()
            lines = sources.read_lines(matched)
            assert lines is not None and len(lines) == 3
            spans = sources.compute_unobserved_spans({"DemoSvc.java": [(2, 2)]})
            assert spans and "unobserved: L1, L3" in spans[0]
            return matched

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker, range(8)))
    assert all(r == target.resolve() for r in results)
    assert sources._context_depth == 0


def test_client_discoverer_concurrent_alias_and_global_comp_cache_runs_once(tmp_path: Path):
    (tmp_path / "src" / "views" / "shell").mkdir(parents=True)
    (tmp_path / "src" / "views" / "detail").mkdir(parents=True)
    (tmp_path / "src" / "components" / "global").mkdir(parents=True)
    (tmp_path / "src" / "api").mkdir(parents=True)

    (tmp_path / "tsconfig.json").write_text('{"compilerOptions":{"baseUrl":".","paths":{"@/*":["src/*"]}}}\n', encoding="utf-8")
    (tmp_path / "src" / "api" / "demo.js").write_text("export const fetchDemo = () => axios.get('/api/demo');\n", encoding="utf-8")
    (tmp_path / "src" / "views" / "detail" / "index.vue").write_text(
        "<script>import { fetchDemo } from '@/api/demo'; fetchDemo();</script>\n", encoding="utf-8"
    )
    (tmp_path / "src" / "components" / "global" / "index.js").write_text(
        "import demoDetail from '@/views/detail/index.vue';\n"
        "export default { install(Vue) { Vue.component('demoDetail', demoDetail); } };\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "shell" / "index.vue").write_text(
        '<template><component is="demoDetail"></component></template><script>export default {}</script>\n', encoding="utf-8"
    )

    disc = ClientDiscoverer(str(tmp_path), framework="vue")
    entry = ClientEntry(entry_id="e1", entry_title="演示", route_path="/demo", component_path="src/views/shell/index.vue")
    barrier = threading.Barrier(6)

    with patch.object(disc.repo_index, "all_files", wraps=disc.repo_index.all_files) as spy_all:
        def _worker(_i: int):
            barrier.wait(timeout=5)
            return disc.extract_entry_evidence(entry)

        with ThreadPoolExecutor(max_workers=6) as pool:
            evs = list(pool.map(_worker, range(6)))

    # Global component map scan executed exactly once despite 6 simultaneous workers
    assert spy_all.call_count == 1
    assert all("src/views/detail/index.vue" in ev.aggregated_components for ev in evs)
    assert all(len(ev.network_calls) == 1 for ev in evs)


def test_engine_concurrent_get_routes_once_and_parallel_tools_propagate_context(tmp_path: Path):
    cg = tmp_path / ".codegraph"
    cg.mkdir()
    conn = sqlite3.connect(cg / "codegraph.db")
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.execute("INSERT INTO nodes VALUES ('r1', 'route', 'GET /ping', 'GET /ping', 'Ping.java', 'java', 1, 5)")
    conn.commit()
    conn.close()

    class _DummyProvider(IModelProvider):
        def __init__(self):
            self.turn = 0

        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                      reasoning_effort=None, *, response_schema=None):
            self.turn += 1
            if self.turn == 1:
                return TurnResponse(tool_calls=[
                    ToolCall(id="c1", name="echo_label", arguments={"k": "a"}),
                    ToolCall(id="c2", name="echo_label", arguments={"k": "b"}),
                ])
            return TurnResponse(content='{"val":"ok"}', parsed_dict={"val": "ok"}, raw_assistant_msg={"role": "assistant", "content": '{"val":"ok"}'})

    engine = Engine(str(tmp_path), _DummyProvider())
    barrier = threading.Barrier(6)
    with patch.object(engine.codegraph, "list_routes", wraps=engine.codegraph.list_routes) as spy_routes:
        def _worker(_i: int):
            barrier.wait(timeout=5)
            return engine._get_routes()

        with ThreadPoolExecutor(max_workers=6) as pool:
            route_lists = list(pool.map(_worker, range(6)))

    assert spy_routes.call_count == 1
    assert all(len(rl) == 1 and rl[0].path == "/ping" for rl in route_lists)

    # Parallel tool execution inside _BoundedLoop must propagate contextvars entry label
    class _Args(BaseModel):
        k: str = ""

    class _Out(BaseModel):
        val: str

    seen_labels: List[str] = []
    seen_lock = threading.Lock()

    def _handler(a: _Args) -> str:
        with seen_lock:
            seen_labels.append(current_entry_label())
        return a.k

    reg = ToolRegistry([ToolSpec(name="echo_label", description="d", args_model=_Args, handler=_handler, parallel_safe=True)])
    loop = _BoundedLoop(
        _DummyProvider(), reg, _Out,
        lambda _o, _s: GateResult(passed=True),
        LoopConfig(max_tool_turns=1, max_total_turns=3, initial_phase="EXPLORE"),
    )
    with telemetry_entry_scope("entry_1", label="权限管理"):
        res = loop.run("sys", "usr")
    assert res.output is not None and res.output.val == "ok"
    assert seen_labels == ["权限管理", "权限管理"]


def test_llm_schema_cache_and_asset_store_concurrent_commit_quarantine_and_run_log(tmp_path: Path):
    # 1. Concurrent _cached_json_schema initialization
    class _DynamicModel(BaseModel):
        alpha: str
        beta: int = 1

    b1 = threading.Barrier(8)

    def _schema_worker(_i: int):
        b1.wait(timeout=5)
        return _cached_json_schema(_DynamicModel)

    with ThreadPoolExecutor(max_workers=8) as pool:
        schemas = list(pool.map(_schema_worker, range(8)))
    assert all("alpha" in s["properties"] for s in schemas)
    assert len({id(s) for s in schemas}) == 1

    # 2. Concurrent commit / quarantine / open_run_log refcounting
    out_dir = tmp_path / "out"
    store = AssetStore(out_dir)
    cumulative: Dict[str, FeatureAsset] = {}
    b2 = threading.Barrier(6)

    def _store_worker(i: int):
        entry = ClientEntry(entry_id=f"e{i}", entry_title=f"页{i}", route_path=f"/p/{i}", component_path=f"p{i}.vue")
        asset = FeatureAsset(feature_name=f"页{i}", menu_path=f"/p/{i}", metadata={"critic_passed": True})
        b2.wait(timeout=5)
        if i % 2 == 0:
            store.commit_feature(entry, asset, cumulative=cumulative)
        else:
            store.quarantine_draft(entry, asset, CriticReport(passed=False, issues=["bad"]), cumulative=cumulative)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(_store_worker, range(6)))

    assert set(cumulative.keys()) == {"/p/0", "/p/2", "/p/4"}
    assert len(list((out_dir / "drafts").glob("*.json"))) == 3

    # Overlapping open_run_log contexts safely restore original logger level only after last exit
    pkg_log = logging.getLogger("code2req")
    orig = pkg_log.level
    pkg_log.setLevel(logging.WARNING)
    try:
        s1 = AssetStore(tmp_path / "out1")
        s2 = AssetStore(tmp_path / "out2")
        with s1.open_run_log():
            assert pkg_log.level == logging.INFO
            with s2.open_run_log():
                assert pkg_log.level == logging.INFO
            # Still inside s1 -> must stay INFO until s1 exits
            assert pkg_log.level == logging.INFO
        assert pkg_log.level == logging.WARNING
    finally:
        pkg_log.setLevel(orig)
