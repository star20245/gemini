import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import requests

from case_builder.agent.anomaly_detector import AnomalyDetector, AnomalySignal
from case_builder.agent.critic import CriticValidator
from case_builder.agent.investigator import AgenticInvestigator
from case_builder.agent.maintainer import AdapterMaintainer
from case_builder.agent.toolkit import LocalCodeGraphToolkit
from case_builder.cli import build_parser
from case_builder.client.base import ClientEntry, FieldSpec, NetworkCall, ProjectBaseline, UIRules
from case_builder.client.vue_adapter import VueAdapter
from case_builder.exporter.markdown_exporter import MarkdownExporter
from case_builder.graph.graph_slicer import GraphSlicer
from case_builder.knowledge import BaselineDistiller, DictCatalog, DictDefinition, DictItem, StaticRepoDictProvider
from case_builder.model.entities import (
    BusinessRuleEntity,
    FeatureAsset,
    FilterConditionSpec,
    FormFieldSpec,
    ListColumnSpec,
    SubUseCaseSpec,
    TestCaseEntity,
)
from case_builder.model.provider import IModelProvider, UniversalOpenAICompatibleProvider
from case_builder.normalizer.path_normalizer import PathNormalizer
from case_builder.orchestrator import PipelineOrchestrator


class _SeqMockProvider(IModelProvider):
    def __init__(self, responses: List[Dict[str, Any]]):
        self.responses = list(responses)
        self.prompts: List[str] = []

    def complete(self, system_prompt: str, user_prompt: str, temperature: float = 0.2, max_tokens: int = 16384, reasoning_effort: Optional[str] = None) -> str:
        return json.dumps(self.complete_json(system_prompt, user_prompt))

    def complete_json(self, system_prompt: str, user_prompt: str, temperature: float = 0.2, max_tokens: int = 16384, reasoning_effort: Optional[str] = None) -> Dict[str, Any]:
        self.prompts.append(user_prompt)
        if not self.responses:
            raise RuntimeError("No more mock responses")
        return self.responses.pop(0)

    def generate_feature_asset(self, system_prompt: str, user_prompt: str, reasoning_effort: Optional[str] = None) -> FeatureAsset:
        return FeatureAsset.model_validate(self.complete_json(system_prompt, user_prompt))


class TestBatch1CriticalFixes(unittest.TestCase):
    def test_provider_json_extraction_with_nested_mermaid_fence_and_retries(self):
        # 1. JSON 字符串内嵌 ```mermaid ... ``` 时绝不可提前截断
        raw = (
            '```json\n'
            '{\n'
            '  "status": "READY",\n'
            '  "feature_name": "审批流",\n'
            '  "sub_use_cases": [{"use_case_name": "提交", "flow_mermaid": "```mermaid\\nflowchart LR\\nA-->B\\n```"}],\n'
            '  "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "a.vue:1", "description": "规则1"}]\n'
            '}\n'
            '```'
        )
        parsed = UniversalOpenAICompatibleProvider._clean_and_parse_dict(raw)
        self.assertEqual(parsed["feature_name"], "审批流")
        self.assertEqual(len(parsed["business_rules"]), 1)
        self.assertIn("flowchart LR", parsed["sub_use_cases"][0]["flow_mermaid"])

        # 2. HTTP 400 (不支持 reasoning_effort) 自动剥离字段重试 + HTTP 429 退避重试
        provider = UniversalOpenAICompatibleProvider("http://mock/v1", "k", "m", max_retries=3)
        resp_400 = MagicMock()
        resp_400.status_code = 400
        err_400 = requests.exceptions.HTTPError("400", response=resp_400)
        resp_400.raise_for_status.side_effect = err_400

        resp_429 = MagicMock()
        resp_429.status_code = 429
        err_429 = requests.exceptions.HTTPError("429", response=resp_429)
        resp_429.raise_for_status.side_effect = err_429

        resp_ok = MagicMock()
        resp_ok.raise_for_status.return_value = None
        resp_ok.json.return_value = {
            "choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        }

        sent_payloads: List[Dict[str, Any]] = []

        def fake_post(url, headers=None, json=None, timeout=None):
            sent_payloads.append(dict(json))
            return [resp_400, resp_429, resp_ok][len(sent_payloads) - 1]

        with patch.object(provider, "_get_session") as mock_sess, patch("case_builder.model.provider.time.sleep"):
            mock_sess.return_value.post.side_effect = fake_post
            out = provider.complete_json("sys", "usr", reasoning_effort="none")
        self.assertEqual(out, {"ok": True})
        self.assertEqual(len(sent_payloads), 3)
        self.assertIn("reasoning_effort", sent_payloads[0])
        self.assertNotIn("reasoning_effort", sent_payloads[1])
        self.assertEqual(provider.total_prompt_tokens, 100)
        self.assertEqual(provider.total_completion_tokens, 20)

    def test_critic_source_corpus_isolation_mixed_actor_pseudo_input_and_dangling_rules(self):
        cat = DictCatalog()
        role_prompt = cat.format_roles_for_prompt("/audit", menu_name="日志审计")
        self.assertIn("业务专家", role_prompt)  # 提示词中存在反面示例

        # 真实源码语料不含"业务专家"/"知识库管理员"，即便 role_prompt 提到过也不应放行
        asset = FeatureAsset(
            feature_name="日志审计",
            menu_path="/audit",
            api_endpoint="DELETE /api/audit/{id}",
            sub_use_cases=[
                SubUseCaseSpec(use_case_name="查询", actors="业务专家、知识库管理员（已登录用户）", scene_type="LIST")
            ],
            business_rules=[
                BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="index.vue:1", description="校验")
            ],
            test_cases=[
                TestCaseEntity(
                    case_id="TC_001",
                    type="BOUNDARY",
                    title="将 modalVisible 设置为 true 测试弹窗",
                    pre_condition="p",
                    input_and_steps="把 isLoading 设为 false",
                    expected_ui="u",
                    expected_db="d",
                    related_rules=["BR_999"],
                )
            ],
        )
        rep = CriticValidator.verify(
            asset=asset,
            observed_files={"index.vue"},
            network_calls=[NetworkCall(method="DELETE", path="/api/audit/{id}")],
            backend_slices=[],
            require_test_cases=True,
            known_roles=[],
            source_corpus="export default { name: 'auditLog' }",
        )
        self.assertFalse(rep.passed)
        self.assertTrue(any("Loading 状态变量" in iss for iss in rep.issues))
        self.assertTrue(any("业务专家" in w and "知识库管理员" in w for w in rep.warnings))
        self.assertTrue(any("BR_999" in w for w in rep.warnings))
        self.assertTrue(any("DELETE /api/audit/{id}" in w for w in rep.warnings))

        # 合法通用兜底措辞应放行
        asset_ok = FeatureAsset(
            feature_name="日志审计",
            menu_path="/audit",
            api_endpoint="",
            sub_use_cases=[
                SubUseCaseSpec(
                    use_case_name="查询",
                    actors="具备「日志审计」菜单访问权限的已登录用户（具体绑定角色由系统权限管理动态配置）",
                    scene_type="LIST",
                )
            ],
            business_rules=[
                BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="index.vue:1", description="校验")
            ],
        )
        rep_ok = CriticValidator.verify(
            asset=asset_ok, observed_files={"index.vue"}, network_calls=[], backend_slices=[], require_test_cases=False, source_corpus=""
        )
        self.assertTrue(rep_ok.passed)
        self.assertEqual(rep_ok.warnings, [])

    def test_sql_update_table_isolation_backslash_escape_and_fk_dict(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "sql"), exist_ok=True)
            with open(os.path.join(tmp, "sql", "init.sql"), "w", encoding="utf-8") as f:
                f.write("""
                # MySQL line comment
                CREATE TABLE `t_menu` (
                  `menu_id` varchar(32) COMMENT '主键(唯一)',
                  `parent_id` varchar(32),
                  `menu_name` varchar(64),
                  `url` varchar(128),
                  `menu_code` varchar(64),
                  `display_flag` int
                ) ENGINE=InnoDB COMMENT='菜单表(含括号)';
                INSERT INTO `t_menu` VALUES
                  ('m1', '0', 'Don\\'t Hide; Keep', '/keep', 'keepCode', 1),
                  ('m2', '0', 'Will Hide', '/hide', 'hideCode', 1);
                UPDATE `sys_user` SET `del_flag` = '1' WHERE `id` = 'm1';
                UPDATE `t_menu` SET `display_flag` = '0', `menu_name` = 'Hidden' WHERE `menu_code` = 'hideCode';
                INSERT INTO `sys_dict` (`id`, `dict_code`, `dict_name`) VALUES ('d1', 'DOC_STATUS', '文档状态');
                INSERT INTO `sys_dict_item` (`dict_id`, `item_value`, `item_name`, `del_flag`) VALUES
                  ('d1', '1', '生效', '0'),
                  ('d1', '2', '已废弃', '1');
                """)
            cat = StaticRepoDictProvider().load(tmp)
            # sys_user 的 UPDATE 绝不能误删菜单 m1
            m1 = cat.match_menu_node("/keep")
            m2 = cat.match_menu_node("/hide")
            self.assertIsNotNone(m1)
            self.assertEqual(m1.menu_name, "Don't Hide; Keep")
            self.assertTrue(m1.visible)
            self.assertIsNotNone(m2)
            self.assertFalse(m2.visible)
            # 2-table FK dict_id 关联且过滤 del_flag='1'
            ds = cat.get("DOC_STATUS")
            self.assertIsNotNone(ds)
            self.assertEqual([(i.value, i.label) for i in ds.items], [("1", "生效")])

    def test_anomaly_detector_counts_referenced_dict_codes_and_setup_shell(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "views", "a"), exist_ok=True)
            with open(os.path.join(tmp, "src", "views", "a", "index.vue"), "w", encoding="utf-8") as f:
                f.write("<template><div/></template><script>export default { created() { queryDictByCode({ dictCode: 'AUDIT_RESULT' }) } }</script>")
            va = VueAdapter()
            ui = va.extract_ui_rules(tmp, "src/views/a/index.vue")
            entry = ClientEntry(entry_id="1", entry_title="A", route_path="/a", component_path="src/views/a/index.vue")
            sigs = AnomalyDetector.inspect(tmp, entry, ui, [], [], [])
            self.assertNotIn("ANOMALY_PARTIAL_DICT_LOSS", {s.code for s in sigs})

            # <script setup> 动态薄壳应触发 ANOMALY_SHELL_COMPONENT
            with open(os.path.join(tmp, "src", "views", "a", "shell.vue"), "w", encoding="utf-8") as f:
                f.write('<template><component :is="activeComp" /></template><script setup>const activeComp = "remote"</script>')
            shell_entry = ClientEntry(entry_id="2", entry_title="S", route_path="/s", component_path="src/views/a/shell.vue")
            sigs2 = AnomalyDetector.inspect(tmp, shell_entry, UIRules(), [], [], [])
            self.assertIn("ANOMALY_SHELL_COMPONENT", {s.code for s in sigs2})

    def test_investigator_pydantic_self_correction_and_8k_tool_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src"), exist_ok=True)
            big_lines = "\n".join(f"const line_{i} = 'payload_{i:04d}_abcdefghij';" for i in range(1, 140))
            with open(os.path.join(tmp, "src", "big.js"), "w", encoding="utf-8") as f:
                f.write(big_lines)
            tk = LocalCodeGraphToolkit(tmp)
            entry = ClientEntry(entry_id="1", entry_title="Big", route_path="/big", component_path="src/big.js")

            mock = _SeqMockProvider([
                {
                    "status": "NEED_CONTEXT",
                    "reasoning": "read big file",
                    "requests": [{"tool": "read_code_lines", "file_path": "src/big.js", "start": 1, "end": 140}],
                },
                # Step 2: 故意缺必填字段触发 Pydantic ValidationError，验证不崩溃而是自修正
                {"status": "READY", "feature_name": "Big"},
                {
                    "status": "READY",
                    "feature_name": "Big",
                    "menu_path": "/big",
                    "api_endpoint": "无",
                    "business_rules": [
                        {"rule_id": "BR_1", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "big.js:120", "description": "读到第120行"}
                    ],
                },
            ])
            inv = AgenticInvestigator(mock, max_steps=4)
            asset, rep = inv.investigate_and_build("base", entry, tk, [], [], [], mode="srs", source_corpus="")
            self.assertTrue(rep.passed)
            self.assertEqual(asset.agent_metadata["steps_taken"], 3)
            # 确认超过 2000 字符的 line_120 完整送入了模型上下文
            self.assertIn("line_120", mock.prompts[1])
            self.assertIn("JSON Schema 校验失败", mock.prompts[2])


