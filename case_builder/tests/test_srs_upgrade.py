import os
import sqlite3
import tempfile
import unittest
from typing import Optional, Dict, Any, List

from case_builder.client.vue_adapter import VueAdapter
from case_builder.client.base import ClientEntry
from case_builder.graph.graph_slicer import GraphSlicer
from case_builder.model.provider import IModelProvider
from case_builder.model.entities import FeatureAsset
from case_builder.agent.investigator import AgenticInvestigator
from case_builder.agent.toolkit import LocalCodeGraphToolkit
from case_builder.exporter.markdown_exporter import MarkdownExporter
from case_builder.orchestrator import PipelineOrchestrator
from case_builder.cli import build_parser


class _MockTwoStageProvider(IModelProvider):
    def __init__(self, responses: List[Dict[str, Any]]):
        self.responses = list(responses)
        self.calls: List[str] = []

    def complete(self, system_prompt: str, user_prompt: str, temperature: float = 0.2, max_tokens: int = 16384, reasoning_effort: Optional[str] = None) -> str:
        return "{}"

    def complete_json(self, system_prompt: str, user_prompt: str, temperature: float = 0.2, max_tokens: int = 16384, reasoning_effort: Optional[str] = None) -> Dict[str, Any]:
        self.calls.append(system_prompt[:40])
        return self.responses.pop(0)

    def generate_feature_asset(self, system_prompt: str, user_prompt: str, reasoning_effort: Optional[str] = None) -> FeatureAsset:
        return FeatureAsset.model_validate(self.complete_json(system_prompt, user_prompt, reasoning_effort=reasoning_effort))


