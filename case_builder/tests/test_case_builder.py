import os
import sqlite3
import tempfile
import unittest

from case_builder.normalizer.path_normalizer import PathNormalizer
from case_builder.client.vue_adapter import VueAdapter
from case_builder.graph.graph_slicer import GraphSlicer
from case_builder.exporter.markdown_exporter import MarkdownExporter
from case_builder.model.entities import FeatureAsset, BusinessRuleEntity, TestCaseEntity
from case_builder.cli import build_parser


class TestPathNormalizer(unittest.TestCase):
    def setUp(self):
        self.norm = PathNormalizer()

    def test_root_route_never_matches_unrelated_paths(self):
        routes = [{"id": "r_root", "name": "GET /", "method": "GET", "path": "/"}]
        self.assertIsNone(self.norm.find_best_route_match("/api/sys/dept/load.do", "POST", routes))

    def test_segment_boundary_no_false_match(self):
        routes = [{"id": "r_save", "name": "POST /save", "method": "POST", "path": "/save"}]
        # /pzgl/pzglXmlx/save.do must NOT lazily match unrelated single-segment /save
        self.assertIsNone(self.norm.find_best_route_match("/pzgl/pzglXmlx/save.do", "POST", routes))

    def test_prefix_and_do_stripping_exact_match(self):
        routes = [{"id": "r_check", "name": "POST /pzgl/pzglXmlx/checkCode.do", "method": "POST", "path": "/pzgl/pzglXmlx/checkCode.do"}]
        matched = self.norm.find_best_route_match("/api/pzgl/pzglXmlx/checkCode.do", "POST", routes)
        self.assertIsNotNone(matched)
        self.assertEqual(matched["id"], "r_check")

    def test_path_params_normalization(self):
        routes = [{"id": "r_user", "name": "GET /users/{id}/profile", "method": "GET", "path": "/users/{id}/profile"}]
        matched = self.norm.find_best_route_match("/api/users/${userId}/profile", "GET", routes)
        self.assertIsNotNone(matched)
        self.assertEqual(matched["id"], "r_user")


class TestVueAdapter(unittest.TestCase):
    def setUp(self):
        self.adapter = VueAdapter()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        os.makedirs(os.path.join(self.root, "src", "router", "asyncRoutes"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "src", "views", "dept"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "src", "api"), exist_ok=True)

        with open(os.path.join(self.root, "src", "router", "asyncRoutes", "sys.js"), "w", encoding="utf-8") as f:
            f.write("""
            const routes = [
              {
                path: '/pzgl',
                meta: { title: '配置管理', code: 'pzgl' },
                component: () => import('@/components/layouts/index.vue'),
                children: [
                  {
                    path: '/pzgl/dept',
                    meta: { title: '部门管理', code: 'dept_mgr' },
                    component: () => import('@/views/dept/index.vue')
                  }
                ]
              }
            ]
            export default routes
            """)

        with open(os.path.join(self.root, "src", "views", "dept", "custom.js"), "w", encoding="utf-8") as f:
            f.write("""
            export const tableList = [
              { label: '名称', prop: 'fdName', type: 'text' },
              { label: '状态', prop: 'statusName', type: 'text' }
            ]
            export const form = [
              { label: '上级部门', prop: 'parentName', type: 'text', disabled: true },
              {
                label: '状态',
                prop: 'fdStatus',
                type: 'radio',
                required: true,
                radio: [
                  { label: '正常', value: '1' },
                  { label: '无效', value: '0' }
                ]
              },
              { label: '配置字典', prop: 'configDict', type: 'select', dicCode: 'CONFIG_OPTION', showIf: (m) => m.fdStatus === '1' }
            ]
            """)

        with open(os.path.join(self.root, "src", "views", "dept", "index.vue"), "w", encoding="utf-8") as f:
            f.write("""
            <template>
              <div>
                <el-button v-permission="'sysDept_add'" @click="add">新增</el-button>
                <bw-table url="/pzgl/dept/load.do"></bw-table>
              </div>
            </template>
            <script>
            import { add as addDeptApi, update } from "@/api/dept"
            export default {
              methods: {
                async remove() {
                  await this.$confirm('确定要删除吗？', '提示')
                }
              }
            }
            </script>
            """)

        with open(os.path.join(self.root, "src", "api", "dept.js"), "w", encoding="utf-8") as f:
            f.write("""
            import request from '@/utils/request'
            export const add = (data) => request({ url: '/pzgl/dept/save.do', method: 'post', data })
            export function update(data) { return request({ url: '/pzgl/dept/update.do', method: 'post', data }) }
            """)

    def tearDown(self):
        self.tmp.cleanup()

    def test_discover_entries_hierarchy(self):
        entries = self.adapter.discover_entries(self.root)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].entry_title, "配置管理 -> 部门管理")
        self.assertEqual(entries[0].route_path, "/pzgl/dept")
        self.assertEqual(entries[0].meta.get("menu_code"), "dept_mgr")

    def test_extract_ui_rules_nested_objects_and_permissions(self):
        rules = self.adapter.extract_ui_rules(self.root, "src/views/dept/index.vue")
        joined_val = "\n".join(rules.validation_rules)
        joined_state = "\n".join(rules.state_controls)
        joined_map = "\n".join(rules.data_mappings)

        self.assertIn("fdStatus", joined_val)
        self.assertIn("sysDept_add", joined_state)
        self.assertIn("parentName", joined_state)
        self.assertIn("showIf", joined_state)
        self.assertIn("确定要删除吗？", joined_state)
        self.assertIn("正常=1", joined_map)
        self.assertIn("CONFIG_OPTION", joined_map)
        self.assertTrue(len(rules.raw_snippets) >= 2)

    def test_extract_network_calls_alias_and_function_decl(self):
        calls = self.adapter.extract_network_calls(self.root, "src/views/dept/index.vue")
        paths = {(c.method, c.path) for c in calls}
        self.assertIn(("POST", "/pzgl/dept/load.do"), paths)
        self.assertIn(("POST", "/pzgl/dept/save.do"), paths)
        self.assertIn(("POST", "/pzgl/dept/update.do"), paths)


