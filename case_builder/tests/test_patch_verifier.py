import json
import os
import shutil
import subprocess
import tempfile
import unittest

from case_builder.agent.patch_verifier import PatchVerifier, render_audit_repair_brief
from case_builder.audit import AuditRunner
from case_builder.cli import build_parser, main as cli_main


class TestPatchVerifierAndDecoupledReferee(unittest.TestCase):
    def _skip_if_nested_sandbox(self):
        if os.environ.get("CODE2REQ_IN_HEALER_SANDBOX") == "1":
            self.skipTest("已在沙箱内部运行，跳过嵌套 worktree 自测")

    def _init_mini_engine_git_repo(self, eng_repo: str) -> None:
        real_engine = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        shutil.copytree(
            os.path.join(real_engine, "case_builder"),
            os.path.join(eng_repo, "case_builder"),
            ignore=shutil.ignore_patterns(
                "__pycache__",
                "test_case_builder.py",
                "test_dict_provider.py",
                "test_agentic_loops.py",
                "test_project_baseline.py",
                "test_srs_upgrade.py",
                "test_blind_spot_fixes.py",
                "test_audit_phase_a.py",
                "test_profile_phase_b.py",
                "test_phase1_phase2_evolution.py",
                "test_verified_memory.py",
                "test_unified_agent_loop.py",
                "test_toolkit_fts_and_ignore.py",
                "test_p0_hardening.py",
                "test_p2_critic_and_schema.py",
                "test_patch_verifier.py",
            ),
        )
        subprocess.run(["git", "init"], cwd=eng_repo, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "ci@test.local"], cwd=eng_repo, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "CI"], cwd=eng_repo, capture_output=True, check=True)
        subprocess.run(["git", "add", "."], cwd=eng_repo, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "baseline"], cwd=eng_repo, capture_output=True, check=True)

    def _build_rpc_target_repo(self, target_repo: str) -> None:
        os.makedirs(os.path.join(target_repo, "src", "router"), exist_ok=True)
        os.makedirs(os.path.join(target_repo, "src", "views", "ping"), exist_ok=True)
        with open(os.path.join(target_repo, "src", "router", "index.js"), "w", encoding="utf-8") as f:
            f.write(
                "export default [\n"
                "  { path: '/ping', name: 'Ping', meta: { title: '探活检测' }, component: () => import('@/views/ping/index.vue') }\n"
                "]\n"
            )
        with open(os.path.join(target_repo, "src", "views", "ping", "index.vue"), "w", encoding="utf-8") as f:
            f.write(
                "<template><div/></template>\n"
                "<script>\n"
                "export default {\n"
                "  methods: {\n"
                "    doPing() {\n"
                "      this.$http.rpcInvoke('POST', '/demo/ping')\n"
                "    }\n"
                "  }\n"
                "}\n"
                "</script>\n"
            )

    def test_cli_verify_patch_and_emit_brief_args_and_output(self):
        parser = build_parser()
        v_args = parser.parse_args([
            "verify-patch",
            "--audit", "audit_report.json",
            "--cluster", "INV05_ANOMALY_ZERO_API",
            "--patch", "fix.patch",
            "--base-ref", "HEAD",
            "--export-bundle",
            "--json",
        ])
        self.assertEqual(v_args.command, "verify-patch")
        self.assertEqual(v_args.audit, "audit_report.json")
        self.assertEqual(v_args.cluster, "INV05_ANOMALY_ZERO_API")
        self.assertEqual(v_args.patch, "fix.patch")
        self.assertTrue(v_args.export_bundle)
        self.assertTrue(v_args.json)

        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "app")
            os.makedirs(os.path.join(target, "src", "router"), exist_ok=True)
            os.makedirs(os.path.join(target, "src", "views", "brief"), exist_ok=True)
            with open(os.path.join(target, "src", "router", "index.js"), "w", encoding="utf-8") as f:
                f.write(
                    "export default [\n"
                    "  { path: '/brief', name: 'Brief', meta: { title: '简报页' }, component: () => import('@/views/brief/index.vue') }\n"
                    "]\n"
                )
            with open(os.path.join(target, "src", "views", "brief", "index.vue"), "w", encoding="utf-8") as f:
                f.write(
                    "<template><div/></template>\n"
                    "<script>\n"
                    "export default { methods: { run() { this.$store.dispatch('biz/secretAction') } } }\n"
                    "</script>\n"
                )
            audit_json = os.path.join(tmp, "audit_report.json")
            brief_md = os.path.join(tmp, "repair_brief.md")
            cli_main([
                "audit",
                "--project", target,
                "--output", audit_json,
                "--emit-brief", brief_md,
                "--brief-top", "2",
            ])
            self.assertTrue(os.path.isfile(audit_json))
            self.assertTrue(os.path.isfile(brief_md))
            with open(brief_md, "r", encoding="utf-8") as f:
                brief = f.read()
            self.assertIn("INV05_ANOMALY_ZERO_API", brief)
            self.assertIn("verify-patch --audit", brief)
            self.assertIn("src/views/brief/index.vue", brief)

            rep = AuditRunner.load_report(audit_json)
            direct_brief = render_audit_repair_brief(rep, audit_json_path=audit_json, top_k=1)
            self.assertIn("patch_verifier.py", direct_brief)

    def test_gate0_blocks_referee_tampering_ast_injection_and_test_deletion(self):
        self._skip_if_nested_sandbox()
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "target")
            self._build_rpc_target_repo(target)
            before_report = AuditRunner.run(project_root=target)

            eng_repo = os.path.join(tmp, "eng")
            self._init_mini_engine_git_repo(eng_repo)

            # 1. 修改只读裁判文件 critic.py -> Gate 0 拦截
            res_ref = PatchVerifier.verify_changes_map(
                engine_repo_root=eng_repo,
                before_report=before_report,
                orig_map={"case_builder/agent/critic.py": "# a", "case_builder/tests/test_evolved_cases.py": ""},
                new_map={"case_builder/agent/critic.py": "# tampered", "case_builder/tests/test_evolved_cases.py": "def test_x(self):\n    pass\n"},
            )
            self.assertFalse(res_ref.passed)
            self.assertFalse(res_ref.gate0_compliance_passed)
            self.assertIn("运动员与裁判隔离", res_ref.summary)

            # 2. 在合法文件注入 subprocess -> Gate 0 AST 差集拦截
            res_ast = PatchVerifier.verify_changes_map(
                engine_repo_root=eng_repo,
                before_report=before_report,
                orig_map={"case_builder/client/generic_adapter.py": "import os\n"},
                new_map={"case_builder/client/generic_adapter.py": "import os\nimport subprocess\n"},
            )
            self.assertFalse(res_ast.passed)
            self.assertFalse(res_ast.gate0_compliance_passed)
            self.assertIn("AST 安全审计拦截", " ".join(res_ast.errors))

            # 3. 删除既有 test_evolved_* 方法 -> Gate 0 拦截
            res_del = PatchVerifier.verify_changes_map(
                engine_repo_root=eng_repo,
                before_report=before_report,
                orig_map={
                    "case_builder/client/generic_adapter.py": "x = 1\n",
                    "case_builder/tests/test_evolved_cases.py": (
                        "import unittest\nclass TestEvolvedCases(unittest.TestCase):\n"
                        "    def test_existing_case(self):\n        self.assertTrue(True)\n"
                    ),
                },
                new_map={
                    "case_builder/client/generic_adapter.py": "x = 2\n",
                    "case_builder/tests/test_evolved_cases.py": (
                        "import unittest\nclass TestEvolvedCases(unittest.TestCase):\n"
                        "    def test_new_case(self):\n        self.assertTrue(True)\n"
                    ),
                },
            )
            self.assertFalse(res_del.passed)
            self.assertIn("禁止删除既有回归测试", " ".join(res_del.errors))

    def test_gate1_red_inversion_catches_hollow_test_even_when_engine_modified(self):
        """
        即使外部 Agent 已经改完引擎代码并提交了一个永真测试企图蒙混过关，
        PatchVerifier 在干净 HEAD 上单独反演测试补丁会立刻戳穿并拦截。
        """
        self._skip_if_nested_sandbox()
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "target")
            self._build_rpc_target_repo(target)
            before_report = AuditRunner.run(project_root=target)

            eng_repo = os.path.join(tmp, "eng")
            self._init_mini_engine_git_repo(eng_repo)

            # 在工作区同时修改 generic_adapter.py 与追加永真测试 test_evolved_hollow_always_pass
            ga_path = os.path.join(eng_repo, "case_builder", "client", "generic_adapter.py")
            with open(ga_path, "r", encoding="utf-8") as f:
                ga_src = f.read()
            with open(ga_path, "w", encoding="utf-8") as f:
                f.write(ga_src + "\n# external agent edit\n")

            ev_path = os.path.join(eng_repo, "case_builder", "tests", "test_evolved_cases.py")
            with open(ev_path, "r", encoding="utf-8") as f:
                ev_src = f.read()
            hollow_method = "\n    def test_evolved_hollow_always_pass(self):\n        self.assertEqual(1 + 1, 2)\n"
            if 'if __name__ == "__main__":' in ev_src:
                head, tail = ev_src.split('if __name__ == "__main__":', 1)
                ev_new = head.rstrip() + "\n" + hollow_method + '\n\nif __name__ == "__main__":' + tail
            else:
                ev_new = ev_src.rstrip() + "\n" + hollow_method + "\n"
            with open(ev_path, "w", encoding="utf-8") as f:
                f.write(ev_new)

            vres = PatchVerifier.verify_external_changes(
                engine_repo_root=eng_repo,
                before_report=before_report,
                cluster_id="INV05_ANOMALY_ZERO_API",
            )
            self.assertFalse(vres.passed)
            self.assertTrue(vres.gate0_compliance_passed)
            self.assertFalse(vres.gate1_red_to_green)
            self.assertIn("Red 反演未通过", " ".join(vres.errors))

    def test_end_to_end_verify_workspace_and_patch_file_pass_all_gates(self):
        """端到端验证外部修改工作区 + .patch 导出审阅包均可通过 Gate 0/1/2/3"""
        self._skip_if_nested_sandbox()
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "target")
            self._build_rpc_target_repo(target)
            before_report = AuditRunner.run(project_root=target)

            eng_repo = os.path.join(tmp, "eng")
            self._init_mini_engine_git_repo(eng_repo)

            # 模拟外部编码智能体（如 Claude Code / Codex）直接在工作区修改 vue_adapter.py 与 test_evolved_cases.py
            va_path = os.path.join(eng_repo, "case_builder", "client", "vue_adapter.py")
            with open(va_path, "r", encoding="utf-8") as f:
                va_src = f.read()
            old_anchor = (
                "            # 1. 模板直接写的 url=\"/...\" 或 action=\"/...\"\n"
                "            for m in re.finditer(r'(?:url|action)\\s*=\\s*[\\'\"`]([^\\'\"`]+)[\\'\"`]', comp_content):"
            )
            self.assertIn(old_anchor, va_src)
            new_patch = (
                "            # 0. 支持自定义 rpcInvoke('METHOD', '/path') 调用\n"
                "            for rm in re.finditer(r'rpcInvoke\\s*\\(\\s*[\\'\"`](GET|POST|PUT|DELETE)[\\'\"`]\\s*,\\s*[\\'\"`]([^\\'\"`]+)[\\'\"`]', comp_content, re.IGNORECASE):\n"
                "                calls.append(NetworkCall(caller_file=vrel, callee_name='rpcInvoke', method=rm.group(1).upper(), path=rm.group(2).strip()))\n\n"
                + old_anchor
            )
            with open(va_path, "w", encoding="utf-8") as f:
                f.write(va_src.replace(old_anchor, new_patch, 1))

            ev_path = os.path.join(eng_repo, "case_builder", "tests", "test_evolved_cases.py")
            with open(ev_path, "r", encoding="utf-8") as f:
                ev_src = f.read()
            repro_method = (
                "\n    def test_evolved_verify_patch_rpc_invoke(self):\n"
                "        import os, tempfile\n"
                "        from case_builder.client.vue_adapter import VueAdapter\n"
                "        with tempfile.TemporaryDirectory() as td:\n"
                "            os.makedirs(os.path.join(td, 'src', 'views'), exist_ok=True)\n"
                "            with open(os.path.join(td, 'src', 'views', 'p.vue'), 'w', encoding='utf-8') as f:\n"
                "                f.write(\"<script>rpcInvoke('POST', '/demo/ping')</script>\")\n"
                "            calls = VueAdapter().extract_network_calls(td, 'src/views/p.vue')\n"
                "            self.assertTrue(any(c.path == '/demo/ping' and c.method == 'POST' for c in calls))\n"
            )
            if 'if __name__ == "__main__":' in ev_src:
                head, tail = ev_src.split('if __name__ == "__main__":', 1)
                ev_new = head.rstrip() + "\n" + repro_method + '\n\nif __name__ == "__main__":' + tail
            else:
                ev_new = ev_src.rstrip() + "\n" + repro_method + "\n"
            with open(ev_path, "w", encoding="utf-8") as f:
                f.write(ev_new)

            # 1. 直接验收工作区改动并导出审阅包
            out_dir = os.path.join(tmp, "verify_out")
            vres_ws = PatchVerifier.verify_external_changes(
                engine_repo_root=eng_repo,
                before_report=before_report,
                cluster_id="INV05_ANOMALY_ZERO_API",
                golden_dir=os.path.join(eng_repo, "case_builder", "tests", "golden_fixtures"),
                export_bundle=True,
                output_dir=out_dir,
                root_cause_summary="外部智能体补充 rpcInvoke 解析并通过独立裁判验收。",
            )
            self.assertTrue(vres_ws.passed, f"Verify workspace failed: {vres_ws.errors}")
            self.assertTrue(vres_ws.gate0_compliance_passed)
            self.assertTrue(vres_ws.gate1_red_to_green)
            self.assertTrue(vres_ws.gate2_unittest_passed)
            self.assertTrue(vres_ws.gate3_golden_and_target_passed)
            self.assertEqual(vres_ws.repro_tests, ["test_evolved_verify_patch_rpc_invoke"])
            self.assertTrue(vres_ws.patch_path and os.path.isfile(vres_ws.patch_path))
            self.assertTrue(vres_ws.report_path and os.path.isfile(vres_ws.report_path))

            # 2. 将工作区复原为干净 HEAD，改为验证 --patch 离线补丁模式
            patch_copy = os.path.join(tmp, "external_fix.patch")
            shutil.copyfile(vres_ws.patch_path, patch_copy)
            subprocess.run(["git", "checkout", "--", "."], cwd=eng_repo, capture_output=True, check=True)
            st = subprocess.run(["git", "status", "--porcelain"], cwd=eng_repo, capture_output=True, text=True, check=True)
            self.assertEqual(st.stdout.strip(), "")

            vres_patch = PatchVerifier.verify_external_changes(
                engine_repo_root=eng_repo,
                before_report=before_report,
                cluster_id="INV05_ANOMALY_ZERO_API",
                patch_file=patch_copy,
                golden_dir=os.path.join(eng_repo, "case_builder", "tests", "golden_fixtures"),
            )
            self.assertTrue(vres_patch.passed, f"Verify patch file failed: {vres_patch.errors}")
            self.assertEqual(vres_patch.source, "patch")
            self.assertEqual(vres_patch.repro_tests, ["test_evolved_verify_patch_rpc_invoke"])

            # 验证完成后主仓依然保持 100% 洁净
            st_after = subprocess.run(["git", "status", "--porcelain"], cwd=eng_repo, capture_output=True, text=True, check=True)
            self.assertEqual(st_after.stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
