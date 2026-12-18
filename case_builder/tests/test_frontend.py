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


def test_vue_adapter_default_import_member_refs_and_ast_local_config(tmp_path: Path):
    """Default-imported API member references without `(` (e.g. ternary/callback) are resolved while
    commented-out calls are ignored; AST-imported local non-API `./*.js` configs attach automatically
    without filename hardcoding, excluding local API modules and parent `../` escapes."""
    from case_builder.frontend import VueAdapter

    (tmp_path / "src" / "api").mkdir(parents=True)
    (tmp_path / "src" / "views" / "item" / "sub").mkdir(parents=True)

    (tmp_path / "src" / "api" / "itemApi.js").write_text(
        "import request from '@/utils/request';\n"
        "export default {\n"
        "  save(data) { return request.post('/api/item/save', data); },\n"
        "  update(data) { return request.post('/api/item/update', data); },\n"
        "  oldDelete(id) { return request.post('/api/item/oldDelete', id); },\n"
        "  unused(id) { return request.post('/api/item/unused', id); },\n"
        "};\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "item" / "localApi.js").write_text(
        "import request from '@/utils/request';\n"
        "export const ping = () => request.post('/api/item/ping');\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "item" / "remote.js").write_text(
        "import request from '@/utils/request';\n"
        "export const fetchRemote = () => request.get('/api/item/remote');\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "item" / "serviceColumns.ts").write_text(
        "export const svcCols = [{ prop: 'svc', label: '服务项' }];\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "item" / "requestFormRules.ts").write_text(
        "export const reqRules = { name: [{ required: true }] };\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "item" / "capitalConfig.js").write_text(
        "export const capCfg = [{ prop: 'cap', label: '资本金' }];\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "item" / "deadConfig.js").write_text(
        "export const neverUsed = [{ prop: 'x', label: '死导入' }];\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "item" / "config.js").write_text(
        "\nexport const tableCol = [{ prop: 'name', label: '名称', dictCode: 'ITEM_STATUS' }];\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "item" / "sub" / "columns.ts").write_text(
        "export const extraCols = [{ prop: 'code', label: '编码' }];\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "item" / "unimported.js").write_text(
        "export const dead = 1;\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "shared.js").write_text(
        "export const sharedUtil = () => {};\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "item" / "index.vue").write_text(
        "<template><!-- itemApi.oldDelete() --><button @click='submit'>保存</button></template>\n"
        "<script>\n"
        "import itemApi from '@/api/itemApi'\n"
        "import { tableCol } from './config'\n"
        "import { extraCols } from './sub/columns'\n"
        "import { svcCols } from './serviceColumns'\n"
        "import { reqRules } from './requestFormRules'\n"
        "import { capCfg } from './capitalConfig'\n"
        "import {\n  // }\n  neverUsed,\n} from './deadConfig'\n"
        "import { ping } from './localApi'\n"
        "import { fetchRemote } from './remote'\n"
        "import { sharedUtil } from '../shared'\n"
        "import { sharedUtil as esc } from './../shared'\n"
        "export default {\n"
        "  data() { return { tableCol, extraCols, svcCols, reqRules, capCfg, isEdit: false } },\n"
        "  methods: {\n"
        "    submit(payload) {\n"
        "      // itemApi.oldDelete(1)\n"
        "      this.itemApi.unused(99);\n"
        "      const fn = this.isEdit ? itemApi.update : itemApi.save;\n"
        "      return fn(payload) || ping() || fetchRemote() || sharedUtil() || esc();\n"
        "    }\n"
        "  }\n"
        "}\n"
        "</script>\n",
        encoding="utf-8",
    )

    adapter = VueAdapter()
    calls, _ = adapter.extract_network_calls_with_unresolved(str(tmp_path), "src/views/item/index.vue")
    paths = {c.path for c in calls}
    assert "/api/item/save" in paths
    assert "/api/item/update" in paths
    assert "/api/item/oldDelete" not in paths
    assert "/api/item/unused" not in paths

    ui = adapter.extract_ui_rules(str(tmp_path), "src/views/item/index.vue")
    block_paths = {b.rel_path for b in ui.source_blocks}
    assert "src/views/item/config.js" in block_paths
    assert "src/views/item/sub/columns.ts" in block_paths
    assert "src/views/item/serviceColumns.ts" in block_paths
    assert "src/views/item/requestFormRules.ts" in block_paths
    assert "src/views/item/capitalConfig.js" in block_paths
    assert "src/views/item/localApi.js" not in block_paths
    assert "src/views/item/remote.js" not in block_paths
    assert "src/views/item/deadConfig.js" not in block_paths
    assert "src/views/item/unimported.js" not in block_paths
    assert "src/views/shared.js" not in block_paths
    cfg_block = next(b for b in ui.source_blocks if b.rel_path == "src/views/item/config.js")
    assert cfg_block.start_line == 2
    assert "ITEM_STATUS" in ui.referenced_dict_codes

    # Shared companion config budget (15,000 chars) bounds snippet expansion across many large modules.
    big_dir = tmp_path / "src" / "views" / "many"
    big_dir.mkdir(parents=True)
    imports = []
    names = []
    for idx in range(5):
        (big_dir / f"cfg{idx}.js").write_text(
            f"export const c{idx} = [\n" + "".join(f"  'row_{j:03d}_" + "x" * 80 + "',\n" for j in range(60)) + "];\n",
            encoding="utf-8",
        )
        imports.append(f"import {{ c{idx} }} from './cfg{idx}'")
        names.append(f"c{idx}")
    (big_dir / "index.vue").write_text(
        "<template><div /></template>\n<script>\n"
        + "\n".join(imports)
        + f"\nexport default {{ data() {{ return {{ {', '.join(names)} }} }} }}\n</script>\n",
        encoding="utf-8",
    )
    big_ui = adapter.extract_ui_rules(str(tmp_path), "src/views/many/index.vue")
    cfg_blocks = [b for b in big_ui.source_blocks if b.title == "配置文件"]
    assert 1 <= len(cfg_blocks) <= 4
    assert sum(len(s) for s in big_ui.raw_snippets if "配置文件" in s) <= 18000

    # Explicit field_config_files takes priority over large imported scripts when rem_cfg is tight.
    from case_builder.config import ProjectConfig, UIExtractionSection

    (big_dir / "explicit.js").write_text("export const pinned = [{ label: '显式配置' }];\n", encoding="utf-8")
    prio_adapter = VueAdapter()
    prio_adapter.dialect_profile = ProjectConfig(
        ui_extraction=UIExtractionSection(field_config_files=["explicit.js"])
    )
    prio_ui = prio_adapter.extract_ui_rules(str(tmp_path), "src/views/many/index.vue")
    prio_cfgs = [b.rel_path for b in prio_ui.source_blocks if b.title == "配置文件"]
    assert prio_cfgs[0] == "src/views/many/explicit.js"