class TestSrsUpgrade(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        os.makedirs(os.path.join(self.root, "src", "router"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "src", "views", "dept"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "src", "views", "other"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "src", "api"), exist_ok=True)

        with open(os.path.join(self.root, "src", "router", "index.js"), "w", encoding="utf-8") as f:
            f.write("""
            const routes = [
              { path: '/dept', meta: { title: '部门管理' }, component: () => import('@/views/dept/index.vue') }
            ]
            export default routes
            """)

        with open(os.path.join(self.root, "src", "views", "dept", "index.vue"), "w", encoding="utf-8") as f:
            f.write("""
            <template>
              <div>
                <el-button v-permission="'dept:add'" @click="openAdd">新增</el-button>
                <el-button :disabled="!selected" @click="remove">删除</el-button>
                <dept-dialog ref="dlg" />
              </div>
            </template>
            <script>
            import DeptDialog from './deptDialog.vue'
            import { loadDept } from '@/api/dept'
            export default { components: { DeptDialog } }
            </script>
            """)

        with open(os.path.join(self.root, "src", "views", "dept", "deptDialog.vue"), "w", encoding="utf-8") as f:
            f.write("""
            <template><el-button @click="submit">保存</el-button></template>
            <script>
            import { saveDept } from '@/api/dept'
            export const formCols = [
              { label: '部门名称', prop: 'fdName', type: 'text', required: true, maxlength: 50 },
              { label: '部门类型', prop: 'fdType', type: 'select', dicCode: 'DEPT_TYPE' }
            ]
            </script>
            """)

        # 独立顶层视图 & demo 视图
        with open(os.path.join(self.root, "src", "views", "other", "standalone.vue"), "w", encoding="utf-8") as f:
            f.write("<template><div>Standalone</div></template>")
        with open(os.path.join(self.root, "src", "views", "other", "demo_1.vue"), "w", encoding="utf-8") as f:
            f.write("<template><div>Demo</div></template>")

        with open(os.path.join(self.root, "src", "api", "dept.js"), "w", encoding="utf-8") as f:
            f.write("""
            export const loadDept = (d) => request({ url: '/sys/dept/load.do', method: 'post', d })
            export const saveDept = (d) => request({ url: '/sys/dept/save.do', method: 'post', d })
            """)

    def tearDown(self):
        self.tmp.cleanup()

    def test_menu_first_and_subcomponent_aggregation(self):
        adapter = VueAdapter()
        entries = adapter.discover_entries(self.root, include_standalone=False)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].consumed_components, ["src/views/dept/deptDialog.vue"])

        # include_standalone=True 时仅包含 standalone.vue，跳过被消费的 deptDialog.vue 与 demo_1.vue
        entries_with_sa = adapter.discover_entries(self.root, include_standalone=True)
        titles = [e.entry_title for e in entries_with_sa]
        self.assertEqual(len(entries_with_sa), 2)
        self.assertTrue(any("standalone" in t for t in titles))
        self.assertFalse(any("deptDialog" in t or "demo_1" in t for t in titles))

        # 子组件字段、按钮、接口均聚合到主菜单入口
        rules = adapter.extract_ui_rules(self.root, "src/views/dept/index.vue")
        self.assertIn("src/views/dept/deptDialog.vue", rules.aggregated_components)
        self.assertEqual({f.prop for f in rules.fields}, {"fdName", "fdType"})
        self.assertEqual({a.name for a in rules.actions}, {"新增", "删除", "保存"})
        self.assertIn("dept:add", rules.permissions)

        calls = adapter.extract_network_calls(self.root, "src/views/dept/index.vue")
        self.assertEqual({c.path for c in calls}, {"/sys/dept/load.do", "/sys/dept/save.do"})

    def test_graph_slicer_extracts_table_schemas_from_mybatis_xml(self):
        cg_dir = os.path.join(self.root, ".codegraph")
        os.makedirs(cg_dir, exist_ok=True)
        db_path = os.path.join(cg_dir, "codegraph.db")
        conn = sqlite3.connect(db_path)
        c = conn.cursor()
        c.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
        c.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT)")
        c.execute("INSERT INTO nodes VALUES ('route:1', 'route', 'POST /sys/dept/save.do', 'q', 'SysDeptController.java', 'java', 1, 1)")
        c.execute("INSERT INTO nodes VALUES ('m:1', 'method', 'save', 'q', 'SysDeptController.java', 'java', 1, 5)")
        c.execute("INSERT INTO edges (source, target, kind) VALUES ('route:1', 'm:1', 'references')")
        conn.commit()
        conn.close()

        os.makedirs(os.path.join(self.root, "src", "main", "resources", "mapper"), exist_ok=True)
        with open(os.path.join(self.root, "src", "main", "resources", "mapper", "SysDeptMapper.xml"), "w", encoding="utf-8") as f:
            f.write("""<mapper namespace="com.demo.SysDeptDao">
                <resultMap id="BaseResultMap" type="com.demo.entity.SysDept">
                    <id column="fd_id" property="fdId" />
                    <result column="fd_name" property="fdName" />
                </resultMap>
                <insert id="insert">INSERT INTO sys_dept (fd_id, fd_name) VALUES (#{fdId}, #{fdName})</insert>
            </mapper>""")

        slicer = GraphSlicer(self.root, auto_index=False)
        routes = slicer.get_all_routes()
        bslice = slicer.slice_by_route(routes[0])
        self.assertEqual(len(bslice.table_schemas), 1)
        self.assertEqual(bslice.table_schemas[0]["table_name"], "sys_dept")
        self.assertEqual(bslice.table_schemas[0]["entity_name"], "SysDept")
        self.assertEqual(bslice.table_schemas[0]["primary_key"], "fd_id")

    def test_two_stage_generation_srs_and_full_markdown_render(self):
        tk = LocalCodeGraphToolkit(self.root)
        tk.register_observed_file("src/views/dept/index.vue")
        entry = ClientEntry(entry_id="1", entry_title="部门管理", route_path="/dept", component_path="src/views/dept/index.vue")

        srs_resp = {
            "status": "READY",
            "feature_name": "部门管理",
            "menu_path": "/dept",
            "api_endpoint": "POST /sys/dept/save.do",
            "summary": "维护组织架构部门树。",
            "sub_use_cases": [
                {
                    "use_case_name": "新增与编辑部门",
                    "description": "维护部门树节点信息",
                    "actors": "系统管理员",
                    "priority": "高",
                    "need_flowchart": True,
                    "flow_mermaid": "flowchart LR\n  A[打开页面] --> B[保存部门]",
                    "scene_type": "FORM",
                    "form_fields": [
                        {"label": "部门名称", "widget_type": "文本输入框", "business_rule": "必填"}
                    ],
                }
            ],
            "business_rules": [
                {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "index.vue:1", "description": "部门名称必填"}
            ],
        }
        tc_resp = {
            "test_cases": [
                {
                    "case_id": "TC_001",
                    "type": "POSITIVE",
                    "title": "新增部门成功",
                    "pre_condition": "已登录",
                    "input_and_steps": "填写部门名称并保存",
                    "expected_ui": "提示成功",
                    "expected_db": "sys_dept 新增记录",
                    "related_rules": ["BR_001"],
                }
            ]
        }

        # 1. full 模式: Stage 1 (SRS) + Stage 2 (TestCases)
        mock_full = _MockTwoStageProvider([dict(srs_resp), tc_resp])
        inv = AgenticInvestigator(mock_full, max_steps=2)
        asset_full, report_full = inv.investigate_and_build("prompt", entry, tk, [], [], [], mode="full")
        self.assertTrue(report_full.passed)
        self.assertEqual(len(mock_full.calls), 2)
        self.assertEqual(len(asset_full.test_cases), 1)
        self.assertEqual(asset_full.test_cases[0].related_rules, ["BR_001"])

        md = MarkdownExporter.render_feature_markdown(asset_full)
        self.assertIn("## 3.1 部门管理", md)
        self.assertIn("### 3.1.1 新增与编辑部门", md)
        self.assertIn("```mermaid", md)
        self.assertIn("关联规则", md)
        self.assertIn("附录 B：源码实证规则与验收用例", md)

        # 2. srs 模式: 仅执行 Stage 1，Critic 允许无测试用例通过
        mock_srs = _MockTwoStageProvider([dict(srs_resp)])
        asset_srs, report_srs = AgenticInvestigator(mock_srs, max_steps=2).investigate_and_build("prompt", entry, tk, [], [], [], mode="srs")
        self.assertTrue(report_srs.passed)
        self.assertEqual(len(mock_srs.calls), 1)
        self.assertEqual(len(asset_srs.test_cases), 0)

    def test_cli_mode_and_standalone_flags(self):
        p = build_parser()
        args = p.parse_args(["all", "--mode", "srs", "--include-standalone"])
        self.assertEqual(args.mode, "srs")
        self.assertTrue(args.include_standalone)

    def test_use_case_template_rendering(self):
        from case_builder.model.entities import (
            SubUseCaseSpec, UseCaseFlowStep, ListColumnSpec, FilterConditionSpec, FormFieldSpec, ButtonLogicSpec
        )
        asset = FeatureAsset(
            feature_name="项目工程类型配置",
            menu_path="/pzgl/xmlx",
            api_endpoint="POST /pzgl/pzglXmlx/load.do",
            summary="维护项目工程类型基础配置。",
            sub_use_cases=[
                SubUseCaseSpec(
                    use_case_name="查询项目工程类型列表",
                    description="分页查询与筛选项目工程类型",
                    actors="系统管理员、部门领导",
                    priority="高",
                    pre_condition="用户已登录",
                    post_condition="展示符合权限的列表",
                    need_flowchart=False,
                    flow_steps=[UseCaseFlowStep(step_no=1, actor="用户", system_behavior="打开页面加载列表", business_rule="按角色隔离数据")],
                    scene_type="LIST",
                    list_columns=[ListColumnSpec(label="名称", display_rule="文本展示")],
                    filters=[FilterConditionSpec(label="名称", widget_type="文本输入框", description="模糊匹配")],
                    buttons=[ButtonLogicSpec(name="新建", logic="打开新建弹窗")],
                    case_business_rules="默认按创建时间倒序展示。",
                    permissions="管理员看全量，部门领导看本部门。",
                    non_functional_reqs="记录操作日志。",
                ),
                SubUseCaseSpec(
                    use_case_name="新增与编辑项目工程类型",
                    description="维护名称与编码",
                    actors="系统管理员",
                    priority="高",
                    need_flowchart=True,
                    flow_mermaid="flowchart LR\n  A[填写] --> B[保存]",
                    flow_steps=[UseCaseFlowStep(step_no=1, actor="用户", system_behavior="填写并提交", business_rule="名称与编码全局唯一")],
                    scene_type="FORM",
                    form_fields=[FormFieldSpec(label="编码", widget_type="文本输入框", business_rule="必填，仅支持字母数字")],
                    buttons=[ButtonLogicSpec(name="保存", logic="校验通过后提交")],
                    permissions="同列表权限。",
                    non_functional_reqs="数据库唯一索引兜底。",
                ),
            ],
        )
        md = MarkdownExporter.render_feature_markdown(asset)
        self.assertIn("### 3.1.1 查询项目工程类型列表", md)
        self.assertIn("**列表字段说明**", md)
        self.assertIn("**筛选条件**", md)
        self.assertIn("### 3.1.2 新增与编辑项目工程类型", md)
        self.assertIn("**表单字段说明**", md)
        self.assertIn("**3 功能及数据权限**", md)
        self.assertIn("**4 非功能性需求**", md)
        self.assertIn("```mermaid", md)


if __name__ == "__main__":
    unittest.main()
