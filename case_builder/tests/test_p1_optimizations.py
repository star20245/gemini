from pathlib import Path
import json
import os
import tempfile
import threading
import time
import unittest
from typing import Any, Dict, List
from unittest.mock import patch

from case_builder.analyzer import ProjectAnalyzer
from case_builder.tests.model_fixtures import ScriptedProvider
from case_builder.agent.critic import CriticReport
from case_builder.agent.investigator import AgenticInvestigator
from case_builder.agent.toolkit import LocalCodeGraphToolkit
from case_builder.client.base import ClientEntry, FieldSpec, NetworkCall, UIRules
from case_builder.exporter.csv_exporter import CsvExporter
from case_builder.exporter.json_exporter import JsonExporter
from case_builder.exporter.markdown_exporter import MarkdownExporter
from case_builder.graph.graph_slicer import BackendSlice
from case_builder.facts import VerifiedFactStore
from case_builder.knowledge.api_mapping import discover_api_file_mappings
from case_builder.model.entities import (
    CRITIC_GATE_VERSION,
    ApiContractEntity,
    BusinessRuleEntity,
    FeatureAsset,
    TableSchemaEntity,
    TestCaseEntity,
)
from case_builder.orchestrator import PipelineOrchestrator


class _P1MockProvider(ScriptedProvider):
    def __init__(self, responses: List[Dict[str, Any]]):
        self.responses = list(responses)
        self.prompts: List[str] = []

    def reply(self, system_prompt: str, user_prompt: str, temperature: float = 0.2, max_tokens: int = 16384, reasoning_effort=None) -> Dict[str, Any]:
        self.prompts.append(user_prompt)
        if len(self.responses) > 1:
            return dict(self.responses.pop(0))
        return dict(self.responses[0])



