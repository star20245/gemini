"""Zero-LLM unit tests for v2 M3: deliver (render/store), doctor (pre/golden/post/learn), and cli."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from code2req.cli import execute_run, main as cli_main
from code2req.deliver.render import export_test_cases_csv, feature_filename, render_feature_markdown, render_readme_markdown
from code2req.deliver.schema import (
    GATE_VERSION,
    ApiContract,
    BusinessRule,
    CriticFinding,
    CriticReport,
    FeatureAsset,
    FormField,
    SemanticAuditOutput,
    SubUseCase,
    TestCase,
    TestCaseBatch,
)
from code2req.deliver.store import AssetStore, draft_path_for_key
from code2req.doctor.doctor import (
    format_console_health_line,
    format_post_markdown,
    run_golden_suite,
    run_learn,
    run_post_analyze,
    run_pre_audit,
)
from code2req.runtime.llm import IModelProvider, OpenAICompatibleProvider, TurnResponse
from code2req.substrate.discovery import ClientEntry
from code2req.substrate.workspace import RepoIndex


def _sample_asset(name: str = "用户管理", route: str = "/sys/user") -> FeatureAsset:
    return FeatureAsset(
        feature_name=name,
        menu_path=route,
        api_endpoint="POST /sys/user/save",
        summary="维护系统用户并执行名称校验。",
        permissions=["sys:user:save"],
        sub_use_cases=[
            SubUseCase(
                use_case_name="新增用户",
                scene_type="FORM",
                actors="管理员",
                description="填写用户名并保存",
                form_fields=[FormField(label="用户名", prop="username", required=True, business_rule="最长200字符")],
            )
        ],
        api_contracts=[ApiContract(endpoint="POST /sys/user/save", purpose="保存用户")],
        business_rules=[
            BusinessRule(rule_id="BR_001", code_anchor="UserSvc.java:10-12", description="用户名长度不能超过200", verification_tier="SEMANTIC")
        ],
        test_cases=[
            TestCase(
                case_id="TC_001", type="POSITIVE", title="正常新增", pre_condition="已登录",
                input_and_steps="输入合法用户名并保存", expected_ui="提示成功", expected_db="新增记录", related_rules=["BR_001"],
            )
        ],
        metadata={"critic_passed": True, "critic_gate_version": GATE_VERSION, "grounding_score": 1.0, "semantic_verified_ratio": 1.0},
    )


def test_render_markdown_readme_and_utf8_bom_csv(tmp_path: Path):
    asset = _sample_asset()
    md = render_feature_markdown(asset)
    assert "# 用户管理" in md
    assert "`BR_001`" in md and "`TC_001`" in md and "`sys:user:save`" in md

    readme = render_readme_markdown([asset], project_name="DemoRepo")
    assert "# DemoRepo 需求规格与测试用例总览" in readme
    assert "用户管理" in readme

    csv_p = tmp_path / "matrix.csv"
    export_test_cases_csv([asset], csv_p)
    raw_bytes = csv_p.read_bytes()
    assert raw_bytes.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM for Excel
    assert "正常新增" in raw_bytes.decode("utf-8-sig")


def test_store_isolation_retraction_content_addressed_resume_and_run_log(tmp_path: Path):
    proj = tmp_path / "proj"
    proj.mkdir()
    src = proj / "UserSvc.java"
    src.write_text("class UserSvc { int max = 200; }\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    store = AssetStore(out_dir)
    idx = RepoIndex(proj)

    entry = ClientEntry(entry_id="u1", entry_title="用户管理", route_path="/sys/user", component_path="UserSvc.java")
    asset = _sample_asset()
    cumulative: Dict[str, FeatureAsset] = {}
    hashes = store.compute_evidence_hashes(["UserSvc.java"], idx)

    # 1. Commit passing feature -> features/*.md|.json created
    md_p = store.commit_feature(entry, asset, evidence_hashes=hashes, cumulative=cumulative)
    assert md_p.is_file()
    store.export_bundle(list(cumulative.values()), project_name="proj")
    assert store.all_json_path.is_file() and store.csv_path.is_file() and store.readme_path.is_file()

    # 2. Content-addressed resume hits when unchanged, misses when source changes
    loaded = store.load_passed_assets()
    ok_hit, cached = store.can_resume_entry(entry, loaded, repo_index=idx, mode="full")
    assert ok_hit is True and cached is not None

    src.write_text("class UserSvc { int max = 100; }\n", encoding="utf-8")
    ok_stale, _ = store.can_resume_entry(entry, loaded, repo_index=idx, mode="full")
    assert ok_stale is False

    # 3. Quarantine retracts stale features/*.md and writes tombstone draft
    bad_rep = CriticReport(
        passed=False, issues=["语义矛盾"],
        findings=[CriticFinding(code="SEMANTIC_CONTRADICTION", severity="ISSUE", stage="STAGE1_SRS", message="语义矛盾", blocks_memory=True)],
    )
    dp = store.quarantine_draft(entry, asset, bad_rep, cumulative=cumulative)
    assert dp == draft_path_for_key(out_dir, "/sys/user") and dp.is_file()
    assert not md_p.exists()
    assert "/sys/user" not in cumulative
    # Pending tombstone blocks resume even against older loaded dict
    ok_blocked, _ = store.can_resume_entry(entry, loaded, repo_index=idx, mode="full")
    assert ok_blocked is False

    # 4. Subsequent pass removes tombstone draft
    new_hashes = store.compute_evidence_hashes(["UserSvc.java"], idx)
    store.commit_feature(entry, _sample_asset(), evidence_hashes=new_hashes, cumulative=cumulative)
    assert not dp.exists()

    # 5. run.log overwrites on fresh run and appends with marker on resume
    import logging
    pkg_log = logging.getLogger("code2req")
    with store.open_run_log(resume=False):
        pkg_log.info("first-run-line")
    assert "first-run-line" in store.run_log_path.read_text(encoding="utf-8")
    with store.open_run_log(resume=True):
        pkg_log.info("second-run-line")
    log_txt = store.run_log_path.read_text(encoding="utf-8")
    assert "first-run-line" in log_txt and "--- RESUME RUN ---" in log_txt and "second-run-line" in log_txt

    # 6. 0-LLM export_from_disk refreshes README & CSV
    store.export_bundle(list(cumulative.values()))
    store.readme_path.unlink()
    re_exported = store.export_from_disk(project_name="proj")
    assert len(re_exported) == 1 and store.readme_path.is_file()


def test_doctor_pre_audit_golden_post_analyze_and_learn(tmp_path: Path):
    # 1. Pre-audit + synthetic golden fixture
    groot = tmp_path / "golden"
    fix = groot / "fixture_demo"
    (fix / "src" / "pages").mkdir(parents=True)
    (fix / "src" / "pages" / "Users.tsx").write_text("export default function Users() { fetch('/prod-api/users'); }\n", encoding="utf-8")
    (fix / "fixture_graph.json").write_text(json.dumps({
        "nodes": [{"id": "r1", "kind": "route", "name": "GET /users", "file_path": "UserCtrl.java", "language": "java", "start_line": 1, "end_line": 10}],
        "edges": [],
    }), encoding="utf-8")
    (fix / "code2req.yml").write_text("routing:\n  strip_prefixes: ['/prod-api']\n", encoding="utf-8")
    (fix / "expected_baseline.json").write_text(json.dumps({"min_metrics": {"total_entries": 1, "matched_be_entries": 1, "matched_unique_routes": 1}}), encoding="utf-8")

    ok_g, g_details = run_golden_suite(groot)
    assert ok_g is True and g_details["fixture_demo"]["passed"] is True

    # 2. Post-run analyze: SRS_BODY-only incomplete detection, redact_paths, applied_rule_stats, resume slice, baseline validation
    out_dir = tmp_path / "run_out"
    (out_dir / "drafts").mkdir(parents=True)
    (out_dir / "all_test_cases.json").write_text(json.dumps([
        {
            "feature_name": "正常页", "menu_path": "/ok",
            "business_rules": [{"rule_id": "BR_1", "code_anchor": "A.java:1"}],
            "metadata": {
                "critic_passed": True, "critic_first_pass": True,
                "semantic_verified_ratio": 1.0,
                "semantic_verdicts": [{"rule_id": "BR_1", "verdict": "SUPPORTED", "reason": "ok"}],
                "applied_rules": ["R_1"], "rejected_samples": [],
            },
        },
        {
            "feature_name": "仅正文页", "menu_path": "/body-only",
            "business_rules": [{"rule_id": "BR_1", "code_anchor": "B.java:1"}],
            "metadata": {
                "critic_passed": True, "critic_first_pass": False,
                "semantic_verified_ratio": 0.0,
                "semantic_verdicts": [{"rule_id": "SRS_BODY", "verdict": "SUPPORTED", "reason": "ok"}],
                "applied_rules": ["R_1"],
                "rejected_samples": [{"rule_id": "BR_1", "rule_claim": "c1", "reason": "bad"}],
                "critic_history": [{"turn": 1, "stage": "STAGE1_SRS", "passed": False, "findings": [{"code": "UNOBSERVED_ANCHOR", "severity": "ISSUE", "message": "missing"}]}],
            },
        },
    ], ensure_ascii=False), encoding="utf-8")
    (out_dir / "drafts" / "d1.json").write_text(json.dumps({
        "feature_name": "草稿页", "menu_path": "/draft",
        "business_rules": [{"rule_id": "BR_1", "code_anchor": "C.java:1"}],
        "metadata": {
            "critic_passed": False, "critic_first_pass": False,
            "applied_rules": ["R_1"],
            "rejected_samples": [{"rule_id": "BR_1", "rule_claim": "c2", "reason": "bad"}],
            "critic_history": [{"turn": 1, "stage": "STAGE1_SRS", "passed": False, "findings": [{"code": "UNOBSERVED_ANCHOR", "severity": "ISSUE", "message": "missing"}]}],
        },
    }, ensure_ascii=False), encoding="utf-8")
    (out_dir / "run_summary.json").write_text(json.dumps({
        "mode": "full", "workers": 2, "elapsed_seconds": 30.0,
        "entries": {"total": 3, "skipped_resume": 1, "passed": 2, "failed": 1},
        "usage": {"calls": 10, "total_tokens": 5000, "retries": 0, "length_truncations": 1},
        "llm_stage_breakdown": {"SYNTHESIZE": {"calls": 8, "elapsed_ms": 1000, "prompt_tokens": 3000, "completion_tokens": 1000, "reasoning_tokens": 0, "cached_tokens": 1500}},
    }), encoding="utf-8")
    (out_dir / "run.log").write_text(
        r"12:00:01 [ERROR] [Worker] 失败 C:\Users\alice\secret\Foo.java" + "\n",
        encoding="utf-8",
    )

    rep = run_post_analyze(out_dir, redact_paths=True)
    assert rep["meta"]["resumed_run"] is True and rep["meta"]["skipped_resume"] == 1
    assert rep["semantic_health"]["incomplete_passed_page_count"] == 1
    assert rep["semantic_health"]["anchor_only_unchecked_rules"] == 0
    assert rep["efficiency_and_billing"]["billing_call_gap"] == 2
    assert "<PATH>" in rep["log_analysis"]["top_errors"][0]["sample"]
    assert "alice" not in rep["log_analysis"]["top_errors"][0]["sample"]
    assert rep["quality_signals"]["applied_rule_stats"]["R_1"]["pages"] == 3
    assert rep["quality_signals"]["applied_rule_stats"]["R_1"]["passed_pages"] == 2
    assert "续跑切片(跳过1页)" in format_console_health_line(rep)
    assert "规则集效能统计" in format_post_markdown(rep)

    with pytest.raises(FileNotFoundError):
        run_post_analyze(out_dir, baseline_path=tmp_path / "missing.json")
    bad_base = tmp_path / "bad.json"
    bad_base.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError):
        run_post_analyze(out_dir, baseline_path=bad_base)

    # 3. Read-only A/B/C learner
    learn_md = out_dir / "learn_report.md"
    lrep = run_learn(out_dir, min_pages=2, output_path=learn_md)
    assert learn_md.is_file()
    keys = {c.cluster_key for c in lrep.clusters}
    assert "A_UNOBSERVED_ANCHOR" in keys
    assert "B_SEMANTIC_CONTRADICTION" in keys


def test_cli_four_subcommands_end_to_end_and_exit_codes(tmp_path: Path):
    proj = tmp_path / "mini_repo"
    (proj / "src" / "pages").mkdir(parents=True)
    (proj / "src" / "pages" / "Home.tsx").write_text("export default function Home() { return null; }\n", encoding="utf-8")
    out_dir = proj / "output_cases"

    # 1. scan
    assert cli_main(["scan", "--project", str(proj)]) == 0

    # 2. execute_run with stub provider -> full delivery + zero billing gap
    class _MiniProvider(IModelProvider):
        def __init__(self):
            self.calls = 0

        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                      reasoning_effort=None, *, response_schema=None):
            self.calls += 1
            OpenAICompatibleProvider._emit_llm_timing(
                2, {"prompt_tokens": 10, "completion_tokens": 5},
                has_tools=bool(tools), has_schema=bool(response_schema), truncated=False,
            )
            if response_schema is SemanticAuditOutput:
                p = {"verdicts": [{"rule_id": "BR_1", "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "Home"}]}
                return TurnResponse(content=json.dumps(p), parsed_dict=p)
            if response_schema is TestCaseBatch:
                p = {"test_cases": [{
                    "case_id": "TC_1", "type": "POSITIVE", "title": "打开首页", "pre_condition": "无",
                    "input_and_steps": "访问 /Home", "expected_ui": "渲染首页", "expected_db": "无", "related_rules": ["BR_1"],
                }]}
                return TurnResponse(content=json.dumps(p), parsed_dict=p)
            p = {
                "feature_name": "首页", "menu_path": "/Home", "api_endpoint": "无",
                "business_rules": [{
                    "rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI",
                    "code_anchor": "src/pages/Home.tsx:1", "description": "渲染 Home 组件",
                }],
            }
            return TurnResponse(content=json.dumps(p), parsed_dict=p, raw_assistant_msg={"role": "assistant", "content": json.dumps(p)})

        def get_usage_stats(self) -> Dict[str, int]:
            return {"calls": self.calls, "prompt_tokens": self.calls * 10, "completion_tokens": self.calls * 5, "total_tokens": self.calls * 15}

    prov = _MiniProvider()
    outcomes, summary = execute_run(str(proj), prov, output_dir=out_dir, workers=1, mode="full")
    assert len(outcomes) == 1 and outcomes[0].passed is True
    assert sum(v["calls"] for v in summary["llm_stage_breakdown"].values()) == summary["usage"]["calls"]
    assert (out_dir / "README.md").is_file() and (out_dir / "run.log").is_file()

    # Second run with --resume skips the unchanged page with 0 LLM calls
    calls_before = prov.calls
    outcomes2, summary2 = execute_run(str(proj), prov, output_dir=out_dir, workers=1, mode="full", resume=True)
    assert outcomes2 == [] and summary2["entries"]["skipped_resume"] == 1
    assert prov.calls == calls_before

    # 3. export
    assert cli_main(["export", "--project", str(proj), "--output", str(out_dir)]) == 0

    # 4. doctor --post & --baseline exit code 2 on missing file
    assert cli_main(["doctor", "--post", str(out_dir)]) == 0
    assert cli_main(["doctor", "--post", str(out_dir), "--baseline", str(tmp_path / "no_such.json")]) == 2
    assert cli_main(["doctor", "--learn", str(out_dir), "--min-pages", "1"]) == 0
