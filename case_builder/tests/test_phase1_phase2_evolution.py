import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

from case_builder.agent.critic import CriticValidator, EvidenceContext, ObservedSourceIndex
from case_builder.agent.investigator import AgenticInvestigator
from case_builder.agent.semantic_verifier import SemanticEvidenceVerifier
from case_builder.analyzer import ProjectAnalyzer
from case_builder.client.base import ClientEntry, FieldSpec, NetworkCall, UIRules
from case_builder.facts import VerifiedFact, VerifiedFactStore
from case_builder.knowledge.baseline_distiller import BaselineDistiller
from case_builder.model.entities import (
    CRITIC_GATE_VERSION,
    BusinessRuleEntity,
    CodeAnchor,
    FeatureAsset,
    TableSchemaEntity,
)
from case_builder.model.provider import UniversalOpenAICompatibleProvider
from case_builder.orchestrator import PipelineOrchestrator
from case_builder.tests.model_fixtures import ScriptedProvider, tool_turn


def _http_msg_resp(message: Dict[str, Any], finish_reason: str = "stop"):
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        "choices": [{"finish_reason": finish_reason, "message": message}],
    }
    return resp


class TestPhase1Phase2Evolution(unittest.TestCase):
    def test_protocol_mutex_never_sends_tools_and_response_format_together(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp = Path(tmp, "src/views/Login.vue")
            comp.parent.mkdir(parents=True)
            comp.write_text("<template><div>Login</div></template>\n", encoding="utf-8")
            api = Path(tmp, "src/api/auth.js")
            api.parent.mkdir(parents=True)
            api.write_text("export const login = () => '/doLogin.do'\n", encoding="utf-8")

            from case_builder.agent.toolkit import LocalCodeGraphToolkit
            tk = LocalCodeGraphToolkit(tmp)
            tk.register_observed_file("src/views/Login.vue")
            entry = ClientEntry(entry_id="1", entry_title="登录", route_path="/login", component_path="src/views/Login.vue")

            provider = UniversalOpenAICompatibleProvider("http://127.0.0.1:9999/v1", "k", "m")
            sent_payloads: List[Dict[str, Any]] = []
            resps = [
                # Turn 1 (can_use_tools=True): tool call
                _http_msg_resp({
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": "c1", "type": "function",
                        "function": {"name": "read_code_lines", "arguments": '{"file_path": "src/api/auth.js", "start": 1, "end": 5}'},
                    }],
                }),
                # Turn 2 (can_use_tools=False, max_steps=2 -> explore_budget=1): final JSON
                _http_msg_resp({
                    "role": "assistant",
                    "content": json.dumps({
                        "feature_name": "登录",
                        "menu_path": "/login",
                        "api_endpoint": "POST /doLogin.do",
                        "business_rules": [{
                            "rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI",
                            "code_anchor": "src/api/auth.js:1", "description": "登录请求 /doLogin.do",
                        }],
                    }, ensure_ascii=False),
                }),
                # Turn 3: Tier-2 SemanticEvidenceVerifier call
                _http_msg_resp({
                    "role": "assistant",
                    "content": json.dumps({
                        "verdicts": [{"rule_id": "BR_1", "verdict": "SUPPORTED", "reason": "一致", "evidence_quote": "/doLogin.do"}]
                    }, ensure_ascii=False),
                }),
            ]

            def _fake_post(_url, headers=None, json=None, timeout=None):
                sent_payloads.append(json_copy(json))
                return resps.pop(0)

            def json_copy(obj):
                return json.loads(json_dumps(obj))

            import json as _j
            json_dumps = lambda o: _j.dumps(o, ensure_ascii=False)

            sess = MagicMock()
            sess.post.side_effect = _fake_post
            inv = AgenticInvestigator(provider, max_steps=2, max_critic_retries=1, semantic_critic="strict", adaptive_explore=False)
            with patch.object(provider, "_get_session", return_value=sess):
                asset, rep = inv.investigate_and_build("base", entry, tk, [], [], [], mode="srs")

            self.assertTrue(rep.passed)
            self.assertEqual(asset.agent_metadata.get("semantic_verified_ratio"), 1.0)
            # Explore turn (payload 0): tools present, NO response_format
            self.assertIn("tools", sent_payloads[0])
            self.assertNotIn("response_format", sent_payloads[0])
            # Finalize turn (payload 1): NO tools, response_format present
            self.assertNotIn("tools", sent_payloads[1])
            self.assertIn("response_format", sent_payloads[1])
            # Every payload obeys tools XOR response_format
            for p in sent_payloads:
                self.assertFalse("tools" in p and "response_format" in p)

    def test_critic_reject_allows_tool_investigation_on_semantic_or_recall_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            java_file = Path(tmp, "SaveMcp.java")
            lines = [f"// line {i}" for i in range(1, 41)]
            lines.append("if (mcpName.length() > 200) { throw new IllegalArgumentException(); }")
            lines.append("// end")
            java_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

            from case_builder.agent.toolkit import LocalCodeGraphToolkit
            tk = LocalCodeGraphToolkit(tmp)
            tk.register_observed_file("SaveMcp.java")
            entry = ClientEntry(entry_id="1", entry_title="保存MCP", route_path="/mcp/save", component_path="SaveMcp.java")

            seen_tool_choices: List[Any] = []
            seen_schemas: List[Optional[str]] = []

            class _RejectRouteProvider(ScriptedProvider):
                def __init__(self):
                    self.step = 0

                def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                              reasoning_effort=None, *, response_schema=None):
                    if response_schema and response_schema.__name__ == "SemanticAuditOutput":
                        payload = json.loads(messages[1]["content"])
                        desc = payload["rules"][0]["description"]
                        if "201" in desc:
                            out = {"verdicts": [{"rule_id": "BR_1", "verdict": "CONTRADICTED", "reason": "> 200 表示上限 200", "evidence_quote": "mcpName.length() > 200"}]}
                        else:
                            out = {"verdicts": [{"rule_id": "BR_1", "verdict": "SUPPORTED", "reason": "一致", "evidence_quote": "mcpName.length() > 200"}]}
                        return self._json_turn(out)
                    seen_tool_choices.append((bool(tools), tool_choice))
                    seen_schemas.append(response_schema.__name__ if response_schema else None)
                    self.step += 1
                    if self.step == 1:
                        # 1) Turn 1: 未读文件直接引用 -> UNOBSERVED_ANCHOR 触发 allow_tools=True 回 EXPLORE
                        return self._json_turn({
                            "feature_name": "保存MCP", "menu_path": "/mcp/save", "api_endpoint": "POST /mcp/save",
                            "business_rules": [{"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE", "code_anchor": "Ghost.java:1", "description": "假文件"}],
                        })
                    if self.step == 2:
                        return tool_turn([("read_code_lines", {"file_path": "SaveMcp.java", "start": 38, "end": 43})])
                    if self.step == 3:
                        # 2) Turn 3: 已读文件但存在语义边界错误 201 -> Tier-2 内联原文驳回，直进 PATCH (tools=None, schema=FeaturePatchOutput)
                        return self._json_turn({
                            "upsert_business_rules": [{"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE", "code_anchor": "SaveMcp.java:41", "description": "名称长度上限为 201"}],
                        })
                    return self._json_turn({
                        "upsert_business_rules": [{"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE", "code_anchor": "SaveMcp.java:41", "description": "名称长度上限为 200"}],
                    })

                @staticmethod
                def _json_turn(obj):
                    from case_builder.model.provider import TurnResponse
                    c = json.dumps(obj, ensure_ascii=False)
                    return TurnResponse(content=c, parsed_dict=obj, raw_assistant_msg={"role": "assistant", "content": c})

            inv = AgenticInvestigator(_RejectRouteProvider(), max_steps=5, max_critic_retries=2, semantic_critic="strict")
            asset, rep = inv.investigate_and_build("base", entry, tk, [], [], [], mode="srs")
            self.assertTrue(rep.passed)
            self.assertEqual(asset.agent_metadata["explore_steps"], 1)
            self.assertEqual(asset.agent_metadata["patch_retries"], 2)
            # 缺源码驳回 -> 开放工具探索；内联原文语义驳回 -> 直进 schema-enforced PATCH
            self.assertEqual(seen_tool_choices[1], (True, "auto"))
            self.assertEqual(seen_tool_choices[3], (False, None))
            self.assertEqual(seen_schemas[3], "FeaturePatchOutput")

    def test_savemcp_tier2_semantic_verifier_strict_warn_off_and_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            java_file = Path(tmp, "SaveMcp.java")
            lines = [f"// line {i}" for i in range(1, 42)]
            lines.append("if (mcpName.length() > 200) { throw new IllegalArgumentException(); }")
            lines.append("// end")
            java_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

            ctx = EvidenceContext(observed_files={"SaveMcp.java"}, require_test_cases=False, project_root=tmp)
            idx = ObservedSourceIndex(ctx)
            excerpt = idx.extract_excerpt(CodeAnchor(file="SaveMcp.java", line_start=42), radius=2)
            self.assertIsNotNone(excerpt)
            self.assertIn("42: if (mcpName.length() > 200)", excerpt)

            asset_200 = FeatureAsset(
                feature_name="MCP", menu_path="/mcp", api_endpoint="",
                business_rules=[BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="BACKEND_SERVICE", code_anchor="SaveMcp.java:42", description="名称长度上限为 200")],
            )
            asset_201 = FeatureAsset(
                feature_name="MCP", menu_path="/mcp", api_endpoint="",
                business_rules=[BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="BACKEND_SERVICE", code_anchor="SaveMcp.java:42", description="名称长度上限为 201")],
            )

            class _MockVerifierProvider(ScriptedProvider):
                def reply(self, system_prompt, user_prompt, reasoning_effort=None):
                    desc = json.loads(user_prompt)["rules"][0]["description"]
                    if "201" in desc:
                        return {"verdicts": [{"rule_id": "BR_1", "verdict": "CONTRADICTED", "reason": "上限应为200", "evidence_quote": "mcpName.length() > 200"}]}
                    return {"verdicts": [{"rule_id": "BR_1", "verdict": "SUPPORTED", "reason": "一致", "evidence_quote": "mcpName.length() > 200"}]}

            prov = _MockVerifierProvider()
            res_ok = SemanticEvidenceVerifier.verify(asset_200, ctx, prov, mode="strict")
            self.assertEqual(res_ok.verified_ratio, 1.0)
            self.assertEqual(res_ok.findings, [])

            res_bad = SemanticEvidenceVerifier.verify(asset_201, ctx, prov, mode="strict")
            self.assertEqual(res_bad.verified_ratio, 0.0)
            self.assertEqual(res_bad.findings[0].code, "SEMANTIC_CONTRADICTION")
            self.assertEqual(res_bad.findings[0].severity, "ISSUE")
            self.assertTrue(res_bad.findings[0].blocks_memory)

            res_warn = SemanticEvidenceVerifier.verify(asset_201, ctx, prov, mode="warn")
            self.assertEqual(res_warn.findings[0].severity, "WARNING")
            self.assertTrue(res_warn.findings[0].blocks_memory)

            res_off = SemanticEvidenceVerifier.verify(asset_201, ctx, prov, mode="off")
            self.assertEqual(res_off.checked_count, 0)

            class _FailingProvider(ScriptedProvider):
                def reply(self, system_prompt, user_prompt, reasoning_effort=None):
                    raise RuntimeError("gateway timeout")

            res_err = SemanticEvidenceVerifier.verify(asset_200, ctx, _FailingProvider(), mode="strict")
            self.assertEqual(res_err.findings[0].code, "SEMANTIC_BATCH_SKIPPED")
            self.assertTrue(res_err.findings[0].blocks_memory)
            self.assertEqual(res_err.omitted_rule_ids, ["BR_1"])
            self.assertEqual(res_err.verdicts[0].verdict, "UNVERIFIABLE")
            self.assertNotIn("SEMANTIC_VERIFIER_SKIPPED", {f.code for f in res_err.findings})

    def test_stage2_prompt_includes_anchored_source_excerpts(self):
        with tempfile.TemporaryDirectory() as tmp:
            java_file = Path(tmp, "Validator.java")
            java_file.write_text("public void check(int age) {\n  if (age < 18) throw new RuntimeException();\n}\n", encoding="utf-8")
            from case_builder.agent.toolkit import LocalCodeGraphToolkit
            tk = LocalCodeGraphToolkit(tmp)
            tk.register_observed_file("Validator.java")
            entry = ClientEntry(entry_id="1", entry_title="校验", route_path="/check", component_path="Validator.java")

            seen_prompts: List[str] = []

            class _TwoStageProvider(ScriptedProvider):
                def __init__(self):
                    self.turn = 0

                def reply(self, system_prompt, user_prompt, reasoning_effort=None):
                    seen_prompts.append(user_prompt)
                    self.turn += 1
                    if self.turn == 1:
                        return {
                            "feature_name": "校验", "menu_path": "/check", "api_endpoint": "POST /check",
                            "business_rules": [{"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE", "code_anchor": "Validator.java:2", "description": "年龄不得小于 18"}],
                        }
                    return {
                        "test_cases": [{
                            "case_id": "TC_1", "type": "BOUNDARY", "title": "17岁校验", "pre_condition": "无",
                            "input_and_steps": "输入17", "expected_ui": "提示错误", "expected_db": "无", "related_rules": ["BR_1"],
                        }]
                    }

            inv = AgenticInvestigator(_TwoStageProvider(), max_steps=1, semantic_critic="off")
            asset, rep = inv.investigate_and_build("base", entry, tk, [], [], [], mode="full")
            self.assertTrue(rep.passed)
            self.assertEqual(len(seen_prompts), 2)
            self.assertIn("规则关联原始源码片段", seen_prompts[1])
            self.assertIn("if (age < 18)", seen_prompts[1])

    def test_unified_facts_store_and_content_addressed_incremental_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            web_dir = Path(tmp, "web/src/views")
            web_dir.mkdir(parents=True)
            router_dir = Path(tmp, "web/src/router")
            router_dir.mkdir(parents=True)
            java_dir = Path(tmp, "backend")
            java_dir.mkdir(parents=True)
            Path(tmp, "web/package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
            Path(tmp, "pom.xml").write_text("<project/>", encoding="utf-8")

            comp_a = web_dir / "PageA.vue"
            comp_b = web_dir / "PageB.vue"
            comp_a.write_text("<template><div>PageA</div></template>\n", encoding="utf-8")
            comp_b.write_text("<template><div>PageB</div></template>\n", encoding="utf-8")
            svc_a = java_dir / "ServiceA.java"
            svc_b = java_dir / "ServiceB.java"
            svc_a.write_text("class ServiceA { int limit = 10; }\n", encoding="utf-8")
            svc_b.write_text("class ServiceB { int limit = 20; }\n", encoding="utf-8")
            (router_dir / "index.js").write_text(
                "export default [\n"
                "  { path: '/a', component: () => import('@/views/PageA.vue'), meta: { title: '页面A' } },\n"
                "  { path: '/b', component: () => import('@/views/PageB.vue'), meta: { title: '页面B' } }\n"
                "]\n",
                encoding="utf-8",
            )

            # 1. VerifiedFactStore basics
            store = VerifiedFactStore(tmp, str(Path(tmp, "web")))
            self.assertTrue(store.facts_path.endswith(os.path.join(".casebuilder", "facts.json")))
            h_a = store.compute_file_hashes(["backend/ServiceA.java"])
            self.assertTrue(store.put(VerifiedFact(kind="api_mapping", key="svc_a", payload={"s": "ok"}, evidence_hashes=h_a)))
            self.assertIsNotNone(store.get_fresh("api_mapping", "svc_a"))
            self.assertIsNone(store.get_fresh("api_mapping", "svc_a", verifier_version="999"))

            # 2. Content-addressed resume via PipelineOrchestrator
            class _ResumeMockProvider(ScriptedProvider):
                def __init__(self):
                    self.calls = 0

                def reply(self, system_prompt, user_prompt, reasoning_effort=None):
                    self.calls += 1
                    if "页面A" in user_prompt:
                        return {
                            "feature_name": "页面A", "menu_path": "/a", "api_endpoint": "无",
                            "business_rules": [{"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/views/PageA.vue:1", "description": "A"}],
                        }
                    return {
                        "feature_name": "页面B", "menu_path": "/b", "api_endpoint": "无",
                        "business_rules": [{"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/views/PageB.vue:1", "description": "B"}],
                    }

            prov = _ResumeMockProvider()
            orch = PipelineOrchestrator(
                project_root=tmp, model_provider=prov, auto_index=False,
                mode="srs", max_steps=1, use_memory=True, semantic_critic="off",
            )
            orch.run_pipeline(resume=False, workers=1)
            self.assertEqual(prov.calls, 2)
            self.assertFalse(os.path.exists(os.path.join(tmp, ".codegraph", "project_memory.json")))
            self.assertFalse(os.path.exists(os.path.join(tmp, ".codegraph", "baseline_cache.json")))

            # Re-run with resume=True (no file changes) -> 0 LLM calls
            orch.run_pipeline(resume=True, workers=1)
            self.assertEqual(prov.calls, 2)

            # Modify PageA.vue by 1 byte -> only PageA is rebuilt!
            comp_a.write_text("<template><div>PageA v2</div></template>\n", encoding="utf-8")
            orch.run_pipeline(resume=True, workers=1)
            self.assertEqual(prov.calls, 3)

            # Modify .casebuilder.yml -> profile_hash changes -> both pages rebuilt
            Path(tmp, ".casebuilder.yml").write_text("routing:\n  gateway_prefixes:\n    - /gw\n", encoding="utf-8")
            orch2 = PipelineOrchestrator(
                project_root=tmp, model_provider=prov, auto_index=False,
                mode="srs", max_steps=1, use_memory=True, semantic_critic="off",
            )
            orch2.run_pipeline(resume=True, workers=1)
            self.assertEqual(prov.calls, 5)

    def test_default_llm_config_evidence_manifest_slim_vue_and_healer_retirement(self):
        from case_builder.cli import _default_llm_config, build_parser
        from case_builder.client.vue_adapter import VueAdapter

        # 1. Default LLM config (with env vars cleared) + env var override
        clean_env = {
            k: v for k, v in os.environ.items()
            if k not in ("CODEGRAPH_LLM_BASE_URL", "OPENAI_BASE_URL", "CODEGRAPH_LLM_MODEL", "OPENAI_MODEL", "CODEGRAPH_LLM_API_KEY", "OPENAI_API_KEY")
        }
        with patch.dict(os.environ, clean_env, clear=True):
            url, model, key = _default_llm_config()
            self.assertEqual(url, "http://127.0.0.1:8000/v1")
            self.assertEqual(model, "Qoder-dsf4.1")
            self.assertEqual(key, "")
        with patch.dict(os.environ, {"CODEGRAPH_LLM_MODEL": "custom-model", "OPENAI_BASE_URL": "http://example.local/v1", "OPENAI_API_KEY": "test-key"}, clear=True):
            u2, m2, k2 = _default_llm_config()
            self.assertEqual(u2, "http://example.local/v1")
            self.assertEqual(m2, "custom-model")
            self.assertEqual(k2, "test-key")

        # 2. Retired healer modules & CLI heal subcommand
        agent_dir = Path(__file__).resolve().parents[1] / "agent"
        self.assertFalse((agent_dir / "healer.py").exists())
        self.assertFalse((agent_dir / "healer_toolkit.py").exists())
        with self.assertRaises(SystemExit):
            build_parser().parse_args(["heal", "--audit", "a.json"])

        # 3. Slim VueAdapter + EvidenceManifest in prompt (without duplicate client_rules_text)
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
            Path(tmp, "src/router").mkdir(parents=True)
            Path(tmp, "src/views/item").mkdir(parents=True)
            Path(tmp, "src/api").mkdir(parents=True)
            Path(tmp, "src/api/item.js").write_text("export const saveItem = (d) => request({ url: '/item/save', method: 'post', data: d })\n", encoding="utf-8")
            Path(tmp, "src/views/item/dialog.vue").write_text(
                "<template><el-button v-permission=\"'item:save'\">保存</el-button></template>\n<script>export default { name: 'ItemDialog' }</script>\n",
                encoding="utf-8",
            )
            Path(tmp, "src/views/item/index.vue").write_text(
                "<template><ItemDialog /></template>\n"
                "<script>\n"
                "import ItemDialog from './dialog.vue'\n"
                "import { saveItem } from '@/api/item'\n"
                "export default { components: { ItemDialog }, created() { this.loadDict('ITEM_TYPE') }, methods: { saveItem } }\n"
                "</script>\n",
                encoding="utf-8",
            )
            Path(tmp, "src/router/index.js").write_text(
                "export default [{ path: '/item', component: () => import('@/views/item/index.vue'), meta: { title: '条目管理' } }]\n",
                encoding="utf-8",
            )

            va = VueAdapter()
            ui = va.extract_ui_rules(tmp, "src/views/item/index.vue")
            self.assertEqual(ui.fields, [])
            self.assertIn("src/views/item/dialog.vue", ui.aggregated_components)
            self.assertIn("item:save", ui.permissions)
            self.assertIn("ITEM_TYPE", ui.referenced_dict_codes)

            seen_prompts: List[str] = []

            class _CapProvider(ScriptedProvider):
                def reply(self, system_prompt, user_prompt, reasoning_effort=None):
                    seen_prompts.append(user_prompt)
                    return {
                        "feature_name": "条目管理", "menu_path": "/item", "api_endpoint": "POST /item/save",
                        "business_rules": [{"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/views/item/index.vue:1", "description": "保存条目"}],
                    }

            orch = PipelineOrchestrator(
                project_root=tmp, model_provider=_CapProvider(), auto_index=False,
                mode="srs", max_steps=1, use_memory=False, semantic_critic="off",
            )
            orch.run_pipeline(workers=1)
            self.assertEqual(len(seen_prompts), 1)
            self.assertIn("证据地图 (Evidence Manifest)", seen_prompts[0])
            self.assertIn("src/views/item/dialog.vue", seen_prompts[0])
            self.assertIn("src/api/item.js", seen_prompts[0])
            self.assertNotIn("前端界面显性规则", seen_prompts[0])

    def test_enclosing_method_excerpt_and_tier2_contradiction_inlines_source_in_feedback(self):
        with tempfile.TemporaryDirectory() as tmp:
            import sqlite3
            java_file = Path(tmp, "RoleController.java")
            java_file.write_text(
                "public class RoleController {\n"
                "  @PreAuthorize(\"@ss.hasPermi('system:role:edit')\")\n"
                "  public void updateRole(int maxLen) {\n"
                "    // line 4\n"
                "    // line 5\n"
                "    // line 6\n"
                "    // line 7\n"
                "    // line 8\n"
                "    if (maxLen > 100) throw new IllegalArgumentException();\n"
                "  }\n"
                "}\n",
                encoding="utf-8",
            )
            cg_dir = Path(tmp, ".codegraph")
            cg_dir.mkdir()
            conn = sqlite3.connect(str(cg_dir / "codegraph.db"))
            conn.execute(
                "CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)"
            )
            conn.execute(
                "INSERT INTO nodes VALUES ('m:1', 'method', 'updateRole', 'RoleController.updateRole', 'RoleController.java', 'java', 3, 10)"
            )
            conn.commit()
            conn.close()

            ctx = EvidenceContext(observed_files={"RoleController.java"}, require_test_cases=False, project_root=tmp)
            idx = ObservedSourceIndex(ctx)
            excerpt = idx.extract_excerpt(CodeAnchor(file="RoleController.java", line_start=9), radius=2, max_lines=30, expand_enclosing=True)
            self.assertIsNotNone(excerpt)
            self.assertIn("@PreAuthorize", excerpt)
            self.assertIn("if (maxLen > 100)", excerpt)

            # Tier-2 驳回反馈应直接内联盲审器读取到的磁盘源码原文
            from case_builder.agent.toolkit import LocalCodeGraphToolkit
            tk = LocalCodeGraphToolkit(tmp)
            tk.register_observed_file("RoleController.java")
            entry = ClientEntry(entry_id="1", entry_title="角色", route_path="/role", component_path="RoleController.java")
            seen_feedback_prompts: List[str] = []

            class _Tier2FeedbackProvider(ScriptedProvider):
                def __init__(self):
                    self.step = 0

                def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                              reasoning_effort=None, *, response_schema=None):
                    if response_schema and response_schema.__name__ == "SemanticAuditOutput":
                        payload = json.loads(messages[1]["content"])
                        desc = payload["rules"][0]["description"]
                        if "101" in desc:
                            return self._json_turn({"verdicts": [{"rule_id": "BR_1", "verdict": "CONTRADICTED", "reason": ">100 表示上限为 100", "evidence_quote": "maxLen > 100"}]})
                        return self._json_turn({"verdicts": [{"rule_id": "BR_1", "verdict": "SUPPORTED", "reason": "一致", "evidence_quote": "maxLen > 100"}]})
                    self.step += 1
                    if self.step == 1:
                        return self._json_turn({
                            "feature_name": "角色", "menu_path": "/role", "api_endpoint": "PUT /role",
                            "business_rules": [{"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE", "code_anchor": "RoleController.java:9", "description": "上限为 101"}],
                        })
                    seen_feedback_prompts.append(str(messages[-1]["content"]))
                    return self._json_turn({
                        "feature_name": "角色", "menu_path": "/role", "api_endpoint": "PUT /role",
                        "business_rules": [{"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE", "code_anchor": "RoleController.java:9", "description": "上限为 100"}],
                    })

                @staticmethod
                def _json_turn(obj):
                    from case_builder.model.provider import TurnResponse
                    c = json.dumps(obj, ensure_ascii=False)
                    return TurnResponse(content=c, parsed_dict=obj, raw_assistant_msg={"role": "assistant", "content": c})

            inv = AgenticInvestigator(_Tier2FeedbackProvider(), max_steps=3, max_critic_retries=1, semantic_critic="strict")
            asset, rep = inv.investigate_and_build("base", entry, tk, [], [], [], mode="srs")
            self.assertTrue(rep.passed)
            self.assertEqual(len(seen_feedback_prompts), 1)
            self.assertIn("盲审器核对到的磁盘源码原文", seen_feedback_prompts[0])
            self.assertIn("@PreAuthorize", seen_feedback_prompts[0])
            self.assertIn("if (maxLen > 100)", seen_feedback_prompts[0])

    def test_stage1_schema_purity_omitted_verdict_body_contradiction_and_verifier_provider(self):
        from case_builder.model.entities import Stage1SrsOutput, SubUseCaseSpec, FormFieldSpec
        full_schema = Stage1SrsOutput.model_json_schema()
        schema_props = full_schema.get("properties", {})
        for excluded in ("menu_breadcrumb", "section_no", "data_dictionary", "test_cases", "agent_metadata"):
            self.assertNotIn(excluded, schema_props)
        rule_defs = full_schema.get("$defs", {}).get("Stage1BusinessRuleEntity", {}).get("properties", {})
        self.assertNotIn("anchor", rule_defs)
        self.assertNotIn("verification_tier", rule_defs)
        self.assertIn("code_anchor", rule_defs)
        parsed_asset = Stage1SrsOutput(
            feature_name="测试",
            menu_path="/test",
            api_endpoint="GET /test",
            business_rules=[
                {
                    "rule_id": "BR_1",
                    "rule_type": "VALIDATION",
                    "tier": "BACKEND_SERVICE",
                    "code_anchor": "SaveMcp.java:10-20",
                    "description": "测试规则",
                }
            ],
        ).to_feature_asset()
        self.assertIsNotNone(parsed_asset.business_rules[0].anchor)
        self.assertEqual(parsed_asset.business_rules[0].anchor.file, "SaveMcp.java")
        self.assertEqual(parsed_asset.business_rules[0].anchor.line_start, 10)
        self.assertEqual(parsed_asset.business_rules[0].anchor.line_end, 20)
        self.assertEqual(parsed_asset.business_rules[0].anchor.symbol, "")

        with tempfile.TemporaryDirectory() as tmp:
            java_file = Path(tmp, "SaveMcp.java")
            java_file.write_text("if (mcpName.length() > 200) throw new IllegalArgumentException();\n", encoding="utf-8")
            ctx = EvidenceContext(observed_files={"SaveMcp.java"}, require_test_cases=False, project_root=tmp)
            asset = FeatureAsset(
                feature_name="MCP",
                menu_path="/mcp",
                api_endpoint="POST /mcp",
                sub_use_cases=[
                    SubUseCaseSpec(
                        use_case_name="保存",
                        scene_type="FORM",
                        form_fields=[FormFieldSpec(label="名称", business_rule="最大长度 201")],
                    )
                ],
                business_rules=[
                    BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="BACKEND_SERVICE", code_anchor="SaveMcp.java:1", description="上限 200"),
                    BusinessRuleEntity(rule_id="BR_2", rule_type="EXCEPTION", tier="BACKEND_SERVICE", code_anchor="SaveMcp.java:1", description="超长抛异常"),
                ],
            )

            class _OmitAndBodyProvider(ScriptedProvider):
                def reply(self, system_prompt, user_prompt, reasoning_effort=None):
                    payload = json.loads(user_prompt)
                    assert "srs_claims" in payload
                    return {
                        "verdicts": [
                            {"rule_id": "BR_1", "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "> 200"},
                            {"rule_id": "SRS_BODY", "verdict": "CONTRADICTED", "reason": "表单写201但源码上限200", "evidence_quote": "length() > 200"},
                        ]
                    }

            res = SemanticEvidenceVerifier.verify(asset, ctx, _OmitAndBodyProvider(), mode="strict")
            codes = {f.code for f in res.findings}
            self.assertIn("SEMANTIC_OMITTED", codes)
            self.assertIn("SEMANTIC_BODY_CONTRADICTION", codes)
            self.assertEqual(res.omitted_count, 1)
            self.assertEqual(res.contradicted_count, 1)
            self.assertEqual(res.verified_ratio, 0.5)

            # 独立 verifier_provider 路由验证
            from case_builder.agent.toolkit import LocalCodeGraphToolkit
            tk = LocalCodeGraphToolkit(tmp)
            tk.register_observed_file("SaveMcp.java")
            entry = ClientEntry(entry_id="1", entry_title="MCP", route_path="/mcp", component_path="SaveMcp.java")

            class _MainOnlyProvider(ScriptedProvider):
                def reply(self, system_prompt, user_prompt, reasoning_effort=None):
                    return {
                        "feature_name": "MCP", "menu_path": "/mcp", "api_endpoint": "POST /mcp",
                        "business_rules": [{"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE", "code_anchor": "SaveMcp.java:1", "description": "上限 200"}],
                    }

            class _DedicatedVerifier(ScriptedProvider):
                def __init__(self):
                    self.called = 0
                def reply(self, system_prompt, user_prompt, reasoning_effort=None):
                    self.called += 1
                    return {"verdicts": [{"rule_id": "BR_1", "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "> 200"}]}

            dedicated = _DedicatedVerifier()
            inv = AgenticInvestigator(_MainOnlyProvider(), max_steps=1, semantic_critic="strict", verifier_provider=dedicated)
            _asset, rep = inv.investigate_and_build("base", entry, tk, [], [], [], mode="srs")
            self.assertTrue(rep.passed)
            self.assertEqual(dedicated.called, 1)

    def test_verification_tiers_and_custom_iverifier_plugin(self):
        from case_builder.agent import CriticFinding, IVerifier
        from case_builder.agent.toolkit import LocalCodeGraphToolkit

        with tempfile.TemporaryDirectory() as tmp:
            java_file = Path(tmp, "OrderCtrl.java")
            java_file.write_text("public void submit(int qty) { if (qty <= 0) throw new IllegalArgumentException(); }\n", encoding="utf-8")
            tk = LocalCodeGraphToolkit(tmp)
            tk.register_observed_file("OrderCtrl.java")
            entry = ClientEntry(entry_id="1", entry_title="下单", route_path="/order", component_path="OrderCtrl.java")

            class _DraftProvider(ScriptedProvider):
                def reply(self, system_prompt, user_prompt, reasoning_effort=None):
                    return {
                        "feature_name": "下单",
                        "menu_path": "/order",
                        "api_endpoint": "POST /order",
                        "business_rules": [
                            {"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE", "code_anchor": "OrderCtrl.java:1", "description": "数量必须大于 0"},
                            {"rule_id": "BR_2", "rule_type": "EXCEPTION", "tier": "BACKEND_SERVICE", "code_anchor": "【契约推演】POST /ext/pay", "description": "外部支付超时返回错误"},
                        ],
                    }

            class _SemProvider(ScriptedProvider):
                def reply(self, system_prompt, user_prompt, reasoning_effort=None):
                    return {"verdicts": [{"rule_id": "BR_1", "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "qty <= 0"}]}

            class _PassExecVerifier(IVerifier):
                name = "exec_pass"

                def verify(self, asset, ctx):
                    for r in asset.business_rules:
                        if r.rule_id == "BR_1":
                            r.verification_tier = "EXECUTED"
                    return []

            inv_pass = AgenticInvestigator(
                _DraftProvider(),
                max_steps=1,
                semantic_critic="strict",
                verifier_provider=_SemProvider(),
                extra_verifiers=[_PassExecVerifier()],
            )
            asset_ok, rep_ok = inv_pass.investigate_and_build("base", entry, tk, [], [], [], mode="srs")
            self.assertTrue(rep_ok.passed)
            tiers = {r.rule_id: r.verification_tier for r in asset_ok.business_rules}
            self.assertEqual(tiers["BR_1"], "EXECUTED")
            self.assertEqual(tiers["BR_2"], "INFERRED")

            inv_sem = AgenticInvestigator(
                _DraftProvider(),
                max_steps=1,
                semantic_critic="strict",
                verifier_provider=_SemProvider(),
            )
            asset_sem, rep_sem = inv_sem.investigate_and_build("base", entry, tk, [], [], [], mode="srs")
            self.assertTrue(rep_sem.passed)
            tiers_sem = {r.rule_id: r.verification_tier for r in asset_sem.business_rules}
            self.assertEqual(tiers_sem["BR_1"], "SEMANTIC")
            self.assertEqual(tiers_sem["BR_2"], "INFERRED")

            class _FailExecVerifier(IVerifier):
                name = "exec_fail"

                def verify(self, asset, ctx):
                    return [CriticFinding(code="CUSTOM_EXEC_FAIL", severity="ISSUE", stage="STAGE1_SRS", message="动态执行失败")]

            inv_fail = AgenticInvestigator(
                _DraftProvider(),
                max_steps=1,
                semantic_critic="strict",
                verifier_provider=_SemProvider(),
                extra_verifiers=[_FailExecVerifier()],
            )
            _asset_fail, rep_fail = inv_fail.investigate_and_build("base", entry, tk, [], [], [], mode="srs")
            self.assertFalse(rep_fail.passed)
            self.assertIn("CUSTOM_EXEC_FAIL", {f.code for f in rep_fail.findings})


if __name__ == "__main__":
    unittest.main()
