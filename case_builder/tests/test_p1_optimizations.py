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
from case_builder.memory.store import ProjectMemoryStore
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
            ui_rules = UIRules(
                fields=[FieldSpec(label="订单类型", prop="orderType", widget_type="select", required=True, dict_code="UNRESOLVED_TYPE")]
            )
            stage1_resp = {
                "feature_name": "订单",
                "menu_path": "/order",
                "api_endpoint": "POST /sys/order/save",
                "sub_use_cases": [
                    {
                        "use_case_name": "新增订单",
                        "scene_type": "FORM",
                        "form_fields": [
                            {"label": "订单类型", "widget_type": "下拉框", "business_rule": "必填，可选值：普通订单、加急订单"}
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
                prefused_data_dictionary=ProjectAnalyzer.build_prefused_fields(ui_rules),
            )
            self.assertTrue(critic.passed)
            ProjectAnalyzer.enrich_deterministic_appendix(asset, ui_rules)
            # Critic 通过 prefused_data_dictionary 命中未解析字典枚举幻觉告警，且不篡改模型原始草稿
            self.assertTrue(any("UNRESOLVED_TYPE" in w for w in critic.warnings))
            self.assertTrue(any("MISSING_API_CONTRACT" == f.code for f in critic.findings))
            self.assertTrue(any("MISSING_TABLE_SCHEMA" == f.code for f in critic.findings))
            # Stage 2 Prompt 中已经包含字段字典与规则源码切片
            self.assertEqual(len(mock.prompts), 2)
            self.assertIn("POST /sys/order/save", mock.prompts[1])
            self.assertIn("orderType", mock.prompts[1])
            self.assertTrue(any(f.dict_code == "UNRESOLVED_TYPE" for f in asset.data_dictionary))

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

            store = ProjectMemoryStore(tmp, tmp, clear=True)
            entry = ClientEntry(entry_id="1", entry_title="订单列表", route_path="/order/index", component_path="src/views/order.vue")
            asset = FeatureAsset(
                feature_name="订单列表",
                menu_path="/order/index",
                api_endpoint="POST /order/task/list",
                api_contracts=[
                    # 真实：task/list 确实在 order$list 函数体内 -> 放行
                    ApiContractEntity(endpoint="POST /order/task/list", purpose="真实接口", grounding_type="源码实证"),
                    # 错配：task/get 在相邻函数 order$get 中，不在 order$list 内 -> 拦截
                    ApiContractEntity(endpoint="POST /order/task/get", purpose="错配接口", grounding_type="源码实证"),
                    # 幻觉：/order/ghost/remove 完全不在文件内 -> 拦截
                    ApiContractEntity(endpoint="POST /order/ghost/remove", purpose="幻觉接口", grounding_type="源码实证"),
                ],
                business_rules=[BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="order.vue:1", description="x")],
            )

            stats = store.record_from_run(
                entry=entry,
                asset=asset,
                critic_report=CriticReport(passed=True),
                observed_files={"src/api/order/index.js", "src/views/order.vue"},
                tool_queried_files={"src/api/order/index.js"},
                unresolved_api_imports={"src/api/order/index.js": ["order$list"]},
                backend_slices=[],
                registered_routes=[],
            )
            # 真实映射 order$list -> /order/task/list 与 order$get -> /order/task/get 入库，幻觉 /order/ghost/remove 被拦截
            self.assertEqual(stats["api_mappings"], 2)
            snap = store.get_snapshot()
            self.assertEqual(
                {(m.func_name, m.path) for m in snap.api_mappings},
                {("order$list", "/order/task/list"), ("order$get", "/order/task/get")},
            )
            # 显式验证函数体边界核验：task/get 在 order$get 内，绝不允许归属给 order$list
            with open(order_api, "r", encoding="utf-8") as f:
                order_src = f.read()
            self.assertTrue(store._verify_api_mapping_in_source(order_src, "order$list", "/order/task/list"))
            self.assertFalse(store._verify_api_mapping_in_source(order_src, "order$list", "/order/task/get"))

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

            self.assertEqual(len(res), 4)
            end_primary_max = max(events.index("end:/task/index"), events.index("end:/proj/index"))
            start_sub_min = min(events.index("start:/task/detail"), events.index("start:/task/edit"))
            self.assertLess(end_primary_max, start_sub_min, f"子页提前抢跑: {events}")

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
