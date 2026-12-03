import json
import os
import tempfile
import unittest
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import requests
from pydantic import AliasChoices, BaseModel, Field

from case_builder.agent.investigator import AgenticInvestigator
from case_builder.agent.loop import AgentLoop, GateResult, LoopConfig
from case_builder.agent.tool_registry import ToolRegistry, ToolResult, ToolSpec
from case_builder.agent.toolkit import LocalCodeGraphToolkit
from case_builder.audit import AuditMetrics, AuditReport, RootCauseCluster
from case_builder.cli import build_parser
from case_builder.client.base import ClientEntry
from case_builder.model.provider import (
    ToolCall,
    TurnResponse,
    UniversalOpenAICompatibleProvider,
)


def _make_http_resp(message: Dict[str, Any], finish_reason: str = "stop", prompt_tokens: int = 10, completion_tokens: int = 5):
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
        "choices": [{"finish_reason": finish_reason, "message": message}],
    }
    return resp


class _EchoArgs(BaseModel):
    text: str = Field(..., description="回显文本", validation_alias=AliasChoices("text", "msg"))
    count: int = Field(default=1, description="重复次数")


class _SimpleOutput(BaseModel):
    answer: str


class TestToolRegistryAndProvider(unittest.TestCase):
    def test_tool_registry_schema_aliases_validation_and_truncation(self):
        reg = ToolRegistry([
            ToolSpec(
                name="echo",
                description="回显输入文本",
                args_model=_EchoArgs,
                handler=lambda a: a.text * a.count,
                max_output_chars=12,
            ),
        ])

        # 1. 声明中的参数类型、必填项和别名与运行时模型相同
        oa_tools = reg.to_openai_tools()
        self.assertEqual(len(oa_tools), 1)
        fn = oa_tools[0]["function"]
        self.assertEqual(fn["name"], "echo")
        self.assertEqual(fn["parameters"], _EchoArgs.model_json_schema())
        self.assertIn("text", fn["parameters"]["properties"])
        self.assertEqual(fn["parameters"]["required"], ["text"])

        # 2. 支持 JSON 字符串入参 + AliasChoices 别名归一 + 输出截断
        res_alias = reg.execute("echo", '{"msg": "abcd", "count": 5}')
        self.assertFalse(res_alias.is_error)
        self.assertEqual(res_alias.normalized_args, {"text": "abcd", "count": 5})
        self.assertTrue(res_alias.output.startswith("abcdabcdabcd"))
        self.assertIn("已截断", res_alias.output)

        # 3. 参数类型错误返回清晰可读的 ERROR 而不抛异常
        res_bad = reg.execute("echo", {"text": "ok", "count": "not_an_int"})
        self.assertTrue(res_bad.is_error)
        self.assertIn("参数校验失败", res_bad.output)

        # 4. 未知工具返回可用列表
        res_unknown = reg.execute("ghost_tool", {})
        self.assertTrue(res_unknown.is_error)
        self.assertIn("未知工具名", res_unknown.output)
        self.assertIn("echo", res_unknown.output)

    def test_parse_dict_preserves_mermaid_commas_inside_strings(self):
        # 修复前 re.sub(r',\s*([\]}])', r'\1', text) 会破坏字符串中的 `, ]`
        raw = json.dumps({"flow_mermaid": "flowchart LR\n  A[标签1, ] --> B[结束]"}, ensure_ascii=False)
        parsed, used_repair = UniversalOpenAICompatibleProvider._parse_dict_with_meta(raw)
        self.assertFalse(used_repair)
        self.assertEqual(parsed["flow_mermaid"], "flowchart LR\n  A[标签1, ] --> B[结束]")

    def test_native_tools_rejection_is_reported_once(self):
        provider = UniversalOpenAICompatibleProvider("http://127.0.0.1:9999/v1", "k", "m")
        reg = ToolRegistry([ToolSpec(name="echo", description="echo", args_model=_EchoArgs, handler=lambda a: a.text)])
        for status in (400, 422):
            with self.subTest(status=status):
                sess = MagicMock()
                sess.post.side_effect = requests.exceptions.HTTPError("tools unsupported", response=MagicMock(status_code=status))
                loop = AgentLoop(model_provider=provider, tools=reg, final_schema=_SimpleOutput,
                                 gate=lambda out, state: GateResult(passed=True),
                                 config=LoopConfig(max_total_turns=4, raise_on_final_parse_error=True))
                with patch.object(provider, "_get_session", return_value=sess), self.assertRaisesRegex(RuntimeError, str(status)):
                    loop.run("sys", "usr")
                self.assertEqual(sess.post.call_count, 1)

    def test_incomplete_or_duplicate_native_calls_are_rejected_as_a_batch(self):
        provider = UniversalOpenAICompatibleProvider("http://local/v1", "k", "m")
        fn = {"name": "read", "arguments": "{}"}
        valid = {"id": "one", "type": "function", "function": fn}
        for calls, truncated in (([valid], True), ([valid, valid], False), ([{"function": fn}], False)):
            with self.subTest(calls=calls, truncated=truncated), self.assertRaises(ValueError):
                provider._message_to_native_turn({"content": "", "tool_calls": calls}, truncated)


