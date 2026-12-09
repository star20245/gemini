"""Tests for post-run health, semantic completeness, log clustering, and CLI `analyze`."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from case_builder.audit.post_run_analyzer import (
    analyze_run_output,
    compare_post_run_reports,
    format_console_health_line,
    format_post_run_markdown,
)
from case_builder.cli import main as cli_main
from case_builder.client.base import ClientEntry
from case_builder.model.entities import CRITIC_GATE_VERSION, BusinessRuleEntity, FeatureAsset
from case_builder.orchestrator import PipelineOrchestrator


def _build_sample_output_dir(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    drafts = out_dir / "drafts"
    drafts.mkdir()

    passed_assets = [
        {
            "feature_name": "知识文件库",
            "menu_path": "/kb/libFile",
            "business_rules": [
                {"rule_id": "BR_008", "code_anchor": "Svc.java:10-20", "verification_tier": "SEMANTIC"},
                {"rule_id": "BR_019", "code_anchor": "Check.java", "verification_tier": "ANCHOR"},
                {"rule_id": "BR_020", "code_anchor": "【契约推演】", "verification_tier": "INFERRED"},
            ],
            "agent_metadata": {
                "critic_passed": True,
                "critic_first_pass": True,
                "steps_taken": 2,
                "semantic_verified_ratio": 1.0,
                "semantic_verdicts": [
                    {
                        "rule_id": "BR_008",
                        "verdict": "SUPPORTED",
                        "reason": "catch 时返回 fail，未返回部分数据；异常语义与描述一致。",
                    }
                ],
                "critic_history": [{"turn": 1, "stage": "STAGE1_SRS", "passed": True, "findings": []}],
                "rule_lint": {"by_code": {"RULE_LINT_GLOBAL_CLAIM": {"count": 2}}},
                "applied_rules": [],
            },
        },
        {
            "feature_name": "日志审计",
            "menu_path": "/kb/logAudit",
            "business_rules": [
                {"rule_id": "BR_001", "code_anchor": "Log.java:1-5", "verification_tier": "SEMANTIC"},
                {"rule_id": "BR_002", "code_anchor": "Log.java:6-10", "verification_tier": "ANCHOR"},
            ],
            "agent_metadata": {
                "critic_passed": True,
                "critic_first_pass": False,
                "steps_taken": 4,
                "stage2_invalidated": True,
                "semantic_verified_ratio": 0.5,
                "semantic_verdicts": [
                    {"rule_id": "BR_001", "verdict": "SUPPORTED", "reason": "一致"},
                    {"rule_id": "BR_002", "verdict": "UNVERIFIABLE", "reason": "盲审器未返回该规则的判定结果", "omitted": True},
                ],
                "critic_history": [
                    {"turn": 1, "stage": "STAGE1_SRS", "passed": False, "findings": []},
                    {
                        "turn": 2,
                        "stage": "STAGE1_SRS",
                        "passed": True,
                        "findings": [
                            {"code": "SEMANTIC_OMITTED", "severity": "WARNING", "stage": "STAGE1_SRS", "message": "漏判 BR_002"}
                        ],
                    },
                ],
                "rejected_samples": [{"rule_id": "BR_001", "reason": "首轮冲突"}],
                "applied_rules": ["proj_rule_1"],
            },
        },
    ]
    (out_dir / "all_test_cases.json").write_text(json.dumps(passed_assets, ensure_ascii=False), encoding="utf-8")

    (drafts / "draft1.json").write_text(
        json.dumps(
            {
                "feature_name": "表单流程",
                "menu_path": "/flow/launch",
                "agent_metadata": {
                    "critic_passed": False,
                    "rejected_samples": [{"rule_id": "BR_011", "reason": "边界写反"}],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    (out_dir / "run_summary.json").write_text(
        json.dumps(
            {
                "project_root": "C:\\Users\\tester\\secret-proj",
                "mode": "full",
                "workers": 4,
                "elapsed_seconds": 120.5,
                "entries": {"total": 3, "skipped_resume": 0, "succeeded": 2, "failed": 1},
                "usage": {
                    "calls": 12,
                    "prompt_tokens": 10000,
                    "completion_tokens": 2000,
                    "total_tokens": 12000,
                    "retries": 1,
                    "length_truncations": 1,
                    "json_repairs": 0,
                },
                "quality": {"critic_evaluated": 3, "critic_rejected": 1, "critic_first_pass": 1, "avg_steps": 3.0},
                "llm_stage_breakdown": {
                    "SYNTHESIZE": {"calls": 4, "elapsed_ms": 20000, "prompt_tokens": 6000, "completion_tokens": 1200, "reasoning_tokens": 200, "cached_tokens": 3000},
                    "SEMANTIC": {"calls": 6, "elapsed_ms": 15000, "prompt_tokens": 4000, "completion_tokens": 800, "reasoning_tokens": 400, "cached_tokens": 400},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    (out_dir / "run.log").write_text(
        "\n".join([
            "16:00:01 [INFO] [MainThread] 开始运行",
            "16:00:05 [WARNING] [日志审计] [ModelProvider] 模型响应因达到 max_tokens=8192 被截断。",
            "16:00:06 [WARNING] [知识文件库] [ModelProvider] 模型响应因达到 max_tokens=16384 被截断。",
            "16:00:10 [ERROR] [表单流程] ✗ [表单流程] 处理失败: 规则 BR_011 与源码语义矛盾",
        ]) + "\n",
        encoding="utf-8",
    )


def test_analyze_run_output_detects_all_blind_spots_and_avoids_br008_fp(tmp_path: Path):
    out_dir = tmp_path / "output_cases"
    _build_sample_output_dir(out_dir)

    rep = analyze_run_output(out_dir, redact_paths=True)
    assert rep["meta"]["output_dir"] == "<redacted>"
    assert rep["meta"]["project_root"] == "<redacted>"

    sem = rep["semantic_health"]
    assert sem["checked_rules"] == 3
    assert sem["supported_rules"] == 2
    assert sem["omitted_rules"] == 1
    assert sem["degraded_rules"] == 0
    assert sem["anchor_only_unchecked_rules"] == 1
    assert sem["inferred_rules"] == 1
    # Only 日志审计 is incomplete; 知识文件库 BR_008 ("未返回部分数据") must NOT trigger false positive
    assert sem["incomplete_passed_page_count"] == 1
    assert [p["page"] for p in sem["incomplete_passed_pages"]] == ["日志审计"]

    eff = rep["efficiency_and_billing"]
    assert eff["stage_calls_sum"] == 10
    assert eff["billing_call_gap"] == 2
    assert eff["prompt_cache_hit_rate"] == pytest.approx(0.34, abs=1e-4)

    log_st = rep["log_analysis"]
    assert log_st["present"] is True
    assert log_st["warning_count"] == 2
    assert log_st["error_count"] == 1
    # Two truncation warnings with different numbers cluster into 1 normalized template with count=2
    assert log_st["top_warnings"][0]["count"] == 2

    alert_codes = {a["code"] for a in rep["alerts"]}
    assert {
        "DELIVERY_REJECTED_OR_FAILED",
        "SEMANTIC_INCOMPLETE_PASSED",
        "BILLING_STAGE_GAP",
        "TRUNCATION_OR_RETRY_DETECTED",
        "LOG_ERRORS_DETECTED",
        "ANCHOR_ONLY_UNCHECKED_RULES",
        "STAGE2_INVALIDATIONS",
    }.issubset(alert_codes)

    md = format_post_run_markdown(rep)
    assert "盲审不完整的已通过页面" in md
    assert "日志审计" in md
    assert "知识文件库" not in md.split("## 三、")[1].split("## 四、")[0]


def test_analyze_legacy_prefix_compat_and_baseline_comparison(tmp_path: Path):
    out_dir = tmp_path / "legacy_out"
    out_dir.mkdir()
    # Historical pre-boolean-flag verdicts
    (out_dir / "all_test_cases.json").write_text(
        json.dumps([
            {
                "feature_name": "旧版页",
                "menu_path": "/legacy",
                "business_rules": [
                    {"rule_id": "BR_1", "code_anchor": "A.java:1"},
                    {"rule_id": "BR_2", "code_anchor": "A.java:2"},
                ],
                "agent_metadata": {
                    "critic_passed": True,
                    "semantic_verified_ratio": 0.0,
                    "semantic_verdicts": [
                        {"rule_id": "BR_1", "verdict": "UNVERIFIABLE", "reason": "局部降级: 单条复验截断或异常"},
                        {"rule_id": "BR_2", "verdict": "UNVERIFIABLE", "reason": "盲审器未返回该规则的判定结果"},
                    ],
                },
            }
        ], ensure_ascii=False),
        encoding="utf-8",
    )
    rep = analyze_run_output(out_dir)
    assert rep["semantic_health"]["degraded_rules"] == 1
    assert rep["semantic_health"]["omitted_rules"] == 1
    assert rep["semantic_health"]["incomplete_passed_page_count"] == 1

    # Compare against legacy run_summary.json baseline
    legacy_baseline = {
        "elapsed_seconds": 100.0,
        "entries": {"total": 1, "skipped_resume": 0, "succeeded": 1, "failed": 0},
        "usage": {"calls": 10, "total_tokens": 5000, "length_truncations": 0, "retries": 0},
        "quality": {
            "critic_evaluated": 1,
            "critic_first_pass": 1,
            "semantic_verified_ratio": 0.95,
            "semantic_incomplete_pages": 0,
        },
    }
    diff = compare_post_run_reports(legacy_baseline, rep)
    assert diff["passed"] is False
    assert any("rule_verified_ratio" in r for r in diff["regressions"])
    assert any("盲审不完整通过页" in r for r in diff["regressions"])


def test_cli_analyze_writes_reports_and_enforces_regression_gate(tmp_path: Path):
    out_dir = tmp_path / "run_out"
    _build_sample_output_dir(out_dir)
    json_out = tmp_path / "report.json"
    md_out = tmp_path / "report.md"

    # With clean baseline, regression gate must exit(1)
    baseline_p = tmp_path / "baseline.json"
    baseline_p.write_text(
        json.dumps({
            "delivery": {"pass_rate": 1.0, "critic_first_pass_rate": 1.0},
            "semantic_health": {"rule_verified_ratio": 0.98, "incomplete_passed_page_count": 0},
            "efficiency_and_billing": {"usage": {"length_truncations": 0, "retries": 0, "calls": 10, "total_tokens": 10000}},
            "meta": {"elapsed_seconds": 100.0},
        }),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit) as exc:
        cli_main([
            "analyze",
            "--output-dir", str(out_dir),
            "--baseline", str(baseline_p),
            "--output", str(md_out),
            "--json-out", str(json_out),
            "--redact-paths",
            "--fail-on-regression",
        ])
    assert exc.value.code == 1
    assert md_out.is_file()
    assert json_out.is_file()
    loaded = json.loads(json_out.read_text(encoding="utf-8"))
    assert loaded["comparison"]["passed"] is False
    assert loaded["meta"]["output_dir"] == "<redacted>"

    with pytest.raises(SystemExit) as missing_exc:
        cli_main([
            "analyze",
            "--output-dir", str(out_dir),
            "--baseline", str(tmp_path / "not_exists.json"),
        ])
    assert missing_exc.value.code == 2


def test_orchestrator_writes_run_log_and_semantic_summary_fields(tmp_path: Path):
    out_dir = tmp_path / "out"
    orch = PipelineOrchestrator(
        project_root=str(tmp_path),
        client_dir=str(tmp_path),
        output_dir=str(out_dir),
        auto_index=False,
        use_memory=False,
        verify_sql_dicts=False,
    )
    entry = ClientEntry(entry_id="e1", entry_title="演示页", route_path="/demo", component_path="demo.vue")
    asset = FeatureAsset(
        feature_name="演示页",
        menu_path="/demo",
        api_endpoint="GET /demo",
        business_rules=[
            BusinessRuleEntity(
                rule_id="BR_001", rule_type="VALIDATION", tier="BACKEND_SERVICE",
                description="校验", code_anchor="Demo.java:1",
            )
        ],
        test_cases=[{"case_id": "TC_1", "type": "POSITIVE", "title": "t", "pre_condition": "p",
                     "input_and_steps": "s", "expected_ui": "u", "expected_db": "d"}],
        agent_metadata={
            "critic_passed": True,
            "critic_gate_version": CRITIC_GATE_VERSION,
            "critic_first_pass": True,
            "semantic_verified_ratio": 1.0,
            "semantic_verdicts": [{"rule_id": "BR_001", "verdict": "SUPPORTED", "reason": "ok"}],
        },
    )
    with patch.object(orch, "scan_entries", return_value=[entry]), \
            patch.object(orch, "build_feature", return_value=asset):
        orch.run_pipeline(workers=1)

    assert (out_dir / "run.log").is_file()
    summary = json.loads((out_dir / "run_summary.json").read_text(encoding="utf-8"))
    q = summary["quality"]
    assert q["semantic_checked_rules"] == 1
    assert q["semantic_supported_rules"] == 1
    assert q["semantic_verified_ratio"] == 1.0
    assert q["semantic_incomplete_pages"] == 0


def test_analyze_missing_or_invalid_baseline_raises(tmp_path: Path):
    out_dir = tmp_path / "run_out"
    _build_sample_output_dir(out_dir)

    with pytest.raises(FileNotFoundError):
        analyze_run_output(out_dir, baseline_path=tmp_path / "does_not_exist.json")

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ValueError):
        analyze_run_output(out_dir, baseline_path=bad_json)

    list_json = tmp_path / "list.json"
    list_json.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError):
        analyze_run_output(out_dir, baseline_path=list_json)


def test_analyze_redact_paths_scrubs_log_samples(tmp_path: Path):
    out_dir = tmp_path / "redact_out"
    out_dir.mkdir()
    (out_dir / "all_test_cases.json").write_text("[]", encoding="utf-8")
    (out_dir / "run.log").write_text(
        "\n".join([
            r"16:00:05 [WARNING] [Worker] 读取失败 C:\Users\alice\secret\Foo.java",
            "16:00:06 [ERROR] [Worker] 解析异常 /home/alice/secret/bar.py",
        ]) + "\n",
        encoding="utf-8",
    )

    redacted = analyze_run_output(out_dir, redact_paths=True)["log_analysis"]
    warn_sample = redacted["top_warnings"][0]["sample"]
    err_sample = redacted["top_errors"][0]["sample"]
    assert "<PATH>" in warn_sample and "alice" not in warn_sample and "Foo.java" not in warn_sample
    assert "<PATH>" in err_sample and "alice" not in err_sample and "bar.py" not in err_sample

    raw = analyze_run_output(out_dir, redact_paths=False)["log_analysis"]
    assert "Foo.java" in raw["top_warnings"][0]["sample"]
    assert "bar.py" in raw["top_errors"][0]["sample"]


def test_analyze_srs_body_only_verdict_marks_page_incomplete(tmp_path: Path):
    out_dir = tmp_path / "srs_only_out"
    out_dir.mkdir()
    (out_dir / "all_test_cases.json").write_text(
        json.dumps([
            {
                "feature_name": "仅正文盲审页",
                "menu_path": "/srs-only",
                "business_rules": [
                    {"rule_id": "BR_001", "code_anchor": "Svc.java:10"},
                    {"rule_id": "BR_002", "code_anchor": "Svc.java:20"},
                ],
                "agent_metadata": {
                    "critic_passed": True,
                    "semantic_verified_ratio": 0.0,
                    "semantic_verdicts": [
                        {"rule_id": "SRS_BODY", "verdict": "SUPPORTED", "reason": "正文通过"},
                    ],
                },
            }
        ], ensure_ascii=False),
        encoding="utf-8",
    )
    sem = analyze_run_output(out_dir)["semantic_health"]
    assert sem["incomplete_passed_page_count"] == 1
    assert sem["incomplete_passed_pages"][0]["page"] == "仅正文盲审页"
    assert sem["anchor_only_unchecked_rules"] == 0


def test_analyze_marks_resumed_run_slice_metadata_and_markdown(tmp_path: Path):
    out_dir = tmp_path / "resume_out"
    out_dir.mkdir()
    (out_dir / "all_test_cases.json").write_text("[]", encoding="utf-8")
    (out_dir / "run_summary.json").write_text(
        json.dumps({
            "mode": "full",
            "workers": 4,
            "elapsed_seconds": 88.3,
            "entries": {"total": 62, "skipped_resume": 60, "succeeded": 2, "failed": 0},
            "usage": {"calls": 22, "total_tokens": 400000, "retries": 0, "length_truncations": 0},
            "quality": {"critic_evaluated": 2, "critic_first_pass": 1, "avg_steps": 4.5},
        }),
        encoding="utf-8",
    )
    rep = analyze_run_output(out_dir)
    assert rep["meta"]["resumed_run"] is True
    assert rep["meta"]["skipped_resume"] == 60
    assert "续跑切片(跳过60页)" in format_console_health_line(rep)
    assert "本次续跑切片" in format_post_run_markdown(rep)


def test_analyze_aggregates_applied_rule_stats_and_renders_when_present(tmp_path: Path):
    no_rules_dir = tmp_path / "no_rules_out"
    no_rules_dir.mkdir()
    (no_rules_dir / "all_test_cases.json").write_text(
        json.dumps([{"feature_name": "无规则页", "menu_path": "/nr", "agent_metadata": {"critic_passed": True}}]),
        encoding="utf-8",
    )
    rep_no_rules = analyze_run_output(no_rules_dir)
    assert rep_no_rules["quality_signals"]["applied_rule_stats"] == {}
    assert "规则集效能统计" not in format_post_run_markdown(rep_no_rules)

    with_rules_dir = tmp_path / "with_rules_out"
    (with_rules_dir / "drafts").mkdir(parents=True)
    (with_rules_dir / "all_test_cases.json").write_text(
        json.dumps([
            {
                "feature_name": "通过页1",
                "menu_path": "/p1",
                "agent_metadata": {
                    "critic_passed": True,
                    "critic_first_pass": True,
                    "applied_rules": ["R_A", "R_B"],
                    "rejected_samples": [],
                },
            },
            {
                "feature_name": "通过页2",
                "menu_path": "/p2",
                "agent_metadata": {
                    "critic_passed": True,
                    "critic_first_pass": False,
                    "applied_rules": ["R_A"],
                    "rejected_samples": [{"rule_id": "BR_1", "reason": "bad"}],
                },
            },
        ], ensure_ascii=False),
        encoding="utf-8",
    )
    (with_rules_dir / "drafts" / "d1.json").write_text(
        json.dumps({
            "feature_name": "草稿页1",
            "menu_path": "/d1",
            "agent_metadata": {
                "critic_passed": False,
                "critic_first_pass": False,
                "applied_rules": ["R_A"],
                "rejected_samples": [{"rule_id": "BR_2", "reason": "bad"}, {"rule_id": "BR_3", "reason": "bad"}],
            },
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    rep = analyze_run_output(with_rules_dir)
    stats = rep["quality_signals"]["applied_rule_stats"]
    assert stats["R_A"]["pages"] == 3
    assert stats["R_A"]["passed_pages"] == 2
    assert stats["R_A"]["first_pass_pages"] == 1
    assert stats["R_A"]["draft_pages"] == 1
    assert stats["R_A"]["contradicted_samples"] == 3
    assert stats["R_A"]["pass_rate"] == round(2 / 3, 4)
    assert stats["R_A"]["first_pass_rate"] == round(1 / 3, 4)
    assert stats["R_B"]["pass_rate"] == 1.0
    md = format_post_run_markdown(rep)
    assert "规则集效能统计" in md
    assert "`R_A`" in md
