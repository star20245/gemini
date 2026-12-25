"""Tests for frontend adapters: GenericClientAdapter, VueAdapter, and framework detection."""
from __future__ import annotations

import json
from pathlib import Path

from case_builder.frontend import (
    ClientAdapterRegistry,
    GenericClientAdapter,
    detect_client_framework,
    resolve_client_root,
)


def test_detect_framework_and_empty_dir_fallback(tmp_path: Path):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert detect_client_framework(str(empty)) == "generic"

    react_dir = tmp_path / "react_app"
    react_dir.mkdir()
    (react_dir / "package.json").write_text(json.dumps({"dependencies": {"react": "^18.0.0"}}), encoding="utf-8")
    assert detect_client_framework(str(react_dir)) == "generic"

    vue_dir = tmp_path / "vue_app"
    vue_dir.mkdir()
    (vue_dir / "package.json").write_text(json.dumps({"dependencies": {"vue": "^3.4.0"}}), encoding="utf-8")
    assert detect_client_framework(str(vue_dir)) == "vue"


def test_generic_adapter_tsconfig_aliases_unique_routes_and_sandbox(tmp_path: Path):
    repo = tmp_path / "repo"
    sibling = tmp_path / "repo2"
    (repo / "src" / "pages" / "users").mkdir(parents=True)
    (repo / "src" / "pages" / "orders").mkdir(parents=True)
    (repo / "src" / "lib").mkdir(parents=True)
    sibling.mkdir(parents=True)
    (sibling / "secret.ts").write_text("export const SECRET = 1;", encoding="utf-8")

    (repo / "tsconfig.json").write_text(
        '{\n  // JSONC comment\n  "compilerOptions": { "baseUrl": ".", "paths": { "@lib/*": ["src/lib/*"], }, }\n}',
        encoding="utf-8",
    )
    (repo / "src" / "lib" / "userApi.ts").write_text(
        "import axios from 'axios';\n"
        "export interface UserDTO { id: string }\n"
        "export function listUsers() { return axios.get('/api/users/list'); }\n"
        "export const userApi = { save(data: any) { return axios.post('/api/users/save', data); } };\n",
        encoding="utf-8",
    )
    (repo / "src" / "pages" / "users" / "detail.tsx").write_text(
        "import { listUsers, userApi, UserDTO } from '@lib/userApi';\n"
        "export default function Detail() { listUsers(); userApi.save({}); return <div />; }\n",
        encoding="utf-8",
    )
    (repo / "src" / "pages" / "orders" / "detail.tsx").write_text(
        "export default function OrderDetail() { return <div />; }\n",
        encoding="utf-8",
    )

    adapter = GenericClientAdapter()
    entries = adapter.discover_entries(str(repo))
    routes = {e.route_path for e in entries}
    assert routes == {"/users/detail", "/orders/detail"}

    calls, unresolved = adapter.extract_network_calls_with_unresolved(str(repo), "src/pages/users/detail.tsx")
    endpoints = {(c.method, c.path) for c in calls}
    assert ("GET", "/api/users/list") in endpoints
    assert ("POST", "/api/users/save") in endpoints
    assert not unresolved

    # Path traversal to sibling directory must be blocked
    escaped = GenericClientAdapter._resolve_import_path(str(repo), "src/pages/users/detail.tsx", "../../../../repo2/secret")
    assert escaped is None


def test_resolve_client_root_picks_frontend_subdir(tmp_path: Path):
    (tmp_path / "backend").mkdir()
    fe = tmp_path / "frontend" / "src"
    fe.mkdir(parents=True)
    (fe / "App.tsx").write_text("export default () => null;", encoding="utf-8")
    assert Path(resolve_client_root(str(tmp_path), None)).resolve() == (tmp_path / "frontend").resolve()
    assert ClientAdapterRegistry.get("generic") is not None
    assert ClientAdapterRegistry.get("vue") is not None
    assert ClientAdapterRegistry.get("manifest") is not None


