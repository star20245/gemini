import json
import os
import tempfile
import unittest
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

from pydantic import BaseModel, Field

from case_builder.agent.critic import CriticReport, CriticValidator
from case_builder.agent.investigator import AgenticInvestigator
from case_builder.agent.loop import AgentLoop, GateResult, LoopConfig
from case_builder.agent.tool_registry import ToolRegistry, ToolSpec
from case_builder.agent.toolkit import LocalCodeGraphToolkit
from case_builder.client.base import ClientEntry
from case_builder.graph.graph_slicer import BackendSlice, CallTreeNode, GraphSlicer
from case_builder.memory.store import ProjectMemoryStore
from case_builder.model.entities import BusinessRuleEntity, FeatureAsset, TableSchemaEntity
from case_builder.model.provider import (
    IModelProvider,
    ToolCall,
    TurnResponse,
    UniversalOpenAICompatibleProvider,
)
from case_builder.orchestrator import PipelineOrchestrator


def _make_http_resp(message: Dict[str, Any], finish_reason: str = "stop"):
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        "choices": [{"finish_reason": finish_reason, "message": message}],
    }
    return resp


class _DummyArgs(BaseModel):
    q: str = Field(default="")


class _PartialOkOutput(BaseModel):
    feature_name: str
    items: List[str] = Field(default_factory=list)


class _DummyProvider(IModelProvider):
    def __init__(self, responses: List[Any]):
        self.responses = list(responses)
        self.calls = 0

    def complete(self, system_prompt: str, user_prompt: str, temperature: float = 0.2, max_tokens: int = 16384, reasoning_effort=None) -> str:
        return "{}"

    def complete_json(self, system_prompt: str, user_prompt: str, temperature: float = 0.2, max_tokens: int = 16384, reasoning_effort=None) -> Dict[str, Any]:
        self.calls += 1
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    def generate_feature_asset(self, system_prompt: str, user_prompt: str, reasoning_effort=None) -> FeatureAsset:
        return FeatureAsset.model_validate(self.complete_json(system_prompt, user_prompt))


