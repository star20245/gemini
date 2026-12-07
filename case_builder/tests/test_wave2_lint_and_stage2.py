from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

from case_builder.agent.critic import EvidenceContext
from case_builder.agent.investigator import _asset_stage2_signature
from case_builder.agent.rule_lint import run_rule_lint
from case_builder.agent.semantic_verifier import SemanticEvidenceVerifier
from case_builder.model.entities import (
    BusinessRuleEntity,
    CodeAnchor,
    FeatureAsset,
    SubUseCaseSpec,
)
from case_builder.model.provider import TurnResponse
from case_builder.profile import analyze_learning_report


def test_rule_lint_three_checks_and_false_positive_guards(tmp_path: Path):
    svc_file = tmp_path / "Service.java"
    svc_file.write_text(
        "\n".join([
            "public class Service {",
            "  private static final int MAX_RETRY = 3;",
            "  public void a() {}",
            "  public void b() {}",
            "  public void c() {}",
            "  public void check(int n) {",
            "    if (n > MAX_RETRY) throw new RuntimeException();",
            "  }",
            "}",
        ]),
        encoding="utf-8",
    )
    ui_file = tmp_path / "Page.vue"
    ui_file.write_text(
        "\n".join([
            "<template>",
            "  <button :disabled='isOff'>Go</button>",
            "</template>",
            "<script>",
            "export default { methods: { submit() {} } };",
            "</script>",
        ]),
        encoding="utf-8",
    )

    asset = FeatureAsset(
        feature_name="Test",
        menu_path="Test",
        api_endpoint="/api/test",
        business_rules=[
            BusinessRuleEntity(
                rule_id="BR_001",
                rule_type="auth",
                tier="BACKEND",
                description="所有接口必须校验权限",
                code_anchor="Service.java:3",
                anchor=CodeAnchor(file="Service.java", line_start=3, line_end=3, grounding="observed"),
            ),
            BusinessRuleEntity(
                rule_id="BR_002",
                rule_type="validation",
                tier="BACKEND",
                description="【契约推演】所有接口默认走网关鉴权",
                code_anchor="Service.java:3",
                anchor=CodeAnchor(file="Service.java", line_start=3, line_end=3, grounding="inferred"),
            ),
            BusinessRuleEntity(
                rule_id="BR_003",
                rule_type="flow",
                tier="BACKEND",
                description="先校验参数；再检查权限；最后记录日志；并刷新缓存",
                code_anchor="Service.java:4",
                anchor=CodeAnchor(file="Service.java", line_start=4, line_end=4, grounding="observed"),
            ),
            BusinessRuleEntity(
                rule_id="BR_004",
                rule_type="validation",
                tier="BACKEND",
                description="重试次数不能超过 3 次",
                code_anchor="Service.java:7",
                anchor=CodeAnchor(file="Service.java", line_start=7, line_end=7, grounding="observed"),
            ),
            BusinessRuleEntity(
                rule_id="BR_005",
                rule_type="ui",
                tier="CLIENT_UI",
                description="提交按钮在未就绪时禁用",
                code_anchor="Page.vue:5",
                anchor=CodeAnchor(file="Page.vue", line_start=5, line_end=5, grounding="observed"),
            ),
        ],
    )
    ctx = EvidenceContext(
        observed_files={"Service.java", "Page.vue"},
        project_root=str(tmp_path),
    )
    findings, summary = run_rule_lint(asset, ctx)
    codes = {f.code for f in findings}
    assert "RULE_LINT_GLOBAL_CLAIM" in codes
    assert "BR_002" not in summary["by_code"]["RULE_LINT_GLOBAL_CLAIM"]["rule_ids"]
    assert "RULE_LINT_COMPOUND_SINGLE_ANCHOR" in codes
    assert "RULE_LINT_MISSING_CONST_DEF" in codes
    assert "RULE_LINT_UI_MISSING_TEMPLATE" not in codes
    assert summary["total_warnings"] == 3


def test_semantic_verifier_collects_unsupported_clauses(tmp_path: Path):
    src = tmp_path / "App.java"
    src.write_text("public class App {\n  void f() {}\n}\n", encoding="utf-8")
    asset = FeatureAsset(
        feature_name="App",
        menu_path="App",
        api_endpoint="/api/app",
        business_rules=[
            BusinessRuleEntity(
                rule_id="BR_001",
                rule_type="validation",
                tier="BACKEND",
                description="校验 A 且校验 B",
                code_anchor="App.java:2",
                anchor=CodeAnchor(file="App.java", line_start=2, line_end=2, grounding="observed"),
            )
        ],
    )
    ctx = EvidenceContext(observed_files={"App.java"}, project_root=str(tmp_path))
    provider = MagicMock()
    provider.chat_turn.return_value = TurnResponse(
        parsed_dict={
            "verdicts": [
                {
                    "rule_id": "BR_001",
                    "reason": "缺少校验 B 的源码",
                    "evidence_quote": "",
                    "verdict": "UNVERIFIABLE",
                    "unsupported_clauses": ["校验 B 未在切片中出现"],
                }
            ]
        },
        truncated=False,
    )
    res = SemanticEvidenceVerifier.verify(asset, ctx, provider, rules=[], include_user_rules=False)
    assert res.unverifiable_clauses == {"BR_001": ["校验 B 未在切片中出现"]}
    assert any("未证实子句" in f.message for f in res.findings)


def test_stage2_signature_invalidation_and_learn_wave2_ingestion(tmp_path: Path):
    a1 = FeatureAsset(
        feature_name="F",
        menu_path="F",
        api_endpoint="/f",
        business_rules=[
            BusinessRuleEntity(rule_id="BR_001", rule_type="v", tier="BACKEND", description="d1", code_anchor="a.java:1")
        ],
        sub_use_cases=[SubUseCaseSpec(use_case_name="uc1", scene_type="CRUD", case_business_rules="r1")],
    )
    a2 = a1.model_copy(
        update={
            "sub_use_cases": [SubUseCaseSpec(use_case_name="uc1", scene_type="CRUD", case_business_rules="r2")]
        }
    )
    assert _asset_stage2_signature(a1) != _asset_stage2_signature(a2)

    assets = tmp_path / "all_test_cases.json"
    assets.write_text(
        json.dumps(
            [
                {
                    "feature_name": f"P{i}",
                    "agent_metadata": {
                        "critic_passed": True,
                        "rule_lint": {"by_code": {"RULE_LINT_GLOBAL_CLAIM": {"count": 1, "rule_ids": ["BR_001"]}}},
                    },
                }
                for i in range(3)
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    rep = analyze_learning_report(assets, min_pages=3)
    assert any(c.cluster_key == "C_RULE_LINT_GLOBAL_CLAIM" for c in rep.clusters)
