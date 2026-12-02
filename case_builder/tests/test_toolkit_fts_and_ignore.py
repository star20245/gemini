import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from case_builder.agent.toolkit import LocalCodeGraphToolkit
from case_builder.graph.graph_slicer import GraphSlicer
from case_builder.profile import ProjectDialectProfile, ProjectProfiler, save_project_profile


def _create_codegraph_db(root: str, with_fts: bool = True) -> str:
    cg_dir = os.path.join(root, ".codegraph")
    os.makedirs(cg_dir, exist_ok=True)
    db_path = os.path.join(cg_dir, "codegraph.db")
    conn = sqlite3.connect(db_path)
    c = conn.cursor()
    c.execute(
        """
        CREATE TABLE nodes (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            name TEXT NOT NULL,
            qualified_name TEXT NOT NULL,
            file_path TEXT NOT NULL,
            language TEXT NOT NULL,
            start_line INTEGER NOT NULL,
            end_line INTEGER NOT NULL,
            docstring TEXT,
            signature TEXT
        )
        """
    )
    c.execute(
        """
        CREATE TABLE edges (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            target TEXT NOT NULL,
            kind TEXT NOT NULL
        )
        """
    )
    if with_fts:
        c.execute(
            """
            CREATE VIRTUAL TABLE nodes_fts USING fts5(
                id,
                name,
                qualified_name,
                docstring,
                signature,
                content='nodes',
                content_rowid='rowid'
            )
            """
        )
        c.execute(
            """
            CREATE TRIGGER nodes_ai AFTER INSERT ON nodes BEGIN
                INSERT INTO nodes_fts(rowid, id, name, qualified_name, docstring, signature)
                VALUES (NEW.rowid, NEW.id, NEW.name, NEW.qualified_name, NEW.docstring, NEW.signature);
            END
            """
        )
    conn.commit()
    conn.close()
    return db_path


