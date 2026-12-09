"""Zero-LLM unit tests for v2 M1: substrate (workspace/codegraph/discovery) & deliver/schema."""
from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import List, Optional
from unittest.mock import patch

import pytest
from pydantic import BaseModel, ValidationError

from code2req.deliver.schema import (
    AssetPatch,
    BusinessRule,
    CodeAnchor,
    FeatureAsset,
    SemanticAuditOutput,
    TestCase,
    TestCaseBatch,
    apply_patch,
    format_validation_error,
    parse_model_list_resilient,
    render_prompt_skeleton,
    stage1_json_schema,
)
from code2req.substrate.codegraph import CodeGraphStore, RouteInfo
from code2req.substrate.discovery import ClientDiscoverer, PathNormalizer
from code2req.substrate.workspace import (
    ENV_NO_USER_RULES,
    RepoIndex,
    format_rules_prompt,
    is_path_within,
    load_project_config,
    match_rules,
)


def test_workspace_repo_index_sandbox_and_unified_config(tmp_path: Path, monkeypatch):
    app = tmp_path / "app"
    sibling = tmp_path / "app2"
    (app / "src").mkdir(parents=True)
    sibling.mkdir()
    (app / "src" / "Demo.java").write_text("class Demo {}\n", encoding="utf-8")
    (sibling / "secret.txt").write_text("secret\n", encoding="utf-8")

    # Sibling-prefix sandbox bypass must be blocked
    assert is_path_within(app, app / "src" / "Demo.java") is True
    assert is_path_within(app, sibling / "secret.txt") is False

    idx = RepoIndex(app)
    assert [f.rel_path for f in idx.all_files(exts=(".java",))] == ["src/Demo.java"]
    h1 = idx.file_sha12("src/Demo.java")
    assert len(h1) == 12
    assert idx.read_text("src/Demo.java") == "class Demo {}\n"

    # Unified code2req.yml + user rules isolation
    user_dir = tmp_path / "user_rules"
    user_dir.mkdir()
    (user_dir / "shared.yml").write_text(
        "- id: r_shared\n"
        "  role: judge\n"
        "  when: { ext: ['.java'] }\n"
        "  text: 'shared judge rule'\n"
        "- id: r_unsafe\n"
        "  role: writer\n"
        "  text: 'missing ext/regex must be skipped in shared layer'\n",
        encoding="utf-8",
    )
    (app / "code2req.yml").write_text(
        "framework: generic\n"
        "routing:\n"
        "  strip_prefixes: ['/prod-api']\n"
        "rules:\n"
        "  - id: r_proj\n"
        "    role: writer\n"
        "    when: { ext: ['.java'], regex: 'class Demo' }\n"
        "    text: 'project writer rule'\n",
        encoding="utf-8",
    )

    monkeypatch.delenv(ENV_NO_USER_RULES, raising=False)
    cfg = load_project_config(app, user_rules_dir=user_dir)
    assert cfg.routing.strip_prefixes == ["/prod-api"]
    assert {r.id for r in cfg.rules} == {"r_shared", "r_proj"}

    monkeypatch.setenv(ENV_NO_USER_RULES, "1")
    cfg_iso = load_project_config(app, user_rules_dir=user_dir)
    assert {r.id for r in cfg_iso.rules} == {"r_proj"}

    matched = match_rules(cfg.rules, role="writer", files=["src/Demo.java"], source_corpus="class Demo {}")
    assert [r.id for r in matched] == ["r_proj"]
    assert "r_proj" in format_rules_prompt(matched, role="writer")
    assert match_rules(cfg.rules, role="writer", files=["src/main.rs"], source_corpus="fn main(){}") == []


