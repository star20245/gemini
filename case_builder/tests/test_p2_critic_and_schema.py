import os
import tempfile
import unittest

from case_builder.agent.critic import (
    CriticValidator,
    EvidenceContext,
    check_actor_grounding,
    check_pseudo_ui_inputs,
)
from case_builder.agent.investigator import AGENTIC_SYSTEM_PROMPT, InvestigatorStage1Output
from case_builder.client.base import ClientEntry, NetworkCall
from case_builder.memory.store import ProjectMemoryStore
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

            # 有效行号但符号不存在 -> WARNING (ANCHOR_SYMBOL_NOT_FOUND)
            r_bad_sym = BusinessRuleEntity.model_validate({
                "rule_id": "BR_003",
                "rule_type": "VALIDATION",
                "tier": "BACKEND_SERVICE",
                "code_anchor": {"file": "backend/OrderController.java", "line_start": 2, "symbol": "nonExistentMethod"},
                "description": "符号名错误",
            })
            sym_asset = FeatureAsset(feature_name="订单", menu_path="/order", api_endpoint="POST /order/save", business_rules=[r_bad_sym])
            rep_sym = CriticValidator.verify_with_context(sym_asset, ctx)
            self.assertTrue(rep_sym.passed)
            self.assertIn("ANCHOR_SYMBOL_NOT_FOUND", {f.code for f in rep_sym.findings})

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

            store = ProjectMemoryStore(tmp, tmp, clear=True)
            entry = ClientEntry(entry_id="1", entry_title="演示", route_path="/demo", component_path="src/views/demo.vue")
            stats = store.record_from_run(
                entry=entry,
                asset=asset,
                critic_report=rep,
                observed_files={"src/api/demo.js"},
                tool_queried_files={"src/api/demo.js"},
                unresolved_api_imports={},
                backend_slices=[],
                registered_routes=[],
                raw_discoveries={
                    "api_mappings": [{"api_file": "src/api/demo.js", "func_name": "saveDemo", "method": "POST", "path": "/demo/save"}],
                    "module_summaries": [{"file_path": "src/api/demo.js", "summary": "摘要"}],
                },
            )
            # Gate 1: 结构化 code 沉淀了 CRITIC_ACTOR_GROUNDING 教训
            self.assertEqual(stats["feedback_lessons"], 1)
            self.assertEqual(store.get_snapshot().feedback_lessons[0].lesson_id, "CRITIC_ACTOR_GROUNDING")
            # Gate 2: memory_safe=False 阻止了事实入库
            self.assertEqual(stats["api_mappings"], 0)
            self.assertEqual(stats["module_summaries"], 0)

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
            "api_contracts", "business_rules", "memory_discoveries",
        }
        for fname in expected_stage1:
            self.assertIn(f'"{fname}"', AGENTIC_SYSTEM_PROMPT)
            self.assertIn(fname, InvestigatorStage1Output.model_fields)
        for excluded in ("agent_metadata", "section_no", "menu_breadcrumb", "data_dictionary"):
            self.assertNotIn(f'"{excluded}"', AGENTIC_SYSTEM_PROMPT)

        # 3. TESTCASE_SYSTEM_PROMPT 自动包含 TestCaseEntity 全部字段
        self.assertIn('"test_cases"', TESTCASE_SYSTEM_PROMPT)
        for tc_field in TestCaseEntity.model_fields:
            self.assertIn(f'"{tc_field}"', TESTCASE_SYSTEM_PROMPT)


if __name__ == "__main__":
    unittest.main()