class TestUnifiedAgentLoop(unittest.TestCase):
    def test_native_messages_kv_prefix_and_critic_sees_previous_draft(self):
        """验证多轮 messages 保留完整草稿与 tool_call 历史，且前 2 条静态前缀字节不变"""
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "store"), exist_ok=True)
            with open(os.path.join(tmp, "src", "store", "user.js"), "w", encoding="utf-8") as f:
                f.write("export const Login = () => request({ url: '/doLogin.do', method: 'post' })\n")

            tk = LocalCodeGraphToolkit(tmp)
            tk.register_observed_file("src/views/Login.vue")
            entry = ClientEntry(entry_id="1", entry_title="Login", route_path="/", component_path="src/views/Login.vue")

            provider = UniversalOpenAICompatibleProvider("http://127.0.0.1:9999/v1", "k", "m")
            sent_payloads: List[Dict[str, Any]] = []
            mock_resps = [
                # Turn 1: 原生 tool_calls
                _make_http_resp({
                    "role": "assistant",
                    "content": "查找登录接口",
                    "tool_calls": [{
                        "id": "call_login_1",
                        "type": "function",
                        "function": {"name": "search_code", "arguments": '{"keyword": "/doLogin.do", "scope": "all"}'},
                    }],
                }),
                # Turn 2: 交出草稿（含假锚点 -> Critic 驳回）
                _make_http_resp({
                    "role": "assistant",
                    "content": json.dumps({
                        "feature_name": "登录",
                        "menu_path": "/",
                        "api_endpoint": "POST /doLogin.do",
                        "business_rules": [
                            {"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "Ghost.java:9", "description": "假锚点"}
                        ],
                        "test_cases": [
                            {"case_id": "TC_1", "type": "POSITIVE", "title": "登录", "pre_condition": "无", "input_and_steps": "提交", "expected_ui": "成功", "expected_db": "成功"}
                        ],
                    }, ensure_ascii=False),
                }),
                # Turn 3: 看到自己草稿 + Critic 意见后局部修正
                _make_http_resp({
                    "role": "assistant",
                    "content": json.dumps({
                        "feature_name": "登录",
                        "menu_path": "/",
                        "api_endpoint": "POST /doLogin.do",
                        "business_rules": [
                            {"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/store/user.js:1", "description": "调用 /doLogin.do"}
                        ],
                        "test_cases": [
                            {"case_id": "TC_1", "type": "POSITIVE", "title": "登录", "pre_condition": "无", "input_and_steps": "提交", "expected_ui": "成功", "expected_db": "成功"}
                        ],
                    }, ensure_ascii=False),
                }),
            ]

            def _fake_post(url, headers=None, json=None, timeout=None):
                # 深拷贝记录发送时刻的 messages 快照
                sent_payloads.append(json_loads_copy(json))
                return mock_resps.pop(0)

            def json_loads_copy(obj):
                return json.loads(json.dumps(obj, ensure_ascii=False))

            sess = MagicMock()
            sess.post.side_effect = _fake_post

            inv = AgenticInvestigator(provider, max_steps=4, max_critic_retries=1, semantic_critic="off", adaptive_explore=False)
            with patch.object(provider, "_get_session", return_value=sess):
                asset, critic = inv.investigate_and_build("BASE_STATIC_SLICE", entry, tk, [], [], [])

            self.assertTrue(critic.passed)
            self.assertEqual(asset.agent_metadata["tool_protocol"], "native")
            self.assertEqual(asset.agent_metadata["steps_taken"], 3)
            self.assertEqual(asset.agent_metadata["explore_steps"], 1)
            self.assertEqual(asset.agent_metadata["critic_retries"], 1)

            # 1. KV-Cache 前缀验证：3 轮的 messages[0] 与 messages[1] 完全一致
            for p in sent_payloads[1:]:
                self.assertEqual(p["messages"][0], sent_payloads[0]["messages"][0])
                self.assertEqual(p["messages"][1], sent_payloads[0]["messages"][1])

            # 2. Turn 2 收到标准 assistant(tool_calls) + role=tool
            t2_msgs = sent_payloads[1]["messages"]
            self.assertEqual(t2_msgs[2]["role"], "assistant")
            self.assertEqual(t2_msgs[2]["tool_calls"][0]["id"], "call_login_1")
            self.assertEqual(t2_msgs[3]["role"], "tool")
            self.assertEqual(t2_msgs[3]["tool_call_id"], "call_login_1")
            self.assertIn("src/store/user.js", t2_msgs[3]["content"])

            # 3. Turn 3 收到 Turn 2 的草稿 assistant 消息 + Critic 驳回 user 消息；
            #    因驳回为 UNOBSERVED_ANCHOR（可工具补查）且探索预算未耗尽，tool_choice 保持 "auto" 允许模型按 Critic 建议查证
            t3_msgs = sent_payloads[2]["messages"]
            self.assertEqual(t3_msgs[4]["role"], "assistant")
            self.assertIn("Ghost.java:9", t3_msgs[4]["content"])
            self.assertEqual(t3_msgs[5]["role"], "user")
            self.assertIn("Ghost.java", t3_msgs[5]["content"])
            self.assertEqual(sent_payloads[2].get("tool_choice"), "auto")

    def test_parallel_safe_tools_execute_concurrently_and_preserve_order(self):
        """parallel_safe=True 的多工具批处理应并发执行并按原序回填 role=tool 消息"""
        import threading
        import time

        active = 0
        max_active = 0
        lock = threading.Lock()

        def _slow_read(a: _EchoArgs) -> str:
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return f"RES:{a.text}"

        reg = ToolRegistry([
            ToolSpec(name="slow_read", description="read", args_model=_EchoArgs, handler=_slow_read, parallel_safe=True),
        ])

        recorded_msgs: List[List[Dict[str, Any]]] = []

        class _ParallelMockProvider:
            def __init__(self):
                self.turn = 0

            def chat_turn(self, messages, tools=None, tool_choice=None, reasoning_effort=None, *, response_schema=None):
                recorded_msgs.append(json.loads(json.dumps(messages, ensure_ascii=False)))
                self.turn += 1
                if self.turn == 1:
                    return TurnResponse(
                        tool_calls=[
                            ToolCall(id="c1", name="slow_read", arguments={"text": "first"}),
                            ToolCall(id="c2", name="slow_read", arguments={"text": "second"}),
                            ToolCall(id="c3", name="slow_read", arguments={"text": "third"}),
                        ],
                        raw_assistant_msg={
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {"id": "c1", "type": "function", "function": {"name": "slow_read", "arguments": '{"text":"first"}'}},
                                {"id": "c2", "type": "function", "function": {"name": "slow_read", "arguments": '{"text":"second"}'}},
                                {"id": "c3", "type": "function", "function": {"name": "slow_read", "arguments": '{"text":"third"}'}},
                            ],
                        },
                        protocol="native",
                    )
                return TurnResponse(
                    parsed_dict={"answer": "done"},
                    raw_assistant_msg={"role": "assistant", "content": '{"answer":"done"}'},
                    protocol="native",
                )

        loop = AgentLoop(
            model_provider=_ParallelMockProvider(),
            tools=reg,
            final_schema=_SimpleOutput,
            gate=lambda _out, _st: GateResult(passed=True),
            config=LoopConfig(max_tool_turns=2, max_total_turns=3, max_calls_per_turn=4),
        )
        res = loop.run("sys", "usr")
        self.assertEqual(res.output.answer, "done")
        self.assertGreaterEqual(max_active, 2)
        tool_msgs = [m for m in recorded_msgs[1] if m.get("role") == "tool"]
        self.assertEqual([m["tool_call_id"] for m in tool_msgs], ["c1", "c2", "c3"])
        self.assertEqual([m["content"] for m in tool_msgs], ["RES:first", "RES:second", "RES:third"])

    def test_llm_base_model_protects_feature_asset_from_null_fields(self):
        """FeatureAsset 与 SubUseCaseSpec 在 LLM 返回显式 null 集合/字符串字段时不崩溃"""
        from case_builder.model.entities import FeatureAsset

        asset = FeatureAsset.model_validate({
            "feature_name": "订单",
            "menu_path": "/order",
            "api_endpoint": None,
            "summary": None,
            "sub_use_cases": None,
            "business_rules": None,
            "test_cases": None,
            "table_schemas": [
                {"table_name": "t_order", "key_columns": ["id", None, "order_no"], "constraints": None}
            ],
        })
        self.assertEqual(asset.api_endpoint, "")
        self.assertEqual(asset.sub_use_cases, [])
        self.assertEqual(asset.business_rules, [])
        self.assertEqual(asset.table_schemas[0].key_columns, ["id", "order_no"])
        self.assertEqual(asset.table_schemas[0].constraints, "")

    def test_native_stop_batch_and_call_cap_preserve_tool_call_id_pairing(self):
        """原生模式下 stop_batch 短路与单轮上限截断，不得执行后续工具且必须补齐对应 tool_call_id 响应"""
        executed: List[str] = []

        def _first(_a):
            executed.append("first")
            return ToolResult(output="RED FAIL", stop_batch=True, stop_batch_reason="验红未通过")

        def _second(_a):
            executed.append("second")
            return "SHOULD_NOT_RUN"

        reg = ToolRegistry([
            ToolSpec(name="first", description="1", args_model=_EchoArgs, handler=_first),
            ToolSpec(name="second", description="2", args_model=_EchoArgs, handler=_second),
        ])

        recorded_msgs: List[List[Dict[str, Any]]] = []

        class _NativeMockProvider:
            def __init__(self):
                self.turn = 0

            def chat_turn(self, messages, tools=None, tool_choice=None, reasoning_effort=None, *, response_schema=None):
                recorded_msgs.append(json.loads(json.dumps(messages, ensure_ascii=False)))
                self.turn += 1
                if self.turn == 1:
                    return TurnResponse(
                        content="",
                        tool_calls=[
                            ToolCall(id="c1", name="first", arguments={"text": "a"}),
                            ToolCall(id="c2", name="second", arguments={"text": "b"}),
                        ],
                        raw_assistant_msg={
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {"id": "c1", "type": "function", "function": {"name": "first", "arguments": '{"text":"a"}'}},
                                {"id": "c2", "type": "function", "function": {"name": "second", "arguments": '{"text":"b"}'}},
                            ],
                        },
                        protocol="native",
                    )
                return TurnResponse(
                    content='{"answer": "ok"}',
                    parsed_dict={"answer": "ok"},
                    raw_assistant_msg={"role": "assistant", "content": '{"answer": "ok"}'},
                    protocol="native",
                )

        loop = AgentLoop(
            model_provider=_NativeMockProvider(),
            tools=reg,
            final_schema=_SimpleOutput,
            gate=lambda _out, _st: GateResult(passed=True),
            config=LoopConfig(max_tool_turns=3, max_total_turns=4),
        )
        res = loop.run("sys", "usr")
        self.assertEqual(res.output.answer, "ok")
        self.assertEqual(executed, ["first"])

        # Turn 2 的 messages 必须同时拥有 c1 与 c2 的 role=tool 响应
        t2_tool_msgs = [m for m in recorded_msgs[1] if m.get("role") == "tool"]
        self.assertEqual([m["tool_call_id"] for m in t2_tool_msgs], ["c1", "c2"])
        self.assertIn("安全短路", t2_tool_msgs[1]["content"])

    def test_exhausted_tool_budget_intercepts_stubborn_tool_call_without_wasting_gate_retry(self):
        """探索步数耗尽后若模型仍尝试调工具，必须显式拦截而不误入 Schema 校验消耗门禁重试配额"""
        reg = ToolRegistry([
            ToolSpec(name="echo", description="echo", args_model=_EchoArgs, handler=lambda a: f"ECHO:{a.text}"),
        ])

        class _StubbornProvider:
            def __init__(self):
                self.n = 0

            def chat_turn(self, messages, tools=None, tool_choice=None, reasoning_effort=None, *, response_schema=None):
                self.n += 1
                if self.n in (1, 2):
                    return TurnResponse(
                        tool_calls=[ToolCall(id=f"c{self.n}", name="echo", arguments={"text": f"t{self.n}"})],
                        raw_assistant_msg={"role": "assistant", "content": f"call {self.n}"},
                        protocol="native",
                    )
                return TurnResponse(
                    parsed_dict={"answer": "final"},
                    raw_assistant_msg={"role": "assistant", "content": '{"answer": "final"}'},
                    protocol="native",
                )

        loop = AgentLoop(
            model_provider=_StubbornProvider(),
            tools=reg,
            final_schema=_SimpleOutput,
            gate=lambda _out, _st: GateResult(passed=True),
            config=LoopConfig(max_tool_turns=1, max_gate_retries=1, max_total_turns=4),
        )
        res = loop.run("sys", "usr")
        self.assertEqual(res.output.answer, "final")
        self.assertEqual(res.tool_turns, 1)
        self.assertEqual(res.gate_retries, 0)
        self.assertEqual(res.steps_taken, 3)

    def test_append_only_tool_budget_preserves_kv_prefix_without_mutating_history(self):
        """超过历史工具字符预算时，仅对新增工具输出做紧凑截断，绝不回溯修改旧消息以保护 KV-Cache"""
        reg = ToolRegistry([
            ToolSpec(name="echo", description="echo", args_model=_EchoArgs, handler=lambda a: a.text * 500),
        ])

        recorded_msgs: List[List[Dict[str, Any]]] = []

        class _ManyToolsProvider:
            def __init__(self):
                self.n = 0

            def chat_turn(self, messages, tools=None, tool_choice=None, reasoning_effort=None, *, response_schema=None):
                recorded_msgs.append(json.loads(json.dumps(messages, ensure_ascii=False)))
                self.n += 1
                if self.n <= 3:
                    return TurnResponse(
                        tool_calls=[ToolCall(id=f"c{self.n}", name="echo", arguments={"text": str(self.n)})],
                        raw_assistant_msg={
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [{"id": f"c{self.n}", "type": "function", "function": {"name": "echo", "arguments": f'{{"text":"{self.n}"}}'}}],
                        },
                        protocol="native",
                    )
                return TurnResponse(
                    parsed_dict={"answer": "compacted"},
                    raw_assistant_msg={"role": "assistant", "content": '{"answer": "compacted"}'},
                    protocol="native",
                )

        loop = AgentLoop(
            model_provider=_ManyToolsProvider(),
            tools=reg,
            final_schema=_SimpleOutput,
            gate=lambda _out, _st: GateResult(passed=True),
            config=LoopConfig(
                max_tool_turns=4,
                max_total_turns=5,
                max_history_tool_chars=600,
                soft_tool_output_chars=120,
            ),
        )
        res = loop.run("STATIC_SYS", "STATIC_USR")
        self.assertEqual(res.output.answer, "compacted")
        self.assertEqual(res.messages[0]["content"], "STATIC_SYS")
        self.assertEqual(res.messages[1]["content"], "STATIC_USR")
        tool_msgs = [m for m in res.messages if m.get("role") == "tool"]
        self.assertEqual(len(tool_msgs), 3)
        # 第 1、2 轮的旧消息字节完全保留，未被原地覆写
        self.assertEqual(len(tool_msgs[0]["content"]), 500)
        self.assertEqual(len(tool_msgs[1]["content"]), 500)
        self.assertEqual(recorded_msgs[1][3], recorded_msgs[3][3])
        # 第 3 轮超出预算后，仅新输出被紧凑截断
        self.assertIn("已达历史工具字符预算", tool_msgs[2]["content"])

    def test_stage2_reuses_stage1_messages_prefix_and_falls_back_when_oversized(self):
        """Stage 2 应字节级复用 Stage 1 messages 前缀命中 KV-Cache，超限时降级独立摘要"""
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "views"), exist_ok=True)
            with open(os.path.join(tmp, "src", "views", "Order.vue"), "w", encoding="utf-8") as f:
                f.write("<template><div>Order</div></template>\n")

            tk = LocalCodeGraphToolkit(tmp)
            tk.register_observed_file("src/views/Order.vue")
            entry = ClientEntry(entry_id="1", entry_title="订单", route_path="/order", component_path="src/views/Order.vue")

            sent_payloads: List[Dict[str, Any]] = []
            srs_json = {
                "feature_name": "订单",
                "menu_path": "/order",
                "api_endpoint": "POST /order/save",
                "business_rules": [{
                    "rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI",
                    "code_anchor": "src/views/Order.vue:1", "description": "订单校验",
                }],
            }
            tc_json = {
                "test_cases": [{
                    "case_id": "TC_001", "type": "POSITIVE", "title": "提交订单",
                    "pre_condition": "已登录", "input_and_steps": "点击保存",
                    "expected_ui": "提示成功", "expected_db": "写入订单表", "related_rules": ["BR_001"],
                }]
            }

            provider = UniversalOpenAICompatibleProvider("http://127.0.0.1:9999/v1", "k", "m")
            resps = [
                _make_http_resp({"role": "assistant", "content": json.dumps(srs_json, ensure_ascii=False)}),
                _make_http_resp({"role": "assistant", "content": json.dumps(tc_json, ensure_ascii=False)}),
            ]

            def _fake_post(_url, headers=None, json=None, timeout=None):
                sent_payloads.append(_copy(json))
                return resps.pop(0)

            import json as _j
            _copy = lambda obj: _j.loads(_j.dumps(obj, ensure_ascii=False))

            sess = MagicMock()
            sess.post.side_effect = _fake_post
            inv = AgenticInvestigator(provider, max_steps=1, semantic_critic="off")
            with patch.object(provider, "_get_session", return_value=sess):
                asset, rep = inv.investigate_and_build("BASE_PROMPT", entry, tk, [], [], [], mode="full")

            self.assertTrue(rep.passed)
            self.assertTrue(asset.agent_metadata.get("stage2_shared_prefix"))
            self.assertEqual(len(sent_payloads), 2)
            s1_msgs = sent_payloads[0]["messages"]
            s2_msgs = sent_payloads[1]["messages"]
            # Stage 2 的前缀与 Stage 1 的 [system, user] 字节级一致，且附带 Stage 1 assistant 终稿 + Stage 2 指令
            self.assertEqual(s2_msgs[:2], s1_msgs)
            self.assertEqual(s2_msgs[2]["role"], "assistant")
            self.assertEqual(s2_msgs[3]["role"], "user")
            self.assertIn("阶段二任务", s2_msgs[3]["content"])
            self.assertNotIn("tools", sent_payloads[1])
            self.assertIn("response_format", sent_payloads[1])

            # 2. 超出 STAGE2_SHARED_PREFIX_MAX_CHARS 时自动降级到独立摘要会话
            sent_fallback: List[Dict[str, Any]] = []
            resps_fb = [
                _make_http_resp({"role": "assistant", "content": json.dumps(srs_json, ensure_ascii=False)}),
                _make_http_resp({"role": "assistant", "content": json.dumps(tc_json, ensure_ascii=False)}),
            ]

            def _fake_post_fb(_url, headers=None, json=None, timeout=None):
                sent_fallback.append(_copy(json))
                return resps_fb.pop(0)

            sess_fb = MagicMock()
            sess_fb.post.side_effect = _fake_post_fb
            with patch.object(provider, "_get_session", return_value=sess_fb), \
                 patch.object(AgenticInvestigator, "STAGE2_SHARED_PREFIX_MAX_CHARS", 10):
                asset_fb, rep_fb = inv.investigate_and_build("BASE_PROMPT", entry, tk, [], [], [], mode="full")

            self.assertTrue(rep_fb.passed)
            self.assertFalse(asset_fb.agent_metadata.get("stage2_shared_prefix"))
            self.assertEqual(len(sent_fallback[1]["messages"]), 2)
            self.assertIn("资深测试架构师", sent_fallback[1]["messages"][0]["content"])

    def test_explore_prose_wrapup_transitions_smoothly_to_response_schema_without_penalty(self):
        """探索轮（无 response_schema）返回自然语言总结时，应平滑切换至终稿 Schema 轮且不扣门禁配额"""
        reg = ToolRegistry([
            ToolSpec(name="echo", description="echo", args_model=_EchoArgs, handler=lambda a: a.text),
        ])
        seen_schemas: List[Any] = []
        seen_tools: List[bool] = []

        class _ProseWrapupProvider:
            def __init__(self):
                self.n = 0

            def chat_turn(self, messages, tools=None, tool_choice=None, reasoning_effort=None, *, response_schema=None):
                seen_tools.append(bool(tools))
                seen_schemas.append(response_schema)
                self.n += 1
                if self.n == 1:
                    return TurnResponse(
                        content="探索已完成，准备撰写最终 JSON。",
                        parsed_dict=None,
                        raw_assistant_msg={"role": "assistant", "content": "探索已完成，准备撰写最终 JSON。"},
                    )
                return TurnResponse(
                    content='{"answer": "ok"}',
                    parsed_dict={"answer": "ok"},
                    raw_assistant_msg={"role": "assistant", "content": '{"answer": "ok"}'},
                )

        loop = AgentLoop(
            model_provider=_ProseWrapupProvider(),
            tools=reg,
            final_schema=_SimpleOutput,
            gate=lambda _out, _st: GateResult(passed=True),
            config=LoopConfig(max_tool_turns=3, max_gate_retries=1, max_total_turns=4),
        )
        res = loop.run("sys", "usr")
        self.assertEqual(res.output.answer, "ok")
        self.assertEqual(res.gate_retries, 0)
        self.assertEqual(res.gate_history, [])
        self.assertEqual(seen_tools, [True, False])
        self.assertEqual(seen_schemas, [None, _SimpleOutput])

    def test_pipeline_config_and_entry_evidence_bundle_roundtrip(self):
        """PipelineConfig 与 EntryEvidenceBundle 可驱动 PipelineOrchestrator 完整构建"""
        from case_builder.config import PipelineConfig
        from case_builder.orchestrator import PipelineOrchestrator

        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "router"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "cfg"), exist_ok=True)
            with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as f:
                f.write("{}")
            with open(os.path.join(tmp, "src", "router", "index.js"), "w", encoding="utf-8") as f:
                f.write("export default [{ path: '/cfg', meta: { title: '配置' }, component: () => import('@/views/cfg/index.vue') }]\n")
            with open(os.path.join(tmp, "src", "views", "cfg", "index.vue"), "w", encoding="utf-8") as f:
                f.write("<template><div>cfg</div></template>\n")

            class _OneTurnProvider:
                def chat_turn(self, messages, tools=None, tool_choice=None, reasoning_effort=None, *, response_schema=None):
                    c = json.dumps({
                        "feature_name": "配置",
                        "menu_path": "/cfg",
                        "api_endpoint": "无",
                        "business_rules": [{
                            "rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI",
                            "code_anchor": "src/views/cfg/index.vue:1", "description": "展示配置页",
                        }],
                    }, ensure_ascii=False)
                    return TurnResponse(content=c, parsed_dict=json.loads(c), raw_assistant_msg={"role": "assistant", "content": c})

            cfg = PipelineConfig(
                project_root=tmp,
                client_dir=tmp,
                auto_index=False,
                mode="srs",
                max_steps=1,
                use_memory=False,
                verify_sql_dicts=False,
                semantic_critic="off",
            )
            orch = PipelineOrchestrator(config=cfg, model_provider=_OneTurnProvider())
            assets = orch.run_pipeline(workers=1)
            self.assertEqual(len(assets), 1)
            self.assertEqual(assets[0].feature_name, "配置")
            self.assertTrue(assets[0].agent_metadata["critic_passed"])

    def test_cli_retires_tool_mode_and_heal_subcommand(self):
        parser = build_parser()
        parsed = parser.parse_args(["build", "--entry", "x"])
        self.assertFalse(hasattr(parsed, "tool_mode"))
        with self.assertRaises(SystemExit):
            parser.parse_args(["heal", "--audit", "a.json"])

    def test_ready_to_draft_and_effort_for_phase_transition_without_penalty(self):
        from case_builder.agent.loop import AgentLoop, GateResult, LoopConfig, LoopPhase, READY_TO_DRAFT_TOOL
        from case_builder.agent.tool_registry import ToolRegistry, ToolSpec
        from pydantic import BaseModel

        class _Out(BaseModel):
            ok: bool

        reg = ToolRegistry([
            ToolSpec(name="echo", description="echo", args_model=_EchoArgs, handler=lambda a: a.text),
        ])
        seen_phases = []

        class _ReadyToolProvider:
            def __init__(self):
                self.n = 0

            def chat_turn(self, messages, tools=None, tool_choice=None, reasoning_effort=None, *, response_schema=None):
                self.n += 1
                seen_phases.append((bool(tools), response_schema is not None, reasoning_effort))
                if self.n == 1:
                    self.assert_ready_present(tools)
                    return TurnResponse(
                        tool_calls=[ToolCall(id="c1", name="echo", arguments={"text": "hi"})],
                        raw_assistant_msg={"role": "assistant", "content": "", "tool_calls": []},
                    )
                if self.n == 2:
                    return TurnResponse(
                        tool_calls=[ToolCall(id="c2", name=READY_TO_DRAFT_TOOL, arguments={"summary": "done"})],
                        raw_assistant_msg={"role": "assistant", "content": "", "tool_calls": []},
                    )
                c = json.dumps({"ok": True})
                return TurnResponse(content=c, parsed_dict={"ok": True}, raw_assistant_msg={"role": "assistant", "content": c})

            @staticmethod
            def assert_ready_present(tools):
                assert any(t["function"]["name"] == READY_TO_DRAFT_TOOL for t in (tools or []))

        loop = AgentLoop(
            model_provider=_ReadyToolProvider(),
            tools=reg,
            final_schema=_Out,
            gate=lambda obj, _st: GateResult(passed=obj.ok),
            config=LoopConfig(
                max_tool_turns=3,
                max_gate_retries=1,
                max_total_turns=5,
                enable_ready_tool=True,
                effort_for_phase=lambda phase, _t: "none" if phase == "EXPLORE" else "high",
            ),
        )
        res = loop.run("sys", "user")
        self.assertTrue(res.gate_result.passed)
        self.assertEqual(res.tool_turns, 1)  # ready_to_draft did not consume real tool_turns
        self.assertEqual(res.gate_retries, 0)
        self.assertEqual(seen_phases, [
            (True, False, "none"),
            (True, False, "none"),
            (False, True, "high"),
        ])


if __name__ == "__main__":
    unittest.main()
