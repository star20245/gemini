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