def test_vue_adapter_route_boundary_dual_script_custom_js_shell_and_dead_import(tmp_path: Path):
    """P2: VueAdapter covers route boundary isolation, dual <script>, explicit field_config_files, shell, and dead-import pruning."""
    from case_builder.config import ProjectConfig
    from case_builder.frontend import VueAdapter

    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"vue": "^3.4.0"}}), encoding="utf-8")
    (tmp_path / "src" / "router").mkdir(parents=True)
    (tmp_path / "src" / "api").mkdir(parents=True)
    (tmp_path / "src" / "views" / "demo").mkdir(parents=True)
    (tmp_path / "src" / "components").mkdir(parents=True)

    (tmp_path / "src" / "api" / "demoApi.js").write_text(
        "import request from 'axios';\n"
        "export function fetchItems(p) { return request.post('/api/demo/list', p); }\n"
        "export function unusedHelper() { return request.get('/api/demo/dead'); }\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "demo" / "custom.js").write_text(
        "import { fetchItems } from '@/api/demoApi';\n"
        "export default {\n"
        "  methods: { loadData() { return fetchItems({}); } },\n"
        "  rules: { title: [{ required: true, message: '标题必填' }] }\n"
        "};\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "components" / "RealBody.vue").write_text(
        "<template><el-input v-model='form.title' /></template>\n"
        "<script>export default { name: 'RealBody' }</script>\n"
        "<script setup>\n"
        "import { fetchItems, unusedHelper } from '@/api/demoApi'\n"
        "const init = () => fetchItems({ page: 1 })\n"
        "</script>\n",
        encoding="utf-8",
    )
    # Thin shell page delegating to RealBody + companion custom.js
    (tmp_path / "src" / "views" / "demo" / "index.vue").write_text(
        "<template><x-page><RealBody /></x-page></template>\n"
        "<script>\n"
        "import RealBody from '@/components/RealBody.vue'\n"
        "import custom from './custom.js'\n"
        "export default { components: { RealBody }, mixins: [custom] }\n"
        "</script>\n",
        encoding="utf-8",
    )
    # Sibling route page that must stay isolated from /demo
    (tmp_path / "src" / "views" / "demo" / "detail.vue").write_text(
        "<template><div>detail only</div></template>\n<script>export default { name: 'DemoDetail' }</script>\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "router" / "index.js").write_text(
        "export default [\n"
        "  { path: '/demo', name: 'DemoList', meta: { title: '演示列表' }, component: () => import('@/views/demo/index.vue') },\n"
        "  { path: '/demo/detail', name: 'DemoDetail', meta: { title: '演示详情' }, component: () => import('@/views/demo/detail.vue') },\n"
        "]\n",
        encoding="utf-8",
    )

    adapter = VueAdapter(dialect_profile=ProjectConfig(ui_extraction={"field_config_files": ["custom.js"]}))
    entries = adapter.discover_entries(str(tmp_path))
    by_route = {e.route_path: e for e in entries}
    assert "/demo" in by_route and "/demo/detail" in by_route

    # Extract calls & UI rules for /demo: penetrates RealBody + custom.js, prunes dead unusedHelper, isolates detail.vue
    calls, _ = adapter.extract_network_calls_with_unresolved(str(tmp_path), by_route["/demo"].component_path)
    paths = {c.path for c in calls}
    assert "/api/demo/list" in paths
    assert "/api/demo/dead" not in paths

    ui = adapter.extract_ui_rules(str(tmp_path), by_route["/demo"].component_path)
    joined_snippets = "\n".join(ui.raw_snippets)
    assert "RealBody" in joined_snippets or any("RealBody.vue" in c for c in ui.aggregated_components)
    assert "custom.js" in joined_snippets or any("custom.js" in c for c in ui.aggregated_components)
    assert not any("detail.vue" in c for c in ui.aggregated_components)


def test_vue_adapter_fair_template_budget_cap_with_ten_components(tmp_path: Path):
    """extract_ui_rules uses allocate_fair_budget so >=9 components never exceed the 8,000-char template cap."""
    from case_builder.frontend import VueAdapter

    (tmp_path / "src" / "components").mkdir(parents=True)
    (tmp_path / "src" / "views").mkdir(parents=True)
    tpl_body = "\n".join(f"  <div class='row-{i}'>{'x' * 70}</div>" for i in range(25))
    imports = []
    tags = []
    for i in range(9):
        cname = f"Child{i}"
        (tmp_path / "src" / "components" / f"{cname}.vue").write_text(
            f"<template>\n<div>\n{tpl_body}\n</div>\n</template>\n<script>export default {{ name: '{cname}' }}</script>\n",
            encoding="utf-8",
        )
        imports.append(f"import {cname} from '@/components/{cname}.vue'")
        tags.append(f"<{cname} />")
    (tmp_path / "src" / "views" / "Host.vue").write_text(
        f"<template>\n<div>\n{tpl_body}\n{''.join(tags)}\n</div>\n</template>\n"
        f"<script>\n{'; '.join(imports)}\nexport default {{ name: 'Host' }}\n</script>\n",
        encoding="utf-8",
    )

    ui = VueAdapter().extract_ui_rules(str(tmp_path), "src/views/Host.vue")
    tpl_blocks = [sb for sb in ui.source_blocks if sb.title == "组件模板"]
    assert len(tpl_blocks) == 10
    # Reconstruct raw template chars kept per component and verify strict <= 8000 conservation
    total_raw_tpl_chars = 0
    for sb in tpl_blocks:
        lines = (tmp_path / sb.rel_path).read_text(encoding="utf-8").splitlines()
        total_raw_tpl_chars += sum(len(ln) + 1 for ln in lines[sb.start_line - 1:sb.end_line])
    assert total_raw_tpl_chars <= 8000, f"Exceeded 8000 cap: {total_raw_tpl_chars}"


