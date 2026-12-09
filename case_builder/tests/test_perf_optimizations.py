import asyncio
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

from case_builder.agent.anomaly_detector import AnomalySignal
from case_builder.agent.critic import CriticValidator, EvidenceContext, ObservedSourceIndex
from case_builder.agent.investigator import AgenticInvestigator
from case_builder.agent.semantic_verifier import SemanticAuditOutput, SemanticEvidenceVerifier
from case_builder.agent.toolkit import LocalCodeGraphToolkit
from case_builder.analyzer import ProjectAnalyzer
from case_builder.client.base import ClientEntry, NetworkCall, ProjectBaseline, UIRules
from case_builder.client.vue_adapter import VueAdapter
from case_builder.config import EntryEvidenceBundle
from case_builder.exporter.repository import DeliveryRejected
from case_builder.graph.graph_slicer import BackendSlice
from case_builder.model.entities import (
    CRITIC_GATE_VERSION,
    BusinessRuleEntity,
    CodeAnchor,
    FeatureAsset,
    FeaturePatchOutput,
    Stage1BusinessRuleEntity,
    SubUseCaseSpec,
    TableSchemaEntity,
    TestCaseEntity,
    UnifiedFeatureOutput,
    apply_feature_patch,
)
from case_builder.model.provider import (
    GatewayRequestError,
    IModelProvider,
    TurnResponse,
    UniversalOpenAICompatibleProvider,
    _cached_json_schema,
    llm_call_stage,
    record_llm_timings,
    summarize_llm_timings,
)
from case_builder.model.schema_prompt import render_pydantic_prompt_template
from case_builder.orchestrator import PipelineOrchestrator


def _http_resp(msg: Dict[str, Any], *, usage: Dict[str, Any] | None = None, choices: list | None = None, finish_reason: str = "stop"):
    r = MagicMock()
    r.raise_for_status.return_value = None
    payload: Dict[str, Any] = {
        "choices": [{"finish_reason": finish_reason, "message": msg}] if choices is None else choices,
    }
    if usage is not None:
        payload["usage"] = usage
    r.json.return_value = payload
    return r