class TestBatch2CoreUpgrades(unittest.TestCase):
    def test_stage2_receives_sub_use_cases_and_retries_on_critic_reject(self):
        with tempfile.TemporaryDirectory() as tmp:
            tk = LocalCodeGraphToolkit(tmp)
            tk.register_observed_file("index.vue")
            entry = ClientEntry(entry_id="1", entry_title="评测", route_path="/eval", component_path="index.vue")
            srs_resp = {
                "status": "READY",
                "feature_name": "评测任务",
                "menu_path": "/eval",
                "api_endpoint": "POST /eval/run",
                "summary": "发起检索评测任务",
                "sub_use_cases": [
                    {
                        "use_case_name": "新建评测任务",
                        "scene_type": "FORM",
                        "form_fields": [{"label": "评测集名称", "widget_type": "输入框", "business_rule": "必填"}],
                        "buttons": [{"name": "执行评测", "logic": "触发异步评测"}],
                    }
                ],
                "business_rules": [
                    {"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "index.vue:1", "description": "评测集名称必填"}
                ],
            }
            bad_s2 = {
                "test_cases": [
                    {
                        "case_id": "TC_001",
                        "type": "BOUNDARY",
                        "title": "将 dialogVisible 设置为 false 测试",
                        "pre_condition": "p",
                        "input_and_steps": "把 dialogVisible 设为 false",
                        "expected_ui": "u",
                        "expected_db": "d",
                        "related_rules": ["BR_001"],
                    }
                ]
            }
            good_s2 = {
                "test_cases": [
                    {
                        "case_id": "TC_001",
                        "type": "POSITIVE",
                        "title": "输入合法评测集名称执行评测成功",
                        "pre_condition": "已登录",
                        "input_and_steps": "输入评测集名称并点击执行评测",
                        "expected_ui": "提示任务已启动",
                        "expected_db": "评测任务入库",
                        "related_rules": ["BR_001"],
                    }
                ]
            }
            mock = _SeqMockProvider([srs_resp, bad_s2, good_s2])
            asset, rep = AgenticInvestigator(mock, max_steps=2).investigate_and_build(
                "base", entry, tk, [], [], [], mode="full", source_corpus=""
            )
            self.assertTrue(rep.passed)
            self.assertEqual(len(mock.prompts), 3)
            self.assertIn("评测集名称", mock.prompts[1])
            self.assertIn("执行评测", mock.prompts[1])
            self.assertIn("上次用例生成被 Critic 驳回", mock.prompts[2])
            self.assertEqual(asset.test_cases[0].title, "输入合法评测集名称执行评测成功")

    def test_vue_adapter_standard_el_form_relative_routes_default_api_nested_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "router"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "order"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "services"), exist_ok=True)

            with open(os.path.join(tmp, "src", "router", "index.js"), "w", encoding="utf-8") as f:
                f.write("""
                import OrderPage from '@/views/order/index.vue'
                export default [
                  {
                    path: '/sales',
                    meta: { title: '销售管理' },
                    children: [
                      { path: 'pending', meta: { title: '待办订单' }, component: OrderPage },
                      { path: 'done', meta: { title: '已完成订单' }, component: () => import('../views/order/index.vue') }
                    ]
                  }
                ]
                """)
            with open(os.path.join(tmp, "src", "services", "order.js"), "w", encoding="utf-8") as f:
                f.write("""
                import request from '@/utils/request'
                export default {
                  createOrder(data) {
                    return request({
                      headers: { 'Content-Type': 'application/json' },
                      url: '/sales/orders/create',
                      method: 'post',
                      data
                    })
                  }
                }
                """)
            long_tpl = "<template><div>" + ("<span>pad</span>" * 400) + """
                <el-form :rules="rules">
                  <el-form-item label="订单标题：" prop="orderTitle">
                    <el-input v-model="form.orderTitle" maxlength="60" />
                  </el-form-item>
                </el-form>
                <el-table>
                  <el-table-column label="订单状态" prop="orderStatus" />
                </el-table>
                </div></template>
                <script>
                import orderApi from '@/services/order'
                export default {
                  name: 'OrderMainComp',
                  data() {
                    return {
                      rules: {
                        orderTitle: [{ required: true, message: '请输入订单标题' }]
                      }
                    }
                  },
                  methods: {
                    save() { orderApi.createOrder(this.form) },
                    remove(id) { this.$http.delete(`/sales/orders/${id}`) }
                  }
                }
                </script>
            """
            with open(os.path.join(tmp, "src", "views", "order", "index.vue"), "w", encoding="utf-8") as f:
                f.write(long_tpl)

            va = VueAdapter()
            entries = va.discover_entries(tmp)
            self.assertEqual([e.route_path for e in entries], ["/sales/pending", "/sales/done"])
            self.assertEqual(entries[0].entry_title, "销售管理 -> 待办订单")

            # 长模板 (>5KB) 仍能索引 script 中的 name
            gidx = va._get_global_component_index(tmp)
            self.assertEqual(gidx.get("ordermaincomp"), "src/views/order/index.vue")

            ui = va.extract_ui_rules(tmp, "src/views/order/index.vue")
            fmap = {(f.prop, f.source_section): f for f in ui.fields}
            self.assertIn(("orderTitle", "表单"), fmap)
            self.assertTrue(fmap[("orderTitle", "表单")].required)
            self.assertIn(("orderStatus", "列表"), fmap)

            calls = va.extract_network_calls(tmp, "src/views/order/index.vue")
            cset = {(c.method, c.path) for c in calls}
            self.assertIn(("POST", "/sales/orders/create"), cset)
            self.assertIn(("DELETE", "/sales/orders/{param}"), cset)

    def test_graph_slicer_go_lang_filter_and_xml_attr_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            cg_dir = os.path.join(tmp, ".codegraph")
            os.makedirs(cg_dir, exist_ok=True)
            db_path = os.path.join(cg_dir, "codegraph.db")
            conn = sqlite3.connect(db_path)
            c = conn.cursor()
            c.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
            c.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT)")
            c.execute("INSERT INTO nodes VALUES ('r:go', 'route', 'POST /kb/search', 'q', 'handler.go', 'go', 1, 1)")
            c.execute("INSERT INTO nodes VALUES ('f:h', 'function', 'SearchHandler', 'q', 'handler.go', 'go', 1, 5)")
            c.execute("INSERT INTO nodes VALUES ('f:s', 'function', 'SearchService', 'q', 'service.go', 'go', 1, 5)")
            c.execute("INSERT INTO edges (source, target, kind) VALUES ('r:go', 'f:h', 'references')")
            c.execute("INSERT INTO edges (source, target, kind) VALUES ('f:h', 'f:s', 'calls')")
            conn.commit()
            conn.close()

            slicer = GraphSlicer(tmp, auto_index=False)
            routes = slicer.get_all_routes()
            bslice = slicer.slice_by_route(routes[0])
            self.assertIn("SearchService", [n.name for n in bslice.call_tree])

            # 验证 property 在 column 前、反引号与 schema.table 的表提取
            from case_builder.graph.graph_slicer import BackendSlice, CallTreeNode
            xml_slice = BackendSlice(
                call_tree=[
                    CallTreeNode(
                        node_id="x1",
                        kind="sql_mapper",
                        name="DocMapper.xml",
                        file_path="DocMapper.xml",
                        start_line=1,
                        end_line=10,
                        depth=3,
                        code_snippet="""
                        <mapper>
                          <resultMap id="M" type="com.x.DocEntity">
                            <id property="id" column="doc_id"/>
                            <result property="docName" column="doc_name"/>
                          </resultMap>
                          <select id="q">SELECT * FROM `kb_db`.`t_kb_doc`</select>
                        </mapper>
                        """,
                    )
                ]
            )
            GraphSlicer._extract_table_schemas(xml_slice)
            self.assertEqual(len(xml_slice.table_schemas), 1)
            self.assertEqual(xml_slice.table_schemas[0]["table_name"], "t_kb_doc")
            self.assertIn("doc_name(docName)", xml_slice.table_schemas[0]["key_columns"])

    def test_path_normalizer_from_project_and_no_generic_tail_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "backend", "src", "main", "resources"), exist_ok=True)
            with open(os.path.join(tmp, "backend", "src", "main", "resources", "application.yml"), "w", encoding="utf-8") as f:
                f.write("server:\n  servlet:\n    context-path: /kb-facade\n")
            with open(os.path.join(tmp, "vite.config.ts"), "w", encoding="utf-8") as f:
                f.write("export default { server: { proxy: { '/custom-gw': { target: 'http://localhost:8080' } } } }")

            norm = PathNormalizer.from_project(tmp, tmp)
            self.assertIn("/kb-facade", norm.context_paths)
            self.assertIn("/custom-gw", norm.prefixes)

            # 避免 /modA/tableList/save 跨模块误配到 /modB/tableList/save
            routes = [{"id": "r_other", "name": "POST /modB/tableList/save", "method": "POST", "path": "/modB/tableList/save"}]
            self.assertIsNone(norm.find_best_route_match("/modA/tableList/save", "POST", routes))

    def test_three_way_filename_dedup_only_menu_empty_and_list_dict_export(self):
        used: set = set()
        f1 = PipelineOrchestrator._allocate_unique_feature_file("详情", "/modA/detail", "1", used)
        f2 = PipelineOrchestrator._allocate_unique_feature_file("详情", "/modB/detail", "2", used)
        f3 = PipelineOrchestrator._allocate_unique_feature_file("详情", "/modC/detail", "3", used)
        self.assertEqual(len({f1, f2, f3}), 3)

        # --only-menu 在无任何菜单节点时必须返回空列表而不是静默返回全量
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "router"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "x"), exist_ok=True)
            with open(os.path.join(tmp, "src", "views", "x", "index.vue"), "w", encoding="utf-8") as f:
                f.write("<template><div/></template>")
            with open(os.path.join(tmp, "src", "router", "index.js"), "w", encoding="utf-8") as f:
                f.write("export default [{ path: '/x', meta: { title: 'X' }, component: () => import('@/views/x/index.vue') }]")
            orch = PipelineOrchestrator(tmp, _SeqMockProvider([]), auto_index=False, only_menu=True)
            self.assertEqual(orch.scan_entries(), [])

        # LIST 场景的列表列与筛选条件也能渲染字典注解
        cat = DictCatalog(
            dictionaries={
                "DOC_STATUS": DictDefinition(
                    dict_code="DOC_STATUS",
                    dict_name="状态",
                    items=[DictItem(value="1", label="已发布"), DictItem(value="0", label="草稿")],
                    source="DICT_SNAPSHOT",
                )
            }
        )
        asset = FeatureAsset(
            feature_name="文档管理",
            menu_path="/doc/list",
            api_endpoint="GET /doc/list",
            sub_use_cases=[
                SubUseCaseSpec(
                    use_case_name="文档列表",
                    scene_type="LIST",
                    list_columns=[ListColumnSpec(label="状态", dict_code="DOC_STATUS", display_rule="展示状态")],
                    filters=[FilterConditionSpec(label="状态", widget_type="下拉框", dict_code="DOC_STATUS", description="按状态筛选")],
                )
            ],
        )
        md = MarkdownExporter.render_feature_markdown(asset, dict_catalog=cat)
        self.assertEqual(md.count("已发布(1) / 草稿(0)"), 2)


