"""Tests for pure pre-compiled v2 manifest frontend adapter, root resolution, and 0-LLM audit same-ruler planning."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from case_builder.audit import AuditRunner
from case_builder.config import ProjectConfig
from case_builder.frontend import (
    ManifestClientAdapter,
    has_client_manifest,
    resolve_client_root,
    resolve_manifest_paths,
    resolve_project_root,
)


def test_resolve_project_and_client_root_prefers_manifest_location(tmp_path: Path):
    """resolve_project_root and resolve_client_root prioritize `.casebuilder/entries.json` locations."""
    outer = tmp_path / "workspace"
    sub = outer / "my-app"
    (sub / ".casebuilder").mkdir(parents=True)
    (sub / ".casebuilder" / "entries.json").write_text(json.dumps({"version": 2, "entries": []}), encoding="utf-8")

    assert Path(resolve_project_root(str(outer))).resolve() == sub.resolve()
    assert Path(resolve_client_root(str(sub), None)).resolve() == sub.resolve()
    assert has_client_manifest(str(sub)) is True
    assert len(resolve_manifest_paths(str(sub))) == 1

    # Nested frontend subdir carrying `.casebuilder/entries.json` is auto-detected
    split = tmp_path / "split_repo"
    (split / "frontend" / ".casebuilder").mkdir(parents=True)
    (split / "frontend" / ".casebuilder" / "entries.json").write_text(
        json.dumps({"version": 2, "entries": []}), encoding="utf-8"
    )
    assert Path(resolve_client_root(str(split), None)).resolve() == (split / "frontend").resolve()


def test_manifest_adapter_entries_ui_blocks_endpoints_and_sandbox(tmp_path: Path):
    """ManifestClientAdapter discovers real v2 entries, builds per-file SourceBlockSpec, and blocks path escapes."""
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
    assert calls[0].section_id == "main"

    issues = adapter.validate_entry_integrity(str(repo), "client/views/MainView.fxml")
    assert any("越界" in msg and "secret.txt" in msg for msg in issues)


def test_manifest_adapter_schema_validation_and_drift_detection(tmp_path: Path):
    """Invalid manifests fail fast; missing files, out-of-range lines, and hallucinated callsites are flagged."""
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
    from case_builder.entities import CodeAnchor
    from case_builder.languages import fence_language_for_path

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
                        {"method": "GET", "path": "/api/order/id", "api_file": "ui/Ctrl.java", "source_line": 2},
                        {"method": "POST", "path": "/api/job/do", "api_file": "ui/Ctrl.java", "source_line": 2},
                        {"method": "POST", "path": "/item/getBidItem", "api_file": "ui/Ctrl.java", "source_line": 7},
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


def test_manifest_adapter_uses_only_declared_section_actions(tmp_path: Path):
    """ManifestClientAdapter trusts declared section.actions strictly and does NOT fall back to heuristic markup scanning."""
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


def test_audit_uses_zero_llm_planner_for_per_task_same_ruler_metrics(tmp_path: Path):
    """AuditRunner evaluates max_prompt_slice_chars and task counts per 0-LLM planned Task rather than unsplit whole-page blobs."""
    (tmp_path / ".casebuilder").mkdir()
    (tmp_path / ".codegraph").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "backend").mkdir()

    ep_lines = []
    endpoints_sec1 = []
    endpoints_sec2 = []
    nodes = []
    edges = []

    for i in range(1, 11):
        ep_lines.append(f"export const callOp{i} = () => fetch('/api/mod/op{i}');")
        ep_spec = {"method": "POST", "path": f"/api/mod/op{i}", "callee_name": f"callOp{i}", "api_file": "src/HeavyPage.tsx", "source_line": i}
        (endpoints_sec1 if i <= 5 else endpoints_sec2).append(ep_spec)

        be_rel = f"backend/Op{i}Controller.java"
        body = f"class Op{i}Controller {{\n  public void op{i}() {{\n" + f"    String pad = \"{'z' * 80}\";\n" * 40 + "  }\n}\n"
        (tmp_path / be_rel).write_text(body, encoding="utf-8")
        nodes.append((f"route:{i}", "route", f"POST /api/mod/op{i}", f"POST /api/mod/op{i}", be_rel, "java", 2, 43))
        nodes.append((f"fn:{i}", "method", f"op{i}", f"Op{i}Controller.op{i}", be_rel, "java", 2, 43))
        edges.append((f"route:{i}", f"fn:{i}", "references"))

    (tmp_path / "src" / "HeavyPage.tsx").write_text("\n".join(ep_lines) + "\n", encoding="utf-8")
    (tmp_path / ".casebuilder" / "entries.json").write_text(
        json.dumps({
            "version": 2,
            "entries": [{
                "entry_id": "heavy_kb",
                "entry_title": "重型知识库页",
                "route_path": "/kb",
                "component_path": "src/HeavyPage.tsx",
                "sections": [
                    {"section_id": "sec1", "title": "列表区", "files": ["src/HeavyPage.tsx"], "endpoints": endpoints_sec1},
                    {"section_id": "sec2", "title": "配置弹窗", "files": ["src/HeavyPage.tsx"], "endpoints": endpoints_sec2},
                ],
            }],
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    conn = sqlite3.connect(str(tmp_path / ".codegraph" / "codegraph.db"))
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT, language TEXT, start_line INT, end_line INT)")
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT)")
    conn.executemany("INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)", nodes)
    conn.executemany("INSERT INTO edges (source, target, kind) VALUES (?, ?, ?)", edges)
    conn.commit()
    conn.close()

    report = AuditRunner.run(str(tmp_path))
    m = report.metrics
    assert m.total_entries == 1
    assert m.matched_unique_routes == 10
    # 10 routes across 2 sections of 5 routes each -> 0-LLM planner produces 2 Tasks (5 routes each <= 6)
    assert m.total_planned_tasks == 2
    assert m.max_task_routes == 5
    assert m.max_task_exec_chars > 0
    assert m.max_prompt_slice_chars <= 36_000
    assert not any(c.cluster_id == "INV04_FANOUT_OVERFLOW" for c in report.clusters)