class TestPerfOptimizations(unittest.TestCase):
    def test_schema_prompt_preserves_full_enum_descriptions(self):
        tpl = render_pydantic_prompt_template(UnifiedFeatureOutput, indent=None, compact=True)
        self.assertIn("PERMISSION", tpl)
        self.assertIn("BACKEND_SERVICE", tpl)
        self.assertNotIn("PERMI...", tpl)
        self.assertNotIn("BACKEN...", tpl)

    def test_adaptive_explore_tiers_and_high_anomaly_enforcement(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "Page.vue").write_text("<template><div>ok</div></template>\n<script>export default {}</script>\n", encoding="utf-8")
            tk = LocalCodeGraphToolkit(tmp)
            tk.register_observed_file("Page.vue")
            entry = ClientEntry(entry_id="1", entry_title="演示", route_path="/demo", component_path="Page.vue")

            seen_calls: List[Dict[str, Any]] = []

            class _ZeroAnomProvider(IModelProvider):
                def __init__(self):
                    self.step = 0

                def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                              reasoning_effort=None, *, response_schema=None):
                    seen_calls.append({
                        "tools": bool(tools),
                        "schema": response_schema.__name__ if response_schema else None,
                        "last_user": messages[-1]["content"],
                    })
                    self.step += 1
                    if self.step == 1:
                        bad = {
                            "feature_name": "演示",
                            "menu_path": "/demo",
                            "api_endpoint": "无",
                            "business_rules": [{
                                "rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI",
                                "code_anchor": "Ghost.java:1", "description": "不存在",
                            }],
                            "test_cases": [{
                                "case_id": "TC_1", "type": "POSITIVE", "title": "t", "pre_condition": "p",
                                "input_and_steps": "s", "expected_ui": "u", "expected_db": "d", "related_rules": ["BR_1"],
                            }],
                        }
                        raw = json.dumps(bad, ensure_ascii=False)
                        return TurnResponse(content=raw, parsed_dict=bad, raw_assistant_msg={"role": "assistant", "content": raw})
                    patch_obj = {
                        "upsert_business_rules": [{
                            "rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI",
                            "code_anchor": "Page.vue:1", "description": "页面正常展示",
                        }],
                    }
                    raw = json.dumps(patch_obj, ensure_ascii=False)
                    return TurnResponse(content=raw, parsed_dict=patch_obj, raw_assistant_msg={"role": "assistant", "content": raw})

            inv = AgenticInvestigator(_ZeroAnomProvider(), max_steps=5, max_critic_retries=1, semantic_critic="off", split_stage2_parallel=False)
            asset, rep = inv.investigate_and_build("base", entry, tk, [], [], [], mode="full")
            self.assertTrue(rep.passed)
            self.assertFalse(seen_calls[0]["tools"])
            self.assertEqual(seen_calls[0]["schema"], "UnifiedFeatureOutput")
            self.assertTrue(seen_calls[1]["tools"])
            self.assertEqual(asset.agent_metadata["adaptive_explore_plan"]["initial_phase"], "SYNTHESIZE")
            self.assertEqual(asset.agent_metadata["patch_retries"], 1)

            low_anom = [AnomalySignal(code="ANOMALY_TRUNCATED_SLICE", severity="LOW", message="存在截断")]
            captured_tools: List[List[str]] = []
            captured_efforts: List[Any] = []

            class _CaptureProvider(IModelProvider):
                def __init__(self, with_tool_first: bool = False):
                    self.with_tool_first = with_tool_first
                    self.step = 0

                def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                              reasoning_effort=None, *, response_schema=None):
                    self.step += 1
                    captured_tools.append([t["function"]["name"] for t in (tools or [])])
                    captured_efforts.append(reasoning_effort)
                    if self.with_tool_first and self.step == 1 and tools:
                        from case_builder.model.provider import ToolCall
                        return TurnResponse(tool_calls=[ToolCall(id="c1", name="read_code_lines", arguments={"file_path": "Page.vue", "start": 1, "end": 5})])
                    ok = {
                        "feature_name": "演示", "menu_path": "/demo", "api_endpoint": "无",
                        "business_rules": [{"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "Page.vue:1", "description": "ok"}],
                    }
                    raw = json.dumps(ok, ensure_ascii=False)
                    return TurnResponse(content=raw, parsed_dict=ok, raw_assistant_msg={"role": "assistant", "content": raw})

            asset_light, _ = AgenticInvestigator(_CaptureProvider(), max_steps=5, semantic_critic="off").investigate_and_build(
                "base", entry, tk, low_anom, [], [], mode="srs", source_corpus="// ... (已截断)"
            )
            self.assertEqual(asset_light.agent_metadata["adaptive_explore_plan"]["initial_phase"], "SYNTHESIZE")

            asset_heavy, _ = AgenticInvestigator(_CaptureProvider(), max_steps=5, semantic_critic="off").investigate_and_build(
                "base", entry, tk, low_anom, [], [], mode="srs", source_corpus="// ... (已截断)\n// ... (已截断)"
            )
            self.assertEqual(asset_heavy.agent_metadata["adaptive_explore_plan"]["initial_phase"], "EXPLORE")
            self.assertEqual(asset_heavy.agent_metadata["adaptive_explore_plan"]["explore_budget"], 2)

            high_anom = [AnomalySignal(code="ANOMALY_ZERO_API", severity="HIGH", message="无API")]
            captured_tools.clear()
            captured_efforts.clear()
            asset_high, _ = AgenticInvestigator(_CaptureProvider(with_tool_first=True), max_steps=5, semantic_critic="off").investigate_and_build(
                "base", entry, tk, high_anom, [], [], mode="srs"
            )
            self.assertNotIn("ready_to_draft", captured_tools[0])
            self.assertIsNone(captured_efforts[0])
            self.assertTrue(asset_high.agent_metadata["adaptive_explore_plan"]["require_initial_tool_turn"])
            self.assertEqual(asset_high.agent_metadata["explore_steps"], 1)

    def test_evidence_fidelity_excerpt_outward_expansion_semantic_bridge_and_all_inferred_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            cg = Path(tmp, ".codegraph")
            cg.mkdir()
            db = cg / "codegraph.db"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE nodes (id TEXT, kind TEXT, name TEXT, file_path TEXT, start_line INTEGER, end_line INTEGER)")
            conn.execute("INSERT INTO nodes VALUES ('n1', 'method', 'checkA', 'Svc.java', 2, 4)")
            conn.commit()
            conn.close()

            svc = Path(tmp, "Svc.java")
            svc.write_text(
                "\n".join([
                    "class Svc {",
                    "  void checkA() {",
                    "    if (a < 0) throw new RuntimeException();",
                    "  }",
                    "",
                    "  /** 校验B */",
                    "  void checkB() {",
                    "    if (b > 10) throw new RuntimeException();",
                    "  }",
                    "  void secretFiveLine() {",
                    "    int x = 1;",
                    "    int y = 2;",
                    "    if (x + y > 3) return;",
                    "  }",
                    "  void tail() { return; }",
                    "}",
                ]) + "\n",
                encoding="utf-8",
            )
            ctx = EvidenceContext(
                observed_files={"Svc.java"},
                observed_ranges={"Svc.java": [(2, 4), (7, 9), (15, 15)]},
                project_root=tmp,
                require_test_cases=False,
                has_high_anomalies=True,
            )
            idx = ObservedSourceIndex(ctx)

            ex = idx.extract_excerpt(CodeAnchor(file="Svc.java", line_start=2, line_end=9), radius=0, max_lines=20, expand_enclosing=True)
            self.assertIsNotNone(ex)
            self.assertIn("8:     if (b > 10)", ex)

            ok_bridge, _ = idx.is_range_observed(svc.resolve(), 2, 9)
            self.assertTrue(ok_bridge)

            ok_code_gap, _ = idx.is_range_observed(svc.resolve(), 7, 15)
            self.assertFalse(ok_code_gap)

            inferred_asset = FeatureAsset(
                feature_name="报告", menu_path="/r", api_endpoint="POST /r",
                business_rules=[BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="BACKEND_SERVICE", code_anchor="【契约推演】POST /r", description="推演")],
            )
            rep = CriticValidator.verify_with_context(inferred_asset, ctx)
            self.assertFalse(rep.passed)
            self.assertIn("HIGH_ANOMALY_ALL_INFERRED", {f.code for f in rep.findings})
            self.assertFalse(rep.memory_safe)

    def test_duplicate_tool_read_interception_and_outline_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "A.java").write_text("\n".join(f"int line_{i} = {i};" for i in range(1, 31)), encoding="utf-8")
            tk = LocalCodeGraphToolkit(tmp)
            first = tk.read_code_lines("A.java", 1, 20)
            self.assertIn("int line_10 = 10;", first)
            dup = tk.read_code_lines("A.java", 5, 15)
            self.assertIn("完整读取过", dup)
            outline = tk.outline_file("A.java")
            self.assertIn("read_code_lines", outline)

    def test_fake_stop_truncation_detection_and_isolated_format_retry(self):
        prov = UniversalOpenAICompatibleProvider("http://127.0.0.1:8000/v1", "k", "m", max_retries=2)
        sess = MagicMock()
        sess.post.side_effect = [
            _http_resp(
                {"role": "assistant", "content": '{"feature_name":"A","menu_path":"/a","api_endpoint":"POST /a","business_rules":[{"rule_id":"BR_1"'},
                usage={"prompt_tokens": 50, "completion_tokens": 16384},
                finish_reason="stop",
            ),
            _http_resp(
                {"role": "assistant", "content": json.dumps({
                    "feature_name": "A", "menu_path": "/a", "api_endpoint": "POST /a",
                    "business_rules": [{"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "A.vue:1", "description": "ok"}],
                }, ensure_ascii=False)},
                usage={"prompt_tokens": 50, "completion_tokens": 40},
                finish_reason="stop",
            ),
        ]
        timings: List[Dict[str, Any]] = []
        with patch.object(prov, "_get_session", return_value=sess), tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "A.vue").write_text("<template><div/></template>\n", encoding="utf-8")
            tk = LocalCodeGraphToolkit(tmp)
            tk.register_observed_file("A.vue")
            entry = ClientEntry(entry_id="1", entry_title="A", route_path="/a", component_path="A.vue")
            with record_llm_timings(timings):
                inv2 = AgenticInvestigator(prov, max_steps=2, max_critic_retries=0, semantic_critic="off")
                asset, rep = inv2.investigate_and_build("base", entry, tk, [], [], [], mode="srs")
            self.assertTrue(rep.passed)
            self.assertEqual(asset.agent_metadata["critic_retries"], 0)
            self.assertTrue(timings[0]["truncated"])
            self.assertTrue(timings[0]["at_token_limit"])

    def test_semantic_verifier_multi_anchor_micro_batch_and_speculative_parallel_stage2(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "Page.vue").write_text(
                "<template><button :disabled=\"sendDisabled\">发送</button></template>\n"
                "<script>export default { computed: { sendDisabled() { return !this.input.trim() } } }</script>\n",
                encoding="utf-8",
            )
            Path(tmp, "Svc.java").write_text(
                "\n".join([
                    "public void f1() { if (a > 10) throw new RuntimeException(); }",
                    "public void f2() { if (b > 20) throw new RuntimeException(); }",
                    "public void f3() { if (c > 30) throw new RuntimeException(); }",
                    "public void f4() { if (d > 40) throw new RuntimeException(); }",
                ]) + "\n",
                encoding="utf-8",
            )
            tk = LocalCodeGraphToolkit(tmp)
            tk.register_observed_file("Page.vue")
            tk.register_observed_file("Svc.java")
            entry = ClientEntry(entry_id="1", entry_title="测试", route_path="/t", component_path="Page.vue")

            asset_4 = FeatureAsset(
                feature_name="测试", menu_path="/t", api_endpoint="POST /t",
                sub_use_cases=[SubUseCaseSpec(use_case_name="表单", scene_type="FORM", case_business_rules="校验")],
                business_rules=[
                    BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="BACKEND_SERVICE", code_anchor="Page.vue:1; Svc.java:1", description="a<=10"),
                    BusinessRuleEntity(rule_id="BR_2", rule_type="VALIDATION", tier="BACKEND_SERVICE", code_anchor="Svc.java:2", description="b<=20"),
                    BusinessRuleEntity(rule_id="BR_3", rule_type="VALIDATION", tier="BACKEND_SERVICE", code_anchor="Svc.java:3", description="c<=30"),
                    BusinessRuleEntity(rule_id="BR_4", rule_type="VALIDATION", tier="BACKEND_SERVICE", code_anchor="Svc.java:4", description="d<=40"),
                ],
            )
            ctx = EvidenceContext(
                observed_files={"Page.vue", "Svc.java"},
                project_root=tmp,
                source_corpus="### 组件模板 (Page.vue)\n```html\n1: <template><button :disabled=\"sendDisabled\">发送</button></template>\n```",
            )
            items = SemanticEvidenceVerifier.extract_items(asset_4, ctx)
            self.assertIn("Page.vue", items[0].code_excerpt)
            self.assertIn("Svc.java", items[0].code_excerpt)

            class _ParallelMockProvider(IModelProvider):
                def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                              reasoning_effort=None, *, response_schema=None):
                    sname = response_schema.__name__ if response_schema else ""
                    UniversalOpenAICompatibleProvider._emit_llm_timing(
                        1, {"prompt_tokens": 10, "completion_tokens": 10},
                        has_tools=bool(tools), has_schema=bool(response_schema), truncated=False,
                    )
                    if sname == "SemanticAuditOutput":
                        payload = json.loads(messages[1]["content"])
                        verdicts = [
                            {"rule_id": r["rule_id"], "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "ok"}
                            for r in (payload.get("rules") or [])
                        ]
                        raw = json.dumps({"verdicts": verdicts}, ensure_ascii=False)
                        return TurnResponse(content=raw, parsed_dict=json.loads(raw), raw_assistant_msg={"role": "assistant", "content": raw})
                    if sname == "Stage2TestCasesOutput":
                        tc = {"test_cases": [{
                            "case_id": "TC_1", "type": "POSITIVE", "title": "正常", "pre_condition": "p",
                            "input_and_steps": "s", "expected_ui": "u", "expected_db": "d", "related_rules": ["BR_1"],
                        }]}
                        raw = json.dumps(tc, ensure_ascii=False)
                        return TurnResponse(content=raw, parsed_dict=tc, raw_assistant_msg={"role": "assistant", "content": raw})
                    srs = {
                        "feature_name": "测试", "menu_path": "/t", "api_endpoint": "POST /t",
                        "sub_use_cases": [{"use_case_name": "表单", "scene_type": "FORM", "case_business_rules": "校验"}],
                        "business_rules": [
                            {"rule_id": f"BR_{i}", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE", "code_anchor": f"Svc.java:{min(i, 4)}", "description": f"rule {i}"}
                            for i in range(1, 10)
                        ],
                    }
                    raw = json.dumps(srs, ensure_ascii=False)
                    return TurnResponse(content=raw, parsed_dict=srs, raw_assistant_msg={"role": "assistant", "content": raw})

            timings: List[Dict[str, Any]] = []
            prov = _ParallelMockProvider()
            inv = AgenticInvestigator(prov, max_steps=2, semantic_critic="strict", split_stage2_parallel=True)
            with record_llm_timings(timings):
                asset_sync, rep_sync = inv.investigate_and_build("base", entry, tk, [], [], [], mode="full")
            self.assertTrue(rep_sync.passed)
            self.assertTrue(asset_sync.agent_metadata.get("speculative_stage2_parallel"))
            self.assertEqual(len(asset_sync.test_cases), 1)
            self.assertEqual(asset_sync.agent_metadata["semantic_verified_ratio"], 1.0)
            sem_timings = [t for t in timings if t["stage"] == "SEMANTIC"]
            self.assertEqual(len(sem_timings), 3)
            self.assertTrue(any(t["stage"] == "STAGE2" for t in timings))

    def test_route_boundary_isolation_universal_dead_import_pruning_and_deterministic_appendix(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "api"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "router"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "Common", "cCheckbox"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "Main", "lib"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "Main", "libFile"), exist_ok=True)

            Path(tmp, "src", "api", "common.js").write_text(
                "import request from '@/utils/request'\n"
                "export const workflowCall = (d) => request({ url: '/common/workflowCall', method: 'post', data: d })\n",
                encoding="utf-8",
            )
            Path(tmp, "src", "api", "biz.js").write_text(
                "import request from '@/utils/request'\n"
                "export const queryList = (d) => request({ url: '/biz/list', method: 'post', data: d })\n"
                "export const unusedBiz = (d) => request({ url: '/biz/unused', method: 'post', data: d })\n",
                encoding="utf-8",
            )
            Path(tmp, "src", "api", "file.js").write_text(
                "import request from '@/utils/request'\n"
                "export const queryFiles = (d) => request({ url: '/file/list', method: 'post', data: d })\n",
                encoding="utf-8",
            )
            Path(tmp, "src", "views", "Common", "cCheckbox", "index.vue").write_text(
                "<template><div @click=\"onClick\">box</div></template>\n"
                "<script>\n"
                "import { workflowCall } from '@/api/common'\n"
                "export default { methods: { onClick() { this.$emit('click') } } }\n"
                "</script>\n",
                encoding="utf-8",
            )
            Path(tmp, "src", "views", "Main", "libFile", "index.vue").write_text(
                "<template><div>file</div></template>\n"
                "<script>\n"
                "import { queryFiles } from '@/api/file'\n"
                "export default { created() { queryFiles({}) } }\n"
                "</script>\n",
                encoding="utf-8",
            )
            Path(tmp, "src", "views", "Main", "lib", "index.vue").write_text(
                "<template><div><c-checkbox /><lib-file /></div></template>\n"
                "<script>\n"
                "import cCheckbox from '@/views/Common/cCheckbox/index.vue'\n"
                "import LibFile from '@/views/Main/libFile/index.vue'\n"
                "import { workflowCall } from '@/api/common'\n"
                "import { queryList, unusedBiz } from '@/api/biz'\n"
                "export default { components: { cCheckbox, LibFile }, created() { queryList({}) } }\n"
                "</script>\n",
                encoding="utf-8",
            )
            Path(tmp, "src", "router", "index.js").write_text(
                "export default [\n"
                "  { path: '/Common/cCheckbox/', component: () => import('@/views/Common/cCheckbox/index.vue'), meta: { title: '复选框' } },\n"
                "  { path: '/Main/lib/', component: () => import('@/views/Main/lib/index.vue'), meta: { title: '知识库' } },\n"
                "  { path: '/Main/libFile/', component: () => import('@/views/Main/libFile/index.vue'), meta: { title: '知识文件库' } },\n"
                "]\n",
                encoding="utf-8",
            )

            va = VueAdapter()
            entries = va.discover_entries(tmp)
            self.assertEqual([e.route_path for e in entries], ["/Main/lib/", "/Main/libFile/"])

            ui = va.extract_ui_rules(tmp, "src/views/Main/lib/index.vue")
            self.assertIn("src/views/Common/cCheckbox/index.vue", ui.aggregated_components)
            self.assertNotIn("src/views/Main/libFile/index.vue", ui.aggregated_components)
            self.assertEqual([r["route_path"] for r in ui.child_entry_refs], ["/Main/libFile/"])

            calls = va.extract_network_calls(tmp, "src/views/Main/lib/index.vue")
            self.assertEqual([(c.method, c.path) for c in calls], [("POST", "/biz/list")])

            asset = FeatureAsset(feature_name="知识库", menu_path="/Main/lib/", api_endpoint="POST /biz/list")
            bslice = BackendSlice(
                matched=True,
                route_name="POST /biz/list",
                route_method="POST",
                route_path="/biz/list",
                controller_file="BizController.java",
                table_schemas=[TableSchemaEntity(table_name="kb_base", entity_name="KbBase", primary_key="id")],
            )
            ProjectAnalyzer.enrich_deterministic_appendix(
                asset, ui, network_calls=calls, backend_slices=[bslice],
            )
            self.assertEqual([c.endpoint for c in asset.api_contracts], ["POST /biz/list"])
            self.assertEqual(asset.api_contracts[0].grounding_type, "源码实证")
            self.assertEqual([t.table_name for t in asset.table_schemas], ["kb_base"])

    def test_provider_concurrency_cap_and_http_error_detail(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        import time
        from unittest.mock import MagicMock, patch
        import requests
        from case_builder.model.provider import GatewayRequestError, UniversalOpenAICompatibleProvider

        prov = UniversalOpenAICompatibleProvider(
            base_url="http://localhost:9999/v1",
            api_key="test-key",
            model_name="test-model",
            max_retries=1,
            max_concurrency=2,
        )
        lock = threading.Lock()
        active = 0
        peak = 0

        def fake_post(url, headers=None, json=None, timeout=None):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.03)
            with lock:
                active -= 1
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            resp.json.return_value = {
                "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }
            return resp

        fake_sess = MagicMock()
        fake_sess.post.side_effect = fake_post
        with patch.object(prov, "_get_session", return_value=fake_sess):
            with ThreadPoolExecutor(max_workers=6) as pool:
                futs = [pool.submit(prov._post_and_collect_message_with_usage, {}, {}, 100) for _ in range(6)]
                for f in futs:
                    f.result()
        self.assertLessEqual(peak, 2)

        err_resp = MagicMock()
        err_resp.status_code = 400
        err_resp.text = "invalid payload detail: bad parameter"
        http_err = requests.exceptions.HTTPError("400 Client Error", response=err_resp)
        bad_sess = MagicMock()
        bad_sess.post.side_effect = http_err
        with patch.object(prov, "_get_session", return_value=bad_sess):
            with self.assertRaises(GatewayRequestError) as ctx:
                prov._request_with_retries_with_usage({}, {}, 100)
            self.assertIn("invalid payload detail", str(ctx.exception))

    def test_semantic_verifier_srs_body_dedicated_prompt_and_fault_isolation(self):
        from case_builder.agent.semantic_verifier import SRS_BODY_VERIFIER_SYSTEM_PROMPT

        with tempfile.TemporaryDirectory() as tmp:
            src_path = Path(tmp) / "App.java"
            src_path.write_text("\n".join([f"int line{i} = {i};" for i in range(1, 25)]), encoding="utf-8")

            rules = [
                BusinessRuleEntity(
                    rule_id=f"BR-00{i}",
                    rule_type="VALIDATION",
                    tier="BACKEND_SERVICE",
                    description=f"rule {i}",
                    code_anchor=f"App.java:{i}",
                    grounding_type="源码实证",
                )
                for i in range(1, 10)
            ]
            asset = FeatureAsset(
                feature_name="测试页",
                menu_path="/test",
                api_endpoint="POST /test",
                business_rules=rules,
                sub_use_cases=[
                    SubUseCaseSpec(
                        use_case_name="提交",
                        scene_type="FORM",
                        case_business_rules="提交校验长度不超过20",
                    )
                ],
            )
            ctx = EvidenceContext(observed_files={"App.java"}, project_root=tmp)

            seen_body_prompts = []

            class StubProvider:
                def chat_turn(self, messages, **kwargs):
                    sys_msg = messages[0]["content"]
                    payload = json.loads(messages[1]["content"])
                    if not payload.get("rules") and "srs_claims" in payload:
                        seen_body_prompts.append(sys_msg)
                        return TurnResponse(content="", truncated=True, parsed_dict=None)
                    return TurnResponse(
                        content="{}",
                        parsed_dict={
                            "verdicts": [
                                {"rule_id": r["rule_id"], "reason": "ok", "evidence_quote": "", "verdict": "SUPPORTED"}
                                for r in payload["rules"]
                            ]
                        },
                    )

            prov = StubProvider()
            res_sync = SemanticEvidenceVerifier.verify(asset, ctx, prov, mode="strict")
            self.assertEqual(res_sync.supported_count, 9)
            self.assertEqual(res_sync.verified_ratio, 1.0)
            body_skips = [f for f in res_sync.findings if f.code == "SEMANTIC_BODY_CHECK_SKIPPED"]
            self.assertEqual(len(body_skips), 1)
            self.assertFalse(body_skips[0].blocks_memory)
            self.assertTrue(any(p == SRS_BODY_VERIFIER_SYSTEM_PROMPT for p in seen_body_prompts))

    def test_extract_items_supports_six_anchors_and_merges_adjacent(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "App.java").write_text(
                "\n".join([f"int line_{i} = {i};" for i in range(1, 130)]) + "\n",
                encoding="utf-8",
            )
            asset = FeatureAsset(
                feature_name="多段锚点页",
                menu_path="/m",
                api_endpoint="POST /m",
                business_rules=[
                    BusinessRuleEntity(
                        rule_id="BR_MULTI",
                        rule_type="VALIDATION",
                        tier="BACKEND_SERVICE",
                        description="覆盖多段行区间",
                        code_anchor="App.java:5-8,10-12,30-32,50-52,70-72,90-92,110-112,125-127",
                        grounding_type="源码实证",
                    )
                ],
            )
            ctx = EvidenceContext(observed_files={"App.java"}, project_root=tmp)
            items = SemanticEvidenceVerifier.extract_items(asset, ctx)
            self.assertEqual(len(items), 1)
            self.assertIn("5: int line_5 = 5;", items[0].code_excerpt)
            self.assertIn("12: int line_12 = 12;", items[0].code_excerpt)
            self.assertIn("90: int line_90 = 90;", items[0].code_excerpt)
            self.assertIn("110: int line_110 = 110;", items[0].code_excerpt)
            self.assertNotIn("125: int line_125 = 125;", items[0].code_excerpt)

    def test_semantic_micro_batch_isolation_and_binary_split_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "Svc.java").write_text(
                "\n".join([f"void m{i}() {{}}" for i in range(1, 20)]) + "\n",
                encoding="utf-8",
            )
            rules = [
                BusinessRuleEntity(
                    rule_id=f"BR_{i}",
                    rule_type="VALIDATION",
                    tier="BACKEND_SERVICE",
                    description=f"规则 {i}",
                    code_anchor=f"Svc.java:{i}",
                    grounding_type="源码实证",
                )
                for i in range(1, 12)
            ]
            asset = FeatureAsset(feature_name="微批隔离", menu_path="/iso", api_endpoint="POST /iso", business_rules=rules)
            ctx = EvidenceContext(observed_files={"Svc.java"}, project_root=tmp)

            class _IsolatedProvider(IModelProvider):
                def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                              reasoning_effort=None, *, response_schema=None):
                    payload = json.loads(messages[1]["content"])
                    rids = [r["rule_id"] for r in (payload.get("rules") or [])]
                    if rids == [f"BR_{i}" for i in range(1, 9)]:
                        verdicts = [
                            {"rule_id": "BR_1", "verdict": "CONTRADICTED", "reason": "条件写反", "evidence_quote": "void m1() {}"},
                            *[
                                {"rule_id": f"BR_{i}", "verdict": "SUPPORTED", "reason": "一致", "evidence_quote": f"void m{i}() {{}}"}
                                for i in range(2, 9)
                            ],
                        ]
                        raw = json.dumps({"verdicts": verdicts}, ensure_ascii=False)
                        return TurnResponse(content=raw, parsed_dict={"verdicts": verdicts}, raw_assistant_msg={"role": "assistant", "content": raw})
                    if rids == ["BR_9", "BR_10", "BR_11"]:
                        return TurnResponse(content="", parsed_dict=None, truncated=True, raw_assistant_msg={"role": "assistant", "content": ""})
                    if rids == ["BR_9"]:
                        verdicts = [{"rule_id": "BR_9", "verdict": "SUPPORTED", "reason": "一致", "evidence_quote": "void m9() {}"}]
                        raw = json.dumps({"verdicts": verdicts}, ensure_ascii=False)
                        return TurnResponse(content=raw, parsed_dict={"verdicts": verdicts}, raw_assistant_msg={"role": "assistant", "content": raw})
                    if rids == ["BR_10", "BR_11"]:
                        return TurnResponse(content="", parsed_dict=None, truncated=True, raw_assistant_msg={"role": "assistant", "content": ""})
                    if rids == ["BR_10"]:
                        verdicts = [{"rule_id": "BR_10", "verdict": "SUPPORTED", "reason": "一致", "evidence_quote": "void m10() {}"}]
                        raw = json.dumps({"verdicts": verdicts}, ensure_ascii=False)
                        return TurnResponse(content=raw, parsed_dict={"verdicts": verdicts}, raw_assistant_msg={"role": "assistant", "content": raw})
                    if rids == ["BR_1", "BR_11"]:
                        return TurnResponse(content="", parsed_dict=None, truncated=True, raw_assistant_msg={"role": "assistant", "content": ""})
                    if rids == ["BR_1"]:
                        verdicts = [{"rule_id": "BR_1", "verdict": "CONTRADICTED", "reason": "条件写反", "evidence_quote": "void m1() {}"}]
                        raw = json.dumps({"verdicts": verdicts}, ensure_ascii=False)
                        return TurnResponse(content=raw, parsed_dict={"verdicts": verdicts}, raw_assistant_msg={"role": "assistant", "content": raw})
                    if rids == ["BR_11"]:
                        return TurnResponse(content="", parsed_dict=None, truncated=True, raw_assistant_msg={"role": "assistant", "content": ""})
                    return TurnResponse(content='{"verdicts":[]}', parsed_dict={"verdicts": []}, raw_assistant_msg={"role": "assistant", "content": '{"verdicts":[]}'})

            res = SemanticEvidenceVerifier.verify(asset, ctx, _IsolatedProvider(), mode="strict")
            self.assertEqual(res.contradicted_count, 1)
            self.assertTrue(any(f.code == "SEMANTIC_CONTRADICTION" and "BR_1" in f.message for f in res.findings))
            self.assertTrue(any(f.code == "SEMANTIC_BATCH_SKIPPED" and "BR_11" in f.message for f in res.findings))
            self.assertNotIn("SEMANTIC_VERIFIER_SKIPPED", {f.code for f in res.findings})

    def test_semantic_batch_max_tokens_scales_with_rule_count(self):
        self.assertEqual(SemanticEvidenceVerifier._batch_max_tokens(True, 0), 8192)
        self.assertEqual(SemanticEvidenceVerifier._batch_max_tokens(True, 3), 8192)
        self.assertEqual(SemanticEvidenceVerifier._batch_max_tokens(True, 5), 10240)
        self.assertEqual(SemanticEvidenceVerifier._batch_max_tokens(True, 8), 16384)
        self.assertEqual(SemanticEvidenceVerifier._batch_max_tokens(True, 12), 16384)
        self.assertEqual(SemanticEvidenceVerifier._batch_max_tokens(False, 2), 16384)

    def test_semantic_two_stage_cascade_escalates_only_flagged_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "Svc.java").write_text("void a() {}\nvoid b() {}\n", encoding="utf-8")
            rules = [
                BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="BACKEND_SERVICE", description="r1", code_anchor="Svc.java:1", grounding_type="源码实证"),
                BusinessRuleEntity(rule_id="BR_2", rule_type="VALIDATION", tier="BACKEND_SERVICE", description="r2", code_anchor="Svc.java:2", grounding_type="源码实证"),
            ]
            asset = FeatureAsset(feature_name="级联盲审", menu_path="/cas", api_endpoint="POST /cas", business_rules=rules)
            ctx = EvidenceContext(observed_files={"Svc.java"}, project_root=tmp)
            calls: List[Tuple[List[str], Optional[str]]] = []

            class _CascadeProvider(IModelProvider):
                def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                              reasoning_effort=None, *, response_schema=None):
                    payload = json.loads(messages[1]["content"])
                    rids = [r["rule_id"] for r in (payload.get("rules") or [])]
                    calls.append((rids, reasoning_effort))
                    if reasoning_effort == "none":
                        verdicts = [
                            {"rule_id": "BR_1", "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "void a() {}"},
                            {"rule_id": "BR_2", "verdict": "CONTRADICTED", "reason": "疑似矛盾", "evidence_quote": "void b() {}"},
                        ]
                    else:
                        verdicts = [
                            {"rule_id": "BR_2", "verdict": "CONTRADICTED", "reason": "确认矛盾", "evidence_quote": "void b() {}"},
                        ]
                    raw = json.dumps({"verdicts": verdicts}, ensure_ascii=False)
                    return TurnResponse(content=raw, parsed_dict={"verdicts": verdicts}, raw_assistant_msg={"role": "assistant", "content": raw})

            res = SemanticEvidenceVerifier.verify(asset, ctx, _CascadeProvider(), mode="strict")
            self.assertEqual(calls, [(["BR_1", "BR_2"], "none"), (["BR_2"], None)])
            self.assertEqual(res.supported_count, 1)
            self.assertEqual(res.contradicted_count, 1)

    def test_loop_truncation_does_not_pollute_history_messages(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "Page.vue").write_text("<template><div>ok</div></template>\n", encoding="utf-8")
            tk = LocalCodeGraphToolkit(tmp)
            tk.register_observed_file("Page.vue")
            entry = ClientEntry(entry_id="1", entry_title="演示", route_path="/demo", component_path="Page.vue")

            seen_histories: List[List[Dict[str, Any]]] = []
            huge_truncated = '{"feature_name":"演示"' + ("x" * 10000)

            class _TruncThenOkProvider(IModelProvider):
                def __init__(self):
                    self.step = 0

                def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                              reasoning_effort=None, *, response_schema=None):
                    seen_histories.append(list(messages))
                    self.step += 1
                    if self.step == 1:
                        return TurnResponse(
                            content=huge_truncated,
                            parsed_dict=None,
                            truncated=True,
                            raw_assistant_msg={"role": "assistant", "content": huge_truncated},
                        )
                    ok = {
                        "feature_name": "演示", "menu_path": "/demo", "api_endpoint": "无",
                        "business_rules": [{"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "Page.vue:1", "description": "ok"}],
                    }
                    raw = json.dumps(ok, ensure_ascii=False)
                    return TurnResponse(content=raw, parsed_dict=ok, raw_assistant_msg={"role": "assistant", "content": raw})

            inv = AgenticInvestigator(_TruncThenOkProvider(), max_steps=3, max_critic_retries=0, semantic_critic="off", adaptive_explore=False)
            asset, rep = inv.investigate_and_build("base", entry, tk, [], [], [], mode="srs")
            self.assertTrue(rep.passed)
            turn2_blob = "\n".join(str(m.get("content") or "") for m in seen_histories[1])
            self.assertNotIn("x" * 2000, turn2_blob)
            self.assertIn("已丢弃残缺正文", turn2_blob)

    def test_patch_truncation_falls_back_to_previous_draft(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "Page.vue").write_text("<template><div>ok</div></template>\n", encoding="utf-8")
            tk = LocalCodeGraphToolkit(tmp)
            tk.register_observed_file("Page.vue")
            entry = ClientEntry(entry_id="1", entry_title="演示", route_path="/demo", component_path="Page.vue")

            class _RejectThenPatchTruncProvider(IModelProvider):
                def __init__(self):
                    self.step = 0

                def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                              reasoning_effort=None, *, response_schema=None):
                    self.step += 1
                    if self.step == 1:
                        draft = {
                            "feature_name": "演示", "menu_path": "/demo", "api_endpoint": "无",
                            "business_rules": [{"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "Ghost.java:1", "description": "待修正"}],
                        }
                        raw = json.dumps(draft, ensure_ascii=False)
                        return TurnResponse(content=raw, parsed_dict=draft, raw_assistant_msg={"role": "assistant", "content": raw})
                    return TurnResponse(
                        content='{"upsert_business_rules":[{"rule_id":"BR_1"',
                        parsed_dict=None,
                        truncated=True,
                        raw_assistant_msg={"role": "assistant", "content": '{"upsert_business_rules":[{"rule_id":"BR_1"'},
                    )

            inv = AgenticInvestigator(_RejectThenPatchTruncProvider(), max_steps=4, max_critic_retries=1, semantic_critic="off", adaptive_explore=False)
            asset, rep = inv.investigate_and_build("base", entry, tk, [], [], [], mode="srs")
            self.assertEqual(asset.feature_name, "演示")
            self.assertFalse(rep.passed)
            self.assertIn("patch_abort_reason", asset.agent_metadata)
            self.assertIn("已回退保留上一轮草稿", asset.agent_metadata["patch_abort_reason"])


    def test_semantic_cascade_preserves_pass1_contradiction_when_pass2_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "Svc.java").write_text("void a() {}\nvoid b() {}\n", encoding="utf-8")
            rules = [
                BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="BACKEND_SERVICE", description="r1", code_anchor="Svc.java:1", grounding_type="源码实证"),
                BusinessRuleEntity(rule_id="BR_2", rule_type="VALIDATION", tier="BACKEND_SERVICE", description="r2", code_anchor="Svc.java:2", grounding_type="源码实证"),
            ]
            asset = FeatureAsset(feature_name="级联保护", menu_path="/cas", api_endpoint="POST /cas", business_rules=rules)
            ctx = EvidenceContext(observed_files={"Svc.java"}, project_root=tmp)

            class _Pass2GatewayFailProvider(IModelProvider):
                def __init__(self):
                    self.calls = 0

                def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                              reasoning_effort=None, *, response_schema=None):
                    self.calls += 1
                    # Pass 1 使用 reasoning_effort="none"，Pass 2 使用 None。
                    if reasoning_effort is None:
                        raise GatewayRequestError("gateway rejected payload: bad parameter")
                    verdicts = [
                        {"rule_id": "BR_1", "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "void a() {}"},
                        {"rule_id": "BR_2", "verdict": "CONTRADICTED", "reason": "条件写反", "evidence_quote": "void b() {}"},
                    ]
                    raw = json.dumps({"verdicts": verdicts}, ensure_ascii=False)
                    return TurnResponse(content=raw, parsed_dict={"verdicts": verdicts}, raw_assistant_msg={"role": "assistant", "content": raw})

            res = SemanticEvidenceVerifier.verify(asset, ctx, _Pass2GatewayFailProvider(), mode="strict")
            self.assertEqual(res.contradicted_count, 1)
            contradictions = [f for f in res.findings if f.code == "SEMANTIC_CONTRADICTION"]
            self.assertEqual(len(contradictions), 1)
            self.assertEqual(contradictions[0].severity, "ISSUE")

    def test_semantic_cascade_normalizes_rule_id_case_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "Svc.java").write_text("void a() {}\nvoid b() {}\n", encoding="utf-8")
            rules = [
                BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="BACKEND_SERVICE", description="r1", code_anchor="Svc.java:1", grounding_type="源码实证"),
                BusinessRuleEntity(rule_id="BR_2", rule_type="VALIDATION", tier="BACKEND_SERVICE", description="r2", code_anchor="Svc.java:2", grounding_type="源码实证"),
            ]
            asset = FeatureAsset(feature_name="级联大小写", menu_path="/case", api_endpoint="POST /case", business_rules=rules)
            ctx = EvidenceContext(observed_files={"Svc.java"}, project_root=tmp)

            # (a) Pass 1 返回小写 br_2 且为 SUPPORTED：归一化后视为已支持，不升级、不重复调用 Pass 2。
            calls_a: List[Any] = []

            class _LowerSupportedProvider(IModelProvider):
                def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                              reasoning_effort=None, *, response_schema=None):
                    payload = json.loads(messages[1]["content"])
                    calls_a.append(([r["rule_id"] for r in (payload.get("rules") or [])], reasoning_effort))
                    verdicts = [
                        {"rule_id": "BR_1", "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "void a() {}"},
                        {"rule_id": "br_2", "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "void b() {}"},
                    ]
                    raw = json.dumps({"verdicts": verdicts}, ensure_ascii=False)
                    return TurnResponse(content=raw, parsed_dict={"verdicts": verdicts}, raw_assistant_msg={"role": "assistant", "content": raw})

            res_a = SemanticEvidenceVerifier.verify(asset, ctx, _LowerSupportedProvider(), mode="strict")
            self.assertEqual(res_a.supported_count, 2)
            self.assertEqual(len(calls_a), 1)

            # (b) Pass 1 返回小写 br_2 且为 UNVERIFIABLE：升级后 Pass 2 返回 BR_2 CONTRADICTED，
            #     最终以 Pass 2 矛盾结论为准，Pass 1 小写降级裁决不得覆盖。
            calls_b: List[Any] = []

            class _LowerUnverifiableProvider(IModelProvider):
                def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                              reasoning_effort=None, *, response_schema=None):
                    payload = json.loads(messages[1]["content"])
                    calls_b.append(([r["rule_id"] for r in (payload.get("rules") or [])], reasoning_effort))
                    if reasoning_effort == "none":
                        verdicts = [
                            {"rule_id": "BR_1", "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "void a() {}"},
                            {"rule_id": "br_2", "verdict": "UNVERIFIABLE", "reason": "证据不足", "evidence_quote": ""},
                        ]
                    else:
                        verdicts = [
                            {"rule_id": "BR_2", "verdict": "CONTRADICTED", "reason": "确认矛盾", "evidence_quote": "void b() {}"},
                        ]
                    raw = json.dumps({"verdicts": verdicts}, ensure_ascii=False)
                    return TurnResponse(content=raw, parsed_dict={"verdicts": verdicts}, raw_assistant_msg={"role": "assistant", "content": raw})

            res_b = SemanticEvidenceVerifier.verify(asset, ctx, _LowerUnverifiableProvider(), mode="strict")
            self.assertEqual(res_b.contradicted_count, 1)
            self.assertTrue(any(f.code == "SEMANTIC_CONTRADICTION" and "BR_2" in f.message for f in res_b.findings))

    def test_semantic_gateway_error_does_not_bisect_or_duplicate_findings(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "Svc.java").write_text(
                "\n".join([f"void m{i}() {{}}" for i in range(1, 20)]) + "\n",
                encoding="utf-8",
            )
            rules = [
                BusinessRuleEntity(
                    rule_id=f"BR_{i}", rule_type="VALIDATION", tier="BACKEND_SERVICE",
                    description=f"规则 {i}", code_anchor=f"Svc.java:{i}", grounding_type="源码实证",
                )
                for i in range(1, 9)
            ]
            asset = FeatureAsset(
                feature_name="网关失败", menu_path="/gw", api_endpoint="POST /gw",
                sub_use_cases=[SubUseCaseSpec(use_case_name="提交", scene_type="FORM", case_business_rules="提交校验")],
                business_rules=rules,
            )
            ctx = EvidenceContext(observed_files={"Svc.java"}, project_root=tmp)

            class _GatewayErrorProvider(IModelProvider):
                def __init__(self):
                    self.calls = 0

                def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                              reasoning_effort=None, *, response_schema=None):
                    self.calls += 1
                    raise GatewayRequestError("gateway rejected payload: bad parameter")

            prov = _GatewayErrorProvider()
            res = SemanticEvidenceVerifier.verify(asset, ctx, prov, mode="strict")
            # Pass 1 一次 + Pass 2 一次，绝不因二分拆批放大到 8+ 次。
            self.assertLessEqual(prov.calls, 2)
            batch_skipped = [f for f in res.findings if f.code == "SEMANTIC_BATCH_SKIPPED"]
            self.assertEqual(len(batch_skipped), 8)
            self.assertEqual(res.omitted_count, 8)

    def test_semantic_degraded_flag_is_structured_and_not_spoofable_by_llm(self):
        # 送给大模型的 JSON Schema 不得暴露系统内部状态字段。
        schema_text = json.dumps(SemanticAuditOutput.model_json_schema(), ensure_ascii=False)
        self.assertNotIn('"degraded"', schema_text)
        self.assertNotIn('"omitted"', schema_text)

        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "Svc.java").write_text("void a() {}\n", encoding="utf-8")
            asset = FeatureAsset(
                feature_name="结构化降级",
                menu_path="/degrade",
                api_endpoint="POST /degrade",
                business_rules=[
                    BusinessRuleEntity(
                        rule_id="BR_1",
                        rule_type="VALIDATION",
                        tier="BACKEND_SERVICE",
                        description="校验 a",
                        code_anchor="Svc.java:1",
                        grounding_type="源码实证",
                    )
                ],
            )
            ctx = EvidenceContext(observed_files={"Svc.java"}, project_root=tmp)

            class _SpoofProvider(IModelProvider):
                def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                              reasoning_effort=None, *, response_schema=None):
                    # 大模型在 reason 里伪造“局部降级”，并直接夹带 degraded/omitted 字段。
                    verdicts = [{
                        "rule_id": "BR_1",
                        "verdict": "UNVERIFIABLE",
                        "reason": "局部降级：切片未包含依赖方法",
                        "evidence_quote": "",
                        "degraded": True,
                        "omitted": True,
                    }]
                    raw = json.dumps({"verdicts": verdicts}, ensure_ascii=False)
                    return TurnResponse(content=raw, parsed_dict=json.loads(raw),
                                        raw_assistant_msg={"role": "assistant", "content": raw})

            res = SemanticEvidenceVerifier.verify(asset, ctx, _SpoofProvider(), mode="strict")
            codes = {f.code for f in res.findings}
            self.assertNotIn("SEMANTIC_BATCH_SKIPPED", codes)
            self.assertIn("SEMANTIC_UNVERIFIABLE", codes)
            self.assertEqual(res.omitted_count, 0)
            self.assertEqual(res.unverifiable_count, 1)
            self.assertEqual(len(res.verdicts), 1)
            self.assertEqual(res.verdicts[0].verdict, "UNVERIFIABLE")
            self.assertIs(res.verdicts[0].degraded, False)
            self.assertIs(res.verdicts[0].omitted, False)

    def test_semantic_verifier_no_reason_keyword_inference(self):
        src_path = Path(__file__).resolve().parents[1] / "agent" / "semantic_verifier.py"
        src = src_path.read_text(encoding="utf-8")
        self.assertNotIn('"局部降级" in', src)
        self.assertNotIn('"漏判" in', src)
        self.assertNotIn('"未返回" in', src)

    def test_run_summary_stage_breakdown_includes_baseline_and_failed_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            class _UsageProvider(IModelProvider):
                def __init__(self):
                    self.calls = 0
                    self.prompt_tokens = 0
                    self.completion_tokens = 0

                def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                              reasoning_effort=None, *, response_schema=None):
                    self.calls += 1
                    self.prompt_tokens += 1
                    self.completion_tokens += 1
                    UniversalOpenAICompatibleProvider._emit_llm_timing(
                        1, {"prompt_tokens": 1, "completion_tokens": 1},
                        has_tools=bool(tools), has_schema=bool(response_schema), truncated=False,
                    )
                    return TurnResponse(content="{}", parsed_dict={}, raw_assistant_msg={"role": "assistant", "content": "{}"})

                def get_usage_stats(self) -> Dict[str, int]:
                    return {
                        "calls": self.calls,
                        "prompt_tokens": self.prompt_tokens,
                        "completion_tokens": self.completion_tokens,
                        "total_tokens": self.prompt_tokens + self.completion_tokens,
                        "retries": 0,
                        "length_truncations": 0,
                        "json_repairs": 0,
                    }

            provider = _UsageProvider()
            out_dir = os.path.join(tmp, "out")
            orch = PipelineOrchestrator(
                project_root=tmp, model_provider=provider, client_dir=tmp, output_dir=out_dir,
                auto_index=False, use_memory=False, verify_sql_dicts=False,
            )
            # build_feature 仅在 investigator 非 None 时继续；真实构建由 _prepare_feature_bundle 打桩接管。
            orch.investigator = object()

            ok_entry = ClientEntry(entry_id="ok", entry_title="成功页", route_path="/ok", component_path="ok.vue")
            bad_entry = ClientEntry(entry_id="bad", entry_title="失败页", route_path="/bad", component_path="bad.vue")

            def _baseline():
                with llm_call_stage("BASELINE"):
                    provider.chat_turn([])
                return ProjectBaseline()

            orch._ensure_project_baseline = _baseline

            def _prepare_then_fail(entry):
                with llm_call_stage("STAGE1"):
                    provider.chat_turn([])
                raise RuntimeError("boom mid-build")

            orch._prepare_feature_bundle = _prepare_then_fail

            orig_build = orch.build_feature

            def _dispatch(entry):
                if entry.entry_id == "ok":
                    timings: List[Dict[str, Any]] = []
                    with record_llm_timings(timings):
                        with llm_call_stage("STAGE1"):
                            provider.chat_turn([])
                    return FeatureAsset(
                        feature_name=entry.entry_title,
                        menu_path=entry.route_path,
                        api_endpoint="无",
                        test_cases=[dict(case_id="TC_1", type="POSITIVE", title="t", pre_condition="p",
                                         input_and_steps="s", expected_ui="u", expected_db="d")],
                        agent_metadata={
                            "critic_passed": True,
                            "critic_gate_version": CRITIC_GATE_VERSION,
                            "llm_timings": list(timings),
                        },
                    )
                return orig_build(entry)

            with patch.object(orch, "scan_entries", return_value=[ok_entry, bad_entry]), \
                    patch.object(orch, "build_feature", side_effect=_dispatch):
                assets = orch.run_pipeline(workers=1)

            self.assertEqual(len(assets), 1)
            summary = json.loads(Path(out_dir, "run_summary.json").read_text(encoding="utf-8"))
            breakdown = summary["llm_stage_breakdown"]
            self.assertEqual(breakdown["BASELINE"]["calls"], 1)
            self.assertEqual(breakdown["STAGE1"]["calls"], 2)
            total_calls = sum(info["calls"] for info in breakdown.values())
            self.assertEqual(total_calls, 3)
            self.assertEqual(summary["usage"]["calls"], total_calls)
            self.assertEqual(summary["entries"]["failed"], 1)

    def test_observed_source_index_reuses_sqlite_connection_and_closes_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            cg = Path(tmp, ".codegraph")
            cg.mkdir()
            db = cg / "codegraph.db"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE nodes (id TEXT, kind TEXT, name TEXT, file_path TEXT, start_line INTEGER, end_line INTEGER)")
            conn.execute("INSERT INTO nodes VALUES ('n1', 'method', 'first', 'Svc.java', 2, 4)")
            conn.execute("INSERT INTO nodes VALUES ('n2', 'method', 'second', 'Svc.java', 6, 8)")
            conn.commit()
            conn.close()

            Path(tmp, "Svc.java").write_text(
                "\n".join(f"int line_{i} = {i};" for i in range(1, 11)) + "\n",
                encoding="utf-8",
            )
            ctx = EvidenceContext(observed_files={"Svc.java"}, project_root=tmp)

            with patch("case_builder.agent.critic.sqlite3.connect", wraps=sqlite3.connect) as mock_connect:
                with ObservedSourceIndex(ctx) as idx:
                    ex1 = idx.extract_excerpt(
                        CodeAnchor(file="Svc.java", line_start=3), radius=0, max_lines=20, expand_enclosing=True
                    )
                    ex2 = idx.extract_excerpt(
                        CodeAnchor(file="Svc.java", line_start=7), radius=0, max_lines=20, expand_enclosing=True
                    )
                    self.assertIsNotNone(ex1)
                    self.assertIsNotNone(ex2)
                    self.assertIn("4: int line_4 = 4;", ex1)
                    self.assertIn("8: int line_8 = 8;", ex2)
                    self.assertIsNotNone(idx._db_conn)
                self.assertEqual(mock_connect.call_count, 1)
                self.assertTrue(any("mode=ro" in str(c.args[0]) for c in mock_connect.call_args_list))
                self.assertIsNone(idx._db_conn)

    def test_observed_source_index_nested_context_keeps_connection_until_outer_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Svc.java").write_text("class Svc {\n  void run() {}\n}\n", encoding="utf-8")
            cg_dir = root / ".codegraph"
            cg_dir.mkdir()
            db_path = cg_dir / "codegraph.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE nodes (id TEXT, file TEXT, start_line INT, end_line INT, kind TEXT)")
            conn.execute("INSERT INTO nodes VALUES ('n1', 'Svc.java', 1, 3, 'method')")
            conn.commit()
            conn.close()

            ctx = EvidenceContext(observed_files={"Svc.java"}, project_root=tmp, require_test_cases=False)
            with patch("case_builder.agent.critic.sqlite3.connect", wraps=sqlite3.connect) as mock_connect:
                with ObservedSourceIndex(ctx) as outer:
                    with outer as inner:
                        self.assertIs(outer, inner)
                        _ = inner.extract_excerpt(CodeAnchor(file="Svc.java", line_start=2), radius=0, max_lines=10, expand_enclosing=True)
                        self.assertIsNotNone(outer._db_conn)
                    self.assertIsNotNone(outer._db_conn)
                self.assertEqual(mock_connect.call_count, 1)
                self.assertIsNone(outer._db_conn)

    def test_entry_wave_key_orders_static_routes_before_parameterized(self):
        def entry(route: str, title: str = "") -> ClientEntry:
            return ClientEntry(entry_id=route or "x", entry_title=title or "页面", route_path=route, component_path="x.vue")

        entries = [
            entry("/user/detail/:id"),
            entry("/order/{orderId}"),
            entry("/item/[slug]/edit"),
            entry("/address/list"),
            entry("/config/paddingConfig"),
        ]
        ordered = [e.route_path for e in sorted(entries, key=PipelineOrchestrator._entry_wave_key)]
        self.assertEqual(
            ordered,
            ["/address/list", "/config/paddingConfig", "/item/[slug]/edit", "/order/{orderId}", "/user/detail/:id"],
        )

    def test_run_telemetry_zero_billing_gap_across_workers_rejected_and_finalize_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            class _ThreadSafeUsageProvider(IModelProvider):
                def __init__(self):
                    self._lock = threading.Lock()
                    self.calls = 0
                    self.prompt_tokens = 0
                    self.completion_tokens = 0

                def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                              reasoning_effort=None, *, response_schema=None):
                    with self._lock:
                        self.calls += 1
                        self.prompt_tokens += 2
                        self.completion_tokens += 1
                    UniversalOpenAICompatibleProvider._emit_llm_timing(
                        1, {"prompt_tokens": 2, "completion_tokens": 1},
                        has_tools=bool(tools), has_schema=bool(response_schema), truncated=False,
                    )
                    return TurnResponse(content="{}", parsed_dict={}, raw_assistant_msg={"role": "assistant", "content": "{}"})

                def get_usage_stats(self) -> Dict[str, int]:
                    with self._lock:
                        return {
                            "calls": self.calls,
                            "prompt_tokens": self.prompt_tokens,
                            "completion_tokens": self.completion_tokens,
                            "total_tokens": self.prompt_tokens + self.completion_tokens,
                            "retries": 0,
                            "length_truncations": 0,
                            "json_repairs": 0,
                        }

            provider = _ThreadSafeUsageProvider()
            out_dir = os.path.join(tmp, "out")
            orch = PipelineOrchestrator(
                project_root=tmp, model_provider=provider, client_dir=tmp, output_dir=out_dir,
                auto_index=False, use_memory=False, verify_sql_dicts=False,
            )

            e_ok = ClientEntry(entry_id="ok", entry_title="成功页", route_path="/ok", component_path="ok.vue")
            e_rej = ClientEntry(entry_id="rej", entry_title="拒收页", route_path="/rej", component_path="rej.vue")
            e_fin = ClientEntry(entry_id="fin_err", entry_title="收尾异常页", route_path="/fin", component_path="fin.vue")
            e_prep = ClientEntry(entry_id="prep_err", entry_title="准备异常页", route_path="/prep", component_path="prep.vue")

            def _baseline():
                with llm_call_stage("BASELINE"):
                    provider.chat_turn([])
                return ProjectBaseline()

            def _prepare(entry):
                if entry.entry_id == "prep_err":
                    with llm_call_stage("API_MAP"):
                        provider.chat_turn([])
                    raise RuntimeError("prepare failed")
                return {"bundle": entry, "toolkit": None}

            class _FakeInvestigator:
                def investigate_bundle(self, bundle, toolkit, *, mode="full"):
                    with llm_call_stage("STAGE1"):
                        provider.chat_turn([])
                    asset = FeatureAsset(
                        feature_name=bundle.entry_title,
                        menu_path=bundle.route_path,
                        api_endpoint="无",
                        test_cases=[TestCaseEntity(
                            case_id="TC_1", type="POSITIVE", title="t", pre_condition="p",
                            input_and_steps="s", expected_ui="u", expected_db="d",
                        )],
                        agent_metadata={"critic_passed": True, "critic_gate_version": CRITIC_GATE_VERSION},
                    )
                    return asset, None

            rejected_assets_seen: List[FeatureAsset] = []

            def _finalize(entry, asset, critic_report, prep, *, llm_timings=None):
                asset.agent_metadata["llm_timings"] = list(llm_timings or [])
                if entry.entry_id == "rej":
                    rejected_assets_seen.append(asset)
                    raise DeliveryRejected(asset, "rejected by gate", draft_file="draft.json")
                if entry.entry_id == "fin_err":
                    raise RuntimeError("finalize failed")
                return asset

            orch.investigator = _FakeInvestigator()
            orch._ensure_project_baseline = _baseline
            orch._prepare_feature_bundle = _prepare
            orch._finalize_feature_asset = _finalize

            with patch.object(orch, "scan_entries", return_value=[e_ok, e_rej, e_fin, e_prep]):
                assets = orch.run_pipeline(workers=4)

            self.assertEqual(len(assets), 1)
            self.assertEqual(len(rejected_assets_seen), 1)
            for page_asset in (assets[0], rejected_assets_seen[0]):
                page_timings = page_asset.agent_metadata["llm_timings"]
                self.assertEqual(len(page_timings), 1)
                self.assertEqual(page_timings[0]["stage"], "STAGE1")
                self.assertNotIn("entry_id", page_timings[0])

            summary = json.loads(Path(out_dir, "run_summary.json").read_text(encoding="utf-8"))
            breakdown = summary["llm_stage_breakdown"]
            self.assertEqual(breakdown["BASELINE"]["calls"], 1)
            self.assertEqual(breakdown["STAGE1"]["calls"], 3)
            self.assertEqual(breakdown["API_MAP"]["calls"], 1)
            total_calls = sum(info["calls"] for info in breakdown.values())
            self.assertEqual(total_calls, 5)
            self.assertEqual(summary["usage"]["calls"], total_calls)
            self.assertEqual(summary["entries"]["failed"], 3)

    def test_run_telemetry_captures_resume_else_branch_baseline_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            class _ResumeUsageProvider(IModelProvider):
                def __init__(self):
                    self.calls = 0

                def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                              reasoning_effort=None, *, response_schema=None):
                    self.calls += 1
                    UniversalOpenAICompatibleProvider._emit_llm_timing(
                        1, {"prompt_tokens": 1, "completion_tokens": 1},
                        has_tools=False, has_schema=False, truncated=False,
                    )
                    return TurnResponse(content="{}", parsed_dict={}, raw_assistant_msg={"role": "assistant", "content": "{}"})

                def get_usage_stats(self) -> Dict[str, int]:
                    return {
                        "calls": self.calls,
                        "prompt_tokens": self.calls,
                        "completion_tokens": self.calls,
                        "total_tokens": self.calls * 2,
                        "retries": 0,
                        "length_truncations": 0,
                        "json_repairs": 0,
                    }

            provider = _ResumeUsageProvider()
            out_dir = os.path.join(tmp, "out")
            orch = PipelineOrchestrator(
                project_root=tmp, model_provider=provider, client_dir=tmp, output_dir=out_dir,
                auto_index=False, use_memory=False, verify_sql_dicts=False,
            )
            entry = ClientEntry(entry_id="done", entry_title="已完成页", route_path="/done", component_path="done.vue")
            existing_asset = FeatureAsset(
                feature_name="已完成页",
                menu_path="/done",
                api_endpoint="无",
                test_cases=[TestCaseEntity(
                    case_id="TC_1", type="POSITIVE", title="t", pre_condition="p",
                    input_and_steps="s", expected_ui="u", expected_db="d",
                )],
                agent_metadata={"critic_passed": True, "critic_gate_version": CRITIC_GATE_VERSION},
            )
            orch.repository.persist_incremental(entry, existing_asset, {})

            captured_plans: List[Dict[str, Any]] = []
            orig_plan = orch._plan_pipeline_run

            def _spy_plan(*args, **kwargs):
                plan = orig_plan(*args, **kwargs)
                if plan is not None:
                    captured_plans.append(plan)
                return plan

            def _fake_build_or_load(**kwargs):
                with llm_call_stage("BASELINE"):
                    provider.chat_turn([])
                return ProjectBaseline()

            with patch.object(orch, "scan_entries", return_value=[entry]), \
                    patch.object(orch, "_plan_pipeline_run", side_effect=_spy_plan), \
                    patch("case_builder.orchestrator.BaselineDistiller.build_or_load", side_effect=_fake_build_or_load):
                res = orch.run_pipeline(resume=True, workers=1)

            self.assertEqual(len(res), 1)
            self.assertEqual(len(captured_plans), 1)
            telemetry = captured_plans[0]["telemetry"]
            timings = telemetry.all_timings()
            self.assertEqual(len(timings), 1)
            self.assertEqual(timings[0]["stage"], "BASELINE")


if __name__ == "__main__":
    unittest.main()
