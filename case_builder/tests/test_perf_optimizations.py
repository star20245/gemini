import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

from case_builder.agent.anomaly_detector import AnomalySignal
from case_builder.agent.critic import CriticValidator, EvidenceContext, ObservedSourceIndex
from case_builder.agent.investigator import AgenticInvestigator
from case_builder.agent.semantic_verifier import SemanticEvidenceVerifier
from case_builder.agent.toolkit import LocalCodeGraphToolkit
from case_builder.analyzer import ProjectAnalyzer
from case_builder.client.base import ClientEntry, NetworkCall, UIRules
from case_builder.client.vue_adapter import VueAdapter
from case_builder.graph.graph_slicer import BackendSlice
from case_builder.model.entities import (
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

            # 1) 0 anomalies: Turn 1 starts in SYNTHESIZE (response_schema set, tools=None)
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

            # 2) Light LOW anomaly -> starts in SYNTHESIZE; Heavy LOW (>=2 truncs) -> EXPLORE(budget=2)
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

            # 3) HIGH anomaly: Turn 1 MUST NOT pass ready_to_draft, MUST NOT force reasoning_effort="none", and MUST nudge prose back to EXPLORE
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
            # Enclosing small method at L2-L4 while rule cites L2-L12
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

            # 1) extract_excerpt MUST NOT shrink L2-L9 down to L2-L4!
            ex = idx.extract_excerpt(CodeAnchor(file="Svc.java", line_start=2, line_end=9), radius=0, max_lines=20, expand_enclosing=True)
            self.assertIsNotNone(ex)
            self.assertIn("8:     if (b > 10)", ex)

            # 2) Semantic gap bridging: (2,4) & (7,9) separated only by blank + Javadoc -> BRIDGED!
            ok_bridge, _ = idx.is_range_observed(svc.resolve(), 2, 9)
            self.assertTrue(ok_bridge)

            # 3) (7,9) & (15,15) separated by real code method secretFiveLine (L10-L14) -> NOT bridged!
            ok_code_gap, _ = idx.is_range_observed(svc.resolve(), 7, 15)
            self.assertFalse(ok_code_gap)

            # 4) HIGH anomaly + all 【契约推演】 rules -> rejected with HIGH_ANOMALY_ALL_INFERRED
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
        # completion_tokens == max_tokens (16384) and broken JSON that json_repair would fix -> MUST detect as truncated=True!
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

            # 1) Multi-anchor extraction includes BOTH Page.vue and Svc.java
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

            # 2) Micro-batch fan-out (>3 rules) + timing context propagation + speculative parallel Stage 2 (sync & async)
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
                            {"rule_id": f"BR_{i}", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE", "code_anchor": f"Svc.java:{i}", "description": f"rule {i}"}
                            for i in range(1, 5)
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
            # 4 rules -> 2 rule micro-batches + 1 SRS_BODY batch = 3 SEMANTIC calls recorded across worker threads!
            sem_timings = [t for t in timings if t["stage"] == "SEMANTIC"]
            self.assertEqual(len(sem_timings), 3)
            self.assertTrue(any(t["stage"] == "STAGE2" for t in timings))

            # Async path check
            async def _run_async():
                return await inv.ainvestigate_and_build("base", entry, tk, [], [], [], mode="full")

            # Use ainvestigate_bundle for async
            from case_builder.config import EntryEvidenceBundle
            bundle = EntryEvidenceBundle(entry=entry, base_user_prompt="base", evidence_context=ctx)
            asset_async, rep_async = asyncio.run(inv.ainvestigate_bundle(bundle, tk, mode="full"))
            self.assertTrue(rep_async.passed)
            self.assertTrue(asset_async.agent_metadata.get("speculative_stage2_parallel"))
            self.assertEqual(len(asset_async.test_cases), 1)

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

            # Route-boundary isolation: lib/index.vue keeps shared cCheckbox, stops at routed LibFile!
            ui = va.extract_ui_rules(tmp, "src/views/Main/lib/index.vue")
            self.assertIn("src/views/Common/cCheckbox/index.vue", ui.aggregated_components)
            self.assertNotIn("src/views/Main/libFile/index.vue", ui.aggregated_components)
            self.assertEqual([r["route_path"] for r in ui.child_entry_refs], ["/Main/libFile/"])

            # Dead-import pruning: unusedBiz from @/api/biz and workflowCall from @/api/common are pruned; /file/list is NOT pulled into parent!
            calls = va.extract_network_calls(tmp, "src/views/Main/lib/index.vue")
            self.assertEqual([(c.method, c.path) for c in calls], [("POST", "/biz/list")])

            # Deterministic appendix enrichment backfills api_contracts & table_schemas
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

        # Async concurrency cap
        a_active = 0
        a_peak = 0

        class FakeAsyncClient:
            async def post(self, url, headers=None, json=None):
                nonlocal a_active, a_peak
                a_active += 1
                a_peak = max(a_peak, a_active)
                await asyncio.sleep(0.03)
                a_active -= 1
                r = MagicMock()
                r.raise_for_status.return_value = None
                r.json.return_value = {
                    "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                }
                return r

        with patch.object(prov, "_get_async_client", return_value=FakeAsyncClient()):
            async def _run():
                await asyncio.gather(*[prov._arequest_with_retries_with_usage({}, {}, 100) for _ in range(6)])
            asyncio.run(_run())
        self.assertLessEqual(a_peak, 2)

        # HTTP error detail propagation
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
                for i in range(1, 5)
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

                async def achat_turn(self, messages, **kwargs):
                    return self.chat_turn(messages, **kwargs)

            prov = StubProvider()
            res_sync = SemanticEvidenceVerifier.verify(asset, ctx, prov, mode="strict")
            self.assertEqual(res_sync.supported_count, 4)
            self.assertEqual(res_sync.verified_ratio, 1.0)
            body_skips = [f for f in res_sync.findings if f.code == "SEMANTIC_BODY_CHECK_SKIPPED"]
            self.assertEqual(len(body_skips), 1)
            self.assertFalse(body_skips[0].blocks_memory)
            self.assertTrue(any(p == SRS_BODY_VERIFIER_SYSTEM_PROMPT for p in seen_body_prompts))

            seen_body_prompts.clear()
            res_async = asyncio.run(SemanticEvidenceVerifier.averify(asset, ctx, prov, mode="strict"))
            self.assertEqual(res_async.supported_count, 4)
            self.assertEqual(res_async.verified_ratio, 1.0)
            self.assertEqual(len([f for f in res_async.findings if f.code == "SEMANTIC_BODY_CHECK_SKIPPED"]), 1)
            self.assertTrue(any(p == SRS_BODY_VERIFIER_SYSTEM_PROMPT for p in seen_body_prompts))

    def test_fix_a_backend_slice_gap_merge_and_no_unobserved_anchor_bait(self):
        from case_builder.graph.models import CallTreeNode

        class StubIndex:
            def __init__(self, files):
                self.files = files

            def read_lines(self, rel_path):
                return self.files.get(rel_path)

        svc_lines = [f"// line {i}" for i in range(1, 130)]
        idx = StubIndex({"src/Svc.java": svc_lines})
        bs = BackendSlice(
            matched=True,
            route_name="POST /a",
            route_method="POST",
            route_path="/a",
            controller_file="src/Ctrl.java",
            controller_line=10,
            call_tree=[
                CallTreeNode(node_id="n1", depth=0, kind="method", name="ctrlMethod", file_path="src/Ctrl.java", start_line=10, end_line=20, code_snippet="void ctrlMethod() {}"),
                CallTreeNode(node_id="n2", depth=1, kind="method", name="svcPart1", file_path="src/Svc.java", start_line=10, end_line=20, code_snippet="void svcPart1() {}"),
                CallTreeNode(node_id="n3", depth=1, kind="method", name="svcPart2", file_path="src/Svc.java", start_line=35, end_line=50, code_snippet="void svcPart2() {}"),
                CallTreeNode(node_id="n4", depth=2, kind="method", name="omittedHelper", file_path="src/Omitted.java", start_line=5, end_line=25, code_snippet="x" * 800),
            ],
        )
        text, ranges = ProjectAnalyzer.format_backend_slices_with_ranges(
            [bs], max_total_chars=700, max_single_chars=2500, repo_index=idx,
        )
        # Adjacent snippets (L10-20 and L35-50, gap=14 <= 30) merged into L10-50
        self.assertIn(("10", "50"), [(str(s), str(e)) for s, e in ranges.get("src/Svc.java", [])])
        # Omitted snippet must NOT emit :5-25 anchor bait in call-tree overview
        self.assertIn("仅索引·未内联源码·严禁直接引用", text)
        self.assertNotIn("src/Omitted.java:5-25", text)
        self.assertIn("已内联源码", text)

        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "web", "src"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src"), exist_ok=True)
            Path(tmp, "web", "src", "A.vue").write_text("<template><div/></template>\n", encoding="utf-8")
            Path(tmp, "src", "Ctrl.java").write_text("class Ctrl {}\n", encoding="utf-8")
            Path(tmp, "src", "Omitted.java").write_text("class Omitted {}\n", encoding="utf-8")
            pa = ProjectAnalyzer(tmp, os.path.join(tmp, "web"), auto_index=False)
            manifest = pa.build_evidence_manifest(
                ClientEntry(entry_id="1", entry_title="A", route_path="/a", component_path="src/A.vue"),
                UIRules(), [], [bs], observed_backend_files=set(ranges.keys()),
            )
            self.assertIn("后端已内联源码文件（可直接作为 code_anchor 引用）", manifest)
            self.assertIn("后端关联索引文件（未内联正文，严禁直接作为 code_anchor 引用", manifest)

    def test_fix_b_observed_source_index_unique_suffix_match(self):
        from case_builder.agent.critic import ObservedSourceIndex

        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp, "web", "src", "views", "pageA", "components", "Composer.vue")
            p2 = Path(tmp, "web", "src", "views", "pageA", "components", "Dup.vue")
            p3 = Path(tmp, "web", "src", "views", "pageB", "components", "Dup.vue")
            for p in (p1, p2, p3):
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("<template/>", encoding="utf-8")

            ctx = EvidenceContext(
                observed_files={
                    "src/views/pageA/components/Composer.vue",
                    "src/views/pageA/components/Dup.vue",
                    "src/views/pageB/components/Dup.vue",
                },
                project_root=tmp,
                client_root=os.path.join(tmp, "web"),
            )
            osi = ObservedSourceIndex(ctx)
            matched = osi.match("components/Composer.vue")
            self.assertIsNotNone(matched)
            self.assertEqual(matched.resolve(), p1.resolve())
            # Ambiguous suffix must still return None
            self.assertIsNone(osi.match("components/Dup.vue"))

    def test_fix_c_separate_evidence_and_semantic_retry_with_post_reject_tool_turn(self):
        from pydantic import BaseModel
        from case_builder.agent.loop import AgentLoop, GateResult, LoopConfig
        from case_builder.agent.tool_registry import ToolRegistry, ToolSpec
        from case_builder.model.provider import ToolCall

        class DummyArgs(BaseModel):
            q: str = ""

        class DummyOut(BaseModel):
            val: str

        calls = {"n": 0, "tool_exec": 0}

        class StubProv:
            def chat_turn(self, messages, tools=None, **kwargs):
                calls["n"] += 1
                n = calls["n"]
                if n == 1:
                    # Exhaust initial max_tool_turns=1
                    return TurnResponse(content="", tool_calls=[ToolCall(id="c1", name="ping", arguments={"q": "1"})])
                if n == 2:
                    # Turn 2: fails Tier-1 evidence gate (requires +1 post-reject tool turn)
                    return TurnResponse(content='{"val":"draft1"}', parsed_dict={"val": "draft1"})
                if n == 3:
                    # Turn 3: granted extra post-reject tool turn!
                    assert tools is not None
                    return TurnResponse(content="", tool_calls=[ToolCall(id="c2", name="ping", arguments={"q": "2"})])
                if n == 4:
                    # Turn 4: passes Tier-1, fails Tier-2 semantic gate
                    return TurnResponse(content='{"val":"draft2"}', parsed_dict={"val": "draft2"})
                # Turn 5: fixes semantic issue and passes
                return TurnResponse(content='{"val":"final"}', parsed_dict={"val": "final"})

        def _ping(a):
            calls["tool_exec"] += 1
            return f"pong:{a.q}"

        reg = ToolRegistry([ToolSpec("ping", "ping", DummyArgs, _ping, 1000, True)])

        def gate(obj, st):
            if obj.val == "draft1":
                return GateResult(passed=False, feedback="need more code", allow_tools=True, retry_kind="evidence")
            if obj.val == "draft2":
                return GateResult(passed=False, feedback="semantic contradiction", allow_tools=False, retry_kind="semantic")
            return GateResult(passed=True)

        res = AgentLoop(
            StubProv(), reg, DummyOut, gate,
            LoopConfig(max_tool_turns=1, max_gate_retries=1, max_total_turns=7, separate_evidence_retry=True, max_post_reject_tool_turns=1),
        ).run("sys", "usr")
        self.assertTrue(res.gate_result.passed)
        self.assertEqual(res.output.val, "final")
        self.assertEqual(res.evidence_retries, 1)
        self.assertEqual(res.semantic_retries, 1)
        self.assertEqual(res.extra_tool_turns_granted, 1)
        self.assertEqual(calls["tool_exec"], 2)

    def test_fix_d_and_e_multi_srs_body_and_502_backoff_resilience(self):
        from unittest.mock import MagicMock, patch
        import requests
        from case_builder.agent.semantic_verifier import (
            RuleEvidenceItem,
            SemanticAuditOutput,
            SemanticEvidenceVerifier,
            RuleSemanticVerdict,
        )
        from case_builder.model.provider import GatewayRequestError, UniversalOpenAICompatibleProvider

        # Fix D: _evaluate preserves multiple SRS_BODY contradictions in one pass
        items = [RuleEvidenceItem(rule_id="BR_1", rule_type="VALIDATION", tier="BACKEND_SERVICE", anchor_str="A.java:1", description="d", code_excerpt="1: x")]
        parsed = SemanticAuditOutput(verdicts=[
            RuleSemanticVerdict(rule_id="BR_1", verdict="SUPPORTED", reason="ok", evidence_quote=""),
            RuleSemanticVerdict(rule_id="SRS_BODY", verdict="CONTRADICTED", reason="issue 1", evidence_quote="q1"),
            RuleSemanticVerdict(rule_id="SRS_BODY", verdict="CONTRADICTED", reason="issue 2", evidence_quote="q2"),
        ])
        ev = SemanticEvidenceVerifier._evaluate(items, parsed, "strict")
        self.assertEqual(ev.contradicted_count, 2)
        self.assertEqual(len([f for f in ev.findings if f.code == "SEMANTIC_BODY_CONTRADICTION"]), 2)

        # Fix E: HTTP 502 gets +1 retry (4 attempts total when max_retries=3) and respects max_retries=1
        prov3 = UniversalOpenAICompatibleProvider("http://localhost:9999/v1", "k", "m", max_retries=3)
        r502 = MagicMock()
        r502.status_code = 502
        r502.text = "Bad Gateway"
        err502 = requests.exceptions.HTTPError("502", response=r502)
        sess3 = MagicMock()
        sess3.post.side_effect = [err502, err502, err502, MagicMock(
            raise_for_status=lambda: None,
            json=lambda: {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}], "usage": {}},
        )]
        with patch.object(prov3, "_get_session", return_value=sess3), patch("time.sleep") as slp:
            msg, _trunc, _u = prov3._request_with_retries_with_usage({}, {}, 100)
        self.assertEqual(msg["content"], "ok")
        self.assertEqual(slp.call_args_list[0][0][0], 2)  # widened initial backoff 2s

        prov1 = UniversalOpenAICompatibleProvider("http://localhost:9999/v1", "k", "m", max_retries=1)
        sess1 = MagicMock()
        sess1.post.side_effect = err502
        with patch.object(prov1, "_get_session", return_value=sess1):
            with self.assertRaises(GatewayRequestError):
                prov1._request_with_retries_with_usage({}, {}, 100)


if __name__ == "__main__":
    unittest.main()
