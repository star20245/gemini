"""Tests for v5 TaskScheduler, TaskEngine E2E, 0-read AuditRunner + 6 golden fixtures, Provider, Exporters, and CLI."""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import requests

from case_builder import cli
from case_builder.audit import AuditRunner, compare_audit_reports, run_golden_suite
from case_builder.budget import ModelBudgetProfile
from case_builder.cli import _configure_logging, build_parser
from case_builder.config import PipelineConfig
from case_builder.context import DictCatalog, DictDefinition, DictItem
from case_builder.entities import FactDraftOutput, FeatureAsset, FeatureFactIR, SrsRenderOutput, Stage2TestCasesOutput, TableSchemaEntity
from case_builder.llm import (
    IModelProvider,
    RunTelemetry,
    TurnResponse,
    UniversalOpenAICompatibleProvider,
    bind_run_telemetry,
)
from case_builder.llm.provider import summarize_llm_timings
from case_builder.scheduler import TaskEngine, TaskScheduler
from case_builder.store import rejection_draft_path
from case_builder.store.exporters import MarkdownExporter
from case_builder.tasks import AnalyzePayload, FeatureDagPlan, ReducePayload, RenderSrsPayload, TaskResult, TaskSpec, TestCasePayload
from case_builder.workspace import BackendSlice, GraphStore, ISchemaExtractor


