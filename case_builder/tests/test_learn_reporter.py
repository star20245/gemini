from __future__ import annotations

import json
from pathlib import Path

from case_builder.profile import analyze_learning_report


def test_learn_reporter_clustering_abc_and_readonly(tmp_path: Path):
    out_dir = tmp_path / "output_cases"
    drafts_dir = out_dir / "drafts"
    drafts_dir.mkdir(parents=True)
    cfg_dir = tmp_path / ".casebuilder"
    cfg_dir.mkdir()
    rules_yml = cfg_dir / "rules.yml"
    rules_yml.write_text("# original\n", encoding="utf-8")

    # 3 pages with Bucket B (@OperateLog) via rejected_samples (2 first-fail->fixed, 1 final draft)
    # 3 pages with Bucket A (UNVERIFIABLE slice truncation)
    # 2 pages with Bucket C (< 3 pages, should be filtered out)
    features = [
        {
            "feature_name": "Page1",
            "business_rules": [{"rule_id": "BR_001", "description": "删除需高风险确认"}],
            "agent_metadata": {
                "critic_passed": True,
                "critic_history": [{"turn": 1, "passed": False, "issues": ["语义矛盾"], "finding_codes": ["SEMANTIC_CONTRADICTION"]}],
                "rejected_samples": [
                    {
                        "rule_id": "BR_001",
                        "rule_claim": "删除需高风险确认",
                        "source_excerpt": "@OperateLog(riskLevel = RiskLevel.LOW)",
                        "reason": "@OperateLog 标注为 LOW，与高风险矛盾",
                    }
                ],
                "semantic_verdicts": [
                    {"rule_id": "BR_001", "verdict": "UNVERIFIABLE", "reason": "切片截断未包含被调方法", "evidence_quote": ""},
                ],
            },
        },
        {
            "feature_name": "Page2",
            "business_rules": [{"rule_id": "BR_002", "description": "批量删除提示"}],
            "agent_metadata": {
                "critic_passed": True,
                "critic_history": [{"turn": 1, "passed": False, "issues": ["语义矛盾"], "finding_codes": ["SEMANTIC_CONTRADICTION"]}],
                "rejected_samples": [
                    {
                        "rule_id": "BR_002",
                        "rule_claim": "批量删除提示",
                        "source_excerpt": "@Log(title = 'delete')",
                        "reason": "@Log 注解为审计低风险",
                    }
                ],
                "semantic_verdicts": [
                    {"rule_id": "BR_002", "verdict": "UNVERIFIABLE", "reason": "切片未包含被调校验方法", "evidence_quote": ""},
                ],
            },
        },
        {
            "feature_name": "Page3",
            "business_rules": [],
            "agent_metadata": {
                "critic_passed": True,
                "critic_history": [{"turn": 1, "passed": False, "issues": ["缺失锚点"], "finding_codes": ["MISSING_CODE_ANCHOR"]}],
                "semantic_verdicts": [
                    {"rule_id": "BR_003", "verdict": "UNVERIFIABLE", "reason": "切片截断缺少方法体", "evidence_quote": ""},
                ],
            },
        },
        {
            "feature_name": "Page4",
            "business_rules": [],
            "agent_metadata": {
                "critic_passed": True,
                "critic_history": [{"turn": 1, "passed": False, "issues": ["缺失锚点"], "finding_codes": ["MISSING_CODE_ANCHOR"]}],
                "semantic_verdicts": [],
            },
        },
    ]
    assets_path = out_dir / "all_test_cases.json"
    assets_path.write_text(json.dumps(features, ensure_ascii=False), encoding="utf-8")

    # Draft page (3rd page for Bucket B)
    (drafts_dir / "draft5.json").write_text(
        json.dumps(
            {
                "feature_name": "DraftPage5",
                "agent_metadata": {
                    "critic_passed": False,
                    "critic_history": [{"turn": 2, "passed": False, "issues": ["语义矛盾"], "finding_codes": ["SEMANTIC_CONTRADICTION"]}],
                    "rejected_samples": [
                        {
                            "rule_id": "BR_005",
                            "rule_claim": "清理数据",
                            "source_excerpt": "@OperateLog",
                            "reason": "@OperateLog 与风险描述冲突",
                        }
                    ],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    report_path = out_dir / "learn_report.md"
    rep = analyze_learning_report(assets_path, min_pages=3, output_path=report_path)

    assert rep.total_pages == 5
    assert rep.draft_pages == 1
    keys = {c.cluster_key: c for c in rep.clusters}
    # Bucket A (>=3 pages) and Bucket B (>=3 pages) included; Bucket C (2 pages) excluded
    assert "A_TRUNCATED_CALLEE_SLICE" in keys
    assert "B_JUDGE_AUDIT_ANNOTATION" in keys
    assert "C_MISSING_CODE_ANCHOR" not in keys

    b_cluster = keys["B_JUDGE_AUDIT_ANNOTATION"]
    assert len(b_cluster.first_fail_then_fixed_pages) == 2
    assert b_cluster.final_fail_pages == ["DraftPage5"]
    assert len(b_cluster.samples) == 3
    assert "role: judge" in b_cluster.yaml_draft
    assert report_path.is_file()
    # Read-only guarantee: config files untouched
    assert rules_yml.read_text(encoding="utf-8") == "# original\n"
    assert not (tmp_path / ".casebuilder.yml").exists()
