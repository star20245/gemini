import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

from case_builder.analyzer import ProjectAnalyzer
from case_builder.cli import build_parser, main
from case_builder.client.base import ClientEntry
from case_builder.exporter.markdown_exporter import MarkdownExporter
from case_builder.knowledge import (
    CompositeDictProvider,
    DictCatalog,
    DictDefinition,
    DictItem,
    SnapshotDictProvider,
    StaticRepoDictProvider,
)
from case_builder.model.entities import FeatureAsset
from case_builder.tests.model_fixtures import ScriptedProvider
from case_builder.orchestrator import PipelineOrchestrator


class _RecordingTwoStageProvider(ScriptedProvider):
    """记录每次 Stage 1 / Stage 2 Prompt 并返回预设 JSON 的模拟模型提供者"""

    def __init__(self, responses: List[Dict[str, Any]]):
        self.responses = list(responses)
        self.prompts: List[str] = []

    def reply(self, system_prompt: str, user_prompt: str, reasoning_effort: Optional[str] = None) -> Dict[str, Any]:
        self.prompts.append(user_prompt)
        if not self.responses:
            raise RuntimeError("No more mock responses")
        return self.responses.pop(0)

class TestDictProviderPhase1(unittest.TestCase):
    def test_discovery_cli_and_pipeline_replay_same_project_and_reject_changed_binding(self):
        from case_builder.analyzer import ProjectAnalyzer

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = root / "frontend"
            client.mkdir()
            (client / "package.json").write_text("{}", encoding="utf-8")
            vue = client / "Filter.vue"
            ui = ('<template><el-option v-for="o in choices.ORDER" :value="o.value" :label="o.label"/></template>'
                  "<script>export default {dicts:['ORDER']}</script>")
            vue.write_text(ui, encoding="utf-8")
            (root / "Options.xml").write_text(
                '<mapper><select id="selectLabel">SELECT caption FROM opts '
                'WHERE namespace=#{group} AND n=#{value}</select></mapper>',
                encoding="utf-8",
            )
            (root / "seed.sql").write_text(
                "INSERT INTO opts(namespace,n,caption) VALUES('ORDER',0,'Pending'),('ORDER',1,'Done');",
                encoding="utf-8",
            )
            model = _RecordingTwoStageProvider([{"metadata_mapping": {
                "opts": {"dict_code": "namespace", "item_value": "n", "item_label": "caption"}
            }}])
            result = StringIO()
            with patch("case_builder.cli._build_provider", return_value=model), redirect_stdout(result):
                main(["discover-dicts", "--project", tmp])
            self.assertEqual(json.loads(result.getvalue())["status"], "verified")
            orchestrator = PipelineOrchestrator(tmp, model, auto_index=False, use_memory=False, mode="srs", semantic_critic="off")
            self.assertEqual(orchestrator.project_root, tmp)
            self.assertEqual(orchestrator.dict_catalog.get("ORDER").source, "VERIFIED_SQL")
            self.assertEqual(orchestrator.dict_catalog.get("ORDER").items[0].label, "Pending")
            self.assertEqual(len(model.prompts), 1)
            page = ClientEntry(entry_id="filter", entry_title="Filter", route_path="/filter", component_path="Filter.vue")
            model.responses.append({
                "status": "READY", "feature_name": "Filter", "menu_path": "/filter", "api_endpoint": "",
                "business_rules": [{"rule_type": "VALIDATION", "tier": "CLIENT_UI",
                                    "code_anchor": "Filter.vue:1", "description": "Filter by order status"}],
            })
            asset = orchestrator.build_feature(page)
            self.assertEqual(asset.agent_metadata["dict_sources"]["ORDER"], "VERIFIED_SQL")
            self.assertIn("Pending", model.prompts[-1])

            # Editing Vue does not invalidate SQL dict cache; editing SQL does.
            vue.write_text(ui.replace(':value="o.value"', ':value="o.label"'), encoding="utf-8")
            self.assertIsNotNone(ProjectAnalyzer(tmp).dict_catalog.get("ORDER"))

            (root / "seed.sql").write_text(
                "INSERT INTO opts(namespace,n,caption) VALUES('ORDER',0,'Pending'),('ORDER',2,'Closed');",
                encoding="utf-8",
            )
            offline = ProjectAnalyzer(tmp)
            self.assertIsNone(offline.dict_catalog.get("ORDER"))
            self.assertNotEqual(offline.sql_dictionary_revision, orchestrator.analyzer.sql_dictionary_revision)
            with redirect_stdout(StringIO()), self.assertRaises(SystemExit) as failure:
                main(["discover-dicts", "--project", tmp, "--offline"])
            self.assertEqual(failure.exception.code, 1)

    def test_verified_mode_keeps_guessed_sql_out_and_preserves_external_snapshot_and_menus(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "seed.sql"), "w", encoding="utf-8") as f:
                f.write("INSERT INTO sys_dict_data (dict_type, dict_value, dict_label) "
                        "VALUES ('STATUS', '1', 'SQL guess'), ('UNSUPPORTED', '1', 'Unverified');\n"
                        "INSERT INTO sys_menu (menu_id, parent_id, menu_name, path) "
                        "VALUES ('2','0','Status','/status');")
            snapshot = os.path.join(tmp, "snapshot.json")
            with open(snapshot, "w", encoding="utf-8") as f:
                json.dump({"STATUS": [{"value": "1", "label": "Reviewed"}]}, f)
            model = _RecordingTwoStageProvider([])
            orchestrator = PipelineOrchestrator(
                tmp, model, verify_sql_dicts=False, auto_index=False, use_memory=False, dict_file=snapshot
            )
            catalog = orchestrator.dict_catalog
            self.assertIsNone(catalog.get("UNSUPPORTED"))
            self.assertEqual(catalog.get("STATUS").source, "DICT_SNAPSHOT")
            self.assertEqual(catalog.get("STATUS").items[0].label, "Reviewed")
            self.assertEqual([menu.menu_name for menu in catalog.menus], ["Status"])
            self.assertEqual(model.prompts, [])

    def test_static_repo_dict_provider_scans_sql_enum_and_js(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "docs", "sql"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "main", "java", "com", "demo"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "web", "src", "constants"), exist_ok=True)

            # 1. SQL 字典主表 + 明细表 (含多行 VALUES)
            with open(os.path.join(tmp, "docs", "sql", "dict_init.sql"), "w", encoding="utf-8") as f:
                f.write("""
                INSERT INTO bw_dict (id, dict_code, dict_name) VALUES ('1', 'VERSION_TYPE', '版本类型');
                INSERT INTO bw_dict_item (id, dict_code, item_value, item_name) VALUES
                    ('10', 'VERSION_TYPE', '1', '送审版'),
                    ('11', 'VERSION_TYPE', '2', '审定版');
                """)

            # 2. Java Enum
            with open(os.path.join(tmp, "src", "main", "java", "com", "demo", "OrderStatusEnum.java"), "w", encoding="utf-8") as f:
                f.write("""
                public enum OrderStatusEnum {
                    DRAFT("0", "草稿"),
                    APPROVED("1", "已审核");
                }
                """)

            # 3. Frontend JS dict constants
            with open(os.path.join(tmp, "web", "src", "constants", "dictOptions.js"), "w", encoding="utf-8") as f:
                f.write("""
                export const YES_NO = [
                  { value: '1', label: '是' },
                  { value: '0', label: '否' }
                ];
                """)

            from case_builder.knowledge.sql_mapping import discover_dictionary_mappings

            catalog = StaticRepoDictProvider().load(tmp)
            # SQL 字典不再由 StaticRepoDictProvider 猜列，统一由 discover_dictionary_mappings 发现与验真
            self.assertIsNone(catalog.get("VERSION_TYPE"))
            sql_model = _RecordingTwoStageProvider([
                {
                    "metadata_mapping": {
                        "bw_dict_item": {
                            "dict_code": "dict_code",
                            "item_value": "item_value",
                            "item_label": "item_name",
                            "dict_name": "dict_name",
                            "parent_table": "bw_dict",
                            "parent_key": "dict_code",
                            "parent_code": "dict_code",
                        }
                    }
                }
            ])
            sql_res = discover_dictionary_mappings(tmp, sql_model)
            vt = sql_res.catalog.get("VERSION_TYPE")
            self.assertIsNotNone(vt)
            self.assertEqual(vt.dict_name, "版本类型")
            self.assertEqual([i.label for i in vt.items], ["送审版", "审定版"])
            self.assertEqual(vt.source, "VERIFIED_SQL")

            os_def = catalog.get("ORDER_STATUS")
            self.assertIsNotNone(os_def)
            self.assertEqual([(i.value, i.label) for i in os_def.items], [("0", "草稿"), ("1", "已审核")])

            yn = catalog.get("YES_NO")
            self.assertIsNotNone(yn)
            self.assertEqual(len(yn.items), 2)

    def test_snapshot_provider_formats_and_composite_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 仓库静态枚举 (低优先级)
            os.makedirs(os.path.join(tmp, "sql"), exist_ok=True)
            with open(os.path.join(tmp, "sql", "seed.sql"), "w", encoding="utf-8") as f:
                f.write("INSERT INTO sys_dict_data (dict_type, dict_value, dict_label) VALUES ('VERSION_TYPE', '1', '旧标签');")

            # 标准对象快照 (高优先级，覆盖 VERSION_TYPE，并包含大字典 FILE_SUFFIX)
            snap_path = os.path.join(tmp, "dict_snapshot.json")
            suffix_items = [{"value": f".ext{i}", "label": f".ext{i}"} for i in range(1, 13)]
            with open(snap_path, "w", encoding="utf-8") as f:
                json.dump({
                    "VERSION_TYPE": {
                        "dict_name": "版本类型",
                        "items": [
                            {"value": "1", "label": "送审版"},
                            {"value": "2", "label": "审定版"},
                        ]
                    },
                    "FILE_SUFFIX": {
                        "dict_name": "允许文件后缀",
                        "items": suffix_items
                    }
                }, f, ensure_ascii=False)

            # 扁平数组快照也应被兼容解析
            flat_path = os.path.join(tmp, "flat_dict.json")
            with open(flat_path, "w", encoding="utf-8") as f:
                json.dump([
                    {"dictCode": "CONFIG_OPTION", "dictName": "配置选项", "itemValue": "ky", "itemName": "可研估算"},
                    {"dictCode": "CONFIG_OPTION", "dictName": "配置选项", "itemValue": "cs", "itemName": "初设概算"},
                ], f, ensure_ascii=False)

            composite = CompositeDictProvider([
                StaticRepoDictProvider(),
                SnapshotDictProvider(dict_file=snap_path),
                SnapshotDictProvider(dict_file=flat_path),
            ])
            catalog = composite.load(tmp)

            vt = catalog.get("VERSION_TYPE")
            self.assertEqual(vt.source, "DICT_SNAPSHOT")
            self.assertEqual([i.label for i in vt.items], ["送审版", "审定版"])
            self.assertEqual(len(catalog.get("FILE_SUFFIX").items), 12)
            self.assertEqual(len(catalog.get("CONFIG_OPTION").items), 2)

            # 验证小字典全量、大字典代表项、未解析编码防幻觉提示
            prompt_text = catalog.format_for_prompt(["VERSION_TYPE", "FILE_SUFFIX", "UNKNOWN_CODE"])
            self.assertIn("送审版(1)", prompt_text)
            self.assertIn("共 12 项", prompt_text)
            self.assertNotIn(".ext12", prompt_text)
            self.assertIn("UNKNOWN_CODE", prompt_text)
            self.assertIn("严禁推测或编造", prompt_text)

            # 验证单页字段注解
            ann_small = catalog.format_field_annotation("VERSION_TYPE")
            ann_large = catalog.format_field_annotation("FILE_SUFFIX")
            ann_missing = catalog.format_field_annotation("UNKNOWN_CODE")
            self.assertIn("[字典快照]", ann_small)
            self.assertIn("送审版(1)", ann_small)
            self.assertIn("../DATA_DICTIONARY.md#file_suffix", ann_large)
            self.assertIn("待补录字典", ann_missing)

    def test_orchestrator_prefuses_stage2_exports_data_dictionary_and_survives_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "router"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "zlsj"), exist_ok=True)
            with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as f:
                f.write("{}")
            with open(os.path.join(tmp, "src", "router", "index.js"), "w", encoding="utf-8") as f:
                f.write("""
                const routes = [
                  { path: '/pzgl/zlsj', meta: { title: '资料收集配置' }, component: () => import('@/views/zlsj/index.vue') }
                ]
                export default routes
                """)
            with open(os.path.join(tmp, "src", "views", "zlsj", "index.vue"), "w", encoding="utf-8") as f:
                f.write("<template><bw-form :cols='formCols' /></template><script>import { formCols } from './custom.js'</script>")
            with open(os.path.join(tmp, "src", "views", "zlsj", "custom.js"), "w", encoding="utf-8") as f:
                f.write("""
                export const tableCols = [
                  { label: '允许后缀', prop: 'allowSuffix', type: 'text' },
                  { label: '版本类型', prop: 'versionDict', type: 'text' }
                ]
                export const formCols = [
                  { label: '版本类型', prop: 'versionDict', type: 'select', required: true, dicCode: 'VERSION_TYPE' },
                  { label: '允许后缀', prop: 'allowSuffix', type: 'multSelect', dicCode: 'FILE_SUFFIX' },
                  { label: '表头设置', prop: 'headerDict', type: 'select', dicCode: 'HEADER_SETTING' }
                ]
                """)

            snap_path = os.path.join(tmp, "dicts.json")
            with open(snap_path, "w", encoding="utf-8") as f:
                json.dump({
                    "VERSION_TYPE": {
                        "dict_name": "版本类型",
                        "items": [{"value": "1", "label": "送审版"}, {"value": "2", "label": "审定版"}]
                    },
                    "FILE_SUFFIX": {
                        "dict_name": "文件后缀",
                        "items": [{"value": f".f{i}", "label": f".f{i}"} for i in range(1, 11)]
                    }
                }, f, ensure_ascii=False)

            stage1_resp = {
                "status": "READY",
                "feature_name": "资料收集配置",
                "menu_path": "/pzgl/zlsj",
                "api_endpoint": "无显式网络调用",
                "summary": "配置资料收集项的版本类型与允许后缀。",
                "sub_use_cases": [
                    {
                        "use_case_name": "新增与编辑资料项",
                        "scene_type": "FORM",
                        "form_fields": [
                            {"label": "版本类型", "widget_type": "下拉框", "dict_code": "VERSION_TYPE", "business_rule": "必填"},
                            {"label": "允许后缀", "widget_type": "多选下拉框", "dict_code": "FILE_SUFFIX", "business_rule": "可多选"},
                            {"label": "表头设置", "widget_type": "下拉框", "dict_code": "HEADER_SETTING", "business_rule": "选填"}
                        ]
                    }
                ],
                "business_rules": [
                    {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "custom.js:3", "description": "版本类型必填"}
                ]
            }
            stage2_resp = {
                "test_cases": [
                    {
                        "case_id": "TC_001",
                        "type": "POSITIVE",
                        "title": "选择送审版保存成功",
                        "pre_condition": "已登录",
                        "input_and_steps": "选择版本类型=送审版，允许后缀=.f1",
                        "expected_ui": "提示保存成功",
                        "expected_db": "数据入库",
                        "related_rules": ["BR_001"]
                    }
                ]
            }

            out_dir = os.path.join(tmp, "out")
            provider = _RecordingTwoStageProvider([stage1_resp, stage2_resp])
            orch = PipelineOrchestrator(
                project_root=tmp,
                model_provider=provider,
                output_dir=out_dir,
                auto_index=False,
                mode="full",
                dict_file=snap_path,
                semantic_critic="off",
            )
            orch.run_pipeline(workers=1)

            # 1. Stage 1 与 Stage 2 Prompt 都必须提前拿到字典枚举与防幻觉提示
            self.assertEqual(len(provider.prompts), 2)
            self.assertIn("送审版(1)", provider.prompts[0])
            self.assertIn("HEADER_SETTING", provider.prompts[0])
            self.assertIn("versionDict", provider.prompts[0])
            self.assertIn("送审版(1)", provider.prompts[1])

            # 2. 单页统一模板应自动附加小字典展开、大字典跳转链接与待补录标签
            feat_md_path = os.path.join(out_dir, "features", "资料收集配置.md")
            with open(feat_md_path, "r", encoding="utf-8") as f:
                feat_md = f.read()
            self.assertIn("[字典快照] 字典 `VERSION_TYPE`：送审版(1) / 审定版(2)", feat_md)
            self.assertIn("../DATA_DICTIONARY.md#file_suffix", feat_md)
            self.assertIn("[待补录字典: `HEADER_SETTING`]", feat_md)

            # 3. 全局 DATA_DICTIONARY.md 与 README.md 汇总链接存在且包含缺失清单
            dd_path = os.path.join(out_dir, "DATA_DICTIONARY.md")
            self.assertTrue(os.path.isfile(dd_path))
            with open(dd_path, "r", encoding="utf-8") as f:
                dd_md = f.read()
            self.assertIn("### `VERSION_TYPE`（版本类型）", dd_md)
            self.assertIn("`.f10`", dd_md)
            self.assertIn("未解析字典编码清单", dd_md)
            self.assertIn("`HEADER_SETTING`", dd_md)

            with open(os.path.join(out_dir, "README.md"), "r", encoding="utf-8") as f:
                readme_md = f.read()
            self.assertIn("DATA_DICTIONARY.md", readme_md)

            # 4. 删除 DATA_DICTIONARY.md 后以 --resume 重跑，应仍能从持久化资产完整恢复字典统计
            os.remove(dd_path)
            orch_resume = PipelineOrchestrator(
                project_root=tmp,
                model_provider=_RecordingTwoStageProvider([]),
                output_dir=out_dir,
                auto_index=False,
                mode="full",
                dict_file=snap_path
            )
            orch_resume.run_pipeline(resume=True, workers=1)
            self.assertTrue(os.path.isfile(dd_path))
            with open(dd_path, "r", encoding="utf-8") as f:
                dd_resumed = f.read()
            self.assertIn("`HEADER_SETTING`", dd_resumed)
            self.assertIn("资料收集配置", dd_resumed)

    def test_cli_dict_file_flag_before_and_after_subcommand(self):
        p = build_parser()
        a1 = p.parse_args(["--dict-file", "dicts.json", "--context-file", "ctx.json", "build", "--entry", "zlsj"])
        a2 = p.parse_args(["all", "--dict-file", "snap/d.json", "--context-file", "snap/c.json"])
        self.assertEqual(a1.dict_file, "dicts.json")
        self.assertEqual(a1.context_file, "ctx.json")
        self.assertEqual(a2.dict_file, "snap/d.json")
        self.assertEqual(a2.context_file, "snap/c.json")

    def test_context_file_loads_runtime_configs_into_global_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx_path = os.path.join(tmp, "project_context.json")
            with open(ctx_path, "w", encoding="utf-8") as f:
                json.dump({
                    "dictionaries": {
                        "YES_NO": {"dict_name": "是否", "items": [{"value": "1", "label": "是"}, {"value": "0", "label": "否"}]}
                    },
                    "runtime_configs": [
                        {
                            "key": "login.validatecode.enabled",
                            "description": "登录是否启用图形验证码",
                            "default_or_value": "true"
                        }
                    ]
                }, f, ensure_ascii=False)

            catalog = SnapshotDictProvider(context_file=ctx_path).load(tmp)
            self.assertIsNotNone(catalog.get("YES_NO"))
            self.assertEqual(len(catalog.runtime_configs), 1)

            gb_path = os.path.join(tmp, "GLOBAL_BASELINE.md")
            written = MarkdownExporter.export_global_baseline(None, catalog, gb_path)
            self.assertTrue(written)
            with open(gb_path, "r", encoding="utf-8") as f:
                gb_md = f.read()
            self.assertIn("login.validatecode.enabled", gb_md)
            self.assertIn("登录是否启用图形验证码", gb_md)

    def test_cross_file_sql_master_item_critic_dict_warning_export_default_router_and_csv_rules(self):
        from case_builder.agent.critic import CriticValidator
        from case_builder.client.vue_adapter import VueAdapter
        from case_builder.exporter.csv_exporter import CsvExporter
        from case_builder.model.entities import BusinessRuleEntity, FormFieldSpec, SubUseCaseSpec, TestCaseEntity

        with tempfile.TemporaryDirectory() as tmp:
            # 1. 跨 SQL 文件字典主表 + 明细表
            os.makedirs(os.path.join(tmp, "sql"), exist_ok=True)
            with open(os.path.join(tmp, "sql", "01_master.sql"), "w", encoding="utf-8") as f:
                f.write("INSERT INTO bw_dict (id, dict_code, dict_name) VALUES ('1', 'STAGE_TYPE', '阶段类型');")
            with open(os.path.join(tmp, "sql", "02_items.sql"), "w", encoding="utf-8") as f:
                f.write("INSERT INTO bw_dict_item (id, dict_code, item_value, item_name) VALUES ('2', 'STAGE_TYPE', 'ky', '可研');")
            from case_builder.knowledge.sql_mapping import discover_dictionary_mappings

            sql_model = _RecordingTwoStageProvider([
                {
                    "metadata_mapping": {
                        "bw_dict_item": {
                            "dict_code": "dict_code",
                            "item_value": "item_value",
                            "item_label": "item_name",
                            "dict_name": "dict_name",
                            "parent_table": "bw_dict",
                            "parent_key": "dict_code",
                            "parent_code": "dict_code",
                        }
                    }
                }
            ])
            cat = discover_dictionary_mappings(tmp, sql_model).catalog
            st = cat.get("STAGE_TYPE")
            self.assertIsNotNone(st)
            self.assertEqual(st.dict_name, "阶段类型")
            self.assertEqual([i.label for i in st.items], ["可研"])

            # 2. VueAdapter 兼容 export default [...] 路由写法
            os.makedirs(os.path.join(tmp, "src", "router"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "demo"), exist_ok=True)
            with open(os.path.join(tmp, "src", "views", "demo", "index.vue"), "w", encoding="utf-8") as f:
                f.write("<template><div/></template>")
            with open(os.path.join(tmp, "src", "router", "index.js"), "w", encoding="utf-8") as f:
                f.write("export default [{ path: '/demo', meta: { title: '演示页' }, component: () => import('@/views/demo/index.vue') }]")
            entries = VueAdapter().discover_entries(tmp)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].entry_title, "演示页")

            # 3. Critic 对未解析字典臆造枚举发出告警
            asset = FeatureAsset(
                feature_name="测试",
                menu_path="/demo",
                api_endpoint="POST /demo",
                sub_use_cases=[
                    SubUseCaseSpec(
                        use_case_name="表单",
                        scene_type="FORM",
                        form_fields=[
                            FormFieldSpec(label="表头设置", dict_code="HEADER_SETTING", business_rule="可选值：标准表头、简化表头")
                        ]
                    )
                ],
                business_rules=[
                    BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="index.vue:1", description="规则")
                ],
                test_cases=[
                    TestCaseEntity(
                        case_id="TC_001", type="POSITIVE", title="成功", pre_condition="p",
                        input_and_steps="s", expected_ui="u", expected_db="d", related_rules=["BR_001"]
                    )
                ]
            )
            rep = CriticValidator.verify(
                asset=asset,
                observed_files={"index.vue"},
                network_calls=[],
                backend_slices=[],
                require_test_cases=True,
                unresolved_dict_codes=["HEADER_SETTING"]
            )
            self.assertTrue(any("HEADER_SETTING" in w for w in rep.warnings))

            # 4. CsvExporter 导出关联规则列
            csv_path = os.path.join(tmp, "cases.csv")
            CsvExporter.export_test_cases([asset], csv_path)
            with open(csv_path, "r", encoding="utf-8-sig") as f:
                csv_text = f.read()
            self.assertIn("关联规则", csv_text)
            self.assertIn("BR_001", csv_text)

    def test_generic_sql_menu_role_semantics_and_context_file_spi(self):
        """验证不绑表名的 SQL 语义列识别 (含 NOW() 嵌套括号) 与 --context-file 菜单/角色扩展"""
        from case_builder.model.entities import FeatureAsset, SubUseCaseSpec, FormFieldSpec, BusinessRuleEntity
        from case_builder.exporter.markdown_exporter import MarkdownExporter
        with tempfile.TemporaryDirectory() as tmp:
            sql_dir = os.path.join(tmp, "sql")
            os.makedirs(sql_dir, exist_ok=True)
            # 模拟第三方任意表名 (upms_nav_menu & upms_role) 且 VALUES 内含 NOW() 嵌套函数
            with open(os.path.join(sql_dir, "init.sql"), "w", encoding="utf-8") as f:
                f.write("""
                INSERT INTO `upms_nav_menu` (`MENU_ID`, `MENU_NAME`, `URL`, `MENU_ORDER`, `MENU_CODE`, `PARENT_ID`, `DISPLAY_FLAG`, `CREATE_TIME`)
                VALUES ('m-root', '知识库管理', '#', 1, 'kbRoot', '0', 1, NOW());
                INSERT INTO `upms_nav_menu` (`MENU_ID`, `MENU_NAME`, `URL`, `MENU_ORDER`, `MENU_CODE`, `PARENT_ID`, `DISPLAY_FLAG`, `CREATE_TIME`)
                VALUES ('m-list', '知识库列表', '/kb/list', 1, 'kbList', 'm-root', 1, NOW());
                INSERT INTO `upms_nav_menu` (`MENU_ID`, `MENU_NAME`, `URL`, `MENU_ORDER`, `MENU_CODE`, `PARENT_ID`, `DISPLAY_FLAG`, `CREATE_TIME`)
                VALUES ('m-detail', '知识库详情', '#', 2, 'kbDetail', 'm-list', 0, NOW());
                INSERT INTO `upms_role` (`ROLE_ID`, `ROLE_NAME`, `ROLE_CODE`)
                VALUES ('r-1', '平台管理员', 'ADMIN');
                """)

            cat = StaticRepoDictProvider().load(tmp)
            self.assertEqual(len(cat.menus), 3)
            self.assertEqual(cat.resolve_menu_breadcrumb("/kb/list"), "知识库管理 > 知识库列表")
            self.assertEqual(cat.resolve_menu_breadcrumb("/kb/kbDetail", menu_code="kbDetail"), "知识库管理 > 知识库列表 > 知识库详情")
            self.assertEqual(len(cat.roles), 1)
            self.assertEqual(cat.roles[0].role_name, "平台管理员")

            # 未绑定具体菜单时，roles prompt 必须禁止臆造岗位名
            prompt_no_bind = cat.format_roles_for_prompt("/kb/list", menu_name="知识库列表")
            self.assertIn("严禁凭空编造具体业务岗位名称", prompt_no_bind)

            # 通过 --context-file 传入嵌套菜单树与角色绑定
            ctx_path = os.path.join(tmp, "context.json")
            with open(ctx_path, "w", encoding="utf-8") as f:
                json.dump({
                    "menus": [
                        {
                            "id": "ext-1",
                            "title": "外部运营中心",
                            "children": [
                                {"id": "ext-2", "title": "评测任务", "url": "/eval/index", "code": "evalIndex"}
                            ]
                        }
                    ],
                    "roles": {
                        "/eval/index": ["质量评测负责人"]
                    }
                }, f, ensure_ascii=False)
            snap_cat = SnapshotDictProvider(context_file=ctx_path).load(tmp)
            self.assertEqual(snap_cat.resolve_menu_breadcrumb("/eval/index"), "外部运营中心 > 评测任务")
            self.assertEqual(snap_cat.resolve_roles_for_entry("/eval/index"), ["质量评测负责人"])

            # 验证 README 渲染多级菜单树 + 单页渲染面包屑 + 字段数兼容子用例统计
            asset = FeatureAsset(
                feature_name="评测任务",
                menu_path="/eval/index",
                menu_breadcrumb="外部运营中心 > 评测任务",
                section_no="3.2",
                api_endpoint="POST /eval/list",
                sub_use_cases=[
                    SubUseCaseSpec(
                        use_case_name="评测列表",
                        scene_type="FORM",
                        actors="质量评测负责人",
                        form_fields=[FormFieldSpec(label="任务名称", widget_type="输入框")]
                    )
                ],
                business_rules=[
                    BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="BACKEND_SERVICE", code_anchor="EvalController.java:10", description="校验")
                ]
            )
            feat_md = MarkdownExporter.render_feature_markdown(asset, dict_catalog=snap_cat)
            self.assertIn("## 3.2 评测任务", feat_md)
            self.assertIn("所属菜单层级", feat_md)
            self.assertIn("外部运营中心 > 评测任务", feat_md)

            readme_path = os.path.join(tmp, "README.md")
            asset.agent_metadata["feature_file"] = "features/评测任务.md"
            MarkdownExporter.export_summary_catalog([asset], readme_path, dict_catalog=snap_cat)
            with open(readme_path, "r", encoding="utf-8") as f:
                readme_txt = f.read()
            self.assertIn("系统功能菜单层级树", readme_txt)
            self.assertIn("外部运营中心", readme_txt)
            self.assertIn("[**评测任务**](features/评测任务.md)", readme_txt)
            self.assertIn("总计沉淀字段 **1** 个", readme_txt)

    def test_critic_backend_observed_files_and_actor_hallucination_and_shell_penetration(self):
        """验证 Critic 不误杀内循环 I 实证后端源码、对无实证臆造岗位发出告警，及 VueAdapter 壳组件穿透"""
        from case_builder.agent.critic import CriticValidator
        from case_builder.client.base import NetworkCall
        from case_builder.client.vue_adapter import VueAdapter
        from case_builder.graph.graph_slicer import BackendSlice
        from case_builder.model.entities import FeatureAsset, SubUseCaseSpec, BusinessRuleEntity

        asset = FeatureAsset(
            feature_name="日志审计",
            menu_path="/audit",
            api_endpoint="POST /common/workflowCall/{param}",
            sub_use_cases=[
                SubUseCaseSpec(use_case_name="日志查询", actors="业务专家、部门领导", scene_type="LIST")
            ],
            business_rules=[
                BusinessRuleEntity(
                    rule_id="BR_001",
                    rule_type="VALIDATION",
                    tier="BACKEND_SERVICE",
                    code_anchor="AuditLogQueryController.java:42",
                    description="分页单页上限 200"
                )
            ]
        )
        # 静态切片全部 matched=False，但 observed_files 包含内循环 I 实证读取到的 .java 文件 -> 不应误杀
        rep = CriticValidator.verify(
            asset=asset,
            observed_files={"index.vue", "backend/AuditLogQueryController.java"},
            network_calls=[NetworkCall(method="POST", path="/common/workflowCall/{param}", callee_name="wf")],
            backend_slices=[BackendSlice(route_method="POST", route_path="/common/workflowCall/{param}", matched=False)],
            require_test_cases=False,
            known_roles=[]
        )
        self.assertTrue(rep.passed, f"不应误杀已读取的本地后端源码: {rep.issues}")
        self.assertEqual(rep.grounding_score, 1.0)
        self.assertTrue(any("具体岗位称谓" in w for w in rep.warnings))

        # 验证 VueAdapter <component is="auditLog"> 壳组件穿透与模板字符串 URL 清洗
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "views", "shell"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "business", "auditLog"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "api"), exist_ok=True)
            with open(os.path.join(tmp, "src", "api", "common.js"), "w", encoding="utf-8") as f:
                f.write("export const wfCall = (name) => request({ url: `/common/wf/${name.replace(/a/, '')}`, method: 'post' })\n")
            with open(os.path.join(tmp, "src", "views", "shell", "index.vue"), "w", encoding="utf-8") as f:
                f.write("<template><x-page><component is=\"auditLog\"></component></x-page></template><script>import { wfCall } from '@/api/common'; export default {}</script>")
            with open(os.path.join(tmp, "src", "views", "business", "auditLog", "index.vue"), "w", encoding="utf-8") as f:
                f.write("<template><el-button>导出</el-button></template><script>export default { name: 'auditLog' }</script>")

            va = VueAdapter()
            ui = va.extract_ui_rules(tmp, "src/views/shell/index.vue")
            self.assertIn("src/views/business/auditLog/index.vue", ui.aggregated_components)
            self.assertIn("导出", "\n".join(ui.raw_snippets))
            calls = va.extract_network_calls(tmp, "src/views/shell/index.vue")
            self.assertTrue(any(c.path == "/common/wf/{param}" for c in calls))

    def test_p0_menu_actor_name_tree_dedup_section_no_and_export_cli(self):
        """验证 P0：参与者优先中文菜单名、隐藏同目标节点折叠、章节号自动编排及 cli export 纯离线重导出"""
        from case_builder.cli import build_parser
        from case_builder.model.entities import FeatureAsset, SubUseCaseSpec, BusinessRuleEntity, ApiContractEntity
        from case_builder.exporter.json_exporter import JsonExporter
        from case_builder.orchestrator import PipelineOrchestrator

        # 1. CLI 支持 export 子命令
        args = build_parser().parse_args(["export", "--project", ".", "--output", "out"])
        self.assertEqual(args.command, "export")

        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "sql"), exist_ok=True)
            with open(os.path.join(tmp, "sql", "menu.sql"), "w", encoding="utf-8") as f:
                f.write("""
                INSERT INTO `t_base_menu` (`MENU_ID`, `MENU_NAME`, `URL`, `MENU_ORDER`, `MENU_CODE`, `PARENT_ID`, `DISPLAY_FLAG`)
                VALUES ('m-sys', '系统管理', '/sys/', 1, 'sys', '0', 1);
                INSERT INTO `t_base_menu` (`MENU_ID`, `MENU_NAME`, `URL`, `MENU_ORDER`, `MENU_CODE`, `PARENT_ID`, `DISPLAY_FLAG`)
                VALUES ('m-audit', '日志审计', '/sys/auditLog/', 1, 'logAudit', 'm-sys', 1);
                INSERT INTO `t_base_menu` (`MENU_ID`, `MENU_NAME`, `URL`, `MENU_ORDER`, `MENU_CODE`, `PARENT_ID`, `DISPLAY_FLAG`)
                VALUES ('m-audit-dup', 'auditLog', '#', 1, 'auditLog', 'm-audit', 0);
                """)

            cat = StaticRepoDictProvider().load(tmp)
            # 参与者约束必须优先使用中文菜单名「日志审计」，而不是英文路由名 auditLog
            role_prompt = cat.format_roles_for_prompt("/sys/auditLog/", menu_code="auditLog", menu_name="企业知识库 -> auditLog")
            self.assertIn("具备「日志审计」菜单访问权限", role_prompt)
            self.assertNotIn("具备「auditLog」", role_prompt)

            # 准备历史产物（含旧版噪音 URL、无 section_no、无 menu_breadcrumb）
            out_dir = os.path.join(tmp, "output_cases")
            feat_dir = os.path.join(out_dir, "features")
            os.makedirs(feat_dir, exist_ok=True)
            old_asset = FeatureAsset(
                feature_name="企业知识库 - 日志审计",
                menu_path="/sys/auditLog/",
                api_endpoint="POST /common/workflowCall/${name.replace(; POST /audit/list",
                sub_use_cases=[SubUseCaseSpec(use_case_name="日志查询", scene_type="LIST")],
                api_contracts=[ApiContractEntity(endpoint="POST /common/workflowCall/${name.replace(")],
                business_rules=[BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="a.vue:1", description="规则")]
            )
            JsonExporter.export_feature(old_asset, os.path.join(feat_dir, "audit.json"))
            JsonExporter.export_all([old_asset], os.path.join(out_dir, "all_test_cases.json"))

            orch = PipelineOrchestrator(
                project_root=tmp,
                model_provider=_RecordingTwoStageProvider([]),
                output_dir=out_dir,
                auto_index=False
            )
            refreshed = orch.reexport_assets()
            self.assertEqual(len(refreshed), 1)
            self.assertEqual(refreshed[0].menu_breadcrumb, "系统管理 > 日志审计")
            self.assertEqual(refreshed[0].section_no, "3.1.1")
            self.assertNotIn("${name.replace(", refreshed[0].api_endpoint)
            self.assertIn("/common/workflowCall/{param}", refreshed[0].api_endpoint)

            # 验证 README.md 折叠了重复的隐藏 auditLog 节点，且带章节号与链接
            with open(os.path.join(out_dir, "README.md"), "r", encoding="utf-8") as f:
                readme = f.read()
            self.assertIn("`3.1.1` [**日志审计**](features/audit.md)", readme)
            self.assertNotIn("`[子页/隐藏]` (`code:auditLog`)", readme)

            # 验证单页 Markdown 标题已使用自动编排的 3.1.1
            with open(os.path.join(feat_dir, "audit.md"), "r", encoding="utf-8") as f:
                audit_md = f.read()
            self.assertIn("## 3.1.1 企业知识库 - 日志审计", audit_md)
            self.assertIn("### 3.1.1.1 日志查询", audit_md)

    def test_p1_disambiguation_reverse_actor_and_mysqldump_role_menu_sql(self):
        """验证 P1：组件重名消歧+import注册、角色反向无硬编码校验、mysqldump/分号/UPDATE/角色菜单关联表解析"""
        from case_builder.client.vue_adapter import VueAdapter
        from case_builder.agent.critic import CriticValidator
        from case_builder.model.entities import FeatureAsset, SubUseCaseSpec, BusinessRuleEntity

        with tempfile.TemporaryDirectory() as tmp:
            # 1. 组件重名消歧: design_system/kgGraph vs views/businessPage/kgGraph + import X; Vue.component('myAlias', X) + 跳过 mixins
            os.makedirs(os.path.join(tmp, "src", "components", "design_system", "kgGraph"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "businessPage", "kgGraph"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "shell"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "mixins"), exist_ok=True)
            with open(os.path.join(tmp, "src", "mixins", "template.vue"), "w", encoding="utf-8") as f:
                f.write("<script>export default {}</script>")
            with open(os.path.join(tmp, "src", "components", "design_system", "kgGraph", "kgGraph.vue"), "w", encoding="utf-8") as f:
                f.write("<template><el-button>公共组件按钮</el-button></template><script>export default { name: 'kgGraph' }</script>")
            with open(os.path.join(tmp, "src", "views", "businessPage", "kgGraph", "kgGraph.vue"), "w", encoding="utf-8") as f:
                f.write("<template><el-button>业务图谱按钮</el-button></template><script>export default { name: 'kgGraph' }</script>")
            with open(os.path.join(tmp, "src", "main.js"), "w", encoding="utf-8") as f:
                f.write("import RealGraph from '@/views/businessPage/kgGraph/kgGraph.vue';\nVue.component('graphAlias', RealGraph);\n")
            with open(os.path.join(tmp, "src", "views", "shell", "index.vue"), "w", encoding="utf-8") as f:
                f.write("<template><component is=\"kgGraph\"></component><component is=\"graphAlias\"></component></template><script>import t from '@/mixins/template.vue'; export default { extends: t }</script>")

            va = VueAdapter()
            ui = va.extract_ui_rules(tmp, "src/views/shell/index.vue")
            self.assertIn("src/views/businessPage/kgGraph/kgGraph.vue", ui.aggregated_components)
            self.assertNotIn("src/components/design_system/kgGraph/kgGraph.vue", ui.aggregated_components)
            self.assertNotIn("src/mixins/template.vue", ui.aggregated_components)
            self.assertIn("业务图谱按钮", "\n".join(ui.raw_snippets))

            # 2. 角色反向无硬编码核查
            rule = BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="index.vue:1", description="规则")
            # 2a) 未出现在源码中的任意虚构岗位（如 '运维人员'，不在任何硬编码词表中）应被告警
            a_bad = FeatureAsset(
                feature_name="测试", menu_path="/t", api_endpoint="",
                sub_use_cases=[SubUseCaseSpec(use_case_name="查询", actors="运维人员", scene_type="LIST")],
                business_rules=[rule]
            )
            rep_bad = CriticValidator.verify(a_bad, {"index.vue"}, [], [], require_test_cases=False, known_roles=[], source_corpus="export default {}")
            self.assertTrue(any("运维人员" in w for w in rep_bad.warnings))

            # 2b) 源码中真实出现过的角色称谓应放行不误报
            a_ok = FeatureAsset(
                feature_name="测试", menu_path="/t", api_endpoint="",
                sub_use_cases=[SubUseCaseSpec(use_case_name="查询", actors="数据审核员", scene_type="LIST")],
                business_rules=[rule]
            )
            rep_ok = CriticValidator.verify(a_ok, {"index.vue"}, [], [], require_test_cases=False, known_roles=[], source_corpus="// 仅数据审核员可操作")
            self.assertFalse(any("数据审核员" in w for w in rep_ok.warnings))

            # 3. SQL 跨文件 mysqldump 无列名 INSERT + 字符串内分号 + UPDATE 回放 + 角色-菜单关联表
            sql_dir = os.path.join(tmp, "db")
            os.makedirs(sql_dir, exist_ok=True)
            with open(os.path.join(sql_dir, "01-ddl.sql"), "w", encoding="utf-8") as f:
                f.write("""
                CREATE TABLE `auth_menu` (
                  `menu_id` varchar(32) NOT NULL,
                  `parent_id` varchar(32),
                  `menu_name` varchar(64),
                  `url` varchar(128),
                  `menu_code` varchar(64),
                  `display_flag` int DEFAULT 1,
                  PRIMARY KEY (`menu_id`)
                );
                CREATE TABLE `auth_role` (
                  `role_id` varchar(32) NOT NULL,
                  `role_name` varchar(64),
                  `role_code` varchar(64)
                );
                CREATE TABLE `auth_role_menu` (
                  `role_id` varchar(32),
                  `menu_id` varchar(32)
                );
                """)
            with open(os.path.join(sql_dir, "02-data.sql"), "w", encoding="utf-8") as f:
                f.write("""
                INSERT INTO `auth_menu` VALUES ('m1', '0', '主菜单;说明', '/main/page', 'mainPage', 1);
                INSERT INTO `auth_menu` VALUES ('m2', '0', '隐藏菜单', '/hidden/page', 'hiddenPage', 1);
                UPDATE `auth_menu` SET `display_flag` = '0' WHERE `menu_code` = 'hiddenPage';
                INSERT INTO `auth_role` VALUES ('r1', '安全审计员', 'SEC_AUDIT');
                INSERT INTO `auth_role_menu` VALUES ('r1', 'm1');
                """)

            cat = StaticRepoDictProvider().load(tmp)
            self.assertEqual(len(cat.menus), 2)
            m1 = cat.match_menu_node("/main/page")
            m2 = cat.match_menu_node("/hidden/page")
            self.assertIsNotNone(m1)
            self.assertEqual(m1.menu_name, "主菜单;说明")
            self.assertTrue(m1.visible)
            self.assertIsNotNone(m2)
            self.assertFalse(m2.visible)
            self.assertEqual(cat.resolve_roles_for_entry("/main/page"), ["安全审计员"])

    def test_p2_cli_filters_dynamic_dict_calls_shell_anomaly_and_filename_dedup(self):
        """验证 P2：--include/--exclude/--only-menu、loadDict/queryDictByCode 字典识别、ANOMALY_SHELL_COMPONENT 与同名文件消歧"""
        from case_builder.cli import build_parser
        from case_builder.client.base import ClientEntry, UIRules
        from case_builder.client.vue_adapter import VueAdapter
        from case_builder.agent.anomaly_detector import AnomalyDetector
        from case_builder.orchestrator import PipelineOrchestrator

        args = build_parser().parse_args([
            "scan", "--project", ".", "--include", "/kb/,/chat/", "--exclude", "/Common/,/demo", "--only-menu"
        ])
        self.assertEqual(args.include, "/kb/,/chat/")
        self.assertEqual(args.exclude, "/Common/,/demo")
        self.assertTrue(args.only_menu)

        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "router"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "kb", "list"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "kb", "Common", "btn"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "sys", "shell"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "sql"), exist_ok=True)

            with open(os.path.join(tmp, "src", "router", "index.js"), "w", encoding="utf-8") as f:
                f.write("""
                export const routes = [
                  { path: '/kb/list', name: 'list', meta: { title: '知识库列表' }, component: () => import('@/views/kb/list/index.vue') },
                  { path: '/kb/Common/btn', name: 'btn', meta: { title: '公共按钮' }, component: () => import('@/views/kb/Common/btn/index.vue') },
                  { path: '/sys/shell', name: 'shell', meta: { title: '空壳页' }, component: () => import('@/views/sys/shell/index.vue') }
                ]
                """)
            with open(os.path.join(tmp, "src", "views", "kb", "list", "index.vue"), "w", encoding="utf-8") as f:
                f.write("""
                <template><div/></template>
                <script>
                export default {
                  created() {
                    this.$enum.load('KB_TYPE');
                    loadDict(['SLICE_STRATEGY', 'FILE_STATUS']);
                    queryDictByCode({ dictCode: 'AUDIT_RESULT' });
                  }
                }
                </script>
                """)
            with open(os.path.join(tmp, "src", "views", "kb", "Common", "btn", "index.vue"), "w", encoding="utf-8") as f:
                f.write("<template><div/></template>")
            with open(os.path.join(tmp, "src", "views", "sys", "shell", "index.vue"), "w", encoding="utf-8") as f:
                f.write("<template><x-page><component is=\"unknownRemoteComp\"></component></x-page></template><script>export default { methods: {} }</script>")
            with open(os.path.join(tmp, "sql", "menu.sql"), "w", encoding="utf-8") as f:
                f.write("INSERT INTO `t_base_menu` (`MENU_ID`,`PARENT_ID`,`MENU_NAME`,`URL`,`MENU_CODE`) VALUES ('m1','0','知识库列表','/kb/list','list');")

            # 1. --include / --exclude / --only-menu 过滤
            orch = PipelineOrchestrator(
                project_root=tmp,
                model_provider=_RecordingTwoStageProvider([]),
                auto_index=False,
                include_patterns=["/kb/"],
                exclude_patterns=["/Common/"],
                only_menu=True
            )
            scanned = orch.scan_entries()
            self.assertEqual([e.route_path for e in scanned], ["/kb/list"])

            # 2. 动态字典调用识别 (loadDict / $enum.load / queryDictByCode)
            va = VueAdapter()
            ui = va.extract_ui_rules(tmp, "src/views/kb/list/index.vue")
            codes = ProjectAnalyzer.collect_dict_codes(ui)
            self.assertEqual(set(codes), {"KB_TYPE", "SLICE_STRATEGY", "FILE_STATUS", "AUDIT_RESULT"})

            # 3. 壳组件未穿透触发 ANOMALY_SHELL_COMPONENT
            shell_entry = ClientEntry(entry_id="s1", entry_title="空壳页", route_path="/sys/shell", component_path="src/views/sys/shell/index.vue")
            shell_ui = va.extract_ui_rules(tmp, shell_entry.component_path)
            sigs = AnomalyDetector.inspect(tmp, shell_entry, shell_ui, [], [], [])
            self.assertIn("ANOMALY_SHELL_COMPONENT", {s.code for s in sigs})


    def test_reverse_token_matching_catches_ruoyi_and_react_dict_refs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text("{}", encoding="utf-8")
            (root / "src" / "views" / "job").mkdir(parents=True)
            (root / "src" / "views" / "job" / "index.vue").write_text(
                '<template><el-option v-for="d in dict.type.sys_job_group" :value="d.value" /></template>'
                "<script>export default { dicts: ['sys_job_status'] }</script>",
                encoding="utf-8",
            )
            (root / "src" / "views" / "order").mkdir(parents=True)
            (root / "src" / "views" / "order" / "Page.tsx").write_text(
                "const opts = useDict('ORDER_STATUS');", encoding="utf-8"
            )
            snap = root / "dicts.json"
            snap.write_text(
                json.dumps(
                    {
                        "sys_job_group": [{"value": "DEFAULT", "label": "默认"}],
                        "sys_job_status": [{"value": "0", "label": "正常"}],
                        "ORDER_STATUS": [{"value": "1", "label": "已提交"}],
                    }
                ),
                encoding="utf-8",
            )
            analyzer = ProjectAnalyzer(str(root), auto_index=False, dict_file=str(snap))
            ui_job, _, _, _, _ = analyzer.extract_and_slice(
                ClientEntry(entry_id="job", entry_title="Job", route_path="/job", component_path="src/views/job/index.vue")
            )
            self.assertIn("sys_job_group", ui_job.referenced_dict_codes)
            self.assertIn("sys_job_status", ui_job.referenced_dict_codes)

            ui_order, _, _, _, _ = analyzer.extract_and_slice(
                ClientEntry(entry_id="order", entry_title="Order", route_path="/order", component_path="src/views/order/Page.tsx")
            )
            self.assertIn("ORDER_STATUS", ui_order.referenced_dict_codes)


if __name__ == "__main__":
    unittest.main()
