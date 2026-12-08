from __future__ import annotations

import json
from pathlib import Path

import pytest

from case_builder.cli import build_parser
from case_builder.profile import analyze_learning_report
from case_builder.rules import load_rules


def test_learn_reporter_clustering_abc_and_readonly(tmp_path: Path):
    out_dir = tmp_path / "output_cases"
    drafts_dir = out_dir / "drafts"
    drafts_dir.mkdir(parents=True)
    cfg_dir = tmp_path / ".casebuilder"
    cfg_dir.mkdir()
    rules_yml = cfg_dir / "rules.yml"
    rules_yml.write_text("# original\n", encoding="utf-8")

    # 3 pages with Bucket B (SEMANTIC_CONTRADICTION via rejected_samples: 2 first-fail->fixed, 1 final draft)
    # 3 pages with Bucket A (SEMANTIC_UNVERIFIABLE) and 3 pages with Bucket A (ANCHOR_LINE_UNOBSERVED via findings)
    # 2 pages with Bucket C (PSEUDO_UI_INPUT < 3 pages, should be filtered out)
    features = [
        {
            "feature_name": "Page1",
            "business_rules": [{"rule_id": "BR_001", "description": "删除需二次确认", "code_anchor": "src/service.go:10-20"}],
            "agent_metadata": {
                "critic_passed": True,
                "critic_history": [
                    {
                        "turn": 1,
                        "passed": False,
                        "issues": ["语义矛盾", "行区间未观察"],
                        "warnings": ["告警占位"],
                        "findings": [
                            {"code": "RULE_LINT_GLOBAL_CLAIM", "severity": "WARNING", "stage": "STAGE1_SRS", "message": "warning before issue"},
                            {"code": "SEMANTIC_CONTRADICTION", "severity": "ISSUE", "stage": "STAGE1_SRS", "message": "语义矛盾"},
                            {"code": "ANCHOR_LINE_UNOBSERVED", "severity": "ISSUE", "stage": "STAGE1_SRS", "message": "L50-L80 未观察"},
                        ],
                    }
                ],
                "rejected_samples": [
                    {
                        "rule_id": "BR_001",
                        "rule_claim": "删除需二次确认",
                        "source_excerpt": "func DeleteItem() {}",
                        "reason": "未观察到确认逻辑与规则冲突",
                    }
                ],
                "semantic_verdicts": [
                    {"rule_id": "BR_001", "verdict": "UNVERIFIABLE", "reason": "切片截断未包含被调方法", "evidence_quote": ""},
                ],
            },
        },
        {
            "feature_name": "Page2",
            "business_rules": [{"rule_id": "BR_002", "description": "批量删除提示", "code_anchor": "src/handler.go:30-45"}],
            "agent_metadata": {
                "critic_passed": True,
                "critic_history": [
                    {
                        "turn": 1,
                        "passed": False,
                        "issues": ["语义矛盾", "行区间未观察"],
                        "findings": [
                            {"code": "SEMANTIC_CONTRADICTION", "severity": "ISSUE", "stage": "STAGE1_SRS", "message": "语义矛盾"},
                            {"code": "ANCHOR_LINE_UNOBSERVED", "severity": "ISSUE", "stage": "STAGE1_SRS", "message": "L90-L120 未观察"},
                        ],
                    }
                ],
                "rejected_samples": [
                    {
                        "rule_id": "BR_002",
                        "rule_claim": "批量删除提示",
                        "source_excerpt": "func BatchDelete() {}",
                        "reason": "语义存在分歧",
                    }
                ],
                "semantic_verdicts": [
                    {"rule_id": "BR_002", "verdict": "UNVERIFIABLE", "reason": "缺少辅助函数定义", "evidence_quote": ""},
                ],
            },
        },
        {
            "feature_name": "Page3",
            "business_rules": [{"rule_id": "BR_003", "description": "导出限流", "code_anchor": "src/export.go:1-10"}],
            "agent_metadata": {
                "critic_passed": True,
                "critic_history": [
                    {
                        "turn": 1,
                        "passed": False,
                        "issues": ["伪输入", "行区间未观察"],
                        "findings": [
                            {"code": "PSEUDO_UI_INPUT", "severity": "ISSUE", "stage": "STAGE2_CASES", "message": "将内部状态当作用户输入"},
                            {"code": "ANCHOR_LINE_UNOBSERVED", "severity": "ISSUE", "stage": "STAGE1_SRS", "message": "L1-L20 未观察"},
                        ],
                    }
                ],
                "semantic_verdicts": [
                    {"rule_id": "BR_003", "verdict": "UNVERIFIABLE", "reason": "未包含限流配置", "evidence_quote": ""},
                ],
            },
        },
        {
            "feature_name": "Page4",
            "business_rules": [],
            "agent_metadata": {
                "critic_passed": True,
                "critic_history": [
                    {
                        "turn": 1,
                        "passed": False,
                        "issues": ["伪输入"],
                        "findings": [
                            {"code": "PSEUDO_UI_INPUT", "severity": "ISSUE", "stage": "STAGE2_CASES", "message": "将 loading 状态当作用户输入"},
                        ],
                    }
                ],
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
                    "observed_files": ["src/cleanup.go"],
                    "critic_history": [
                        {
                            "turn": 2,
                            "passed": False,
                            "issues": ["语义矛盾"],
                            "findings": [
                                {"code": "SEMANTIC_CONTRADICTION", "severity": "ISSUE", "stage": "STAGE1_SRS", "message": "语义矛盾"},
                            ],
                        }
                    ],
                    "rejected_samples": [
                        {
                            "rule_id": "BR_005",
                            "rule_claim": "清理数据",
                            "source_excerpt": "func Cleanup() {}",
                            "reason": "与风险描述冲突",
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
    assert "A_SEMANTIC_UNVERIFIABLE" in keys
    assert "A_ANCHOR_LINE_UNOBSERVED" in keys
    assert "B_SEMANTIC_CONTRADICTION" in keys
    assert "C_PSEUDO_UI_INPUT" not in keys
    assert "C_RULE_LINT_GLOBAL_CLAIM" not in keys

    b_cluster = keys["B_SEMANTIC_CONTRADICTION"]
    assert len(b_cluster.first_fail_then_fixed_pages) == 2
    assert b_cluster.final_fail_pages == ["DraftPage5"]
    assert len(b_cluster.samples) == 3
    assert "role: judge" in b_cluster.yaml_draft
    assert '".go"' in b_cluster.yaml_draft
    assert ".java" not in b_cluster.yaml_draft
    assert report_path.is_file()
    # Read-only guarantee: config files untouched
    assert rules_yml.read_text(encoding="utf-8") == "# original\n"
    assert not (tmp_path / ".casebuilder.yml").exists()


def test_learn_reporter_cross_stack_unique_ids_and_loadable_yaml(tmp_path: Path):
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    assets = out_dir / "all_test_cases.json"
    assets.write_text(
        json.dumps(
            [
                {
                    "feature_name": "ApiKeysPage",
                    "business_rules": [
                        {"rule_id": "BR_001", "description": "规则1", "code_anchor": "src-tauri/src/commands/api_key.rs:10-20"},
                        {"rule_id": "BR_002", "description": "规则2", "code_anchor": "src/pages/ApiKeysPage.tsx:5-15"},
                    ],
                    "agent_metadata": {
                        "critic_passed": True,
                        "rule_lint": {
                            "by_code": {
                                "RULE_LINT_COMPOUND_SINGLE_ANCHOR": {"count": 2, "rule_ids": ["BR_001"]},
                                "RULE_LINT_GLOBAL_CLAIM": {"count": 1, "rule_ids": ["BR_002"]},
                            }
                        },
                    },
                },
                {
                    "feature_name": "AppConfigPage",
                    "business_rules": [
                        {"rule_id": "BR_003", "description": "规则3", "code_anchor": "src-tauri/src/commands/app_config.rs:1-30"},
                        {"rule_id": "BR_004", "description": "规则4", "code_anchor": "src/pages/AppConfigPage.tsx:10-25"},
                    ],
                    "agent_metadata": {
                        "critic_passed": True,
                        "rule_lint": {
                            "by_code": {
                                "RULE_LINT_COMPOUND_SINGLE_ANCHOR": {"count": 3, "rule_ids": ["BR_003"]},
                                "RULE_LINT_GLOBAL_CLAIM": {"count": 1, "rule_ids": ["BR_004"]},
                            }
                        },
                    },
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    rep = analyze_learning_report(assets, min_pages=2)
    c_clusters = [c for c in rep.clusters if c.bucket == "C"]
    assert len(c_clusters) == 2

    combined_yaml = "\n\n".join(c.yaml_draft for c in c_clusters)
    assert ".java" not in combined_yaml
    assert ".vue" not in combined_yaml
    assert '".rs"' in combined_yaml
    assert '".tsx"' in combined_yaml

    # Pasting both drafts into .casebuilder/rules.yml must yield 2 distinct rules without id collision
    proj_dir = tmp_path / "proj"
    (proj_dir / ".casebuilder").mkdir(parents=True)
    (proj_dir / ".casebuilder" / "rules.yml").write_text(combined_yaml, encoding="utf-8")
    loaded = load_rules(str(proj_dir), include_user_rules=False, builtin_rules_dir=tmp_path / "empty_builtin")
    assert {r.id for r in loaded} == {
        "writer_rule_lint_compound_single_anchor",
        "writer_rule_lint_global_claim",
    }


def test_learn_menu_path_fallback_and_cli_no_dead_flag(tmp_path: Path):
    # 缺少 feature_name 时应回退到 menu_path（而非已废弃的 entry_path）
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    assets = out_dir / "all_test_cases.json"
    assets.write_text(
        json.dumps(
            [
                {
                    "menu_path": "系统管理/用户管理",
                    "entry_path": "DEAD_ENTRY_PATH",
                    "business_rules": [
                        {"rule_id": "BR_001", "description": "删除需确认", "code_anchor": "src/user.go:10-20"}
                    ],
                    "agent_metadata": {
                        "critic_passed": True,
                        "critic_history": [
                            {
                                "turn": 1,
                                "passed": False,
                                "findings": [
                                    {"code": "PSEUDO_UI_INPUT", "severity": "ISSUE", "stage": "STAGE2_CASES", "message": "伪输入"},
                                ],
                            }
                        ],
                    },
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    rep = analyze_learning_report(assets, min_pages=1)
    pages = {p for c in rep.clusters for p in c.pages}
    assert "系统管理/用户管理" in pages
    assert "DEAD_ENTRY_PATH" not in pages

    # learn 子命令的空壳参数 --no-user-rules 已清理；build/all 仍保留
    with pytest.raises(SystemExit):
        build_parser().parse_args(["learn", "--no-user-rules"])
    assert build_parser().parse_args(["all", "--no-user-rules"]).no_user_rules is True
