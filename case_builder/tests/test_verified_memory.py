import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from case_builder.agent.anomaly_detector import AnomalyDetector
from case_builder.agent.critic import CriticReport
from case_builder.agent.investigator import AgenticInvestigator
from case_builder.agent.toolkit import LocalCodeGraphToolkit
from case_builder.audit.probes import analyze_post_generation_telemetry
from case_builder.client.base import ClientEntry, UIRules
from case_builder.client.vue_adapter import VueAdapter
from case_builder.memory import ProjectMemoryStore
from case_builder.memory.models import ApiMappingFact, FeedbackLesson, ProjectMemoryData
from case_builder.model.entities import (
    ApiContractEntity,
    BusinessRuleEntity,
    FeatureAsset,
    TableSchemaEntity,
    TestCaseEntity,
)
from case_builder.model.provider import IModelProvider
from case_builder.orchestrator import PipelineOrchestrator


class _SeqMockProvider(IModelProvider):
    def __init__(self, responses):
        self.responses = list(responses)
        self.prompts = []
        self.idx = 0

    def complete(self, system_prompt: str, user_prompt: str, reasoning_effort=None) -> str:
        return json.dumps(self.complete_json(system_prompt, user_prompt, reasoning_effort=reasoning_effort), ensure_ascii=False)

    def complete_json(self, system_prompt: str, user_prompt: str, reasoning_effort=None):
        self.prompts.append(user_prompt)
        if self.idx >= len(self.responses):
            return dict(self.responses[-1])
        res = self.responses[self.idx]
        self.idx += 1
        return dict(res)

    def generate_feature_asset(self, system_prompt: str, user_prompt: str) -> FeatureAsset:
        return FeatureAsset.model_validate(self.complete_json(system_prompt, user_prompt))


