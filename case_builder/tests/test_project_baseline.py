import os
import tempfile
import unittest
from typing import Any, Dict, List, Optional

from case_builder.tests.model_fixtures import ScriptedProvider
from case_builder.client.vue_adapter import VueAdapter
from case_builder.knowledge import BaselineDistiller
from case_builder.orchestrator import PipelineOrchestrator


class _CountingMockProvider(ScriptedProvider):
    """记录调用次数与 Prompt 内容的模拟模型提供商"""

    def __init__(self, responses: List[Dict[str, Any]]):
        self.responses = list(responses)
        self.calls: List[Dict[str, str]] = []

    def reply(self, system_prompt: str, user_prompt: str, temperature: float = 0.2, max_tokens: int = 16384, reasoning_effort: Optional[str] = None) -> Dict[str, Any]:
        self.calls.append({"system": system_prompt, "user": user_prompt})
        if not self.responses:
            raise RuntimeError("No more mock responses")
        return self.responses.pop(0)



def _create_sample_vue_project(root: str):
    os.makedirs(os.path.join(root, "src", "plugin"), exist_ok=True)
    os.makedirs(os.path.join(root, "src", "store", "modules"), exist_ok=True)
    os.makedirs(os.path.join(root, "src", "utils"), exist_ok=True)
    os.makedirs(os.path.join(root, "src", "config"), exist_ok=True)
    os.makedirs(os.path.join(root, "src", "components", "common", "DataGrid"), exist_ok=True)
    os.makedirs(os.path.join(root, "src", "router"), exist_ok=True)
    os.makedirs(os.path.join(root, "src", "views", "login"), exist_ok=True)

    with open(os.path.join(root, "package.json"), "w", encoding="utf-8") as f:
        f.write("{}")
    with open(os.path.join(root, "src", "plugin", "permission.js"), "w", encoding="utf-8") as f:
        f.write("""
        router.beforeEach(async (to, from, next) => {
          if (!getToken()) return next('/login')
          if (mustChangePwd()) return next('/updatePwd')
          next()
        })
        """)
    with open(os.path.join(root, "src", "store", "modules", "user.js"), "w", encoding="utf-8") as f:
        f.write("""
        const actions = {
          async Login({ commit }, userInfo) { return apiLogin(userInfo) },
          async getUserInfo({ commit }) { return apiUserInfo() }
        }
        export default { actions }
        """)
    with open(os.path.join(root, "src", "utils", "request.js"), "w", encoding="utf-8") as f:
        f.write("axios.interceptors.response.use(res => res, err => { if (err.status === 401) logout() })")
    with open(os.path.join(root, "src", "config", "index.js"), "w", encoding="utf-8") as f:
        f.write("export const defaultPageSize = 15;")
    with open(os.path.join(root, "src", "components", "common", "DataGrid", "README.md"), "w", encoding="utf-8") as f:
        f.write("# DataGrid\n默认每页展示 15 行，支持分页与重置筛选。")
    with open(os.path.join(root, "src", "router", "index.js"), "w", encoding="utf-8") as f:
        f.write("""
        const routes = [
          { path: '/login', meta: { title: '系统登录' }, component: () => import('@/views/login/index.vue') }
        ]
        export default routes
        """)
    with open(os.path.join(root, "src", "views", "login", "index.vue"), "w", encoding="utf-8") as f:
        f.write("""
        <template><el-button @click="submit">登录</el-button></template>
        <script>
        export default {
          methods: {
            async submit() { await this.$store.dispatch('user/Login', this.form) }
          }
        }
        </script>
        """)


