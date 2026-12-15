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


def test_no_vue_or_project_leakage_in_core_modules():
    core_files = [
        ROOT / "config.py",
        ROOT / "pipeline.py",
        ROOT / "audit.py",
        ROOT / "context" / "builder.py",
        ROOT / "context" / "catalog.py",
        ROOT / "context" / "rules.py",
        ROOT / "agent" / "critic.py",
        ROOT / "agent" / "ledger.py",
        ROOT / "agent" / "runner.py",
        ROOT / "agent" / "verifier.py",
    ]
    forbidden = (
        "x-page", "custom.js", "bw_", "vue_adapter", ".vue", "beforeDestroy", "templateDir",
        "kb_", "klLibId", "Service/Action",
    )
    for fp in core_files:
        text = fp.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, f"Core purity violation: {token!r} found in {fp}"


def test_no_protocol_or_language_suffix_hardcoding_in_core():
    """Prevent .do/.action and Java-only VO/DTO suffix hardcoding from regressing into core orchestration or GraphStore."""
    orchestration_files = [
        ROOT / "context" / "builder.py",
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


def test_no_obsolete_v2_directories_exist():
    for obsolete in ("client", "graph", "normalizer", "knowledge", "facts", "rules", "profile", "model", "exporter"):
        assert not (ROOT / obsolete).exists(), f"Obsolete v2 directory still exists: {obsolete}"
