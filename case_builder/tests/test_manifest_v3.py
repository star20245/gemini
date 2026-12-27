"""Unit tests for Manifest v3 (`Feature -> Scope`) schema, sharded loader, and 5 zero-render mechanical gates."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from case_builder.manifest import (
    DEFAULT_MANIFEST_REL_PATH,
    ManifestLoader,
    ManifestV3,
    ManifestValidator,
    extract_handler_symbol,
    has_manifest_v3,
    resolve_manifest_v3_paths,
)
from case_builder.workspace import FileSpanSpec, PathNormalizer, RepoIndex


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _build_clean_repo(tmp_path: Path) -> tuple[Path, dict]:
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "src" / "components").mkdir(parents=True)

    page_lines = [
        "export function ChannelsPage() {",
        "  const loadChannels = () => invoke('get_channels');",
        "  const handleDelete = (row) => invoke('delete_channel', row.id);",
        "  return <button onClick={() => handleDelete(row)}>删除</button>;",
        "  // <button onClick={oldBatchDel}>批量删除</button>",
        "}",
        "// --- modal section below (L7-L12) ---",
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


def test_manifest_v3_clean_load_helpers_and_sharded_discovery(tmp_path: Path):
    repo, payload = _build_clean_repo(tmp_path)
    _write_json(repo / DEFAULT_MANIFEST_REL_PATH, payload)

    assert has_manifest_v3(str(repo)) is True
    assert len(resolve_manifest_v3_paths(str(repo))) == 1

    loader = ManifestLoader()
    manifest, fp = loader.load(str(repo))
    assert manifest is not None and len(fp) == 12
    assert len(manifest.features) == 1

    feat = manifest.features[0]
    assert feat.dict_codes == ["channel_type", "channel_status"]
    assert feat.effective_permissions() == ["channel:manage", "channel:delete"]
    assert feat.all_private_files() == ["src/pages/ChannelsPage.tsx", "src/components/ChannelForm.tsx"]

    seeds = feat.to_scope_seeds()
    assert seeds[0].scope_id == "main_list"
    assert seeds[0].symbols == ("ChannelsPage", "handleDelete")
    assert seeds[0].handler_symbols == ()
    assert seeds[0].files == (FileSpanSpec("src/pages/ChannelsPage.tsx", 1, 6),)
    # Scope 2 had empty symbols[] -> keeps symbols=() and places active local handler in handler_symbols
    assert seeds[1].symbols == ()
    assert seeds[1].handler_symbols == ("handleSubmit",)
    assert extract_handler_symbol("#onQuery(row)") == "onQuery"

    # Zero-drift clean validation
    validator = ManifestValidator()
    assert validator.validate_manifest(str(repo), manifest) == {}

    # Sharded `.casebuilder/manifest/*.json` merges cleanly and enforces global feature_id uniqueness
    (repo / DEFAULT_MANIFEST_REL_PATH).unlink()
    shard_dir = repo / ".casebuilder" / "manifest"
    _write_json(shard_dir / "a_channels.json", payload)
    _write_json(
        shard_dir / "b_backend_only.json",
        {
            "version": 3,
            "features": [
                {
                    "feature_id": "billing_job",
                    "title": "账单批处理",
                    "scopes": [{"scope_id": "job", "files": [], "endpoints": [{"method": "RPC", "path": "Billing.run"}]}],
                }
            ],
        },
    )
    sharded, fp2 = loader.load(str(repo))
    assert sharded is not None and fp2 != fp
    assert [f.feature_id for f in sharded.features] == ["channels_page", "billing_job"]
    assert validator.validate_manifest(str(repo), sharded) == {}

    # Cross-shard duplicate feature_id fails fast
    _write_json(shard_dir / "c_dup.json", payload)
    with pytest.raises(ValueError, match="重复 feature_id"):
        loader.load(str(repo))


def test_manifest_v3_rule1_strict_version_extra_forbid_and_uniqueness(tmp_path: Path):
    loader = ManifestLoader()

    # Rejects version=2 / legacy entries[]
    _write_json(tmp_path / DEFAULT_MANIFEST_REL_PATH, {"version": 2, "entries": []})
    with pytest.raises(ValueError, match="features"):
        loader.load(str(tmp_path))

    _write_json(tmp_path / DEFAULT_MANIFEST_REL_PATH, {"version": 2, "features": []})
    with pytest.raises(ValueError, match="version=3"):
        loader.load(str(tmp_path))

    # Rejects unknown/legacy fields via ConfigDict(extra="forbid")
    with pytest.raises(Exception):
        ManifestV3.model_validate({
            "version": 3,
            "features": [{
                "feature_id": "f1",
                "title": "F1",
                "component_path": "src/Old.tsx",
                "scopes": [{"scope_id": "main"}],
            }],
        })

    # Rejects empty scopes[], duplicate scope_id, and inverted lines
    with pytest.raises(ValueError, match="scopes"):
        ManifestV3.model_validate({"version": 3, "features": [{"feature_id": "f1", "title": "F1", "scopes": []}]})

    with pytest.raises(ValueError, match="重复 scope_id"):
        ManifestV3.model_validate({
            "version": 3,
            "features": [{
                "feature_id": "f1",
                "title": "F1",
                "scopes": [{"scope_id": "dup"}, {"scope_id": "dup"}],
            }],
        })

    with pytest.raises(ValueError, match="非法区间"):
        ManifestV3.model_validate({
            "version": 3,
            "features": [{
                "feature_id": "f1",
                "title": "F1",
                "scopes": [{"scope_id": "main", "files": [{"path": "src/A.tsx", "lines": [20, 10]}]}],
            }],
        })


def test_manifest_v3_rules_2_to_5_mechanical_gates_and_zero_full_read(tmp_path: Path, monkeypatch):
    repo, payload = _build_clean_repo(tmp_path)
    (repo / "src" / "pages" / "Other.tsx").write_text("export function Other() { return <button>其他</button>; }\n", encoding="utf-8")
    (repo / "src" / "components" / "ExtraWidget.tsx").write_text("export function ExtraWidget() { return <button>扩展</button>; }\n", encoding="utf-8")

    # Mutate clean manifest to trigger every rule 2-5 violation at once
    bad = json.loads(json.dumps(payload))
    feat = bad["features"][0]
    feat["widget_refs"].append({"tag": "extra-widget", "file": "src/components/ExtraWidget.tsx"})
    s_main, s_form = feat["scopes"][0], feat["scopes"][1]

    # Rule 2: sandbox escape + missing file + widget_ref leaked into scope.files + line span OOB
    s_main["files"].extend([
        {"path": "../secret.txt"},
        {"path": "src/pages/Missing.tsx"},
        {"path": "src/components/ConfirmDialog.tsx"},
        {"path": "src/pages/ChannelsPage.tsx", "lines": [1, 999]},
    ])
    # Rule 3: local action outside scope.files, widget action missing both file/tag, unregistered tag, file/tag mismatch, mustache
    s_main["actions"].extend([
        {"name": "跨文件本地按钮", "file": "src/pages/Other.tsx", "line": 1, "origin": "local"},
        {"name": "跨行区间按钮", "handler": "onOpen", "file": "src/pages/ChannelsPage.tsx", "line": 9, "origin": "local"},
        {"name": "未登记组件按钮", "file": "src/pages/Other.tsx", "line": 1, "origin": "widget"},
        {"name": "裸组件按钮", "origin": "widget"},
        {"name": "未登记标签组件按钮", "origin": "widget", "widget_tag": "ghost-dialog"},
        {"name": "错配标签组件按钮", "origin": "widget", "file": "src/components/ConfirmDialog.tsx", "widget_tag": "extra-widget"},
        {"name": "{{ row.label }}", "handler": "handleDelete", "file": "src/pages/ChannelsPage.tsx", "line": 4, "origin": "local"},
    ])
    # Rule 4: cross-scope normalized endpoint collision (/api/v1/items/{id} vs /items/:id/)
    s_main["endpoints"].append({"method": "POST", "path": "/api/v1/items/{id}"})
    s_form["endpoints"].append({"method": "POST", "path": "/items/:id/"})
    # Same path different HTTP method MUST NOT conflict
    s_form["endpoints"].append({"method": "GET", "path": "/items/:id"})

    # Rule 5: missing file with line > 0, out-of-range line, and mismatched ±3 window anchor
    s_form["endpoints"].extend([
        {"method": "IPC", "path": "orphan_cmd", "line": 10},
        {"method": "IPC", "path": "oob_cmd", "file": "src/components/ChannelForm.tsx", "line": 50},
        {"method": "IPC", "path": "hallucinated_cmd", "callee": "ghostFn", "file": "src/components/ChannelForm.tsx", "line": 1},
    ])

    manifest = ManifestV3.model_validate(bad)
    norm = PathNormalizer(global_prefixes=["/api/v1"])
    issues = ManifestValidator(normalizer=norm).validate_feature(str(repo), manifest.features[0])

    assert any("越界" in m and "secret.txt" in m for m in issues)
    assert any("Missing.tsx" in m and "不存在" in m for m in issues)
    assert any("ConfirmDialog.tsx" in m and "混入了共用组件" in m for m in issues)
    assert any("超出文件总行数" in m and "999" in m for m in issues)
    assert any("跨文件本地按钮" in m and "无 primary_file 隐式特权" in m for m in issues)
    assert any("未登记组件按钮" in m and "widget_refs" in m for m in issues)
    assert any("裸组件按钮" in m and "缺少 file 或 widget_tag" in m for m in issues)
    assert any("未登记标签组件按钮" in m and "widget_tag=`ghost-dialog`" in m for m in issues)
    assert any("错配标签组件按钮" in m and "不一致" in m for m in issues)
    assert any("模板插值占位符" in m for m in issues)
    assert any("/items/:id/" in m and "归一化冲突" in m for m in issues)
    assert not any("GET /items/:id" in m and "归一化冲突" in m for m in issues)
    assert any("orphan_cmd" in m and "缺少 file" in m for m in issues)
    assert any("oob_cmd" in m and "行号越界" in m for m in issues)
    assert any("hallucinated_cmd" in m and "未匹配到" in m for m in issues)

    # Widget action referencing registered widget_tag with empty file is allowed
    tag_only = json.loads(json.dumps(payload))
    tag_only["features"][0]["scopes"][0]["actions"].append(
        {"name": "仅标签组件按钮", "origin": "widget", "widget_tag": "confirm-dialog"}
    )
    assert ManifestValidator().validate_feature(str(repo), ManifestV3.model_validate(tag_only).features[0]) == []

    # Specifically verify local action outside explicit line span [1, 6] is caught cleanly
    span_bad = json.loads(json.dumps(payload))
    span_bad["features"][0]["scopes"][0]["actions"].append({
        "name": "越区按钮",
        "handler": "onOpen",
        "file": "src/pages/ChannelsPage.tsx",
        "line": 9,
        "origin": "local",
    })
    span_issues = ManifestValidator().validate_feature(str(repo), ManifestV3.model_validate(span_bad).features[0])
    assert any("越区按钮" in m and "未落入该闭环声明的行区间" in m for m in span_issues)

    # Verify primary_file has NO implicit privilege when omitted from scope.files[]
    no_priv = json.loads(json.dumps(payload))
    no_priv["features"][0]["scopes"][1]["files"] = [{"path": "src/components/ChannelForm.tsx"}]
    no_priv["features"][0]["scopes"][1]["actions"].append({
        "name": "主文件按钮",
        "handler": "onOpen",
        "file": "src/pages/ChannelsPage.tsx",
        "line": 9,
        "origin": "local",
    })
    priv_issues = ManifestValidator().validate_feature(str(repo), ManifestV3.model_validate(no_priv).features[0])
    assert any("主文件按钮" in m and "不在该闭环 files[] 范围内" in m for m in priv_issues)

    # P2-3 guard: ManifestValidator must NEVER warm full-file caches on repo_index during validation
    ridx = RepoIndex(str(repo))

    def _forbid_full_cache(*_args, **_kwargs):
        raise AssertionError("ManifestValidator must stream windows/line counts without warming RepoIndex full-file cache")

    monkeypatch.setattr(ridx, "read_lines", _forbid_full_cache)
    monkeypatch.setattr(ridx, "read_text", _forbid_full_cache)
    monkeypatch.setattr(ridx, "line_count", _forbid_full_cache)
    clean_manifest = ManifestV3.model_validate(payload)
    assert ManifestValidator(repo_index=ridx).validate_manifest(str(repo), clean_manifest) == {}