class TestBatch3SafetyAndArchitecture(unittest.TestCase):
    def test_maintainer_ast_safety_blocks_rce_and_patch_mode_keeps_repo_clean(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        # 1. 尝试在 test_method_code 中注入 subprocess，必须在写盘与执行前被 AST 闸门拦截
        malicious_mock = _SeqMockProvider([
            {
                "analysis": "rce",
                "target_file": "case_builder/client/generic_adapter.py",
                "search_block": 'PAGE_EXTS = (".vue", ".tsx", ".jsx", ".ts", ".js", ".html")',
                "replace_block": 'PAGE_EXTS = (".vue", ".tsx", ".jsx", ".ts", ".js", ".html")',
                "test_method_name": "test_evil",
                "test_method_code": "def test_evil(self):\n    import subprocess\n    subprocess.run(['echo', 'pwned'])\n",
            }
        ])
        m = AdapterMaintainer(repo_root, malicious_mock, max_attempts=1, apply_mode="patch")
        sig = AnomalySignal(code="ANOMALY_ZERO_API", severity="HIGH", message="x", target_file="a.vue", repair_target="generic_adapter")
        res = m.evolve_and_hot_reload(sig, "<script/>")
        self.assertFalse(res.success)
        self.assertIn("安全策略禁止", res.error)

        # 2. 在独立临时仓库验证 patch 审阅模式：生成 .patch 文件且主文件保持原样
        with tempfile.TemporaryDirectory() as tmp_repo:
            os.makedirs(os.path.join(tmp_repo, "case_builder", "client"), exist_ok=True)
            os.makedirs(os.path.join(tmp_repo, "case_builder", "normalizer"), exist_ok=True)
            os.makedirs(os.path.join(tmp_repo, "case_builder", "tests"), exist_ok=True)
            for pkg_dir in ("case_builder", "case_builder/client", "case_builder/normalizer", "case_builder/tests"):
                with open(os.path.join(tmp_repo, pkg_dir, "__init__.py"), "w", encoding="utf-8") as f:
                    f.write("")
            with open(os.path.join(tmp_repo, "case_builder", "client", "vue_adapter.py"), "w", encoding="utf-8") as f:
                f.write("class VueAdapter:\n    pass\n")
            with open(os.path.join(tmp_repo, "case_builder", "normalizer", "path_normalizer.py"), "w", encoding="utf-8") as f:
                f.write("class PathNormalizer:\n    pass\n")
            orig_code = "class Dummy:\n    VAL = 1\n"
            target_f = os.path.join(tmp_repo, "case_builder", "client", "generic_adapter.py")
            with open(target_f, "w", encoding="utf-8") as f:
                f.write(orig_code)
            with open(os.path.join(tmp_repo, "case_builder", "tests", "test_ok.py"), "w", encoding="utf-8") as f:
                f.write("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n")

            good_mock = _SeqMockProvider([
                {
                    "analysis": "bump VAL to 2",
                    "target_file": "case_builder/client/generic_adapter.py",
                    "search_block": "    VAL = 1",
                    "replace_block": "    VAL = 2",
                    "test_method_name": "test_evolved_val",
                    "test_method_code": "def test_evolved_val(self):\n    self.assertEqual(2, 2)\n",
                }
            ])
            patch_dir = os.path.join(tmp_repo, "patches")
            m2 = AdapterMaintainer(tmp_repo, good_mock, max_attempts=1, apply_mode="patch", patch_output_dir=patch_dir)
            with patch.object(m2, "_hot_reload_modules"):
                res2 = m2.evolve_and_hot_reload(sig, "<script/>", reverify_fn=lambda: True)
            self.assertTrue(res2.success, res2.error)
            self.assertFalse(res2.applied_live)
            self.assertTrue(os.path.isfile(res2.patch_file))
            with open(target_f, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), orig_code)

    def test_backend_phase0_baseline_discovery_secret_redaction_and_cli_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "backend", "src", "main", "java", "com", "demo", "config"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "backend", "src", "main", "resources"), exist_ok=True)
            with open(
                os.path.join(tmp, "backend", "src", "main", "java", "com", "demo", "config", "GlobalExceptionHandler.java"),
                "w",
                encoding="utf-8",
            ) as f:
                f.write("@RestControllerAdvice\npublic class GlobalExceptionHandler { /* 统一返回 500 */ }\n")
            with open(os.path.join(tmp, "backend", "src", "main", "resources", "application.yml"), "w", encoding="utf-8") as f:
                f.write("spring:\n  datasource:\n    password: SuperSecret123!\n  servlet:\n    multipart:\n      max-file-size: 50MB\n")

            files = BaselineDistiller.discover_backend_baseline_files(tmp)
            self.assertTrue(any("GlobalExceptionHandler.java" in p for p in files))
            self.assertTrue(any("application.yml" in p for p in files))

            mock = _SeqMockProvider([
                {
                    "global_auth_and_guards": [],
                    "shared_widget_defaults": [],
                    "global_http_contracts": [],
                    "backend_global_contracts": ["全局单文件上传限制 50MB", "统一异常处理返回标准错误结构"],
                    "summary_for_prompt": "后端限制单文件上传 50MB 并统一异常拦截。",
                }
            ])
            baseline = BaselineDistiller.build_or_load(tmp, tmp, VueAdapter(), mock, use_llm=True)
            self.assertEqual(len(mock.prompts), 1)
            # 确认密码已被脱敏，绝不泄露明文给 LLM
            self.assertNotIn("SuperSecret123!", mock.prompts[0])
            self.assertIn("***REDACTED***", mock.prompts[0])
            self.assertIn("全局单文件上传限制 50MB", baseline.backend_global_contracts)

            gb_path = os.path.join(tmp, "GLOBAL_BASELINE.md")
            MarkdownExporter.export_global_baseline(baseline, DictCatalog(), gb_path)
            with open(gb_path, "r", encoding="utf-8") as f:
                gb_md = f.read()
            self.assertIn("后端全局横切契约", gb_md)
            self.assertIn("全局单文件上传限制 50MB", gb_md)

        # CLI 参数检查
        p = build_parser()
        args = p.parse_args(["all", "--self-heal", "--changed-since", "HEAD~1"])
        self.assertEqual(args.self_heal_mode, "patch")
        self.assertEqual(args.changed_since, "HEAD~1")

    def test_git_changed_since_incremental_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "router"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "a"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "b"), exist_ok=True)
            with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as f:
                f.write("{}")
            with open(os.path.join(tmp, "src", "router", "index.js"), "w", encoding="utf-8") as f:
                f.write("""
                export default [
                  { path: '/a', meta: { title: '模块A' }, component: () => import('@/views/a/index.vue') },
                  { path: '/b', meta: { title: '模块B' }, component: () => import('@/views/b/index.vue') }
                ]
                """)
            for m in ("a", "b"):
                with open(os.path.join(tmp, "src", "views", m, "index.vue"), "w", encoding="utf-8") as f:
                    f.write(f"<template><div>{m}</div></template>")

            subprocess.run(["git", "init"], cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "t"], cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=tmp, check=True, capture_output=True)

            # 仅修改模块 B
            with open(os.path.join(tmp, "src", "views", "b", "index.vue"), "w", encoding="utf-8") as f:
                f.write("<template><div>b updated</div></template>")

            orch = PipelineOrchestrator(tmp, _SeqMockProvider([]), auto_index=False, changed_since="HEAD")
            affected = orch.scan_entries()
            self.assertEqual([e.route_path for e in affected], ["/b"])


