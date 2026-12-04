"""Unit tests for Wave 2: rule_lint, clause gap feedback, and speculative Stage 2 invalidation."""

from __future__ import annotations

from types import SimpleNamespace
from typing import List

from case_builder.agent.evidence_ledger import ObservedSourceIndex
from case_builder.agent.rule_lint import lint_business_rules
from case_builder.model.entities import (
    ApiContract,
    BusinessRule,
    FeatureAsset,
    SubUseCase,
    TestCase,
)


def _make_observed_index(records: List[dict]) -> ObservedSourceIndex:
    idx = ObservedSourceIndex()
    idx.slice_records = [SimpleNamespace(**r) for r in records]
    return idx


def _make_asset(
    rules: List[BusinessRule],
    sub_use_cases: List[SubUseCase] | None = None,
    api_contracts: List[ApiContract] | None = None,
    test_cases: List[TestCase] | None = None,
) -> FeatureAsset:
    return FeatureAsset(
        feature_name="测试功能页",
        business_rules=rules,
        sub_use_cases=sub_use_cases or [],
        api_contracts=api_contracts or [],
        test_cases=test_cases or [],
    )


def test_rule_lint_global_claim_and_contract_exemption() -> None:
    asset = _make_asset(
        rules=[
            BusinessRule(
                rule_id="BR-001",
                rule_type="PERMISSION",
                tier="SERVER_LOGIC",
                description="所有接口均需校验用户权限令牌",
                code_anchor="src/auth.py:10-20",
            ),
            BusinessRule(
                rule_id="BR-002",
                rule_type="CONTRACT",
                tier="CONTRACT_DERIVED",
                description="【契约推演】所有接口返回统一错误码结构",
                code_anchor="src/auth.py:10-20",
            ),
            BusinessRule(
                rule_id="BR-003",
                rule_type="LOGIC",
                tier="SERVER_LOGIC",
                description="正常与异常情况下均值计算保留两位小数",
                code_anchor="src/calc.py:5-15",
            ),
        ]
    )
    summary = lint_business_rules(asset)
    assert summary.counts["RULE_LINT_GLOBAL_CLAIM"] == 1
    assert summary.rule_ids_by_code["RULE_LINT_GLOBAL_CLAIM"] == ["BR-001"]


def test_rule_lint_compound_single_anchor_precision() -> None:
    asset = _make_asset(
        rules=[
            BusinessRule(
                rule_id="BR-010",
                rule_type="FLOW",
                tier="SERVER_LOGIC",
                description="提交前校验状态；更新订单主表；写入审计日志",
                code_anchor="src/order.py:30-45",
            ),
            BusinessRule(
                rule_id="BR-011",
                rule_type="CALC",
                tier="SERVER_LOGIC",
                description="费率固定为 0.05，文件名匹配 report.csv 且读取 config.rate 字段",
                code_anchor="src/order.py:50-60",
            ),
        ]
    )
    summary = lint_business_rules(asset)
    assert summary.counts["RULE_LINT_COMPOUND_SINGLE_ANCHOR"] == 1
    assert summary.rule_ids_by_code["RULE_LINT_COMPOUND_SINGLE_ANCHOR"] == ["BR-010"]


def test_rule_lint_missing_const_def_and_blacklist() -> None:
    obs = _make_observed_index(
        [
            {
                "path": "src/retry.py",
                "start_line": 1,
                "end_line": 30,
                "content": "\n".join(
                    [
                        "MAX_RETRY = 3",
                        "DEFAULT_TIMEOUT = 10",
                        "def run(req):",
                        "    if req.method == 'POST' and req.retries < MAX_RETRY:",
                        "        return True",
                    ]
                ),
            }
        ]
    )
    asset = _make_asset(
        rules=[
            BusinessRule(
                rule_id="BR-020",
                rule_type="LIMIT",
                tier="SERVER_LOGIC",
                description="最多允许重试 3 次，超过上限直接失败",
                code_anchor="src/retry.py:3-5",
            ),
            BusinessRule(
                rule_id="BR-021",
                rule_type="LIMIT",
                tier="SERVER_LOGIC",
                description="最多允许重试 3 次，超过上限直接失败",
                code_anchor="src/retry.py:1-5",
            ),
        ]
    )
    summary = lint_business_rules(asset, obs)
    assert summary.counts["RULE_LINT_MISSING_CONST_DEF"] == 1
    assert summary.rule_ids_by_code["RULE_LINT_MISSING_CONST_DEF"] == ["BR-020"]


def test_rule_lint_ui_missing_template() -> None:
    obs = _make_observed_index(
        [
            {
                "path": "src/views/OrderList.vue",
                "start_line": 1,
                "end_line": 12,
                "content": "\n".join(
                    [
                        "<template>",
                        "  <el-button :disabled=\"isLocked\">提交</el-button>",
                        "</template>",
                        "<script>",
                        "export default {",
                        "  data() { return { defaultPage: 1, isLocked: false }; },",
                        "  methods: { lock() { this.isLocked = true; } }",
                        "};",
                        "</script>",
                    ]
                ),
            }
        ]
    )
    asset = _make_asset(
        rules=[
            BusinessRule(
                rule_id="BR-030",
                rule_type="UI_STATE",
                tier="CLIENT_UI",
                description="订单锁定后提交按钮置灰禁用",
                code_anchor="src/views/OrderList.vue:5-8",
            ),
            BusinessRule(
                rule_id="BR-031",
                rule_type="UI_STATE",
                tier="CLIENT_UI",
                description="页面初始化时默认分页参数为 1",
                code_anchor="src/views/OrderList.vue:6-6",
            ),
        ]
    )
    summary = lint_business_rules(asset, obs)
    assert summary.counts["RULE_LINT_UI_MISSING_TEMPLATE"] == 1
    assert summary.rule_ids_by_code["RULE_LINT_UI_MISSING_TEMPLATE"] == ["BR-030"]