class TestProjectBaselinePhase2(unittest.TestCase):
    def test_baseline_rejects_a_guard_citing_an_unseen_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            _create_sample_vue_project(tmp)
            provider = _CountingMockProvider([{
                "global_auth_and_guards": [{"name": "额外审批", "trigger_scope": "全部路由",
                                            "behavior": "必须先审批", "source_anchor": "never-shown.js"}],
            }])
            result = BaselineDistiller.build_or_load(tmp, tmp, VueAdapter(), provider, use_llm=True)
            self.assertEqual(len(provider.calls), 1)
            self.assertNotIn("额外审批", [guard.name for guard in result.global_auth_and_guards])
            self.assertFalse(os.path.isfile(os.path.join(tmp, ".casebuilder", "facts.json")))

    def test_vue_adapter_baseline_discovery_and_distiller_fingerprint_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            _create_sample_vue_project(tmp)
            adapter = VueAdapter()
            bundle = adapter.discover_baseline_sources(tmp)

            self.assertIn("src/plugin/permission.js", bundle.guard_and_router_files)
            self.assertIn("src/store/modules/user.js", bundle.store_files)
            self.assertIn("src/utils/request.js", bundle.http_interceptor_files)
            self.assertIn("src/config/index.js", bundle.global_config_files)
            self.assertIn("src/components/common/DataGrid/README.md", bundle.shared_component_files)
            self.assertEqual(bundle.state_action_index.get("user/Login"), "src/store/modules/user.js")
            self.assertEqual(bundle.state_action_index.get("user/getUserInfo"), "src/store/modules/user.js")

            distill_resp = {
                "global_auth_and_guards": [
                    {
                        "name": "路由鉴权守卫",
                        "trigger_scope": "全局受保护路由",
                        "behavior": "未携带 Token 强制跳转登录页；需改密用户强制跳转 /updatePwd",
                        "source_anchor": "src/plugin/permission.js"
                    }
                ],
                "shared_widget_defaults": [
                    {
                        "widget_role": "数据表格",
                        "default_behaviors": ["默认每页展示 15 行", "支持分页与重置筛选"],
                        "source_anchor": "src/components/common/DataGrid/README.md"
                    }
                ],
                "global_http_contracts": ["HTTP 401 响应自动触发登出"],
                "summary_for_prompt": "受保护路由需校验登录态与首次改密状态；公共列表默认每页 15 行；接口返回 401 自动登出。"
            }

            # 1. 首次构建：发起 1 次 LLM 浓缩并落盘 .casebuilder/facts.json
            mock1 = _CountingMockProvider([distill_resp])
            b1 = BaselineDistiller.build_or_load(tmp, tmp, adapter, mock1, use_llm=True)
            self.assertEqual(len(mock1.calls), 1)
            self.assertEqual(len(b1.global_auth_and_guards), 1)
            self.assertTrue(os.path.isfile(os.path.join(tmp, ".casebuilder", "facts.json")))

            # 2. 二次运行（文件未变更）：命中指纹缓存，0 次 LLM 调用
            mock2 = _CountingMockProvider([])
            b2 = BaselineDistiller.build_or_load(tmp, tmp, adapter, mock2, use_llm=True)
            self.assertEqual(len(mock2.calls), 0)
            self.assertEqual(b2.fingerprint, b1.fingerprint)
            self.assertEqual(b2.summary_for_prompt, b1.summary_for_prompt)

            # 3. 修改基线源文件后：指纹变化，触发重新浓缩
            with open(os.path.join(tmp, "src", "config", "index.js"), "w", encoding="utf-8") as f:
                f.write("export const defaultPageSize = 20;")
            mock3 = _CountingMockProvider([distill_resp])
            b3 = BaselineDistiller.build_or_load(tmp, tmp, adapter, mock3, use_llm=True)
            self.assertEqual(len(mock3.calls), 1)
            self.assertNotEqual(b3.fingerprint, b1.fingerprint)

    def test_scan_is_lazy_and_pipeline_injects_baseline_and_exports_doc(self):
        with tempfile.TemporaryDirectory() as tmp:
            _create_sample_vue_project(tmp)

            # 1. scan_entries() 绝不能触发 LLM 基线浓缩
            scan_provider = _CountingMockProvider([])
            orch_scan = PipelineOrchestrator(
                project_root=tmp,
                model_provider=scan_provider,
                auto_index=False,
                mode="srs",
                semantic_critic="off",
            )
            entries = orch_scan.scan_entries()
            self.assertEqual(len(entries), 1)
            self.assertEqual(len(scan_provider.calls), 0)
            self.assertIsNone(orch_scan.project_baseline)

            # 2. run_pipeline() 触发 1 次 Phase 0 浓缩 + 1 次单页 SRS 推理，并产出 GLOBAL_BASELINE.md
            distill_resp = {
                "global_auth_and_guards": [
                    {
                        "name": "路由鉴权守卫",
                        "trigger_scope": "全局受保护路由",
                        "behavior": "未登录跳转 /login",
                        "source_anchor": "src/plugin/permission.js"
                    }
                ],
                "shared_widget_defaults": [
                    {
                        "widget_role": "数据表格",
                        "default_behaviors": ["默认每页展示 15 行"],
                        "source_anchor": "src/components/common/DataGrid/README.md"
                    }
                ],
                "global_http_contracts": ["401 自动登出"],
                "summary_for_prompt": "受保护页面校验登录态；公共列表默认每页15行。"
            }
            srs_resp = {
                "status": "READY",
                "feature_name": "系统登录",
                "menu_path": "/login",
                "api_endpoint": "无显式网络调用",
                "summary": "提供系统身份认证登录入口。",
                "sub_use_cases": [
                    {
                        "use_case_name": "用户账号登录",
                        "scene_type": "FORM",
                        "form_fields": [
                            {"label": "账号", "widget_type": "文本输入框", "business_rule": "必填"}
                        ]
                    }
                ],
                "business_rules": [
                    {
                        "rule_id": "BR_001",
                        "rule_type": "PERMISSION",
                        "tier": "CLIENT_UI",
                        "code_anchor": "permission.js:2",
                        "description": "未登录访问受保护路由自动跳转登录页"
                    }
                ]
            }

            out_dir = os.path.join(tmp, "out")
            run_provider = _CountingMockProvider([distill_resp, srs_resp])
            orch = PipelineOrchestrator(
                project_root=tmp,
                model_provider=run_provider,
                output_dir=out_dir,
                auto_index=False,
                mode="srs",
                semantic_critic="off",
            )
            assets = orch.run_pipeline(workers=1)

            self.assertEqual(len(run_provider.calls), 2)
            # 单页 Prompt 中应包含精简基线摘要和命中的 user/Login 状态动作定位提示
            page_prompt = run_provider.calls[1]["user"]
            self.assertIn("工程全局基线提示", page_prompt)
            self.assertIn("默认每页15行", page_prompt)
            self.assertIn("user/Login", page_prompt)
            self.assertIn("src/store/modules/user.js", page_prompt)

            # Critic 应允许引用基线文件 permission.js:2 且不报幻觉错
            self.assertTrue(assets[0].agent_metadata.get("critic_passed"))
            self.assertTrue(assets[0].agent_metadata.get("baseline_used"))

            # GLOBAL_BASELINE.md 与 README.md 链接均应生成
            gb_path = os.path.join(out_dir, "GLOBAL_BASELINE.md")
            self.assertTrue(os.path.isfile(gb_path))
            with open(gb_path, "r", encoding="utf-8") as f:
                gb_md = f.read()
            self.assertIn("路由鉴权守卫", gb_md)
            self.assertIn("默认每页展示 15 行", gb_md)
            self.assertIn("`user/Login`", gb_md)

            with open(os.path.join(out_dir, "README.md"), "r", encoding="utf-8") as f:
                readme_md = f.read()
            self.assertIn("GLOBAL_BASELINE.md", readme_md)


if __name__ == "__main__":
    unittest.main()