def _build_v3_e2e_repo(tmp_path: Path, *, with_drift: bool = False) -> Path:
    (tmp_path / ".casebuilder").mkdir(parents=True)
    (tmp_path / ".codegraph").mkdir(parents=True)
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "backend").mkdir(parents=True)

    (tmp_path / "src" / "pages" / "LightPage.tsx").write_text(
        "export function LightPage() {\n"
        "  const onSearch = () => fetch('/light/list');\n"
        "  return <button onClick={onSearch}>查询</button>;\n"
        "}\n",
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "src" / "pages" / "HeavyPage.tsx").write_text(
        "export function HeavyPage() {\n"
        "  const onSave = () => fetch('/heavy/save');\n"
        "  const onInfo = () => fetch('/light/info');\n"
        "  return (\n"
        "    <div>\n"
        "      <button onClick={onSave}>保存</button>\n"
        "      <button onClick={onInfo}>详情</button>\n"
        "    </div>\n"
        "  );\n"
        "}\n",
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "backend" / "HeavyCtrl.java").write_text(
        "class HeavyCtrl {\n  void saveHeavy() {\n" + "".join(f"    int h_{i} = {i};\n" for i in range(1, 25)) + "  }\n}\n",
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "backend" / "LightCtrl.java").write_text(
        "class LightCtrl {\n  void listLight() { return; }\n  void infoLight() { return; }\n}\n",
        encoding="utf-8",
        newline="\n",
    )

    conn = sqlite3.connect(str(tmp_path / ".codegraph" / "codegraph.db"))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("r:light", "route", "GET /light/list", "GET /light/list", "backend/LightCtrl.java", "java", 2, 2),
            ("m:light", "method", "listLight", "LightCtrl.listLight", "backend/LightCtrl.java", "java", 2, 2),
            ("r:h1", "route", "POST /heavy/save", "POST /heavy/save", "backend/HeavyCtrl.java", "java", 2, 2),
            ("m:h1", "method", "saveHeavy", "HeavyCtrl.saveHeavy", "backend/HeavyCtrl.java", "java", 2, 27),
            ("r:l1", "route", "GET /light/info", "GET /light/info", "backend/LightCtrl.java", "java", 3, 3),
            ("m:l1", "method", "infoLight", "LightCtrl.infoLight", "backend/LightCtrl.java", "java", 3, 3),
        ],
    )
    conn.executemany(
        "INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)",
        [("r:light", "m:light", "references", None), ("r:h1", "m:h1", "references", None), ("r:l1", "m:l1", "references", None)],
    )
    conn.commit()
    conn.close()

    light_actions = [{"name": "查询", "file": "src/pages/LightPage.tsx", "line": 3, "origin": "local"}]
    if with_drift:
        light_actions.append({"name": "{{ dynBtn }}", "file": "src/pages/LightPage.tsx", "line": 3, "origin": "local"})

    manifest = {
        "version": 3,
        "features": [
            {
                "feature_id": "light_page",
                "title": "轻量列表页",
                "entry_ref": "/light",
                "primary_file": "src/pages/LightPage.tsx",
                "permissions": ["light:view"],
                "dict_codes": ["LIGHT_STATUS"],
                "scopes": [{
                    "scope_id": "main",
                    "files": [{"path": "src/pages/LightPage.tsx"}],
                    "actions": light_actions,
                    "endpoints": [{"method": "GET", "path": "/light/list", "file": "src/pages/LightPage.tsx", "line": 2}],
                }],
            },
            {
                "feature_id": "heavy_page",
                "title": "重载双任务页",
                "entry_ref": "/heavy",
                "primary_file": "src/pages/HeavyPage.tsx",
                "permissions": ["heavy:edit"],
                "scopes": [{
                    "scope_id": "main",
                    "files": [{"path": "src/pages/HeavyPage.tsx"}],
                    "actions": [
                        {"name": "保存", "api_ref": "POST /heavy/save", "file": "src/pages/HeavyPage.tsx", "line": 6, "origin": "local"},
                        {"name": "详情", "api_ref": "GET /light/info", "file": "src/pages/HeavyPage.tsx", "line": 7, "origin": "local"},
                    ],
                    "endpoints": [
                        {"method": "POST", "path": "/heavy/save", "file": "src/pages/HeavyPage.tsx", "line": 2},
                        {"method": "GET", "path": "/light/info", "file": "src/pages/HeavyPage.tsx", "line": 3},
                    ],
                }],
            },
        ],
    }
    (tmp_path / ".casebuilder" / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return tmp_path


def test_scheduler_atomic_resume_short_circuit_and_k1_warm_messages(tmp_path: Path):
    # 1. 10-AnalyzeTask feature fails on #10 -> #1..#9 cached, downstream skipped -> resume skips #1..#9 at 0-Token
    atasks = [
        TaskSpec(task_id=f"big::analyze::{i:02d}", feature_id="big", kind="analyze", deps=[], input_hash=f"h_{i:02d}", est_tokens=1_000 + i * 50, analyze=AnalyzePayload(feature_id="big", feature_title="大页", scope_ids=[f"s{i}"]))
        for i in range(1, 11)
    ]
    reduce_t = TaskSpec(task_id="big::reduce", feature_id="big", kind="reduce", deps=[t.task_id for t in atasks], input_hash="h_reduce", reduce=ReducePayload(feature_id="big", feature_title="大页", analyze_task_ids=[t.task_id for t in atasks]))
    render_t = TaskSpec(task_id="big::render_srs", feature_id="big", kind="render_srs", deps=["big::reduce"], input_hash="h_render", est_tokens=4_000, render_srs=RenderSrsPayload(feature_id="big", feature_title="大页", reduce_task_id="big::reduce"))
    tc_tasks = [
        TaskSpec(task_id=f"big::testcase::{i:02d}", feature_id="big", kind="testcase", deps=["big::reduce"], input_hash=f"h_tc_{i:02d}", testcase=TestCasePayload(feature_id="big", feature_title="大页", reduce_task_id="big::reduce", analyze_task_id=atasks[i - 1].task_id, shard_index=i - 1, total_shards=10))
        for i in range(1, 11)
    ]
    big_plan = FeatureDagPlan(feature_id="big", title="大页", analyze_tasks=atasks, reduce_task=reduce_t, render_srs_task=render_t, testcase_tasks=tc_tasks)

    sched = TaskScheduler(output_dir=str(tmp_path / "out_big"), max_workers=4, resume=True)
    rep1 = sched.run([big_plan], lambda t, _d: TaskResult(task_id=t.task_id, feature_id=t.feature_id, kind=t.kind, input_hash=t.input_hash, passed=(t.task_id != "big::analyze::10"), error=("fail_10" if t.task_id == "big::analyze::10" else ""), artifact={"id": t.task_id}))
    assert rep1.feature_statuses["big"] == "failed" and rep1.results["big::reduce"].status == "skipped" and rep1.results["big::render_srs"].status == "skipped"
    assert rep1.counts == {"total": 22, "passed": 9, "cached": 0, "executed": 9, "failed": 1, "skipped": 12}

    executed_run2: List[str] = []
    rep2 = sched.run([big_plan], lambda t, _d: (executed_run2.append(t.task_id) or TaskResult(task_id=t.task_id, feature_id=t.feature_id, kind=t.kind, input_hash=t.input_hash, passed=True, artifact={"id": t.task_id})))
    assert rep2.feature_statuses["big"] == "passed"
    assert rep2.counts == {"total": 22, "passed": 22, "cached": 9, "executed": 13, "failed": 0, "skipped": 0}
    assert all(f"big::analyze::{i:02d}" not in executed_run2 for i in range(1, 10))
    assert "big::render_srs" in executed_run2

    # 2. K=1 warm_messages memory-only KV-Cache pass-through + parallel render_srs || testcase
    k1_a = TaskSpec(task_id="light::analyze::01", feature_id="light", kind="analyze", deps=[], input_hash="hk1", analyze=AnalyzePayload(feature_id="light", feature_title="轻页", scope_ids=["main"]))
    k1_r = TaskSpec(task_id="light::reduce", feature_id="light", kind="reduce", deps=["light::analyze::01"], input_hash="hk1_r", reduce=ReducePayload(feature_id="light", feature_title="轻页", analyze_task_ids=["light::analyze::01"]))
    k1_rs = TaskSpec(task_id="light::render_srs", feature_id="light", kind="render_srs", deps=["light::reduce"], input_hash="hk1_rs", est_tokens=3_000, render_srs=RenderSrsPayload(feature_id="light", feature_title="轻页", reduce_task_id="light::reduce"))
    k1_tc = TaskSpec(task_id="light::testcase::01", feature_id="light", kind="testcase", deps=["light::reduce"], input_hash="hk1_tc", testcase=TestCasePayload(feature_id="light", feature_title="轻页", reduce_task_id="light::reduce", analyze_task_id="light::analyze::01"))
    k1_plan = FeatureDagPlan(feature_id="light", title="轻页", analyze_tasks=[k1_a], reduce_task=k1_r, render_srs_task=k1_rs, testcase_tasks=[k1_tc])
    k2_plan = FeatureDagPlan(
        feature_id="dual", title="双任务页",
        analyze_tasks=[
            TaskSpec(task_id="dual::analyze::01", feature_id="dual", kind="analyze", deps=[], input_hash="hd1", analyze=AnalyzePayload(feature_id="dual", feature_title="双任务页", scope_ids=["s1"])),
            TaskSpec(task_id="dual::analyze::02", feature_id="dual", kind="analyze", deps=[], input_hash="hd2", analyze=AnalyzePayload(feature_id="dual", feature_title="双任务页", scope_ids=["s2"])),
        ],
        reduce_task=TaskSpec(task_id="dual::reduce", feature_id="dual", kind="reduce", deps=["dual::analyze::01", "dual::analyze::02"], input_hash="hdr", reduce=ReducePayload(feature_id="dual", feature_title="双任务页", analyze_task_ids=["dual::analyze::01", "dual::analyze::02"])),
        render_srs_task=TaskSpec(task_id="dual::render_srs", feature_id="dual", kind="render_srs", deps=["dual::reduce"], input_hash="hdrs", est_tokens=3_000, render_srs=RenderSrsPayload(feature_id="dual", feature_title="双任务页", reduce_task_id="dual::reduce")),
        testcase_tasks=[TaskSpec(task_id="dual::testcase::01", feature_id="dual", kind="testcase", deps=["dual::reduce"], input_hash="hdtc1", testcase=TestCasePayload(feature_id="dual", feature_title="双任务页", reduce_task_id="dual::reduce", analyze_task_id="dual::analyze::01", shard_index=0, total_shards=2))],
    )

    seen_warm: Dict[str, Any] = {}
    conc = [0, 0]
    stage2_conc = [0, 0]
    lock = threading.Lock()

    def _exec_warm(t: TaskSpec, deps: Dict[str, TaskResult]) -> TaskResult:
        if t.kind == "analyze":
            with lock:
                conc[0] += 1
                conc[1] = max(conc[1], conc[0])
            time.sleep(0.02)
            with lock:
                conc[0] -= 1
            return TaskResult(task_id=t.task_id, feature_id=t.feature_id, kind=t.kind, input_hash=t.input_hash, passed=True, warm_messages=[{"role": "system", "content": "SYS"}, {"role": "user", "content": "USR"}])
        if t.kind in ("render_srs", "testcase"):
            with lock:
                stage2_conc[0] += 1
                stage2_conc[1] = max(stage2_conc[1], stage2_conc[0])
            time.sleep(0.02)
            with lock:
                stage2_conc[0] -= 1
            if t.kind == "testcase":
                seen_warm[t.task_id] = deps[t.deps[0]].warm_messages
        return TaskResult(task_id=t.task_id, feature_id=t.feature_id, kind=t.kind, input_hash=t.input_hash, passed=True)

    sched_w = TaskScheduler(output_dir=str(tmp_path / "out_warm"), max_workers=3, resume=True)
    assert sched_w.run([k1_plan, k2_plan], _exec_warm).feature_statuses == {"light": "passed", "dual": "passed"}
    assert conc[1] >= 2 and stage2_conc[1] >= 2
    assert seen_warm["light::testcase::01"] == [{"role": "system", "content": "SYS"}, {"role": "user", "content": "USR"}]
    assert seen_warm["dual::testcase::01"] is None
    assert "warm_messages" not in json.loads(Path(sched_w.cache.cache_path(k1_a.task_id, k1_a.input_hash)).read_text(encoding="utf-8"))

    seen_over: Dict[str, Any] = {}
    TaskScheduler(output_dir=str(tmp_path / "out_over"), max_workers=1, resume=False, budget_profile=ModelBudgetProfile(stage2_prefix_cache_tokens=4_000)).run(
        [k1_plan],
        lambda t, deps: (seen_over.__setitem__(t.task_id, deps[t.deps[0]].warm_messages) if t.kind == "testcase" else None) or TaskResult(task_id=t.task_id, feature_id=t.feature_id, kind=t.kind, input_hash=t.input_hash, passed=True, warm_messages=[{"role": "user", "content": "a" * 20_000}] if t.kind == "analyze" else None),
    )
    assert seen_over["light::testcase::01"] is None


def test_task_engine_k1_warm_k2_reduce_resume_invalidation_and_draft_isolation(tmp_path: Path):
    """Unified v5 TaskEngine E2E: K=1 warm KV-Cache, K=2 reduce/table-dedup, -q run.log, --resume, and drafts/ quarantine."""
    repo = _build_v3_e2e_repo(tmp_path / "app")
    out_dir = tmp_path / "out"

    class _TableExtractor(ISchemaExtractor):
        def enrich_slice(self, bslice: BackendSlice, *, project_root, repo_index, project_config, controller_file=""):
            if bslice.route_id == "r:h1":
                bslice.table_schemas.append(TableSchemaEntity(table_name="t_heavy", entity_name="HeavyEntity", primary_key="id", key_columns=["id", "name"], source_anchor="mapper/HeavyMapper.xml"))

    class _V5MockProvider(IModelProvider):
        def __init__(self) -> None:
            self.calls = 0
            self.stage2_msg_lens: Dict[str, int] = {}
            self.render_prompts: Dict[str, str] = {}

        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            self.calls += 1
            joined = "\n".join(str(m.get("content") or "") for m in messages)
            if response_schema is FactDraftOutput:
                assert not tools
                if "`light_page`" in joined:
                    d = {
                        "feature_name": "轻量列表页", "menu_path": "/light", "api_endpoint": "GET /light/list", "summary": "轻量查询",
                        "fact_scopes": [{"scope_name": "列表查询", "actors": "已登录用户", "scene_type": "LIST", "summary_steps": ["点击查询拉取列表"], "buttons": [{"name": "查询", "logic": "调 /light/list"}]}],
                        "api_contracts": [{"endpoint": "GET /light/list", "purpose": "查询"}],
                        "business_rules": [{"rule_id": "BR_001", "rule_type": "WORKFLOW", "tier": "CLIENT_UI", "code_anchor": "src/pages/LightPage.tsx:2-3", "description": "点击查询调用 /light/list"}],
                    }
                elif "* `POST /heavy/save`" in joined:
                    d = {
                        "feature_name": "重载双任务页", "menu_path": "/heavy", "api_endpoint": "POST /heavy/save", "summary": "保存",
                        "fact_scopes": [{"scope_name": "保存表单", "actors": "已登录用户", "scene_type": "FORM", "summary_steps": ["提交保存"], "buttons": [{"name": "保存", "logic": "调 /heavy/save"}]}],
                        "table_schemas": [{"table_name": "heavy", "entity_name": "HeavyEntity", "primary_key": "id", "key_columns": ["id"]}],
                        "api_contracts": [{"endpoint": "POST /heavy/save", "purpose": "保存"}],
                        "business_rules": [{"rule_id": "BR_001", "rule_type": "WORKFLOW", "tier": "BACKEND_SERVICE", "code_anchor": "backend/HeavyCtrl.java:2-5", "description": "保存主记录"}],
                    }
                else:
                    d = {
                        "feature_name": "重载双任务页", "menu_path": "/heavy", "api_endpoint": "GET /light/info", "summary": "详情",
                        "fact_scopes": [{"scope_name": "查看详情", "actors": "已登录用户", "scene_type": "FORM", "summary_steps": ["查看详情"], "buttons": [{"name": "详情", "logic": "调 /light/info"}]}],
                        "api_contracts": [{"endpoint": "GET /light/info", "purpose": "详情"}],
                        "business_rules": [{"rule_id": "BR_001", "rule_type": "WORKFLOW", "tier": "BACKEND_SERVICE", "code_anchor": "backend/LightCtrl.java:3", "description": "查询详情"}],
                    }
                return TurnResponse(parsed_dict=d, content=json.dumps(d, ensure_ascii=False), raw_assistant_msg={"role": "assistant", "content": json.dumps(d, ensure_ascii=False)})
            if response_schema is SrsRenderOutput:
                assert not tools and "export function" not in joined and "class HeavyCtrl" not in joined
                if "轻量列表页" in joined:
                    self.render_prompts["light"] = joined
                    r = {
                        "summary": "提供轻量列表的实时检索与展示能力。",
                        "sub_use_cases": [{"use_case_name": "列表查询", "description": "按条件查询列表数据", "actors": "已登录用户", "post_condition": "列表刷新展示", "scene_type": "LIST", "buttons": [{"name": "查询", "logic": "发起查询"}], "flow_steps": [{"step_no": 1, "actor": "用户", "system_behavior": "点击查询刷新列表", "business_rule": "BR_001"}]}],
                    }
                else:
                    self.render_prompts["heavy"] = joined
                    r = {
                        "summary": "提供重载记录的保存提交与详情查看能力。",
                        "sub_use_cases": [
                            {"use_case_name": "保存记录", "description": "提交保存记录", "actors": "已登录用户", "post_condition": "保存落库", "scene_type": "FORM", "buttons": [{"name": "保存", "logic": "提交保存"}], "flow_steps": [{"step_no": 1, "actor": "用户", "system_behavior": "提交记录", "business_rule": "BR_001"}]},
                            {"use_case_name": "查看详情", "description": "查看记录详情", "actors": "已登录用户", "post_condition": "展示详情", "scene_type": "FORM", "buttons": [{"name": "详情", "logic": "查看详情"}], "flow_steps": [{"step_no": 1, "actor": "用户", "system_behavior": "点击详情", "business_rule": "BR_002"}]},
                        ],
                    }
                return TurnResponse(parsed_dict=r, content=json.dumps(r, ensure_ascii=False))
            if response_schema is Stage2TestCasesOutput:
                tag = "light" if "轻量列表页" in joined else ("heavy_save" if "保存表单" in joined else "heavy_info")
                self.stage2_msg_lens[tag] = len(messages)
                rule_ref = "BR_002" if ("BR_002" in joined and tag != "light") else "BR_001"
                tc = {"test_cases": [{"case_id": "TC_001", "type": "POSITIVE", "title": f"{tag}正向", "pre_condition": "已登录", "input_and_steps": "点击按钮", "expected_ui": "成功", "expected_db": "一致", "related_rules": [rule_ref]}]}
                return TurnResponse(parsed_dict=tc, content=json.dumps(tc, ensure_ascii=False))
            # Tier-2 semantic verifier response
            payload = json.loads(messages[-1]["content"])
            verdicts = [{"rule_id": r["rule_id"], "verdict": "SUPPORTED", "reason": "ok"} for r in (payload.get("rules") or [])]
            if payload.get("fact_claims"):
                verdicts.append({"rule_id": "SRS_BODY", "verdict": "SUPPORTED", "reason": "ok"})
            return TurnResponse(parsed_dict={"verdicts": verdicts})

    _configure_logging(verbose=False, quiet=True)
    pkg_logger = logging.getLogger("case_builder")
    assert pkg_logger.level == logging.WARNING

    profile = ModelBudgetProfile(max_routes_per_task=1, split_backend_tokens=2_000, max_backend_tokens=3_000)
    prov = _V5MockProvider()
    cfg = PipelineConfig(project_root=str(repo), output_dir=str(out_dir), auto_index=False, semantic_critic="strict")
    engine = TaskEngine(cfg, model_provider=prov, budget_profile=profile)
    engine.graph_store._schema_extractors = (_TableExtractor(),)

    delivered = engine.run_pipeline(resume=True, workers=2)
    assert pkg_logger.level == logging.WARNING
    assert len(delivered) == 2 and engine.last_failed_entries == []
    by_menu = {a.menu_path: a for a in delivered}

    # K=1 light_page reused warm_messages prefix (4 messages) + persisted Fact IR + rendered SRS summary
    light = by_menu["/light"]
    assert light.agent_metadata["stage2_shared_prefix"] is True and prov.stage2_msg_lens["light"] == 4
    assert light.business_rules[0].verification_tier == "SEMANTIC"
    assert light.summary == "提供轻量列表的实时检索与展示能力。"
    light_ir_path = out_dir / "ir" / "light_page.fact.json"
    heavy_ir_path = out_dir / "ir" / "heavy_page.fact.json"
    assert light_ir_path.is_file() and heavy_ir_path.is_file()
    heavy_ir = FeatureFactIR.model_validate_json(heavy_ir_path.read_text(encoding="utf-8"))
    assert [r.rule_id for r in heavy_ir.business_rules] == ["BR_001", "BR_002"]
    assert [t.table_name for t in heavy_ir.table_schemas] == ["t_heavy"]

    # K=2 heavy_page renumbered BR/TC, anchored static `t_heavy`, hydrated permissions, and preserved untouched appendices
    heavy = by_menu["/heavy"]
    assert heavy.agent_metadata["stage2_shared_prefix"] is False
    assert heavy.agent_metadata["fact_ir_file"] == "ir/heavy_page.fact.json"
    assert [r.rule_id for r in heavy.business_rules] == ["BR_001", "BR_002"]
    assert [tc.case_id for tc in heavy.test_cases] == ["TC_001", "TC_002"]
    assert [t.table_name for t in heavy.table_schemas] == ["t_heavy"]
    assert "heavy:edit" in (heavy.access_control.roles_or_permissions if heavy.access_control else [])
    assert heavy.summary == "提供重载记录的保存提交与详情查看能力。"

    run_log = (out_dir / "run.log").read_text(encoding="utf-8")
    assert "分析中:" in run_log and "完成:" in run_log
    summary = json.loads((out_dir / "run_summary.json").read_text(encoding="utf-8"))
    assert summary["engine"] == "v5-task-first" and summary["features_passed"] == 2
    assert summary["quality"]["semantic_verified_ratio"] == 1.0

    # Atomic resume with unchanged sources -> 0 new LLM calls
    calls_before = prov.calls
    engine.run_pipeline(resume=True, workers=2)
    assert prov.calls == calls_before

    # Edit LightPage.tsx -> invalidates ONLY light_page; failing gate quarantines to drafts/
    (repo / "src" / "pages" / "LightPage.tsx").write_text(
        "export function LightPage() {\n  const onSearch = () => fetch('/light/list');\n  return <button onClick={onSearch}>查询V2</button>;\n}\n",
        encoding="utf-8",
        newline="\n",
    )

    class _BadProvider(IModelProvider):
        def chat_turn(self, messages, **_kw):
            bad = {"feature_name": "轻量列表页", "menu_path": "/light", "fact_scopes": [{"scope_name": "查", "actors": "已登录用户"}], "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "Missing.tsx:99", "description": "坏锚点"}]}
            return TurnResponse(parsed_dict=bad, content=json.dumps(bad, ensure_ascii=False))

    eng_bad = TaskEngine(PipelineConfig(project_root=str(repo), output_dir=str(out_dir), auto_index=False, semantic_critic="off", repair_turns=0), model_provider=_BadProvider(), budget_profile=profile)
    eng_bad.run_pipeline(target_entry_id="light_page", resume=True, workers=1)
    assert eng_bad.last_failed_entries == ["light_page"]
    assert rejection_draft_path(out_dir, "/light").is_file()


def test_audit_zero_read_token_estimation_drift_gate_and_sibling_web_dir(tmp_path: Path, monkeypatch):
    # 1. Zero-read audit + pre-run Token estimation + drift HIGH cluster
    clean_repo = _build_v3_e2e_repo(tmp_path / "clean")

    def _forbid_slice(*_a, **_kw):
        raise AssertionError("v5 audit must NEVER render backend slices")

    monkeypatch.setattr(GraphStore, "slice_by_route", _forbid_slice)
    monkeypatch.setattr(GraphStore, "slice_by_symbol", _forbid_slice)

    report = AuditRunner.run(str(clean_repo))
    m = report.metrics
    assert report.schema_version == "3.0" and m.total_entries == 2 and m.matched_unique_routes == 3
    assert m.unique_dict_codes == 1 and m.active_ui_actions == 3 and m.anomaly_counts == {}
    assert m.est_input_tokens_baseline > 0 and m.est_output_tokens_baseline > 0 and m.est_total_tokens_with_retry > m.est_total_tokens_baseline
    summary = AuditRunner.format_console_summary(report)
    assert "预计 Token 消耗" in summary and "轻页 K=1 占比" in summary

    drift_report = AuditRunner.run(str(_build_v3_e2e_repo(tmp_path / "drift", with_drift=True)))
    assert drift_report.metrics.anomaly_counts.get("ANOMALY_MANIFEST_DRIFT") == 1
    assert any(c.cluster_id == "INV05_ANOMALY_MANIFEST_DRIFT" and c.severity == "HIGH" for c in drift_report.clusters)
    diff = compare_audit_reports(report, drift_report)
    assert not diff.passed and any(r.metric == "anomaly:ANOMALY_MANIFEST_DRIFT" for r in diff.regressions)

    # 2. Sibling backend `web/` dir does NOT mislead client_root when manifest.json is at project root
    desktop = tmp_path / "desktop"
    (desktop / "web" / "src").mkdir(parents=True)
    (desktop / "tool").mkdir(parents=True)
    (desktop / "tool" / "Main.fxml").write_text("<VBox/>\n", encoding="utf-8")
    (desktop / ".casebuilder").mkdir()
    (desktop / ".casebuilder" / "manifest.json").write_text(
        json.dumps({"version": 3, "features": [{"feature_id": "main", "title": "主窗口", "entry_ref": "/main", "primary_file": "tool/Main.fxml", "scopes": [{"scope_id": "s1", "files": [{"path": "tool/Main.fxml"}]}]}]}),
        encoding="utf-8",
    )
    assert Path(AuditRunner.run(str(desktop), client_dir="tool").client_root).resolve() == desktop.resolve()


def test_golden_fixtures_6_of_6_pass():
    golden_root = Path(__file__).resolve().parent / "golden_fixtures"
    passed, details = run_golden_suite(str(golden_root))
    assert len(details) == 6
    assert passed, f"Golden suite failed: {details}"


def test_provider_xor_429_retry_pseudo_stop_think_and_telemetry(monkeypatch):
    monkeypatch.setattr("case_builder.llm.provider.time.sleep", lambda _s: None)
    prov = UniversalOpenAICompatibleProvider("http://mock.local/v1", "k", "m", max_retries=3)

    _, p_tools = prov._build_payload([{"role": "user", "content": "hi"}], [{"type": "function"}], "auto", 0.2, 1024, None, FactDraftOutput)
    assert "tools" in p_tools and "response_format" not in p_tools
    _, p_schema = prov._build_payload([{"role": "user", "content": "hi"}], None, None, 0.2, 1024, None, FactDraftOutput)
    assert "response_format" in p_schema and "tools" not in p_schema

    class _FakeResp:
        def __init__(self, status_code: int, body: dict) -> None:
            self.status_code = status_code
            self._body = body
            self.text = json.dumps(body)

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise requests.exceptions.HTTPError(f"HTTP {self.status_code}", response=self)

        def json(self) -> dict:
            return self._body

    queue = [
        _FakeResp(429, {"error": "rate limit"}),
        _FakeResp(200, {"choices": [{"finish_reason": "stop", "message": {"content": '<think>internal</think>{"ok": 1}'}}], "usage": {"prompt_tokens": 100, "completion_tokens": 20}}),
        _FakeResp(200, {"choices": [{"finish_reason": "stop", "message": {"content": '{"truncated": '}}], "usage": {"prompt_tokens": 50, "completion_tokens": 256}}),
    ]
    monkeypatch.setattr(prov._get_session(), "post", lambda *a, **kw: queue.pop(0))

    tel = RunTelemetry()
    with bind_run_telemetry(tel):
        t1 = prov.chat_turn([{"role": "user", "content": "1"}], max_tokens=256)
        t2 = prov.chat_turn([{"role": "user", "content": "2"}], max_tokens=256)

    assert t1.parsed_dict == {"ok": 1} and not t1.truncated
    assert t2.truncated is True and t2.parsed_dict is None
    stats = prov.get_usage_stats()
    assert stats["calls"] == 2 and stats["retries"] == 1 and stats["length_truncations"] == 1 and stats["total_tokens"] == 426
    stage_sum = summarize_llm_timings(tel.all_timings())["UNSPECIFIED"]
    assert stage_sum["calls"] == 2 and stage_sum["prompt_tokens"] == 150 and stage_sum["completion_tokens"] == 276


def test_provider_response_format_session_downgrade_and_env(monkeypatch):
    # 1. Explicit env modes: json_object (preserves tools when tool_choice="none") and none
    monkeypatch.setenv("CODEGRAPH_LLM_RESPONSE_FORMAT", "json_object")
    p_obj = UniversalOpenAICompatibleProvider("http://mock.local/v1", "k", "m")
    _, pl_obj = p_obj._build_payload([{"role": "user", "content": "hi"}], [{"type": "function"}], "none", 0.2, 512, None, FactDraftOutput)
    assert pl_obj["response_format"] == {"type": "json_object"}
    assert "tools" in pl_obj and pl_obj["tool_choice"] == "none"

    monkeypatch.setenv("CODEGRAPH_LLM_RESPONSE_FORMAT", "none")
    p_none = UniversalOpenAICompatibleProvider("http://mock.local/v1", "k", "m")
    _, pl_none = p_none._build_payload([{"role": "user", "content": "hi"}], [{"type": "function"}], "none", 0.2, 512, None, FactDraftOutput)
    assert "response_format" not in pl_none and pl_none["tool_choice"] == "none"

    # 2. Auto mode (default json_schema): strict XOR with tools while json_schema active; downgrades to json_object on truncation
    monkeypatch.delenv("CODEGRAPH_LLM_RESPONSE_FORMAT", raising=False)
    prov = UniversalOpenAICompatibleProvider("http://mock.local/v1", "k", "m")
    _, pl1 = prov._build_payload([{"role": "user", "content": "hi"}], [{"type": "function"}], "none", 0.2, 512, None, FactDraftOutput)
    assert pl1["response_format"]["type"] == "json_schema" and "tools" not in pl1

    class _TruncResp:
        status_code = 200
        text = ""
        def raise_for_status(self) -> None:
            pass
        def json(self) -> dict:
            return {"choices": [{"finish_reason": "length", "message": {"content": "{}"}}], "usage": {"prompt_tokens": 10, "completion_tokens": 512}}

    monkeypatch.setattr(prov._get_session(), "post", lambda *a, **kw: _TruncResp())
    turn = prov.chat_turn([{"role": "user", "content": "hi"}], max_tokens=512, response_schema=FactDraftOutput)
    assert turn.truncated is True
    _, pl2 = prov._build_payload([{"role": "user", "content": "hi"}], [{"type": "function"}], "none", 0.2, 512, None, FactDraftOutput)
    assert pl2["response_format"] == {"type": "json_object"} and pl2["tool_choice"] == "none"

    # 3. RunTelemetry.summary() aggregates usage and stage breakdown cleanly
    tel = RunTelemetry()
    tel.record({"stage": "EXPLORE", "elapsed_ms": 100, "prompt_tokens": 1000, "cached_tokens": 500, "completion_tokens": 50, "reasoning_tokens": 0})
    tel.record({"stage": "SYNTHESIZE", "elapsed_ms": 200, "prompt_tokens": 1200, "cached_tokens": 1000, "completion_tokens": 300, "reasoning_tokens": 10})
    s = tel.summary(provider_usage={"retries": 1, "length_truncations": 0, "json_repairs": 2})
    assert s["usage"]["calls"] == 2 and s["usage"]["total_tokens"] == 2550 and s["usage"]["cached_tokens"] == 1500
    assert s["usage"]["retries"] == 1 and s["usage"]["json_repairs"] == 2
    assert set(s["llm_stage_breakdown"].keys()) == {"EXPLORE", "SYNTHESIZE"}


def test_markdown_exporter_and_cli_v5_flags(tmp_path: Path, monkeypatch, capsys):
    # 1. MarkdownExporter page_elements + DictCatalog inline hints
    catalog = DictCatalog(dictionaries={
        "ORDER_STATUS": DictDefinition(dict_code="ORDER_STATUS", dict_name="订单状态", items=[DictItem(value="0", label="待支付"), DictItem(value="1", label="已支付")]),
        "BIG_REGION": DictDefinition(dict_code="BIG_REGION", dict_name="大区", items=[DictItem(value=str(i), label=f"区{i}") for i in range(10)]),
    })
    asset = FeatureAsset.model_validate({
        "feature_name": "概览看板", "menu_path": "/dashboard", "api_endpoint": "GET /api/dash",
        "sub_use_cases": [{
            "use_case_name": "看板展示", "scene_type": "CUSTOM_PAGE",
            "form_fields": [{"label": "状态", "widget_type": "select", "dict_code": "ORDER_STATUS", "business_rule": "必填"}],
            "list_columns": [{"label": "区域", "dict_code": "BIG_REGION", "display_rule": "按编码映射"}],
            "filters": [{"label": "未知项", "widget_type": "select", "dict_code": "MISSING_DICT", "description": "按字典筛选"}],
            "page_elements": [{"element": "指标卡片", "description": "展示近7日订单总量"}],
        }],
    })
    md_path, dict_path = tmp_path / "dash.md", tmp_path / "DATA_DICTIONARY.md"
    MarkdownExporter.export_feature(asset, str(md_path), dict_catalog=catalog)
    MarkdownExporter.export_data_dictionary(catalog, str(dict_path))
    md = md_path.read_text(encoding="utf-8")
    assert "**页面元素**" in md and "0=待支付、1=已支付" in md and "../DATA_DICTIONARY.md#big_region" in md and "[待补录字典: MISSING_DICT]" in md
    assert '<a id="big_region"></a>' in dict_path.read_text(encoding="utf-8")

    # 2. CLI 5 commands & v5 budget/turn flags propagation
    parser = build_parser()
    for cmd in (
        ["scan"],
        ["build", "--entry", "foo", "--model", "workbuddy-dsf-4.1"],
        ["all", "--limit", "5", "--model", "workbuddy-dsf-4.1", "--model-context-limit", "200000", "--model-output-limit", "32768"],
        ["export"],
        ["audit", "--golden-dir", "x"],
    ):
        assert parser.parse_args(cmd).command == cmd[0]
    parsed_all = parser.parse_args(["all", "--model", "workbuddy-dsf-4.1", "--model-context-limit", "200000", "--model-output-limit", "32768"])
    assert parsed_all.model == "workbuddy-dsf-4.1" and parsed_all.model_context_limit == 200_000 and parsed_all.model_output_limit == 32_768

    captured: List[TaskEngine] = []

    class _CapturingEngine(TaskEngine):
        def run_pipeline(self, *a, **kw):
            captured.append(self)
            return []

        def scan_features(self):
            captured.append(self)
            return []

        def reexport_assets(self):
            captured.append(self)
            return []

    monkeypatch.setattr(cli, "TaskEngine", _CapturingEngine)
    cli.main(["build", "--project", str(tmp_path), "--entry", "Orders", "--no-auto-index", "--budget-preset", "compact-16k", "--explore-turns", "1", "--repair-turns", "2", "--format-retries", "0"])
    eng = captured[-1]
    assert eng.budget_profile.profile_name == "compact-16k" and eng.explore_turns == 1 and eng.repair_turns == 2 and eng.format_retries == 0
    cli.main(["scan", "--project", str(tmp_path)])
    cli.main(["export", "--project", str(tmp_path)])
    assert len(captured) == 3

    repo = _build_v3_e2e_repo(tmp_path / "cli_audit")
    audit_json = tmp_path / "audit.json"
    cli.main(["audit", "--project", str(repo), "--budget-preset", "compact-16k", "--output", str(audit_json)])
    assert json.loads(audit_json.read_text(encoding="utf-8"))["budget_profile_name"] == "compact-16k"
    assert "预计 Token 消耗" in capsys.readouterr().out

    # 3. CLI --model-context-limit / --model-output-limit overlay preserves .casebuilder.yml preset + INV06 oversized whole-file check
    (repo / ".casebuilder.yml").write_text("version: 1\nbudget:\n  preset: extended-64k\n  repair_turns: 2\n", encoding="utf-8")
    cli.main(["build", "--project", str(repo), "--entry", "Orders", "--no-auto-index", "--model-context-limit", "200000", "--model-output-limit", "32768"])
    ov_eng = captured[-1]
    assert ov_eng.budget_profile.profile_name == "extended-64k" and ov_eng.budget_profile.repair_turns == 2
    assert ov_eng.budget_profile.model_context_limit == 200_000 and ov_eng.budget_profile.api_max_tokens == 32_768

    light_file = repo / "src" / "pages" / "LightPage.tsx"
    light_file.write_text(
        light_file.read_text(encoding="utf-8") + "\n".join(f"export const big_{i:04d} = 'abcdefghijklmnopqrstuvwxyz0123456789';" for i in range(400)) + "\n",
        encoding="utf-8",
    )
    ov_report = AuditRunner.run(str(repo), budget_profile=ModelBudgetProfile.from_preset("compact-16k"))
    assert ov_report.metrics.anomaly_counts.get("ANOMALY_OVERSIZED_SCOPE_FILE") == 1
    assert any(c.cluster_id == "INV06_OVERSIZED_SCOPE_FILE" and c.severity == "MEDIUM" for c in ov_report.clusters)

    # 4. AgentLoop forwards budget_profile.api_max_tokens to provider.chat_turn
    seen_max_tokens: List[int] = []

    class _MaxTokProvider(IModelProvider):
        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            seen_max_tokens.append(max_tokens)
            return TurnResponse(content=json.dumps({"feature_name": "X", "fact_scopes": [], "business_rules": []}), parsed_dict={"feature_name": "X", "fact_scopes": [], "business_rules": []})

    from case_builder.agent.loop import AgentLoop, GateResult
    from case_builder.agent.tools import ToolRegistry
    loop = AgentLoop(
        provider=_MaxTokProvider(),
        tools=ToolRegistry(),
        output_schema=FactDraftOutput,
        gate=lambda _out, _turn: GateResult(passed=True),
        budget_profile=ModelBudgetProfile.from_preset("standard-32k").with_model_limits(output_limit=32_768),
        start_with_tools=False,
    )
    loop.run("sys", "user")
    assert seen_max_tokens == [32_768]


def test_p1_scheduler_does_not_attach_fresh_warm_messages_to_cached_reduce(tmp_path: Path):
    from case_builder.scheduler import TaskCacheStore

    plan = FeatureDagPlan(
        feature_id="f1", title="F1",
        analyze_tasks=[TaskSpec(task_id="f1::analyze::01", feature_id="f1", kind="analyze", deps=[], input_hash="h_a", analyze=AnalyzePayload(feature_id="f1", feature_title="F1"))],
        reduce_task=TaskSpec(task_id="f1::reduce", feature_id="f1", kind="reduce", deps=["f1::analyze::01"], input_hash="h_r", reduce=ReducePayload(feature_id="f1", feature_title="F1", analyze_task_ids=["f1::analyze::01"])),
        render_srs_task=TaskSpec(task_id="f1::render_srs", feature_id="f1", kind="render_srs", deps=["f1::reduce"], input_hash="h_s", render_srs=RenderSrsPayload(feature_id="f1", feature_title="F1", reduce_task_id="f1::reduce")),
        testcase_tasks=[TaskSpec(task_id="f1::testcase::01", feature_id="f1", kind="testcase", deps=["f1::reduce"], input_hash="h_t", testcase=TestCasePayload(feature_id="f1", feature_title="F1", reduce_task_id="f1::reduce", analyze_task_id="f1::analyze::01"))],
    )
    cache = TaskCacheStore(str(tmp_path))
    cache.save(TaskResult(
        task_id="f1::reduce", feature_id="f1", kind="reduce", input_hash="h_r", passed=True, status="passed",
        artifact={"fact_ir": {"business_rules": [{"rule_id": "BR-OLD"}]}},
    ))
    seen: Dict[str, Any] = {}

    def _exec(task: TaskSpec, deps: Dict[str, TaskResult]) -> TaskResult:
        if task.kind == "analyze":
            return TaskResult(
                task_id=task.task_id, feature_id=task.feature_id, kind="analyze", input_hash=task.input_hash,
                passed=True, status="passed", warm_messages=[{"role": "assistant", "content": "BR-NEW"}],
            )
        if task.kind == "testcase":
            seen["cached"] = deps["f1::reduce"].cached
            seen["warm_messages"] = deps["f1::reduce"].warm_messages
        return TaskResult(task_id=task.task_id, feature_id=task.feature_id, kind=task.kind, input_hash=task.input_hash, passed=True, status="passed")

    TaskScheduler(output_dir=str(tmp_path), max_workers=2, resume=True, cache_store=cache).run([plan], _exec)
    assert seen["cached"] is True
    assert seen["warm_messages"] is None


def test_ctx_llm_p0_provider_telemetry_on_parse_error_and_non_json_gateway_wrapping(monkeypatch):
    import pytest
    import requests
    from case_builder.llm.provider import GatewayRequestError

    # 1. RunTelemetry records call/tokens even when _parse_message raises on truncated tool_calls
    p = UniversalOpenAICompatibleProvider("http://example.test", "k", "m", max_retries=1)
    tel = RunTelemetry()

    class _Resp:
        def __init__(self, body=None, err=None):
            self._body, self._err = body, err

        def raise_for_status(self) -> None:
            return None

        def json(self):
            if self._err is not None:
                raise self._err
            return self._body

    monkeypatch.setattr(
        p._get_session(),
        "post",
        lambda *a, **kw: _Resp({
            "choices": [{"finish_reason": "length", "message": {"content": "", "tool_calls": [{"id": "1", "type": "function", "function": {"name": "read", "arguments": '{"p": 1'}}]}}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 200},
        }),
    )
    with bind_run_telemetry(tel):
        with pytest.raises(ValueError, match="原生工具调用不完整"):
            p.chat_turn([{"role": "user", "content": "hi"}], tools=[{"type": "function", "function": {"name": "read"}}])
    summary = tel.summary(provider_usage=p.get_usage_stats())["usage"]
    assert summary["calls"] == 1 and summary["prompt_tokens"] == 500 and summary["completion_tokens"] == 200 and summary["length_truncations"] == 1

    # 2. HTTP 200 non-JSON or non-dict body retries and raises GatewayRequestError (never raw JSONDecodeError/AttributeError)
    for bad_resp in (
        _Resp(err=requests.exceptions.JSONDecodeError("Expecting value", "<html>502</html>", 0)),
        _Resp(body=["unexpected_list"]),
    ):
        p2 = UniversalOpenAICompatibleProvider("http://example.test", "k", "m", max_retries=1)
        monkeypatch.setattr(p2._get_session(), "post", lambda *a, _r=bad_resp, **kw: _r)
        with pytest.raises(GatewayRequestError):
            p2._request_with_retries({}, {})


def test_ctx_llm_p12_provider_think_truncation_and_schema_unions():
    from enum import Enum
    from typing import Literal, Optional
    from pydantic import BaseModel, Field
    from case_builder.llm.schema import format_validation_error, render_pydantic_prompt_template

    p = UniversalOpenAICompatibleProvider("http://example.test", "k", "m")
    # #8: multi <think>, uppercase <THINK>, closing-only </think>, single-line fence
    for raw in (
        '<think>a</think>\n<think>b</think>\n{"ok": 1}',
        '<THINK>a</THINK>\n{"ok": 1}',
        'reasoning text</think>\n{"ok": 1}',
        '```json {"ok": 1}```',
    ):
        obj, repaired = p._parse_json_object(raw)
        assert obj == {"ok": 1} and repaired is False

    # #9: mid-string truncated JSON is marked truncated=True (not silently repaired into partial dict)
    t_cut = p._parse_message({"content": '{"items": [{"id": 1}, {"id": 2, "name": "cut'}, truncated=False, completion_tokens=100, max_tokens=16384)
    assert t_cut.truncated is True and t_cut.parsed_dict is None

    # #10: PEP 604 X | None, Literal, Enum, List[Dict], recursive cycle guard, Optional[List[SubModel]] typo hint
    class _Status(str, Enum):
        OPEN = "open"

    class _Child(BaseModel):
        label: str = Field(description="子标签")

    class _Root(BaseModel):
        opt_child: _Child | None = None
        mode: Literal["fast", "slow"]
        status: _Status
        meta_list: List[Dict[str, Any]]
        items: Optional[List[_Child]] = None

    tpl = json.loads(render_pydantic_prompt_template(_Root, indent=None))
    assert tpl["opt_child"] == {"label": "子标签"}
    assert tpl["mode"] == "fast"
    assert tpl["status"] == "open"
    assert tpl["meta_list"] == [{}]

    class _Node(BaseModel):
        name: str
        children: List["_Node"] = []

    _Node.model_rebuild()
    rec_tpl = json.loads(render_pydantic_prompt_template(_Node, indent=None))
    assert rec_tpl["name"] == "string"

    raw_bad = {"mode": "fast", "status": "open", "meta_list": [], "items": [{"labe": "typo"}]}
    try:
        _Root.model_validate(raw_bad)
    except Exception as exc:
        msg = format_validation_error(exc, raw_data=raw_bad, root_model=_Root)
        assert "检测到未定义字段: labe" in msg