def test_codegraph_readonly_nested_context_routes_cross_tier_and_cte_slicing(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "Ctrl.java").write_text("class Ctrl {\n  void save() {\n    svc.check();\n  }\n}\n", encoding="utf-8")
    (tmp_path / "src" / "Svc.java").write_text("class Svc {\n  void check() {\n    if (x < 0) throw new RuntimeException();\n  }\n}\n", encoding="utf-8")
    (tmp_path / "src" / "cmd.rs").write_text("pub fn create_key() -> &'static str {\n  \"ok\"\n}\n", encoding="utf-8")

    cg = tmp_path / ".codegraph"
    cg.mkdir()
    db = cg / "codegraph.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("r1", "route", "POST /sys/user/save", "POST /sys/user/save", "src/Ctrl.java", "java", 2, 4),
            ("s1", "method", "check", "Svc.check", "src/Svc.java", "java", 2, 4),
            ("fe1", "function", "onCreate", "onCreate", "src/pages/Keys.tsx", "typescript", 1, 5),
            ("rs1", "function", "create_key", "cmd::create_key", "src/cmd.rs", "rust", 1, 3),
        ],
    )
    conn.executemany(
        "INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)",
        [
            ("r1", "s1", "calls", None),
            ("fe1", "rs1", "calls", json.dumps({"tier": "client→server", "protocol": "IPC", "channel": "create_key"})),
        ],
    )
    conn.commit()
    conn.close()

    store = CodeGraphStore(tmp_path)
    with patch("code2req.substrate.codegraph.sqlite3.connect", wraps=sqlite3.connect) as mock_conn:
        with store as outer:
            with outer as inner:
                routes = inner.list_routes()
                assert len(routes) == 1
                assert (routes[0].method, routes[0].path) == ("POST", "/sys/user/save")

                bs = inner.slice_by_route(routes[0])
                assert [n.name for n in bs.call_tree] == ["POST /sys/user/save", "check"]
                assert "throw new RuntimeException" in bs.call_tree[1].code_snippet

                ct = inner.discover_cross_tier_targets(["src/pages/Keys.tsx"])
                assert len(ct) == 1
                assert ct[0].protocol == "IPC" and ct[0].channel == "create_key"
                rs_slice = inner.slice_by_symbol(ct[0])
                assert rs_slice.call_tree and "create_key" in rs_slice.call_tree[0].code_snippet

                assert inner.find_enclosing_node("src/Svc.java", 3) == (2, 4)
            assert outer._conn is not None
        assert mock_conn.call_count == 1
        assert store._conn is None

    # Concurrent multi-threaded access must isolate SQLite connections per thread
    barrier = threading.Barrier(4)

    def _worker(_i: int) -> int:
        with store:
            routes_local = store.list_routes()
            barrier.wait(timeout=5)
            assert store._conn is not None
            enc = store.find_enclosing_node("src/Svc.java", 3)
            assert enc == (2, 4)
            return len(routes_local)

    with ThreadPoolExecutor(max_workers=4) as pool:
        counts = list(pool.map(_worker, range(4)))
    assert counts == [1, 1, 1, 1]


def test_discovery_aliases_suffix_guard_dedup_and_path_normalizer(tmp_path: Path):
    (tmp_path / "src" / "pages" / "users").mkdir(parents=True)
    (tmp_path / "src" / "pages" / "orders").mkdir(parents=True)
    (tmp_path / "src" / "lib" / "api").mkdir(parents=True)

    # tsconfig with JSONC comments, trailing commas, and non-empty suffix wildcard
    (tmp_path / "tsconfig.json").write_text(
        "{\n"
        "  // comment\n"
        '  "compilerOptions": {\n'
        '    "baseUrl": ".",\n'
        '    "paths": {\n'
        '      "@lib/*": ["src/lib/*",],\n'
        '      "api/*_v1": ["src/lib/api/*"]\n'
        "    },\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "lib" / "api" / "userApi.ts").write_text(
        "import axios from 'axios';\n"
        "const PREFIX = '/prod-api/v1';\n"
        "export const listUsers = () => axios.get(`${PREFIX}/users`);\n"
        "export const listUsersAlias = () => axios.get(`${PREFIX}/users`);\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "pages" / "users" / "detail.tsx").write_text(
        "import { listUsers, listUsersAlias } from '@lib/api/userApi';\n"
        "export default function UserDetail() { listUsers(); listUsersAlias(); return null; }\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "pages" / "orders" / "detail.tsx").write_text(
        "export default function OrderDetail() { return null; }\n",
        encoding="utf-8",
    )

    disc = ClientDiscoverer(str(tmp_path), framework="generic")
    # Suffix wildcard & overlap guard
    assert disc.resolve_import_path("src/pages/users/detail.tsx", "api/userApi_v1") == "src/lib/api/userApi.ts"
    assert disc.resolve_import_path("src/pages/users/detail.tsx", "api/_v1") is None

    # Unique hierarchical routes for same-named detail.tsx files
    entries = disc.discover_entries()
    routes_by_comp = {e.component_path: e.route_path for e in entries}
    assert routes_by_comp["src/pages/users/detail.tsx"] == "/users/detail"
    assert routes_by_comp["src/pages/orders/detail.tsx"] == "/orders/detail"

    # Both distinct callees preserved in network call dedup
    user_entry = next(e for e in entries if e.component_path == "src/pages/users/detail.tsx")
    ev = disc.extract_entry_evidence(user_entry)
    assert {(c.method, c.path, c.callee_name) for c in ev.network_calls} == {
        ("GET", "/prod-api/v1/users", "listUsers"),
        ("GET", "/prod-api/v1/users", "listUsersAlias"),
    }

    # PathNormalizer prefix stripping & route matching
    norm = PathNormalizer(strip_prefixes=["/prod-api"])
    be_route = RouteInfo("r1", "GET", "/v1/users", "GET /v1/users", "UserCtrl.java", "java", 1, 10)
    assert norm.match_route("GET", "/prod-api/v1/users", [be_route]) == be_route