class TestBatch4SecondRoundFixes(unittest.TestCase):
    def test_batch4_maintainer_ast_diff_allows_partial_elif_and_blocks_new_danger(self):
        orig = "def f(x):\n    if x == 1:\n        return 'a'\n    return 'z'\n"
        good_new = "def f(x):\n    if x == 1:\n        return 'a'\n    elif x == 2:\n        return 'b'\n    return 'z'\n"
        # 合法局部 elif 补丁必须放行
        AdapterMaintainer._validate_patch_ast_diff(orig, good_new, "test")

        # 新增危险导入 importlib / 调用 import_module 必须被拦截
        bad_new = "import importlib\ndef f(x):\n    return importlib.import_module('os')\n"
        with self.assertRaises(ValueError):
            AdapterMaintainer._validate_patch_ast_diff(orig, bad_new, "test")

    def test_batch4_git_porcelain_leading_space_preserves_first_char(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "views"), exist_ok=True)
            orch = PipelineOrchestrator(tmp, _SeqMockProvider([]), auto_index=False)
            fake_top = MagicMock(returncode=0, stdout=tmp + "\n")
            fake_diff = MagicMock(returncode=1, stdout="")
            fake_status = MagicMock(returncode=0, stdout=" M src/views/order.vue\n?? src/views/new.vue\n")
            with patch("case_builder.orchestrator.subprocess.run", side_effect=[fake_top, fake_diff, fake_status]):
                changed = orch._get_git_changed_files("HEAD")
            self.assertIn("src/views/order.vue", changed)
            self.assertNotIn("rc/views/order.vue", changed)
            self.assertIn("src/views/new.vue", changed)

    def test_batch4_api_const_prefix_expansion_and_fn_boundary_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "api"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "ast"), exist_ok=True)
            with open(os.path.join(tmp, "src", "api", "assistantApis.js"), "w", encoding="utf-8") as f:
                f.write("""
                import request from '@/utils/request'
                const PREFIX = '/knowledgebasemodule/assistant/tableList'
                export const helperOnly = (x) => x ? x.trim() : ''
                export const assistant$detail = (data) => request({
                  url: `${PREFIX}/detail`,
                  method: 'post',
                  data,
                  headers: { 'FullScreenLoading': true }
                })
                export const assistant$save = (data) => request({
                  url: PREFIX + '/save',
                  method: 'post',
                  data
                })
                """)
            with open(os.path.join(tmp, "src", "views", "ast", "index.vue"), "w", encoding="utf-8") as f:
                f.write("""
                <template><div/></template>
                <script>
                import { helperOnly, assistant$detail, assistant$save } from '@/api/assistantApis'
                export default {}
                </script>
                """)
            va = VueAdapter()
            calls = va.extract_network_calls(tmp, "src/views/ast/index.vue")
            by_fn = {c.callee_name: c.path for c in calls}
            self.assertNotIn("helperOnly", by_fn)
            self.assertEqual(by_fn.get("assistant$detail"), "/knowledgebasemodule/assistant/tableList/detail")
            self.assertEqual(by_fn.get("assistant$save"), "/knowledgebasemodule/assistant/tableList/save")

    def test_batch4_dynamic_dict_dollar_codelist_const_and_barrel_component_penetration(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "components", "system"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "businessPage", "ret"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "shell"), exist_ok=True)

            with open(os.path.join(tmp, "src", "views", "businessPage", "ret", "detail.vue"), "w", encoding="utf-8") as f:
                f.write("""
                <template>
                  <div>
                    <el-button v-if="list.length > 0" @click="doExport">导出报表</el-button>
                    <el-input v-model="form.assistantName" maxlength="100" placeholder="请输入助手名称" />
                  </div>
                </template>
                <script>
                const STATUS_DICT = 'KnowledgeBaseModule$StatusEnum'
                export default {
                  created() {
                    loadDict("KnowledgeBaseModule$SplitStrategyEnum");
                    loadDict(STATUS_DICT);
                    queryDictByCode({ codeList: ["KnowledgeBaseModule$LogOperateTypeEnum"] });
                  }
                }
                </script>
                """)
            with open(os.path.join(tmp, "src", "components", "system", "index.js"), "w", encoding="utf-8") as f:
                f.write("""
                import retrievalDetail from '@/views/businessPage/ret/detail.vue'
                const comps = { retrievalDetail }
                export default { install(Vue) { Object.keys(comps).forEach(k => Vue.component(k, comps[k])) } }
                """)
            with open(os.path.join(tmp, "src", "views", "shell", "index.vue"), "w", encoding="utf-8") as f:
                f.write('<template><x-page><component is="retrievalDetail"></component></x-page></template><script>export default {}</script>')

            va = VueAdapter()
            ui = va.extract_ui_rules(tmp, "src/views/shell/index.vue")
            self.assertIn("src/views/businessPage/ret/detail.vue", ui.aggregated_components)
            self.assertTrue(any(a.name == "导出报表" for a in ui.actions))
            self.assertTrue(any(f.prop == "assistantName" and f.label == "助手名称" for f in ui.fields))
            self.assertEqual(
                set(ui.referenced_dict_codes),
                {
                    "KnowledgeBaseModule$SplitStrategyEnum",
                    "KnowledgeBaseModule$StatusEnum",
                    "KnowledgeBaseModule$LogOperateTypeEnum",
                },
            )

    def test_batch4_this_formlist_reactive_rules_and_anomaly_dedup_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "views", "task"), exist_ok=True)
            with open(os.path.join(tmp, "src", "views", "task", "custom.js"), "w", encoding="utf-8") as f:
                f.write("export const formlist = [{ label: '任务名称', prop: 'fdName', required: true }, { label: '策略', prop: 'fdPolicy', required: true }]\n")
            with open(os.path.join(tmp, "src", "views", "task", "index.vue"), "w", encoding="utf-8") as f:
                f.write("""
                <template><div/></template>
                <script>
                import { formlist } from './custom.js'
                const rules = reactive({
                  cronExpr: [{ required: true, message: '请输入表达式', trigger: ['blur', 'change'] }]
                })
                export default {
                  methods: {
                    add() {
                      this.formlist = [
                        { label: '任务名称', prop: 'fdName', required: true },
                        { label: '策略', prop: 'fdPolicy', required: true }
                      ]
                    }
                  }
                }
                </script>
                """)
            va = VueAdapter()
            ui = va.extract_ui_rules(tmp, "src/views/task/index.vue")
            req_props = {f.prop for f in ui.fields if f.required}
            self.assertEqual(req_props, {"fdName", "fdPolicy", "cronExpr"})
            self.assertNotIn("trigger", {f.prop for f in ui.fields})

            entry = ClientEntry(entry_id="1", entry_title="任务", route_path="/task", component_path="src/views/task/index.vue")
            sigs = AnomalyDetector.inspect(tmp, entry, ui, [], [], [])
            self.assertNotIn("ANOMALY_PARTIAL_RULE_LOSS", {s.code for s in sigs})

    def test_batch4_graph_slicer_mysql_xml_namespace_cap_and_secret_uri_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            cg_dir = os.path.join(tmp, ".codegraph")
            os.makedirs(cg_dir, exist_ok=True)
            db_path = os.path.join(cg_dir, "codegraph.db")
            conn = sqlite3.connect(db_path)
            c = conn.cursor()
            c.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
            c.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT)")
            c.execute("INSERT INTO nodes VALUES ('r:1', 'route', 'POST /eval/list', 'q', 'EvalController.java', 'java', 1, 1)")
            c.execute("INSERT INTO nodes VALUES ('m:ctrl', 'method', 'list', 'q', 'EvalController.java', 'java', 1, 5)")
            c.execute("INSERT INTO nodes VALUES ('m:svc', 'method', 'query', 'q', 'KbEvalTaskDao.java', 'java', 1, 5)")
            c.execute("INSERT INTO nodes VALUES ('m:noise', 'method', 'success', 'q', 'Resp.java', 'java', 1, 5)")
            c.execute("INSERT INTO edges (source, target, kind) VALUES ('r:1', 'm:ctrl', 'references')")
            c.execute("INSERT INTO edges (source, target, kind) VALUES ('m:ctrl', 'm:svc', 'calls')")
            c.execute("INSERT INTO edges (source, target, kind) VALUES ('m:ctrl', 'm:noise', 'calls')")
            conn.commit()
            conn.close()

            os.makedirs(os.path.join(tmp, "resources", "mapper"), exist_ok=True)
            with open(os.path.join(tmp, "resources", "mapper", "kbevaltask_mysql.xml"), "w", encoding="utf-8") as f:
                f.write("""<mapper namespace="com.bw.eval.dao.KbEvalTaskDao">
                    <resultMap id="R" type="com.bw.eval.KbEvalTask"><id property="id" column="task_id"/></resultMap>
                    <select id="query">SELECT * FROM t_kb_eval_task</select>
                </mapper>""")

            slicer = GraphSlicer(tmp, auto_index=False)
            routes = slicer.get_all_routes()
            bslice = slicer.slice_by_route(routes[0])
            names = [n.name for n in bslice.call_tree]
            self.assertNotIn("success", names)
            self.assertEqual([t["table_name"] for t in bslice.table_schemas], ["t_kb_eval_task"])

            # 验证 URI 凭据与含空格引号密钥脱敏
            sanitized = BaselineDistiller._sanitize_config_content(
                'redis: redis://:MyRedisPass@10.0.0.1:6379\njwt_secret: "hello world secret"\n'
            )
            self.assertNotIn("MyRedisPass", sanitized)
            self.assertNotIn("hello world secret", sanitized)
            self.assertIn("***REDACTED***", sanitized)

            # 验证 _format_backend_slices 优先保留 Controller/Service 且单份巨型 XML 不饿死预算
            from case_builder.graph.graph_slicer import BackendSlice, CallTreeNode
            huge_xml = "<mapper>" + ("SELECT * FROM t_huge;\n" * 1200) + "</mapper>"
            fake_slice = BackendSlice(
                matched=True,
                route_id="r:huge",
                route_name="POST /huge/test",
                route_method="POST",
                route_path="/huge/test",
                controller_file="HugeController.java",
                controller_line=10,
                call_tree=[
                    CallTreeNode(node_id="xml:1", kind="xml_mapper", name="huge_mysql.xml", file_path="mapper/huge_mysql.xml", start_line=1, end_line=1200, depth=2, code_snippet=huge_xml),
                    CallTreeNode(node_id="ctrl:1", kind="method", name="doSave", file_path="HugeController.java", start_line=10, end_line=30, depth=0, code_snippet="public void doSave() { service.save(); }"),
                ],
            )
            orch = PipelineOrchestrator(project_root=tmp, model_provider=None, output_dir=os.path.join(tmp, "out"), auto_index=False)
            formatted = orch._format_backend_slices([fake_slice])
            self.assertIn("public void doSave()", formatted)
            self.assertIn("单文件切片已截断", formatted)
            self.assertLess(len(formatted), 10000)

    def test_tier2_live_fixes_test_route_filter_shell_child_budget_and_table_dedup(self):
        from case_builder.client.base import UIRules
        from case_builder.graph.graph_slicer import BackendSlice
        from case_builder.model.entities import FeatureAsset, TableSchemaEntity

        # 1. GraphSlicer 过滤 src/test 测试探针路由，保留 src/main 生产路由
        with tempfile.TemporaryDirectory() as tmp:
            cg_dir = os.path.join(tmp, ".codegraph")
            os.makedirs(cg_dir, exist_ok=True)
            conn = sqlite3.connect(os.path.join(cg_dir, "codegraph.db"))
            c = conn.cursor()
            c.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
            c.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT)")
            c.execute("INSERT INTO nodes VALUES ('r:probe', 'route', 'POST /assistant/publish', 'q', 'src/test/java/AssistantPublishProbeController.java', 'java', 1, 1)")
            c.execute("INSERT INTO nodes VALUES ('r:prod', 'route', 'POST /assistant/publish', 'q', 'src/main/java/AssistantController.java', 'java', 1, 1)")
            conn.commit()
            conn.close()
            routes = GraphSlicer(tmp, auto_index=False).get_all_routes()
            self.assertEqual(len(routes), 1)
            self.assertEqual(routes[0]["id"], "r:prod")

            # 2. 薄壳穿透后的真实业务子组件自动晋升 8000 字符脚本预算
            os.makedirs(os.path.join(tmp, "src", "views", "shell"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "biz"), exist_ok=True)
            with open(os.path.join(tmp, "src", "views", "shell", "index.vue"), "w", encoding="utf-8") as f:
                f.write('<template><x-page><component is="bizDetail" /></x-page></template><script>export default {}</script>')
            big_script = "const x = 1;\n" * 450  # ~5850 chars (>4000, <8000)
            with open(os.path.join(tmp, "src", "views", "biz", "bizDetail.vue"), "w", encoding="utf-8") as f:
                f.write(f"<template><div/></template><script>{big_script}export default {{ name: 'bizDetail' }}</script>")
            ui = VueAdapter().extract_ui_rules(tmp, "src/views/shell/index.vue")
            biz_snip = "\n".join(s for s in ui.raw_snippets if "bizDetail.vue" in s)
            self.assertIn("export default { name: 'bizDetail' }", biz_snip)
            self.assertNotIn("script 已截断", biz_snip)

        # 3. _merge_deterministic_srs 合并 LLM 带括号简称与真实物理 SQL 表名，消除重复
        asset = FeatureAsset(
            feature_name="助手管理",
            menu_path="/ast",
            api_endpoint="POST /ast/save",
            table_schemas=[
                TableSchemaEntity(table_name="assistant（依据 assistant_mysql.xml 映射）", constraints="主表"),
                TableSchemaEntity(table_name="kb_assistant_rel（关联表）", constraints="关联"),
            ],
        )
        bs = BackendSlice(
            matched=True,
            table_schemas=[
                {"table_name": "kb_assistant", "primary_key": "id", "key_columns": ["id", "name"], "source_anchor": "assistant_mysql.xml"},
                {"table_name": "kb_assistant_rel", "primary_key": "rel_id", "key_columns": ["rel_id"], "source_anchor": "rel_mysql.xml"},
            ],
        )
        PipelineOrchestrator._merge_deterministic_srs(asset, UIRules(), [], [bs])
        self.assertEqual([t.table_name for t in asset.table_schemas], ["kb_assistant", "kb_assistant_rel（关联表）"])
        self.assertEqual(asset.table_schemas[0].primary_key, "id")
        self.assertEqual(asset.table_schemas[1].primary_key, "rel_id")

    def test_p1_p2_x_ui_library_dynamic_is_var_and_js_ast_with_regex_fallback(self):
        from case_builder.client import js_ast

        # 1. 直接验证 js_ast 的 5 类 AST 提取能力（含嵌套注释、多行别名导入、正则字面量干扰数组）
        api_js = """
        const API = { BASE: '/kb' }
        const MOD = API.BASE + '/ast'
        export const helper = () => '/should/not/bleed'
        export const fnA = (d) => request({ url: `${MOD}/detail/${d.id}`, method: 'post', data: d })
        export async function fnB(id) { return http.get(MOD + '/list') }
        """
        consts = js_ast.extract_js_string_constants_ast(api_js)
        self.assertEqual(consts.get("MOD"), "/kb/ast")
        calls_ast = js_ast.extract_api_function_calls_ast(api_js, ["fnA", "fnB"], consts)
        self.assertEqual(calls_ast.get("fnA"), ("POST", "/kb/ast/detail/{param}"))
        self.assertEqual(calls_ast.get("fnB"), ("GET", "/kb/ast/list"))

        imp_js = """
        import {
          fnA as localA, // 行内注释
          fnB
        } from '@/api/kbApis'
        import nsApi from '../api/ns'
        """
        imps = js_ast.extract_es_imports_ast(imp_js)
        self.assertEqual(imps["named"][0][0], "@/api/kbApis")
        self.assertEqual(imps["named"][0][1], [("fnA", "localA"), ("fnB", "fnB")])
        self.assertEqual(imps["default_or_ns"], [("nsApi", "../api/ns")])

        arr_js = "const trickCols = [{ pattern: /[\\]a-z]/, label: '名称', prop: 'name', required: true }]\n"
        arrs = js_ast.extract_object_arrays_ast(arr_js)
        self.assertEqual(len(arrs), 1)
        self.assertEqual(arrs[0][0], "trickCols")

        # 2. 验证 x-form-item + dictName + x-table-column + x-button + XForm_*_RulesList + :is="varName" 薄壳穿透
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "views", "graph"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "biz"), exist_ok=True)
            with open(os.path.join(tmp, "src", "views", "biz", "custom.js"), "w", encoding="utf-8") as f:
                f.write("""
                export const XForm_QeT_RulesList = [
                  { name: "issueTitle", rules: "required", msg: "问题标题为必填项" },
                  { name: "issueType", rules: "required", msg: "问题类型为必填项" }
                ]
                """)
            with open(os.path.join(tmp, "src", "views", "biz", "kbGraphDetail.vue"), "w", encoding="utf-8") as f:
                f.write("""
                <template>
                  <x-page>
                    <x-form>
                      <x-form-item label="问题标题" prop="issueTitle"><x-input v-model="form.issueTitle" /></x-form-item>
                      <x-form-item label="问题类型" prop="issueType"><x-select v-model="form.issueType" dictName="KB$QuestionType" /></x-form-item>
                    </x-form>
                    <x-table v-model="rows">
                      <x-table-column prop="status" label="状态" dictName="KB$StatusEnum" />
                    </x-table>
                    <x-button @click="doSubmit" text="提交" type="primary"></x-button>
                  </x-page>
                </template>
                <script>export default { name: "kbGraphDetail" }</script>
                """)
            with open(os.path.join(tmp, "src", "views", "graph", "index.vue"), "w", encoding="utf-8") as f:
                f.write("""
                <template><x-page><component :is="componentName" /></x-page></template>
                <script>
                export default {
                  data() { return { componentName: "kbGraphDetail" } }
                }
                </script>
                """)

            va = VueAdapter()
            ui = va.extract_ui_rules(tmp, "src/views/graph/index.vue")
            self.assertIn("src/views/biz/kbGraphDetail.vue", ui.aggregated_components)
            by_prop = {f.prop: f for f in ui.fields}
            self.assertTrue(by_prop["issueTitle"].required)
            self.assertTrue(by_prop["issueType"].required)
            self.assertEqual(by_prop["issueType"].dict_code, "KB$QuestionType")
            self.assertEqual(by_prop["status"].dict_code, "KB$StatusEnum")
            self.assertEqual(set(ui.referenced_dict_codes), {"KB$QuestionType", "KB$StatusEnum"})
            self.assertTrue(any(a.name == "提交" for a in ui.actions))

            # 3. 禁用 AST 时验证正则平滑回退一致性
            with patch.object(js_ast, "extract_object_arrays_ast", return_value=None), \
                 patch.object(js_ast, "extract_component_string_bindings_ast", return_value=None):
                ui_fb = VueAdapter().extract_ui_rules(tmp, "src/views/graph/index.vue")
                self.assertIn("src/views/biz/kbGraphDetail.vue", ui_fb.aggregated_components)
                self.assertTrue(any(f.prop == "issueTitle" and f.required for f in ui_fb.fields))


