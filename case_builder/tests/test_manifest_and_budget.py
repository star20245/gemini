"""Tests for Manifest v3 (`Feature -> Scope`) protocol, ModelBudgetProfile, and zero-IO workspace budget math."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from case_builder.budget import (
    BUDGET_PRESETS,
    ModelBudgetProfile,
    allocate_token_budget,
    est_backend_line_tokens,
    est_frontend_bytes_tokens,
    est_frontend_file_tokens,
    est_messages_tokens,
    est_output_tokens,
    est_tokens,
    truncate_to_token_budget,
)
from case_builder.config import ProjectConfig, load_project_config
from case_builder.manifest import (
    DEFAULT_MANIFEST_REL_PATH,
    ManifestLoader,
    ManifestV3,
    ManifestValidator,
    extract_handler_symbol,
    has_manifest_v3,
    resolve_manifest_v3_paths,
)
from case_builder.workspace import (
    CallTreeMeta,
    FileSpanSpec,
    NodeSpanMeta,
    PathNormalizer,
    RepoIndex,
    ScopeSeedSpec,
    estimate_merged_backend_budget,
    merge_line_spans,
)


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _build_clean_manifest_repo(tmp_path: Path) -> tuple[Path, dict]:
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "src" / "components").mkdir(parents=True)

    page_lines = [
        "export function ChannelsPage() {",
        "  const loadChannels = () => invoke('get_channels');",
        "  const handleDelete = (row) => invoke('delete_channel', row.id);",
        "  return <button onClick={() => handleDelete(row)}>删除</button>;",
        "  // <button onClick={oldBatchDel}>批量删除</button>",
        "}",
        "// --- modal section below (L7-L11) ---",
        "export function renderModalHost() {",
        "  const onOpen = () => invoke('get_channel_presets');",
        "  return <ChannelForm onOpen={onOpen} />;",
        "}",
    ]
    (tmp_path / "src" / "pages" / "ChannelsPage.tsx").write_text("\n".join(page_lines) + "\n", encoding="utf-8")
    (tmp_path / "src" / "components" / "ChannelForm.tsx").write_text(
        "export function ChannelForm() {\n"
        "  const handleSubmit = () => invoke('save_channel');\n"
        "  return <button onClick={handleSubmit}>保存</button>;\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "components" / "ConfirmDialog.tsx").write_text(
        "export function ConfirmDialog() {\n"
        "  const onConfirm = () => true;\n"
        "  return <button onClick={onConfirm}>二次确认</button>;\n"
        "}\n",
        encoding="utf-8",
    )

    manifest_dict = {
        "version": 3,
        "features": [
            {
                "feature_id": "channels_page",
                "title": "渠道管理",
                "module": "channels",
                "entry_ref": "/channels",
                "primary_file": "src/pages/ChannelsPage.tsx",
                "permissions": ["channel:manage"],
                "dict_codes": ["channel_type", "channel_status"],
                "widget_refs": [
                    {
                        "tag": "confirm-dialog",
                        "file": "src/components/ConfirmDialog.tsx",
                        "summary": "通用二次确认弹窗",
                    }
                ],
                "scopes": [
                    {
                        "scope_id": "main_list",
                        "title": "主列表",
                        "files": [{"path": "src/pages/ChannelsPage.tsx", "lines": [1, 6]}],
                        "symbols": ["ChannelsPage", "handleDelete"],
                        "actions": [
                            {
                                "name": "删除",
                                "position": "操作列",
                                "handler": "this.handleDelete(row)",
                                "permission": "channel:delete",
                                "api_ref": "IPC delete_channel",
                                "file": "src/pages/ChannelsPage.tsx",
                                "line": 4,
                                "status": "active",
                                "origin": "local",
                            },
                            {
                                "name": "二次确认",
                                "position": "确认弹窗",
                                "handler": "onConfirm",
                                "file": "src/components/ConfirmDialog.tsx",
                                "line": 3,
                                "status": "active",
                                "origin": "widget",
                                "widget_tag": "confirm-dialog",
                            },
                            {
                                "name": "动态报表导出",
                                "position": "操作列 > 更多",
                                "status": "active",
                                "origin": "runtime",
                            },
                            {
                                "name": "批量删除",
                                "file": "src/pages/ChannelsPage.tsx",
                                "line": 5,
                                "status": "commented",
                                "origin": "local",
                            },
                        ],
                        "endpoints": [
                            {
                                "method": "IPC",
                                "path": "delete_channel",
                                "callee": "handleDelete",
                                "file": "src/pages/ChannelsPage.tsx",
                                "line": 3,
                            }
                        ],
                    },
                    {
                        "scope_id": "channel_form",
                        "title": "渠道表单弹窗",
                        "files": [
                            {"path": "src/components/ChannelForm.tsx"},
                            {"path": "src/pages/ChannelsPage.tsx", "lines": [7, 11]},
                        ],
                        "actions": [
                            {
                                "name": "保存",
                                "position": "弹窗底部",
                                "handler": "handleSubmit",
                                "file": "src/components/ChannelForm.tsx",
                                "line": 3,
                                "status": "active",
                                "origin": "local",
                            }
                        ],
                        "endpoints": [
                            {
                                "method": "IPC",
                                "path": "save_channel",
                                "callee": "handleSubmit",
                                "file": "src/components/ChannelForm.tsx",
                                "line": 2,
                            }
                        ],
                    },
                ],
            }
        ],
    }
    return tmp_path, manifest_dict


def test_token_estimators_allocation_and_line_boundary_truncation(tmp_path: Path):
    assert est_tokens("") == 0 and est_tokens(None) == 0
    assert est_tokens("a" * 100) == 28
    assert est_tokens("测" * 100) == 70
    assert est_tokens("测试业务规则边界校验" + "0123456789") == 10
    assert est_messages_tokens([{"role": "system", "content": "a" * 100}, {"role": "user", "content": "测" * 100}]) == 106

    f = tmp_path / "Page.tsx"
    f.write_text(("x" * 99 + "\n") * 10, encoding="utf-8", newline="\n")
    assert f.stat().st_size == 1000
    assert est_frontend_file_tokens(str(f)) == 300
    assert est_frontend_file_tokens(str(f), line_span=(1, 5), total_lines=10) == 150
    assert est_frontend_file_tokens(str(tmp_path / "missing.tsx")) == 0
    assert est_frontend_bytes_tokens(0) == 0 and est_frontend_bytes_tokens(300) == 90

    assert est_backend_line_tokens(500) == 6_000
    assert est_output_tokens(active_actions=10, write_targets=2, read_targets=2) == 2200
    assert est_output_tokens(active_actions=10, write_targets=2, read_targets=2, thinking_mode=True) == 3960

    assert allocate_token_budget({"a": 500, "b": 4000, "c": 4000}, 4500) == {"a": 500, "b": 2000, "c": 2000}
    body = "\n".join(f"line_{i}: " + ("a" * 80) for i in range(1, 21))
    kept, truncated = truncate_to_token_budget(body, 120, truncation_hint="// ... truncated")
    assert truncated is True and kept.endswith("// ... truncated") and est_tokens(kept) <= 130


def test_model_budget_profile_presets_invariants_and_yaml(tmp_path: Path):
    default = ModelBudgetProfile()
    assert default.profile_name == "standard-32k"
    assert default.peak_input_tokens == 28_500
    assert default.output_split_threshold_tokens == int(16_384 * 0.60)
    assert default.fits_single_task(routes=6, frontend_tokens=7_500, backend_tokens=6_500, output_tokens=9_000) is True
    assert default.fits_single_task(routes=7, frontend_tokens=2_000, backend_tokens=2_000, output_tokens=2_000) is False
    assert default.fits_single_task(routes=2, frontend_tokens=8_000, backend_tokens=2_000, output_tokens=2_000) is False
    assert default.fits_single_task(routes=2, frontend_tokens=2_000, backend_tokens=7_000, output_tokens=2_000) is False
    assert default.fits_single_task(routes=2, frontend_tokens=2_000, backend_tokens=2_000, output_tokens=10_500) is False

    assert set(BUDGET_PRESETS.keys()) == {"compact-16k", "standard-32k", "extended-64k"}
    assert ModelBudgetProfile(split_backend_tokens=10_000, max_backend_tokens=5_000).max_backend_tokens == 10_000
    with pytest.raises(ValueError, match="不支持的预算档位"):
        ModelBudgetProfile.from_preset("nonexistent")

    assert ProjectConfig().is_empty() is True and ProjectConfig().fingerprint() == ""
    yml = tmp_path / ".casebuilder.yml"
    yml.write_text("version: 1\nbudget: compact-16k\n", encoding="utf-8")
    cfg_short, path_short = load_project_config(str(tmp_path))
    assert path_short is not None and cfg_short.budget.profile_name == "compact-16k"
    assert cfg_short.budget.max_routes_per_task == 4 and cfg_short.fingerprint() != ""

    yml.write_text("version: 1\nbudget:\n  preset: extended-64k\n  repair_turns: 2\n  max_frontend_tokens: 12000\n", encoding="utf-8")
    cfg_ext, _ = load_project_config(str(tmp_path))
    assert cfg_ext.budget.profile_name == "extended-64k" and cfg_ext.budget.repair_turns == 2
    assert cfg_ext.budget.max_frontend_tokens == 12_000 and cfg_ext.fingerprint() != cfg_short.fingerprint()

    yml.write_text("version: 1\nbudget: nonexistent-preset\n", encoding="utf-8")
    cfg_fb, path_fb = load_project_config(str(tmp_path))
    assert path_fb is None and cfg_fb.is_empty() is True

    # Orthogonal model physical limits: clamp small output, expand circuit breaker for large thinking output, never clobber sweet-spot
    small_out = ModelBudgetProfile.from_preset("standard-32k").with_model_limits(context_limit=32_768, output_limit=8_192)
    assert small_out.api_max_tokens == 8_192 and small_out.max_output_tokens == 8_192
    assert small_out.stage2_prefix_cache_tokens == 32_768 - 8_192
    assert small_out.max_frontend_tokens == 7_500

    large_think = ModelBudgetProfile.from_preset("standard-32k").with_model_limits(context_limit=1_000_000, output_limit=65_536)
    assert large_think.api_max_tokens == 65_536 and large_think.max_output_tokens == 16_384
    assert "max_task_total_tokens" not in ModelBudgetProfile.model_fields and "max_task_llm_calls" not in ModelBudgetProfile.model_fields
    assert large_think.max_frontend_tokens == 7_500 and large_think.stage2_prefix_cache_tokens == 35_000

    yml.write_text("version: 1\nbudget:\n  preset: extended-64k\n  repair_turns: 2\n  model_context_limit: 200000\n  model_output_limit: 32768\n", encoding="utf-8")
    cfg_ml, _ = load_project_config(str(tmp_path))
    assert cfg_ml.budget.profile_name == "extended-64k" and cfg_ml.budget.repair_turns == 2 and cfg_ml.budget.api_max_tokens == 32_768
    overlaid = cfg_ml.budget.with_model_limits(output_limit=8_192)
    assert overlaid.profile_name == "extended-64k" and overlaid.repair_turns == 2 and overlaid.api_max_tokens == 8_192


def test_workspace_span_normalization_and_merged_backend_budget():
    assert FileSpanSpec(path="./src\\Page.tsx", start_line=260, end_line=100).normalized() == FileSpanSpec(
        path="src/Page.tsx", start_line=100, end_line=260
    )
    seed = ScopeSeedSpec(scope_id="main", files=(FileSpanSpec(path="src/Page.tsx"),), symbols=("onSave",))
    assert seed.scope_id == "main" and seed.symbols == ("onSave",)
    assert merge_line_spans([(10, 20), (15, 25), (26, 30), (40, 42)]) == [(10, 30), (40, 42)]

    n_create = NodeSpanMeta("m:1", "method", "create", "src/OrderCtrl.java", 2, 15, 0)
    n_shared = NodeSpanMeta("m:2", "method", "validate", "src/OrderSvc.java", 10, 49, 1)
    n_nested = NodeSpanMeta("m:3", "function", "innerCheck", "src/OrderSvc.java", 20, 35, 2)
    n_huge = NodeSpanMeta("m:4", "method", "recalc", "src/OrderSvc.java", 100, 350, 1)
    n_missing = NodeSpanMeta("m:5", "method", "legacyHook", "src/OrderSvc.java", 0, 0, 1)
    n_class = NodeSpanMeta("c:1", "class", "OrderSvc", "src/OrderSvc.java", 1, 400, 1)
    n_xml = NodeSpanMeta("x:1", "function", "OrderMapper", "mapper/Order.xml", 1, 90, 2)

    meta1 = CallTreeMeta("route:1", "route", (n_create, n_shared, n_nested, n_huge, n_class, n_xml))
    meta2 = CallTreeMeta("route:2", "route", (n_shared, n_missing))
    assert meta1.estimate_backend_lines() == 154 and meta1.estimate_backend_tokens() == 154 * 12
    assert meta2.estimate_backend_lines() == 65
    assert estimate_merged_backend_budget([meta1, meta2]) == (179, 179 * 12)


def test_manifest_v3_load_sharding_and_seed_specs(tmp_path: Path):
    repo, payload = _build_clean_manifest_repo(tmp_path)
    _write_json(repo / DEFAULT_MANIFEST_REL_PATH, payload)

    assert has_manifest_v3(str(repo)) is True
    assert len(resolve_manifest_v3_paths(str(repo))) == 1

    loader = ManifestLoader()
    manifest, fp = loader.load(str(repo))
    assert manifest is not None and len(fp) == 12 and len(manifest.features) == 1

    feat = manifest.features[0]
    assert feat.dict_codes == ["channel_type", "channel_status"]
    assert feat.effective_permissions() == ["channel:manage", "channel:delete"]
    assert feat.all_private_files() == ["src/pages/ChannelsPage.tsx", "src/components/ChannelForm.tsx"]

    seeds = feat.to_scope_seeds()
    assert seeds[0].symbols == ("ChannelsPage", "handleDelete") and seeds[0].handler_symbols == ()
    assert seeds[0].files == (FileSpanSpec("src/pages/ChannelsPage.tsx", 1, 6),)
    assert seeds[1].symbols == () and seeds[1].handler_symbols == ("handleSubmit",)
    assert extract_handler_symbol("#onQuery(row)") == "onQuery"
    assert ManifestValidator().validate_manifest(str(repo), manifest) == {}

    (repo / DEFAULT_MANIFEST_REL_PATH).unlink()
    shard_dir = repo / ".casebuilder" / "manifest"
    _write_json(shard_dir / "a_channels.json", payload)
    _write_json(
        shard_dir / "b_backend_only.json",
        {
            "version": 3,
            "features": [{"feature_id": "billing_job", "title": "账单批处理", "scopes": [{"scope_id": "job", "endpoints": [{"method": "RPC", "path": "Billing.run"}]}]}],
        },
    )
    sharded, fp2 = loader.load(str(repo))
    assert sharded is not None and fp2 != fp
    assert [f.feature_id for f in sharded.features] == ["channels_page", "billing_job"]
    assert ManifestValidator().validate_manifest(str(repo), sharded) == {}

    _write_json(shard_dir / "c_dup.json", payload)
    with pytest.raises(ValueError, match="重复 feature_id"):
        loader.load(str(repo))


def test_manifest_v3_strict_schema_version_and_uniqueness(tmp_path: Path):
    loader = ManifestLoader()
    _write_json(tmp_path / DEFAULT_MANIFEST_REL_PATH, {"version": 2, "entries": []})
    with pytest.raises(ValueError, match="features"):
        loader.load(str(tmp_path))

    _write_json(tmp_path / DEFAULT_MANIFEST_REL_PATH, {"version": 2, "features": []})
    with pytest.raises(ValueError, match="version=3"):
        loader.load(str(tmp_path))

    with pytest.raises(Exception):
        ManifestV3.model_validate({"version": 3, "features": [{"feature_id": "f1", "title": "F1", "component_path": "src/Old.tsx", "scopes": [{"scope_id": "main"}]}]})
    with pytest.raises(ValueError, match="scopes"):
        ManifestV3.model_validate({"version": 3, "features": [{"feature_id": "f1", "title": "F1", "scopes": []}]})
    with pytest.raises(ValueError, match="重复 scope_id"):
        ManifestV3.model_validate({"version": 3, "features": [{"feature_id": "f1", "title": "F1", "scopes": [{"scope_id": "dup"}, {"scope_id": "dup"}]}]})
    with pytest.raises(ValueError, match="非法区间"):
        ManifestV3.model_validate({"version": 3, "features": [{"feature_id": "f1", "title": "F1", "scopes": [{"scope_id": "main", "files": [{"path": "src/A.tsx", "lines": [20, 10]}]}]}]})


def test_manifest_v3_mechanical_gates_and_zero_full_read(tmp_path: Path, monkeypatch):
    repo, payload = _build_clean_manifest_repo(tmp_path)
    (repo / "src" / "pages" / "Other.tsx").write_text("export function Other() { return <button>其他</button>; }\n", encoding="utf-8")
    (repo / "src" / "components" / "ExtraWidget.tsx").write_text("export function ExtraWidget() { return <button>扩展</button>; }\n", encoding="utf-8")

    bad = json.loads(json.dumps(payload))
    feat = bad["features"][0]
    feat["widget_refs"].append({"tag": "extra-widget", "file": "src/components/ExtraWidget.tsx"})
    s_main, s_form = feat["scopes"][0], feat["scopes"][1]

    s_main["files"].extend([
        {"path": "../secret.txt"},
        {"path": "src/pages/Missing.tsx"},
        {"path": "src/components/ConfirmDialog.tsx"},
        {"path": "src/pages/ChannelsPage.tsx", "lines": [1, 999]},
    ])
    s_main["actions"].extend([
        {"name": "跨文件本地按钮", "file": "src/pages/Other.tsx", "line": 1, "origin": "local"},
        {"name": "未登记组件按钮", "file": "src/pages/Other.tsx", "line": 1, "origin": "widget"},
        {"name": "裸组件按钮", "origin": "widget"},
        {"name": "未登记标签组件按钮", "origin": "widget", "widget_tag": "ghost-dialog"},
        {"name": "错配标签组件按钮", "origin": "widget", "file": "src/components/ConfirmDialog.tsx", "widget_tag": "extra-widget"},
        {"name": "{{ row.label }}", "handler": "handleDelete", "file": "src/pages/ChannelsPage.tsx", "line": 4, "origin": "local"},
    ])
    s_main["endpoints"].append({"method": "POST", "path": "/api/v1/items/{id}"})
    s_form["endpoints"].extend([
        {"method": "POST", "path": "/items/:id/"},
        {"method": "GET", "path": "/items/:id"},
        {"method": "IPC", "path": "orphan_cmd", "line": 10},
        {"method": "IPC", "path": "oob_cmd", "file": "src/components/ChannelForm.tsx", "line": 50},
        {"method": "IPC", "path": "hallucinated_cmd", "callee": "ghostFn", "file": "src/components/ChannelForm.tsx", "line": 1},
    ])

    issues = ManifestValidator(normalizer=PathNormalizer(global_prefixes=["/api/v1"])).validate_feature(
        str(repo), ManifestV3.model_validate(bad).features[0]
    )
    for expected in (
        ("越界", "secret.txt"),
        ("不存在", "Missing.tsx"),
        ("混入了共用组件", "ConfirmDialog.tsx"),
        ("超出文件总行数", "999"),
        ("无 primary_file 隐式特权", "跨文件本地按钮"),
        ("widget_refs", "未登记组件按钮"),
        ("缺少 file 或 widget_tag", "裸组件按钮"),
        ("widget_tag=`ghost-dialog`", "未登记标签组件按钮"),
        ("不一致", "错配标签组件按钮"),
        ("模板插值占位符", "{{ row.label }}"),
        ("缺少 file", "orphan_cmd"),
        ("行号越界", "oob_cmd"),
        ("未匹配到", "hallucinated_cmd"),
    ):
        assert any(expected[0] in m and expected[1] in m for m in issues), f"Missing {expected} in {issues}"
    # Cross-scope endpoint sharing is allowed for business-atomic scopes (deduplicated by Planner/Reducer)
    assert not any("归一化冲突" in m for m in issues)

    # Duplicate endpoints within the SAME scope are deduplicated automatically
    dup_ep_manifest = ManifestV3.model_validate({
        "version": 3,
        "features": [{
            "feature_id": "f_dup_ep",
            "title": "同原子重复端点去重",
            "scopes": [{
                "scope_id": "list_query",
                "endpoints": [
                    {"method": "get", "path": "/items/list"},
                    {"method": "GET", "path": "/items/list"},
                    {"method": "GET", "path": "/items/meta"},
                ],
            }],
        }],
    })
    assert [(e.method, e.path) for e in dup_ep_manifest.features[0].scopes[0].endpoints] == [
        ("GET", "/items/list"),
        ("GET", "/items/meta"),
    ]

    # Line-span containment & zero primary_file implicit privilege
    span_bad = json.loads(json.dumps(payload))
    span_bad["features"][0]["scopes"][0]["actions"].append(
        {"name": "越区按钮", "handler": "onOpen", "file": "src/pages/ChannelsPage.tsx", "line": 9, "origin": "local"}
    )
    assert any("未落入该闭环声明的行区间" in m for m in ManifestValidator().validate_feature(str(repo), ManifestV3.model_validate(span_bad).features[0]))

    no_priv = json.loads(json.dumps(payload))
    no_priv["features"][0]["scopes"][1]["files"] = [{"path": "src/components/ChannelForm.tsx"}]
    no_priv["features"][0]["scopes"][1]["actions"].append(
        {"name": "主文件按钮", "handler": "onOpen", "file": "src/pages/ChannelsPage.tsx", "line": 9, "origin": "local"}
    )
    assert any("不在该闭环 files[] 范围内" in m for m in ManifestValidator().validate_feature(str(repo), ManifestV3.model_validate(no_priv).features[0]))

    # Zero full-file cache warming during validation
    ridx = RepoIndex(str(repo))

    def _forbid_full_cache(*_a, **_kw):
        raise AssertionError("ManifestValidator must stream windows/line counts without warming RepoIndex full-file cache")

    monkeypatch.setattr(ridx, "read_lines", _forbid_full_cache)
    monkeypatch.setattr(ridx, "read_text", _forbid_full_cache)
    monkeypatch.setattr(ridx, "line_count", _forbid_full_cache)
    assert ManifestValidator(repo_index=ridx).validate_manifest(str(repo), ManifestV3.model_validate(payload)) == {}


def test_p2_input_hash_invalidates_on_rule_text_dict_items_title_and_siblings(tmp_path: Path):
    from case_builder.config import PipelineConfig
    from case_builder.manifest import EndpointSpec, FeatureSpec, ScopeFileSpec, ScopeSpec
    from case_builder.planner import TaskPlanner
    from case_builder.scheduler import TaskEngine
    from case_builder.workspace.graph_store import GraphStore

    (tmp_path / ".casebuilder").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.vue").write_text("<template>A</template>\n", encoding="utf-8")
    (tmp_path / ".casebuilder" / "rules.yml").write_text("rules:\n  - id: r1\n    role: writer\n    text: RULE V1\n", encoding="utf-8")
    dict_path = tmp_path / "dicts.json"
    dict_path.write_text(json.dumps({"ORDER_STATUS": {"dict_name": "Status", "items": [{"value": "1", "label": "Open"}]}}), encoding="utf-8")
    manifest_path = tmp_path / ".casebuilder" / "manifest.json"
    manifest_path.write_text(json.dumps({
        "version": 3,
        "features": [{"feature_id": "f1", "title": "Title V1", "entry_ref": "/v1", "scopes": [{"scope_id": "s1", "files": [{"path": "src/a.vue"}]}]}],
    }), encoding="utf-8")

    cfg = PipelineConfig(project_root=str(tmp_path), output_dir=str(tmp_path / "out"), dict_file=str(dict_path), auto_index=False, include_user_rules=False)
    e1 = TaskEngine(cfg)
    h_base = e1.planner.plan_feature(e1.scan_features()[0]).analyze_tasks[0].input_hash

    (tmp_path / ".casebuilder" / "rules.yml").write_text("rules:\n  - id: r1\n    role: writer\n    text: RULE V2 CHANGED\n", encoding="utf-8")
    e2 = TaskEngine(cfg)
    h_rule = e2.planner.plan_feature(e2.scan_features()[0]).analyze_tasks[0].input_hash
    assert h_rule != h_base

    dict_path.write_text(json.dumps({"ORDER_STATUS": {"dict_name": "Status", "items": [{"value": "1", "label": "Closed"}]}}), encoding="utf-8")
    e3 = TaskEngine(cfg)
    h_dict = e3.planner.plan_feature(e3.scan_features()[0]).analyze_tasks[0].input_hash
    assert h_dict != h_rule

    manifest_path.write_text(json.dumps({
        "version": 3,
        "features": [{"feature_id": "f1", "title": "Title V2", "entry_ref": "/v2", "scopes": [{"scope_id": "s1", "files": [{"path": "src/a.vue"}]}]}],
    }), encoding="utf-8")
    e4 = TaskEngine(cfg)
    h_meta = e4.planner.plan_feature(e4.scan_features()[0]).analyze_tasks[0].input_hash
    assert h_meta != h_dict

    for name in ("x.vue", "y.vue"):
        (tmp_path / "src" / name).write_text("<template>X</template>\n" * 600, encoding="utf-8")
    planner = TaskPlanner(project_root=str(tmp_path), client_root=str(tmp_path), graph_store=GraphStore(str(tmp_path), auto_index=False), budget_profile=ModelBudgetProfile.from_preset("compact-16k"))
    p_sib1 = planner.plan_feature(FeatureSpec(feature_id="fs", title="Sib", scopes=[
        ScopeSpec(scope_id="s1", title="S1", files=[ScopeFileSpec(path="src/x.vue")], endpoints=[EndpointSpec(method="GET", path="/api/s1")]),
        ScopeSpec(scope_id="s2", title="OldS2", files=[ScopeFileSpec(path="src/y.vue")], endpoints=[EndpointSpec(method="POST", path="/api/old")]),
    ]), include_testcases=False)
    p_sib2 = planner.plan_feature(FeatureSpec(feature_id="fs", title="Sib", scopes=[
        ScopeSpec(scope_id="s1", title="S1", files=[ScopeFileSpec(path="src/x.vue")], endpoints=[EndpointSpec(method="GET", path="/api/s1")]),
        ScopeSpec(scope_id="s2", title="NewS2", files=[ScopeFileSpec(path="src/y.vue")], endpoints=[EndpointSpec(method="POST", path="/api/new")]),
    ]), include_testcases=False)
    assert p_sib1.analyze_tasks[0].input_hash != p_sib2.analyze_tasks[0].input_hash


def test_p2_norm_rel_path_collapses_dotdot_and_slashes_closing_widget_bypass(tmp_path: Path):
    from case_builder.manifest import FeatureSpec, ScopeFileSpec, ScopeSpec, WidgetRefSpec
    from case_builder.utils import norm_rel_path

    assert norm_rel_path("src/views/../components/W.vue") == "src/components/W.vue"
    assert norm_rel_path("src//components/W.vue") == "src/components/W.vue"
    assert norm_rel_path("./.casebuilder/manifest.json") == ".casebuilder/manifest.json"
    assert norm_rel_path("../outside.py") == "../outside.py"

    (tmp_path / "src" / "components").mkdir(parents=True)
    (tmp_path / "src" / "views").mkdir(parents=True)
    (tmp_path / "src" / "components" / "W.vue").write_text("<template>W</template>\n", encoding="utf-8")
    (tmp_path / "src" / "views" / "P.vue").write_text("<template>P</template>\n", encoding="utf-8")
    feat = FeatureSpec(
        feature_id="f_w", title="W",
        widget_refs=[WidgetRefSpec(tag="W", file="src/components/W.vue")],
        scopes=[ScopeSpec(scope_id="s1", files=[
            ScopeFileSpec(path="src/views/P.vue"),
            ScopeFileSpec(path="src/views/../components/W.vue"),
        ])],
    )
    issues = ManifestValidator().validate_feature(str(tmp_path), feat)
    assert any("widget_refs" in m for m in issues)


def test_p2_budget_with_equal_context_and_output_limit_preserves_stage2_prefix_cache():
    bp = ModelBudgetProfile.from_preset("compact-16k").with_model_limits(context_limit=32_768, output_limit=32_768)
    assert bp.max_output_tokens == 8_192
    assert bp.api_max_tokens == 32_768
    assert bp.stage2_prefix_cache_tokens == 16_000
