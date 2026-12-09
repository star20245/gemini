import os
import tempfile
import unittest
from pathlib import Path

from case_builder.agent.critic import (
    CriticFinding,
    CriticReport,
    CriticValidator,
    EvidenceContext,
    check_actor_grounding,
    check_pseudo_ui_inputs,
)
from case_builder.agent.investigation_session import InvestigationSession
from case_builder.agent.investigator import (
    AGENTIC_SYSTEM_PROMPT,
    AgenticInvestigator,
    InvestigatorStage1Output,
    _apply_verification_tiers,
)
from case_builder.agent.loop import GateResult, LoopResult
from case_builder.agent.semantic_verifier import RuleSemanticVerdict, SemanticVerificationResult
from case_builder.client.base import ClientEntry, NetworkCall
from case_builder.facts import VerifiedFactStore
from case_builder.model.entities import (
    BusinessRuleEntity,
    CodeAnchor,
    FeatureAsset,
    SubUseCaseSpec,
    TestCaseEntity,
)
from case_builder.model.prompts import TESTCASE_SYSTEM_PROMPT
from case_builder.profile.profiler import PROFILE_SYSTEM_PROMPT
from case_builder.profile.schema import BackendSlicingSection, ProjectDialectProfile, ProjectSection


class TestP2CriticAndSchema(unittest.TestCase):
    def test_unanchored_rule_is_rejected_and_cannot_seed_project_memory(self):
        asset = FeatureAsset(
            feature_name="审核", menu_path="/review", api_endpoint="",
            business_rules=[BusinessRuleEntity(rule_type="VALIDATION", tier="BACKEND_SERVICE",
                                               description="金额超过 5000 需要审批")],
        )
        report = CriticValidator.verify_with_context(asset, EvidenceContext(require_test_cases=False))
        self.assertFalse(report.passed)
        self.assertFalse(report.memory_safe)
        self.assertEqual(report.grounding_score, 0)
        self.assertIn("MISSING_SOURCE_ANCHOR", [finding.code for finding in report.findings])

    def test_structured_code_anchor_bidirectional_compat_and_line_range_validation(self):
        """BusinessRuleEntity 支持结构化 {file, line_start, line_end, symbol} 与字符串双向兼容，且 Critic 核验磁盘真实行号区间"""
        # 1. 模型直接输出结构化字典作为 code_anchor
        r_dict = BusinessRuleEntity.model_validate({
            "rule_id": "BR_001",
            "rule_type": "VALIDATION",
            "tier": "BACKEND_SERVICE",
            "code_anchor": {"file": "backend/OrderController.java", "line_start": 2, "line_end": 4, "symbol": "saveOrder"},
            "description": "订单金额必须大于 0",
        })
        self.assertIsInstance(r_dict.anchor, CodeAnchor)
        self.assertEqual(r_dict.anchor.file, "backend/OrderController.java")
        self.assertEqual(r_dict.anchor.line_start, 2)
        self.assertEqual(r_dict.anchor.line_end, 4)
        self.assertEqual(r_dict.anchor.symbol, "saveOrder")
        self.assertEqual(r_dict.code_anchor, "backend/OrderController.java:2-4 (saveOrder)")

        # 2. 传统字符串格式自动解析为结构化 anchor
        r_str = BusinessRuleEntity.model_validate({
            "rule_id": "BR_002",
            "rule_type": "VALIDATION",
            "tier": "BACKEND_SERVICE",
            "code_anchor": "backend/OrderController.java:999 (ghostMethod)",
            "description": "行号越界测试",
        })
        self.assertIsNotNone(r_str.anchor)
        self.assertEqual(r_str.anchor.line_start, 999)
        self.assertEqual(r_str.anchor.symbol, "ghostMethod")

        # 3. 结合磁盘真实文件核验行号范围与符号存在性
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "backend"), exist_ok=True)
            with open(os.path.join(tmp, "backend", "OrderController.java"), "w", encoding="utf-8") as f:
                f.write(
                    "public class OrderController {\n"
                    "  public void saveOrder() {\n"
                    "    // check amount > 0\n"
                    "  }\n"
                    "}\n"
                )

            ctx = EvidenceContext(
                observed_files={"backend/OrderController.java"},
                require_test_cases=False,
                project_root=tmp,
            )

            # 合法行号 + 真实符号 -> PASS
            ok_asset = FeatureAsset(feature_name="订单", menu_path="/order", api_endpoint="POST /order/save", business_rules=[r_dict])
            rep_ok = CriticValidator.verify_with_context(ok_asset, ctx)
            self.assertTrue(rep_ok.passed)
            self.assertTrue(rep_ok.memory_safe)
            self.assertEqual(rep_ok.grounding_score, 1.0)

            # 越界行号 (999 > 5) -> FAIL (ANCHOR_LINE_OUT_OF_RANGE)
            bad_line_asset = FeatureAsset(feature_name="订单", menu_path="/order", api_endpoint="POST /order/save", business_rules=[r_str])
            rep_bad = CriticValidator.verify_with_context(bad_line_asset, ctx)
            self.assertFalse(rep_bad.passed)
            self.assertFalse(rep_bad.memory_safe)
            self.assertIn("ANCHOR_LINE_OUT_OF_RANGE", {f.code for f in rep_bad.findings})

            # 有效行号但符号不存在，阻止交付和事实记忆。
            r_bad_sym = BusinessRuleEntity.model_validate({
                "rule_id": "BR_003",
                "rule_type": "VALIDATION",
                "tier": "BACKEND_SERVICE",
                "code_anchor": {"file": "backend/OrderController.java", "line_start": 2, "symbol": "nonExistentMethod"},
                "description": "符号名错误",
            })
            sym_asset = FeatureAsset(feature_name="订单", menu_path="/order", api_endpoint="POST /order/save", business_rules=[r_bad_sym])
            rep_sym = CriticValidator.verify_with_context(sym_asset, ctx)
            self.assertFalse(rep_sym.passed)
            self.assertFalse(rep_sym.memory_safe)
            self.assertIn("ANCHOR_SYMBOL_NOT_FOUND", {f.code for f in rep_sym.findings})

    def test_anchors_resolve_unique_observed_file_range_and_symbol(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            client = project / "web"
            source = client / "src/order/checkout.tsx"
            source.parent.mkdir(parents=True)
            source.write_text("export function getTotal() {\n  return 1;\n}\n", encoding="utf-8")
            ctx = EvidenceContext(project_root=tmp, client_root=str(client), require_test_cases=False,
                                  observed_files={"src/order/checkout.tsx", "checkout.tsx", "web/src/order/checkout.tsx"})

            def verify(anchor):
                rule = BusinessRuleEntity(rule_type="CALCULATION", tier="CLIENT_UI", description="return total",
                                          code_anchor=anchor)
                asset = FeatureAsset(feature_name="Order", menu_path="/order", api_endpoint="", business_rules=[rule])
                return CriticValidator.verify_with_context(asset, ctx)

            for good in ["web/src/order/checkout.tsx:1 (getTotal)", "src/order/checkout.tsx:1-3", "checkout.tsx:3"]:
                with self.subTest(good=good):
                    self.assertTrue(verify(good).passed)
            for bad, code in [
                ("absent/web/src/order/checkout.tsx:9999", "UNOBSERVED_ANCHOR"),
                ("src/order/checkout.tsx:1-9000", "ANCHOR_LINE_OUT_OF_RANGE"),
                ("src/order/checkout.tsx:3-2", "ANCHOR_LINE_OUT_OF_RANGE"),
                ("src/order/checkout.tsx:1 (Total)", "ANCHOR_SYMBOL_NOT_FOUND"),
                ("src/order/checkout.tsx:2 (getTotal)", "ANCHOR_SYMBOL_NOT_FOUND"),
                ("src/order/checkout.tsx (madeUp)", "ANCHOR_SYMBOL_NOT_FOUND"),
                ("checkout.tsx:1; web/src/order/checkout.tsx:999", "ANCHOR_LINE_OUT_OF_RANGE"),
            ]:
                with self.subTest(bad=bad):
                    report = verify(bad)
                    self.assertFalse(report.passed)
                    self.assertFalse(report.memory_safe)
                    self.assertIn(code, {f.code for f in report.findings})

            ctx.observed_files = {"checkout.tsx"}
            self.assertTrue(verify("checkout.tsx:1").passed)
            other = client / "src/refund/checkout.tsx"
            other.parent.mkdir()
            other.write_text("refund();", encoding="utf-8")
            self.assertFalse(verify("checkout.tsx:1").passed)
            ctx.observed_files = {"src/order/checkout.tsx", "src/refund/checkout.tsx", "checkout.tsx"}
            self.assertFalse(verify("checkout.tsx:1").passed)
            self.assertTrue(verify("src/refund/checkout.tsx:1").passed)
            source.unlink()
            self.assertFalse(verify("src/order/checkout.tsx").passed)

    def test_pluggable_critic_rules_and_structured_findings_stage_filtering(self):
        """Critic 支持按需插拔单条规则，并通过结构化 finding.stage 精确过滤 Stage 2 问题（不再靠中文子串）"""
        asset = FeatureAsset(
            feature_name="Demo",
            menu_path="/demo",
            api_endpoint="POST /demo/save",
            business_rules=[
                BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="Ghost.vue:1", description="假锚点")
            ],
            test_cases=[
                TestCaseEntity(
                    case_id="TC_1",
                    type="BOUNDARY",
                    title="将 loading 设置为 true",
                    pre_condition="打开",
                    input_and_steps="把 loading 改为 true",
                    expected_ui="禁用",
                    expected_db="无",
                )
            ],
        )
        ctx = EvidenceContext(observed_files={"Real.vue"}, require_test_cases=True)

        # 全量规则：同时捕获 Stage 1 假锚点与 Stage 2 伪输入，stage_issues("STAGE2_CASES") 仅返回 Stage 2 问题
        rep_full = CriticValidator.verify_with_context(asset, ctx)
        self.assertFalse(rep_full.passed)
        self.assertEqual(len(rep_full.issues), 2)
        s2 = rep_full.stage_issues("STAGE2_CASES")
        self.assertEqual(len(s2), 1)
        self.assertIn("TC_1", s2[0])

        # 仅插拔 check_pseudo_ui_inputs：只检出 1 项伪输入，忽略假锚点
        rep_single = CriticValidator.verify_with_context(asset, ctx, rules=[check_pseudo_ui_inputs])
        self.assertFalse(rep_single.passed)
        self.assertEqual([f.code for f in rep_single.findings], ["PSEUDO_UI_INPUT"])

    def test_hallucination_warnings_set_memory_safe_false_and_block_memory_write(self):
        """角色臆造告警 (UNGROUNDED_ACTOR) 标记 memory_safe=False：仍记录 Critic 教训但阻断事实写入记忆库"""
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "api"), exist_ok=True)
            with open(os.path.join(tmp, "src", "api", "demo.js"), "w", encoding="utf-8") as f:
                f.write("export const saveDemo = (d) => post('demo/save', d)\n")

            asset = FeatureAsset(
                feature_name="演示",
                menu_path="/demo",
                api_endpoint="POST /demo/save",
                sub_use_cases=[
                    SubUseCaseSpec(use_case_name="保存演示", actors="首席财务审计官", scene_type="FORM")
                ],
                business_rules=[
                    BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="src/api/demo.js:1", description="保存")
                ],
            )
            ctx = EvidenceContext(observed_files={"src/api/demo.js"}, require_test_cases=False, source_corpus="export const saveDemo = ...")
            rep = CriticValidator.verify_with_context(asset, ctx, rules=[check_actor_grounding])
            self.assertTrue(rep.passed)
            self.assertFalse(rep.memory_safe)
            self.assertEqual([f.code for f in rep.findings], ["UNGROUNDED_ACTOR"])

            store = VerifiedFactStore(tmp, tmp, clear=True)
            self.assertFalse(rep.memory_safe)
            self.assertEqual(store.list_fresh("api_mapping"), [])

            # 对比：召回类告警 (MISSING_WRITE_ENDPOINT) 不阻断 memory_safe
            rep_recall = CriticValidator.verify_with_context(
                FeatureAsset(
                    feature_name="演示",
                    menu_path="/demo",
                    api_endpoint="POST /demo/delete",
                    business_rules=[BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="src/api/demo.js:1", description="基础说明")],
                    test_cases=[TestCaseEntity(case_id="TC_1", type="POSITIVE", title="查看", pre_condition="无", input_and_steps="打开页面", expected_ui="显示", expected_db="无")],
                ),
                EvidenceContext(
                    observed_files={"src/api/demo.js"},
                    network_calls=[NetworkCall(method="POST", path="/demo/delete")],
                    require_test_cases=True,
                ),
            )
            self.assertTrue(rep_recall.passed)
            self.assertTrue(rep_recall.memory_safe)
            self.assertIn("MISSING_WRITE_ENDPOINT", {f.code for f in rep_recall.findings})

    def test_finalize_stage2_error_and_failure_preserve_stage1_findings(self):
        """_finalize 合并 Stage 2 异常/驳回时不得丢弃 Stage 1 Tier-2 findings 与 rule_lint_summary"""
        class _Toolkit:
            def get_observed_files(self):
                return set()

            def get_tool_queried_files(self):
                return set()

        inv = AgenticInvestigator.__new__(AgenticInvestigator)
        inv.semantic_critic = "strict"

        sem_msg = "规则 BR_001 语义无法证实: 证据不足"
        lint_summary = {"total_warnings": 2, "by_code": {"RULE_LINT_GLOBAL_CLAIM": {"count": 2}}}
        stage1_rep = CriticReport(
            passed=True,
            warnings=[sem_msg],
            findings=[CriticFinding(code="SEMANTIC_UNVERIFIABLE", severity="WARNING", stage="STAGE1_SRS",
                                    blocks_memory=True, message=sem_msg)],
            grounding_score=0.85,
            rule_lint_summary=lint_summary,
        )
        asset = FeatureAsset(feature_name="演示", menu_path="/demo", api_endpoint="POST /demo/save")

        def finalize(s2_res: LoopResult):
            loop_res = LoopResult(output=None, gate_result=GateResult(passed=True, payload=stage1_rep))
            return inv._finalize(
                loop_res, InvestigationSession(asset=asset), [], _Toolkit(), set(), "full",
                s2_res, None, "",
            )

        # (a) Stage 2 生成报错：保留 Stage 1 findings / rule_lint_summary，并追加生成异常 finding
        _, rep_err = finalize(LoopResult(error_message="gateway timeout", output=None))
        codes = {f.code for f in rep_err.findings}
        self.assertIn("SEMANTIC_UNVERIFIABLE", codes)
        self.assertIn("STAGE2_GENERATION_ERROR", codes)
        self.assertFalse(rep_err.passed)
        self.assertFalse(rep_err.memory_safe)
        self.assertEqual(rep_err.stage_issues("STAGE2_CASES"), ["Stage 2 测试用例生成异常: gateway timeout"])
        self.assertEqual(rep_err.rule_lint_summary, lint_summary)
        # 历史快照未被原地污染
        self.assertEqual(len(stage1_rep.findings), 1)

        # (b) Stage 2 Critic 驳回：按 finding 合并而非整对象替换
        pseudo_msg = "TC_1 将 loading 设置为 true 属伪 UI 输入"
        s2_rep = CriticReport(
            passed=False,
            issues=[pseudo_msg],
            findings=[CriticFinding(code="PSEUDO_UI_INPUT", severity="ISSUE", stage="STAGE2_CASES",
                                    message=pseudo_msg)],
            rule_lint_summary={"total_warnings": 0},
        )
        _, rep_rej = finalize(LoopResult(output=object(), gate_result=GateResult(passed=False, payload=s2_rep)))
        codes = {f.code for f in rep_rej.findings}
        self.assertIn("SEMANTIC_UNVERIFIABLE", codes)
        self.assertIn("PSEUDO_UI_INPUT", codes)
        self.assertFalse(rep_rej.passed)
        self.assertFalse(rep_rej.memory_safe)
        self.assertEqual(rep_rej.stage_issues("STAGE2_CASES"), [pseudo_msg])
        self.assertEqual(rep_rej.rule_lint_summary, lint_summary)
        self.assertEqual(len(stage1_rep.findings), 1)

    def test_apply_verification_tiers_aligns_default_br_id_and_whitespace(self):
        """空 rule_id 与带空白/小写 rule_id 均应按 BR_{idx:03d} 归一化匹配 SUPPORTED"""
        asset = FeatureAsset(
            feature_name="演示",
            menu_path="/demo",
            api_endpoint="POST /demo/save",
            business_rules=[
                BusinessRuleEntity(rule_id="", rule_type="VALIDATION", tier="BACKEND_SERVICE",
                                   code_anchor="Demo.java:1", description="空 rule_id"),
                BusinessRuleEntity(rule_id=" br_002 ", rule_type="VALIDATION", tier="BACKEND_SERVICE",
                                   code_anchor="Demo.java:2", description="空白小写 rule_id"),
                BusinessRuleEntity(rule_id="BR_003", rule_type="VALIDATION", tier="BACKEND_SERVICE",
                                   code_anchor="Demo.java:3", description="未 SUPPORTED"),
            ],
        )
        sem_res = SemanticVerificationResult(verdicts=[
            RuleSemanticVerdict(rule_id="BR_001", verdict="SUPPORTED"),
            RuleSemanticVerdict(rule_id="BR_002", verdict="SUPPORTED"),
        ])
        _apply_verification_tiers(asset, sem_res)
        tiers = [r.verification_tier for r in asset.business_rules]
        self.assertEqual(tiers[0], "SEMANTIC")
        self.assertEqual(tiers[1], "SEMANTIC")
        self.assertEqual(tiers[2], "ANCHOR")

    def test_single_source_of_truth_prompt_schemas_stay_in_sync_with_pydantic(self):
        """验证三大核心 Prompt 中的输出 JSON 模板均由 Pydantic 单一数据源自动生成，不再发生字段漂移"""
        # 1. PROFILE_SYSTEM_PROMPT 必须自动包含 ProjectDialectProfile 全部字段（含曾漏写的 explore_backend）
        for field_name in ProjectSection.model_fields:
            self.assertIn(f'"{field_name}"', PROFILE_SYSTEM_PROMPT)
        for field_name in BackendSlicingSection.model_fields:
            self.assertIn(f'"{field_name}"', PROFILE_SYSTEM_PROMPT)
        for top_field in ProjectDialectProfile.model_fields:
            self.assertIn(f'"{top_field}"', PROFILE_SYSTEM_PROMPT)

        # 2. AGENTIC_SYSTEM_PROMPT 包含 Stage 1 核心输出字段且排除系统托管/Stage 2 字段
        expected_stage1 = {
            "feature_name", "menu_path", "api_endpoint", "summary",
            "sub_use_cases", "access_control", "table_schemas",
            "api_contracts", "business_rules",
        }
        for fname in expected_stage1:
            self.assertIn(f'"{fname}"', AGENTIC_SYSTEM_PROMPT)
            self.assertIn(fname, InvestigatorStage1Output.model_fields)
        for excluded in ("agent_metadata", "section_no", "menu_breadcrumb", "data_dictionary", "memory_discoveries"):
            self.assertNotIn(f'"{excluded}"', AGENTIC_SYSTEM_PROMPT)

        # 3. TESTCASE_SYSTEM_PROMPT 自动包含 TestCaseEntity 全部字段
        self.assertIn('"test_cases"', TESTCASE_SYSTEM_PROMPT)
        for tc_field in TestCaseEntity.model_fields:
            self.assertIn(f'"{tc_field}"', TESTCASE_SYSTEM_PROMPT)

    def test_stage1_to_feature_asset_discards_malformed_extra_test_cases(self):
        """OBS-01: Stage 1 额外附带畸形 test_cases 时应安全丢弃交由 Stage 2，不击穿 gate/investigator。"""
        s1 = InvestigatorStage1Output(
            feature_name="巡检配置",
            menu_path="/ops/health/config",
            api_endpoint="GET /health/config",
        )
        malformed_raw = {
            "feature_name": "巡检配置",
            "menu_path": "/ops/health/config",
            "api_endpoint": "GET /health/config",
            "test_cases": [
                {"case_name": "默认列表展示", "scope": "全部知识库"},
            ],
        }
        asset = s1.to_feature_asset(raw_dict=malformed_raw)
        self.assertEqual(asset.test_cases, [])

        valid_raw = {
            "test_cases": [
                {
                    "case_id": "TC_001",
                    "type": "POSITIVE",
                    "title": "保存配置成功",
                    "pre_condition": "已登录管理员",
                    "input_and_steps": "提交合法表单",
                    "expected_ui": "提示保存成功",
                    "expected_db": "配置表新增一条记录",
                }
            ]
        }
        valid_asset = s1.to_feature_asset(raw_dict=valid_raw)
        self.assertEqual(len(valid_asset.test_cases), 1)
        self.assertEqual(valid_asset.test_cases[0].case_id, "TC_001")

    def test_format_validation_error_groups_missing_fields_and_surfaces_unexpected_keys(self):
        from pydantic import ValidationError
        from case_builder.model.entities import Stage2TestCasesOutput
        from case_builder.model.schema_guard import format_validation_error

        bad_payload = {"test_cases": [{"case_name": "默认列表", "scope": "全部"}]}
        with self.assertRaises(ValidationError) as ctx:
            Stage2TestCasesOutput.model_validate(bad_payload)

        formatted = format_validation_error(
            ctx.exception, raw_data=bad_payload, root_model=Stage2TestCasesOutput
        )
        self.assertIn("test_cases[0]", formatted)
        for missing_key in ("case_id", "type", "title", "pre_condition", "input_and_steps", "expected_ui", "expected_db"):
            self.assertIn(missing_key, formatted)
        self.assertIn("case_name", formatted)
        self.assertIn("scope", formatted)
        self.assertNotIn("https://errors.pydantic.dev", formatted)

    def test_agent_loop_schema_retry_receives_compact_error_and_emits_structured_finding(self):
        from case_builder.agent.loop import AgentLoop, LoopConfig
        from case_builder.agent.tool_registry import ToolRegistry
        from case_builder.model.entities import Stage2TestCasesOutput
        from case_builder.model.provider import IModelProvider, TurnResponse

        class _SchemaRetryProvider(IModelProvider):
            def __init__(self):
                self.seen_prompts = []

            def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                          reasoning_effort=None, *, response_schema=None):
                self.seen_prompts.append(messages[-1]["content"])
                if len(self.seen_prompts) == 1:
                    return TurnResponse(
                        content='{"test_cases":[{"case_name":"错误键"}]}',
                        parsed_dict={"test_cases": [{"case_name": "错误键"}]},
                        raw_assistant_msg={"role": "assistant", "content": '{"test_cases":[{"case_name":"错误键"}]}'},
                    )
                good = {
                    "test_cases": [
                        {
                            "case_id": "TC_1",
                            "type": "POSITIVE",
                            "title": "正常保存",
                            "pre_condition": "已登录",
                            "input_and_steps": "保存",
                            "expected_ui": "成功",
                            "expected_db": "写入",
                        }
                    ]
                }
                return TurnResponse(content="{}", parsed_dict=good, raw_assistant_msg={"role": "assistant", "content": "{}"})

        prov = _SchemaRetryProvider()
        res = AgentLoop(
            prov,
            ToolRegistry(),
            Stage2TestCasesOutput,
            lambda out, _st: GateResult(passed=True, payload=CriticReport(passed=True)),
            LoopConfig(max_tool_turns=0, max_gate_retries=0, max_format_retries=1, max_total_turns=3),
        ).run("sys", "usr")
        self.assertIsNotNone(res.output)
        self.assertEqual(len(prov.seen_prompts), 2)
        self.assertIn("case_name", prov.seen_prompts[1])
        self.assertEqual(res.gate_history[0]["stage"], "SCHEMA_VALIDATE")
        self.assertEqual(res.gate_history[0]["findings"][0]["code"], "SCHEMA_VALIDATION_ERROR")

    def test_stage2_loop_allows_format_retry_then_critic_retry(self):
        from case_builder.model.provider import IModelProvider, TurnResponse

        class _Stage2ThreeTurnProvider(IModelProvider):
            def __init__(self):
                self.turn = 0

            def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                          reasoning_effort=None, *, response_schema=None):
                self.turn += 1
                if self.turn == 1:
                    return TurnResponse(
                        content="{}",
                        parsed_dict={"test_cases": [{"case_name": "bad"}]},
                        raw_assistant_msg={"role": "assistant", "content": "{}"},
                    )
                if self.turn == 2:
                    # 合法 schema 但触发 PSEUDO_UI_INPUT（input_and_steps 将 loading 设为 true）
                    bad_ui = {
                        "test_cases": [
                            {
                                "case_id": "TC_1",
                                "type": "NEGATIVE",
                                "title": "伪UI输入",
                                "pre_condition": "已打开页面",
                                "input_and_steps": "将 loading 设为 true 后点击保存",
                                "expected_ui": "提示异常",
                                "expected_db": "无变更",
                            }
                        ]
                    }
                    return TurnResponse(content="{}", parsed_dict=bad_ui, raw_assistant_msg={"role": "assistant", "content": "{}"})
                good = {
                    "test_cases": [
                        {
                            "case_id": "TC_1",
                            "type": "POSITIVE",
                            "title": "正常保存",
                            "pre_condition": "已登录",
                            "input_and_steps": "输入名称并点击保存",
                            "expected_ui": "提示成功",
                            "expected_db": "新增记录",
                        }
                    ]
                }
                return TurnResponse(content="{}", parsed_dict=good, raw_assistant_msg={"role": "assistant", "content": "{}"})

        inv = AgenticInvestigator(_Stage2ThreeTurnProvider(), max_steps=1, max_critic_retries=1)
        asset = FeatureAsset(feature_name="演示", menu_path="/demo", api_endpoint="POST /demo/save")
        s2_loop, _, sp, fp, pm = inv._prepare_stage2_from_messages(
            asset, [], 1, None, lambda req: EvidenceContext(require_test_cases=req), ""
        )
        res = s2_loop.run(sp, fp, initial_messages=pm)
        self.assertEqual(res.error_message, "")
        self.assertIsNotNone(res.output)
        self.assertTrue(res.gate_result and res.gate_result.passed)
        self.assertEqual(res.steps_taken, 3)


if __name__ == "__main__":
    unittest.main()
