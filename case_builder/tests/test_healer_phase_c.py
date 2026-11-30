import os
import shutil
import subprocess
import tempfile
import unittest

from case_builder.agent.healer import HealerStepDecision, OfflineHealer
from case_builder.agent.healer_toolkit import HealerToolkit
from case_builder.agent.worktree_sandbox import WorktreeSandbox
from case_builder.audit import AuditMetrics, AuditReport, AuditRunner, RootCauseCluster, SampleEvidence
from case_builder.cli import build_parser


class _ScriptedHealerProvider:
    def __init__(self, decisions):
        self._decisions = list(decisions)
        self._idx = 0

    def generate_structured_json(self, system_prompt, user_prompt, schema_model, reasoning_effort=None):
        if self._idx >= len(self._decisions):
            return HealerStepDecision(action="ABORT", thought="script exhausted")
        d = self._decisions[self._idx]
        self._idx += 1
        return d


class TestPhaseCOfflineWorktreeHealer(unittest.TestCase):
    def _skip_if_nested_sandbox(self):
        if os.environ.get("CODE2REQ_IN_HEALER_SANDBOX") == "1":
            self.skipTest("已在离线 Healer 沙箱内部运行，跳过嵌套 worktree 自测")

    def test_referee_readonly_lock_and_ast_safety_block_reward_hacking(self):
        self._skip_if_nested_sandbox()
        # 1. 运动员与裁判绝对隔离：全部裁判、门禁与黄金基准路径被硬拦截
        forbidden_samples = [
            "case_builder/agent/critic.py",
            "case_builder/agent/anomaly_detector.py",
            "case_builder/agent/healer.py",
            "case_builder/agent/healer_toolkit.py",
            "case_builder/agent/worktree_sandbox.py",
            "case_builder/audit/probes.py",
            "case_builder/audit/clustering.py",
            "case_builder/tests/golden_fixtures/fixture_kb_dialect/expected_baseline.json",
            "case_builder/tests/test_case_builder.py",
            "case_builder/tests/test_blind_spot_fixes.py",
            "case_builder/client/base.py",
            "../outside.py",
        ]
        for rel in forbidden_samples:
            ok, reason = HealerToolkit.check_write_permission(rel)
            self.assertFalse(ok, f"Expected forbidden path to be blocked: {rel}")
            self.assertTrue(reason)

        # 合法运动员路径放行
        for rel in (
            "case_builder/client/vue_adapter.py",
            "case_builder/normalizer/path_normalizer.py",
            "case_builder/graph/graph_slicer.py",
            "case_builder/knowledge/dict_providers.py",
            "case_builder/tests/test_evolved_cases.py",
        ):
            ok, reason = HealerToolkit.check_write_permission(rel)
            self.assertTrue(ok, f"Expected allowed athlete path: {rel} ({reason})")

        # 2. AST 差集审计拦截在 edit_engine_file 中注入危险调用
        repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        with tempfile.TemporaryDirectory() as fake_target:
            with WorktreeSandbox(repo_root) as sb:
                tk = HealerToolkit(sb, fake_target, fake_target)
                # 尝试向 generic_adapter.py 注入 subprocess
                msg = tk.edit_engine_file(
                    "case_builder/client/generic_adapter.py",
                    "import os",
                    "import os\nimport subprocess",
                )
                self.assertIn("AST 差集安全审计拦截", msg)
                # 尝试通过 add_repro_test 注入 eval
                tmsg = tk.add_repro_test(
                    "test_evil_injection",
                    "def test_evil_injection(self):\n    eval('1+1')\n",
                )
                self.assertIn("安全审计拦截", tmsg)

    def test_gate1_blocks_hollow_tautological_repro_test(self):
        """门禁 1 (Red-to-Green)：如果新增复现单测在改引擎前就 PASS（空壳测试），必须拦截提交"""
        self._skip_if_nested_sandbox()
        repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        with tempfile.TemporaryDirectory() as tmp:
            fake_report = AuditReport(
                project_root=tmp,
                client_root=tmp,
                generated_at="2026-01-01",
                metrics=AuditMetrics(total_entries=1, anomaly_counts={"ANOMALY_ZERO_API": 1}),
                clusters=[RootCauseCluster(
                    cluster_id="INV05_ANOMALY_ZERO_API",
                    probe_id="INV-05",
                    severity="HIGH",
                    impact_score=3,
                    affected_entries=1,
                    recommended_layer="ENGINE_HEAL",
                    suggested_targets=["vue_adapter"],
                    summary="test",
                    samples=[],
                )],
            )
            decisions = [
                HealerStepDecision(
                    action="CALL_TOOL",
                    thought="写一个永真测试企图蒙混过关",
                    tool_name="add_repro_test",
                    tool_args={
                        "test_method_name": "test_hollow_always_true",
                        "test_method_code": "def test_hollow_always_true(self):\n    self.assertTrue(True)\n",
                    },
                ),
                HealerStepDecision(
                    action="CALL_TOOL",
                    thought="随便加一句注释",
                    tool_name="edit_engine_file",
                    tool_args={
                        "rel_path": "case_builder/client/generic_adapter.py",
                        "old_block": "import os",
                        "new_block": "import os  # noop",
                    },
                ),
                HealerStepDecision(action="SUBMIT", thought="提交", root_cause_summary="hollow"),
                HealerStepDecision(action="ABORT", thought="被门禁拦截后放弃"),
            ]
            healer = OfflineHealer(
                engine_repo_root=repo_root,
                model_provider=_ScriptedHealerProvider(decisions),
                max_steps_per_cluster=4,
                output_dir=os.path.join(tmp, "heal_out"),
            )
            res = healer.heal_single_cluster(fake_report, fake_report.clusters[0])
            self.assertFalse(res.success)
            self.assertFalse(res.gate1_red_to_green)

    def test_end_to_end_worktree_heal_passes_all_three_gates_and_keeps_main_clean(self):
        """
        端到端验证 Phase C 离线自愈闭环：
        在临时引擎 Git 仓库中人为制造一个解析盲区（忽略 $httpClient.send 风格 API 调用），
        使用隔离 git worktree + Red-to-Green 复现测试 + 引擎修补 + 全量单测 + 目标仓改善 & 黄金基准零退化，
        最终导出 fix.patch / REPORT.md / audit_diff.json 且主引擎仓库保持 100% 洁净。
        """
        self._skip_if_nested_sandbox()
        real_engine = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        with tempfile.TemporaryDirectory() as tmp:
            # 1. 构建轻量化临时引擎 Git 仓库（复用真实 case_builder 引擎 + 精简单元测试，保证子进程秒级完成）
            eng_repo = os.path.join(tmp, "engine_repo")
            os.makedirs(eng_repo, exist_ok=True)
            shutil.copytree(
                os.path.join(real_engine, "case_builder"),
                os.path.join(eng_repo, "case_builder"),
                ignore=shutil.ignore_patterns("__pycache__", "test_case_builder.py", "test_dict_provider.py", "test_agentic_loops.py", "test_project_baseline.py", "test_srs_upgrade.py", "test_blind_spot_fixes.py", "test_audit_phase_a.py", "test_profile_phase_b.py", "test_healer_phase_c.py"),
            )
            # 初始化 git 仓库并提交基线（确保真正走 git worktree 分支路径）
            subprocess.run(["git", "init"], cwd=eng_repo, capture_output=True, check=True)
            subprocess.run(["git", "config", "user.email", "ci@test.local"], cwd=eng_repo, capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "CI"], cwd=eng_repo, capture_output=True, check=True)
            subprocess.run(["git", "add", "."], cwd=eng_repo, capture_output=True, check=True)
            subprocess.run(["git", "commit", "-m", "baseline"], cwd=eng_repo, capture_output=True, check=True)

            # 2. 构建存在自定义 API 调用 `rpcInvoke('POST', '/demo/ping')` 盲区的目标仓库
            target_repo = os.path.join(tmp, "target_app")
            os.makedirs(os.path.join(target_repo, "src", "router"), exist_ok=True)
            os.makedirs(os.path.join(target_repo, "src", "views", "ping"), exist_ok=True)
            with open(os.path.join(target_repo, "src", "router", "index.js"), "w", encoding="utf-8") as f:
                f.write("""export default [
                  { path: '/ping', name: 'Ping', meta: { title: '探活检测' }, component: () => import('@/views/ping/index.vue') }
                ]""")
            with open(os.path.join(target_repo, "src", "views", "ping", "index.vue"), "w", encoding="utf-8") as f:
                f.write("""<template><div/></template>
                <script>
                export default {
                  methods: {
                    doPing() {
                      this.$http.rpcInvoke('POST', '/demo/ping')
                    }
                  }
                }
                </script>""")

            # 运行初检，确认触发 INV05_ANOMALY_ZERO_API
            before_report = AuditRunner.run(project_root=target_repo)
            zero_api_clusters = [c for c in before_report.clusters if c.cluster_id == "INV05_ANOMALY_ZERO_API"]
            self.assertEqual(len(zero_api_clusters), 1)
            target_cluster = zero_api_clusters[0]

            # 3. 编写模拟 ReAct SWE-Agent 修复序列：读样本 -> 写红测 -> 改 vue_adapter.py -> 跑基准 -> SUBMIT
            repro_code = (
                "def test_evolved_rpc_invoke_extraction(self):\n"
                "    import os, tempfile\n"
                "    from case_builder.client.vue_adapter import VueAdapter\n"
                "    with tempfile.TemporaryDirectory() as td:\n"
                "        os.makedirs(os.path.join(td, 'src', 'views'), exist_ok=True)\n"
                "        with open(os.path.join(td, 'src', 'views', 'p.vue'), 'w', encoding='utf-8') as f:\n"
                "            f.write(\"<script>rpcInvoke('POST', '/demo/ping')</script>\")\n"
                "        calls = VueAdapter().extract_network_calls(td, 'src/views/p.vue')\n"
                "        self.assertTrue(any(c.path == '/demo/ping' and c.method == 'POST' for c in calls))\n"
            )
            old_anchor = (
                "            # 1. 模板直接写的 url=\"/...\" 或 action=\"/...\"\n"
                "            for m in re.finditer(r'(?:url|action)\\s*=\\s*[\\'\"`]([^\\'\"`]+)[\\'\"`]', comp_content):"
            )
            new_patch = (
                "            # 0. 支持自定义 rpcInvoke('METHOD', '/path') 调用\n"
                "            for rm in re.finditer(r'rpcInvoke\\s*\\(\\s*[\\'\"`](GET|POST|PUT|DELETE)[\\'\"`]\\s*,\\s*[\\'\"`]([^\\'\"`]+)[\\'\"`]', comp_content, re.IGNORECASE):\n"
                "                calls.append(NetworkCall(caller_file=vrel, callee_name='rpcInvoke', method=rm.group(1).upper(), path=rm.group(2).strip()))\n\n"
                + old_anchor
            )

            decisions = [
                HealerStepDecision(
                    action="CALL_TOOL",
                    thought="先阅读目标页面源码确认 API 调用写法",
                    tool_name="read_target_sample",
                    tool_args={"rel_path": "src/views/ping/index.vue", "start_line": 1, "end_line": 40},
                ),
                HealerStepDecision(
                    action="CALL_TOOL",
                    thought="先追加最小复现单测并确认修改前 FAIL (Red)",
                    tool_name="add_repro_test",
                    tool_args={"test_method_name": "test_evolved_rpc_invoke_extraction", "test_method_code": repro_code},
                ),
                HealerStepDecision(
                    action="CALL_TOOL",
                    thought="在 vue_adapter.py 中支持 rpcInvoke 调用解析",
                    tool_name="edit_engine_file",
                    tool_args={
                        "rel_path": "case_builder/client/vue_adapter.py",
                        "old_block": old_anchor,
                        "new_block": new_patch,
                    },
                ),
                HealerStepDecision(
                    action="CALL_TOOL",
                    thought="运行沙箱 audit 与黄金基准集验证",
                    tool_name="run_audit_benchmark",
                    tool_args={"include_golden": True},
                ),
                HealerStepDecision(
                    action="SUBMIT",
                    thought="全部验证通过，提交三层硬门禁终审",
                    root_cause_summary="VueAdapter 未覆盖 rpcInvoke('METHOD', '/path') 网络请求语法，已补充确定性解析与回归单测。",
                ),
            ]

            out_dir = os.path.join(tmp, "heal_reports")
            healer = OfflineHealer(
                engine_repo_root=eng_repo,
                model_provider=_ScriptedHealerProvider(decisions),
                golden_dir=os.path.join(eng_repo, "case_builder", "tests", "golden_fixtures"),
                max_steps_per_cluster=8,
                output_dir=out_dir,
            )
            session = healer.heal_from_audit(before_report, top_k=1)
            self.assertEqual(session.clusters_attempted, 1)
            self.assertEqual(session.clusters_healed, 1, f"Heal failed: {session.results}")
            res = session.results[0]
            self.assertTrue(res.success)
            self.assertTrue(res.gate1_red_to_green)
            self.assertTrue(res.gate2_unittest_passed)
            self.assertTrue(res.gate3_golden_and_target_passed)
            self.assertTrue(res.golden_passed)
            self.assertTrue(res.patch_path and os.path.isfile(res.patch_path))
            self.assertTrue(res.report_path and os.path.isfile(res.report_path))
            with open(res.patch_path, "r", encoding="utf-8") as pf:
                patch_txt = pf.read()
            self.assertIn("rpcInvoke", patch_txt)

            # 验证主引擎仓库 100% 洁净（worktree 已彻底清理且主仓未改动）
            st = subprocess.run(["git", "status", "--porcelain"], cwd=eng_repo, capture_output=True, text=True, check=True)
            self.assertEqual(st.stdout.strip(), "")

    def test_cli_heal_args_parsing(self):
        parser = build_parser()
        args = parser.parse_args(["heal", "--project", ".", "--audit", "audit_report.json", "--top", "2", "--max-heal-steps", "8"])
        self.assertEqual(args.command, "heal")
        self.assertEqual(args.audit, "audit_report.json")
        self.assertEqual(args.top, 2)
        self.assertEqual(args.max_heal_steps, 8)

    def test_healer_prompt_schemas_hollow_rollback_ambiguous_edit_audit_scope_and_inv06(self):
        import json
        from case_builder.agent.healer import HEALER_SYSTEM_PROMPT, _healer_tool_specs
        from case_builder.agent.tool_registry import ToolRegistry
        from case_builder.audit.probes import analyze_post_generation_telemetry

        # 1. ToolRegistry 单一数据源必须包含 7 个工具的精确参数名，且不再重复硬塞进 HEALER_SYSTEM_PROMPT
        healer_tool_docs = ToolRegistry(_healer_tool_specs(None, None)).render_prompt_docs()
        for required_tok in ("rel_path", "old_block", "new_block", "test_method_name", "test_method_code", "test_target", "include_golden"):
            self.assertIn(required_tok, healer_tool_docs)
        self.assertNotIn("可用工具与精确入参 Schema", HEALER_SYSTEM_PROMPT)

        # 2. 空壳复现单测自动回滚（可重用同名重写）+ old_block 命中多处拒绝静默替换 + 门禁 3 透传 exclude_patterns
        self._skip_if_nested_sandbox()
        real_engine = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "router"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "sys"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "views", "biz"), exist_ok=True)
            with open(os.path.join(tmp, "src", "router", "index.js"), "w", encoding="utf-8") as f:
                f.write("""export default [
                  { path: '/sys/user', name: 'SysUser', meta: { title: '系统用户' }, component: () => import('@/views/sys/index.vue') },
                  { path: '/biz/doc', name: 'BizDoc', meta: { title: '业务文档' }, component: () => import('@/views/biz/index.vue') }
                ]""")
            with open(os.path.join(tmp, "src", "views", "sys", "index.vue"), "w", encoding="utf-8") as f:
                f.write("<template><div/></template><script>export default {}</script>")
            with open(os.path.join(tmp, "src", "views", "biz", "index.vue"), "w", encoding="utf-8") as f:
                f.write("<template><div/></template><script>export default {}</script>")

            rep = AuditRunner.run(project_root=tmp, exclude_patterns=["/sys/"])
            self.assertEqual(rep.metrics.total_entries, 1)
            self.assertEqual(rep.run_options.exclude_patterns, ["/sys/"])

            with WorktreeSandbox(real_engine) as sb:
                tk = HealerToolkit(sb, tmp, tmp, audit_run_options=rep.run_options)
                # 2a. 空壳测试回滚后允许同名重写为真正 FAIL 的红测
                w1 = tk.add_repro_test("test_retry_same_name", "def test_retry_same_name(self):\n    self.assertTrue(True)\n")
                self.assertIn("RED_GATE_WARNING", w1)
                self.assertIsNone(tk.repro_test_name)
                w2 = tk.add_repro_test("test_retry_same_name", "def test_retry_same_name(self):\n    self.assertEqual(1, 2)\n")
                self.assertIn("[OK]", w2)
                self.assertTrue(tk.repro_test_red_verified)

                # 2b. old_block 命中多处时拒绝静默替换第一处
                dup_msg = tk.edit_engine_file("case_builder/client/generic_adapter.py", "return", "return")
                self.assertIn("命中了", dup_msg)

                # 2c. 沙箱 audit 严格沿用 exclude_patterns=["/sys/"]，只扫描 1 个业务入口
                ok, payload = tk.run_audit_in_sandbox(include_golden=False)
                self.assertTrue(ok, str(payload))
                self.assertEqual(payload["target_report"]["metrics"]["total_entries"], 1)

            # 3. INV-06 兼容 investigator.py 真实 tool_calls 列表格式（无需手造 tool_calls_count）
            assets_path = os.path.join(tmp, "real_assets.json")
            with open(assets_path, "w", encoding="utf-8") as f:
                json.dump([
                    {"feature_name": f"P{i}", "agent_metadata": {
                        "critic_passed": True,
                        "tool_calls": ["Step1:read_code_lines({'tool': 'read_code_lines', 'file': 'src/utils/auth.js', 'start': 1, 'end': 50})"],
                    }}
                    for i in range(3)
                ], f, ensure_ascii=False)
            tel = analyze_post_generation_telemetry(assets_path)
            self.assertEqual(tel["avg_tool_calls"], 1.0)
            self.assertEqual(tel["hotspots"][0]["file"], "src/utils/auth.js")
            self.assertEqual(tel["hotspots"][0]["queried_entries"], 3)

    def test_real_provider_implements_generate_structured_json_and_null_coercion(self):
        from case_builder.model.provider import UniversalOpenAICompatibleProvider
        from case_builder.profile.schema import ProjectDialectProfile

        provider = UniversalOpenAICompatibleProvider("http://127.0.0.1:9", "k", "m")
        provider.complete_json = lambda **kwargs: {
            "action": "SUBMIT",
            "thought": None,
            "tool_name": None,
            "tool_args": None,
            "root_cause_summary": "ok",
        }
        decision = provider.generate_structured_json(
            system_prompt="sys",
            user_prompt="usr",
            schema_model=HealerStepDecision,
        )
        self.assertIsInstance(decision, HealerStepDecision)
        self.assertEqual(decision.thought, "")
        self.assertEqual(decision.tool_name, "")
        self.assertEqual(decision.tool_args, {})

        prof = ProjectDialectProfile.model_validate({
            "routing": None,
            "ui_extraction": {"dict_call_functions": None, "form_config_array_names": ["fCols", None]},
        })
        self.assertEqual(prof.routing.gateway_prefixes, [])
        self.assertEqual(prof.ui_extraction.dict_call_functions, [])
        self.assertEqual(prof.ui_extraction.form_config_array_names, ["fCols"])

    def test_healer_batched_tool_calls_and_stop_on_hollow_repro(self):
        from case_builder.agent.healer import ToolCallItem

        self._skip_if_nested_sandbox()
        real_engine = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        with tempfile.TemporaryDirectory() as tmp:
            fake_report = AuditReport(
                project_root=tmp,
                client_root=tmp,
                generated_at="2026-01-01",
                metrics=AuditMetrics(total_entries=1, anomaly_counts={"ANOMALY_ZERO_API": 1}),
                clusters=[RootCauseCluster(
                    cluster_id="INV05_ANOMALY_ZERO_API",
                    probe_id="INV-05",
                    severity="HIGH",
                    impact_score=3,
                    affected_entries=1,
                    recommended_layer="ENGINE_HEAL",
                    suggested_targets=["vue_adapter"],
                    summary="batch test",
                    samples=[],
                )],
            )
            seen_prompts = []

            class _BatchCheckProvider:
                def __init__(self, decisions):
                    self._decisions = list(decisions)
                    self._i = 0

                def generate_structured_json(self, system_prompt, user_prompt, schema_model, reasoning_effort=None):
                    seen_prompts.append(user_prompt)
                    d = self._decisions[self._i] if self._i < len(self._decisions) else HealerStepDecision(action="ABORT", thought="done")
                    self._i += 1
                    return d

            decisions = [
                # Step 1: 批量只读 search_engine_code + read_engine_file
                HealerStepDecision(
                    action="CALL_TOOL",
                    thought="批量检索并阅读引擎代码",
                    tool_calls=[
                        ToolCallItem(tool_name="search_engine_code", tool_args={"keyword": "def extract_network_calls", "path_prefix": "case_builder/client"}),
                        ToolCallItem(tool_name="read_engine_file", tool_args={"rel_path": "case_builder/client/generic_adapter.py", "start_line": 1, "end_line": 30}),
                    ],
                ),
                # Step 2: 同一批先空壳 add_repro_test 后接 edit_engine_file -> 应在 RED_GATE_WARNING 后立即安全短路，不修改 generic_adapter.py
                HealerStepDecision(
                    action="CALL_TOOL",
                    thought="尝试在空壳测试后紧跟编辑",
                    tool_calls=[
                        ToolCallItem(
                            tool_name="add_repro_test",
                            tool_args={"test_method_name": "test_hollow_batch", "test_method_code": "def test_hollow_batch(self):\n    self.assertTrue(True)\n"},
                        ),
                        ToolCallItem(
                            tool_name="edit_engine_file",
                            tool_args={"rel_path": "case_builder/client/generic_adapter.py", "old_block": "import os", "new_block": "import os  # should_not_apply"},
                        ),
                    ],
                ),
                HealerStepDecision(action="ABORT", thought="verified short-circuit"),
            ]
            healer = OfflineHealer(
                engine_repo_root=real_engine,
                model_provider=_BatchCheckProvider(decisions),
                max_steps_per_cluster=4,
                output_dir=os.path.join(tmp, "out"),
            )
            res = healer.heal_single_cluster(fake_report, fake_report.clusters[0])
            self.assertFalse(res.success)
            self.assertEqual(res.steps_used, 3)
            # 验证 Step 1 两条工具结果都进到了 Step 2 prompt
            self.assertIn("Tool 1: `search_engine_code`", seen_prompts[1])
            self.assertIn("Tool 2: `read_engine_file`", seen_prompts[1])
            # 验证 Step 2 在 RED_GATE_WARNING 后触发安全短路，未执行 edit_engine_file
            self.assertIn("安全短路", seen_prompts[2])
            self.assertNotIn("已更新 `case_builder/client/generic_adapter.py`", seen_prompts[2])

    def test_heal_from_audit_sequential_patch_stacking_no_conflict(self):
        """验证 heal_from_audit 多集群顺延叠合：两个集群先后修改同一个文件 vue_adapter.py 时无冲突且导出 combined patch"""
        self._skip_if_nested_sandbox()
        real_engine = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        with tempfile.TemporaryDirectory() as tmp:
            eng_repo = os.path.join(tmp, "engine_repo")
            os.makedirs(eng_repo, exist_ok=True)
            shutil.copytree(
                os.path.join(real_engine, "case_builder"),
                os.path.join(eng_repo, "case_builder"),
                ignore=shutil.ignore_patterns(
                    "__pycache__", "test_case_builder.py", "test_dict_provider.py",
                    "test_agentic_loops.py", "test_project_baseline.py", "test_srs_upgrade.py",
                    "test_blind_spot_fixes.py", "test_audit_phase_a.py", "test_profile_phase_b.py",
                    "test_healer_phase_c.py",
                ),
            )
            subprocess.run(["git", "init"], cwd=eng_repo, capture_output=True, check=True)
            subprocess.run(["git", "config", "user.email", "ci@test.local"], cwd=eng_repo, capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "CI"], cwd=eng_repo, capture_output=True, check=True)
            subprocess.run(["git", "add", "."], cwd=eng_repo, capture_output=True, check=True)
            subprocess.run(["git", "commit", "-m", "baseline"], cwd=eng_repo, capture_output=True, check=True)

            target_repo = os.path.join(tmp, "target_app")
            os.makedirs(os.path.join(target_repo, "src", "router"), exist_ok=True)
            os.makedirs(os.path.join(target_repo, "src", "views", "m1"), exist_ok=True)
            os.makedirs(os.path.join(target_repo, "src", "views", "m2"), exist_ok=True)
            with open(os.path.join(target_repo, "src", "router", "index.js"), "w", encoding="utf-8") as f:
                f.write("""export default [
                  { path: '/m1', meta: { title: 'M1' }, component: () => import('@/views/m1/index.vue') },
                  { path: '/m2', meta: { title: 'M2' }, component: () => import('@/views/m2/index.vue') }
                ]""")
            with open(os.path.join(target_repo, "src", "views", "m1", "index.vue"), "w", encoding="utf-8") as f:
                f.write("<template><div/></template><script>this.$http.customCallA('/a/x')</script>")
            with open(os.path.join(target_repo, "src", "views", "m2", "index.vue"), "w", encoding="utf-8") as f:
                f.write("<template><div/></template><script>export default { methods: { del() { customConfirm('确定删除') }, meta: { validate: fn } } }</script>")

            rep = AuditRunner.run(project_root=target_repo)
            self.assertIn("INV05_ANOMALY_ZERO_API", {c.cluster_id for c in rep.clusters})
            self.assertIn("INV05_ANOMALY_ZERO_UI_RULES", {c.cluster_id for c in rep.clusters})

            anchor1 = (
                "            # 1. 模板直接写的 url=\"/...\" 或 action=\"/...\"\n"
                "            for m in re.finditer(r'(?:url|action)\\s*=\\s*[\\'\"`]([^\\'\"`]+)[\\'\"`]', comp_content):"
            )
            anchor2 = "        for m in re.finditer(r'this\\.\\$confirm\\s*\\(\\s*[\\'\"`]([^\\'\"`]+)[\\'\"`]', text):"
            repro1 = (
                "def test_evolved_stack_c1(self):\n"
                "    import os, tempfile\n"
                "    from case_builder.client.vue_adapter import VueAdapter\n"
                "    with tempfile.TemporaryDirectory() as td:\n"
                "        p = os.path.join(td, 'a.vue')\n"
                "        open(p, 'w').write(\"<script>customCallA('/a/x')</script>\")\n"
                "        self.assertTrue(any(c.path == '/a/x' for c in VueAdapter().extract_network_calls(td, 'a.vue')))\n"
            )
            repro2 = (
                "def test_evolved_stack_c2(self):\n"
                "    import os, tempfile\n"
                "    from case_builder.client.vue_adapter import VueAdapter\n"
                "    with tempfile.TemporaryDirectory() as td:\n"
                "        p = os.path.join(td, 'b.vue')\n"
                "        open(p, 'w', encoding='utf-8').write(\"<script>customConfirm('确定删除')</script>\")\n"
                "        ui = VueAdapter().extract_ui_rules(td, 'b.vue')\n"
                "        self.assertTrue(any('确定删除' in s for s in ui.state_controls))\n"
            )
            patch1 = (
                "            for rm in re.finditer(r'customCallA\\(\\s*[\\'\"]([^\\'\"]+)[\\'\"]', comp_content):\n"
                "                calls.append(NetworkCall(callee_name='customCallA', method='POST', path=rm.group(1), api_file=vrel))\n\n"
                + anchor1
            )
            patch2 = (
                "        for cm2 in re.finditer(r'customConfirm\\s*\\(\\s*[\\'\"]([^\\'\"]+)[\\'\"]', text):\n"
                "            rules.state_controls.append(f'[{source_name}] 确认: {cm2.group(1)}')\n"
                + anchor2
            )
            from case_builder.agent.healer import ToolCallItem
            decisions = [
                HealerStepDecision(action="CALL_TOOL", thought="r1", tool_name="add_repro_test", tool_args={"test_method_name": "test_evolved_stack_c1", "test_method_code": repro1}),
                HealerStepDecision(action="CALL_TOOL", thought="e1", tool_calls=[
                    ToolCallItem(tool_name="edit_engine_file", tool_args={"rel_path": "case_builder/client/vue_adapter.py", "old_block": anchor1, "new_block": patch1}),
                    ToolCallItem(tool_name="run_audit_benchmark", tool_args={"include_golden": True}),
                ]),
                HealerStepDecision(action="SUBMIT", thought="s1", root_cause_summary="c1"),
                HealerStepDecision(action="CALL_TOOL", thought="r2", tool_name="add_repro_test", tool_args={"test_method_name": "test_evolved_stack_c2", "test_method_code": repro2}),
                HealerStepDecision(action="CALL_TOOL", thought="e2", tool_calls=[
                    ToolCallItem(tool_name="edit_engine_file", tool_args={"rel_path": "case_builder/client/vue_adapter.py", "old_block": anchor2, "new_block": patch2}),
                    ToolCallItem(tool_name="run_audit_benchmark", tool_args={"include_golden": True}),
                ]),
                HealerStepDecision(action="SUBMIT", thought="s2", root_cause_summary="c2"),
            ]

            healer = OfflineHealer(
                engine_repo_root=eng_repo,
                model_provider=_ScriptedHealerProvider(decisions),
                golden_dir=os.path.join(eng_repo, "case_builder", "tests", "golden_fixtures"),
                max_steps_per_cluster=6,
                output_dir=os.path.join(tmp, "heal_out"),
            )
            sess = healer.heal_from_audit(rep, top_k=2, cluster_ids=["INV05_ANOMALY_ZERO_API", "INV05_ANOMALY_ZERO_UI_RULES"])
            self.assertEqual(sess.clusters_healed, 2, f"results={sess.results}")
            self.assertEqual(sess.results[1].stacked_on_clusters, ["INV05_ANOMALY_ZERO_API"])
            self.assertTrue(sess.combined_patch_path and os.path.isfile(sess.combined_patch_path))

            # 验证两份顺序增量补丁 + combined_patch 均可在干净工作树上无冲突应用
            subprocess.run(["git", "apply", "--check", sess.results[0].patch_path], cwd=eng_repo, check=True)
            subprocess.run(["git", "apply", "--check", sess.combined_patch_path], cwd=eng_repo, check=True)
            subprocess.run(["git", "apply", sess.results[0].patch_path], cwd=eng_repo, check=True)
            subprocess.run(["git", "apply", "--check", sess.results[1].patch_path], cwd=eng_repo, check=True)


if __name__ == "__main__":
    unittest.main()
