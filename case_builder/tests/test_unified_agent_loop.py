import json
import os
import tempfile
import unittest
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import requests
from pydantic import AliasChoices, BaseModel, Field

from case_builder.agent.healer import OfflineHealer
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
    def test_tool_registry_schema_docs_aliases_validation_and_truncation(self):
        reg = ToolRegistry([
            ToolSpec(
                name="echo",
                description="回显输入文本",
                args_model=_EchoArgs,
                handler=lambda a: a.text * a.count,
                max_output_chars=12,
                example_args={"text": "hi", "count": 2},
            ),
        ])

        # 1. OpenAI tools Schema 合法且无冗余 title
        oa_tools = reg.to_openai_tools()
        self.assertEqual(len(oa_tools), 1)
        fn = oa_tools[0]["function"]
        self.assertEqual(fn["name"], "echo")
        self.assertNotIn("title", fn["parameters"])
        self.assertIn("text", fn["parameters"]["properties"])
        self.assertEqual(fn["parameters"]["required"], ["text"])

        # 2. Prompt 文档自动生成且包含参数名
        docs = reg.render_prompt_docs()
        self.assertIn("`echo`", docs)
        self.assertIn("text", docs)

        # 3. 支持 JSON 字符串入参 + AliasChoices 别名归一 + 输出截断
        res_alias = reg.execute("echo", '{"msg": "abcd", "count": 5}')
        self.assertFalse(res_alias.is_error)
        self.assertEqual(res_alias.normalized_args, {"text": "abcd", "count": 5})
        self.assertTrue(res_alias.output.startswith("abcdabcdabcd"))
        self.assertIn("已截断", res_alias.output)

        # 4. 参数类型错误返回清晰可读的 ERROR 而不抛异常
        res_bad = reg.execute("echo", {"text": "ok", "count": "not_an_int"})
        self.assertTrue(res_bad.is_error)
        self.assertIn("参数校验失败", res_bad.output)

        # 5. 未知工具返回可用列表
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

    def test_provider_auto_mode_falls_back_from_400_to_json_and_sticks(self):
        provider = UniversalOpenAICompatibleProvider("http://127.0.0.1:9999/v1", "k", "m", max_retries=2, tool_mode="auto")
        reg = ToolRegistry([
            ToolSpec(name="echo", description="回显", args_model=_EchoArgs, handler=lambda a: a.text),
        ])
        tools_payload = reg.to_openai_tools()

        bad_400 = requests.exceptions.HTTPError("400 tools unsupported", response=MagicMock(status_code=400))
        json_tool_resp = _make_http_resp({
            "role": "assistant",
            "content": json.dumps({
                "thought": "need echo",
                "tool_calls": [{"name": "echo", "arguments": {"text": "hello"}}],
            }),
        })
        json_final_resp = _make_http_resp({
            "role": "assistant",
            "content": json.dumps({"answer": "done"}),
        })

        sent_payloads: List[Dict[str, Any]] = []
        sess = MagicMock()
        responses = [bad_400, json_tool_resp, json_final_resp]

        def _fake_post(url, headers=None, json=None, timeout=None):
            sent_payloads.append(dict(json))
            nxt = responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        sess.post.side_effect = _fake_post

        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr"},
        ]
        with patch.object(provider, "_get_session", return_value=sess):
            turn1 = provider.chat_turn(msgs, tools=tools_payload, tool_choice="auto", tool_prompt_docs=reg.render_prompt_docs())
            turn2 = provider.chat_turn(msgs, tools=tools_payload, tool_choice="auto", tool_prompt_docs=reg.render_prompt_docs())

        # 第 1 次尝试 native 携带 tools 遇 400 -> 降级 json 重试 -> 第 2 轮直接走 json 不再携带 tools
        self.assertIn("tools", sent_payloads[0])
        self.assertNotIn("tools", sent_payloads[1])
        self.assertIn("统一 JSON 工具调用协议", sent_payloads[1]["messages"][0]["content"])
        self.assertNotIn("tools", sent_payloads[2])

        self.assertEqual(turn1.protocol, "json")
        self.assertEqual(len(turn1.tool_calls), 1)
        self.assertEqual(turn1.tool_calls[0].name, "echo")
        self.assertEqual(turn2.protocol, "json")
        self.assertEqual(turn2.tool_calls, [])
        self.assertEqual(turn2.parsed_dict, {"answer": "done"})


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

            provider = UniversalOpenAICompatibleProvider("http://127.0.0.1:9999/v1", "k", "m", tool_mode="native")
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

            inv = AgenticInvestigator(provider, max_steps=4, max_critic_retries=1)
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

            def chat_turn(self, messages, tools=None, tool_choice=None, reasoning_effort=None, tool_prompt_docs=None):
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

            def chat_turn(self, messages, tools=None, tool_choice=None, reasoning_effort=None, tool_prompt_docs=None):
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

            def chat_turn(self, messages, tools=None, tool_choice=None, reasoning_effort=None, tool_prompt_docs=None):
                self.n += 1
                if self.n in (1, 2):
                    return TurnResponse(
                        tool_calls=[ToolCall(id=f"c{self.n}", name="echo", arguments={"text": f"t{self.n}"})],
                        raw_assistant_msg={"role": "assistant", "content": f"call {self.n}"},
                        protocol="json",
                    )
                return TurnResponse(
                    parsed_dict={"answer": "final"},
                    raw_assistant_msg={"role": "assistant", "content": '{"answer": "final"}'},
                    protocol="json",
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

    def test_history_compaction_folds_old_tool_turns_without_touching_prefix(self):
        """当历史工具输出总长超阈值时，折叠早于最近 keep_recent 轮的输出，保持 messages[0..1] 与最新轮完整"""
        reg = ToolRegistry([
            ToolSpec(name="echo", description="echo", args_model=_EchoArgs, handler=lambda a: a.text * 500),
        ])

        class _ManyToolsProvider:
            def __init__(self):
                self.n = 0

            def chat_turn(self, messages, tools=None, tool_choice=None, reasoning_effort=None, tool_prompt_docs=None):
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
                keep_recent_tool_turns=1,
                max_history_tool_chars=600,
            ),
        )
        res = loop.run("STATIC_SYS", "STATIC_USR")
        self.assertEqual(res.output.answer, "compacted")
        self.assertEqual(res.messages[0]["content"], "STATIC_SYS")
        self.assertEqual(res.messages[1]["content"], "STATIC_USR")
        tool_msgs = [m for m in res.messages if m.get("role") == "tool"]
        self.assertEqual(len(tool_msgs), 3)
        self.assertIn("已折叠", tool_msgs[0]["content"])
        self.assertIn("已折叠", tool_msgs[1]["content"])
        self.assertNotIn("已折叠", tool_msgs[2]["content"])

    def test_healer_works_with_unified_auto_protocol_and_cli_tool_mode(self):
        # 1. CLI --tool-mode 参数解析
        parser = build_parser()
        for cmd in (["build", "--entry", "x", "--tool-mode", "native"], ["heal", "--audit", "a.json", "--tool-mode", "json"]):
            parsed = parser.parse_args(cmd)
            self.assertIn(parsed.tool_mode, ("native", "json"))

        if os.environ.get("CODE2REQ_IN_HEALER_SANDBOX") == "1":
            return

        # 2. OfflineHealer 在统一 auto 协议下（400 降级 json -> 统一 tool_calls -> ABORT）端到端闭环
        real_engine = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        with tempfile.TemporaryDirectory() as tmp:
            fake_report = AuditReport(
                project_root=tmp,
                client_root=tmp,
                generated_at="2026-01-01",
                metrics=AuditMetrics(total_entries=1, anomaly_counts={"ANOMALY_ZERO_API": 1}),
                clusters=[RootCauseCluster(
                    cluster_id="INV05_ANOMALY_ZERO_API",
                    probe_id="INV-05",
                    severity="HIGH",
                    impact_score=3,
                    affected_entries=1,
                    recommended_layer="ENGINE_HEAL",
                    suggested_targets=["vue_adapter"],
                    summary="auto protocol test",
                    samples=[],
                )],
            )
            provider = UniversalOpenAICompatibleProvider("http://127.0.0.1:9999/v1", "k", "m", tool_mode="auto")
            bad_400 = requests.exceptions.HTTPError("400", response=MagicMock(status_code=400))
            step1_json = _make_http_resp({
                "role": "assistant",
                "content": json.dumps({
                    "thought": "search first",
                    "tool_calls": [{"name": "search_engine_code", "arguments": {"keyword": "def extract_network_calls", "path_prefix": "case_builder/client"}}],
                }),
            })
            step2_abort = _make_http_resp({
                "role": "assistant",
                "content": json.dumps({"action": "ABORT", "root_cause_summary": "no fix needed in unit test"}),
            })
            sess = MagicMock()
            sess.post.side_effect = [bad_400, step1_json, step2_abort]

            healer = OfflineHealer(
                engine_repo_root=real_engine,
                model_provider=provider,
                max_steps_per_cluster=4,
                output_dir=os.path.join(tmp, "out"),
            )
            with patch.object(provider, "_get_session", return_value=sess):
                hres = healer.heal_single_cluster(fake_report, fake_report.clusters[0])

            self.assertFalse(hres.success)
            self.assertEqual(hres.steps_used, 2)
            self.assertIn("no fix needed in unit test", hres.message)


if __name__ == "__main__":
    unittest.main()