def test_vue_adapter_component_outline_long_and_static_bound_titles(tmp_path: Path):
    """extract_component_outline allows titles up to 60 chars and supports :title=\"'...'\" static bindings."""
    from case_builder.frontend import VueAdapter

    (tmp_path / "src" / "views").mkdir(parents=True)
    long_title = "企业级合规审计任务全生命周期配置与多级审批流管理弹窗说明"
    assert 24 < len(long_title) <= 60
    (tmp_path / "src" / "views" / "Audit.vue").write_text(
        "<template>\n"
        f'  <el-dialog title="{long_title}"></el-dialog>\n'
        "  <el-dialog :title=\"'静态绑定审批规则弹窗'\"></el-dialog>\n"
        '  <el-dialog v-bind:title=\'"双引号静态绑定标题"\'></el-dialog>\n'
        '  <el-dialog :title="dynamicDialogTitle"></el-dialog>\n'
        "</template>\n"
        "<script>\n"
        "export default {\n"
        "  methods: {\n"
        "    submitAudit() {\n"
        "      return true;\n"
        "    }\n"
        "  }\n"
        "}\n"
        "</script>\n",
        encoding="utf-8",
    )

    outline = VueAdapter().extract_component_outline(str(tmp_path), "src/views/Audit.vue")
    assert long_title in outline
    assert "静态绑定审批规则弹窗" in outline
    assert "双引号静态绑定标题" in outline
    assert "dynamicDialogTitle" not in outline
    assert "submitAudit" in outline


