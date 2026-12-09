"""Tests for context layer: ProjectConfig, ProjectRule, DictCatalog, and ContextBuilder."""
from __future__ import annotations

import json
from pathlib import Path

from case_builder.config import PipelineConfig, load_project_config
from case_builder.context import (
    ContextBuilder,
    DictCatalog,
    ProjectRule,
    RuleCondition,
    format_rules_prompt,
    load_catalog,
    load_rules,
    match_rules,
)


def test_project_config_and_rules_isolation(tmp_path: Path):
    (tmp_path / ".casebuilder.yml").write_text(
        "version: 1\nrouting:\n  gateway_prefixes:\n    - /custom-gw\n",
        encoding="utf-8",
    )
    cfg, src = load_project_config(str(tmp_path))
    assert src is not None
    assert "/custom-gw" in cfg.routing.gateway_prefixes
    assert cfg.fingerprint() != ""

    rules_dir = tmp_path / ".casebuilder"
    rules_dir.mkdir()
    (rules_dir / "rules.yml").write_text(
        "- id: w_java_only\n  role: writer\n  when: { ext: ['.java'], regex: 'Transactional' }\n  text: '关注事务回滚边界'\n"
        "- id: j_scope\n  role: judge\n  when: { scope: '/orders' }\n  text: '订单状态枚举由后端控制'\n",
        encoding="utf-8",
    )
    user_dir = tmp_path / "fake_home_rules"
    user_dir.mkdir()
    (user_dir / "shared.yml").write_text(
        "- id: shared_no_cond\n  role: writer\n  text: 'should be skipped'\n"
        "- id: shared_ok\n  role: writer\n  when: { ext: ['.tsx'] }\n  text: 'React rule'\n",
        encoding="utf-8",
    )

    loaded_with_user = load_rules(str(tmp_path), include_user_rules=True, user_rules_dir=user_dir)
    ids = {r.id for r in loaded_with_user}
    assert "w_java_only" in ids and "shared_ok" in ids and "shared_no_cond" not in ids

    loaded_isolated = load_rules(str(tmp_path), include_user_rules=False, user_rules_dir=user_dir)
    assert {r.id for r in loaded_isolated} == {"w_java_only", "j_scope"}

    m_writer = match_rules(loaded_isolated, role="writer", files=["OrderService.java"], source_corpus="@Transactional void save()")
    assert [r.id for r in m_writer] == ["w_java_only"]
    assert "w_java_only" in format_rules_prompt(m_writer, role="writer")

    # Non-matching regex -> zero characters injected
    assert match_rules(loaded_isolated, role="writer", files=["OrderService.java"], source_corpus="void save()") == []


def test_catalog_static_and_snapshot_loading(tmp_path: Path):
    (tmp_path / "StatusEnum.java").write_text(
        'public enum StatusEnum { ACTIVE("1", "启用"), DISABLED("0", "停用"); }',
        encoding="utf-8",
    )
    snap = tmp_path / "context.json"
    snap.write_text(
        json.dumps({
            "dictionaries": {"ORDER_TYPE": [{"value": "A", "label": "普通订单"}]},
            "menus": [{"menu_id": "1", "menu_name": "订单中心", "children": [{"menu_id": "2", "menu_name": "订单列表", "url": "/orders"}]}],
            "roles": [{"role_name": "订单管理员", "target_menus": ["/orders"]}],
        }),
        encoding="utf-8",
    )
    cat: DictCatalog = load_catalog(str(tmp_path), context_file=str(snap))
    assert cat.get("STATUS") is not None
    assert cat.get("ORDER_TYPE") is not None
    assert cat.resolve_menu_breadcrumb("/orders") == "订单中心 > 订单列表"
    assert cat.resolve_roles_for_entry("/orders") == ["订单管理员"]


def test_context_builder_end_to_end_on_generic_repo(tmp_path: Path):
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "src" / "pages" / "OrdersPage.tsx").write_text(
        "import axios from 'axios';\nexport default function OrdersPage() { axios.post('/api/orders/create'); return null; }\n",
        encoding="utf-8",
    )
    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    entries = builder.scan_entries()
    assert len(entries) == 1
    ctx = builder.build_entry_context(entries[0])
    assert ctx.entry.route_path == "/OrdersPage"
    assert len(ctx.network_calls) == 1
    assert "/api/orders/create" in ctx.user_prompt
