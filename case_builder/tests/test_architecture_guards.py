"""Mechanical architecture purity guards for v3-clean."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_no_async_or_httpx_mirrors_in_production():
    for py in ROOT.rglob("*.py"):
        if "tests" in py.parts or "__pycache__" in py.parts:
            continue
        text = py.read_text(encoding="utf-8")
        assert "import asyncio" not in text, f"Forbidden asyncio import in {py}"
        assert "import httpx" not in text, f"Forbidden httpx import in {py}"
        assert "async def " not in text, f"Forbidden async def in {py}"


_DOMAIN_PREFIX_LITERAL_RE = re.compile(r"""["'](?:kb|kl)["']""", re.IGNORECASE)


def test_no_vue_or_project_leakage_in_core_modules():
    core_files = [
        ROOT / "config.py",
        ROOT / "pipeline.py",
        ROOT / "audit.py",
        *(p for p in sorted((ROOT / "context").glob("*.py")) if p.is_file()),
        *(p for p in sorted((ROOT / "agent").glob("*.py")) if p.is_file()),
    ]
    forbidden = (
        "x-page", "custom.js", "bw_", "vue_adapter", ".vue", "beforeDestroy", "templateDir",
        "kb_", "klLibId", "Service/Action",
    )
    for fp in core_files:
        text = fp.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, f"Core purity violation: {token!r} found in {fp}"
        assert _DOMAIN_PREFIX_LITERAL_RE.search(text) is None, (
            f"Forbidden business domain prefix literal ('kb'/'kl') found in {fp}"
        )


def test_no_protocol_or_language_suffix_hardcoding_in_core():
    """Prevent .do/.action and Java-only VO/DTO suffix hardcoding from regressing into core orchestration or GraphStore."""
    orchestration_files = [
        *(p for p in sorted((ROOT / "context").glob("*.py")) if p.is_file()),
        *(p for p in sorted((ROOT / "agent").glob("*.py")) if p.is_file()),
    ]
    proto_re = re.compile(r"\.(?:do|action)(?![a-z0-9_])", re.IGNORECASE)
    java_suffixes = ("vo.java", "vos.java", "dto.java", "dtos.java")

    for fp in orchestration_files:
        text = fp.read_text(encoding="utf-8")
        low = text.lower()
        assert proto_re.search(text) is None, f"Forbidden protocol suffix (.do/.action) hardcoding in {fp}"
        for tok in java_suffixes:
            assert tok not in low, f"Forbidden Java-only suffix {tok!r} found in {fp}"

    graph_store = ROOT / "workspace" / "graph_store.py"
    gs_low = graph_store.read_text(encoding="utf-8").lower()
    for tok in java_suffixes:
        assert tok not in gs_low, f"Forbidden Java-only suffix {tok!r} found in {graph_store}"


def test_core_orchestration_module_size_caps():
    """Prevent core orchestration and progressive-disclosure modules from regrowing into monoliths."""
    line_caps = {
        ROOT / "context" / "builder.py": 700,
        ROOT / "agent" / "loop.py": 450,
        ROOT / "agent" / "runner.py": 700,
        ROOT / "context" / "models.py": 200,
        ROOT / "context" / "formatter.py": 650,
        ROOT / "context" / "progressive.py": 650,
        ROOT / "agent" / "prompts.py": 300,
        ROOT / "agent" / "planner.py": 650,
        ROOT / "agent" / "merger.py": 650,
        ROOT / "frontend" / "manifest.py": 450,
        ROOT / "frontend" / "ui_markup.py": 400,
    }
    for fp, max_lines in line_caps.items():
        assert fp.is_file(), f"Expected refactored module missing: {fp}"
        actual = len(fp.read_text(encoding="utf-8").splitlines())
        assert actual <= max_lines, f"Module bloat guard failed: {fp} has {actual} lines (cap={max_lines})"


def test_no_cross_layer_private_calls_or_text_gap_fallback():
    """Prevent cross-layer private calls, Chinese text-count gap fallbacks, and metadata debug sidechannels."""
    agent_files = [p for p in sorted((ROOT / "agent").glob("*.py")) if p.is_file()]
    for fp in agent_files:
        text = fp.read_text(encoding="utf-8")
        assert "._is_write_slice" not in text, f"Cross-layer private call ._is_write_slice in {fp}"
        assert "from ..context.builder import EntryContext" not in text, (
            f"Agent module {fp} must import EntryContext from context.models, not context.builder"
        )
        assert '"progressive_debug"' not in text and "'progressive_debug'" not in text, (
            f"Forbidden metadata sidechannel progressive_debug in {fp}"
        )

    runner_text = (ROOT / "agent" / "runner.py").read_text(encoding="utf-8")
    for forbidden_count in (
        'source_corpus.count("已截断")',
        'source_corpus.count("已省略")',
        'source_corpus.count("仅索引·未内联源码")',
    ):
        assert forbidden_count not in runner_text, (
            f"Forbidden text-count gap fallback {forbidden_count!r} in runner.py"
        )

    pipeline_text = (ROOT / "pipeline.py").read_text(encoding="utf-8")
    assert "progressive_debug" not in pipeline_text, (
        "Forbidden metadata sidechannel progressive_debug in pipeline.py"
    )


def test_no_obsolete_v2_directories_exist():
    for obsolete in ("client", "graph", "normalizer", "knowledge", "facts", "rules", "profile", "model", "exporter"):
        assert not (ROOT / obsolete).exists(), f"Obsolete v2 directory still exists: {obsolete}"


def test_manifest_adapter_has_no_framework_hardcoding():
    """ManifestClientAdapter must remain strictly framework-agnostic with zero client-framework special cases."""
    manifest_py = ROOT / "frontend" / "manifest.py"
    low = manifest_py.read_text(encoding="utf-8").lower()
    for forbidden in ("javafx", "fxml2vue", "serviceutil", "httputil", "pyqt", "tkinter", "winforms", "android", "uikit"):
        assert forbidden not in low, f"Framework-specific token {forbidden!r} leaked into manifest.py"


def test_ui_markup_has_no_project_or_uilib_hardcoding():
    """Shared declarative UI markup extractor must contain zero project- or UI-library-specific hardcoding."""
    ui_markup_py = ROOT / "frontend" / "ui_markup.py"
    low = ui_markup_py.read_text(encoding="utf-8").lower()
    for forbidden in (
        "project-search", "project-table", "bw-upload", "bw-popup", "bw-form",
        "shjjsys", "el-button", "el-radio", "a-button", "n-button", "t-button", "element-ui",
    ):
        assert forbidden not in low, f"UI-library or project token {forbidden!r} leaked into ui_markup.py"

