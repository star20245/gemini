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


def test_apply_feature_patch_merges_sub_use_case_fields_without_wiping():
    """Incremental PATCH on an existing SubUseCaseSpec preserves unset fields instead of overwriting with defaults."""
    from case_builder.entities import (
        ButtonLogicSpec,
        FeatureAsset,
        FeaturePatchOutput,
        PageElementSpec,
        SubUseCaseSpec,
        UseCaseFlowStep,
        apply_feature_patch,
    )

    base = FeatureAsset(
        feature_name="项目概况",
        menu_path="/proj/detail",
        sub_use_cases=[SubUseCaseSpec(
            use_case_name="文件管理弹窗",
            description="查看并维护单阶段附件清单",
            actors="已登录用户",
            post_condition="附件列表刷新",
            scene_type="LIST",
            page_elements=[PageElementSpec(element="附件表格", description="展示附件名称与上传时间")],
            buttons=[ButtonLogicSpec(name="下载", logic="按 attId 下载"), ButtonLogicSpec(name="删除", logic="删除附件")],
            case_business_rules="删除前须二次确认",
            permissions="proj_delFileById",
            flow_steps=[UseCaseFlowStep(step_no=1, actor="用户", system_behavior="打开弹窗", business_rule="BR_999")],
        )],
    )
    # Minimal patch fixing only flow_steps (model_fields_set omits all other fields)
    patch = FeaturePatchOutput.model_validate({
        "upsert_sub_use_cases": [{
            "use_case_name": "文件管理弹窗",
            "flow_steps": [{"step_no": 1, "actor": "用户", "system_behavior": "打开弹窗", "business_rule": "BR_001"}],
        }]
    })
    merged, _, body_changed = apply_feature_patch(base, patch)
    assert body_changed is True
    uc = merged.sub_use_cases[0]
    assert uc.flow_steps[0].business_rule == "BR_001"
    assert uc.description == "查看并维护单阶段附件清单"
    assert uc.actors == "已登录用户"
    assert uc.post_condition == "附件列表刷新"
    assert uc.scene_type == "LIST"
    assert [b.name for b in uc.buttons] == ["下载", "删除"]
    assert uc.case_business_rules == "删除前须二次确认"
    assert uc.permissions == "proj_delFileById"
    assert len(uc.page_elements) == 1

    # Explicit empty strings / default sentinels must not wipe existing rich string fields
    patch2 = FeaturePatchOutput.model_validate({
        "upsert_sub_use_cases": [{
            "use_case_name": "文件管理弹窗",
            "description": "",
            "permissions": "无",
            "buttons": [{"name": "下载", "logic": "导出附件"}],
        }]
    })
    merged2, _, _ = apply_feature_patch(merged, patch2)
    uc2 = merged2.sub_use_cases[0]
    assert uc2.description == "查看并维护单阶段附件清单"
    assert uc2.permissions == "proj_delFileById"
    assert [b.name for b in uc2.buttons] == ["下载"]


def test_critic_tail_structure_over_25_buttons_short_verb_and_unit_api_ref():
    """Critic blocks empty tail structure, enforces >25 buttons, prevents '下载' absorbing '批量下载', and checks unit api_ref buttons."""
    from case_builder.agent.critic import check_missing_ui_buttons, verify_asset
    from case_builder.agent.ledger import SourceLedger
    from case_builder.entities import BusinessRuleEntity, ButtonLogicSpec, FeatureAsset, SubUseCaseSpec, UseCaseFlowStep

    actions = [
        UIActionSpec(name=f"操作按钮{i:02d}", source_file="src/View.vue", source_line=i + 1)
        for i in range(28)
    ] + [
        UIActionSpec(name="下载", source_file="src/View.vue", source_line=40, api_ref="POST /att/download"),
        UIActionSpec(name="批量下载", source_file="src/View.vue", source_line=41, api_ref="POST /item/exportAll"),
        UIActionSpec(name="模板下载", source_file="src/View.vue", source_line=42, api_ref="POST /item/template"),
        UIActionSpec(name="确定", source_file="src/View.vue", source_line=43),
    ]
    export_slice = BackendSlice(
        route_id="r1", route_method="POST", route_path="/item/exportAll", route_name="POST /item/exportAll",
        matched=True, controller_file="ItemCtrl.java", controller_line=10,
    )
    ctx = EntryContext(
        entry=ClientEntry(entry_id="v", entry_title="详情", route_path="/v", component_path="src/View.vue"),
        ui_rules=UIRules(actions=actions),
        network_calls=[], backend_slices=[export_slice], anomalies=[], unresolved_api_imports={},
        user_prompt="", source_corpus="",
    )
    ledger = SourceLedger()
    ledger.register("src/View.vue", start_line=1, end_line=60)

    # 1. >25 buttons still enforced, and '下载' does NOT absorb '批量下载' or '模板下载'
    partial_asset = FeatureAsset(
        feature_name="详情", menu_path="/v",
        sub_use_cases=[SubUseCaseSpec(
            use_case_name="导出与下载", description="测试", actors="已登录用户",
            buttons=[ButtonLogicSpec(name="下载", logic="下载单文件")] + [
                ButtonLogicSpec(name=f"操作按钮{i:02d}", logic="ok") for i in range(28)
            ],
        )],
    )
    miss = check_missing_ui_buttons(partial_asset, ctx)
    assert len(miss) == 1
    assert "批量下载" in miss[0].message and "模板下载" in miss[0].message
    assert "确定" not in miss[0].message

    # 2. Unit scope catches empty tail structure + missing api_ref-bound button '批量下载'
    hollow_uc_asset = FeatureAsset(
        feature_name="详情", menu_path="/v",
        sub_use_cases=[SubUseCaseSpec(
            use_case_name="一键导出", description="", actors="已登录用户",
            flow_steps=[UseCaseFlowStep(step_no=1, actor="用户", system_behavior="点击批量下载", business_rule="BR_001")],
        )],
        business_rules=[BusinessRuleEntity(
            rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI",
            code_anchor="src/View.vue:41", description="点击批量下载触发导出",
        )],
    )
    rep = verify_asset(hollow_uc_asset, ctx, ledger, require_test_cases=False, is_unit_scope=True)
    codes = {f.code for f in rep.findings}
    assert "EMPTY_SUB_USE_CASE_STRUCTURE" in codes
    assert "MISSING_UI_BUTTON" in codes
    assert any("批量下载" in f.message for f in rep.findings if f.code == "MISSING_UI_BUTTON")


def test_manifest_snippet_budget_uses_full_total_budget_for_few_files(tmp_path: Path):
    """A manifest entry with 1 large view + 1 small config uses the full 24K total budget instead of truncating at 4000 chars."""
    (tmp_path / ".casebuilder").mkdir()
    (tmp_path / "src").mkdir()
    big_vue = "\n".join(f"  const line_{i:03d} = '{'a' * 35}';" for i in range(1, 260)) + "\n"
    cfg_js = "\n".join(f"export const col_{i:02d} = '{'b' * 40}';" for i in range(1, 72)) + "\n"
    (tmp_path / "src" / "Detail.vue").write_text(big_vue, encoding="utf-8")
    (tmp_path / "src" / "config.js").write_text(cfg_js, encoding="utf-8")
    (tmp_path / ".casebuilder" / "entries.json").write_text(
        json.dumps({
            "version": 1,
            "entries": [{
                "entry_id": "d", "entry_title": "详情", "route_path": "/d",
                "component_path": "src/Detail.vue", "files": ["src/config.js"],
            }],
        }),
        encoding="utf-8",
    )
    ui = ManifestClientAdapter().extract_ui_rules(str(tmp_path), "src/Detail.vue")
    by_rel = {sb.rel_path: sb for sb in ui.source_blocks}
    assert by_rel["src/Detail.vue"].truncated is False
    assert by_rel["src/Detail.vue"].end_line == 259
    assert by_rel["src/config.js"].truncated is False
    assert by_rel["src/config.js"].end_line == 71


