"""Unit tests for v5 M1 budget estimators, ModelBudgetProfile, and zero-IO workspace metadata models."""
from __future__ import annotations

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
from case_builder.workspace import (
    CallTreeMeta,
    FileSpanSpec,
    NodeSpanMeta,
    ScopeSeedSpec,
    estimate_merged_backend_budget,
    merge_line_spans,
)


def test_execute_token_estimator_distinguishes_ascii_and_cjk():
    assert est_tokens("") == 0
    assert est_tokens(None) == 0
    # Pure ASCII: 100 chars -> ceil(0.28 * 100) = 28 (exact without IEEE-754 drift)
    assert est_tokens("a" * 100) == 28
    # Pure CJK: 100 chars -> ceil(0.70 * 100) = 70
    assert est_tokens("测" * 100) == 70
    # Mixed: 10 CJK (7.0) + 10 ASCII (2.8) = ceil(9.8) = 10
    assert est_tokens("测试业务规则边界校验" + "0123456789") == 10

    msgs = [
        {"role": "system", "content": "a" * 100},
        {"role": "user", "content": "测" * 100},
    ]
    assert est_messages_tokens(msgs) == 28 + 70 + 8


def test_plan_zero_read_estimators_and_output_budget(tmp_path: Path):
    f = tmp_path / "Page.tsx"
    # Explicitly write LF so file size is 1000 UTF-8 bytes on both Windows and POSIX -> ceil(0.30 * 1000) = 300 tokens
    f.write_text(("x" * 99 + "\n") * 10, encoding="utf-8", newline="\n")
    assert f.stat().st_size == 1000
    assert est_frontend_file_tokens(str(f)) == 300
    # Scaled by half the lines (L1-L5 out of 10 lines) -> 150 tokens
    assert est_frontend_file_tokens(str(f), line_span=(1, 5), total_lines=10) == 150
    assert est_frontend_file_tokens(str(tmp_path / "missing.tsx")) == 0
    assert est_frontend_bytes_tokens(0) == 0
    assert est_frontend_bytes_tokens(300) == 90

    assert est_backend_line_tokens(500) == 6_000
    assert est_output_tokens(active_actions=10, write_targets=2, read_targets=2) == 500 + 700 + 1300 + 700
    assert est_output_tokens(active_actions=10, write_targets=2, read_targets=2, thinking_mode=True) == 5760


def test_model_budget_profile_presets_invariants_and_single_task_fit():
    default = ModelBudgetProfile()
    assert default.profile_name == "standard-32k"
    assert default.peak_input_tokens == 28_500
    assert default.output_split_threshold_tokens == int(16_384 * 0.60)
    assert default.fits_single_task(routes=6, frontend_tokens=7_500, backend_tokens=6_500, output_tokens=9_000) is True
    assert default.fits_single_task(routes=7, frontend_tokens=2_000, backend_tokens=2_000, output_tokens=2_000) is False
    assert default.fits_single_task(routes=2, frontend_tokens=8_000, backend_tokens=2_000, output_tokens=2_000) is False
    assert default.fits_single_task(routes=2, frontend_tokens=2_000, backend_tokens=7_000, output_tokens=2_000) is False
    assert default.fits_single_task(routes=2, frontend_tokens=2_000, backend_tokens=2_000, output_tokens=10_500) is False

    compact = ModelBudgetProfile.from_preset("compact-16k", repair_turns=2)
    assert compact.max_routes_per_task == 4
    assert compact.repair_turns == 2
    assert set(BUDGET_PRESETS.keys()) == {"compact-16k", "standard-32k", "extended-64k"}

    with pytest.raises(ValueError, match="不支持的预算档位"):
        ModelBudgetProfile.from_preset("nonexistent")

    # Invariant: max_backend_tokens >= split_backend_tokens
    clamped = ModelBudgetProfile(split_backend_tokens=10_000, max_backend_tokens=5_000)
    assert clamped.max_backend_tokens == 10_000


def test_token_budget_allocation_and_line_boundary_truncation():
    alloc = allocate_token_budget({"a": 500, "b": 4000, "c": 4000}, 4500)
    assert alloc == {"a": 500, "b": 2000, "c": 2000}

    body = "\n".join(f"line_{i}: " + ("a" * 80) for i in range(1, 21))
    kept, truncated = truncate_to_token_budget(body, 120, truncation_hint="// ... truncated")
    assert truncated is True
    assert kept.endswith("// ... truncated")
    assert est_tokens(kept) <= 130  # close line-boundary cap