class TestGraphSlicerAndExporterAndCli(unittest.TestCase):
    def test_markdown_escapes_pipes(self):
        asset = FeatureAsset(
            feature_name="测试|模块",
            menu_path="/a|b",
            api_endpoint="POST /a | POST /b",
            business_rules=[
                BusinessRuleEntity(
                    rule_id="BR_1",
                    rule_type="VALIDATION",
                    tier="CLIENT_UI",
                    code_anchor="a.vue:1",
                    description="值只能是 A | B"
                )
            ],
            test_cases=[]
        )
        md = MarkdownExporter.render_feature_markdown(asset)
        self.assertIn("值只能是 A \\| B", md)

    def test_cli_flags_before_and_after_subcommand(self):
        p = build_parser()
        a1 = p.parse_args(["--project", "C:\\foo", "scan"])
        a2 = p.parse_args(["scan", "--project", "C:\\bar"])
        self.assertEqual(a1.project, "C:\\foo")
        self.assertEqual(a2.project, "C:\\bar")

    def test_graph_slicer_filters_js_and_resolves_implements(self):
        with tempfile.TemporaryDirectory() as tmp:
            cg_dir = os.path.join(tmp, ".codegraph")
            os.makedirs(cg_dir, exist_ok=True)
            db_path = os.path.join(cg_dir, "codegraph.db")
            conn = sqlite3.connect(db_path)
            c = conn.cursor()
            c.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
            c.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT)")

            c.execute("INSERT INTO nodes VALUES ('route:1', 'route', 'POST /x', 'q', 'Ctrl.java', 'java', 1, 1)")
            c.execute("INSERT INTO nodes VALUES ('m:ctrl', 'method', 'doX', 'q', 'Ctrl.java', 'java', 1, 5)")
            c.execute("INSERT INTO nodes VALUES ('iface:svc', 'interface', 'MySvc', 'q', 'MySvc.java', 'java', 1, 3)")
            c.execute("INSERT INTO nodes VALUES ('cls:impl', 'class', 'MySvcImpl', 'q', 'MySvcImpl.java', 'java', 1, 10)")
            c.execute("INSERT INTO nodes VALUES ('fn:angular', 'function', 'HashMap', 'q', 'angular.js', 'javascript', 1, 5)")

            c.execute("INSERT INTO edges (source, target, kind) VALUES ('route:1', 'm:ctrl', 'references')")
            c.execute("INSERT INTO edges (source, target, kind) VALUES ('m:ctrl', 'iface:svc', 'calls')")
            c.execute("INSERT INTO edges (source, target, kind) VALUES ('m:ctrl', 'fn:angular', 'calls')")
            c.execute("INSERT INTO edges (source, target, kind) VALUES ('cls:impl', 'iface:svc', 'implements')")
            conn.commit()
            conn.close()

            slicer = GraphSlicer(tmp, auto_index=False)
            routes = slicer.get_all_routes()
            self.assertEqual(len(routes), 1)
            bslice = slicer.slice_by_route(routes[0])
            names = [n.name for n in bslice.call_tree]
            self.assertIn("doX", names)
            self.assertIn("MySvc", names)
            self.assertIn("MySvcImpl", names)
            self.assertNotIn("HashMap", names)


if __name__ == "__main__":
    unittest.main()
