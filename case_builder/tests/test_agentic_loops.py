import json
import logging
import os
import tempfile
import unittest
from typing import Optional, Dict, Any, List
from unittest.mock import MagicMock, patch

from case_builder.model.provider import IModelProvider, UniversalOpenAICompatibleProvider
from case_builder.model.entities import FeatureAsset
from case_builder.client.base import ClientEntry, UIRules, NetworkCall
from case_builder.graph.graph_slicer import BackendSlice
from case_builder.agent.toolkit import LocalCodeGraphToolkit
from case_builder.agent.anomaly_detector import AnomalyDetector, AnomalySignal
from case_builder.agent.critic import CriticValidator
from case_builder.agent.investigator import AgenticInvestigator
from case_builder.exporter.markdown_exporter import MarkdownExporter
from case_builder.orchestrator import PipelineOrchestrator


class MockDualModeProvider(IModelProvider):
    """模拟支持 reasoning_effort 与 Allow-Ask 迭代的模型提供商"""

    def __init__(self, responses: List[Dict[str, Any]]):
        self.responses = list(responses)
        self.recorded_efforts: List[Optional[str]] = []
        self.recorded_prompts: List[str] = []

    def complete(self, system_prompt: str, user_prompt: str, temperature: float = 0.2, max_tokens: int = 16384, reasoning_effort: Optional[str] = None) -> str:
        return "{}"

    def complete_json(self, system_prompt: str, user_prompt: str, temperature: float = 0.2, max_tokens: int = 16384, reasoning_effort: Optional[str] = None) -> Dict[str, Any]:
        self.recorded_efforts.append(reasoning_effort)
        self.recorded_prompts.append(user_prompt)
        if not self.responses:
            raise RuntimeError("No more mock responses")
        return self.responses.pop(0)

    def generate_feature_asset(self, system_prompt: str, user_prompt: str, reasoning_effort: Optional[str] = None) -> FeatureAsset:
        return FeatureAsset.model_validate(self.complete_json(system_prompt, user_prompt, reasoning_effort=reasoning_effort))