def test_workspace_span_normalization_and_merged_backend_budget():
    assert FileSpanSpec(path="./src\\Page.tsx", start_line=260, end_line=100).normalized() == FileSpanSpec(
        path="src/Page.tsx", start_line=100, end_line=260
    )
    seed = ScopeSeedSpec(scope_id="main", files=(FileSpanSpec(path="src/Page.tsx"),), symbols=("onSave",))
    assert seed.scope_id == "main" and seed.symbols == ("onSave",)

    assert merge_line_spans([(10, 20), (15, 25), (26, 30), (40, 42)]) == [(10, 30), (40, 42)]

    n_create = NodeSpanMeta("m:1", "method", "create", "src/OrderCtrl.java", 2, 15, 0)         # 14 lines
    n_shared = NodeSpanMeta("m:2", "method", "validate", "src/OrderSvc.java", 10, 49, 1)       # 40 lines
    n_nested = NodeSpanMeta("m:3", "function", "innerCheck", "src/OrderSvc.java", 20, 35, 2)   # inside shared -> 0 extra
    n_huge = NodeSpanMeta("m:4", "method", "recalc", "src/OrderSvc.java", 100, 350, 1)         # capped at 100 lines
    n_missing = NodeSpanMeta("m:5", "method", "legacyHook", "src/OrderSvc.java", 0, 0, 1)      # missing -> 25 lines
    n_class = NodeSpanMeta("c:1", "class", "OrderSvc", "src/OrderSvc.java", 1, 400, 1)         # excluded non-exec
    n_xml = NodeSpanMeta("x:1", "function", "OrderMapper", "mapper/Order.xml", 1, 90, 2)       # excluded xml

    meta1 = CallTreeMeta("route:1", "route", (n_create, n_shared, n_nested, n_huge, n_class, n_xml))
    meta2 = CallTreeMeta("route:2", "route", (n_shared, n_missing))

    assert meta1.estimate_backend_lines() == 14 + 40 + 100
    assert meta1.estimate_backend_tokens() == 154 * 12
    assert meta2.estimate_backend_lines() == 40 + 25

    merged_lines, merged_tokens = estimate_merged_backend_budget([meta1, meta2])
    assert merged_lines == 14 + 40 + 100 + 25
    assert merged_tokens == 179 * 12


def test_project_config_mounts_model_budget_profile_presets_and_yaml(tmp_path: Path):
    # 1. Default ProjectConfig stays empty with standard-32k budget
    default_cfg = ProjectConfig()
    assert default_cfg.budget == ModelBudgetProfile()
    assert default_cfg.is_empty() is True
    assert default_cfg.fingerprint() == ""

    # 2. String preset shorthand in `.casebuilder.yml`
    yml = tmp_path / ".casebuilder.yml"
    yml.write_text("version: 1\nbudget: compact-16k\n", encoding="utf-8")
    cfg_short, path_short = load_project_config(str(tmp_path))
    assert path_short is not None
    assert cfg_short.budget.profile_name == "compact-16k"
    assert cfg_short.budget.max_routes_per_task == 4
    assert cfg_short.budget.max_frontend_tokens == 4_000
    assert cfg_short.is_empty() is False
    assert cfg_short.fingerprint() != ""
    assert ProjectConfig.model_validate(cfg_short.model_dump()) == cfg_short

    # 3. Mapping with `preset` + field overrides
    yml.write_text(
        "version: 1\nbudget:\n  preset: extended-64k\n  repair_turns: 2\n  max_frontend_tokens: 12000\n",
        encoding="utf-8",
    )
    cfg_preset, _ = load_project_config(str(tmp_path))
    assert cfg_preset.budget.profile_name == "extended-64k"
    assert cfg_preset.budget.max_routes_per_task == 10
    assert cfg_preset.budget.repair_turns == 2
    assert cfg_preset.budget.max_frontend_tokens == 12_000
    assert cfg_preset.fingerprint() != cfg_short.fingerprint()

    # 4. Mapping with `profile_name` matching a preset + override, and direct override without preset
    cfg_named = ProjectConfig.model_validate({"budget": {"profile_name": "compact-16k", "max_routes_per_task": 5}})
    assert cfg_named.budget.max_frontend_tokens == 4_000
    assert cfg_named.budget.max_routes_per_task == 5

    cfg_override = ProjectConfig.model_validate({"budget": {"max_frontend_tokens": 6_000}})
    assert cfg_override.budget.profile_name == "standard-32k"
    assert cfg_override.budget.max_frontend_tokens == 6_000

    # 5. Invalid preset raises on model_validate and falls back cleanly in load_project_config
    with pytest.raises(ValueError, match="不支持的预算档位"):
        ProjectConfig.model_validate({"budget": "nonexistent-preset"})
    with pytest.raises(ValueError, match="不支持的预算档位"):
        ProjectConfig.model_validate({"budget": {"preset": "nonexistent-preset"}})

    yml.write_text("version: 1\nbudget: nonexistent-preset\n", encoding="utf-8")
    cfg_fallback, path_fallback = load_project_config(str(tmp_path))
    assert path_fallback is None
    assert cfg_fallback.is_empty() is True
