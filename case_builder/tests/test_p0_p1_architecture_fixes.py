import asyncio
import json
import os
import tempfile
import typing
import unittest
from pathlib import Path
from unittest.mock import patch

from case_builder.agent.critic import CriticFinding, CriticReport, EvidenceContext
from case_builder.agent.investigator import _merge_findings
from case_builder.agent.toolkit import LocalCodeGraphToolkit
from case_builder.analyzer import ProjectAnalyzer
from case_builder.client.registry import ClientAdapterRegistry
from case_builder.config import PipelineConfig
from case_builder.exporter.csv_exporter import CsvExporter
from case_builder.exporter.markdown_exporter import MarkdownExporter
from case_builder.model.entities import BusinessRuleEntity, FeatureAsset, TestCaseEntity
from case_builder.model.provider import TurnResponse, UniversalOpenAICompatibleProvider
from case_builder.orchestrator import PipelineOrchestrator


class _AsyncScriptedProvider:
    def __init__(self):
        self.async_calls = 0

    def chat_turn(self, *args, **kwargs):
        raise AssertionError("arun_pipeline should use async achat_turn")

    async def achat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
        self.async_calls += 1
        schema_name = getattr(response_schema, "__name__", "")
        if "ProjectBaseline" in schema_name:
            payload = {
                "global_auth_and_guards": [],
                "shared_widget_defaults": [],
                "global_http_contracts": [],
                "backend_global_contracts": [],
                "summary_for_prompt": "默认登录态校验",
            }
        else:
            payload = {
                "feature_name": "异步测试页",
                "menu_path": "/async/demo",
                "api_endpoint": "无显式网络调用",
                "summary": "异步测试页面",
                "business_rules": [
                    {
                        "rule_id": "BR_001",
                        "rule_type": "VALIDATION",
                        "tier": "CLIENT_UI",
                        "code_anchor": "src/views/demo/index.vue:1",
                        "description": "页面展示异步测试内容",
                    }
                ],
                "test_cases": [
                    {
                        "case_id": "TC_001",
                        "type": "POSITIVE",
                        "title": "正常打开异步测试页",
                        "pre_condition": "用户已登录",
                        "input_and_steps": "打开页面",
                        "expected_ui": "显示异步测试页",
                        "expected_db": "无",
                        "related_rules": ["BR_001"],
                    }
                ],
            }
        raw = json.dumps(payload, ensure_ascii=False)
        return TurnResponse(content=raw, parsed_dict=payload, raw_assistant_msg={"role": "assistant", "content": raw})

    async def agenerate_structured_json(self, system_prompt, user_prompt, schema_model, *args, **kwargs):
        turn = await self.achat_turn(
            [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
            response_schema=schema_model,
        )
        return schema_model.model_validate(turn.parsed_dict)

    def get_usage_stats(self):
        return {"calls": self.async_calls}


class TestP0P1ArchitectureFixes(unittest.TestCase):
    def test_cli_default_llm_config_has_no_hardcoded_secret_and_supports_env_overrides(self):
        from case_builder.cli import _default_llm_config

        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in (
                "CODEGRAPH_LLM_BASE_URL",
                "OPENAI_BASE_URL",
                "CODEGRAPH_LLM_MODEL",
                "OPENAI_MODEL",
                "CODEGRAPH_LLM_API_KEY",
                "OPENAI_API_KEY",
            )
        }
        with patch.dict(os.environ, clean_env, clear=True):
            url, model, key = _default_llm_config()
            self.assertEqual(url, "http://127.0.0.1:8000/v1")
            self.assertEqual(model, "Qoder-dsf4.1")
            self.assertEqual(key, "")

        with patch.dict(
            os.environ,
            {
                "CODEGRAPH_LLM_BASE_URL": "http://cg.local/v1",
                "OPENAI_BASE_URL": "http://openai.local/v1",
                "CODEGRAPH_LLM_MODEL": "my-model",
                "OPENAI_API_KEY": "env-key",
            },
            clear=True,
        ):
            url, model, key = _default_llm_config()
            self.assertEqual(url, "http://cg.local/v1")
            self.assertEqual(model, "my-model")
            self.assertEqual(key, "env-key")

    def test_shared_repo_index_wired_across_analyzer_slicer_adapter_and_toolkit(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
            Path(tmp, "src/router").mkdir(parents=True)
            Path(tmp, "src/views/item").mkdir(parents=True)
            Path(tmp, "src/components").mkdir(parents=True)
            Path(tmp, "src/components/ChildBox.vue").write_text("<template><div>child</div></template>\n", encoding="utf-8")
            Path(tmp, "src/views/item/index.vue").write_text(
                "<template><ChildBox/></template>\n"
                "<script>import ChildBox from '@/components/ChildBox.vue'; export default { components: { ChildBox } }</script>\n",
                encoding="utf-8",
            )
            Path(tmp, "src/router/index.js").write_text(
                "export default [{ path: '/item', meta: { title: '条目' }, component: () => import('@/views/item/index.vue') }]\n",
                encoding="utf-8",
            )

            analyzer = ProjectAnalyzer(project_root=tmp, auto_index=False)
            self.assertIs(analyzer.slicer.repo_index, analyzer.repo_index)
            self.assertIs(analyzer.client_adapter._injected_index, analyzer.client_index)
            self.assertIsNone(ClientAdapterRegistry.get("vue")._injected_index)

            tk = LocalCodeGraphToolkit(tmp, tmp, graph_slicer=analyzer.slicer)
            self.assertIs(tk.repo_index, analyzer.repo_index)

            children = analyzer.client_adapter._collect_child_vue_components(tmp, "src/views/item/index.vue", max_depth=2)
            self.assertEqual(children, ["src/components/ChildBox.vue"])
            self.assertIn((os.path.abspath(tmp), "src/views/item/index.vue", 2, False, False), analyzer.client_adapter._child_comp_cache)

    def test_no_memory_and_custom_memory_file_propagate_to_sql_dicts_and_baseline(self):
        class _StaticMockProvider:
            def __init__(self):
                self.calls = 0

            def generate_structured_json(self, system_prompt, user_prompt, schema_model, *args, **kwargs):
                self.calls += 1
                if schema_model.__name__ == "MappingProposal":
                    raw = {
                        "metadata_mapping": {
                            "sys_dict": {"dict_code": "dict_type", "item_value": "val", "item_label": "lbl"}
                        }
                    }
                else:
                    raw = {
                        "global_auth_and_guards": [],
                        "shared_widget_defaults": [],
                        "global_http_contracts": [],
                        "backend_global_contracts": [],
                        "summary_for_prompt": "全局守卫摘要",
                    }
                return schema_model.model_validate(raw)

        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
            Path(tmp, "src/plugin").mkdir(parents=True)
            Path(tmp, "src/plugin/permission.js").write_text("export function guard() {}\n", encoding="utf-8")
            Path(tmp, "src/views/demo").mkdir(parents=True)
            Path(tmp, "src/views/demo/index.vue").write_text(
                "<template><el-select dict-type='STATUS'/></template><script>export default {}</script>\n",
                encoding="utf-8",
            )
            Path(tmp, "init.sql").write_text(
                "CREATE TABLE sys_dict (dict_type varchar(32), val varchar(16), lbl varchar(32));\n"
                "INSERT INTO sys_dict VALUES ('STATUS', '1', '启用'), ('STATUS', '0', '停用');\n",
                encoding="utf-8",
            )

            # 1. use_memory=False -> never writes .casebuilder/facts.json
            prov1 = _StaticMockProvider()
            orch_off = PipelineOrchestrator(
                config=PipelineConfig(
                    project_root=tmp,
                    auto_index=False,
                    use_memory=False,
                    verify_sql_dicts=True,
                ),
                model_provider=prov1,
            )
            orch_off._ensure_project_baseline()
            self.assertFalse(Path(tmp, ".casebuilder", "facts.json").exists())
            self.assertIsNotNone(orch_off.dict_catalog.get("STATUS"))

            # 2. Custom memory_path -> writes sql_dict & baseline into custom file, leaving default untouched
            custom_facts = Path(tmp, "custom_mem", "my_facts.json")
            prov2 = _StaticMockProvider()
            orch_custom = PipelineOrchestrator(
                config=PipelineConfig(
                    project_root=tmp,
                    auto_index=False,
                    use_memory=True,
                    memory_path=str(custom_facts),
                    verify_sql_dicts=True,
                ),
                model_provider=prov2,
            )
            orch_custom._ensure_project_baseline()
            self.assertTrue(custom_facts.is_file())
            self.assertFalse(Path(tmp, ".casebuilder", "facts.json").exists())
            saved = json.loads(custom_facts.read_text(encoding="utf-8"))
            self.assertIn("sql_dict:global", saved.get("facts", {}))
            self.assertIn("baseline:global", saved.get("facts", {}))

    def test_async_orchestrator_arun_pipeline_and_provider_async_context(self):
        async def _run():
            async with UniversalOpenAICompatibleProvider("http://127.0.0.1:8000/v1", "", "demo") as p:
                client = p._get_async_client()
                self.assertFalse(client.is_closed)
            self.assertTrue(client.is_closed)

            with tempfile.TemporaryDirectory() as tmp:
                Path(tmp, "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
                Path(tmp, "src/router").mkdir(parents=True)
                Path(tmp, "src/views/demo").mkdir(parents=True)
                Path(tmp, "src/views/demo/index.vue").write_text(
                    "<template><div>async</div></template>\n<script>export default {}</script>\n",
                    encoding="utf-8",
                )
                Path(tmp, "src/router/index.js").write_text(
                    "export default [{ path: '/async/demo', meta: { title: '异步测试页' }, component: () => import('@/views/demo/index.vue') }]\n",
                    encoding="utf-8",
                )
                out_dir = Path(tmp, "out")
                prov = _AsyncScriptedProvider()
                orch = PipelineOrchestrator(
                    config=PipelineConfig(
                        project_root=tmp,
                        output_dir=str(out_dir),
                        auto_index=False,
                        mode="full",
                        max_steps=1,
                        use_memory=False,
                        verify_sql_dicts=False,
                        semantic_critic="off",
                    ),
                    model_provider=prov,
                )
                assets = await orch.arun_pipeline(workers=2)
                self.assertEqual(len(assets), 1)
                self.assertTrue((out_dir / "README.md").is_file())
                self.assertTrue((out_dir / "all_test_cases.json").is_file())
                self.assertTrue((out_dir / "test_cases_matrix.csv").is_file())

        asyncio.run(_run())

    def test_atomic_exporters_and_entities_pytest_collection_guard(self):
        self.assertFalse(TestCaseEntity.__test__)
        hints = typing.get_type_hints(_merge_findings)
        self.assertIn("new_findings", hints)

        rep = CriticReport(passed=True, grounding_score=1.0)
        _merge_findings(rep, [CriticFinding(code="X", severity="ISSUE", message="bad")])
        self.assertFalse(rep.passed)

        asset = FeatureAsset(
            feature_name="测试",
            menu_path="/test",
            api_endpoint="POST /test",
            business_rules=[BusinessRuleEntity(rule_id="BR_1", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="a.vue:1", description="规则")],
            test_cases=[TestCaseEntity(case_id="TC_1", type="POSITIVE", title="用例", pre_condition="无", input_and_steps="点击", expected_ui="成功", expected_db="无")],
        )
        with tempfile.TemporaryDirectory() as tmp:
            md_p = Path(tmp, "sub/doc.md")
            csv_p = Path(tmp, "sub/cases.csv")
            MarkdownExporter.export_feature(asset, str(md_p))
            CsvExporter.export_test_cases([asset], str(csv_p))
            self.assertTrue(md_p.is_file())
            self.assertTrue(csv_p.is_file())
            self.assertEqual([p.name for p in Path(tmp, "sub").glob("*.tmp.*")], [])


if __name__ == "__main__":
    unittest.main()
