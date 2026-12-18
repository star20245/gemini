"""Tests for manifest pre-compilation protocol extensions (widget_refs, actions, permissions, drift gate)."""
from __future__ import annotations

import json
from pathlib import Path

from case_builder.config import PipelineConfig
from case_builder.context.builder import ContextBuilder
from case_builder.context.formatter import SliceFormatter
from case_builder.context.models import EntryContext
from case_builder.frontend import ClientEntry, ManifestClientAdapter, UIActionSpec, UIRules
from case_builder.workspace import BackendSlice


def test_manifest_declared_actions_widgets_permissions_and_drift_gate(tmp_path: Path):
    """Declared actions override markup heuristic, widget_refs stay un-inlined with summary, and drift gate validates anchors."""
    (tmp_path / ".casebuilder").mkdir()
    (tmp_path / "src" / "views").mkdir(parents=True)
    (tmp_path / "src" / "components").mkdir(parents=True)

    (tmp_path / "src" / "views" / "Catalog.vue").write_text(
        "<template>\n"
        "  <div>\n"
        "    <more-menu :items='moreBtns' />\n"
        "    <button @click='openCreate'>新建</button>\n"
        "    <!-- <button @click='oldDel'>批量删除</button> -->\n"
        "  </div>\n"
        "</template>\n"
        "<script>\n"
        "export default { methods: { openCreate() {}, handleVoid() {} } }\n"
        "</script>\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "views" / "columns.ts").write_text(
        "export const moreBtns = [\n"
        "  { label: '作废', cmd: 'void', perm: 'catalog_void' },\n"
        "];\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "components" / "MoreMenu.vue").write_text(
        "<template><div>SHARED_WIDGET_BODY_MUST_NOT_INLINE</div></template>\n",
        encoding="utf-8",
    )

    manifest = {
        "version": 1,
        "entries": [{
            "entry_id": "catalog",
            "entry_title": "资产目录",
            "route_path": "/catalog",
            "component_path": "src/views/Catalog.vue",
            "files": ["src/views/columns.ts"],
            "widget_refs": [{
                "tag": "more-menu",
                "rel_path": "src/components/MoreMenu.vue",
                "summary": "接收 :items 数组渲染更多下拉项，通过 @command 回传父页",
            }],
            "permissions": ["catalog_view"],
            "actions": [
                {
                    "name": "新建",
                    "container": "工具栏",
                    "handler": "openCreate",
                    "permission": "catalog_add",
                    "api_ref": "POST /catalog/create",
                    "source_file": "src/views/Catalog.vue",
                    "source_line": 4,
                    "status": "active",
                    "origin": "local",
                },
                {
                    "name": "作废",
                    "container": "操作列 > 更多",
                    "handler": "handleVoid",
                    "permission": "catalog_void",
                    "trigger_condition": "row.status == 1",
                    "source_file": "src/views/columns.ts",
                    "source_line": 2,
                    "status": "active",
                    "origin": "widget",
                    "widget_tag": "more-menu",
                },
                {
                    "name": "动态报表导出",
                    "container": "操作列 > 更多",
                    "status": "active",
                    "origin": "runtime",
                },
                {
                    "name": "批量删除",
                    "source_file": "src/views/Catalog.vue",
                    "source_line": 5,
                    "status": "commented",
                    "origin": "local",
                },
            ],
        }],
    }
    (tmp_path / ".casebuilder" / "entries.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    adapter = ManifestClientAdapter()
    ui = adapter.extract_ui_rules(str(tmp_path), "src/views/Catalog.vue")

    # 1. Declared actions used as ground truth (no duplicate heuristic extraction)
    assert [(a.name, a.status, a.origin) for a in ui.actions] == [
        ("新建", "active", "local"),
        ("作废", "active", "widget"),
        ("动态报表导出", "active", "runtime"),
        ("批量删除", "commented", "local"),
    ]
    # 2. Shared widget pointer preserved with summary, never inlined into raw_snippets
    assert len(ui.widget_refs) == 1
    assert ui.widget_refs[0]["tag"] == "more-menu"
    assert "接收 :items" in ui.widget_refs[0]["summary"]
    assert all("SHARED_WIDGET_BODY_MUST_NOT_INLINE" not in sn for sn in ui.raw_snippets)
    # 3. Permissions merge explicit list + active action permissions (excluding commented)
    assert ui.permissions == ["catalog_view", "catalog_add", "catalog_void"]
    # 4. Clean manifest passes drift gate with 0 issues (runtime action without source_file is valid)
    assert adapter.validate_entry_integrity(str(tmp_path), "src/views/Catalog.vue") == []

    # 5. Formatter renders widget summary, api_ref, and runtime marker
    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    entry = adapter.discover_entries(str(tmp_path))[0]
    ev_manifest = builder.formatter.build_evidence_manifest(entry, ui, [], [], {}, set())
    assert "`<more-menu>` -> `src/components/MoreMenu.vue`" in ev_manifest
    assert "接收 :items 数组渲染更多下拉项" in ev_manifest
    skel = SliceFormatter.format_ui_action_skeleton(ui)
    assert "接口=POST /catalog/create" in skel
    assert "来源=运行时实测" in skel

    # 6. Drift gate catches missing widget_ref, missing source_file with line, out-of-range line, and mismatched line
    bad = json.loads(json.dumps(manifest))
    bad["entries"][0]["widget_refs"].append({"tag": "ghost-w", "rel_path": "src/components/Ghost.vue"})
    bad["entries"][0]["actions"].extend([
        {"name": "无文件有行号", "source_line": 5},
        {"name": "行号越界", "source_file": "src/views/Catalog.vue", "source_line": 999},
        {"name": "幻觉按钮", "source_file": "src/views/Catalog.vue", "source_line": 9},
    ])
    (tmp_path / ".casebuilder" / "entries.json").write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
    issues = adapter.validate_entry_integrity(str(tmp_path), "src/views/Catalog.vue")
    assert any("Ghost.vue" in m and "不存在" in m for m in issues)
    assert any("无文件有行号" in m and "缺少 source_file" in m for m in issues)
    assert any("行号越界" in m and "999" in m for m in issues)
    assert any("幻觉按钮" in m and "未匹配到文案或句柄" in m for m in issues)


def test_progressive_unit_context_retains_runtime_actions_without_source_file(tmp_path: Path):
    """S2 ProgressiveProjector preserves origin='runtime' and source-less actions across unit projections."""
    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    entry = ClientEntry(entry_id="e1", entry_title="目录", route_path="/cat", component_path="src/Cat.vue")
    ui = UIRules(actions=[
        UIActionSpec(name="新建", source_file="src/Cat.vue", source_line=10, origin="local"),
        UIActionSpec(name="子弹窗保存", source_file="src/Modal.vue", source_line=5, origin="local"),
        UIActionSpec(name="运行时更多按钮", origin="runtime"),
    ])
    s1 = BackendSlice(route_id="r1", route_method="POST", route_path="/cat/list", route_name="POST /cat/list", matched=True, controller_file="CatCtrl.java", controller_line=10)
    ctx = EntryContext(
        entry=entry, ui_rules=ui, network_calls=[], backend_slices=[s1],
        anomalies=[], unresolved_api_imports={}, user_prompt="", source_corpus="",
    )
    u_ctx = builder.progressive.build_unit_context(
        ctx, unit_id="U1", unit_name="列表", route_ids=["R01"],
        frontend_files=["src/Cat.vue"], frontend_focus="列表区",
    )
    names = [a.name for a in u_ctx.ui_rules.actions]
    assert "新建" in names
    assert "运行时更多按钮" in names
    assert "子弹窗保存" not in names
