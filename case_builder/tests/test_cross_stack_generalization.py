import json
import os
import re
import tempfile
import unittest

from case_builder.agent.critic import CriticValidator, EvidenceContext
from case_builder.agent.toolkit import LocalCodeGraphToolkit
from case_builder.analyzer import ProjectAnalyzer
from case_builder.audit.clustering import build_clusters
from case_builder.audit.models import AuditMetrics
from case_builder.client.base import ClientEntry, UIRules
from case_builder.client.generic_adapter import GenericClientAdapter
from case_builder.client.vue_adapter import VueAdapter
from case_builder.graph.graph_slicer import GraphSlicer
from case_builder.languages import (
    ALL_CODEGRAPH_TEXT_EXTS,
    BACKEND_CODE_EXTS,
    CODE_FILE_PATTERN,
    fence_language_for_path,
    language_family,
)
from case_builder.model.entities import (
    BusinessRuleEntity,
    CodeAnchor,
    FeatureAsset,
)
from case_builder.profile.schema import ProjectDialectProfile


class TestCrossStackGeneralization(unittest.TestCase):
    def test_languages_source_of_truth(self):
        self.assertIn(".rs", BACKEND_CODE_EXTS)
        self.assertIn(".rs", ALL_CODEGRAPH_TEXT_EXTS)
        for bad in (".zip", ".png", ".exe", ".dll"):
            self.assertNotIn(bad, ALL_CODEGRAPH_TEXT_EXTS)

        m = re.search(CODE_FILE_PATTERN, "见 src-tauri/src/commands/api_keys.rs:12-45")
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), "src-tauri/src/commands/api_keys.rs")
        self.assertEqual(language_family("rust"), ("rust",))
        self.assertEqual(fence_language_for_path("src/main.rs"), "rust")

    def test_search_code_finds_rust_and_ignores_zip(self):
        with tempfile.TemporaryDirectory() as tmp:
            rs_path = os.path.join(tmp, "src-tauri", "src", "api_keys.rs")
            os.makedirs(os.path.dirname(rs_path), exist_ok=True)
            with open(rs_path, "w", encoding="utf-8") as f:
                f.write("pub fn create_api_key() {}\n")
            zip_path = os.path.join(tmp, "archive.zip")
            with open(zip_path, "wb") as f:
                f.write(b"create_api_key")
            stale_out = os.path.join(tmp, "output_cases_v2", "ApiKeysPage.md")
            os.makedirs(os.path.dirname(stale_out), exist_ok=True)
            with open(stale_out, "w", encoding="utf-8") as f:
                f.write("create_api_key")

            tk = LocalCodeGraphToolkit(tmp)
            res_all = tk.search_code("create_api_key", scope="all")
            self.assertIn("src-tauri/src/api_keys.rs:1:", res_all)
            self.assertNotIn("archive.zip", res_all)
            self.assertNotIn("output_cases_v2", res_all)

            res_be = tk.search_code("create_api_key", scope="backend")
            self.assertIn("src-tauri/src/api_keys.rs:1:", res_be)

    def test_critic_accepts_observed_rust_anchor(self):
        asset = FeatureAsset(
            feature_name="API 密钥管理",
            menu_path="/ApiKeysPage",
            api_endpoint="invoke:create_api_key",
            summary="测试 Rust 锚点",
            business_rules=[
                BusinessRuleEntity(
                    rule_id="BR_001",
                    rule_type="VALIDATION",
                    tier="BACKEND_SERVICE",
                    code_anchor="src-tauri/src/commands/api_keys.rs:10-25",
                    anchor=CodeAnchor(
                        file="src-tauri/src/commands/api_keys.rs",
                        line_start=10,
                        line_end=25,
                        grounding="source",
                    ),
                    description="创建密钥前校验名称非空并生成唯一前缀。",
                )
            ],
        )
        ctx = EvidenceContext(
            observed_files={"src-tauri/src/commands/api_keys.rs"},
            observed_ranges={"src-tauri/src/commands/api_keys.rs": [(1, 50)]},
            require_test_cases=False,
        )
        rep = CriticValidator.verify_with_context(asset, ctx)
        self.assertTrue(rep.passed, rep.issues)
        self.assertEqual(rep.grounding_score, 1.0)

        # Adjacent observed function slices separated by a blank line (e.g. L55-81 & L83-106)
        # should merge cleanly when cited together, while wide unobserved gaps must still reject.
        with tempfile.TemporaryDirectory() as tmp:
            rs_rel = "src-tauri/src/server/knowledge_access.rs"
            rs_abs = os.path.join(tmp, rs_rel)
            os.makedirs(os.path.dirname(rs_abs), exist_ok=True)
            with open(rs_abs, "w", encoding="utf-8") as f:
                f.write("\n".join(f"// line {i}" for i in range(1, 140)))
            adj_asset = FeatureAsset(
                feature_name="授权",
                menu_path="/ApiKeysPage",
                api_endpoint="IPC set_api_key_knowledge_access",
                summary="测试相邻切片区间合并",
                business_rules=[
                    BusinessRuleEntity(
                        rule_id="BR_009",
                        rule_type="STATE_TRANSITION",
                        tier="BACKEND_SERVICE",
                        code_anchor=f"{rs_rel}:55-106",
                        anchor=CodeAnchor(file=rs_rel, line_start=55, line_end=106, grounding="source"),
                        description="知识库与 Wiki 授权保存均在单事务内全量覆盖。",
                    )
                ],
            )
            adj_ctx = EvidenceContext(
                observed_files={rs_rel},
                observed_ranges={rs_rel: [(55, 81), (83, 106)]},
                project_root=tmp,
                require_test_cases=False,
            )
            adj_rep = CriticValidator.verify_with_context(adj_asset, adj_ctx)
            self.assertTrue(adj_rep.passed, adj_rep.issues)

            gap_ctx = EvidenceContext(
                observed_files={rs_rel},
                observed_ranges={rs_rel: [(55, 65), (95, 106)]},
                project_root=tmp,
                require_test_cases=False,
            )
            gap_rep = CriticValidator.verify_with_context(adj_asset, gap_ctx)
            self.assertFalse(gap_rep.passed)

    def test_resolve_client_root_across_topologies(self):
        # 1. Tauri 根 (5 .tsx) vs 次级 web/ (1 .tsx) -> 选根
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as f:
                json.dump({"dependencies": {"react": "^18.0.0"}}, f)
            os.makedirs(os.path.join(tmp, "src", "pages"), exist_ok=True)
            for i in range(5):
                with open(os.path.join(tmp, "src", "pages", f"Page{i}.tsx"), "w", encoding="utf-8") as f:
                    f.write("export default function P() { return null; }\n")
            os.makedirs(os.path.join(tmp, "web", "src"), exist_ok=True)
            with open(os.path.join(tmp, "web", "src", "App.tsx"), "w", encoding="utf-8") as f:
                f.write("export default function WebApp() { return null; }\n")
            self.assertEqual(
                os.path.abspath(ProjectAnalyzer.resolve_client_root(tmp, None)),
                os.path.abspath(tmp),
            )

        # 2. Java 根 (pom.xml) + ruoyi-ui/ -> 选 ruoyi-ui
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "pom.xml"), "w", encoding="utf-8") as f:
                f.write("<project/>")
            ui_dir = os.path.join(tmp, "ruoyi-ui")
            os.makedirs(os.path.join(ui_dir, "src", "views"), exist_ok=True)
            with open(os.path.join(ui_dir, "src", "views", "index.vue"), "w", encoding="utf-8") as f:
                f.write("<template/>")
            self.assertEqual(
                os.path.abspath(ProjectAnalyzer.resolve_client_root(tmp, None)),
                os.path.abspath(ui_dir),
            )

        # 3. Java 根 + demo-web/ -> 选 demo-web
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "pom.xml"), "w", encoding="utf-8") as f:
                f.write("<project/>")
            web_dir = os.path.join(tmp, "demo-web")
            os.makedirs(os.path.join(web_dir, "src"), exist_ok=True)
            with open(os.path.join(web_dir, "src", "App.vue"), "w", encoding="utf-8") as f:
                f.write("<template/>")
            self.assertEqual(
                os.path.abspath(ProjectAnalyzer.resolve_client_root(tmp, None)),
                os.path.abspath(web_dir),
            )

        # 4. 纯前端单仓 -> 选根
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as f:
                json.dump({"dependencies": {"vue": "^3.4.0"}}, f)
            self.assertEqual(
                os.path.abspath(ProjectAnalyzer.resolve_client_root(tmp, None)),
                os.path.abspath(tmp),
            )

    def test_detect_client_framework(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(ProjectAnalyzer.detect_client_framework(tmp), "generic")

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as f:
                json.dump({"dependencies": {"react": "^18.0.0"}}, f)
            self.assertEqual(ProjectAnalyzer.detect_client_framework(tmp), "generic")

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as f:
                json.dump({"dependencies": {"vue": "^3.4.0"}}, f)
            self.assertEqual(ProjectAnalyzer.detect_client_framework(tmp), "vue")

        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src"), exist_ok=True)
            with open(os.path.join(tmp, "src", "App.tsx"), "w", encoding="utf-8") as f:
                f.write("export default function App() { return <div/>; }\n")
            self.assertEqual(ProjectAnalyzer.detect_client_framework(tmp), "generic")

    def test_adapter_with_dialect_profile_and_generic_js_ast(self):
        profile = ProjectDialectProfile()
        v_inst = VueAdapter().with_dialect_profile(profile)
        g_inst = GenericClientAdapter().with_dialect_profile(profile)
        self.assertIsInstance(v_inst, VueAdapter)
        self.assertIsInstance(g_inst, GenericClientAdapter)
        self.assertIs(g_inst.dialect_profile, profile)

        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "pages"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "components"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "lib"), exist_ok=True)
            with open(os.path.join(tmp, "src", "components", "ChannelForm.tsx"), "w", encoding="utf-8") as f:
                f.write("export function ChannelForm() { return <form/>; }\n")
            with open(os.path.join(tmp, "src", "lib", "api.ts"), "w", encoding="utf-8") as f:
                f.write("export const channelApi = {};\n")
            with open(os.path.join(tmp, "src", "pages", "ChannelsPage.tsx"), "w", encoding="utf-8") as f:
                f.write(
                    'import { ChannelForm } from "../components/ChannelForm";\n'
                    'import { channelApi } from "../lib/api";\n'
                    "export function ChannelsPage() { return <ChannelForm />; }\n"
                )
            ui = GenericClientAdapter().extract_ui_rules(tmp, "src/pages/ChannelsPage.tsx")
            self.assertIn("src/components/ChannelForm.tsx", ui.aggregated_components)
            calls, unresolved = GenericClientAdapter().extract_network_calls_with_unresolved(
                tmp, "src/pages/ChannelsPage.tsx"
            )
            self.assertEqual(calls, [])
            self.assertIn("src/lib/api.ts", unresolved)
            self.assertIn("channelApi", unresolved["src/lib/api.ts"])

    def test_audit_clusters_flag_zero_client_entries(self):
        metrics = AuditMetrics(total_entries=0, registered_routes=35)
        clusters = build_clusters(metrics, [])
        ids = [c.cluster_id for c in clusters]
        self.assertIn("INV00_ZERO_CLIENT_ENTRIES", ids)
        c0 = next(c for c in clusters if c.cluster_id == "INV00_ZERO_CLIENT_ENTRIES")
        self.assertEqual(c0.severity, "HIGH")

    def test_generic_snippet_budget_and_symbol_outline(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            pages_dir = os.path.join(tmp, "src", "pages")
            os.makedirs(pages_dir, exist_ok=True)
            # ~2.5KB file should NOT be truncated and MUST include 1-based line numbers
            small_lines = [f"const line_{i} = {i};" for i in range(1, 100)]
            with open(os.path.join(pages_dir, "SmallPage.tsx"), "w", encoding="utf-8") as f:
                f.write("\n".join(small_lines))
            ui_small = GenericClientAdapter().extract_ui_rules(tmp, "src/pages/SmallPage.tsx")
            self.assertIn("1: const line_1 = 1;", ui_small.raw_snippets[0])
            self.assertIn("99: const line_99 = 99;", ui_small.raw_snippets[0])
            self.assertNotIn("已截断", ui_small.raw_snippets[0])

            # >4KB file should truncate cleanly on line boundary with hint
            big_lines = [f"const big_line_{i} = '{'x' * 70}';" for i in range(1, 120)]
            with open(os.path.join(pages_dir, "BigPage.tsx"), "w", encoding="utf-8") as f:
                f.write("\n".join(big_lines))
            ui_big = GenericClientAdapter().extract_ui_rules(tmp, "src/pages/BigPage.tsx")
            self.assertIn("已截断", ui_big.raw_snippets[0])

            # Minimal .codegraph/codegraph.db for symbol outline in EvidenceManifest
            cg_dir = os.path.join(tmp, ".codegraph")
            os.makedirs(cg_dir, exist_ok=True)
            db_path = os.path.join(cg_dir, "codegraph.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                "CREATE TABLE nodes (id TEXT, kind TEXT, name TEXT, qualified_name TEXT, "
                "file_path TEXT, language TEXT, start_line INT, end_line INT, body TEXT)"
            )
            conn.execute("CREATE TABLE edges (source TEXT, target TEXT, kind TEXT)")
            conn.execute(
                "INSERT INTO nodes VALUES ('n1','function','ApiKeysPage','ApiKeysPage',"
                "'src/pages/SmallPage.tsx','tsx',57,331,'')"
            )
            conn.execute(
                "INSERT INTO nodes VALUES ('n2','function','ApiKeyForm','ApiKeyForm',"
                "'src/pages/SmallPage.tsx','tsx',10,50,'')"
            )
            conn.commit()
            conn.close()

            slicer = GraphSlicer(tmp, auto_index=False)
            syms = slicer.get_file_symbols("src/pages/SmallPage.tsx")
            self.assertEqual([s["name"] for s in syms], ["ApiKeyForm", "ApiKeysPage"])

            analyzer = ProjectAnalyzer(tmp, auto_index=False)
            entry = ClientEntry(
                entry_id="e1",
                entry_title="SmallPage",
                route_path="/SmallPage",
                component_path="src/pages/SmallPage.tsx",
            )
            manifest = analyzer.build_evidence_manifest(entry, UIRules(), [], [])
            self.assertIn("符号: ApiKeyForm(L10-50), ApiKeysPage(L57-331)", manifest)
            # Legacy DB without edges.metadata degrades safely to []
            self.assertEqual(slicer.discover_cross_tier_targets(["src/pages/SmallPage.tsx"]), [])

    def test_cross_tier_edge_consumption_and_symbol_slicing(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            # Minimal React + Tauri Rust files
            os.makedirs(os.path.join(tmp, "src", "pages"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src", "lib"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src-tauri", "src", "commands"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "src-tauri", "src", "db"), exist_ok=True)

            with open(os.path.join(tmp, "package.json"), "w", encoding="utf-8") as f:
                json.dump({"dependencies": {"react": "^18.0.0"}}, f)
            with open(os.path.join(tmp, "src", "pages", "ApiKeysPage.tsx"), "w", encoding="utf-8") as f:
                f.write(
                    'import { apiKeyApi, unusedApi, KnowledgeBase } from "../lib/api";\n'
                    'import { formatTime } from "../lib/constants";\n'
                    "export function ApiKeysPage() {\n"
                    "  const onSave = () => apiKeyApi.create({ name: formatTime() });\n"
                    "  return null;\n"
                    "}\n"
                )
            with open(os.path.join(tmp, "src", "lib", "api.ts"), "w", encoding="utf-8") as f:
                f.write(
                    "export interface KnowledgeBase { id: string }\n"
                    "export const apiKeyApi = {\n"
                    "  create: (input: any) => invoke('create_api_key', { input }),\n"
                    "  remove: (id: string) => invoke('delete_api_key', { id }),\n"
                    "};\n"
                    "export const unusedApi = { ping: () => null };\n"
                )
            with open(os.path.join(tmp, "src", "lib", "constants.ts"), "w", encoding="utf-8") as f:
                f.write("export const formatTime = () => 'now';\n")
            with open(os.path.join(tmp, "src-tauri", "src", "commands", "api_key.rs"), "w", encoding="utf-8") as f:
                f.write(
                    "pub async fn create_api_key(input: CreateInput) -> Result<(), String> {\n"
                    "    create_api_key_impl(input).await\n"
                    "}\n"
                    "async fn create_api_key_impl(input: CreateInput) -> Result<(), String> {\n"
                    "    repo_insert(input)\n"
                    "}\n"
                    "pub async fn delete_api_key(id: String) -> Result<(), String> { Ok(()) }\n"
                )
            with open(os.path.join(tmp, "src-tauri", "src", "db", "repository.rs"), "w", encoding="utf-8") as f:
                f.write("pub fn repo_insert(_input: CreateInput) -> Result<(), String> { Ok(()) }\n")
            with open(os.path.join(tmp, "src-tauri", "src", "db", "api_key_tests.rs"), "w", encoding="utf-8") as f:
                f.write("fn test_helper() {}\n")

            cg_dir = os.path.join(tmp, ".codegraph")
            os.makedirs(cg_dir, exist_ok=True)
            conn = sqlite3.connect(os.path.join(cg_dir, "codegraph.db"))
            conn.execute(
                "CREATE TABLE nodes (id TEXT, kind TEXT, name TEXT, qualified_name TEXT, "
                "file_path TEXT, language TEXT, start_line INT, end_line INT, body TEXT)"
            )
            conn.execute(
                "CREATE TABLE edges (source TEXT, target TEXT, kind TEXT, metadata TEXT)"
            )
            nodes = [
                ("fe_page", "function", "ApiKeysPage", "ApiKeysPage", "src/pages/ApiKeysPage.tsx", "tsx", 3, 6, ""),
                ("fe_other", "function", "OtherPage", "OtherPage", "src/pages/OtherPage.tsx", "tsx", 1, 5, ""),
                ("api_iface", "interface", "KnowledgeBase", "KnowledgeBase", "src/lib/api.ts", "typescript", 1, 1, ""),
                ("api_obj", "constant", "apiKeyApi", "apiKeyApi", "src/lib/api.ts", "typescript", 2, 5, ""),
                ("api_create", "function", "create", "create", "src/lib/api.ts", "typescript", 3, 3, ""),
                ("api_remove", "function", "remove", "remove", "src/lib/api.ts", "typescript", 4, 4, ""),
                ("api_unused", "constant", "unusedApi", "unusedApi", "src/lib/api.ts", "typescript", 6, 6, ""),
                ("rs_create", "function", "create_api_key", "create_api_key", "src-tauri/src/commands/api_key.rs", "rust", 1, 3, ""),
                ("rs_impl", "function", "create_api_key_impl", "create_api_key_impl", "src-tauri/src/commands/api_key.rs", "rust", 4, 6, ""),
                ("rs_delete", "function", "delete_api_key", "delete_api_key", "src-tauri/src/commands/api_key.rs", "rust", 7, 7, ""),
                ("rs_repo", "method", "repo_insert", "Repository::repo_insert", "src-tauri/src/db/repository.rs", "rust", 1, 1, ""),
                ("rs_test", "function", "test_helper", "test_helper", "src-tauri/src/db/api_key_tests.rs", "rust", 1, 1, ""),
            ]
            conn.executemany("INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?)", nodes)
            tauri_create_meta = json.dumps({
                "synthesizedBy": "tauri-command",
                "channel": "ipc",
                "tier": "client→server",
                "command": "create_api_key",
                "registeredAt": "src-tauri/src/lib.rs:338",
            })
            tauri_delete_meta = json.dumps({
                "synthesizedBy": "tauri-command",
                "channel": "ipc",
                "tier": "client→server",
                "command": "delete_api_key",
                "registeredAt": "src-tauri/src/lib.rs:340",
            })
            edges = [
                ("fe_page", "api_create", "calls", None),
                ("fe_page", "fe_other", "navigates", json.dumps({"synthesizedBy": "react-router-link"})),
                ("fe_other", "api_remove", "calls", None),
                ("api_create", "rs_create", "calls", tauri_create_meta),
                ("api_remove", "rs_delete", "calls", tauri_delete_meta),
                ("rs_create", "rs_impl", "calls", None),
                ("rs_impl", "rs_repo", "calls", None),
                ("rs_impl", "rs_test", "calls", None),
            ]
            conn.executemany("INSERT INTO edges VALUES (?,?,?,?)", edges)
            conn.commit()
            conn.close()

            analyzer = ProjectAnalyzer(tmp, auto_index=False)
            entry = ClientEntry(
                entry_id="e_keys",
                entry_title="ApiKeysPage",
                route_path="/ApiKeysPage",
                component_path="src/pages/ApiKeysPage.tsx",
            )
            _ui, calls, slices, _sigs, unresolved = analyzer.extract_and_slice(entry)

            # Should hit ONLY create_api_key (not delete_api_key via navigates edge or unused sibling)
            self.assertEqual([(c.method, c.path, c.source) for c in calls], [("IPC", "create_api_key", "codegraph")])
            matched_slices = [s for s in slices if s.matched]
            self.assertEqual(len(matched_slices), 1)
            bs = matched_slices[0]
            self.assertEqual(bs.route_name, "IPC create_api_key")
            self.assertEqual(bs.controller_file, "src-tauri/src/commands/api_key.rs")
            tree_names = [n.name for n in bs.call_tree]
            self.assertEqual(tree_names, ["create_api_key", "create_api_key_impl", "repo_insert"])
            self.assertNotIn("test_helper", tree_names)

            # Resolved apiKeyApi container & TS interface KnowledgeBase cleared; unresolved unusedApi kept;
            # utility src/lib/constants.ts not misclassified as API module
            self.assertNotIn("src/lib/constants.ts", unresolved)
            self.assertEqual(unresolved, {"src/lib/api.ts": ["unusedApi"]})

            # Markdown fence uses rust instead of hardcoded javascript
            formatted, _ranges = analyzer.format_backend_slices_with_ranges(slices)
            self.assertIn("```rust\n", formatted)
            skeleton = analyzer.format_locked_skeleton(calls, slices)
            self.assertIn("IPC create_api_key", skeleton)
            self.assertIn("CodeGraph跨层图谱", skeleton)

    def test_generic_adapter_shared_api_tracing_tsconfig_aliases_routes_and_sandbox(self):
        with tempfile.TemporaryDirectory() as parent:
            root = os.path.join(parent, "app")
            sibling = os.path.join(parent, "app2")
            os.makedirs(os.path.join(root, "src", "pages", "users", "components"), exist_ok=True)
            os.makedirs(os.path.join(root, "src", "pages", "orders"), exist_ok=True)
            os.makedirs(os.path.join(root, "src", "lib", "api"), exist_ok=True)
            os.makedirs(os.path.join(root, "src", "views", "svelte_mod"), exist_ok=True)
            os.makedirs(sibling, exist_ok=True)

            # JSONC tsconfig with comments & trailing commas
            with open(os.path.join(root, "tsconfig.json"), "w", encoding="utf-8") as f:
                f.write(
                    "{\n"
                    "  // alias config\n"
                    '  "compilerOptions": {\n'
                    '    "baseUrl": ".",\n'
                    '    "paths": {\n'
                    '      "@lib/*": ["src/lib/*",],\n'
                    '      "@/*/*.ts": ["src/*/*.ts"],\n'
                    '      "@overlap/*suffix": ["src/lib/*.ts"],\n'
                    '    },\n'
                    "  },\n"
                    "}\n"
                )
            with open(os.path.join(sibling, "secret.ts"), "w", encoding="utf-8") as f:
                f.write("export const leaked = () => axios.get('/secret');\n")
            with open(os.path.join(root, "src", "lib", "api", "userApi.ts"), "w", encoding="utf-8") as f:
                f.write(
                    "import axios from 'axios';\n"
                    "const PREFIX = '/api/v1';\n"
                    "export const listUsers = () => axios.get(`${PREFIX}/users`);\n"
                    "export const listUsersAlias = () => axios.get(`${PREFIX}/users`);\n"
                    "export const userApi = {\n"
                    "  create: (d: any) => axios.post(`${PREFIX}/users`, d),\n"
                    "};\n"
                    "export interface UserRow { id: string }\n"
                )
            with open(os.path.join(root, "src", "pages", "users", "components", "UserModal.tsx"), "w", encoding="utf-8") as f:
                f.write(
                    'import { userApi } from "@lib/api/userApi";\n'
                    "export function UserModal() { return userApi.create({}); }\n"
                )
            with open(os.path.join(root, "src", "pages", "users", "detail.tsx"), "w", encoding="utf-8") as f:
                f.write(
                    'import { listUsers, listUsersAlias, UserRow } from "@lib/api/userApi";\n'
                    'import { UserModal } from "./components/UserModal";\n'
                    'import { leaked } from "../../../../app2/secret";\n'
                    "export function UserDetail() { listUsers(); listUsersAlias(); return <UserModal />; }\n"
                )
            with open(os.path.join(root, "src", "pages", "orders", "detail.tsx"), "w", encoding="utf-8") as f:
                f.write("export function OrderDetail() { return null; }\n")
            with open(os.path.join(root, "src", "views", "svelte_mod", "index.svelte"), "w", encoding="utf-8") as f:
                f.write(
                    '<script lang="ts">\n'
                    'import { listUsers } from "@lib/api/userApi";\n'
                    "listUsers();\n"
                    "</script>\n<div>ok</div>\n"
                )

            adapter = GenericClientAdapter()
            # 1. Unique hierarchical routes & excluded components/ subdir
            entries = adapter.discover_entries(root)
            routes = {e.component_path: e.route_path for e in entries}
            self.assertEqual(routes["src/pages/users/detail.tsx"], "/users/detail")
            self.assertEqual(routes["src/pages/orders/detail.tsx"], "/orders/detail")
            self.assertEqual(routes["src/views/svelte_mod/index.svelte"], "/svelte_mod")
            self.assertNotIn("src/pages/users/components/UserModal.tsx", routes)

            # 2. Sibling-directory sandbox blocks ../../../../app2/secret; suffix wildcard & overlap guard
            self.assertIsNone(
                adapter._resolve_import_path(root, "src/pages/users/detail.tsx", "../../../../app2/secret")
            )
            self.assertEqual(
                adapter._resolve_import_path(root, "src/pages/users/detail.tsx", "@/lib/api/userApi.ts"),
                "src/lib/api/userApi.ts",
            )
            self.assertIsNone(
                adapter._resolve_import_path(root, "src/pages/users/detail.tsx", "@overlap/suffix")
            )

            # 3. Shared JS/TS API static tracing resolves both direct function & child-component namespace call via @lib/*
            #    and preserves distinct callee_name entries sharing the same (method, path)
            calls, unresolved = adapter.extract_network_calls_with_unresolved(root, "src/pages/users/detail.tsx")
            self.assertEqual(
                {(c.method, c.path) for c in calls},
                {("GET", "/api/v1/users"), ("POST", "/api/v1/users")},
            )
            self.assertEqual(
                {c.callee_name for c in calls if (c.method, c.path) == ("GET", "/api/v1/users")},
                {"listUsers", "listUsersAlias"},
            )
            self.assertEqual(unresolved, {})

            # 4. SFC .svelte <script> block shares the exact same API tracing
            sv_calls, sv_unres = adapter.extract_network_calls_with_unresolved(root, "src/views/svelte_mod/index.svelte")
            self.assertEqual([(c.method, c.path) for c in sv_calls], [("GET", "/api/v1/users")])
            self.assertEqual(sv_unres, {})


if __name__ == "__main__":
    unittest.main()