def test_progressive_api_ref_scoping_and_full_container_planner_assignment(tmp_path: Path):
    """S2 excludes sibling api_ref actions from same-file units, and S1 reconcile scores full container & name bigrams."""
    from case_builder.agent.planner import ProgressivePlanner
    from case_builder.entities import BehaviorUnitPlan, PageBehaviorPlan

    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    entry = ClientEntry(entry_id="e1", entry_title="项目概况", route_path="/detail", component_path="src/Detail.vue")
    s_edit = BackendSlice(route_id="r1", route_method="POST", route_path="/proj/edit", route_name="POST /proj/edit", matched=True, controller_file="ProjCtrl.java", controller_line=10)
    s_files = BackendSlice(route_id="r2", route_method="POST", route_path="/proj/queryFiles", route_name="POST /proj/queryFiles", matched=True, controller_file="ProjCtrl.java", controller_line=30)
    ui = UIRules(actions=[
        UIActionSpec(name="编辑", container="工程列表 > 操作列", api_ref="POST /proj/edit", source_file="src/Detail.vue", source_line=10),
        UIActionSpec(name="可研估算文件列表", container="工程列表 > 阶段单元格", api_ref="POST /proj/queryFiles", source_file="src/Detail.vue", source_line=20),
        UIActionSpec(name="可研估算查看", container="工程列表 > 阶段单元格", source_file="src/Detail.vue", source_line=21),
        UIActionSpec(name="返回", container="顶部按钮栏", source_file="src/Detail.vue", source_line=5),
    ])
    ctx = EntryContext(
        entry=entry, ui_rules=ui, network_calls=[], backend_slices=[s_edit, s_files],
        anomalies=[], unresolved_api_imports={}, user_prompt="", source_corpus="",
    )
    # Unit owning /proj/edit drops /proj/queryFiles action while retaining pure UI actions
    u_ctx = builder.progressive.build_unit_context(
        ctx, unit_id="U1", unit_name="工程编辑", route_ids=["R01"],
        frontend_files=["src/Detail.vue"], frontend_focus="工程列表操作列编辑",
    )
    u_names = [a.name for a in u_ctx.ui_rules.actions]
    assert "编辑" in u_names
    assert "返回" in u_names
    assert "可研估算文件列表" not in u_names

    # Planner assigns '可研估算查看' to U2 (阶段单元格查看) instead of U1 (工程列表编辑)
    plan = PageBehaviorPlan(
        page_summary="项目概况",
        units=[
            BehaviorUnitPlan(unit_id="U1", unit_name="工程编辑闭环", route_ids=["R01"], frontend_files=["src/Detail.vue"], frontend_focus="工程列表操作列编辑"),
            BehaviorUnitPlan(unit_id="U2", unit_name="工程列表阶段文件查看", route_ids=["R02"], frontend_files=["src/Detail.vue"], frontend_focus="工程列表阶段单元格的可研估算文件列表/查看"),
        ],
    )
    rec = ProgressivePlanner.reconcile_behavior_plan(plan, ctx)
    assert rec is not None
    assert "可研估算查看" not in rec.units[0].frontend_focus
    assert "可研估算查看" in rec.units[1].frontend_focus
    # Every unconditional business action is structurally partitioned into strong action_ids
    aindex = builder.progressive.build_action_index(ctx)
    u0_names = [aindex[aid].name for aid in rec.units[0].action_ids]
    u1_names = [aindex[aid].name for aid in rec.units[1].action_ids]
    assert "编辑" in u0_names
    assert "可研估算文件列表" in u1_names
    assert "可研估算查看" in u1_names
    assert "返回" in (u0_names + u1_names)

    # Unit-level Critic enforces S1-assigned pure-UI buttons without api_ref
    from case_builder.agent.critic import verify_asset
    from case_builder.agent.ledger import SourceLedger
    from case_builder.entities import BusinessRuleEntity, ButtonLogicSpec, FeatureAsset, SubUseCaseSpec

    u2_ctx = builder.progressive.build_unit_context(
        ctx, unit_id="U2", unit_name="工程列表阶段文件查看", route_ids=["R02"],
        frontend_files=["src/Detail.vue"], frontend_focus=rec.units[1].frontend_focus,
        assigned_action_ids=rec.units[1].action_ids,
    )
    assert "可研估算查看" in u2_ctx.assigned_action_names
    assert "本单元必须覆盖的确定性操作按钮" in u2_ctx.user_prompt
    ledger = SourceLedger()
    ledger.register("src/Detail.vue", start_line=1, end_line=30)
    u2_missing_pure_ui = FeatureAsset(
        feature_name="工程列表阶段文件查看", menu_path="/detail",
        sub_use_cases=[SubUseCaseSpec(
            use_case_name="阶段文件列表", description="查看附件", actors="已登录用户",
            buttons=[ButtonLogicSpec(name="可研估算文件列表", logic="查附件")],
        )],
        business_rules=[BusinessRuleEntity(
            rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI",
            code_anchor="src/Detail.vue:20", description="点击打开附件清单",
        )],
    )
    rep_u2 = verify_asset(u2_missing_pure_ui, u2_ctx, ledger, require_test_cases=False, is_unit_scope=True)
    assert any(f.code == "MISSING_UI_BUTTON" and "可研估算查看" in f.message for f in rep_u2.findings)