def test_discovery_vue_auto_detect_router_dynamic_shell_and_sfc_api_tracing(tmp_path: Path):
    (tmp_path / "src" / "router").mkdir(parents=True)
    (tmp_path / "src" / "views" / "shell").mkdir(parents=True)
    (tmp_path / "src" / "views" / "detail").mkdir(parents=True)
    (tmp_path / "src" / "components" / "global").mkdir(parents=True)
    (tmp_path / "src" / "api").mkdir(parents=True)

    (tmp_path / "package.json").write_text('{"dependencies": {"vue": "^3.4.0"}}\n', encoding="utf-8")
    (tmp_path / "src" / "api" / "user.js").write_text(
        "import request from '@/utils/request';\n"
        "const PREFIX = '/sys/user';\n"
        "export const fetchUsers = (p) => request({ url: `${PREFIX}/list`, method: 'get', params: p });\n"
        "export const saveUser = (d) => request({ url: PREFIX + '/save', method: 'post', data: d });\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "detail" / "index.vue").write_text(
        "<template><button v-hasPermi=\"'sys:user:list'\">查询</button></template>\n"
        "<script setup>\n"
        "import { fetchUsers, saveUser } from '@/api/user';\n"
        "fetchUsers({}); saveUser({});\n"
        "</script>\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "components" / "global" / "index.js").write_text(
        "import userDetail from '@/views/detail/index.vue';\n"
        "const comps = { userDetail };\n"
        "export default { install(Vue) { Object.keys(comps).forEach(k => Vue.component(k, comps[k])); } };\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "shell" / "index.vue").write_text(
        '<template><div><component is="userDetail"></component></div></template>\n'
        "<script>export default {}</script>\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "router" / "index.js").write_text(
        "export default [\n"
        "  { path: '/sys/user', meta: { title: '用户管理' }, component: () => import('@/views/shell/index.vue') }\n"
        "];\n",
        encoding="utf-8",
    )

    disc = ClientDiscoverer(str(tmp_path), framework="auto")
    assert disc.framework == "vue"
    entries = disc.discover_entries()
    assert len(entries) == 1
    assert entries[0].route_path == "/sys/user"
    assert entries[0].entry_title == "用户管理"

    ev = disc.extract_entry_evidence(entries[0])
    assert "src/views/detail/index.vue" in ev.aggregated_components
    assert {(c.method, c.path, c.callee_name) for c in ev.network_calls} == {
        ("GET", "/sys/user/list", "fetchUsers"),
        ("POST", "/sys/user/save", "saveUser"),
    }
    assert ev.permissions == ["sys:user:list"]


def test_schema_canonical_asset_patch_guard_and_optional_list_unwrap():
    # Comma & semicolon multi-anchor parsing
    anchors = CodeAnchor.parse_all("src/A.vue:10-15,25-30; src/Svc.java:40-50 (save)")
    assert len(anchors) == 3
    assert (anchors[0].file, anchors[0].line_start, anchors[0].line_end) == ("src/A.vue", 10, 15)
    assert (anchors[1].file, anchors[1].line_start, anchors[1].line_end) == ("src/A.vue", 25, 30)
    assert (anchors[2].file, anchors[2].line_start, anchors[2].symbol) == ("src/Svc.java", 40, "save")

    # Stage 1 derived JSON Schema hides internal / Stage-2 fields
    s1_schema = stage1_json_schema()
    assert "test_cases" not in s1_schema["properties"]
    assert "metadata" not in s1_schema["properties"]
    assert "business_rules" in s1_schema["properties"]
    assert "case_id" in render_prompt_skeleton(TestCaseBatch)

    # LLM semantic verdict schema must never expose internal degraded/omitted flags
    sem_schema_txt = json.dumps(SemanticAuditOutput.model_json_schema(), ensure_ascii=False)
    assert '"degraded"' not in sem_schema_txt
    assert '"omitted"' not in sem_schema_txt

    # Incremental patch updates rule and marks changed_rule_ids
    asset = FeatureAsset(
        feature_name="用户管理",
        menu_path="/sys/user",
        business_rules=[
            BusinessRule(rule_id="BR_001", code_anchor="Svc.java:10", description="长度不超过201")
        ],
    )
    merged, changed, body_changed = apply_patch(
        asset,
        AssetPatch(
            upsert_business_rules=[
                BusinessRule(rule_id="BR_001", code_anchor="Svc.java:10-12", description="长度不超过200")
            ]
        ),
    )
    assert changed == {"BR_001"}
    assert body_changed is False
    assert merged.business_rules[0].description == "长度不超过200"

    # Compact ValidationError diagnostics surface unexpected keys, including under Optional[List[SubModel]]
    class _OptionalListContainer(BaseModel):
        items: Optional[List[TestCase]] = None

    bad_payload = {"items": [{"case_name": "误写键", "scope": "全部"}]}
    with pytest.raises(ValidationError) as exc_info:
        _OptionalListContainer.model_validate(bad_payload)

    msg = format_validation_error(exc_info.value, raw_data=bad_payload, root_model=_OptionalListContainer)
    assert "items[0]" in msg
    assert "case_name" in msg
    assert "scope" in msg
    assert "https://errors.pydantic.dev" not in msg

    parsed = parse_model_list_resilient(
        [
            {"case_name": "bad"},
            {
                "case_id": "TC_001", "type": "POSITIVE", "title": "t",
                "pre_condition": "p", "input_and_steps": "s", "expected_ui": "u", "expected_db": "d",
            },
        ],
        TestCase,
        field_name="test_cases",
    )
    assert parsed.invalid_count == 1
    assert len(parsed.valid_items) == 1
    assert "case_name" in parsed.errors[0]
