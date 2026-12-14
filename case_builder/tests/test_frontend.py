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
    assert {"generic", "vue", "vue2", "vue3"} <= set(ClientAdapterRegistry.list_supported())


def test_vue_adapter_route_boundary_dual_script_custom_js_shell_and_dead_import(tmp_path: Path):
    """P2: VueAdapter covers route boundary isolation, dual <script>, custom.js, x-page shell, and dead-import pruning."""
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

    adapter = VueAdapter()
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