def test_overloaded_unit_split_scopes_frontend_focus_and_merger_dedups_buttons():
    """Splitting an overloaded unit strips sibling-only frontend_focus clauses, and S4 deduplicates same-name buttons per UC."""
    from case_builder.agent.critic import CriticReport
    from case_builder.agent.merger import AssetMerger
    from case_builder.agent.planner import ProgressivePlanner
    from case_builder.config import ProgressivePolicy
    from case_builder.entities import BehaviorUnitPlan, ButtonLogicSpec, FeatureAsset, PageBehaviorPlan, SubUseCaseSpec

    slices = [
        BackendSlice(route_id="r1", route_method="POST", route_path="/proj/add", route_name="POST /proj/add", matched=False),
        BackendSlice(route_id="r2", route_method="POST", route_path="/proj/edit", route_name="POST /proj/edit", matched=False),
        BackendSlice(route_id="r3", route_method="POST", route_path="/proj/delete", route_name="POST /proj/delete", matched=False),
        BackendSlice(route_id="r4", route_method="POST", route_path="/item/detail", route_name="POST /item/detail", matched=True, controller_file="ItemCtrl.java", controller_line=10),
        BackendSlice(route_id="r5", route_method="POST", route_path="/item/export", route_name="POST /item/export", matched=True, controller_file="ItemCtrl.java", controller_line=50),
    ]
    ui = UIRules(actions=[
        UIActionSpec(name="新建工程", api_ref="POST /proj/add", source_file="src/Detail.vue", source_line=8),
        UIActionSpec(name="编辑", api_ref="POST /proj/edit", source_file="src/Detail.vue", source_line=71),
        UIActionSpec(name="删除", api_ref="POST /proj/delete", source_file="src/Detail.vue", source_line=72),
    ])
    ctx = EntryContext(
        entry=ClientEntry(entry_id="d", entry_title="项目概况", route_path="/detail", component_path="src/Detail.vue"),
        ui_rules=ui, network_calls=[], backend_slices=slices, anomalies=[], unresolved_api_imports={},
        user_prompt="", source_corpus="",
    )
    plan = PageBehaviorPlan(
        page_summary="项目概况",
        units=[
            BehaviorUnitPlan(
                unit_id="U1", unit_name="详情加载与工程增删改", route_ids=["R01", "R02", "R03", "R04"],
                frontend_files=["src/Detail.vue"],
                frontend_focus="页面初始化调用 detail（R04）；顶部按钮「新建工程」与操作列「编辑」「删除」对应 add/edit/delete（R01/R02/R03）",
            ),
            BehaviorUnitPlan(unit_id="U2", unit_name="导出", route_ids=["R05"], frontend_files=["src/Detail.vue"], frontend_focus="批量导出"),
        ],
    )
    rec = ProgressivePlanner.reconcile_behavior_plan(plan, ctx, policy=ProgressivePolicy(max_routes_per_unit=3))
    assert rec is not None and len(rec.units) == 3
    u_a, u_b = rec.units[0], rec.units[1]
    assert "新建工程" in u_a.frontend_focus and "detail" not in u_a.frontend_focus.split("仅覆盖本分片")[0]
    assert "detail" in u_b.frontend_focus and "新建工程" not in u_b.frontend_focus

    # S4 merger deduplicates repeated button names inside a single sub-use-case while preserving distinct logic
    u_plan = BehaviorUnitPlan(unit_id="U1", unit_name="测试", route_ids=["R01"])
    a = FeatureAsset(
        feature_name="测试", menu_path="/detail",
        sub_use_cases=[SubUseCaseSpec(
            use_case_name="工程维护",
            buttons=[
                ButtonLogicSpec(name="确定", logic="提交工程表单"),
                ButtonLogicSpec(name="取消", logic="关闭弹窗"),
                ButtonLogicSpec(name="确定", logic="关闭错误提示"),
                ButtonLogicSpec(name="取消", logic="关闭弹窗"),
            ],
        )],
    )
    merged, _ = AssetMerger.merge_unit_assets(
        EntryContext(
            entry=ctx.entry, ui_rules=UIRules(), network_calls=[], backend_slices=[],
            anomalies=[], unresolved_api_imports={}, user_prompt="", source_corpus="",
        ),
        [(u_plan, a, CriticReport(passed=True))],
        PageBehaviorPlan(page_summary="测试", units=[u_plan]),
    )
    btns = merged.sub_use_cases[0].buttons
    assert [b.name for b in btns] == ["确定", "取消"]
    assert "提交工程表单" in btns[0].logic and "关闭错误提示" in btns[0].logic
    assert btns[1].logic == "关闭弹窗"


def test_manifest_sharded_entries_directory_and_mustache_action_gate(tmp_path: Path):
    """ManifestClientAdapter merges `.casebuilder/entries/*.json` shards, enforces cross-file uniqueness, and blocks `{{...}}` action names."""
    from case_builder.frontend.manifest import has_client_manifest, resolve_manifest_paths

    (tmp_path / ".casebuilder" / "entries").mkdir(parents=True)
    (tmp_path / "src" / "views").mkdir(parents=True)
    (tmp_path / "src" / "views" / "PageA.vue").write_text(
        "<template>\n  <span @click='openFiles'>{{ row.num }}</span>\n</template>\n", encoding="utf-8"
    )
    (tmp_path / "src" / "views" / "PageB.vue").write_text(
        "<template>\n  <button @click='doSave'>保存</button>\n</template>\n", encoding="utf-8"
    )

    shard_a = tmp_path / ".casebuilder" / "entries" / "mod_a.json"
    shard_b = tmp_path / ".casebuilder" / "entries" / "mod_b.json"
    shard_a.write_text(json.dumps({
        "version": 1,
        "entries": [{
            "entry_id": "page_a", "entry_title": "模块A", "route_path": "/a",
            "component_path": "src/views/PageA.vue",
            "actions": [
                {"name": "{{ row.num }}", "handler": "openFiles", "source_file": "src/views/PageA.vue", "source_line": 2},
            ],
        }],
    }, ensure_ascii=False), encoding="utf-8")
    shard_b.write_text(json.dumps({
        "version": 1,
        "entries": [{
            "entry_id": "page_b", "entry_title": "模块B", "route_path": "/b",
            "component_path": "src/views/PageB.vue",
            "actions": [
                {"name": "保存", "handler": "doSave", "source_file": "src/views/PageB.vue", "source_line": 2},
            ],
        }],
    }, ensure_ascii=False), encoding="utf-8")

    assert has_client_manifest(str(tmp_path)) is True
    assert len(resolve_manifest_paths(str(tmp_path))) == 2
    adapter = ManifestClientAdapter()
    entries = adapter.discover_entries(str(tmp_path))
    assert [e.entry_id for e in entries] == ["page_a", "page_b"]

    # Mustache template interpolation in active action name is blocked by drift gate
    issues_a = adapter.validate_entry_integrity(str(tmp_path), "src/views/PageA.vue")
    assert any("模板插值占位符" in m for m in issues_a)
    assert adapter.validate_entry_integrity(str(tmp_path), "src/views/PageB.vue") == []

    # Replacing mustache with semantic name + real handler passes drift gate cleanly
    shard_a.write_text(json.dumps({
        "version": 1,
        "entries": [{
            "entry_id": "page_a", "entry_title": "模块A", "route_path": "/a",
            "component_path": "src/views/PageA.vue",
            "actions": [
                {"name": "文件数量弹窗", "handler": "openFiles", "source_file": "src/views/PageA.vue", "source_line": 2},
            ],
        }],
    }, ensure_ascii=False), encoding="utf-8")
    assert adapter.validate_entry_integrity(str(tmp_path), "src/views/PageA.vue") == []

    # Cross-file duplicate route_path is rejected on load
    shard_b.write_text(json.dumps({
        "version": 1,
        "entries": [{
            "entry_id": "page_b", "entry_title": "模块B", "route_path": "/a",
            "component_path": "src/views/PageB.vue",
        }],
    }, ensure_ascii=False), encoding="utf-8")
    try:
        adapter.discover_entries(str(tmp_path))
        assert False, "Expected ValueError on duplicate route_path across shards"
    except ValueError as exc:
        assert "重复 route_path" in str(exc)