def test_manifest_adapter_entries_ui_blocks_endpoints_and_sandbox(tmp_path: Path):
    """ManifestClientAdapter discovers real entries, builds per-file SourceBlockSpec, and blocks path escapes."""
    from case_builder.frontend import ManifestClientAdapter

    repo = tmp_path / "repo"
    sibling = tmp_path / "outside"
    (repo / ".casebuilder").mkdir(parents=True)
    (repo / "client" / "views").mkdir(parents=True)
    (repo / "client" / "ctrl").mkdir(parents=True)
    sibling.mkdir(parents=True)
    (sibling / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")

    (repo / "client" / "views" / "MainView.fxml").write_text(
        "<VBox>\n  <Button text='Run' onAction='#onRun'/>\n</VBox>\n",
        encoding="utf-8",
    )
    (repo / "client" / "ctrl" / "MainCtrl.java").write_text(
        "class MainCtrl {\n"
        "  void onRun() {\n"
        "    http.post(\"/api/jobs/run\");\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    (repo / ".casebuilder" / "entries.json").write_text(
        json.dumps({
            "version": 2,
            "entries": [
                {
                    "entry_id": "job_center",
                    "entry_title": "任务中心",
                    "route_path": "/job_center",
                    "component_path": "client/views/MainView.fxml",
                    "sections": [{
                        "section_id": "main",
                        "title": "主视图",
                        "files": [
                            "client/views/MainView.fxml",
                            "client/ctrl/MainCtrl.java",
                            "../outside/secret.txt",
                        ],
                        "endpoints": [
                            {
                                "method": "post",
                                "path": "/api/jobs/run",
                                "callee_name": "onRun",
                                "api_file": "client/ctrl/MainCtrl.java",
                                "source_line": 3,
                            }
                        ],
                    }],
                }
            ],
        }),
        encoding="utf-8",
    )

    assert ClientAdapterRegistry.get("manifest") is not None
    assert detect_client_framework(str(repo)) == "manifest"

    adapter = ManifestClientAdapter()
    entries = adapter.discover_entries(str(repo))
    assert len(entries) == 1
    assert entries[0].entry_id == "job_center"
    assert entries[0].component_path == "client/views/MainView.fxml"

    ui = adapter.extract_ui_rules(str(repo), "client/views/MainView.fxml")
    assert ui.aggregated_components == ["client/ctrl/MainCtrl.java"]
    assert [sb.rel_path for sb in ui.source_blocks] == ["client/views/MainView.fxml", "client/ctrl/MainCtrl.java"]
    assert ui.source_blocks[0].lang == "xml"
    assert ui.source_blocks[1].lang == "java"
    assert all("TOP_SECRET" not in sn for sn in ui.raw_snippets)

    calls, unresolved = adapter.extract_network_calls_with_unresolved(str(repo), "client/views/MainView.fxml")
    assert not unresolved
    assert len(calls) == 1
    assert calls[0].method == "POST"
    assert calls[0].path == "/api/jobs/run"
    assert calls[0].api_file == "client/ctrl/MainCtrl.java"
    assert calls[0].source_line == 3
    assert calls[0].source == "manifest"

    # Sandbox escape in files[] must be caught deterministically by integrity validator
    issues = adapter.validate_entry_integrity(str(repo), "client/views/MainView.fxml")
    assert any("越界" in msg and "secret.txt" in msg for msg in issues)


def test_manifest_adapter_schema_validation_and_drift_detection(tmp_path: Path):
    """Invalid manifests fail fast; missing files, out-of-range lines, and hallucinated callsites are flagged."""
    import pytest
    from case_builder.frontend import ManifestClientAdapter

    cb_dir = tmp_path / ".casebuilder"
    cb_dir.mkdir(parents=True)
    (tmp_path / "ui").mkdir()
    (tmp_path / "ui" / "Home.xaml").write_text("<Window />\n", encoding="utf-8")
    (tmp_path / "ui" / "Home.cs").write_text(
        "class Home {\n"
        "  void Init() { }\n"
        "  void Padding1() { }\n"
        "  void Padding2() { }\n"
        "  void Padding3() { }\n"
        "  void Padding4() { }\n"
        "  void LoadOrders() { client.Post(\"/orders/list\"); }\n"
        "}\n",
        encoding="utf-8",
    )

    # Unsupported version fails fast
    (cb_dir / "entries.json").write_text(json.dumps({"version": 99, "entries": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="version"):
        ManifestClientAdapter().discover_entries(str(tmp_path))

    # Duplicate component_path fails fast
    (cb_dir / "entries.json").write_text(
        json.dumps({
            "version": 2,
            "entries": [
                {"entry_id": "a", "entry_title": "A", "route_path": "/a", "component_path": "ui/Home.xaml", "sections": [{"section_id": "main", "files": ["ui/Home.xaml"]}]},
                {"entry_id": "b", "entry_title": "B", "route_path": "/b", "component_path": "ui/Home.xaml", "sections": [{"section_id": "main", "files": ["ui/Home.xaml"]}]},
            ],
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="重复 component_path"):
        ManifestClientAdapter().discover_entries(str(tmp_path))

    # Drift detection: missing file + out-of-range line + hallucinated line
    (cb_dir / "entries.json").write_text(
        json.dumps({
            "version": 2,
            "entries": [
                {
                    "entry_id": "home",
                    "entry_title": "首页",
                    "route_path": "/home",
                    "component_path": "ui/Home.xaml",
                    "sections": [{
                        "section_id": "main",
                        "title": "首页",
                        "files": ["ui/Home.xaml", "ui/Home.cs", "ui/Missing.cs"],
                        "endpoints": [
                            {"method": "POST", "path": "/orders/list", "callee_name": "LoadOrders", "api_file": "ui/Home.cs", "source_line": 7},
                            {"method": "POST", "path": "/orders/oob", "callee_name": "Oob", "api_file": "ui/Home.cs", "source_line": 99},
                            {"method": "POST", "path": "/orders/fake", "callee_name": "FakeCall", "api_file": "ui/Home.cs", "source_line": 2},
                        ],
                    }],
                }
            ],
        }),
        encoding="utf-8",
    )
    issues = ManifestClientAdapter().validate_entry_integrity(str(tmp_path), "ui/Home.xaml")
    assert any("Missing.cs" in msg and "不存在" in msg for msg in issues)
    assert any("行号越界" in msg and "99" in msg for msg in issues)
    assert any("未匹配到符号或路径片段" in msg and "/orders/fake" in msg for msg in issues)
    assert not any("/orders/list" in msg for msg in issues)


def test_non_web_ui_markup_anchors_and_fence_language():
    """CodeAnchor parses common non-Web UI markup extensions and maps Markdown fence languages."""
    from case_builder.languages import fence_language_for_path
    from case_builder.entities import CodeAnchor

    for rel, expected_lang in (
        ("tool/views/DownView.fxml", "xml"),
        ("app/Views/MainWindow.xaml", "xml"),
        ("qt/views/Dashboard.qml", "qml"),
        ("qt/forms/Dialog.ui", "xml"),
        ("ios/Views/Login.xib", "xml"),
        ("miniapp/pages/index.wxml", "xml"),
        ("miniapp/pages/index.axml", "xml"),
    ):
        refs = CodeAnchor.references(f"{rel}:12-20")
        assert len(refs) == 1, f"Failed to parse anchor for {rel}"
        assert refs[0].file == rel
        assert refs[0].line_start == 12 and refs[0].line_end == 20
        assert fence_language_for_path(rel) == expected_lang


def test_manifest_adapter_no_premature_load_truncation(tmp_path: Path):
    """extract_ui_rules preserves all section files untruncated at load time so per-Task projection owns 24K budgeting."""
    from case_builder.config import ProjectConfig
    from case_builder.frontend import ManifestClientAdapter

    (tmp_path / ".casebuilder").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "Main.fxml").write_text("<VBox>\n" + "  <Label text='line'/>\n" * 60 + "</VBox>\n", encoding="utf-8")
    extra_files = []
    for i in range(17):
        rel = f"src/Comp{i:02d}.java"
        (tmp_path / rel).write_text(f"class Comp{i:02d} {{\n" + f"  String f{i} = \"{'x' * 80}\";\n" * 45 + "}\n", encoding="utf-8")
        extra_files.append(rel)

    (tmp_path / ".casebuilder" / "entries.json").write_text(
        json.dumps({
            "version": 2,
            "entries": [{
                "entry_id": "heavy",
                "entry_title": "重型桌面页",
                "route_path": "/heavy",
                "component_path": "src/Main.fxml",
                "sections": [{
                    "section_id": "main",
                    "title": "主视图",
                    "files": ["src/Main.fxml", *extra_files],
                }],
            }],
        }),
        encoding="utf-8",
    )

    cfg = ProjectConfig.model_validate({"backend_slicing": {"max_single_snippet_chars": 200}})
    adapter = ManifestClientAdapter().with_dialect_profile(cfg)
    ui = adapter.extract_ui_rules(str(tmp_path), "src/Main.fxml")

    assert len(ui.aggregated_components) == 17
    assert len(ui.source_blocks) == 18
    assert all(sb.truncated is False for sb in ui.source_blocks)
    assert all(sb.end_line >= 46 for sb in ui.source_blocks)


def test_manifest_integrity_short_token_snake_const_and_missing_api_file(tmp_path: Path):
    """validate_entry_integrity enforces word boundaries on short tokens, matches SNAKE_CASE constants, and flags missing api_file."""
    from case_builder.frontend import ManifestClientAdapter

    (tmp_path / ".casebuilder").mkdir()
    (tmp_path / "ui").mkdir()
    (tmp_path / "ui" / "View.fxml").write_text("<VBox />\n", encoding="utf-8")
    (tmp_path / "ui" / "Ctrl.java").write_text(
        "class Ctrl {\n"
        "  void renderWindow() { /* todo: valid check */ }\n"
        "  void pad1() {}\n"
        "  void pad2() {}\n"
        "  void pad3() {}\n"
        "  void pad4() {}\n"
        "  void fetchItem() { http.post(ApiConst.GET_BID_ITEM); }\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / ".casebuilder" / "entries.json").write_text(
        json.dumps({
            "version": 2,
            "entries": [{
                "entry_id": "check",
                "entry_title": "校验测试",
                "route_path": "/check",
                "component_path": "ui/View.fxml",
                "sections": [{
                    "section_id": "main",
                    "title": "主视图",
                    "files": ["ui/View.fxml", "ui/Ctrl.java"],
                    "endpoints": [
                        # Short tail 'id' / 'do' must NOT falsely match 'void'/'valid'/'window'/'todo' on line 2
                        {"method": "GET", "path": "/api/order/id", "api_file": "ui/Ctrl.java", "source_line": 2},
                        {"method": "POST", "path": "/api/job/do", "api_file": "ui/Ctrl.java", "source_line": 2},
                        # SNAKE_CASE constant GET_BID_ITEM must match /item/getBidItem on line 7 without false positive
                        {"method": "POST", "path": "/item/getBidItem", "api_file": "ui/Ctrl.java", "source_line": 7},
                        # source_line > 0 without api_file must be flagged
                        {"method": "POST", "path": "/item/orphan", "source_line": 10},
                    ],
                }],
            }],
        }),
        encoding="utf-8",
    )

    issues = ManifestClientAdapter().validate_entry_integrity(str(tmp_path), "ui/View.fxml")
    assert any("/api/order/id" in msg for msg in issues)
    assert any("/api/job/do" in msg for msg in issues)
    assert any("/item/orphan" in msg and "缺少 api_file" in msg for msg in issues)
    assert not any("/item/getBidItem" in msg for msg in issues)


def test_ui_markup_active_commented_container_ternary_and_widget_pruning():
    """Shared ui_markup extracts active/commented buttons, containers, ternary/prop labels, FXML buttons, and prunes widget private popups."""
    from case_builder.frontend.ui_markup import (
        extract_markup_actions,
        extract_permission_codes_from_markup,
        extract_script_prop_defaults,
        strip_html_comments,
    )

    tpl = (
        "<div class='page'>\n"
        "  <!-- <x-button @click='oldDel'>批量删除</x-button> -->\n"
        "  <x-button v-auth=\"'item_add'\" @click='add'>新建</x-button>\n"
        "  <x-button v-auth=\"''\" @click='noop'>空权限</x-button>\n"
        "  <x-dialog title='导入弹窗'>\n"
        "    <template #btns>\n"
        "      <x-button @click='confirm'>确定</x-button>\n"
        "    </template>\n"
        "  </x-dialog>\n"
        "  <x-button @click='toggle'>{{ expanded ? '收起' : '更多' }}</x-button>\n"
        "</div>\n"
    )
    stripped = strip_html_comments(tpl)
    assert stripped.count("\n") == tpl.count("\n")

    actions = extract_markup_actions(tpl, rel_path="src/Demo.vue", line_offset=1)
    active = [a for a in actions if a.status == "active"]
    commented = [a for a in actions if a.status == "commented"]
    assert [a.name for a in active] == ["新建", "空权限", "确定", "收起/更多"]
    assert active[0].permission == "item_add" and active[0].source_line == 3
    assert active[1].permission == ""
    assert active[2].container == "导入弹窗 > btns"
    assert [a.name for a in commented] == ["批量删除"] and commented[0].source_line == 2
    assert extract_permission_codes_from_markup(tpl) == ["item_add"]

    # Reusable widget: prop defaults + :show-file-list kept, :show.sync popup & v-if=false branch pruned
    widget_script = "export default { props: { btnText: { type: String, default: '上传文件' }, showExtra: { type: Boolean, default: false } } }"
    defaults = extract_script_prop_defaults(widget_script)
    assert defaults == {"btnText": "上传文件", "showExtra": False}
    widget_tpl = (
        "<div>\n"
        "  <upload-box :show-file-list='true'><x-button>{{ btnText }}</x-button></upload-box>\n"
        "  <x-button v-if='showExtra'>隐藏分支</x-button>\n"
        "  <x-dialog :show.sync='innerDlg'><x-button>私有弹窗确认</x-button></x-dialog>\n"
        "</div>\n"
    )
    w_actions = extract_markup_actions(
        widget_tpl, rel_path="src/Upload.vue", origin="widget", widget_tag="my-upload", prop_env=defaults
    )
    assert [a.name for a in w_actions] == ["上传文件"]

    # Desktop FXML self-closing button
    fxml = '<VBox><Button text="查 询" onAction="#onQuery" /><Button text="重 置" /></VBox>'
    fx_actions = extract_markup_actions(fxml, rel_path="ui/List.fxml")
    assert [(a.name, a.handler) for a in fx_actions] == [("查 询", "#onQuery"), ("重 置", "")]


def test_vue_adapter_dead_import_pruning_global_widgets_and_custom_perm_directives(tmp_path: Path):
    """VueAdapter prunes commented-out child imports, extracts global widget buttons without inlining source, and honors custom permission_directives."""
    from case_builder.config import ProjectConfig, UIExtractionSection
    from case_builder.frontend import VueAdapter

    (tmp_path / "src" / "components").mkdir(parents=True)
    (tmp_path / "src" / "views" / "components").mkdir(parents=True)
    (tmp_path / "src" / "components" / "index.js").write_text(
        "import MySearch from './MySearch.vue'\nexport default { install(Vue) { Vue.component('my-search', MySearch) } }\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "components" / "MySearch.vue").write_text(
        "<template><div>"
        "<x-button @click='onQuery'>查询</x-button>"
        "<x-button @click='onReset'>重置</x-button>"
        "<x-dialog :show.sync='cfgOpen'><x-button>私有配置</x-button></x-dialog>"
        "</div></template>\n"
        "<script>export default { name: 'MySearch' }</script>\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "components" / "ActiveChild.vue").write_text(
        "<template><x-button v-my-perm=\"'child_run'\" @click='run'>执行子操作</x-button></template>\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "components" / "DeadChild.vue").write_text(
        "<template><x-button @click='ghost'>幽灵按钮</x-button></template>\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "Demo.vue").write_text(
        "<template><div>\n"
        "  <x-dialog title='导入工程数据'><my-search /></x-dialog>\n"
        "  <active-child />\n"
        "  <!-- <dead-child /> -->\n"
        "  <x-button v-my-perm=\"'demo_add'\" @click='add'>新建</x-button>\n"
        "</div></template>\n"
        "<script>\n"
        "import ActiveChild from './components/ActiveChild.vue'\n"
        "import DeadChild from './components/DeadChild.vue'\n"
        "export default { components: { ActiveChild, DeadChild } }\n"
        "</script>\n",
        encoding="utf-8",
    )

    cfg = ProjectConfig(ui_extraction=UIExtractionSection(permission_directives=["v-my-perm"]))
    rules = VueAdapter(dialect_profile=cfg).extract_ui_rules(str(tmp_path), "src/views/Demo.vue")
    active_names = [a.name for a in rules.actions if a.status == "active"]
    assert "新建" in active_names
    assert "执行子操作" in active_names
    assert "查询" in active_names and "重置" in active_names
    query_act = next(a for a in rules.actions if a.name == "查询")
    assert query_act.container == "导入工程数据"
    assert "幽灵按钮" not in active_names
    assert "私有配置" not in active_names
    assert set(rules.permissions) >= {"demo_add", "child_run"}
    assert any(wr["tag"] == "my-search" for wr in rules.widget_refs)
    # Global widget & dead child source must NOT be inlined into raw_snippets or aggregated_components
    assert "DeadChild.vue" not in " ".join(rules.aggregated_components)
    assert not any("MySearch.vue" in sn for sn in rules.raw_snippets)
    assert not any("### 组件模板 (DeadChild.vue)" in sn for sn in rules.raw_snippets)


def test_generic_adapter_tsx_dead_import_pruning_and_jsx_buttons(tmp_path: Path):
    """GenericClientAdapter prunes commented JSX imports and extracts TSX buttons via Tree-sitter AST."""
    from case_builder.frontend import GenericClientAdapter

    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "src" / "pages" / "DeadPanel.tsx").write_text(
        "export function DeadPanel() { return <button onClick={ghost}>死组件按钮</button>; }\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "pages" / "UsersPage.tsx").write_text(
        "import { DeadPanel } from './DeadPanel';\n"
        "export function UsersPage({ active }: { active: boolean }) {\n"
        "  return (\n"
        "    <div>\n"
        "      {/* <DeadPanel /> */}\n"
        "      <button onClick={onCreate}>新建用户</button>\n"
        "      <PrimaryButton title={active ? '禁用' : '启用'} onClick={onToggle} />\n"
        "    </div>\n"
        "  );\n"
        "}\n",
        encoding="utf-8",
    )

    rules = GenericClientAdapter().extract_ui_rules(str(tmp_path), "src/pages/UsersPage.tsx")
    names = [a.name for a in rules.actions if a.status == "active"]
    assert "新建用户" in names
    assert "禁用/启用" in names
    assert "死组件按钮" not in names


def test_manifest_adapter_uses_only_declared_section_actions(tmp_path: Path):
    """ManifestClientAdapter trusts declared section.actions strictly and does NOT fall back to heuristic ui_markup scanning."""
    from case_builder.frontend import ManifestClientAdapter

    (tmp_path / ".casebuilder").mkdir()
    (tmp_path / "ui").mkdir()
    (tmp_path / "ui" / "Main.fxml").write_text(
        '<HBox><Button text="上传文件夹" onAction="#onUpload" /><Button text="返 回" /></HBox>\n',
        encoding="utf-8",
    )
    (tmp_path / ".casebuilder" / "entries.json").write_text(
        json.dumps({
            "version": 2,
            "entries": [{
                "entry_id": "upload",
                "entry_title": "传输管理",
                "route_path": "/upload",
                "component_path": "ui/Main.fxml",
                "sections": [{
                    "section_id": "main",
                    "title": "主视图",
                    "files": ["ui/Main.fxml"],
                    "actions": [],
                    "endpoints": [],
                }],
            }],
        }),
        encoding="utf-8",
    )
    rules = ManifestClientAdapter().extract_ui_rules(str(tmp_path), "ui/Main.fxml")
    assert rules.actions == []


def test_ui_markup_void_html_tags_do_not_hide_sibling_widget_buttons():
    """Unclosed HTML void elements (e.g. <input v-if='showFilter'>) must not pollute widget hidden stack onto sibling buttons."""
    from case_builder.frontend import ui_markup

    tpl = (
        "<div>\n"
        '  <input v-if="showFilter" type="text">\n'
        '  <img v-if="showIcon" src="a.png">\n'
        '  <button @click="onSearch">查询</button>\n'
        '  <button @click="onReset">重置</button>\n'
        "</div>\n"
    )
    actions = ui_markup.extract_markup_actions(
        tpl, rel_path="src/SearchBar.vue", line_offset=1, origin="widget",
        widget_tag="search-bar", prop_env={"showFilter": False, "showIcon": False},
    )
    assert [a.name for a in actions] == ["查询", "重置"]


def test_generic_adapter_preserves_sfc_template_only_imports_and_dedups_required(tmp_path: Path):
    """GenericClientAdapter keeps <script setup> imports referenced only in <template> and deduplicates required rules."""
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "src" / "api").mkdir(parents=True)
    (tmp_path / "src" / "pages" / "ChildModal.vue").write_text(
        "<template><button @click='ok'>子弹窗确认</button></template>\n", encoding="utf-8",
    )
    (tmp_path / "src" / "api" / "orderApi.ts").write_text(
        "import axios from 'axios';\nexport const saveOrder = () => axios.post('/api/order/save');\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "pages" / "OrderPage.vue").write_text(
        "<template>\n"
        "  <div>\n"
        "    <child-modal />\n"
        "    <button @click='saveOrder'>保存</button>\n"
        "  </div>\n"
        "</template>\n"
        "<script setup lang='ts'>\n"
        "import ChildModal from './ChildModal.vue';\n"
        "import { saveOrder } from '../api/orderApi';\n"
        "const rules = [{ required: true }, { required: true }, { required: true }];\n"
        "</script>\n",
        encoding="utf-8",
    )

    adapter = GenericClientAdapter()
    ui = adapter.extract_ui_rules(str(tmp_path), "src/pages/OrderPage.vue")
    assert "src/pages/ChildModal.vue" in ui.aggregated_components
    assert any(a.name == "子弹窗确认" for a in ui.actions)

    calls, _ = adapter.extract_network_calls_with_unresolved(str(tmp_path), "src/pages/OrderPage.vue")
    assert any(c.path == "/api/order/save" for c in calls)


def test_vue_adapter_custom_js_preserves_leading_blank_line_numbers(tmp_path: Path):
    """VueAdapter preserves exact 1-based line numbers for explicitly configured field_config_files and skips unconfigured custom.js."""
    from case_builder.config import ProjectConfig
    from case_builder.frontend import VueAdapter

    view_dir = tmp_path / "src" / "views" / "demo"
    view_dir.mkdir(parents=True)
    (view_dir / "index.vue").write_text(
        "<template><my-select dicCode='LEGACY_TPL_DICT' /></template><script>export default {}</script>\n",
        encoding="utf-8",
    )
    (view_dir / "custom.js").write_text(
        "\n\n\nexport const fields = [{ prop: 'name', required: true, dicCode: 'LEGACY_JS_DICT' }];\n",
        encoding="utf-8",
    )

    # Default adapter must NOT silently inline custom.js or guess legacy dicCode
    default_rules = VueAdapter().extract_ui_rules(str(tmp_path), "src/views/demo/index.vue")
    assert not any(sb.rel_path.endswith("custom.js") for sb in default_rules.source_blocks)
    assert "LEGACY_TPL_DICT" not in default_rules.referenced_dict_codes
    assert "LEGACY_JS_DICT" not in default_rules.referenced_dict_codes

    # Explicit .casebuilder.yml dialect config enables both custom.js inlining and dicCode scanning (script + template)
    cfg = ProjectConfig(ui_extraction={"field_config_files": ["custom.js"], "dict_code_arg_keys": ["dicCode"]})
    rules = VueAdapter(dialect_profile=cfg).extract_ui_rules(str(tmp_path), "src/views/demo/index.vue")
    cfg_blocks = [sb for sb in rules.source_blocks if sb.rel_path.endswith("custom.js")]
    assert len(cfg_blocks) == 1
    assert cfg_blocks[0].start_line == 4
    assert cfg_blocks[0].end_line == 4
    assert "4: export const fields" in cfg_blocks[0].rendered_snippet
    assert "LEGACY_TPL_DICT" in rules.referenced_dict_codes
    assert "LEGACY_JS_DICT" in rules.referenced_dict_codes


def test_vue_adapter_inlines_configured_field_config_files_and_dotted_dict_calls(tmp_path: Path):
    """ui_extraction.field_config_files must be inlined as source blocks, and dotted dict_call_functions must work generically."""
    from case_builder.config import ProjectConfig
    from case_builder.frontend import VueAdapter

    view_dir = tmp_path / "src" / "views" / "orders"
    view_dir.mkdir(parents=True)
    (view_dir / "index.vue").write_text(
        "<template><button v-custom-perm=\"'order:edit'\">编辑</button></template>\n"
        "<script>\n"
        "export default { created() { this.$enum.load('ORDER_STATE'); } }\n"
        "</script>\n",
        encoding="utf-8",
    )
    (view_dir / "columns.ts").write_text(
        "export const columns = [{ prop: 'status', dictCode: 'ORDER_KIND' }];\n",
        encoding="utf-8",
    )

    cfg = ProjectConfig.model_validate({
        "ui_extraction": {
            "field_config_files": ["columns.ts"],
            "dict_call_functions": ["$enum.load"],
            "permission_directives": ["v-custom-perm"],
        }
    })
    rules = VueAdapter(dialect_profile=cfg).extract_ui_rules(str(tmp_path), "src/views/orders/index.vue")
    col_blocks = [sb for sb in rules.source_blocks if sb.rel_path.endswith("columns.ts")]
    assert len(col_blocks) == 1
    assert col_blocks[0].lang == "typescript"
    assert "ORDER_KIND" in col_blocks[0].rendered_snippet
    assert "ORDER_STATE" in rules.referenced_dict_codes
    assert "ORDER_KIND" in rules.referenced_dict_codes
    assert "order:edit" in rules.permissions