class TestVerifiedProjectMemoryAndAdaptiveAgent(unittest.TestCase):
    def _build_mini_repo(self, root: str) -> None:
        os.makedirs(os.path.join(root, "web", "src", "api"), exist_ok=True)
        os.makedirs(os.path.join(root, "web", "src", "router"), exist_ok=True)
        os.makedirs(os.path.join(root, "web", "src", "views", "eval"), exist_ok=True)
        os.makedirs(os.path.join(root, "backend", "src", "main", "java", "com", "demo"), exist_ok=True)
        os.makedirs(os.path.join(root, "backend", "src", "main", "resources", "mapper"), exist_ok=True)

        with open(os.path.join(root, "web", "package.json"), "w", encoding="utf-8") as f:
            f.write('{"name": "mini-web"}\n')
        with open(os.path.join(root, "pom.xml"), "w", encoding="utf-8") as f:
            f.write("<project><artifactId>mini</artifactId></project>\n")

        with open(os.path.join(root, "web", "src", "router", "index.js"), "w", encoding="utf-8") as f:
            f.write(
                "export default [\n"
                "  { path: '/eval/index', component: () => import('@/views/eval/index.vue'), meta: { title: '评测列表' } },\n"
                "  { path: '/eval/detail', component: () => import('@/views/eval/detail.vue'), meta: { title: '评测详情' } }\n"
                "]\n"
            )
        with open(os.path.join(root, "web", "src", "api", "evaluationApis.js"), "w", encoding="utf-8") as f:
            f.write(
                "import request from '@/utils/request'\n"
                "const PREFIX = '/evaluation'\n"
                "const post = (p, data) => request({ url: `${PREFIX}/${p}`, method: 'post', data })\n"
                "export const evalTask$list = (data) => post('task/list', data)\n"
                "export const evalTask$get = (id) => post('task/get', { id })\n"
            )
        with open(os.path.join(root, "web", "src", "views", "eval", "index.vue"), "w", encoding="utf-8") as f:
            f.write(
                "<template><el-button>查询</el-button></template>\n"
                "<script>\n"
                "import { evalTask$list } from '@/api/evaluationApis'\n"
                "export default { methods: { load() { return evalTask$list({}) } } }\n"
                "</script>\n"
            )
        with open(os.path.join(root, "web", "src", "views", "eval", "detail.vue"), "w", encoding="utf-8") as f:
            f.write(
                "<template><el-button>查看</el-button></template>\n"
                "<script>\n"
                "import { evalTask$get } from '@/api/evaluationApis'\n"
                "export default { methods: { load() { return evalTask$get(1) } } }\n"
                "</script>\n"
            )
        with open(os.path.join(root, "backend", "src", "main", "resources", "mapper", "kbevaltask_mysql.xml"), "w", encoding="utf-8") as f:
            f.write(
                "<mapper namespace='com.demo.EvalTaskMapper'>\n"
                "  <select id='list'>SELECT id, task_name FROM kb_eval_task</select>\n"
                "</mapper>\n"
            )
        with open(os.path.join(root, "backend", "src", "main", "java", "com", "demo", "EvalController.java"), "w", encoding="utf-8") as f:
            f.write(
                "package com.demo;\n"
                "@RestController\n@RequestMapping(\"/evaluation/task\")\n"
                "public class EvalController {\n"
                "  @PostMapping(\"/list\") public Object list() { return null; }\n"
                "  @PostMapping(\"/get\") public Object get() { return null; }\n"
                "}\n"
            )

        # 物化极简 codegraph.db
        import sqlite3
        cg_dir = os.path.join(root, ".codegraph")
        os.makedirs(cg_dir, exist_ok=True)
        conn = sqlite3.connect(os.path.join(cg_dir, "codegraph.db"))
        c = conn.cursor()
        c.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
        c.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT)")
        c.execute("INSERT INTO nodes VALUES ('r1', 'route', 'POST /evaluation/task/list', 'POST /evaluation/task/list', 'backend/src/main/java/com/demo/EvalController.java', 'java', 4, 4)")
        c.execute("INSERT INTO nodes VALUES ('r2', 'route', 'POST /evaluation/task/get', 'POST /evaluation/task/get', 'backend/src/main/java/com/demo/EvalController.java', 'java', 5, 5)")
        c.execute("INSERT INTO nodes VALUES ('m1', 'method', 'list', 'EvalController.list', 'backend/src/main/java/com/demo/EvalController.java', 'java', 4, 4)")
        c.execute("INSERT INTO edges (source, target, kind) VALUES ('r1', 'm1', 'calls')")
        c.execute("INSERT INTO edges (source, target, kind) VALUES ('r2', 'm1', 'calls')")
        conn.commit()
        conn.close()

    def test_evidence_gated_write_and_sha256_staleness_eviction(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._build_mini_repo(tmp)
            client_root = os.path.join(tmp, "web")
            store = ProjectMemoryStore(tmp, client_root)
            entry = ClientEntry(entry_id="1", entry_title="评测列表", route_path="/eval/index", component_path="src/views/eval/index.vue")
            asset = FeatureAsset(
                feature_name="评测列表",
                menu_path="/eval/index",
                api_endpoint="POST /evaluation/task/list",
                table_schemas=[TableSchemaEntity(table_name="kb_eval_task", source_anchor="kbevaltask_mysql.xml")],
                business_rules=[BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="index.vue:1", description="x")],
                test_cases=[TestCaseEntity(case_id="TC_1", type="POSITIVE", title="t", pre_condition="p", input_and_steps="s", expected_ui="u", expected_db="d")],
            )

            # 1. Critic FAIL 时绝不写入事实记忆，但记录 CRITIC_AUTO 教训
            fail_critic = CriticReport(passed=False, issues=["静态源码已实证存在以下关键字段，但生成的子用例规格中完全遗漏: 名称"])
            stats_fail = store.record_from_run(
                entry=entry, asset=asset, critic_report=fail_critic,
                observed_files={"src/api/evaluationApis.js", "kbevaltask_mysql.xml"},
                tool_queried_files={"src/api/evaluationApis.js"},
                unresolved_api_imports={}, backend_slices=[], registered_routes=[],
                raw_discoveries={
                    "api_mappings": [{"api_file": "src/api/evaluationApis.js", "func_name": "evalTask$list", "method": "POST", "path": "/evaluation/task/list"}],
                    "module_summaries": [{"file_path": "src/api/evaluationApis.js", "summary": "评测API"}],
                },
            )
            self.assertEqual(stats_fail["api_mappings"], 0)
            self.assertEqual(stats_fail["feedback_lessons"], 1)
            self.assertEqual(len(store.get_snapshot().api_mappings), 0)

            # 2. Critic PASS 且绑定真实文件才入库；未存在于磁盘的假文件/假符号被拦截
            pass_critic = CriticReport(passed=True)
            stats_ok = store.record_from_run(
                entry=entry, asset=asset, critic_report=pass_critic,
                observed_files={"src/api/evaluationApis.js", "kbevaltask_mysql.xml", "src/views/eval/index.vue"},
                tool_queried_files={"src/api/evaluationApis.js"},
                unresolved_api_imports={}, backend_slices=[], registered_routes=[],
                raw_discoveries={
                    "api_mappings": [
                        {"api_file": "src/api/evaluationApis.js", "func_name": "evalTask$list", "method": "POST", "path": "/evaluation/task/list"},
                        {"api_file": "src/api/fakeNotExist.js", "func_name": "x", "method": "POST", "path": "/a/b"},
                        {"api_file": "src/api/evaluationApis.js", "func_name": "ghostFn", "method": "POST", "path": "/a/b"},
                    ],
                    "module_summaries": [
                        {"file_path": "src/api/evaluationApis.js", "summary": "使用 post(path, data) 封装 /evaluation 接口"},
                        {"file_path": "src/api/missing.js", "summary": "应被拒绝"},
                    ],
                },
            )
            self.assertEqual(stats_ok["api_mappings"], 1)
            self.assertEqual(stats_ok["table_facts"], 1)
            self.assertEqual(stats_ok["module_summaries"], 1)
            self.assertEqual(len(store.lookup_api_mappings("src/api/evaluationApis.js", ["evalTask$list"])), 1)

            # 3. 源文件修改导致 SHA256 变化 -> 自动淘汰过期记忆
            api_file_abs = os.path.join(tmp, "web", "src", "api", "evaluationApis.js")
            with open(api_file_abs, "a", encoding="utf-8") as f:
                f.write("\n// modified\n")
            self.assertEqual(store.lookup_api_mappings("src/api/evaluationApis.js", ["evalTask$list"]), [])
            reloaded = ProjectMemoryStore(tmp, client_root)
            self.assertEqual(len(reloaded.get_snapshot().api_mappings), 0)
            self.assertEqual(len(reloaded.get_snapshot().module_summaries), 0)
            self.assertEqual(len(reloaded.get_snapshot().table_facts), 1)

    def test_fast_path_memory_reuse_across_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._build_mini_repo(tmp)
            # Cold Run: 评测列表页发现 post() 映射并产出真实 api_contracts
            cold_mock = _SeqMockProvider([
                {
                    "status": "NEED_CONTEXT",
                    "reasoning": "读取 evaluationApis.js",
                    "requests": [{"tool": "read_code_lines", "file_path": "src/api/evaluationApis.js", "start": 1, "end": 40}],
                },
                {
                    "status": "READY",
                    "feature_name": "评测列表",
                    "menu_path": "/eval/index",
                    "api_endpoint": "POST /evaluation/task/list",
                    "summary": "查询评测任务列表",
                    "api_contracts": [
                        {"endpoint": "POST /evaluation/task/list", "purpose": "列表查询", "grounding_type": "源码实证"}
                    ],
                    "table_schemas": [{"table_name": "kb_eval_task", "source_anchor": "kbevaltask_mysql.xml"}],
                    "business_rules": [
                        {"rule_id": "BR_1", "rule_type": "CALCULATION", "tier": "CLIENT_UI", "code_anchor": "evaluationApis.js:4", "description": "调用任务列表"}
                    ],
                    "test_cases": [
                        {"case_id": "TC_1", "type": "POSITIVE", "title": "查询列表", "pre_condition": "已登录", "input_and_steps": "点击查询", "expected_ui": "显示列表", "expected_db": "查询成功"}
                    ],
                },
            ])
            orch_cold = PipelineOrchestrator(
                project_root=tmp,
                model_provider=cold_mock,
                output_dir=os.path.join(tmp, "out_cold"),
                auto_index=False,
                use_memory=True,
                clear_memory=True,
            )
            orch_cold.run_pipeline(target_entry_id="/eval/index", workers=1)

            # 验证快环记忆已自动将 evalTask$list -> POST /evaluation/task/list 配对入库
            mem = orch_cold.memory_store.get_snapshot()
            self.assertTrue(any(m.func_name == "evalTask$list" and m.path == "/evaluation/task/list" for m in mem.api_mappings))

            # Warm Run: 下一次直接复用同一份 memory_store，_extract_and_slice 静态即可命中后端 EvalController!
            orch_warm = PipelineOrchestrator(
                project_root=tmp,
                model_provider=cold_mock,
                output_dir=os.path.join(tmp, "out_warm"),
                auto_index=False,
                use_memory=True,
            )
            entry_idx = ClientEntry(entry_id="1", entry_title="评测列表", route_path="/eval/index", component_path="src/views/eval/index.vue")
            _ui, calls, slices, anomalies, unresolved = orch_warm._extract_and_slice_full(entry_idx)
            self.assertTrue(any(c.path == "/evaluation/task/list" for c in calls))
            self.assertTrue(any(s.matched and "EvalController.java" in s.controller_file for s in slices))
            self.assertEqual(unresolved, {})
            self.assertNotIn("ANOMALY_PARTIAL_API_LOSS", {a.code for a in anomalies})

    def test_human_feedback_critic_promotion_budget_and_concurrency(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._build_mini_repo(tmp)
            client_root = os.path.join(tmp, "web")
            fb_path = os.path.join(tmp, ".codegraph", "human_feedback.md")
            os.makedirs(os.path.dirname(fb_path), exist_ok=True)
            with open(fb_path, "w", encoding="utf-8") as f:
                f.write(
                    "# 人工审阅规则\n"
                    "- [scope: /eval/] 评测任务删除前必须二次确认并校验运行中状态。\n"
                    "- [scope: /other/] 仅其他模块生效的规则不应注入评测页。\n"
                )

            store = ProjectMemoryStore(tmp, client_root)
            entry = ClientEntry(entry_id="1", entry_title="评测列表", route_path="/eval/index", component_path="src/views/eval/index.vue")
            asset = FeatureAsset(
                feature_name="评测列表",
                menu_path="/eval/index",
                api_endpoint="POST /evaluation/task/list",
                business_rules=[BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="index.vue:1", description="x")],
                test_cases=[TestCaseEntity(case_id="TC_1", type="POSITIVE", title="t", pre_condition="p", input_and_steps="s", expected_ui="u", expected_db="d")],
            )
            warn_critic = CriticReport(
                passed=True,
                warnings=["以下关键变更/认证接口未在用例描述中显式体现: POST /evaluation/task/save"],
            )
            # 1 次告警不晋升，第 2 次告警自动晋升
            store.record_from_run(entry, asset, warn_critic, {"src/views/eval/index.vue"}, set(), {}, [], [])
            ctx1 = store.format_context_for_prompt(entry, UIRules(), [], [], max_chars=2500)
            self.assertIn("评测任务删除前必须二次确认", ctx1)
            self.assertNotIn("仅其他模块生效", ctx1)
            self.assertNotIn("高频实证避坑经验", ctx1)

            store.record_from_run(entry, asset, warn_critic, {"src/views/eval/index.vue"}, set(), {}, [], [])
            ctx2 = store.format_context_for_prompt(entry, UIRules(), [], [], max_chars=2500)
            self.assertIn("高频实证避坑经验", ctx2)
            self.assertIn("每个核心写接口", ctx2)
            self.assertLessEqual(len(ctx2), 2500)

            # 并发读写压力验证 + human_feedback.md 未被篡改
            def _worker(i: int):
                store.record_from_run(
                    entry, asset, warn_critic, {"src/views/eval/index.vue"}, set(), {}, [], [],
                    raw_discoveries={"module_summaries": [{"file_path": "src/views/eval/index.vue", "summary": f"并发摘要 {i} " * 40}]}
                )
                return store.format_context_for_prompt(entry, UIRules(), [], [], max_chars=600)

            with ThreadPoolExecutor(max_workers=4) as ex:
                results = list(ex.map(_worker, range(8)))
            self.assertTrue(all(len(r) <= 600 for r in results))
            with open(fb_path, "r", encoding="utf-8") as f:
                self.assertIn("仅其他模块生效的规则不应注入评测页", f.read())

    def test_adaptive_investigator_decoupled_budgets_and_single_shot(self):
        with tempfile.TemporaryDirectory() as tmp:
            tk = LocalCodeGraphToolkit(tmp)
            tk.register_observed_file("index.vue")
            entry = ClientEntry(entry_id="1", entry_title="Demo", route_path="/demo", component_path="index.vue")

            good_ready = {
                "status": "READY",
                "feature_name": "Demo",
                "menu_path": "/demo",
                "api_endpoint": "无",
                "business_rules": [{"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "index.vue:1", "description": "r"}],
                "test_cases": [{"case_id": "TC_1", "type": "POSITIVE", "title": "t", "pre_condition": "p", "input_and_steps": "s", "expected_ui": "u", "expected_db": "d"}],
                "memory_discoveries": {"module_summaries": [{"file_path": "index.vue", "summary": "首页"}]},
            }

            # 1. 首轮早停 READY，且 memory_discoveries 不破坏 FeatureAsset 校验
            mock_early = _SeqMockProvider([good_ready])
            inv_early = AgenticInvestigator(mock_early, max_steps=5, max_critic_retries=1)
            asset_e, crit_e = inv_early.investigate_and_build("base", entry, tk, [], [], [], mode="full", source_corpus="")
            self.assertTrue(crit_e.passed)
            self.assertEqual(asset_e.agent_metadata["steps_taken"], 1)
            self.assertEqual(asset_e.agent_metadata["explore_steps"], 0)
            self.assertIn("module_summaries", asset_e.agent_metadata["memory_discoveries"])

            # 2. 耗尽探索步数后仍保留独立 Critic 修正机会（max_steps=2 -> explore=1, critic_retry=1）
            bad_ready = dict(good_ready)
            bad_ready["business_rules"] = [{"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "Ghost.java:1", "description": "假"}]
            mock_decoupled = _SeqMockProvider([
                {"status": "NEED_CONTEXT", "reasoning": "explore", "requests": [{"tool": "search_code", "keyword": "Demo", "scope": "all"}]},
                bad_ready,
                good_ready,
            ])
            inv_decoupled = AgenticInvestigator(mock_decoupled, max_steps=2, max_critic_retries=1)
            asset_d, crit_d = inv_decoupled.investigate_and_build("base", entry, tk, [], [], [], mode="full", source_corpus="")
            self.assertTrue(crit_d.passed)
            self.assertEqual(asset_d.agent_metadata["explore_steps"], 1)
            self.assertEqual(asset_d.agent_metadata["critic_retries"], 1)

            # 3. max_steps=1 严格保持单轮直出
            mock_one = _SeqMockProvider([bad_ready])
            inv_one = AgenticInvestigator(mock_one, max_steps=1, max_critic_retries=1)
            asset_o, crit_o = inv_one.investigate_and_build("base", entry, tk, [], [], [], mode="full", source_corpus="")
            self.assertFalse(crit_o.passed)
            self.assertEqual(asset_o.agent_metadata["steps_taken"], 1)

    def test_partial_api_loss_probe_and_inv06_telemetry_accuracy(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._build_mini_repo(tmp)
            client_root = os.path.join(tmp, "web")
            # 1. evaluationApis.js 自定义 post() 包装即使同组件混入 /common/ 也必须触发 ANOMALY_PARTIAL_API_LOSS
            with open(os.path.join(client_root, "src", "api", "common.js"), "w", encoding="utf-8") as f:
                f.write("import request from '@/utils/request'\nexport const workflowCall = (d) => request({ url: '/common/workflowCall', method: 'post', data: d })\n")
            with open(os.path.join(client_root, "src", "views", "eval", "index.vue"), "w", encoding="utf-8") as f:
                f.write(
                    "<script>\n"
                    "import { workflowCall } from '@/api/common'\n"
                    "import { evalTask$list } from '@/api/evaluationApis'\n"
                    "import type { TaskRow } from '@/api/evaluationApis'\n"
                    "export default {}\n"
                    "</script>\n"
                )
            va = VueAdapter()
            entry = ClientEntry(entry_id="1", entry_title="评测", route_path="/eval/index", component_path="src/views/eval/index.vue")
            calls, unresolved = va.extract_network_calls_with_unresolved(client_root, entry.component_path)
            self.assertTrue(any(c.path == "/common/workflowCall" for c in calls))
            self.assertIn("src/api/evaluationApis.js", unresolved)
            self.assertIn("evalTask$list", unresolved["src/api/evaluationApis.js"])
            self.assertNotIn("TaskRow", unresolved["src/api/evaluationApis.js"])

            sigs = AnomalyDetector.inspect(
                client_root=client_root,
                entry=entry,
                ui_rules=UIRules(),
                network_calls=calls,
                backend_slices=[],
                registered_routes=[],
                unresolved_api_imports=unresolved,
            )
            self.assertIn("ANOMALY_PARTIAL_API_LOSS", {s.code for s in sigs})

            # 2. INV-06 遥测不再把 Phase 0 observed_files 误报为热点，且识别 tool_calls 中的 file_path
            assets_path = os.path.join(tmp, "all_test_cases.json")
            with open(assets_path, "w", encoding="utf-8") as f:
                json.dump([
                    {
                        "feature_name": f"M{i}",
                        "agent_metadata": {
                            "steps_taken": 3,
                            "critic_passed": True,
                            "tool_calls_count": 2,
                            "observed_files": ["common.js", "AuditWebConfig.java", "src/api/evaluationApis.js"],
                            "tool_calls": [
                                "Step1:read_code_lines({'tool': 'read_code_lines', 'file_path': 'src/api/evaluationApis.js', 'start': 1, 'end': 40})"
                            ],
                        },
                    }
                    for i in range(4)
                ], f, ensure_ascii=False)
            tel = analyze_post_generation_telemetry(assets_path)
            hotspot_files = [h["file"] for h in tel["hotspots"]]
            self.assertEqual(hotspot_files, ["src/api/evaluationApis.js"])
            self.assertNotIn("common.js", hotspot_files)
            self.assertNotIn("AuditWebConfig.java", hotspot_files)
            self.assertEqual(tel["avg_steps_taken"], 3.0)

    def test_memory_models_preserve_defaults_on_missing_and_null(self):
        mem = ProjectMemoryData()
        self.assertEqual(mem.schema_version, "1.0")

        mem_null = ProjectMemoryData.model_validate({"schema_version": None, "api_mappings": None})
        self.assertEqual(mem_null.schema_version, "1.0")
        self.assertEqual(mem_null.api_mappings, [])

        fact = ApiMappingFact(api_file="src/api/a.js", path="/x")
        self.assertEqual(fact.func_name, "*")
        self.assertEqual(fact.method, "POST")
        self.assertEqual(fact.verified_by, "CRITIC_AND_SOURCE")
        self.assertEqual(fact.hit_count, 1)

        fact_null = ApiMappingFact.model_validate({
            "api_file": None,
            "path": "/x",
            "verified_by": None,
            "method": None,
            "hit_count": None,
        })
        self.assertEqual(fact_null.api_file, "")
        self.assertEqual(fact_null.verified_by, "CRITIC_AND_SOURCE")
        self.assertEqual(fact_null.method, "POST")
        self.assertEqual(fact_null.hit_count, 1)

        lesson = FeedbackLesson(lesson_id="L1", rule_text="r")
        self.assertEqual(lesson.source, "CRITIC_AUTO")
        self.assertEqual(lesson.scope, "*")
        self.assertEqual(lesson.hit_count, 1)


if __name__ == "__main__":
    unittest.main()