def test_route_normalizer_propagates_to_planner_and_critic_and_same_name_buttons_stay_isolated(tmp_path: Path):
    """Configured PathNormalizer (prefixes/suffixes) works in planner/critic, and sibling api_ref beats same-name assigned_actions."""
    from case_builder.agent.critic import verify_asset
    from case_builder.agent.ledger import SourceLedger
    from case_builder.agent.planner import ProgressivePlanner
    from case_builder.entities import BehaviorUnitPlan, BusinessRuleEntity, ButtonLogicSpec, FeatureAsset, PageBehaviorPlan, SubUseCaseSpec
    from case_builder.workspace import PathNormalizer

    norm = PathNormalizer(global_prefixes=["/api/biz"], strip_suffixes=[".do"])
    s_proj = BackendSlice(route_id="r1", route_method="POST", route_path="/proj/delete", route_name="POST /proj/delete", matched=True, controller_file="ProjCtrl.java", controller_line=10)
    s_file = BackendSlice(route_id="r2", route_method="POST", route_path="/file/delete", route_name="POST /file/delete", matched=True, controller_file="FileCtrl.java", controller_line=10)
    ui = UIRules(actions=[
        UIActionSpec(name="删除", container="工程列表", api_ref="POST /api/biz/proj/delete.do", handler="this.deleteProj(row)", source_file="src/View.vue", source_line=10),
        UIActionSpec(name="删除", container="附件弹窗", api_ref="POST /api/biz/file/delete.do", handler="this.deleteFile(row)", source_file="src/View.vue", source_line=20),
    ])
    entry = ClientEntry(entry_id="e1", entry_title="详情", route_path="/detail", component_path="src/View.vue")
    ctx = EntryContext(
        entry=entry, ui_rules=ui, network_calls=[], backend_slices=[s_proj, s_file],
        anomalies=[], unresolved_api_imports={}, user_prompt="", source_corpus="",
        route_normalizer=norm,
    )
    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    builder.normalizer = norm
    rindex = builder.progressive.build_route_index(ctx)
    proj_rid = next(rid for rid, sl in rindex.items() if sl.route_path == "/proj/delete")
    file_rid = next(rid for rid, sl in rindex.items() if sl.route_path == "/file/delete")
    plan = PageBehaviorPlan(
        page_summary="详情",
        units=[
            BehaviorUnitPlan(unit_id="U1", unit_name="工程维护", route_ids=[proj_rid], frontend_files=["src/View.vue"]),
            BehaviorUnitPlan(unit_id="U2", unit_name="附件维护", route_ids=[file_rid], frontend_files=["src/View.vue"]),
        ],
    )
    rec = ProgressivePlanner.reconcile_behavior_plan(plan, ctx, route_index=rindex)
    assert rec is not None
    aindex = builder.progressive.build_action_index(ctx)
    assert [aindex[aid].name for aid in rec.units[0].action_ids] == ["删除"]
    assert [aindex[aid].name for aid in rec.units[1].action_ids] == ["删除"]

    u1_ctx = builder.progressive.build_unit_context(
        ctx, unit_id="U1", unit_name="工程维护", route_ids=[proj_rid],
        frontend_files=["src/View.vue"], assigned_action_ids=rec.units[0].action_ids,
    )
    # Sibling /file/delete action MUST be excluded even though both actions share the name '删除'
    assert [a.api_ref for a in u1_ctx.ui_rules.actions] == ["POST /api/biz/proj/delete.do"]

    # S2 build_unit_context also honors ctx.route_normalizer even when builder.normalizer has no prefixes/suffixes
    builder_default = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    u1_ctx_from_ctx_norm = builder_default.progressive.build_unit_context(
        ctx, unit_id="U1", unit_name="工程维护", route_ids=[proj_rid],
        frontend_files=["src/View.vue"], assigned_action_ids=rec.units[0].action_ids,
    )
    assert [a.api_ref for a in u1_ctx_from_ctx_norm.ui_rules.actions] == ["POST /api/biz/proj/delete.do"]
    assert u1_ctx_from_ctx_norm.route_normalizer is norm

    # Unit-scope critic enforces prefixed/suffixed api_ref match via ctx.route_normalizer even when assigned_action_names is empty
    u1_ctx_no_assign = EntryContext(
        entry=entry, ui_rules=u1_ctx.ui_rules, network_calls=[], backend_slices=[s_proj],
        anomalies=[], unresolved_api_imports={}, user_prompt="", source_corpus="",
        route_normalizer=norm,
    )
    ledger = SourceLedger()
    ledger.register("src/View.vue", start_line=1, end_line=30)
    asset_miss = FeatureAsset(
        feature_name="工程维护", menu_path="/detail",
        sub_use_cases=[SubUseCaseSpec(use_case_name="工程删除", description="删除工程", actors="已登录用户", buttons=[ButtonLogicSpec(name="刷新", logic="刷新")])],
        business_rules=[BusinessRuleEntity(rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI", code_anchor="src/View.vue:10", description="删除前确认")],
    )
    rep = verify_asset(asset_miss, u1_ctx_no_assign, ledger, require_test_cases=False, is_unit_scope=True)
    assert any(f.code == "MISSING_UI_BUTTON" and "删除" in f.message for f in rep.findings)


def test_apply_feature_patch_preserves_existing_lists_against_empty_schema_defaults():
    """Empty lists emitted by JSON-schema patches do not wipe existing sub-use-case lists unless explicitly clearing buttons."""
    from case_builder.entities import (
        ButtonLogicSpec,
        FeatureAsset,
        FeaturePatchOutput,
        PageElementSpec,
        SubUseCaseSpec,
        UseCaseFlowStep,
        apply_feature_patch,
    )

    base = FeatureAsset(
        feature_name="详情", menu_path="/detail",
        sub_use_cases=[SubUseCaseSpec(
            use_case_name="列表查询", description="查询列表", actors="已登录用户",
            page_elements=[PageElementSpec(element="数据表", description="分页展示")],
            buttons=[ButtonLogicSpec(name="查询", logic="查数据")],
            flow_steps=[UseCaseFlowStep(step_no=1, actor="用户", system_behavior="点击查询", business_rule="BR_001")],
        )],
    )
    patch = FeaturePatchOutput.model_validate({
        "upsert_sub_use_cases": [{
            "use_case_name": "列表查询",
            "page_elements": [],
            "buttons": [],
            "flow_steps": [{"step_no": 1, "actor": "用户", "system_behavior": "点击查询刷新", "business_rule": "BR_001"}],
        }]
    })
    merged, _, _ = apply_feature_patch(base, patch)
    uc = merged.sub_use_cases[0]
    assert uc.flow_steps[0].system_behavior == "点击查询刷新"
    assert len(uc.page_elements) == 1
    assert [b.name for b in uc.buttons] == ["查询"]

    # Generic empty-list protection preserves existing buttons when a patch sends buttons=[]
    clear_btns = FeaturePatchOutput.model_validate({
        "upsert_sub_use_cases": [{"use_case_name": "列表查询", "buttons": []}]
    })
    merged2, _, _ = apply_feature_patch(merged, clear_btns)
    assert [b.name for b in merged2.sub_use_cases[0].buttons] == ["查询"]


def test_manifest_fallback_permissions_and_this_handler_anchor(tmp_path: Path):
    """Fallback ui_markup permissions merge into UIRules.permissions, and `this.fn()` handler passes drift gate."""
    (tmp_path / ".casebuilder").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "Fallback.vue").write_text(
        "<template>\n  <x-button v-auth=\"'fb_export'\" @click=\"exportCsv\">导出</x-button>\n</template>\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "Declared.vue").write_text(
        "<template>\n  <x-button @click=\"doVoid(row)\">{{ dynamicLabel }}</x-button>\n</template>\n",
        encoding="utf-8",
    )
    (tmp_path / ".casebuilder" / "entries.json").write_text(
        json.dumps({
            "version": 1,
            "entries": [
                {"entry_id": "fb", "entry_title": "回退页", "route_path": "/fb", "component_path": "src/Fallback.vue"},
                {
                    "entry_id": "dec", "entry_title": "声明页", "route_path": "/dec", "component_path": "src/Declared.vue",
                    "actions": [{"name": "动态作废", "handler": "this.doVoid(row)", "source_file": "src/Declared.vue", "source_line": 2}],
                },
            ],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    adapter = ManifestClientAdapter()
    fb_ui = adapter.extract_ui_rules(str(tmp_path), "src/Fallback.vue")
    assert "fb_export" in fb_ui.permissions
    assert adapter.validate_entry_integrity(str(tmp_path), "src/Declared.vue") == []


def test_s0_fact_index_back_annotates_api_ref_bound_buttons_with_cap_and_zero_noise(tmp_path: Path):
    """S0 route lines annotate matched/external routes with api_ref-bound buttons+containers (capped at 3) and add zero noise without api_ref."""
    from case_builder.workspace import PathNormalizer

    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    norm = PathNormalizer(global_prefixes=["/api/biz"], strip_suffixes=[".do"])
    entry = ClientEntry(entry_id="d", entry_title="项目概况", route_path="/detail", component_path="src/Detail.vue")

    s_del = BackendSlice(
        route_id="r1", route_method="POST", route_path="/proj/delete", route_name="POST /proj/delete",
        matched=True, controller_file="ProjCtrl.java", controller_line=10,
    )
    s_del_get = BackendSlice(
        route_id="r4", route_method="GET", route_path="/proj/delete", route_name="GET /proj/delete",
        matched=True, controller_file="ProjCtrl.java", controller_line=20,
    )
    s_files = BackendSlice(
        route_id="r2", route_method="POST", route_path="/proj/queryFiles", route_name="POST /proj/queryFiles",
        matched=True, controller_file="ProjCtrl.java", controller_line=30,
    )
    s_sync = BackendSlice(
        route_id="r5", route_method="POST", route_path="/proj/sync", route_name="POST /proj/sync",
        matched=True, controller_file="ProjCtrl.java", controller_line=40,
    )
    s_ext = BackendSlice(
        route_id="r3", route_method="POST", route_path="/ext/export", route_name="POST /ext/export",
        matched=False,
    )
    ui = UIRules(actions=[
        UIActionSpec(name="删除", container="工程列表 > 操作列", api_ref="POST /api/biz/proj/delete.do", source_file="src/Detail.vue", source_line=10),
        # Implicit dialog button listed first must be deprioritized below business buttons and not crowd out top 3
        UIActionSpec(name="确定", container="阶段弹窗", api_ref="POST /proj/queryFiles", source_file="src/Detail.vue", source_line=19),
        UIActionSpec(name="阶段1文件", container="阶段单元格", api_ref="POST /proj/queryFiles", source_file="src/Detail.vue", source_line=20),
        # Duplicate (name, container) on the same route must dedup without inflating the '等N项' count
        UIActionSpec(name="阶段1文件", container="阶段单元格", api_ref="POST /proj/queryFiles", source_file="src/Detail.vue", source_line=20),
        UIActionSpec(name="阶段2文件", container="阶段单元格", api_ref="POST /proj/queryFiles", source_file="src/Detail.vue", source_line=21),
        UIActionSpec(name="阶段3文件", container="阶段单元格", api_ref="POST /proj/queryFiles", source_file="src/Detail.vue", source_line=22),
        UIActionSpec(name="阶段4文件", container="阶段单元格", api_ref="POST /proj/queryFiles", source_file="src/Detail.vue", source_line=23),
        # Fallback to <widget_tag> when container is empty, and omit parentheses when both are empty
        UIActionSpec(name="更多同步", container="", widget_tag="more-menu", api_ref="POST /proj/sync", source_file="src/Detail.vue", source_line=30),
        UIActionSpec(name="立即同步", container="", widget_tag="", api_ref="POST /proj/sync", source_file="src/Detail.vue", source_line=31),
        UIActionSpec(name="导出报表", container="顶部工具栏", api_ref="POST /ext/export", source_file="src/Detail.vue", source_line=5),
        UIActionSpec(name="已注释删除", container="旧工具栏", api_ref="POST /proj/delete", status="commented", source_file="src/Detail.vue", source_line=11),
        UIActionSpec(name="返回", container="顶部工具栏", source_file="src/Detail.vue", source_line=4),
    ])
    ctx = EntryContext(
        entry=entry, ui_rules=ui, network_calls=[], backend_slices=[s_del, s_del_get, s_files, s_sync, s_ext],
        anomalies=[], unresolved_api_imports={}, user_prompt="", source_corpus="",
        route_normalizer=norm,
    )
    s0 = builder.progressive.build_lightweight_fact_index(ctx)
    del_line = next(ln for ln in s0.splitlines() if "`POST /proj/delete`" in ln)
    del_get_line = next(ln for ln in s0.splitlines() if "`GET /proj/delete`" in ln)
    files_line = next(ln for ln in s0.splitlines() if "`POST /proj/queryFiles`" in ln)
    sync_line = next(ln for ln in s0.splitlines() if "`POST /proj/sync`" in ln)
    ext_line = next(ln for ln in s0.splitlines() if "`POST /ext/export`" in ln)

    assert " | 绑定按钮: 「删除」(工程列表 > 操作列)" in del_line
    assert "已注释删除" not in del_line
    # Same-path different-method isolation: POST action must NOT annotate GET route
    assert "绑定按钮:" not in del_get_line
    # Business buttons outrank implicit '确定'; duplicate '阶段1文件' deduped so total stays 5 (4 business + 确定)
    assert "阶段1文件" in files_line and "阶段2文件" in files_line and "阶段3文件" in files_line
    assert files_line.count("阶段1文件") == 1
    assert "阶段4文件" not in files_line and "确定" not in files_line and "等5项" in files_line
    # Widget tag fallback and bare button rendering
    assert " | 绑定按钮: 「更多同步」(<more-menu>), 「立即同步」" in sync_line
    assert "「立即同步」()" not in sync_line
    assert " | 绑定按钮: 「导出报表」(顶部工具栏)" in ext_line

    # Non-Manifest / no-api_ref entries emit zero '| 绑定按钮:' noise
    ctx_plain = EntryContext(
        entry=entry,
        ui_rules=UIRules(actions=[UIActionSpec(name="保存", container="底部", source_file="src/Detail.vue", source_line=9)]),
        network_calls=[], backend_slices=[s_del], anomalies=[], unresolved_api_imports={},
        user_prompt="", source_corpus="",
    )
    s0_plain = builder.progressive.build_lightweight_fact_index(ctx_plain)
    assert "绑定按钮:" not in s0_plain


def test_action_id_strong_binding_isolates_same_name_buttons_without_api_ref(tmp_path: Path):
    """S0->S1->S2->Critic strong action_ids ('A01'..'Ann') isolate same-name no-api_ref buttons across containers."""
    from case_builder.agent.critic import verify_asset
    from case_builder.agent.ledger import SourceLedger
    from case_builder.agent.planner import ProgressivePlanner
    from case_builder.entities import (
        BehaviorUnitPlan,
        BusinessRuleEntity,
        ButtonLogicSpec,
        FeatureAsset,
        PageBehaviorPlan,
        SubUseCaseSpec,
    )

    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    entry = ClientEntry(entry_id="d", entry_title="项目概况", route_path="/detail", component_path="src/Detail.vue")
    s_a = BackendSlice(route_id="r1", route_method="POST", route_path="/stageA/list", route_name="POST /stageA/list", matched=True, controller_file="StageCtrl.java", controller_line=10)
    s_b = BackendSlice(route_id="r2", route_method="POST", route_path="/stageB/list", route_name="POST /stageB/list", matched=True, controller_file="StageCtrl.java", controller_line=30)
    ui = UIRules(actions=[
        UIActionSpec(name="查看", container="工程列表 > 阶段A", source_file="src/Detail.vue", source_line=20),
        UIActionSpec(name="查看", container="工程列表 > 阶段B", source_file="src/Detail.vue", source_line=40),
        UIActionSpec(name="阶段A导出", container="工程列表 > 阶段A", source_file="src/Detail.vue", source_line=22),
        UIActionSpec(name="阶段B导出", container="工程列表 > 阶段B", source_file="src/Detail.vue", source_line=42),
    ])
    ctx = EntryContext(
        entry=entry, ui_rules=ui, network_calls=[], backend_slices=[s_a, s_b],
        anomalies=[], unresolved_api_imports={}, user_prompt="", source_corpus="",
    )

    # S0 action index assigns distinct A01..A04 IDs to same-name buttons in different containers
    aindex = builder.progressive.build_action_index(ctx)
    assert list(aindex.keys()) == ["A01", "A02", "A03", "A04"]
    assert aindex["A01"].container == "工程列表 > 阶段A"
    assert aindex["A02"].container == "工程列表 > 阶段B"
    s0 = builder.progressive.build_lightweight_fact_index(ctx)
    assert "A01:「查看」(工程列表 > 阶段A)" in s0
    assert "A02:「查看」(工程列表 > 阶段B)" in s0

    # S1 reconciles each same-name no-api_ref button into its matching unit by strong action_id
    rindex = builder.progressive.build_route_index(ctx)
    ra = next(rid for rid, sl in rindex.items() if sl.route_path == "/stageA/list")
    rb = next(rid for rid, sl in rindex.items() if sl.route_path == "/stageB/list")
    plan = PageBehaviorPlan(
        page_summary="项目概况",
        units=[
            BehaviorUnitPlan(unit_id="U1", unit_name="阶段A管理", route_ids=[ra], frontend_files=["src/Detail.vue"], frontend_focus="工程列表阶段A查看与导出"),
            BehaviorUnitPlan(unit_id="U2", unit_name="阶段B管理", route_ids=[rb], frontend_files=["src/Detail.vue"], frontend_focus="工程列表阶段B查看与导出"),
        ],
    )
    rec = ProgressivePlanner.reconcile_behavior_plan(plan, ctx, route_index=rindex, action_index=aindex)
    assert rec is not None
    assert rec.units[0].action_ids == ["A01", "A03"]
    assert rec.units[1].action_ids == ["A02", "A04"]

    # S2 isolates U1 via action_ids + excluded_action_ids so U2's same-name '查看' is excluded
    u1_ctx = builder.progressive.build_unit_context(
        ctx, unit_id="U1", unit_name="阶段A管理", route_ids=[ra],
        frontend_files=["src/Detail.vue"], frontend_focus=rec.units[0].frontend_focus,
        assigned_action_ids=rec.units[0].action_ids,
        excluded_action_ids=rec.units[1].action_ids,
    )
    assert [(a.name, a.container) for a in u1_ctx.ui_rules.actions] == [
        ("查看", "工程列表 > 阶段A"),
        ("阶段A导出", "工程列表 > 阶段A"),
    ]
    assert [(a.name, a.container) for a in u1_ctx.assigned_action_specs] == [
        ("查看", "工程列表 > 阶段A"),
        ("阶段A导出", "工程列表 > 阶段A"),
    ]

    # Unit-scope Critic enforces U1's strong assigned_action_specs and reports container + location on miss
    ledger = SourceLedger()
    ledger.register("src/Detail.vue", start_line=1, end_line=50)
    u1_miss = FeatureAsset(
        feature_name="阶段A管理", menu_path="/detail",
        sub_use_cases=[SubUseCaseSpec(
            use_case_name="阶段A列表", description="查看阶段A数据", actors="已登录用户",
            buttons=[ButtonLogicSpec(name="阶段A导出", logic="导出阶段A")],
        )],
        business_rules=[BusinessRuleEntity(
            rule_id="BR_001", rule_type="VALIDATION", tier="CLIENT_UI",
            code_anchor="src/Detail.vue:20", description="点击查看展示阶段A详情",
        )],
    )
    rep = verify_asset(u1_miss, u1_ctx, ledger, require_test_cases=False, is_unit_scope=True)
    miss_msgs = [f.message for f in rep.findings if f.code == "MISSING_UI_BUTTON"]
    assert len(miss_msgs) == 1
    assert "「查看」(工程列表 > 阶段A | src/Detail.vue:20)" in miss_msgs[0]
    assert "阶段B" not in miss_msgs[0]


def test_overloaded_unit_smart_split_by_container_and_path_prefix():
    """Single-controller overloaded units split along api_ref UI container boundaries first, then static path prefixes."""
    from case_builder.agent.planner import ProgressivePlanner
    from case_builder.config import ProgressivePolicy
    from case_builder.entities import BehaviorUnitPlan, PageBehaviorPlan

    entry = ClientEntry(entry_id="d", entry_title="详情", route_path="/detail", component_path="src/Detail.vue")

    # 1. Single controller with interleaved routes from 2 distinct dialogs -> Tier-2 container split keeps each dialog intact
    dlg_slices = [
        BackendSlice(route_id="r1", route_method="POST", route_path="/proj/op1", route_name="POST /proj/op1", matched=True, controller_file="ProjCtrl.java", controller_line=10),
        BackendSlice(route_id="r2", route_method="POST", route_path="/proj/op2", route_name="POST /proj/op2", matched=True, controller_file="ProjCtrl.java", controller_line=20),
        BackendSlice(route_id="r3", route_method="POST", route_path="/proj/op3", route_name="POST /proj/op3", matched=True, controller_file="ProjCtrl.java", controller_line=30),
        BackendSlice(route_id="r4", route_method="POST", route_path="/proj/op4", route_name="POST /proj/op4", matched=True, controller_file="ProjCtrl.java", controller_line=40),
        BackendSlice(route_id="r5", route_method="POST", route_path="/proj/op5", route_name="POST /proj/op5", matched=True, controller_file="ProjCtrl.java", controller_line=50),
    ]
    dlg_ui = UIRules(actions=[
        UIActionSpec(name="保存基础", container="基础信息弹窗 > 底部", api_ref="POST /proj/op1", source_file="src/Detail.vue", source_line=10),
        UIActionSpec(name="上传附件", container="附件管理弹窗 > 工具栏", api_ref="POST /proj/op2", source_file="src/Detail.vue", source_line=20),
        UIActionSpec(name="校验基础", container="基础信息弹窗 > 表单", api_ref="POST /proj/op3", source_file="src/Detail.vue", source_line=30),
        UIActionSpec(name="删除附件", container="附件管理弹窗 > 操作列", api_ref="POST /proj/op4", source_file="src/Detail.vue", source_line=40),
    ])
    ctx_dlg = EntryContext(
        entry=entry, ui_rules=dlg_ui, network_calls=[], backend_slices=dlg_slices,
        anomalies=[], unresolved_api_imports={}, user_prompt="", source_corpus="",
    )
    plan_dlg = PageBehaviorPlan(
        page_summary="详情",
        units=[
            BehaviorUnitPlan(
                unit_id="U1", unit_name="综合编辑", route_ids=["R01", "R02", "R03", "R04"],
                frontend_files=["src/Detail.vue"],
                frontend_focus="基础信息弹窗保存与校验；附件管理弹窗上传与删除",
            ),
            BehaviorUnitPlan(unit_id="U2", unit_name="其他", route_ids=["R05"], frontend_files=["src/Detail.vue"]),
        ],
    )
    rec_dlg = ProgressivePlanner.reconcile_behavior_plan(plan_dlg, ctx_dlg, policy=ProgressivePolicy(max_routes_per_unit=3))
    assert rec_dlg is not None and len(rec_dlg.units) == 3
    pair_sets = [set(rec_dlg.units[0].route_ids), set(rec_dlg.units[1].route_ids)]
    assert {"R01", "R03"} in pair_sets and {"R02", "R04"} in pair_sets
    # Focus clauses follow their respective dialog container
    base_u = next(u for u in rec_dlg.units[:2] if set(u.route_ids) == {"R01", "R03"})
    att_u = next(u for u in rec_dlg.units[:2] if set(u.route_ids) == {"R02", "R04"})
    assert "基础信息弹窗" in base_u.frontend_focus and "附件管理弹窗" not in base_u.frontend_focus
    assert "附件管理弹窗" in att_u.frontend_focus and "基础信息弹窗" not in att_u.frontend_focus

    # 2. Single controller with no UI actions, interleaved sub-module paths (/proj/file/* vs /proj/stage/*) -> Tier-3 prefix split
    pfx_slices = [
        BackendSlice(route_id="p1", route_method="POST", route_path="/proj/file/list", route_name="POST /proj/file/list", matched=True, controller_file="ProjCtrl.java", controller_line=10),
        BackendSlice(route_id="p2", route_method="POST", route_path="/proj/stage/list", route_name="POST /proj/stage/list", matched=True, controller_file="ProjCtrl.java", controller_line=20),
        BackendSlice(route_id="p3", route_method="POST", route_path="/proj/file/upload", route_name="POST /proj/file/upload", matched=True, controller_file="ProjCtrl.java", controller_line=30),
        BackendSlice(route_id="p4", route_method="POST", route_path="/proj/stage/save", route_name="POST /proj/stage/save", matched=True, controller_file="ProjCtrl.java", controller_line=40),
        BackendSlice(route_id="p5", route_method="POST", route_path="/proj/audit/log", route_name="POST /proj/audit/log", matched=True, controller_file="ProjCtrl.java", controller_line=50),
    ]
    ctx_pfx = EntryContext(
        entry=entry, ui_rules=UIRules(), network_calls=[], backend_slices=pfx_slices,
        anomalies=[], unresolved_api_imports={}, user_prompt="", source_corpus="",
    )
    plan_pfx = PageBehaviorPlan(
        page_summary="详情",
        units=[
            BehaviorUnitPlan(unit_id="U1", unit_name="文件与阶段", route_ids=["R01", "R02", "R03", "R04"], frontend_files=["src/Detail.vue"]),
            BehaviorUnitPlan(unit_id="U2", unit_name="日志", route_ids=["R05"], frontend_files=["src/Detail.vue"]),
        ],
    )
    rec_pfx = ProgressivePlanner.reconcile_behavior_plan(plan_pfx, ctx_pfx, policy=ProgressivePolicy(max_routes_per_unit=3))
    assert rec_pfx is not None and len(rec_pfx.units) == 3
    pfx_sets = [set(rec_pfx.units[0].route_ids), set(rec_pfx.units[1].route_ids)]
    assert {"R01", "R03"} in pfx_sets and {"R02", "R04"} in pfx_sets


def test_progressive_isolated_unit_retry_recovers_flaky_unit_without_full_fallback(tmp_path: Path):
    """When one parallel unit fails transiently, _run_unit retries it once in-place (direct+none reasoning) without re-running healthy units."""
    from case_builder.agent import FeatureInvestigator, LocalCodeGraphToolkit, SourceLedger
    from case_builder.entities import PageBehaviorPlan, SrsDraftOutput
    from case_builder.llm import IModelProvider, TurnResponse

    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "src" / "pages" / "UserPage.tsx").write_text(
        "export const MAX_LEN = 200;\nexport function UserPage() { return null; }\n",
        encoding="utf-8",
    )
    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    entry = ClientEntry(entry_id="u", entry_title="用户页", route_path="/UserPage", component_path="src/pages/UserPage.tsx")
    ctx = builder.build_entry_context(entry)
    ctx.backend_slices = [
        BackendSlice(route_id=f"r{i}", route_method="POST", route_path=f"/api/file/op{i}", route_name=f"POST /api/file/op{i}", matched=True, controller_file="FileCtrl.java", controller_line=i + 1)
        for i in range(5)
    ] + [
        BackendSlice(route_id=f"r{i}", route_method="POST", route_path=f"/api/tree/op{i}", route_name=f"POST /api/tree/op{i}", matched=True, controller_file="TreeCtrl.java", controller_line=i + 1)
        for i in range(5, 10)
    ]
    ledger = SourceLedger.from_entry_context(ctx, project_root=str(tmp_path), client_root=str(tmp_path), repo_index=builder.repo_index, graph_store=builder.graph_store)
    tk = LocalCodeGraphToolkit(project_root=str(tmp_path), client_root=str(tmp_path), repo_index=builder.repo_index, graph_store=builder.graph_store, ledger=ledger)

    counts = {"u1": 0, "u2": 0}
    u2_retry_meta: list = []

    class FlakyUnitProvider(IModelProvider):
        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
            if response_schema is PageBehaviorPlan:
                return TurnResponse(parsed_dict={
                    "page_summary": "用户管理页",
                    "shared_context": "",
                    "units": [
                        {"unit_id": "U1", "unit_name": "文件操作", "route_ids": ["R01", "R02", "R03", "R04", "R05"], "frontend_files": ["src/pages/UserPage.tsx"]},
                        {"unit_id": "U2", "unit_name": "目录树操作", "route_ids": ["R06", "R07", "R08", "R09", "R10"], "frontend_files": ["src/pages/UserPage.tsx"]},
                    ],
                })
            if response_schema is SrsDraftOutput:
                joined = "\n".join(str(m.get("content") or "") for m in messages)
                if "业务动作单元 U2" in joined:
                    counts["u2"] += 1
                    # Exhaust AgentLoop's internal format_retries (2 calls) on attempt 0 so _run_unit triggers isolated retry
                    if counts["u2"] <= 2:
                        raise ValueError("transient schema failure on U2")
                    u2_retry_meta.append((reasoning_effort, tools))
                    d = {
                        "feature_name": "目录树操作", "menu_path": "/UserPage", "api_endpoint": "POST /api/tree/op5",
                        "sub_use_cases": [{"use_case_name": "目录维护", "description": "维护目录", "actors": "已登录用户", "scene_type": "FORM", "case_business_rules": "上限200"}],
                        "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1", "description": "MAX_LEN为200"}],
                    }
                    return TurnResponse(parsed_dict=d, raw_assistant_msg={"role": "assistant", "content": json.dumps(d, ensure_ascii=False)})
                counts["u1"] += 1
                d = {
                    "feature_name": "文件操作", "menu_path": "/UserPage", "api_endpoint": "POST /api/file/op0",
                    "sub_use_cases": [{"use_case_name": "文件维护", "description": "维护文件", "actors": "已登录用户", "scene_type": "LIST", "case_business_rules": "上限200"}],
                    "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/pages/UserPage.tsx:1", "description": "MAX_LEN上限200"}],
                }
                return TurnResponse(parsed_dict=d, raw_assistant_msg={"role": "assistant", "content": json.dumps(d, ensure_ascii=False)})
            return TurnResponse(parsed_dict={})

    inv = FeatureInvestigator(FlakyUnitProvider(), max_steps=3, max_critic_retries=0, semantic_critic="off")
    asset, rep = inv.investigate(ctx, tk, mode="srs", context_builder=builder)
    assert rep.passed is True
    assert asset.agent_metadata["stage1_mode"] == "progressive_units"
    assert asset.agent_metadata.get("unit_isolated_retries") == 1
    assert counts == {"u1": 1, "u2": 3}
    assert u2_retry_meta == [("none", None)]