class TestP0Hardening(unittest.TestCase):
    def test_json_fallback_keeps_system_prompt_prefix_stable_across_tool_choice_none(self):
        """JSON 降级模式下，末轮 tool_choice='none' 不得删掉 messages[0] 中的工具协议前缀，保护前缀 KV-Cache"""
        provider = UniversalOpenAICompatibleProvider("http://127.0.0.1:9999/v1", "k", "m", tool_mode="json")
        reg = ToolRegistry([ToolSpec(name="ping", description="ping", args_model=_DummyArgs, handler=lambda a: "pong")])
        tools_payload = reg.to_openai_tools()
        prompt_docs = reg.render_prompt_docs()

        sent_payloads: List[Dict[str, Any]] = []
        resps = [
            _make_http_resp({"role": "assistant", "content": json.dumps({"tool_calls": [{"name": "ping", "arguments": {"q": "1"}}]})}),
            _make_http_resp({"role": "assistant", "content": json.dumps({"feature_name": "ok"})}),
        ]

        def _fake_post(url, headers=None, json=None, timeout=None):
            sent_payloads.append(dict(json))
            return resps.pop(0)

        sess = MagicMock()
        sess.post.side_effect = _fake_post

        msgs = [
            {"role": "system", "content": "STATIC_SYSTEM"},
            {"role": "user", "content": "STATIC_USER"},
        ]
        with patch.object(provider, "_get_session", return_value=sess):
            provider.chat_turn(msgs, tools=tools_payload, tool_choice="auto", tool_prompt_docs=prompt_docs)
            provider.chat_turn(msgs, tools=tools_payload, tool_choice="none", tool_prompt_docs=prompt_docs)

        self.assertEqual(len(sent_payloads), 2)
        self.assertEqual(sent_payloads[0]["messages"][0], sent_payloads[1]["messages"][0])
        self.assertIn("统一 JSON 工具调用协议", sent_payloads[1]["messages"][0]["content"])

    def test_length_truncated_response_triggers_retry_instead_of_silent_json_repair(self):
        """finish_reason='length' 即使能被 json_repair 补全括号，也不得在非末轮静默放行，必须触发精简重试"""
        provider = UniversalOpenAICompatibleProvider("http://127.0.0.1:9999/v1", "k", "m", tool_mode="json")
        reg = ToolRegistry([])

        # Turn 1 被截断（json_repair 可以强行补全成 {"feature_name": "半截", "items": ["a"]}）
        truncated_raw = '{"feature_name": "半截", "items": ["a", "b'
        complete_raw = json.dumps({"feature_name": "完整资产", "items": ["a", "b", "c"]}, ensure_ascii=False)
        resps = [
            _make_http_resp({"role": "assistant", "content": truncated_raw}, finish_reason="length"),
            _make_http_resp({"role": "assistant", "content": complete_raw}, finish_reason="stop"),
        ]
        sess = MagicMock()
        sess.post.side_effect = lambda url, headers=None, json=None, timeout=None: resps.pop(0)

        loop = AgentLoop(
            model_provider=provider,
            tools=reg,
            final_schema=_PartialOkOutput,
            gate=lambda out, st: GateResult(passed=True),
            config=LoopConfig(max_tool_turns=0, max_gate_retries=1, max_total_turns=3),
        )
        with patch.object(provider, "_get_session", return_value=sess):
            res = loop.run("sys", "usr")

        self.assertEqual(res.steps_taken, 2)
        self.assertEqual(res.gate_retries, 1)
        self.assertEqual(res.gate_history[0]["stage"], "LENGTH_TRUNCATED")
        self.assertEqual(res.output.feature_name, "完整资产")
        self.assertEqual(res.output.items, ["a", "b", "c"])

        # complete_json 遇 finish_reason='length' 也会重试一次而非直接返回修补的残缺 JSON
        resps2 = [
            _make_http_resp({"role": "assistant", "content": truncated_raw}, finish_reason="length"),
            _make_http_resp({"role": "assistant", "content": complete_raw}, finish_reason="stop"),
        ]
        sess2 = MagicMock()
        sess2.post.side_effect = lambda url, headers=None, json=None, timeout=None: resps2.pop(0)
        with patch.object(provider, "_get_session", return_value=sess2):
            cj = provider.complete_json("sys", "usr")
        self.assertEqual(cj["feature_name"], "完整资产")

    def test_exhausted_loop_with_continuous_tool_calls_raises_runtime_error_not_assertion(self):
        """模型在工具禁用后持续违规请求工具直到最大步数，必须抛清晰 RuntimeError 而非裸 AssertionError"""
        reg = ToolRegistry([ToolSpec(name="ping", description="ping", args_model=_DummyArgs, handler=lambda a: "pong")])

        class _AlwaysToolProvider:
            def chat_turn(self, messages, tools=None, tool_choice=None, reasoning_effort=None, tool_prompt_docs=None):
                return TurnResponse(
                    tool_calls=[ToolCall(id="c1", name="ping", arguments={"q": "x"})],
                    raw_assistant_msg={"role": "assistant", "content": '{"tool_calls": [{"name": "ping", "arguments": {"q": "x"}}]}'},
                    protocol="json",
                )

        loop = AgentLoop(
            model_provider=_AlwaysToolProvider(),
            tools=reg,
            final_schema=_PartialOkOutput,
            gate=lambda out, st: GateResult(passed=True),
            config=LoopConfig(max_tool_turns=1, max_gate_retries=1, max_total_turns=3, raise_on_final_parse_error=True),
        )
        with self.assertRaises(RuntimeError) as ctx:
            loop.run("sys", "usr")
        self.assertIn("未产出合法终稿", str(ctx.exception))

    def test_backend_slice_table_schemas_typed_and_memory_table_fact_anti_rot(self):
        """BackendSlice.table_schemas 强类型化为 TableSchemaEntity，且写入 TableFact 绑定真实 mapper_file 与 SHA256 防腐化"""
        with tempfile.TemporaryDirectory() as tmp:
            mapper_dir = os.path.join(tmp, "resources", "mapper")
            os.makedirs(mapper_dir, exist_ok=True)
            mapper_abs = os.path.join(mapper_dir, "OrderMapper.xml")
            xml_v1 = (
                '<mapper namespace="com.demo.OrderDao">\n'
                '  <resultMap id="Base" type="com.demo.OrderEntity">\n'
                '    <id column="order_id" property="orderId"/>\n'
                '    <result column="order_no" property="orderNo"/>\n'
                '  </resultMap>\n'
                '  <select id="list">SELECT * FROM t_order</select>\n'
                '</mapper>\n'
            )
            with open(mapper_abs, "w", encoding="utf-8") as f:
                f.write(xml_v1)

            bslice = BackendSlice(
                matched=True,
                route_name="GET /order/list",
                route_method="GET",
                route_path="/order/list",
                controller_file="backend/OrderController.java",
                call_tree=[
                    CallTreeNode(
                        node_id="xml_1",
                        kind="sql_mapper",
                        name="OrderMapper.xml",
                        file_path="resources/mapper/OrderMapper.xml",
                        start_line=1,
                        end_line=10,
                        depth=2,
                        code_snippet=xml_v1,
                    )
                ],
            )
            GraphSlicer._extract_table_schemas(bslice)

            self.assertEqual(len(bslice.table_schemas), 1)
            self.assertIsInstance(bslice.table_schemas[0], TableSchemaEntity)
            # 同时支持属性访问与历史 dict 下标兼容
            self.assertEqual(bslice.table_schemas[0].table_name, "t_order")
            self.assertEqual(bslice.table_schemas[0]["source_anchor"], "resources/mapper/OrderMapper.xml")
            self.assertIn("order_no(orderNo)", bslice.table_schemas[0].key_columns)

            store = ProjectMemoryStore(tmp, tmp, clear=True)
            entry = ClientEntry(entry_id="1", entry_title="订单", route_path="/order", component_path="src/views/order.vue")
            asset = FeatureAsset(
                feature_name="订单",
                menu_path="/order",
                api_endpoint="GET /order/list",
                business_rules=[BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="BACKEND_SERVICE", code_anchor="OrderController.java:1", description="x")],
            )
            store.record_from_run(
                entry=entry,
                asset=asset,
                critic_report=CriticReport(passed=True),
                observed_files={"backend/OrderController.java", "resources/mapper/OrderMapper.xml"},
                tool_queried_files=set(),
                unresolved_api_imports={},
                backend_slices=[bslice],
                registered_routes=[],
            )
            snap = store.get_snapshot()
            self.assertEqual(len(snap.table_facts), 1)
            tf = snap.table_facts[0]
            self.assertEqual(tf.table_name, "t_order")
            self.assertEqual(tf.mapper_file, "resources/mapper/OrderMapper.xml")
            self.assertTrue(bool(tf.file_hash))
            self.assertIn("order_no(orderNo)", tf.key_columns)

            # 修改源码 XML 后，prune_stale 必须立刻淘汰该 TableFact（修复前因 mapper_file/file_hash 为空永不淘汰）
            with open(mapper_abs, "w", encoding="utf-8") as f:
                f.write(xml_v1 + "<!-- modified -->\n")
            pruned = store.prune_stale()
            self.assertEqual(pruned, 1)
            self.assertEqual(len(store.get_snapshot().table_facts), 0)

    def test_format_backend_slices_only_registers_prompt_included_files(self):
        """超过预算被裁掉或被过滤为 DTO 的后端文件，不得出现在 _format_backend_slices_with_files 的已展示集合中"""
        orch = PipelineOrchestrator.__new__(PipelineOrchestrator)
        orch.noise_backend_symbols = frozenset({"success"})
        orch.MAX_BACKEND_SLICE_CHARS = 400
        orch.MAX_SINGLE_SNIPPET_CHARS = 300

        bs = BackendSlice(
            matched=True,
            route_name="POST /demo/save",
            route_method="POST",
            route_path="/demo/save",
            controller_file="backend/DemoController.java",
            controller_line=10,
            call_tree=[
                CallTreeNode(
                    node_id="n0", kind="method", name="save",
                    file_path="backend/DemoController.java", start_line=10, end_line=30, depth=0,
                    code_snippet="public void save() {\n" + ("  validate();\n" * 18) + "}",
                ),
                CallTreeNode(
                    node_id="n_dto", kind="method", name="getName",
                    file_path="backend/dto/DemoDTO.java", start_line=1, end_line=5, depth=1,
                    code_snippet="public String getName() { return name; }",
                ),
                CallTreeNode(
                    node_id="n_clipped", kind="method", name="deepDaoSave",
                    file_path="backend/dao/ClippedDao.java", start_line=1, end_line=40, depth=3,
                    code_snippet="public void deepDaoSave() {\n" + ("  sql();\n" * 40) + "}",
                ),
            ],
        )
        text, included = orch._format_backend_slices_with_files([bs])
        self.assertIn("DemoController.java", text)
        self.assertIn("backend/DemoController.java", included)
        self.assertNotIn("backend/dto/DemoDTO.java", included)
        self.assertNotIn("backend/dao/ClippedDao.java", included)

    def test_critic_path_qualified_anchor_rejects_same_basename_wrong_dir(self):
        """带路径前缀的 code_anchor 必须匹配真实路径，不能被同名 index.vue 蒙混过关"""
        asset_fake = FeatureAsset(
            feature_name="部门",
            menu_path="/dept",
            api_endpoint="POST /dept/save",
            business_rules=[
                BusinessRuleEntity(
                    rule_id="BR_1",
                    rule_type="VALIDATION",
                    tier="CLIENT_UI",
                    code_anchor="src/views/other_module/index.vue:12",
                    description="引用了未观察目录下的同名文件",
                )
            ],
        )
        obs = {"src/views/dept/index.vue", "index.vue", "backend/DeptController.java", "DeptController.java"}
        rep_fake = CriticValidator.verify(asset_fake, obs, [], [], require_test_cases=False)
        self.assertFalse(rep_fake.passed)
        self.assertTrue(any("other_module/index.vue" in iss for iss in rep_fake.issues))

        # 真实路径与无路径的唯一文件名锚点仍正常放行
        asset_ok = FeatureAsset(
            feature_name="部门",
            menu_path="/dept",
            api_endpoint="POST /dept/save",
            business_rules=[
                BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="src/views/dept/index.vue:12", description="真实路径"),
                BusinessRuleEntity(rule_id="BR_2", rule_type="VALIDATION", tier="BACKEND_SERVICE", code_anchor="DeptController.java:20", description="无路径文件名"),
            ],
        )
        rep_ok = CriticValidator.verify(asset_ok, obs, [], [], require_test_cases=False)
        self.assertTrue(rep_ok.passed)

    def test_stage2_skips_on_stage1_critic_failure_and_exposes_stage2_exception(self):
        """Stage 1 未过 Critic 时跳过 Stage 2；Stage 2 异常不再被静默吞掉而是记录重试与暴露错误"""
        with tempfile.TemporaryDirectory() as tmp:
            tk = LocalCodeGraphToolkit(tmp)
            tk.register_observed_file("src/views/demo/index.vue")
            entry = ClientEntry(entry_id="1", entry_title="Demo", route_path="/demo", component_path="src/views/demo/index.vue")

            # 1. Stage 1 校验失败（假锚点）+ max_steps=1 -> 不应浪费调用跑 Stage 2
            bad_srs = {
                "feature_name": "Demo",
                "menu_path": "/demo",
                "api_endpoint": "POST /demo/save",
                "business_rules": [
                    {"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE", "code_anchor": "Ghost.java:1", "description": "假"}
                ],
            }
            mock_skip = _DummyProvider([bad_srs])
            asset_skip, crit_skip = AgenticInvestigator(mock_skip, max_steps=1).investigate_and_build(
                "prompt", entry, tk, [], [], [], mode="full"
            )
            self.assertFalse(crit_skip.passed)
            self.assertEqual(mock_skip.calls, 1)
            self.assertEqual(asset_skip.agent_metadata.get("stage2_skipped_reason"), "stage1_critic_failed")

            # 2. Stage 1 通过，但 Stage 2 两次抛异常 -> 必须暴露 stage2_error 且 critic_passed=False
            good_srs = {
                "feature_name": "Demo",
                "menu_path": "/demo",
                "api_endpoint": "POST /demo/save",
                "business_rules": [
                    {"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/views/demo/index.vue:1", "description": "有效规则"}
                ],
            }
            mock_err = _DummyProvider([good_srs, RuntimeError("gateway timeout"), RuntimeError("gateway timeout 2")])
            asset_err, crit_err = AgenticInvestigator(mock_err, max_steps=2).investigate_and_build(
                "prompt", entry, tk, [], [], [], mode="full"
            )
            self.assertFalse(crit_err.passed)
            self.assertEqual(mock_err.calls, 3)  # Stage 1 x1 + Stage 2 x2 retries
            self.assertIn("gateway timeout 2", asset_err.agent_metadata.get("stage2_error", ""))
            self.assertTrue(any("Stage 2 测试用例生成异常" in iss for iss in crit_err.issues))


if __name__ == "__main__":
    unittest.main()
