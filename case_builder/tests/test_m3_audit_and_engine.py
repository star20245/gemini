"""M3-B tests: v5 0-read AuditRunner pre-run Token estimator, token-batched SemanticVerifier, and TaskEngine + CLI."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import List

from case_builder import cli
from case_builder.agent.ledger import SourceLedger
from case_builder.agent.verifier import SemanticEvidenceVerifier
from case_builder.audit import AuditRunner
from case_builder.budget import ModelBudgetProfile
from case_builder.config import PipelineConfig
from case_builder.entities import BusinessRuleEntity, FeatureAsset, SrsDraftOutput, Stage2TestCasesOutput
from case_builder.llm.provider import IModelProvider, TurnResponse
from case_builder.scheduler import TaskEngine


def _build_v3_repo(tmp_path: Path, *, with_drift: bool = False) -> Path:
    (tmp_path / ".casebuilder").mkdir(parents=True)
    (tmp_path / ".codegraph").mkdir(parents=True)
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "backend").mkdir(parents=True)

    (tmp_path / "src" / "pages" / "OrderPage.tsx").write_text(
        "export function OrderPage() {\n"
        "  const onSearch = () => fetch('/api/orders/list');\n"
        "  const onSave = () => fetch('/api/orders/save');\n"
        "  return (\n"
        "    <div>\n"
        "      <button onClick={onSearch}>查询</button>\n"
        "      <button onClick={onSave}>保存</button>\n"
        "    </div>\n"
        "  );\n"
        "}\n",
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "backend" / "OrderCtrl.java").write_text(
        "class OrderCtrl {\n"
        "  void listOrders() { return; }\n"
        "  void saveOrder() {\n"
        "    if (name == null) throw new RuntimeException();\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
        newline="\n",
    )

    conn = sqlite3.connect(str(tmp_path / ".codegraph" / "codegraph.db"))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("r:list", "route", "GET /api/orders/list", "GET /api/orders/list", "backend/OrderCtrl.java", "java", 2, 2),
            ("m:list", "method", "listOrders", "OrderCtrl.listOrders", "backend/OrderCtrl.java", "java", 2, 2),
            ("r:save", "route", "POST /api/orders/save", "POST /api/orders/save", "backend/OrderCtrl.java", "java", 3, 5),
            ("m:save", "method", "saveOrder", "OrderCtrl.saveOrder", "backend/OrderCtrl.java", "java", 3, 5),
        ],
    )
    conn.executemany(
        "INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)",
        [
            ("r:list", "m:list", "references", None),
            ("r:save", "m:save", "references", None),
        ],
    )
    conn.commit()
    conn.close()

    actions = [
        {"name": "查询", "api_ref": "GET /api/orders/list", "file": "src/pages/OrderPage.tsx", "line": 6, "origin": "local"},
        {"name": "保存", "api_ref": "POST /api/orders/save", "file": "src/pages/OrderPage.tsx", "line": 7, "origin": "local"},
    ]
    if with_drift:
        actions.append({"name": "{{ dynBtn }}", "file": "src/pages/OrderPage.tsx", "line": 7, "origin": "local"})

    manifest = {
        "version": 3,
        "features": [{
            "feature_id": "order_mgr",
            "title": "订单管理",
            "module": "orders",
            "entry_ref": "/orders",
            "primary_file": "src/pages/OrderPage.tsx",
            "permissions": ["order:list", "order:save"],
            "dict_codes": ["ORDER_STATUS"],
            "scopes": [{
                "scope_id": "main",
                "title": "订单主列表",
                "files": [{"path": "src/pages/OrderPage.tsx"}],
                "actions": actions,
                "endpoints": [
                    {"method": "GET", "path": "/api/orders/list", "file": "src/pages/OrderPage.tsx", "line": 2},
                    {"method": "POST", "path": "/api/orders/save", "file": "src/pages/OrderPage.tsx", "line": 3},
                ],
            }],
        }],
    }
    (tmp_path / ".casebuilder" / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return tmp_path


def test_audit_v3_zero_read_token_estimation_and_drift_detection(tmp_path: Path, monkeypatch):
    repo = _build_v3_repo(tmp_path / "clean")
    from case_builder.workspace import GraphStore as _GS

    def _forbid_slice(*_a, **_kw):
        raise AssertionError("v5 audit must NEVER render backend slices")

    monkeypatch.setattr(_GS, "slice_by_route", _forbid_slice)
    monkeypatch.setattr(_GS, "slice_by_symbol", _forbid_slice)

    report = AuditRunner.run(str(repo))
    m = report.metrics
    assert report.schema_version == "3.0"
    assert m.total_entries == 1
    assert m.matched_be_entries == 1
    assert m.matched_unique_routes == 2
    assert m.total_planned_tasks == 1
    assert m.light_page_features == 1 and m.light_page_ratio == 1.0
    assert m.unique_dict_codes == 1
    assert m.unique_permissions == 2
    assert m.active_ui_actions == 2
    assert m.anomaly_counts == {}
    assert m.est_input_tokens_baseline > 0 and m.est_output_tokens_baseline > 0
    assert m.est_total_tokens_with_retry > m.est_total_tokens_baseline
    summary = AuditRunner.format_console_summary(report)
    assert "预计 Token 消耗" in summary and "轻页 K=1 占比" in summary

    # Drift detection flags ANOMALY_MANIFEST_DRIFT as HIGH
    drift_repo = _build_v3_repo(tmp_path / "drift", with_drift=True)
    drift_report = AuditRunner.run(str(drift_repo))
    assert drift_report.metrics.anomaly_counts.get("ANOMALY_MANIFEST_DRIFT") == 1
    assert any(c.cluster_id == "INV05_ANOMALY_MANIFEST_DRIFT" and c.severity == "HIGH" for c in drift_report.clusters)


def test_semantic_verifier_packs_batches_by_model_budget_profile_tokens(tmp_path: Path):
    f = tmp_path / "Svc.java"
    f.write_text("\n".join(f"int line_{i} = {i}; // " + ("x" * 60) for i in range(1, 80)) + "\n", encoding="utf-8")
    ledger = SourceLedger(str(tmp_path), str(tmp_path))
    ledger.register("Svc.java", start_line=1, end_line=80, origin="initial")

    rules = [
        BusinessRuleEntity(
            rule_id=f"BR_{i:03d}", rule_type="VALIDATION", tier="BACKEND_SERVICE",
            code_anchor=f"Svc.java:{i * 5}-{i * 5 + 4}",
            description=f"规则 {i}: 校验参数边界并抛出异常",
        )
        for i in range(1, 9)
    ]
    asset = FeatureAsset(feature_name="测试", menu_path="/test", business_rules=rules)

    seen_rule_counts: List[int] = []

    class _CountingVerifierProvider(IModelProvider):
        def chat_turn(self, messages, **_kw):
            payload = json.loads(messages[-1]["content"])
            batch_rules = payload.get("rules") or []
            seen_rule_counts.append(len(batch_rules))
            return TurnResponse(parsed_dict={
                "verdicts": [{"rule_id": r["rule_id"], "verdict": "SUPPORTED", "reason": "ok"} for r in batch_rules]
            })

    tight = ModelBudgetProfile(verifier_batch_max_rules=3, verifier_batch_tokens=2_000)
    res = SemanticEvidenceVerifier.verify(
        asset, ledger, _CountingVerifierProvider(), mode="strict", recheck_body=False, budget_profile=tight,
    )
    assert res.checked_count == 8 and res.supported_count == 8
    assert len(seen_rule_counts) >= 3
    assert all(c <= 3 for c in seen_rule_counts)


def test_task_engine_and_cli_v5_end_to_end_delivery_resume_and_draft_isolation(tmp_path: Path, capsys):
    repo = _build_v3_repo(tmp_path / "app")
    out_dir = tmp_path / "out"

    # 1. CLI scan & audit dispatch directly to v5 TaskEngine / AuditRunner.run_v3
    cli.main(["scan", "--project", str(repo)])
    scan_out = capsys.readouterr().out
    assert "[Scan v5]" in scan_out and "order_mgr" in scan_out

    audit_json = out_dir / "audit.json"
    cli.main(["audit", "--project", str(repo), "--budget-preset", "compact-16k", "--output", str(audit_json)])
    assert audit_json.is_file()
    saved_audit = json.loads(audit_json.read_text(encoding="utf-8"))
    assert saved_audit["budget_profile_name"] == "compact-16k"

    # 2. TaskEngine full build -> formal delivery + run_summary.json + 0-LLM resume
    class _PassProvider(IModelProvider):
        def __init__(self) -> None:
            self.calls = 0

        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            self.calls += 1
            if response_schema is SrsDraftOutput:
                d = {
                    "feature_name": "订单管理", "menu_path": "/orders", "api_endpoint": "GET /api/orders/list; POST /api/orders/save",
                    "summary": "订单列表与保存",
                    "sub_use_cases": [{
                        "use_case_name": "订单列表与保存", "description": "查询与保存订单",
                        "actors": "具备当前菜单访问权限的已登录用户", "post_condition": "列表刷新", "scene_type": "LIST",
                        "buttons": [
                            {"name": "查询", "logic": "调用 /api/orders/list"},
                            {"name": "保存", "logic": "调用 /api/orders/save"},
                        ],
                        "flow_steps": [{"step_no": 1, "actor": "用户", "system_behavior": "提交订单", "business_rule": "BR_001"}],
                    }],
                    "api_contracts": [
                        {"endpoint": "GET /api/orders/list", "purpose": "查询列表"},
                        {"endpoint": "POST /api/orders/save", "purpose": "保存订单"},
                    ],
                    "business_rules": [{
                        "rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE",
                        "code_anchor": "backend/OrderCtrl.java:3-5", "description": "名称为空时抛出异常",
                    }],
                }
                return TurnResponse(parsed_dict=d, content=json.dumps(d, ensure_ascii=False), raw_assistant_msg={"role": "assistant", "content": json.dumps(d, ensure_ascii=False)})
            if response_schema is Stage2TestCasesOutput:
                tc = {
                    "test_cases": [{
                        "case_id": "TC_001", "type": "POSITIVE", "title": "订单保存正向",
                        "pre_condition": "已登录", "input_and_steps": "点击保存",
                        "expected_ui": "保存成功", "expected_db": "数据入库", "related_rules": ["BR_001"],
                    }]
                }
                return TurnResponse(parsed_dict=tc, content=json.dumps(tc, ensure_ascii=False))
            raise AssertionError(f"Unexpected schema: {response_schema}")

    prov = _PassProvider()
    cfg = PipelineConfig(project_root=str(repo), output_dir=str(out_dir), auto_index=False, semantic_critic="off")
    engine = TaskEngine(cfg, model_provider=prov)
    delivered = engine.run_pipeline(resume=True, workers=2)
    assert len(delivered) == 1
    assert engine.last_failed_entries == []
    assert prov.calls == 2  # 1 Analyze + 1 TestCase
    assert (out_dir / "features" / "订单管理.md").is_file()
    summary = json.loads((out_dir / "run_summary.json").read_text(encoding="utf-8"))
    assert summary["engine"] == "v5-task-first" and summary["features_passed"] == 1

    # Re-run with --resume hits 100% cache -> 0 LLM calls
    engine.run_pipeline(resume=True, workers=2)
    assert prov.calls == 2

    # 3. Failed gate isolates cleanly to drafts/ and records last_failed_entries
    class _FailProvider(IModelProvider):
        def chat_turn(self, messages, **_kw):
            bad = {
                "feature_name": "订单管理", "menu_path": "/orders", "summary": "缺按钮",
                "sub_use_cases": [{
                    "use_case_name": "订单列表", "description": "查询",
                    "actors": "具备当前菜单访问权限的已登录用户", "post_condition": "展示", "scene_type": "LIST",
                    "buttons": [{"name": "查询", "logic": "查"}],
                }],
                "business_rules": [{
                    "rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE",
                    "code_anchor": "backend/OrderCtrl.java:3-5", "description": "名称为空抛异常",
                }],
            }
            return TurnResponse(parsed_dict=bad, content=json.dumps(bad, ensure_ascii=False))

    fail_out = tmp_path / "fail_out"
    fail_engine = TaskEngine(
        PipelineConfig(project_root=str(repo), output_dir=str(fail_out), auto_index=False, semantic_critic="off"),
        model_provider=_FailProvider(),
        repair_turns=0,
    )
    res_fail = fail_engine.run_pipeline(resume=False, workers=1)
    assert res_fail == []
    assert fail_engine.last_failed_entries == ["order_mgr"]
    assert list((fail_out / "drafts").glob("*.json"))