class TestAgenticInnerLoop1(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        os.makedirs(os.path.join(self.root, "src", "views"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "src", "store"), exist_ok=True)
        with open(os.path.join(self.root, "src", "views", "Login.vue"), "w", encoding="utf-8") as f:
            f.write("<script>\nimport { mapActions } from 'vuex'\nexport default {\n  methods: { login() { this.$store.dispatch('user/Login') } }\n}\n</script>")
        with open(os.path.join(self.root, "src", "store", "user.js"), "w", encoding="utf-8") as f:
            f.write("export const Login = () => request({ url: '/doLogin.do', method: 'post' })")

    def tearDown(self):
        self.tmp.cleanup()

    def test_toolkit_sandbox_and_search(self):
        tk = LocalCodeGraphToolkit(self.root)
        # 越权访问路径必须被拒绝
        res_outside = tk.read_code_lines("../../Windows/win.ini", 1, 10)
        self.assertIn("路径受限", res_outside)

        # 正常搜索命中并记录 observed_files
        res_search = tk.search_code("/doLogin.do")
        self.assertIn("src/store/user.js", res_search)
        self.assertIn("user.js", tk.get_observed_files())

    def test_anomaly_detector_flags_zero_api_and_truncation(self):
        with open(os.path.join(self.root, "src", "views", "Login.vue"), "w", encoding="utf-8") as f:
            f.write("<script>store.dispatch('user/Login')</script>")
        entry = ClientEntry(entry_id="1", entry_title="Login", route_path="/", component_path="src/views/Login.vue")
        rules = UIRules(raw_snippets=["// ... (script 已截断)"])
        signals = AnomalyDetector.inspect(self.root, entry, rules, [], [], [])
        codes = {s.code for s in signals}
        self.assertIn("ANOMALY_ZERO_API", codes)
        self.assertIn("ANOMALY_TRUNCATED_SLICE", codes)

    def test_anomaly_detector_partial_dict_and_rule_loss_conservation(self):
        from case_builder.client.base import FieldSpec
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "views", "cfg"), exist_ok=True)
            with open(os.path.join(tmp, "src", "views", "cfg", "index.vue"), "w", encoding="utf-8") as f:
                f.write("<template><div/></template><script>export default {}</script>")
            with open(os.path.join(tmp, "src", "views", "cfg", "custom.js"), "w", encoding="utf-8") as f:
                f.write("""
                // dicCode: 'COMMENTED_OUT'
                export const formCols = [
                  { label: '类型', prop: 'a', required: true, dicCode: 'DICT_A' },
                  { label: '后缀', prop: 'b', required: true, dicCode: 'DICT_B' }
                ]
                """)
            entry = ClientEntry(entry_id="1", entry_title="配置", route_path="/cfg", component_path="src/views/cfg/index.vue")
            partial_ui = UIRules(
                validation_rules=["[custom.js] 字段 '类型' (a) 为必填项 (required: true)"],
                fields=[FieldSpec(label="类型", prop="a", required=True, dict_code="DICT_A")]
            )
            signals = AnomalyDetector.inspect(tmp, entry, partial_ui, [], [], [])
            sig_map = {s.code: s for s in signals}
            self.assertIn("ANOMALY_PARTIAL_DICT_LOSS", sig_map)
            self.assertIn("DICT_B", sig_map["ANOMALY_PARTIAL_DICT_LOSS"].message)
            self.assertNotIn("COMMENTED_OUT", sig_map["ANOMALY_PARTIAL_DICT_LOSS"].message)
            self.assertEqual(sig_map["ANOMALY_PARTIAL_DICT_LOSS"].repair_target, "vue_adapter")
            self.assertIn("ANOMALY_PARTIAL_RULE_LOSS", sig_map)

    def test_critic_recall_gate_rejects_missing_critical_fields_and_warns_missing_button(self):
        from case_builder.model.entities import SubUseCaseSpec, FormFieldSpec, BusinessRuleEntity
        asset = FeatureAsset(
            feature_name="资料配置",
            menu_path="/zlsj",
            api_endpoint="POST /zlsj/save.do",
            sub_use_cases=[
                SubUseCaseSpec(
                    use_case_name="新增资料",
                    scene_type="FORM",
                    form_fields=[FormFieldSpec(label="资料名称", widget_type="文本输入框", business_rule="必填")]
                )
            ],
            business_rules=[
                BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="index.vue:1", description="资料名称必填")
            ],
            test_cases=[]
        )
        rep = CriticValidator.verify(
            asset=asset,
            observed_files={"index.vue"},
            network_calls=[],
            backend_slices=[],
            require_test_cases=False,
            expected_field_labels=["资料名称", "对应系统文件类型", "版本类型字典值"],
            expected_action_names=["返回"]
        )
        self.assertFalse(rep.passed)
        self.assertTrue(any("对应系统文件类型" in iss and "版本类型字典值" in iss for iss in rep.issues))
        self.assertTrue(any("返回" in w for w in rep.warnings))

    def test_critic_rejects_hallucinated_anchor_and_pseudo_input(self):
        asset = FeatureAsset(
            feature_name="Login",
            menu_path="/login",
            api_endpoint="POST /doLogin.do",
            business_rules=[
                {
                    "rule_id": "BR_001",
                    "rule_type": "VALIDATION",
                    "tier": "BACKEND_SERVICE",
                    "code_anchor": "FakeGhostController.java:99",
                    "description": "不存在的锚点"
                }
            ],
            test_cases=[
                {
                    "case_id": "TC_001",
                    "type": "BOUNDARY",
                    "title": "将 width 设置为 80 时按钮禁用",
                    "pre_condition": "打开页面",
                    "input_and_steps": "将 width 设置为 80 并点击登录",
                    "expected_ui": "禁用",
                    "expected_db": "无"
                }
            ]
        )
        report = CriticValidator.verify(asset, {"Login.vue"}, [], [])
        self.assertFalse(report.passed)
        self.assertEqual(len(report.issues), 2)
        self.assertIn("FakeGhostController.java", report.issues[0])
        self.assertIn("Loading 状态变量", report.issues[1])

    def test_investigator_allow_ask_dual_mode_and_critic_self_correction(self):
        tk = LocalCodeGraphToolkit(self.root)
        tk.register_observed_file("src/views/Login.vue")
        entry = ClientEntry(entry_id="1", entry_title="Login", route_path="/", component_path="src/views/Login.vue")
        anomalies = [AnomalySignal(code="ANOMALY_ZERO_API", severity="HIGH", message="missing api", target_file="src/views/Login.vue", repair_target="vue_adapter")]

        # Step 1 (fast reasoning_effort="none"): NEED_CONTEXT -> search_code('/doLogin.do')
        # Step 2 (deep reasoning_effort=None): READY with hallucinated file -> Critic REJECTS!
        # Step 3 (deep reasoning_effort=None): READY with real observed files -> Critic PASSES!
        mock = MockDualModeProvider([
            {
                "status": "NEED_CONTEXT",
                "reasoning": "需要查找 user/Login 对应接口",
                "requests": [{"tool": "search_code", "keyword": "/doLogin.do", "scope": "client"}]
            },
            {
                "status": "READY",
                "feature_name": "登录",
                "menu_path": "/",
                "api_endpoint": "POST /doLogin.do",
                "business_rules": [
                    {"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "NotExistFile.java:1", "description": "假锚点"}
                ],
                "test_cases": [
                    {"case_id": "TC_1", "type": "POSITIVE", "title": "登录", "pre_condition": "无", "input_and_steps": "登录", "expected_ui": "成功", "expected_db": "成功"}
                ]
            },
            {
                "status": "READY",
                "feature_name": "登录",
                "menu_path": "/",
                "api_endpoint": "POST /doLogin.do",
                "business_rules": [
                    {"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/store/user.js:1", "description": "调用 /doLogin.do"}
                ],
                "test_cases": [
                    {"case_id": "TC_1", "type": "POSITIVE", "title": "登录", "pre_condition": "无", "input_and_steps": "输入账密点击登录", "expected_ui": "成功", "expected_db": "成功"}
                ]
            }
        ])

        inv = AgenticInvestigator(mock, max_steps=4)
        asset, critic = inv.investigate_and_build("base prompt", entry, tk, anomalies, [], [])
        self.assertTrue(critic.passed)
        self.assertEqual(asset.agent_metadata["steps_taken"], 3)
        self.assertFalse(asset.agent_metadata["critic_first_pass"])
        self.assertEqual(len(asset.agent_metadata["critic_history"]), 2)
        self.assertFalse(asset.agent_metadata["critic_history"][0]["passed"])
        self.assertIn("NotExistFile.java", asset.agent_metadata["critic_history"][0]["issues"][0])
        self.assertTrue(asset.agent_metadata["critic_history"][1]["passed"])
        self.assertEqual(mock.recorded_efforts[0], "none")
        self.assertIsNone(mock.recorded_efforts[1])
        self.assertIn("src/store/user.js", mock.recorded_prompts[1])
        self.assertIn("NotExistFile.java", mock.recorded_prompts[2])


class TestBatchResumeWorkersAndObservability(unittest.TestCase):
    def test_markdown_renders_grounding_and_summary_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            asset = FeatureAsset(
                feature_name="测试功能",
                menu_path="/test",
                api_endpoint="POST /test.do",
                business_rules=[
                    {"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "a.vue:1", "description": "规则1"},
                    {"rule_id": "BR_2", "rule_type": "EXCEPTION", "tier": "BACKEND_SERVICE", "code_anchor": "【契约推演】POST /test.do", "description": "规则2"}
                ],
                test_cases=[
                    {"case_id": "TC_1", "type": "POSITIVE", "title": "t1", "pre_condition": "p", "input_and_steps": "s", "expected_ui": "u", "expected_db": "d"}
                ],
                agent_metadata={
                    "steps_taken": 2,
                    "tool_calls": ["Step1:search_code(x)"],
                    "critic_passed": True,
                    "grounding_score": 1.0,
                    "anomalies_detected": [],
                    "critic_issues": [],
                    "critic_warnings": []
                }
            )
            md = MarkdownExporter.render_feature_markdown(asset)
            self.assertIn("智能体实证与溯源报告", md)
            self.assertIn("源码实证 `1` 条 / 契约推演 `1` 条", md)
            self.assertIn("实证置信度 `1.0`", md)

            cat_path = os.path.join(tmp, "README.md")
            MarkdownExporter.export_summary_catalog([asset], cat_path)
            with open(cat_path, "r", encoding="utf-8") as f:
                cat = f.read()
            self.assertIn("平均实证分 **`1.0`**", cat)
            self.assertIn("Critic 通过 **`1/1`**", cat)

    def test_orchestrator_parallel_workers_and_resume_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "router"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "p1"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "p2"), exist_ok=True)
            with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as f:
                f.write("{}")
            with open(os.path.join(tmp, "src", "router", "index.js"), "w", encoding="utf-8") as f:
                f.write("""
                const routes = [
                  { path: '/p1', meta: { title: '页面一' }, component: () => import('@/views/p1/index.vue') },
                  { path: '/p2', meta: { title: '页面二' }, component: () => import('@/views/p2/index.vue') }
                ]
                export default routes
                """)
            for p in ("p1", "p2"):
                with open(os.path.join(tmp, "src", "views", p, "index.vue"), "w", encoding="utf-8") as f:
                    f.write("<template><div>hi</div></template><script>export default {}</script>")

            calls_count = 0

            class CountingMock(MockDualModeProvider):
                def complete_json(self, system_prompt, user_prompt, temperature=0.2, max_tokens=16384, reasoning_effort=None):
                    nonlocal calls_count
                    calls_count += 1
                    return {
                        "status": "READY",
                        "feature_name": f"页面_{calls_count}",
                        "menu_path": "/p",
                        "api_endpoint": "无",
                        "business_rules": [{"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "index.vue", "description": "r"}],
                        "test_cases": [{"case_id": "TC_1", "type": "POSITIVE", "title": "t", "pre_condition": "p", "input_and_steps": "s", "expected_ui": "u", "expected_db": "d"}]
                    }

            orch = PipelineOrchestrator(tmp, CountingMock([]), client_dir=tmp, auto_index=False)
            assets1 = orch.run_pipeline(workers=2, resume=False)
            self.assertEqual(len(assets1), 2)
            self.assertEqual(calls_count, 2)

            # 第二次开启 resume=True，应当全部跳过不再调用模型
            assets2 = orch.run_pipeline(workers=2, resume=True)
            self.assertEqual(len(assets2), 2)
            self.assertEqual(calls_count, 2)

            # run_summary.json 应落盘并包含耗时、质量与单页 duration_ms
            summary_path = os.path.join(tmp, "output_cases", "run_summary.json")
            self.assertTrue(os.path.isfile(summary_path))
            with open(summary_path, "r", encoding="utf-8") as sf:
                summary = json.load(sf)
            self.assertEqual(summary["entries"]["succeeded"], 2)
            self.assertEqual(summary["entries"]["failed"], 0)
            self.assertIn("elapsed_seconds", summary)
            self.assertEqual(summary["quality"]["critic_first_pass"], 2)
            self.assertEqual(len(summary["top_slow_entries"]), 2)
            self.assertIn("duration_ms", assets1[0].agent_metadata)

    def test_provider_usage_stats_tracks_tokens_retries_truncation_and_json_repair(self):
        provider = UniversalOpenAICompatibleProvider("http://127.0.0.1:9999/v1", "k", "m", max_retries=2)
        import requests

        # 第 1 次 HTTP 400 移除 reasoning_effort 重试；第 2 次返回非法 JSON 触发 complete_json 重试；
        # 第 3 次返回截断 JSON（finish_reason=length）触发 json_repair 修复
        bad_400_resp = MagicMock(status_code=400)
        http_400 = requests.exceptions.HTTPError("400", response=bad_400_resp)
        resp_not_json = MagicMock()
        resp_not_json.raise_for_status = MagicMock()
        resp_not_json.json.return_value = {
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            "choices": [{"finish_reason": "stop", "message": {"content": "not json"}}],
        }
        resp_repaired = MagicMock()
        resp_repaired.raise_for_status = MagicMock()
        resp_repaired.json.return_value = {
            "usage": {"prompt_tokens": 20, "completion_tokens": 15},
            "choices": [{"finish_reason": "length", "message": {"content": '{"status": "READY", "x": 1'}}],
        }

        sess = MagicMock()
        sess.post.side_effect = [http_400, resp_not_json, resp_repaired]
        with patch.object(provider, "_get_session", return_value=sess):
            out = provider.complete_json("sys", "usr", reasoning_effort="none")

        self.assertEqual(out["status"], "READY")
        stats = provider.get_usage_stats()
        self.assertEqual(stats["calls"], 2)
        self.assertEqual(stats["prompt_tokens"], 30)
        self.assertEqual(stats["completion_tokens"], 20)
        self.assertEqual(stats["total_tokens"], 50)
        self.assertEqual(stats["retries"], 2)
        self.assertEqual(stats["length_truncations"], 1)
        self.assertEqual(stats["json_repairs"], 1)

    def test_cli_logging_flags_and_handler_dedup(self):
        from case_builder.cli import _configure_logging, build_parser

        p = build_parser()
        a_quiet = p.parse_args(["-q", "scan", "--project", "."])
        self.assertTrue(a_quiet.quiet)
        self.assertFalse(a_quiet.verbose)

        a_verbose = p.parse_args(["all", "-v"])
        self.assertTrue(a_verbose.verbose)
        self.assertFalse(a_verbose.quiet)

        lg = _configure_logging(verbose=True, quiet=False)
        self.assertEqual(lg.level, logging.DEBUG)
        self.assertFalse(lg.propagate)
        self.assertEqual(len(lg.handlers), 1)

        # 反复调用不可叠加重复 handler
        lg2 = _configure_logging(verbose=False, quiet=True)
        self.assertEqual(lg2.level, logging.WARNING)
        self.assertEqual(len(lg2.handlers), 1)


if __name__ == "__main__":
    unittest.main()