class TestToolkitFtsDomainAndIgnoreConfig(unittest.TestCase):
    def _build_sample_repo(self, tmp: str, with_fts: bool = True) -> str:
        os.makedirs(os.path.join(tmp, "backend"), exist_ok=True)
        os.makedirs(os.path.join(tmp, "web", "libs", "angular"), exist_ok=True)
        os.makedirs(os.path.join(tmp, "web", "static"), exist_ok=True)

        files = {
            "backend/OrderController.java": (
                "public class OrderController {\n"
                "    public Object createOrder() {\n"
                "        return orderService.saveOrder();\n"
                "    }\n"
                "}\n"
            ),
            "backend/OrderService.java": (
                "public interface OrderService {\n"
                "    int saveOrder();\n"
                "}\n"
            ),
            "backend/OrderServiceImpl.java": (
                "public class OrderServiceImpl implements OrderService {\n"
                "    public int saveOrder() {\n"
                "        return orderDao.insertOrder();\n"
                "    }\n"
                "}\n"
            ),
            "backend/OrderDao.java": (
                "public interface OrderDao {\n"
                "    int insertOrder();\n"
                "}\n"
            ),
            "backend/Result.java": (
                "public class Result {\n"
                "    public static Object success() { return null; }\n"
                "}\n"
            ),
            "web/libs/angular/legacyHelper.js": (
                "export function angularLegacyToken() { return 'LEGACY_TOKEN_MARKER'; }\n"
            ),
            "web/static/vendor.min.js": (
                "function minMarker() { return 'LEGACY_TOKEN_MARKER'; }\n"
            ),
        }
        for rel, content in files.items():
            full = os.path.join(tmp, rel.replace("/", os.sep))
            with open(full, "w", encoding="utf-8") as f:
                f.write(content)

        db_path = _create_codegraph_db(tmp, with_fts=with_fts)
        conn = sqlite3.connect(db_path)
        c = conn.cursor()
        nodes = [
            (
                "r:order", "route", "POST /order/create", "POST /order/create",
                "backend/OrderController.java", "java", 1, 5, "create order endpoint", "",
            ),
            (
                "m:ctrl", "method", "createOrder", "OrderController.createOrder",
                "backend/OrderController.java", "java", 2, 4,
                "handles idempotent checkout submission", "public Object createOrder()",
            ),
            (
                "i:svc", "interface", "OrderService", "com.demo.OrderService",
                "backend/OrderService.java", "java", 1, 3, "", "",
            ),
            (
                "m:svc", "method", "saveOrder", "OrderService.saveOrder",
                "backend/OrderService.java", "java", 2, 2, "persist order aggregate", "int saveOrder()",
            ),
            (
                "c:impl", "class", "OrderServiceImpl", "com.demo.OrderServiceImpl",
                "backend/OrderServiceImpl.java", "java", 1, 5, "", "",
            ),
            (
                "m:dao", "method", "insertOrder", "OrderDao.insertOrder",
                "backend/OrderDao.java", "java", 2, 2, "sql insert order row", "int insertOrder()",
            ),
            (
                "m:noise", "method", "success", "Result.success",
                "backend/Result.java", "java", 2, 2, "", "",
            ),
            (
                "fn:ang", "function", "angularLegacyToken", "legacyHelper.angularLegacyToken",
                "web/libs/angular/legacyHelper.js", "javascript", 1, 1, "legacy helper", "",
            ),
            (
                "fn:min", "function", "minMarker", "vendor.minMarker",
                "web/static/vendor.min.js", "javascript", 1, 1, "minified bundle", "",
            ),
        ]
        c.executemany("INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", nodes)
        edges = [
            ("r:order", "m:ctrl", "references"),
            ("m:ctrl", "m:svc", "calls"),
            ("m:svc", "m:dao", "calls"),
            ("c:impl", "i:svc", "implements"),
            # 噪声调用 + 跨语言误连（Java -> JS）
            ("m:ctrl", "m:noise", "calls"),
            ("m:ctrl", "fn:ang", "calls"),
        ]
        c.executemany("INSERT INTO edges (source, target, kind) VALUES (?, ?, ?)", edges)
        conn.commit()
        conn.close()
        return db_path

    def test_fts5_search_docstring_and_safe_query_punctuation(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._build_sample_repo(tmp, with_fts=True)
            tk = LocalCodeGraphToolkit(tmp)

            # 仅存在于 docstring 中的词（name/file_path 均不包含），验证确实走 FTS5 命中
            res = tk.codegraph_explore("idempotent checkout")
            self.assertIn("检索=FTS5", res)
            self.assertIn("OrderController.createOrder", res)
            self.assertIn("backend/OrderController.java", tk.get_observed_files())

            # 包含 FTS5 保留词与特殊符号时不得报 syntax error
            res_special = tk.codegraph_explore("OrderController.createOrder NOT (foo:bar)")
            self.assertNotIn("查询异常", res_special)
            self.assertIn("OrderController.createOrder", res_special)

    def test_sqlite_fallback_without_fts_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._build_sample_repo(tmp, with_fts=False)
            tk = LocalCodeGraphToolkit(tmp)
            res = tk.codegraph_explore("createOrder")
            self.assertIn("检索=SQLite", res)
            self.assertIn("OrderController.createOrder", res)

    def test_same_language_domain_2hop_impl_and_incoming_callers(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._build_sample_repo(tmp, with_fts=True)
            tk = LocalCodeGraphToolkit(tmp)

            res = tk.codegraph_explore("createOrder")
            # 1 跳调用 + 2 跳调用 + 接口实现类反向补全
            self.assertIn("saveOrder(backend/OrderService.java:2)", res)
            self.assertIn("[2跳] calls method insertOrder(backend/OrderDao.java:2)", res)
            self.assertIn("实现类: class OrderServiceImpl(backend/OrderServiceImpl.java:1)", res)
            # 同语言域过滤阻断 Java -> JS 误连，同时过滤 Result.success 噪声
            self.assertNotIn("angularLegacyToken", res)
            self.assertNotIn("Result.java", res)

            # 向上溯源入边调用
            res_svc = tk.codegraph_explore("saveOrder")
            self.assertIn("<- 入边调用:", res_svc)
            self.assertIn("createOrder(backend/OrderController.java:2)", res_svc)

    def test_ignore_path_patterns_from_casebuilder_yml_replaces_hardcoded_angular(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._build_sample_repo(tmp, with_fts=True)

            # 1. 未配置 .casebuilder.yml 时：不再硬编码屏蔽 libs/angular，真实业务或测试代码可见
            tk_default = LocalCodeGraphToolkit(tmp)
            res_search_before = tk_default.search_code("LEGACY_TOKEN_MARKER")
            self.assertIn("web/libs/angular/legacyHelper.js", res_search_before)
            self.assertIn("web/static/vendor.min.js", res_search_before)
            res_graph_before = tk_default.codegraph_explore("angularLegacyToken")
            self.assertIn("web/libs/angular/legacyHelper.js", res_graph_before)

            # 2. 在 .casebuilder.yml 声明 project.ignore_path_patterns 后统一生效
            prof = ProjectDialectProfile()
            prof.project.ignore_path_patterns = ["libs/angular", "*.min.js"]
            self.assertFalse(prof.is_empty())
            save_project_profile(prof, os.path.join(tmp, ".casebuilder.yml"))

            tk_cfg = LocalCodeGraphToolkit(tmp)
            res_search_after = tk_cfg.search_code("LEGACY_TOKEN_MARKER")
            self.assertNotIn("legacyHelper.js", res_search_after)
            self.assertNotIn("vendor.min.js", res_search_after)

            res_graph_after = tk_cfg.codegraph_explore("angularLegacyToken")
            self.assertNotIn("web/libs/angular/legacyHelper.js", res_graph_after)

            # GraphSlicer 复用同一套忽略判定
            slicer = GraphSlicer(tmp, auto_index=False, dialect_profile=prof)
            self.assertTrue(slicer.is_ignored_path("web/libs/angular/legacyHelper.js"))
            self.assertTrue(slicer.is_ignored_path("web/static/vendor.min.js"))
            self.assertFalse(slicer.is_ignored_path("backend/OrderController.java"))

            # Profiler 合并保留 ignore_path_patterns 与 explore_backend
            extra = ProjectDialectProfile()
            extra.project.ignore_path_patterns = ["third_party/"]
            extra.backend_slicing.explore_backend = "cli"
            merged = ProjectProfiler._merge_profiles(prof, extra)
            self.assertEqual(merged.project.ignore_path_patterns, ["libs/angular", "*.min.js", "third_party/"])
            self.assertEqual(merged.backend_slicing.explore_backend, "cli")

    def test_default_sqlite_fastpath_never_spawns_cli_and_optional_cli_mcp_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._build_sample_repo(tmp, with_fts=True)

            # 1. 默认模式绝不拉起 Node CLI 子进程
            with patch("case_builder.agent.toolkit.subprocess.run") as mock_run:
                tk = LocalCodeGraphToolkit(tmp)
                res = tk.codegraph_explore("createOrder")
                self.assertIn("OrderController.createOrder", res)
                mock_run.assert_not_called()

            # 2. 显式开启 explore_backend='cli'：成功时使用 CLI 输出并登记真实文件；失败时回退 SQLite
            fake_ok = MagicMock(returncode=0, stdout="CLI RESULT: backend/OrderController.java:2 createOrder\n")
            with patch("case_builder.agent.toolkit.shutil.which", return_value="/usr/bin/codegraph"), \
                 patch("case_builder.agent.toolkit.subprocess.run", return_value=fake_ok) as mock_run:
                tk_cli = LocalCodeGraphToolkit(tmp, explore_backend="cli")
                res_cli = tk_cli.codegraph_explore("createOrder")
                self.assertIn("CLI RESULT", res_cli)
                self.assertIn("backend/OrderController.java", tk_cli.get_observed_files())
                mock_run.assert_called_once()

            fake_fail = MagicMock(returncode=1, stdout="", stderr="boom")
            with patch("case_builder.agent.toolkit.shutil.which", return_value="/usr/bin/codegraph"), \
                 patch("case_builder.agent.toolkit.subprocess.run", return_value=fake_fail):
                tk_fallback = LocalCodeGraphToolkit(tmp, explore_backend="cli")
                res_fb = tk_fallback.codegraph_explore("createOrder")
                self.assertIn("检索=FTS5", res_fb)
                self.assertIn("OrderController.createOrder", res_fb)

            # 3. 外部 MCP 回调增强 + 异常降级
            tk_mcp = LocalCodeGraphToolkit(
                tmp,
                external_explore_fn=lambda q: f"MCP({q}) -> backend/OrderServiceImpl.java:1",
            )
            res_mcp = tk_mcp.codegraph_explore("OrderServiceImpl")
            self.assertIn("MCP(OrderServiceImpl)", res_mcp)
            self.assertIn("backend/OrderServiceImpl.java", tk_mcp.get_observed_files())

            tk_mcp_err = LocalCodeGraphToolkit(
                tmp,
                external_explore_fn=lambda _q: (_ for _ in ()).throw(RuntimeError("mcp down")),
            )
            res_mcp_fb = tk_mcp_err.codegraph_explore("createOrder")
            self.assertIn("OrderController.createOrder", res_mcp_fb)

    def test_search_code_path_glob_focus_dir_per_file_cap_and_line_range_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "src/views/dept").mkdir(parents=True)
            Path(tmp, "src/views/other").mkdir(parents=True)
            Path(tmp, "backend").mkdir(parents=True)
            Path(tmp, "src/views/dept/Page.vue").write_text(
                "needle_1\nneedle_2\nneedle_3\nneedle_4\n", encoding="utf-8"
            )
            Path(tmp, "src/views/other/Big.vue").write_text(
                "needle_a\nneedle_b\nneedle_c\nneedle_d\n", encoding="utf-8"
            )
            Path(tmp, "backend/Svc.java").write_text(
                "// needle_java\n" + "\n".join(f"// line {i}" for i in range(2, 60)) + "\nint limit = 100;\n",
                encoding="utf-8",
            )

            tk = LocalCodeGraphToolkit(tmp, focus_dir="src/views/dept")
            res = tk.search_code("needle", scope="all", path_glob="*.vue")
            self.assertNotIn("Svc.java", res)
            # focus_dir 优先且每文件最多命中 3 条
            self.assertLess(res.index("src/views/dept/Page.vue"), res.index("src/views/other/Big.vue"))
            self.assertEqual(res.count("src/views/dept/Page.vue:"), 3)
            self.assertEqual(res.count("src/views/other/Big.vue:"), 3)

            # search_code 仅登记命中的行号，未读的远端行必须被 Critic 拦截为 ANCHOR_LINE_UNOBSERVED
            res_java = tk.search_code("needle_java", scope="backend")
            self.assertIn("backend/Svc.java:1:", res_java)
            self.assertEqual(tk.get_observed_ranges().get("backend/Svc.java"), [(1, 1)])

            from case_builder.agent.critic import CriticValidator, EvidenceContext
            from case_builder.model.entities import BusinessRuleEntity, FeatureAsset

            asset = FeatureAsset(
                feature_name="测试", menu_path="/t", api_endpoint="",
                business_rules=[BusinessRuleEntity(
                    rule_id="BR_1", rule_type="VALIDATION", tier="BACKEND_SERVICE",
                    code_anchor="backend/Svc.java:60", description="上限 100",
                )],
            )
            rep_unobs = CriticValidator.verify_with_context(
                asset,
                EvidenceContext(
                    observed_files=tk.get_observed_files(),
                    observed_ranges=tk.get_observed_ranges(),
                    require_test_cases=False,
                    project_root=tmp,
                ),
            )
            self.assertFalse(rep_unobs.passed)
            self.assertIn("ANCHOR_LINE_UNOBSERVED", {f.code for f in rep_unobs.findings})

            # 调用 read_code_lines 补读第 55-61 行后通过
            tk.read_code_lines("backend/Svc.java", 55, 61)
            rep_obs = CriticValidator.verify_with_context(
                asset,
                EvidenceContext(
                    observed_files=tk.get_observed_files(),
                    observed_ranges=tk.get_observed_ranges(),
                    require_test_cases=False,
                    project_root=tmp,
                ),
            )
            self.assertTrue(rep_obs.passed)


if __name__ == "__main__":
    unittest.main()