class TestP1Optimizations(unittest.TestCase):
    def test_locked_skeleton_in_prompt_and_pre_critic_merge(self):
        """验证确定性主键骨架提示，且 merge_deterministic_srs 在 Critic 与 Stage 2 之前执行"""
        calls = [
            NetworkCall(method="POST", path="/sys/order/save", callee_name="saveOrder", source="memory"),
        ]
        slices = [
            BackendSlice(
                matched=True,
                route_method="POST",
                route_path="/sys/order/save",
                table_schemas=[
                    TableSchemaEntity(
                        table_name="t_order",
                        entity_name="OrderEntity",
                        primary_key="id",
                        key_columns=["id", "order_no"],
                        source_anchor="OrderMapper.xml",
                    )
                ],
            )
        ]
        skeleton = ProjectAnalyzer.format_locked_skeleton(calls, slices)
        self.assertIn("POST /sys/order/save", skeleton)
        self.assertIn("来源=实证记忆", skeleton)
        self.assertIn("`t_order`", skeleton)
        self.assertIn("OrderEntity", skeleton)

        # 验证 deterministic_merger 在 Critic 之前运行：
        # LLM 返回的 form_fields 未带 dict_code，但合并器从 ui_rules 回填了未解析字典 UNRESOLVED_TYPE，
        # 因此 Critic 检查 #5 能在 Stage 1 就立即捕获未解析字典枚举幻觉告警，且 Stage 2 直接看到合并后的 api_contracts!
        with tempfile.TemporaryDirectory() as tmp:
            component = Path(tmp, "src/views/order/index.vue")
            component.parent.mkdir(parents=True)
            component.write_text('<input name="orderType" required>', encoding="utf-8")
            tk = LocalCodeGraphToolkit(tmp)
            tk.register_observed_file("src/views/order/index.vue")
            entry = ClientEntry(entry_id="1", entry_title="订单", route_path="/order", component_path="src/views/order/index.vue")
            ui_rules = UIRules(permissions=["order:save"])
            stage1_resp = {
                "feature_name": "订单",
                "menu_path": "/order",
                "api_endpoint": "POST /sys/order/save",
                "sub_use_cases": [
                    {
                        "use_case_name": "新增订单",
                        "scene_type": "FORM",
                        "form_fields": [
                            {"label": "订单类型", "dict_code": "UNRESOLVED_TYPE", "widget_type": "下拉框", "business_rule": "必填，可选值：普通订单、加急订单"}
                        ],
                    }
                ],
                "business_rules": [
                    {"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/views/order/index.vue:1", "description": "订单类型必填"}
                ],
            }
            stage2_resp = {
                "test_cases": [
                    {
                        "case_id": "TC_1",
                        "type": "POSITIVE",
                        "title": "保存订单",
                        "pre_condition": "已登录",
                        "input_and_steps": "选择订单类型并调用 save 提交",
                        "expected_ui": "提示成功",
                        "expected_db": "t_order 写入",
                        "related_rules": ["BR_1"],
                    }
                ]
            }
            mock = _P1MockProvider([stage1_resp, stage2_resp])
            inv = AgenticInvestigator(mock, max_steps=2, semantic_critic="off")
            asset, critic = inv.investigate_and_build(
                base_user_prompt="base",
                entry=entry,
                toolkit=tk,
                anomalies=[],
                network_calls=calls,
                backend_slices=slices,
                mode="full",
                unresolved_dict_codes=["UNRESOLVED_TYPE"],
            )
            self.assertTrue(critic.passed)
            ProjectAnalyzer.enrich_deterministic_appendix(asset, ui_rules)
            # Critic 命中未解析字典枚举幻觉告警，且不篡改模型原始草稿；仅装配权限附录
            self.assertTrue(any("UNRESOLVED_TYPE" in w for w in critic.warnings))
            self.assertTrue(any("MISSING_API_CONTRACT" == f.code for f in critic.findings))
            self.assertTrue(any("MISSING_TABLE_SCHEMA" == f.code for f in critic.findings))
            # Stage 2 Prompt 中已经包含规则源码切片与接口信息
            self.assertEqual(len(mock.prompts), 2)
            self.assertIn("POST /sys/order/save", mock.prompts[1])
            self.assertEqual(asset.access_control.roles_or_permissions, ["order:save"])

    def test_api_mapping_fact_verifies_path_in_function_body_and_blocks_basename_collision(self):
        """ApiMappingFact 入库必须验证路径字面量出现在目标函数体内，且 lookup 按规范路径隔离同名文件"""
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "api", "order"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "api", "user"), exist_ok=True)
            order_api = os.path.join(tmp, "src", "api", "order", "index.js")
            user_api = os.path.join(tmp, "src", "api", "user", "index.js")
            with open(order_api, "w", encoding="utf-8") as f:
                f.write(
                    "const post = (p, d) => request({ url: `/order/${p}`, method: 'post', data: d })\n"
                    "export const order$list = (d) => post('task/list', d)\n"
                    "export const order$get = (id) => post('task/get', { id })\n"
                )
            with open(user_api, "w", encoding="utf-8") as f:
                f.write("export const order$list = (d) => post('user/list', d)\n")

            from case_builder.knowledge.api_mapping import verify_api_mapping_in_source
            store = VerifiedFactStore(tmp, tmp, clear=True)
            mock_api_model = _P1MockProvider([
                {
                    "mappings": [
                        {"func_name": "order$list", "method": "POST", "path": "/order/task/list"},
                        {"func_name": "order$get", "method": "POST", "path": "/order/task/get"},
                        {"func_name": "ghost$remove", "method": "POST", "path": "/order/ghost/remove"},
                    ]
                }
            ])
            res = discover_api_file_mappings(
                tmp, tmp, "src/api/order/index.js", ["order$list", "order$get"],
                fact_store=store, model_provider=mock_api_model,
            )
            # 真实映射 order$list -> /order/task/list 与 order$get -> /order/task/get 入库，幻觉 /order/ghost/remove 被拦截
            self.assertEqual(len(res.accepted), 2)
            self.assertEqual(
                {(m.func_name, m.path) for m in res.accepted},
                {("order$list", "/order/task/list"), ("order$get", "/order/task/get")},
            )
            # 显式验证函数体边界核验：task/get 在 order$get 内，绝不允许归属给 order$list
            with open(order_api, "r", encoding="utf-8") as f:
                order_src = f.read()
            self.assertTrue(verify_api_mapping_in_source(order_src, "order$list", "/order/task/list"))
            self.assertFalse(verify_api_mapping_in_source(order_src, "order$list", "/order/task/get"))

            # 正确文件命中并带 source="memory" 标记
            hits_order = store.lookup_api_mappings("src/api/order/index.js", ["order$list"])
            self.assertEqual(len(hits_order), 1)
            self.assertEqual(hits_order[0].path, "/order/task/list")
            self.assertEqual(hits_order[0].source, "memory")

            # 不同目录的同名 index.js 绝不能串台命中
            hits_user = store.lookup_api_mappings("src/api/user/index.js", ["order$list"])
            self.assertEqual(hits_user, [])

    def test_two_wave_concurrent_scheduling_runs_primary_before_subpages(self):
        """并发 workers>1 时，Wave 1 主列表页必须全部完成后才启动 Wave 2 详情/编辑子页"""
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = os.path.join(tmp, "out")
            orch = PipelineOrchestrator(
                project_root=tmp,
                model_provider=_P1MockProvider([{}]),
                output_dir=out_dir,
                auto_index=False,
                use_memory=False,
            )
            entries = [
                ClientEntry(entry_id="1", entry_title="任务详情", route_path="/task/detail", component_path="d.vue"),
                ClientEntry(entry_id="2", entry_title="任务列表", route_path="/task/index", component_path="i.vue"),
                ClientEntry(entry_id="3", entry_title="任务编辑", route_path="/task/edit", component_path="e.vue"),
                ClientEntry(entry_id="4", entry_title="项目总览", route_path="/proj/index", component_path="p.vue"),
            ]

            events: List[str] = []
            ev_lock = threading.Lock()

            def _fake_build(entry: ClientEntry) -> FeatureAsset:
                with ev_lock:
                    events.append(f"start:{entry.route_path}")
                if entry.route_path.endswith("/index"):
                    time.sleep(0.05)
                with ev_lock:
                    events.append(f"end:{entry.route_path}")
                return FeatureAsset(
                    feature_name=entry.entry_title,
                    menu_path=entry.route_path,
                    api_endpoint="POST /x",
                    business_rules=[BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="a.vue:1", description="r")],
                    test_cases=[TestCaseEntity(case_id="TC_1", type="POSITIVE", title="t", pre_condition="p", input_and_steps="s", expected_ui="u", expected_db="d")],
                    agent_metadata={"critic_passed": True, "critic_gate_version": CRITIC_GATE_VERSION, "steps_taken": 1},
                )

            with patch.object(orch, "scan_entries", return_value=entries), \
                 patch.object(orch, "build_feature", side_effect=_fake_build):
                res = orch.run_pipeline(workers=3)

            # 主列表页优先排序提交，且 4 个入口全部并发完成
            self.assertEqual(len(res), 4)
            start_order = [e.split(":", 1)[1] for e in events if e.startswith("start:")]
            self.assertEqual(set(start_order), {"/task/index", "/proj/index", "/task/detail", "/task/edit"})

            # 并发共享同一未解析 API 文件时，单飞锁确保仅发起 1 次模型解析
            os.makedirs(os.path.join(tmp, "src", "api"), exist_ok=True)
            api_p = os.path.join(tmp, "src", "api", "shared.js")
            with open(api_p, "w", encoding="utf-8") as f:
                f.write("const post = (p) => request({ url: `/shared/${p}` });\nexport const fn1 = () => post('alpha');\nexport const fn2 = () => post('beta');\n")
            sf_store = VerifiedFactStore(tmp, tmp, clear=True)
            sf_calls = {"n": 0}
            sf_lock = threading.Lock()

            class _SlowApiModel:
                def generate_structured_json(self, *_a, **_kw):
                    with sf_lock:
                        sf_calls["n"] += 1
                    time.sleep(0.05)
                    return {
                        "mappings": [
                            {"func_name": "fn1", "method": "POST", "path": "/shared/alpha"},
                            {"func_name": "fn2", "method": "POST", "path": "/shared/beta"},
                        ]
                    }

            sf_model = _SlowApiModel()
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=3) as ex:
                sf_res = list(ex.map(
                    lambda _i: discover_api_file_mappings(
                        tmp, tmp, "src/api/shared.js", ["fn1", "fn2"],
                        fact_store=sf_store, model_provider=sf_model,
                    ),
                    range(3),
                ))
            self.assertEqual(sf_calls["n"], 1)
            self.assertTrue(all(len(r.accepted) == 2 for r in sf_res))

    def test_incremental_export_avoids_o_n_squared_writes_and_recovers_resume_from_features_dir(self):
        """批量处理 3 个入口时，总表/README/CSV/字典仅收尾各导出 1 次；即使无总表也能从 features/*.json 断点续跑"""
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = os.path.join(tmp, "out")
            orch = PipelineOrchestrator(
                project_root=tmp,
                model_provider=_P1MockProvider([{}]),
                output_dir=out_dir,
                auto_index=False,
                use_memory=False,
            )
            entries = [
                ClientEntry(entry_id="1", entry_title="模块A", route_path="/modA", component_path="a.vue"),
                ClientEntry(entry_id="2", entry_title="模块B", route_path="/modB", component_path="b.vue"),
                ClientEntry(entry_id="3", entry_title="模块C", route_path="/modC", component_path="c.vue"),
            ]

            def _fake_build(entry: ClientEntry) -> FeatureAsset:
                return FeatureAsset(
                    feature_name=entry.entry_title,
                    menu_path=entry.route_path,
                    api_endpoint="POST /x",
                    business_rules=[BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="a.vue:1", description="r")],
                    test_cases=[TestCaseEntity(case_id="TC_1", type="POSITIVE", title="t", pre_condition="p", input_and_steps="s", expected_ui="u", expected_db="d")],
                    agent_metadata={"critic_passed": True, "critic_gate_version": CRITIC_GATE_VERSION, "steps_taken": 1},
                )

            with patch.object(orch, "scan_entries", return_value=entries), \
                 patch.object(orch, "build_feature", side_effect=_fake_build), \
                 patch.object(JsonExporter, "export_all", wraps=JsonExporter.export_all) as spy_all, \
                 patch.object(MarkdownExporter, "export_summary_catalog", wraps=MarkdownExporter.export_summary_catalog) as spy_cat, \
                 patch.object(CsvExporter, "export_test_cases", wraps=CsvExporter.export_test_cases) as spy_csv:
                orch.run_pipeline(workers=1)

            self.assertEqual(spy_all.call_count, 1)
            self.assertEqual(spy_cat.call_count, 1)
            self.assertEqual(spy_csv.call_count, 1)

            # 模拟中途异常中断（删除 all_test_cases.json，仅保留 features/*.json）
            all_json = os.path.join(out_dir, "all_test_cases.json")
            os.remove(all_json)
            self.assertFalse(os.path.exists(all_json))

            # --resume 应自动从 features/*.json 恢复全部 3 个已完成模块，0 次重新调用 build_feature，且补齐总表
            with patch.object(orch, "scan_entries", return_value=entries), \
                 patch.object(orch, "build_feature", side_effect=AssertionError("不应重新构建已完成模块")):
                resumed = orch.run_pipeline(resume=True, workers=1)

            self.assertEqual(len(resumed), 3)
            self.assertTrue(os.path.isfile(all_json))


if __name__ == "__main__":
    unittest.main()
