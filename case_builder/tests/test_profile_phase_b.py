import os
import sqlite3
import tempfile
import unittest

from case_builder.audit import AuditRunner
from case_builder.cli import build_parser
from case_builder.knowledge.baseline_distiller import BaselineDistiller
from case_builder.profile import (
    ProjectDialectProfile,
    ProjectProfiler,
    load_project_profile,
    save_project_profile,
)


class _FakeProfileProvider:
    def __init__(self, profile_obj: ProjectDialectProfile):
        self._obj = profile_obj

    def generate_structured_json(self, system_prompt, user_prompt, schema_model, reasoning_effort=None):
        return self._obj


class TestPhaseBDialectProfileSystem(unittest.TestCase):
    def _create_custom_dialect_repo(self, tmp: str):
        os.makedirs(os.path.join(tmp, "src", "router"), exist_ok=True)
        os.makedirs(os.path.join(tmp, "src", "views", "erp"), exist_ok=True)
        os.makedirs(os.path.join(tmp, "backend"), exist_ok=True)
        os.makedirs(os.path.join(tmp, "resources", "mapper"), exist_ok=True)
        os.makedirs(os.path.join(tmp, ".codegraph"), exist_ok=True)

        with open(os.path.join(tmp, "src", "router", "index.js"), "w", encoding="utf-8") as f:
            f.write("""
            export default [
              { path: '/erp/invoice', name: 'ErpInvoice', meta: { title: '发票管理' }, component: () => import('@/views/erp/index.vue') }
            ]
            """)

        # 全部使用自定义方言：extraMeta.js + customMeta 数组 + fetchBizEnum + /gw-erp 前缀 + .act 后缀
        with open(os.path.join(tmp, "src", "views", "erp", "extraMeta.js"), "w", encoding="utf-8") as f:
            f.write("""
            export const customMeta = [
              { label: '发票号码', prop: 'invNo', required: true },
              { label: '发票类型', prop: 'invType', required: true, bizDictKey: 'ERP$INVOICE_TYPE' }
            ]
            """)
        with open(os.path.join(tmp, "src", "views", "erp", "index.vue"), "w", encoding="utf-8") as f:
            f.write("""
            <template><div/></template>
            <script>
            import request from '@/utils/request'
            export default {
              created() {
                fetchBizEnum('ERP$TAX_RATE')
                request({ url: '/gw-erp/invoice/create.act', method: 'post', data: {} })
              }
            }
            </script>
            """)

        with open(os.path.join(tmp, "backend", "InvoiceController.java"), "w", encoding="utf-8") as f:
            f.write("public class InvoiceController { public Object create() { return dao.save(); } }\n")
        with open(os.path.join(tmp, "backend", "InvoiceDao.java"), "w", encoding="utf-8") as f:
            f.write("public interface InvoiceDao { int save(); }\n")
        # 非常规厂商后缀 _hana.xml
        with open(os.path.join(tmp, "resources", "mapper", "invoice_hana.xml"), "w", encoding="utf-8") as f:
            f.write('<mapper namespace="com.erp.InvoiceDao"><insert id="save">INSERT INTO t_erp_invoice VALUES (1)</insert></mapper>')

        conn = sqlite3.connect(os.path.join(tmp, ".codegraph", "codegraph.db"))
        c = conn.cursor()
        c.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
        c.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT)")
        c.execute("INSERT INTO nodes VALUES ('r:1', 'route', 'POST /invoice/create', 'q', 'backend/InvoiceController.java', 'java', 1, 1)")
        c.execute("INSERT INTO nodes VALUES ('m:1', 'method', 'create', 'q', 'backend/InvoiceController.java', 'java', 1, 1)")
        c.execute("INSERT INTO nodes VALUES ('m:2', 'method', 'save', 'q', 'backend/InvoiceDao.java', 'java', 1, 1)")
        c.execute("INSERT INTO edges (source, target, kind) VALUES ('r:1', 'm:1', 'references')")
        c.execute("INSERT INTO edges (source, target, kind) VALUES ('m:1', 'm:2', 'calls')")
        conn.commit()
        conn.close()

    def test_zero_code_change_dialect_profile_unlocks_custom_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._create_custom_dialect_repo(tmp)

            # 1. 无 .casebuilder.yml 时：自定义方言均未命中
            before = AuditRunner.run(project_root=tmp)
            self.assertEqual(before.metrics.total_fields, 0)
            self.assertEqual(before.metrics.unique_dict_codes, 0)
            self.assertEqual(before.metrics.matched_unique_routes, 0)

            # 2. 仅写入 .casebuilder.yml（零改引擎源码）-> 字段/字典/路由/抽表全部打通！
            prof = ProjectDialectProfile()
            prof.routing.gateway_prefixes = ["/gw-erp"]
            prof.routing.strip_suffixes = [".act"]
            prof.ui_extraction.field_config_files = ["extraMeta.js"]
            prof.ui_extraction.form_config_array_names = ["customMeta"]
            prof.ui_extraction.dict_call_functions = ["fetchBizEnum"]
            prof.ui_extraction.dict_code_arg_keys = ["bizDictKey"]
            prof.backend_slicing.xml_vendor_suffixes = ["_hana"]
            cfg_path = os.path.join(tmp, ".casebuilder.yml")
            save_project_profile(prof, cfg_path)

            loaded, loaded_path = load_project_profile(tmp)
            self.assertEqual(loaded_path, cfg_path)
            self.assertIn("fetchBizEnum", loaded.ui_extraction.dict_call_functions)

            after = AuditRunner.run(project_root=tmp)
            self.assertEqual(after.dialect_profile_used, cfg_path)
            self.assertEqual(after.metrics.total_fields, 2)
            self.assertEqual(after.metrics.unique_dict_codes, 2)
            self.assertEqual(after.metrics.matched_unique_routes, 1)
            self.assertEqual(after.metrics.total_unique_tables, 1)

    def test_profiler_auto_detect_audit_self_verify_and_regression_reject(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._create_custom_dialect_repo(tmp)

            # 1. 纯离线启发式自动发现 fetchBizEnum / customMeta / _hana 并通过 audit 自验落盘
            out_cfg = os.path.join(tmp, ".casebuilder.yml")
            res = ProjectProfiler.discover_and_verify(
                project_root=tmp,
                model_provider=None,
                write_path=out_cfg,
            )
            self.assertTrue(res.accepted)
            self.assertEqual(res.written_path, out_cfg)
            self.assertTrue(os.path.isfile(out_cfg))
            self.assertIn("fetchBizEnum", res.profile.ui_extraction.dict_call_functions)
            self.assertIn("customMeta", res.profile.ui_extraction.form_config_array_names)
            self.assertIn("_hana", res.profile.backend_slicing.xml_vendor_suffixes)
            self.assertGreaterEqual(res.after_report.metrics.unique_dict_codes, 1)

            # 2. 恶意/退化候选配置（如 exclude_patterns 把所有路由排空）在自验时必须被拒绝写入
            os.remove(out_cfg)
            # 先放入合法配置作为基线，再注入退化 LLM 候选
            good_prof = ProjectDialectProfile()
            good_prof.ui_extraction.dict_call_functions = ["fetchBizEnum"]
            save_project_profile(good_prof, out_cfg)
            bad_llm_prof = ProjectDialectProfile()
            bad_llm_prof.project.exclude_patterns = ["/erp/"]
            out_bad = os.path.join(tmp, "bad.yml")
            res_bad = ProjectProfiler.discover_and_verify(
                project_root=tmp,
                model_provider=_FakeProfileProvider(bad_llm_prof),
                write_path=out_bad,
            )
            self.assertFalse(res_bad.accepted)
            self.assertIsNone(res_bad.written_path)
            self.assertFalse(os.path.isfile(out_bad))

    def test_extra_redact_keys_and_cli_profile_args(self):
        masked = BaselineDistiller._sanitize_config_content(
            'sm4Key: "ABCD1234EFGH"\nnormal: ok\n',
            extra_redact_keys=["sm4Key"],
        )
        self.assertNotIn("ABCD1234EFGH", masked)
        self.assertIn("***REDACTED***", masked)
        self.assertIn("normal: ok", masked)

        parser = build_parser()
        args = parser.parse_args(["profile", "--project", ".", "--write", "--offline"])
        self.assertEqual(args.command, "profile")
        self.assertTrue(args.write)
        self.assertTrue(args.offline)

    def test_remaining_dialect_fields_shell_barrel_baseline_and_adapter_cache_reuse(self):
        from case_builder.agent.anomaly_detector import AnomalyDetector
        from case_builder.client.base import ClientEntry, UIRules
        from case_builder.orchestrator import PipelineOrchestrator

        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "router"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "registry"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "shell"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "panel"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "security"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "conf"), exist_ok=True)

            with open(os.path.join(tmp, "src", "router", "index.js"), "w", encoding="utf-8") as f:
                f.write("""export default [
                  { path: '/panel', name: 'Panel', meta: { title: '低代码面板' }, component: () => import('@/views/shell/index.vue') }
                ]""")
            with open(os.path.join(tmp, "src", "views", "panel", "detail.vue"), "w", encoding="utf-8") as f:
                f.write('<template><el-input v-model="form.panelTitle" placeholder="请输入面板标题" /></template><script>export default {}</script>')
            # 非 components/ 路径下的桶文件，靠 component_barrel_globs 生效
            with open(os.path.join(tmp, "src", "registry", "panels.js"), "w", encoding="utf-8") as f:
                f.write("import customPanel from '@/views/panel/detail.vue'\nexport default { install(Vue) { Vue.component('customPanel', customPanel) } }\n")
            # 自定义薄壳标签 <lowcode-shell page="customPanel">
            with open(os.path.join(tmp, "src", "views", "shell", "index.vue"), "w", encoding="utf-8") as f:
                f.write('<template><lowcode-shell page="customPanel" /></template><script>export default {}</script>')
            with open(os.path.join(tmp, "src", "security", "customGuard.js"), "w", encoding="utf-8") as f:
                f.write("export function guard() {}\n")
            with open(os.path.join(tmp, "conf", "custom_env.yml"), "w", encoding="utf-8") as f:
                f.write('sm4Key: "MY_SECRET_SM4_VALUE"\nappName: demo\n')

            prof = ProjectDialectProfile()
            prof.ui_extraction.shell_component_tags = ["lowcode-shell"]
            prof.ui_extraction.component_barrel_globs = ["src/registry/*.js"]
            prof.baseline.extra_guard_globs = ["src/security/*.js"]
            prof.baseline.extra_backend_config_globs = ["conf/*.yml"]
            prof.baseline.extra_redact_keys = ["sm4Key"]
            save_project_profile(prof, os.path.join(tmp, ".casebuilder.yml"))

            orch = PipelineOrchestrator(project_root=tmp, model_provider=None, output_dir=os.path.join(tmp, "out"), auto_index=False)
            adapter_before = orch.client_adapter
            entries = orch.scan_entries()
            self.assertEqual(len(entries), 1)
            ui, _calls, _slices, sigs = orch._extract_and_slice(entries[0])
            # 1. 验证自定义薄壳标签 + 自定义桶文件通配成功穿透聚合
            self.assertIn("src/views/panel/detail.vue", ui.aggregated_components)
            self.assertTrue(any(f.prop == "panelTitle" for f in ui.fields))
            # 2. 验证复用同一个 client_adapter 实例并命中 _global_comp_cache（无缓存击穿）
            self.assertIs(orch.client_adapter, adapter_before)
            self.assertIn(orch.client_root, orch.client_adapter._global_comp_cache)

            # 3. 验证 AnomalyDetector 识别自定义 shell_component_tags（未聚合时告警）
            empty_sigs = AnomalyDetector.inspect(tmp, entries[0], UIRules(), [], [], [], dialect_profile=prof)
            self.assertIn("ANOMALY_SHELL_COMPONENT", {s.code for s in empty_sigs})

            # 4. 验证 BaselineDistiller 消费 extra_guard_globs / extra_backend_config_globs 与 extra_redact_keys
            captured_prompts = []

            class _CapProvider:
                def complete_json(self, sys_p, user_p):
                    captured_prompts.append(user_p)
                    return {"summary_for_prompt": "ok"}

            bl = BaselineDistiller.build_or_load(
                project_root=tmp,
                client_root=tmp,
                adapter=orch.client_adapter,
                model_provider=_CapProvider(),
                use_llm=True,
                dialect_profile=prof,
            )
            self.assertTrue(any("customGuard.js" in sf for sf in bl.source_files))
            self.assertTrue(any("custom_env.yml" in sf for sf in bl.source_files))
            self.assertEqual(len(captured_prompts), 1)
            self.assertNotIn("MY_SECRET_SM4_VALUE", captured_prompts[0])
            self.assertIn("***REDACTED***", captured_prompts[0])

    def test_profiler_enhanced_sampling_and_external_prefix_heuristic(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "router"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "api"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "resources", "mapper"), exist_ok=True)
            os.makedirs(os.path.join(tmp, ".codegraph"), exist_ok=True)

            conn = sqlite3.connect(os.path.join(tmp, ".codegraph", "codegraph.db"))
            c = conn.cursor()
            c.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
            c.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT)")
            for i in range(6):
                c.execute("INSERT INTO nodes VALUES (?, 'route', ?, 'q', 'BizController.java', 'java', 1, 1)", (f"r:{i}", f"POST /biz/op{i}"))
            conn.commit()
            conn.close()

            with open(os.path.join(tmp, "src", "api", "common.js"), "w", encoding="utf-8") as f:
                f.write("export const wfCall = () => request({ url: '/common/workflowCall/run', method: 'post' })\n")
            with open(os.path.join(tmp, "resources", "mapper", "BizMapper_customdb.xml"), "w", encoding="utf-8") as f:
                f.write('<mapper namespace="com.demo.BizMapper"/>')

            route_items = []
            for i in range(11):
                vdir = os.path.join(tmp, "src", "views", f"v{i}")
                os.makedirs(vdir, exist_ok=True)
                with open(os.path.join(vdir, "custom.js"), "w", encoding="utf-8") as f:
                    f.write("export const XForm_Rules = [{ name: 'title', rules: 'required' }]\n")
                with open(os.path.join(vdir, "index.vue"), "w", encoding="utf-8") as f:
                    f.write('<template><x-form-item label="标题" prop="title"><x-input v-model="form.title"/></x-form-item></template><script>request({ url: "/common/workflowCall/run", method: "post" })</script>')
                route_items.append(f"{{ path: '/v{i}', meta: {{ title: 'V{i}' }}, component: () => import('@/views/v{i}/index.vue') }}")

            with open(os.path.join(tmp, "src", "router", "index.js"), "w", encoding="utf-8") as f:
                f.write(f"export default [{', '.join(route_items)}]")

            res = ProjectProfiler.discover_and_verify(project_root=tmp, model_provider=None)
            self.assertIn("/common/", res.profile.routing.ignore_unmatched_prefixes)
            self.assertIn("_customdb", res.profile.backend_slicing.xml_vendor_suffixes)

            sample_txt = ProjectProfiler._collect_llm_samples(tmp, tmp, res.before_report)
            self.assertIn("API 模块样本: src/api/common.js", sample_txt)
            self.assertIn("后端 XML Mapper 文件名清单", sample_txt)
            self.assertIn("BizMapper_customdb.xml", sample_txt)


if __name__ == "__main__":
    unittest.main()
