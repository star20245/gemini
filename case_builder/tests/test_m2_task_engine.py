"""End-to-end M2 unit tests: TaskPlanner (0-read), TaskContextLoader (lazy), and single-layer TaskScheduler."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from case_builder.budget import ModelBudgetProfile
from case_builder.context_loader import TaskContextLoader
from case_builder.entities import TableSchemaEntity
from case_builder.manifest import FeatureSpec, ManifestV3, ScopeSpec
from case_builder.planner import TaskPlanner
from case_builder.scheduler import TaskScheduler
from case_builder.tasks import (
    AnalyzePayload,
    FeatureDagPlan,
    ReducePayload,
    ResolvedTarget,
    TaskResult,
    TaskSpec,
    TestCasePayload,
)
from case_builder.workspace import BackendSlice, CallTreeNode, GraphStore, ISchemaExtractor, RepoIndex


def _build_m2_fixture_repo(tmp_path: Path) -> tuple[Path, ManifestV3, RepoIndex, GraphStore]:
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "src" / "components").mkdir(parents=True)
    (tmp_path / "backend").mkdir(parents=True)
    (tmp_path / ".codegraph").mkdir(parents=True)

    (tmp_path / "src" / "pages" / "LightPage.tsx").write_text(
        "export function LightPage() {\n  return <button>查询</button>;\n}\n",
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "src" / "pages" / "HeavyPage.tsx").write_text(
        "\n".join(f"// line {i}: heavy page implementation" for i in range(1, 81)) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "src" / "components" / "ConfirmDialog.tsx").write_text(
        "SECRET_WIDGET_BODY_MUST_NEVER_BE_INLINED\n" * 60,
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "backend" / "HeavyCtrl.java").write_text(
        "\n".join(f"    int h_{i} = {i};" for i in range(1, 61)) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "backend" / "LightCtrl.java").write_text(
        "\n".join(f"    int l_{i} = {i};" for i in range(1, 21)) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "backend" / "SharedSvc.java").write_text(
        "\n".join(f"    int s_{i} = {i};" for i in range(1, 81)) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    conn = sqlite3.connect(str(tmp_path / ".codegraph" / "codegraph.db"))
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
                    {
                        "scope_id": "s1",
                        "files": [{"path": "src/pages/LightPage.tsx"}],
                        "actions": [{"name": "查询", "file": "src/pages/LightPage.tsx", "line": 2}],
                        "endpoints": [{"method": "GET", "path": "/light/list"}],
                    },
                    {
                        "scope_id": "s2",
                        "files": [{"path": "src/pages/LightPage.tsx"}],
                        "actions": [{"name": "重置", "file": "src/pages/LightPage.tsx", "line": 2}],
                    },
                ],
            },
            {
                "feature_id": "heavy_feat",
                "title": "重载页",
                "widget_refs": [
                    {"tag": "confirm-dialog", "file": "src/components/ConfirmDialog.tsx", "summary": "通用确认弹窗"}
                ],
                "scopes": [
                    {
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
                    }
                ],
            },
        ],
    })
    ridx = RepoIndex(str(tmp_path))
    store = GraphStore(str(tmp_path), auto_index=False, repo_index=ridx, schema_extractors=[])
    return tmp_path, manifest, ridx, store


def test_m2_planner_zero_source_read_light_merge_and_lightest_primary_split(tmp_path: Path, monkeypatch):
    repo, manifest, ridx, store = _build_m2_fixture_repo(tmp_path)

    # Guard: Plan stage MUST NEVER read source files or render backend slices
    def _forbid_source_read(*_args, **_kwargs):
        raise AssertionError("Plan stage must perform ZERO source reads and ZERO slice rendering")

    monkeypatch.setattr(ridx, "read_lines", _forbid_source_read)
    monkeypatch.setattr(ridx, "read_text", _forbid_source_read)
    monkeypatch.setattr(store, "slice_by_route", _forbid_source_read)
    monkeypatch.setattr(store, "slice_by_symbol", _forbid_source_read)
    monkeypatch.setattr(store, "_read_source_snippet", _forbid_source_read)

    profile = ModelBudgetProfile(max_routes_per_task=2, split_backend_tokens=1_600, max_backend_tokens=2_500)
    planner = TaskPlanner(
        project_root=str(repo),
        client_root=str(repo),
        graph_store=store,
        budget_profile=profile,
        repo_index=ridx,
        client_index=ridx,
    )
    plans = planner.plan_manifest(manifest, hash_mode="stat")
    p_light, p_heavy = plans[0], plans[1]

    # Rule ①: light_feat merges 2 scopes into K=1 AnalyzeTask
    assert p_light.is_light_page is True
    assert len(p_light.analyze_tasks) == 1
    assert len(p_light.testcase_tasks) == 1
    assert p_light.reduce_task.deps == [p_light.analyze_tasks[0].task_id]

    # Rule ③: overloaded single scope splits cleanly by controller_file; lightest bucket is is_primary_ui=True
    assert len(p_heavy.analyze_tasks) == 2
    by_primary = {t.analyze.is_primary_ui: t for t in p_heavy.analyze_tasks}
    primary_task, heavy_task = by_primary[True], by_primary[False]
    assert primary_task.analyze.est_backend_tokens == 120
    assert heavy_task.analyze.est_backend_tokens == 1548
    assert {a.name for a in primary_task.analyze.mandatory_actions} == {"二次确认", "动态导出", "通用返回"}
    assert {a.name for a in heavy_task.analyze.mandatory_actions} == {"保存"}
    for t in p_heavy.analyze_tasks:
        assert all("ConfirmDialog.tsx" not in f.path for f in t.analyze.files)

    # Tighter split_backend_tokens=1500 recursively splits HeavyCtrl(1548 > 1500) -> 3 tasks total
    tight = ModelBudgetProfile(max_routes_per_task=2, split_backend_tokens=1_500, max_backend_tokens=2_500)
    p_heavy_3 = TaskPlanner(
        project_root=str(repo), client_root=str(repo), graph_store=store, budget_profile=tight, repo_index=ridx, client_index=ridx,
    ).plan_feature(manifest.features[1], hash_mode="stat")
    assert len(p_heavy_3.analyze_tasks) == 3
    primaries = [t for t in p_heavy_3.analyze_tasks if t.analyze.is_primary_ui]
    assert len(primaries) == 1 and primaries[0].analyze.est_backend_tokens == 120

    # P2-2: Empty-shell feature under tiny output_split_threshold (<500) still yields 1 fallback AnalyzeTask
    empty_feat = FeatureSpec(feature_id="empty_shell", title="空壳功能", scopes=[ScopeSpec(scope_id="empty_s", title="空区块")])
    tiny_out_prof = ModelBudgetProfile(max_output_tokens=1_024, output_split_ratio=0.20)
    empty_plan = TaskPlanner(
        project_root=str(repo), client_root=str(repo), graph_store=store, budget_profile=tiny_out_prof, repo_index=ridx, client_index=ridx,
    ).plan_feature(empty_feat, hash_mode="stat")
    assert len(empty_plan.analyze_tasks) == 1
    assert empty_plan.reduce_task.deps == [empty_plan.analyze_tasks[0].task_id]

    # FeatureDagPlan validator rejects empty analyze_tasks=[]
    with pytest.raises(ValueError, match="至少必须包含 1 个 AnalyzeTask"):
        FeatureDagPlan(
            feature_id="bad",
            title="Bad",
            analyze_tasks=[],
            reduce_task=TaskSpec(
                task_id="bad::reduce", feature_id="bad", kind="reduce", input_hash="h",
                reduce=ReducePayload(feature_id="bad", feature_title="Bad"),
            ),
        )

    # Content-addressed hash invalidates ONLY the feature whose file changed
    h1_light = planner.plan_feature(manifest.features[0], hash_mode="content").analyze_tasks[0].input_hash
    h1_heavy = planner.plan_feature(manifest.features[1], hash_mode="content").analyze_tasks[0].input_hash
    (repo / "src" / "pages" / "LightPage.tsx").write_text(
        "export function LightPage() {\n  return <button>查询V2</button>;\n}\n",
        encoding="utf-8",
        newline="\n",
    )
    h2_light = planner.plan_feature(manifest.features[0], hash_mode="content").analyze_tasks[0].input_hash
    h2_heavy = planner.plan_feature(manifest.features[1], hash_mode="content").analyze_tasks[0].input_hash
    assert h2_light != h1_light
    assert h2_heavy == h1_heavy


def test_m2_context_loader_lazy_never_inlines_widget_and_dedups_shared_backend(tmp_path: Path):
    repo, manifest, ridx, store = _build_m2_fixture_repo(tmp_path)

    # Attach a stub ISchemaExtractor so slices carry static table_schemas (P1-1 regression)
    class _StaticTableExtractor(ISchemaExtractor):
        def enrich_slice(self, bslice: BackendSlice, *, project_root, repo_index, project_config, controller_file=""):
            if bslice.route_id == "r:h1":
                bslice.table_schemas.append(TableSchemaEntity(
                    table_name="sys_channel", entity_name="ChannelEntity", primary_key="id",
                    key_columns=["id", "name"], constraints="name NOT NULL", source_anchor="mapper/ChannelMapper.xml",
                ))
            elif bslice.route_id == "r:h2":
                bslice.table_schemas.extend([
                    TableSchemaEntity(
                        table_name="SYS_CHANNEL", key_columns=["status"],
                        constraints="status IN (0,1)", source_anchor="entity/Channel.java",
                    ),
                    TableSchemaEntity(
                        table_name="sys_channel_log", entity_name="ChannelLog", primary_key="log_id",
                        key_columns=["log_id", "channel_id"], source_anchor="mapper/LogMapper.xml",
                    ),
                ])

    schema_store = GraphStore(
        str(repo), auto_index=False, repo_index=ridx, schema_extractors=[_StaticTableExtractor()],
    )
    profile = ModelBudgetProfile(max_routes_per_task=2, split_backend_tokens=1_600, max_backend_tokens=2_500)
    planner = TaskPlanner(
        project_root=str(repo), client_root=str(repo), graph_store=schema_store, budget_profile=profile, repo_index=ridx, client_index=ridx,
    )
    p_heavy = planner.plan_feature(manifest.features[1])
    heavy_task = next(t for t in p_heavy.analyze_tasks if not t.analyze.is_primary_ui)

    loader = TaskContextLoader(
        project_root=str(repo), client_root=str(repo), graph_store=schema_store, repo_index=ridx, client_index=ridx, budget_profile=profile,
    )
    ctx = loader.load_analyze_context(heavy_task)

    # Widget body MUST NEVER be inlined or registered in observed_ranges; pointer metadata IS shown
    assert "SECRET_WIDGET_BODY_MUST_NEVER_BE_INLINED" not in ctx.user_prompt
    assert "ConfirmDialog.tsx" in ctx.user_prompt
    assert "src/components/ConfirmDialog.tsx" not in ctx.observed_ranges

    # Private line-span [1, 40] renders cleanly with 0 false truncation
    assert ctx.frontend_truncated_count == 0
    assert ctx.observed_ranges["src/pages/HeavyPage.tsx"] == [(1, 40)]

    # Cross-chain shared backend method (`sharedCore`) is deduplicated, inlined ONCE, and referenced in both chains
    assert "跨链路共享后端片段" in ctx.backend_text
    assert ctx.backend_text.count("共享片段引用: `sharedCore`") == 2
    assert ctx.user_prompt.count("int s_1 = 1;") == 1
    assert ctx.backend_unread_count == 0

    # P1-1: Static ORM/DDL table_schemas are deduplicated across slices and rendered into backend_text
    assert "静态物理表结构定义" in ctx.backend_text
    assert ctx.backend_text.count("`sys_channel`") == 1
    assert "ChannelEntity" in ctx.backend_text
    assert "id, name, status" in ctx.backend_text
    assert "name NOT NULL; status IN (0,1)" in ctx.backend_text
    assert "`sys_channel_log`" in ctx.backend_text

    # When max_backend_tokens is too small to inline sharedCore, chains honestly mark it unread (NOT dangling shared ref)
    (repo / "backend" / "HeavyCtrl.java").write_text(
        "\n".join(f"    String heavy_payload_line_{i} = \"abcdefghijklmnopqrstuvwxyz_0123456789_padding\";" for i in range(1, 61)) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "backend" / "SharedSvc.java").write_text(
        "\n".join(f"    String shared_payload_line_{i} = \"abcdefghijklmnopqrstuvwxyz_0123456789_padding\";" for i in range(1, 81)) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    fresh_store = GraphStore(str(repo), auto_index=False, repo_index=RepoIndex(str(repo)), schema_extractors=[])
    tight_be_loader = TaskContextLoader(
        project_root=str(repo),
        client_root=str(repo),
        graph_store=fresh_store,
        repo_index=fresh_store.repo_index,
        client_index=ridx,
        budget_profile=ModelBudgetProfile(max_backend_tokens=1_000, split_backend_tokens=1_000, max_single_snippet_tokens=1_000),
    )
    ctx_be_tight = tight_be_loader.load_analyze_context(heavy_task)
    assert "共享片段引用: `sharedCore`" not in ctx_be_tight.backend_text
    assert "[仅索引·未内联源码·严禁直接引用] `sharedCore`" in ctx_be_tight.backend_text
    assert ctx_be_tight.backend_unread_count >= 1
    assert ctx_be_tight.has_gaps is True

    # Genuine tight frontend token budget truncates honestly and records exact kept_end
    tight_loader = TaskContextLoader(
        project_root=str(repo),
        client_root=str(repo),
        graph_store=store,
        repo_index=ridx,
        client_index=ridx,
        budget_profile=ModelBudgetProfile(max_frontend_tokens=1_000, max_backend_tokens=2_500),
    )
    (repo / "src" / "pages" / "HeavyPage.tsx").write_text(
        "\n".join(f"export const longRuleLine_{i} = 'payload_padding_abcdefghij_1234567890';" for i in range(1, 200)) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    big_span_task = heavy_task.model_copy(
        update={
            "analyze": heavy_task.analyze.model_copy(
                update={"files": [heavy_task.analyze.files[0].model_copy(update={"lines": None})]}
            )
        }
    )
    ctx_trunc = tight_loader.load_analyze_context(big_span_task)
    assert ctx_trunc.frontend_truncated_count == 1
    assert ctx_trunc.has_gaps is True
    s_t, e_t = ctx_trunc.observed_ranges["src/pages/HeavyPage.tsx"][0]
    assert s_t == 1 and 1 <= e_t < 199
    assert f"{e_t + 1}:" not in ctx_trunc.frontend_text


def test_m2_context_loader_normalizes_zero_line_nodes_without_false_unread(tmp_path: Path, monkeypatch):
    """P1-2 regression: CallTreeNode with start_line=0/end_line=0 uses canonical _node_key and never emits duplicate unread markers."""
    ridx = RepoIndex(str(tmp_path))
    store = GraphStore(str(tmp_path), auto_index=False, repo_index=ridx, schema_extractors=[])
    zero_slice = BackendSlice(
        matched=True,
        route_id="r:zero",
        route_method="POST",
        route_path="/zero/save",
        call_tree=[
            CallTreeNode(
                node_id="m:zero",
                kind="method",
                name="zeroLineHandler",
                file_path="./backend\\ZeroCtrl.java",
                start_line=0,
                end_line=0,
                depth=0,
                code_snippet="void zeroLineHandler() { return; }",
            )
        ],
    )
    monkeypatch.setattr(store, "slice_by_route", lambda *_a, **_kw: zero_slice)

    loader = TaskContextLoader(project_root=str(tmp_path), client_root=str(tmp_path), graph_store=store, repo_index=ridx, client_index=ridx)
    task = TaskSpec(
        task_id="z::analyze::01",
        feature_id="z",
        kind="analyze",
        input_hash="hz",
        analyze=AnalyzePayload(
            feature_id="z",
            feature_title="零行号测试",
            targets=[ResolvedTarget(target_id="r:zero", target_kind="route", method="POST", path="/zero/save", matched=True, is_write=True)],
        ),
    )
    ctx = loader.load_analyze_context(task)
    assert "void zeroLineHandler()" in ctx.backend_text
    assert "[仅索引·未内联源码" not in ctx.backend_text
    assert ctx.backend_unread_count == 0
    assert ctx.has_gaps is False
    assert ctx.observed_ranges["backend/ZeroCtrl.java"] == [(1, 1)]


def test_m2_scheduler_ten_task_atomic_resume_short_circuit_and_k1_warm_messages(tmp_path: Path):
    # 1. 10-AnalyzeTask heavy feature fails on #10 -> #1..#9 cached, downstream skipped -> resume skips #1..#9 at 0-Token!
    atasks = [
        TaskSpec(
            task_id=f"big::analyze::{i:02d}",
            feature_id="big",
            kind="analyze",
            deps=[],
            input_hash=f"h_{i:02d}",
            est_tokens=1_000 + i * 50,
            analyze=AnalyzePayload(feature_id="big", feature_title="大页", scope_ids=[f"s{i}"]),
        )
        for i in range(1, 11)
    ]
    reduce_t = TaskSpec(
        task_id="big::reduce",
        feature_id="big",
        kind="reduce",
        deps=[t.task_id for t in atasks],
        input_hash="h_reduce",
        reduce=ReducePayload(feature_id="big", feature_title="大页", analyze_task_ids=[t.task_id for t in atasks]),
    )
    tc_tasks = [
        TaskSpec(
            task_id=f"big::testcase::{i:02d}",
            feature_id="big",
            kind="testcase",
            deps=["big::reduce"],
            input_hash=f"h_tc_{i:02d}",
            testcase=TestCasePayload(
                feature_id="big",
                feature_title="大页",
                reduce_task_id="big::reduce",
                analyze_task_id=atasks[i - 1].task_id,
                shard_index=i - 1,
                total_shards=10,
            ),
        )
        for i in range(1, 11)
    ]
    big_plan = FeatureDagPlan(feature_id="big", title="大页", analyze_tasks=atasks, reduce_task=reduce_t, testcase_tasks=tc_tasks)

    sched = TaskScheduler(output_dir=str(tmp_path / "out_big"), max_workers=4, resume=True)
    rep1 = sched.run(
        [big_plan],
        lambda t, _deps: TaskResult(
            task_id=t.task_id,
            feature_id=t.feature_id,
            kind=t.kind,
            input_hash=t.input_hash,
            passed=(t.task_id != "big::analyze::10"),
            error=("fail_10" if t.task_id == "big::analyze::10" else ""),
            artifact={"id": t.task_id},
        ),
    )
    assert rep1.feature_statuses["big"] == "failed"
    assert rep1.results["big::analyze::10"].status == "failed"
    assert rep1.results["big::reduce"].status == "skipped"
    assert rep1.counts == {"total": 21, "passed": 9, "cached": 0, "executed": 9, "failed": 1, "skipped": 11}

    executed_run2: list[str] = []

    def _exec_run2(t: TaskSpec, _deps: dict[str, TaskResult]) -> TaskResult:
        executed_run2.append(t.task_id)
        return TaskResult(
            task_id=t.task_id,
            feature_id=t.feature_id,
            kind=t.kind,
            input_hash=t.input_hash,
            passed=True,
            artifact={"id": t.task_id},
        )

    rep2 = sched.run([big_plan], _exec_run2)
    assert rep2.feature_statuses["big"] == "passed"
    assert rep2.counts == {"total": 21, "passed": 21, "cached": 9, "executed": 12, "failed": 0, "skipped": 0}
    assert all(f"big::analyze::{i:02d}" not in executed_run2 for i in range(1, 10))
    assert "big::analyze::10" in executed_run2 and "big::reduce" in executed_run2

    # 2. K=1 warm_messages memory-only KV-Cache pass-through (vs K>=2, cached restore, and oversized drop)
    k1_a = TaskSpec(
        task_id="light::analyze::01", feature_id="light", kind="analyze", deps=[], input_hash="hk1",
        analyze=AnalyzePayload(feature_id="light", feature_title="轻页", scope_ids=["main"]),
    )
    k1_r = TaskSpec(
        task_id="light::reduce", feature_id="light", kind="reduce", deps=["light::analyze::01"], input_hash="hk1_r",
        reduce=ReducePayload(feature_id="light", feature_title="轻页", analyze_task_ids=["light::analyze::01"]),
    )
    k1_tc = TaskSpec(
        task_id="light::testcase::01", feature_id="light", kind="testcase", deps=["light::reduce"], input_hash="hk1_tc",
        testcase=TestCasePayload(feature_id="light", feature_title="轻页", reduce_task_id="light::reduce", analyze_task_id="light::analyze::01"),
    )
    k1_plan = FeatureDagPlan(feature_id="light", title="轻页", analyze_tasks=[k1_a], reduce_task=k1_r, testcase_tasks=[k1_tc])

    k2_plan = FeatureDagPlan(
        feature_id="dual",
        title="双任务页",
        analyze_tasks=[
            TaskSpec(task_id="dual::analyze::01", feature_id="dual", kind="analyze", deps=[], input_hash="hd1", analyze=AnalyzePayload(feature_id="dual", feature_title="双任务页", scope_ids=["s1"])),
            TaskSpec(task_id="dual::analyze::02", feature_id="dual", kind="analyze", deps=[], input_hash="hd2", analyze=AnalyzePayload(feature_id="dual", feature_title="双任务页", scope_ids=["s2"])),
        ],
        reduce_task=TaskSpec(task_id="dual::reduce", feature_id="dual", kind="reduce", deps=["dual::analyze::01", "dual::analyze::02"], input_hash="hdr", reduce=ReducePayload(feature_id="dual", feature_title="双任务页", analyze_task_ids=["dual::analyze::01", "dual::analyze::02"])),
        testcase_tasks=[
            TaskSpec(task_id="dual::testcase::01", feature_id="dual", kind="testcase", deps=["dual::reduce"], input_hash="hdtc1", testcase=TestCasePayload(feature_id="dual", feature_title="双任务页", reduce_task_id="dual::reduce", analyze_task_id="dual::analyze::01", shard_index=0, total_shards=2)),
        ],
    )

    seen_warm: dict[str, object] = {}
    state = [0, 0]
    lock = threading.Lock()

    def _exec_warm(t: TaskSpec, deps: dict[str, TaskResult]) -> TaskResult:
        if t.kind == "analyze":
            with lock:
                state[0] += 1
                state[1] = max(state[1], state[0])
            time.sleep(0.03)
            with lock:
                state[0] -= 1
            return TaskResult(
                task_id=t.task_id, feature_id=t.feature_id, kind=t.kind, input_hash=t.input_hash, passed=True,
                warm_messages=[{"role": "system", "content": "SYS"}, {"role": "user", "content": "USR"}],
            )
        if t.kind == "testcase":
            seen_warm[t.task_id] = deps[t.deps[0]].warm_messages
        return TaskResult(task_id=t.task_id, feature_id=t.feature_id, kind=t.kind, input_hash=t.input_hash, passed=True)

    sched_w = TaskScheduler(output_dir=str(tmp_path / "out_warm"), max_workers=3, resume=True)
    rep_w = sched_w.run([k1_plan, k2_plan], _exec_warm)
    assert rep_w.feature_statuses == {"light": "passed", "dual": "passed"}
    # Single global pool ran light & dual AnalyzeTasks concurrently
    assert state[1] >= 2
    # K=1 live run propagates warm_messages; K=2 drops it
    assert seen_warm["light::testcase::01"] == [{"role": "system", "content": "SYS"}, {"role": "user", "content": "USR"}]
    assert seen_warm["dual::testcase::01"] is None
    # Disk cache strictly excludes warm_messages
    cache_path = Path(sched_w.cache.cache_path(k1_a.task_id, k1_a.input_hash))
    assert "warm_messages" not in json.loads(cache_path.read_text(encoding="utf-8"))

    # Oversized warm_messages (> stage2_prefix_cache_tokens) is stripped cleanly
    seen_over: dict[str, object] = {}

    def _exec_over(t: TaskSpec, deps: dict[str, TaskResult]) -> TaskResult:
        if t.kind == "analyze":
            return TaskResult(
                task_id=t.task_id, feature_id=t.feature_id, kind=t.kind, input_hash=t.input_hash, passed=True,
                warm_messages=[{"role": "user", "content": "a" * 20_000}],
            )
        if t.kind == "testcase":
            seen_over[t.task_id] = deps[t.deps[0]].warm_messages
        return TaskResult(task_id=t.task_id, feature_id=t.feature_id, kind=t.kind, input_hash=t.input_hash, passed=True)

    TaskScheduler(
        output_dir=str(tmp_path / "out_over"),
        max_workers=1,
        resume=False,
        budget_profile=ModelBudgetProfile(stage2_prefix_cache_tokens=4_000),
    ).run([k1_plan], _exec_over)
    assert seen_over["light::testcase::01"] is None