def test_s4_missing_ui_button_local_heal_preserves_existing_buttons_and_respects_gates(tmp_path: Path):
    """S4 local heal routes missing buttons to target unit, preserves pre-existing buttons on delta patch, and rejects unsafe patches or retry=0."""
    from case_builder.agent import AssetMerger, FeatureInvestigator, LocalCodeGraphToolkit, SourceLedger
    from case_builder.entities import BehaviorUnitPlan, FeaturePatchOutput, PageBehaviorPlan, SrsDraftOutput
    from case_builder.llm import IModelProvider, TurnResponse

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "View.vue").write_text(
        "<template>\n"
        "  <button @click='doQuery'>查询</button>\n"
        "  <button @click='doExport'>导出</button>\n"
        "  <button @click='goBack'>返回</button>\n"
        "  <!-- <button @click='oldDel'>已隐藏删除</button> -->\n"
        "</template>\n",
        encoding="utf-8",
    )
    builder = ContextBuilder(PipelineConfig(project_root=str(tmp_path), auto_index=False))
    entry = ClientEntry(entry_id="v", entry_title="视图页", route_path="/view", component_path="src/View.vue")
    slices = [
        BackendSlice(route_id=f"r{i}", route_method="POST", route_path=f"/api/file/op{i}", route_name=f"POST /api/file/op{i}", matched=True, controller_file="FileCtrl.java", controller_line=i + 1)
        for i in range(5)
    ] + [
        BackendSlice(route_id=f"r{i}", route_method="POST", route_path=f"/api/tree/op{i}", route_name=f"POST /api/tree/op{i}", matched=True, controller_file="TreeCtrl.java", controller_line=i + 1)
        for i in range(5, 10)
    ]
    ui = UIRules(
        actions=[
            UIActionSpec(name="查询", container="文件列表区", api_ref="POST /api/file/op0", source_file="src/View.vue", source_line=2),
            UIActionSpec(name="导出", container="目录树区", api_ref="POST /api/tree/op5", source_file="src/View.vue", source_line=3),
            UIActionSpec(name="返回", container="目录树区", source_file="src/View.vue", source_line=4),
            UIActionSpec(name="已隐藏删除", container="目录树区", status="commented", source_file="src/View.vue", source_line=5),
        ],
    )
    ctx = EntryContext(
        entry=entry, ui_rules=ui, network_calls=[], backend_slices=slices,
        anomalies=[], unresolved_api_imports={}, user_prompt="", source_corpus="",
    )

    # 1. Direct unit test: AssetMerger.map_missing_actions_to_units honors strong Phase-1 A01..Ann IDs first
    plan_with_ids = PageBehaviorPlan(
        page_summary="视图页",
        units=[
            BehaviorUnitPlan(unit_id="U1", unit_name="文件区", route_ids=["R01", "R02", "R03", "R04", "R05"], route_paths=["POST /api/file/op0"], frontend_files=["src/View.vue"], action_ids=["A01"]),
            BehaviorUnitPlan(unit_id="U2", unit_name="目录树区", route_ids=["R06", "R07", "R08", "R09", "R10"], route_paths=["POST /api/tree/op5"], frontend_files=["src/View.vue"], action_ids=["A02", "A03"]),
        ],
    )
    routed_strong = AssetMerger.map_missing_actions_to_units([ui.actions[2]], plan_with_ids, ctx)
    assert list(routed_strong.keys()) == [1]

    # Build a plan where '返回' was omitted from action_ids so both U1 & U2 pass unit Critic, triggering S4-only MISSING_UI_BUTTON
    plan_missing_unassigned = PageBehaviorPlan(
        page_summary="视图页",
        units=[
            BehaviorUnitPlan(unit_id="U1", unit_name="文件区", route_ids=["R01", "R02", "R03", "R04", "R05"], route_paths=["POST /api/file/op0"], frontend_files=["src/View.vue"], frontend_focus="文件列表区查询", action_ids=["A01"]),
            BehaviorUnitPlan(unit_id="U2", unit_name="目录树区", route_ids=["R06", "R07", "R08", "R09", "R10"], route_paths=["POST /api/tree/op5"], frontend_files=["src/View.vue"], frontend_focus="目录树区导出", action_ids=["A02"]),
        ],
    )

    def _run_scenario(*, max_critic_retries: int, heal_patch_dict: dict):
        patch_calls: list = []

        class HealProvider(IModelProvider):
            def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384, reasoning_effort=None, *, response_schema=None):
                joined = "\n".join(str(m.get("content") or "") for m in messages)
                if response_schema is FeaturePatchOutput:
                    patch_calls.append((joined, reasoning_effort))
                    return TurnResponse(parsed_dict=heal_patch_dict)
                if response_schema is SrsDraftOutput:
                    if "业务动作单元 U2" in joined:
                        d = {
                            "feature_name": "目录树区", "menu_path": "/view", "api_endpoint": "POST /api/tree/op5",
                            "sub_use_cases": [{
                                "use_case_name": "目录导出", "description": "导出目录", "actors": "已登录用户", "scene_type": "LIST",
                                "buttons": [{"name": "导出", "logic": "调用导出接口"}],
                            }],
                            "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/View.vue:3", "description": "点击导出"}],
                        }
                    else:
                        d = {
                            "feature_name": "文件区", "menu_path": "/view", "api_endpoint": "POST /api/file/op0",
                            "sub_use_cases": [{
                                "use_case_name": "文件查询", "description": "查询文件", "actors": "已登录用户", "scene_type": "LIST",
                                "buttons": [{"name": "查询", "logic": "调用查询接口"}],
                            }],
                            "business_rules": [{"rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "CLIENT_UI", "code_anchor": "src/View.vue:2", "description": "点击查询"}],
                        }
                    return TurnResponse(parsed_dict=d, raw_assistant_msg={"role": "assistant", "content": json.dumps(d, ensure_ascii=False)})
                return TurnResponse(parsed_dict={})

        inv = FeatureInvestigator(HealProvider(), max_steps=3, max_critic_retries=max_critic_retries, semantic_critic="off")
        inv.planner.decompose_behavior_units = lambda _ctx, _cb: (plan_missing_unassigned, "S0")  # type: ignore[method-assign]
        ledger = SourceLedger.from_entry_context(ctx, project_root=str(tmp_path), client_root=str(tmp_path), repo_index=builder.repo_index, graph_store=builder.graph_store)
        ledger.register("src/View.vue", start_line=1, end_line=6, origin="initial")
        tk = LocalCodeGraphToolkit(project_root=str(tmp_path), client_root=str(tmp_path), repo_index=builder.repo_index, graph_store=builder.graph_store, ledger=ledger)
        res_asset, res_rep = inv.investigate(ctx, tk, mode="srs", context_builder=builder)
        return res_asset, res_rep, patch_calls

    # 2. Happy path: delta-only patch adds '返回' to U2 while preserving pre-existing '导出' -> S4 passes!
    good_patch = {
        "upsert_sub_use_cases": [{
            "use_case_name": "目录导出",
            "buttons": [{"name": "返回", "logic": "返回上一页"}],
        }]
    }
    asset_ok, rep_ok, calls_ok = _run_scenario(max_critic_retries=1, heal_patch_dict=good_patch)
    assert rep_ok.passed is True
    assert asset_ok.agent_metadata.get("s4_button_heal_applied") is True
    assert len(calls_ok) == 1 and "U2:目录树区" in calls_ok[0][0] and calls_ok[0][1] == "none"
    u2_uc = next(u for u in asset_ok.sub_use_cases if u.use_case_name == "目录导出")
    assert [b.name for b in u2_uc.buttons] == ["导出", "返回"]

    # 3. Guard: max_critic_retries=0 disables S4 local heal completely
    asset_no_retry, rep_no_retry, calls_no_retry = _run_scenario(max_critic_retries=0, heal_patch_dict=good_patch)
    assert rep_no_retry.passed is False
    assert calls_no_retry == []
    assert not asset_no_retry.agent_metadata.get("s4_button_heal_applied")

    # 4. Guard: broken heal patch adding a commented-out button is rejected by unit Tier-1 Critic (never weakens gate)
    bad_patch = {
        "upsert_sub_use_cases": [{
            "use_case_name": "目录导出",
            "buttons": [
                {"name": "返回", "logic": "返回上一页"},
                {"name": "已隐藏删除", "logic": "误加注释按钮"},
            ],
        }]
    }
    asset_bad, rep_bad, calls_bad = _run_scenario(max_critic_retries=1, heal_patch_dict=bad_patch)
    assert len(calls_bad) == 1
    assert rep_bad.passed is False
    assert not asset_bad.agent_metadata.get("s4_button_heal_applied")
    assert any(f.code == "MISSING_UI_BUTTON" for f in rep_bad.findings)