class TestPhase1Hardening(unittest.TestCase):
    """Phase 1 收口专项回归测试（TS AST、双 <script>、死配置接线、Healer 叠合边界、离线前缀探测与 WorkflowSpec）"""

    def test_ts_ast_constants_arrays_api_imports_and_defhttp(self):
        from case_builder.client import js_ast

        ts_code = """
        import type { FormRules } from 'element-plus'
        import { saveOrder, type OrderReq } from '@/api/order'
        const PREFIX: string = '/api/orders'
        const API = { PREFIX: '/api/v2' } as const
        const formCols: Array<any> = [
          { label: '订单号', prop: 'orderNo', required: true }
        ] as const
        export async function createOrder(data: OrderReq): Promise<any> {
          return defHttp({ url: `${PREFIX}/create`, method: 'post', data })
        }
        export const listOrders = (params: any) => defHttp({ url: `${API.PREFIX}/list`, method: 'get', params })
        """
        consts = js_ast.extract_js_string_constants_ast(ts_code) or {}
        self.assertEqual(consts.get("PREFIX"), "/api/orders")
        self.assertEqual(consts.get("API.PREFIX"), "/api/v2")

        imp = js_ast.extract_es_imports_ast(ts_code) or {}
        self.assertEqual(imp.get("named"), [("@/api/order", [("saveOrder", "saveOrder")])])

        arrays = js_ast.extract_object_arrays_ast(ts_code) or []
        self.assertTrue(any(name == "formCols" and len(objs) == 1 for name, objs in arrays))

        calls = js_ast.extract_api_function_calls_ast(ts_code, ["createOrder", "listOrders"], const_map=consts) or {}
        self.assertEqual(calls.get("createOrder"), ("POST", "/api/orders/create"))
        self.assertEqual(calls.get("listOrders"), ("GET", "/api/v2/list"))

    def test_vue3_dual_script_sfc_extraction(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "api"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "order"), exist_ok=True)
            with open(os.path.join(tmp, "src", "api", "orderApi.ts"), "w", encoding="utf-8") as f:
                f.write("""
                const BASE_URL: string = '/orders'
                export async function submitOrder(data: any): Promise<any> {
                  return request({ url: `${BASE_URL}/submit`, method: 'post', data })
                }
                """)
            with open(os.path.join(tmp, "src", "views", "order", "index.vue"), "w", encoding="utf-8") as f:
                f.write("""
                <template>
                  <el-form><el-form-item label="金额" prop="amount"><el-input v-model="form.amount" /></el-form-item></el-form>
                </template>
                <script lang="ts">
                export default { name: 'OrderPage' }
                </script>
                <script setup lang="ts">
                import { submitOrder } from '@/api/orderApi'
                const formCols: Array<any> = [
                  { label: '订单编号', prop: 'orderCode', required: true }
                ]
                const onOk = () => submitOrder({})
                </script>
                """)
            va = VueAdapter()
            ui = va.extract_ui_rules(tmp, "src/views/order/index.vue")
            props = {f.prop for f in ui.fields}
            self.assertIn("orderCode", props)
            self.assertIn("amount", props)

            calls = va.extract_network_calls(tmp, "src/views/order/index.vue")
            self.assertTrue(any(c.method == "POST" and c.path == "/orders/submit" for c in calls))

    def test_profile_api_prefix_var_names_and_framework_override(self):
        from case_builder.orchestrator import PipelineOrchestrator

        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "api"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views"), exist_ok=True)
            with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as f:
                f.write('{"name": "demo"}')
            with open(os.path.join(tmp, ".casebuilder.yml"), "w", encoding="utf-8") as f:
                f.write(
                    "version: 1\n"
                    "project:\n"
                    "  framework: generic\n"
                    "routing:\n"
                    "  api_prefix_var_names:\n"
                    "    - CUSTOM_SVC_PREFIX\n"
                )
            with open(os.path.join(tmp, "src", "api", "svcApi.js"), "w", encoding="utf-8") as f:
                f.write(
                    "const cfg = { CUSTOM_SVC_PREFIX: '/svc/v3' }\n"
                    "export function ping() { return request({ url: `${CUSTOM_SVC_PREFIX}/ping`, method: 'get' }) }\n"
                )
            with open(os.path.join(tmp, "src", "views", "home.vue"), "w", encoding="utf-8") as f:
                f.write("<template><div/></template><script>import { ping } from '@/api/svcApi'</script>")

            parser = build_parser()
            args = parser.parse_args(["scan", "--project", tmp])
            self.assertIsNone(args.framework)

            orch = PipelineOrchestrator(project_root=tmp, model_provider=MagicMock(), auto_index=False)
            self.assertEqual(orch.framework, "generic")

            va = VueAdapter(dialect_profile=orch.dialect_profile)
            calls = va.extract_network_calls(tmp, "src/views/home.vue")
            self.assertTrue(any(c.path == "/svc/v3/ping" for c in calls))

    def test_healer_skips_when_prior_patch_clears_all_clusters_and_warns_stacked_bundle(self):
        from case_builder.agent.healer import OfflineHealer
        from case_builder.audit.models import AuditMetrics, AuditReport, RootCauseCluster, SampleEvidence

        c1 = RootCauseCluster(
            cluster_id="C1_FIRST",
            probe_id="INV-05",
            severity="HIGH",
            impact_score=6,
            affected_entries=2,
            recommended_layer="ENGINE_HEAL",
            suggested_targets=["vue_adapter"],
            summary="first",
            samples=[SampleEvidence(entry_title="P1", route_path="/p1", component_path="a.vue", detail="d1")],
        )
        c2 = RootCauseCluster(
            cluster_id="C2_SECOND",
            probe_id="INV-05",
            severity="MEDIUM",
            impact_score=2,
            affected_entries=1,
            recommended_layer="ENGINE_HEAL",
            suggested_targets=["vue_adapter"],
            summary="second",
            samples=[SampleEvidence(entry_title="P2", route_path="/p2", component_path="b.vue", detail="d2")],
        )
        rep = AuditReport(project_root="/tmp", client_root="/tmp", generated_at="now", metrics=AuditMetrics(), clusters=[c1, c2])
        cleared_rep = AuditReport(project_root="/tmp", client_root="/tmp", generated_at="now", metrics=AuditMetrics(), clusters=[])

        with tempfile.TemporaryDirectory() as tmp:
            healer = OfflineHealer(engine_repo_root=tmp, model_provider=MagicMock(), output_dir=tmp)
            mock_res = MagicMock()
            mock_res.success = True
            from case_builder.agent.healer import HealClusterResult
            r1 = HealClusterResult(cluster_id="C1_FIRST", success=True, steps_used=3, message="ok")
            with patch.object(healer, "_heal_single_cluster_internal", return_value=(r1, {"a.py": "x"}, cleared_rep)) as m_heal:
                sess = healer.heal_from_audit(rep, top_k=2)
                self.assertEqual(m_heal.call_count, 1)
                self.assertEqual(len(sess.results), 2)
                self.assertIn("顺带消解", sess.results[1].message)

            # 验证堆叠集群的 REPORT.md 给出增量合入警示
            sandbox = MagicMock()
            sandbox.generate_unified_diff.return_value = "--- a/x.py\n+++ b/x.py\n"
            sandbox.get_changed_files.return_value = ["x.py"]
            toolkit = MagicMock()
            toolkit.repro_test_name = "test_evolved_demo"
            bundle = healer._export_pr_bundle(
                c2, sandbox, toolkit,
                {"gate1": True, "gate2": True, "gate3": True, "target_diff": None, "golden_details": {}},
                "summary",
                stacked_on=["C1_FIRST"],
            )
            with open(bundle["report_path"], "r", encoding="utf-8") as rf:
                md_text = rf.read()
            self.assertIn("顺序叠加补丁提示", md_text)
            self.assertIn("*_session_combined.patch", md_text)

    def test_profiler_detects_external_prefix_above_50_percent_match_rate(self):
        from case_builder.audit.models import AuditMetrics, AuditReport
        from case_builder.profile.profiler import ProjectProfiler

        rep = AuditReport(
            project_root="/tmp",
            client_root="/tmp",
            generated_at="now",
            metrics=AuditMetrics(
                total_entries=40,
                registered_routes=100,
                matched_be_entries=25,
                unmatched_prefix_counts={"/common/*": 20, "/local/*": 12},
            ),
            clusters=[],
        )
        routes = [{"path": "/local/save"}, {"path": "/kb/list"}]
        prof = ProjectProfiler._heuristic_detect("/tmp", "/tmp", before_report=rep, registered_routes=routes)
        self.assertIn("/common/", prof.routing.ignore_unmatched_prefixes)
        self.assertNotIn("/local/", prof.routing.ignore_unmatched_prefixes)

    def test_workflow_spec_ingestion_merge_prompt_and_baseline_export(self):
        from case_builder.knowledge import SnapshotDictProvider, WorkflowSpec

        with tempfile.TemporaryDirectory() as tmp:
            ctx_path = os.path.join(tmp, "context.json")
            with open(ctx_path, "w", encoding="utf-8") as f:
                json.dump({
                    "workflows": [
                        {
                            "workflow_code": "KB_PUBLISH_FLOW",
                            "workflow_name": "知识库发布审批流",
                            "trigger_menus": ["/kb/publish", "kbPublish"],
                            "nodes": ["草稿提交", "部门复核", "发布生效"],
                            "transitions": ["仅复核通过后允许对外检索"],
                            "description": "发布前合规校验",
                        }
                    ]
                }, f, ensure_ascii=False)

            cat1 = SnapshotDictProvider(context_file=ctx_path).load(tmp)
            self.assertEqual(len(cat1.workflows), 1)
            self.assertEqual(cat1.workflows[0].workflow_code, "KB_PUBLISH_FLOW")

            cat2 = DictCatalog(workflows=[
                WorkflowSpec(
                    workflow_code="KB_PUBLISH_FLOW",
                    trigger_menus=["/kb/archive"],
                    nodes=["发布生效", "归档"],
                    transitions=["归档前校验无进行中任务"],
                )
            ])
            cat1.merge_from(cat2)
            self.assertEqual(len(cat1.workflows), 1)
            self.assertIn("/kb/archive", cat1.workflows[0].trigger_menus)
            self.assertEqual(cat1.workflows[0].nodes, ["草稿提交", "部门复核", "发布生效", "归档"])

            prompt_txt = cat1.format_workflows_for_prompt("/kb/publish", menu_code="kbPublish", menu_name="发布管理")
            self.assertIn("知识库发布审批流", prompt_txt)
            self.assertIn("草稿提交 -> 部门复核 -> 发布生效 -> 归档", prompt_txt)

            out_md = os.path.join(tmp, "GLOBAL_BASELINE.md")
            ok = MarkdownExporter.export_global_baseline(None, cat1, out_md)
            self.assertTrue(ok)
            with open(out_md, "r", encoding="utf-8") as mf:
                baseline_md = mf.read()
            self.assertIn("七、 流程与工作流先验契约", baseline_md)
            self.assertIn("KB_PUBLISH_FLOW", baseline_md)


if __name__ == "__main__":
    unittest.main()
