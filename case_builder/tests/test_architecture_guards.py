"""Mechanical architecture purity guards for pure v5 Task-First architecture (zero compat layers)."""
from __future__ import annotations

import ast
import importlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_no_async_or_httpx_mirrors_in_production():
    for py in sorted(ROOT.rglob("*.py")):
        if "tests" in py.parts or "__pycache__" in py.parts:
            continue
        text = py.read_text(encoding="utf-8")
        assert "import httpx" not in text and "from httpx" not in text, f"Forbidden httpx import in {py}"
        assert "def chat_turn_async" not in text, f"Forbidden async mirror in {py}"
        assert "async def " not in text, f"Forbidden async coroutine in {py}"


def test_no_vue_or_project_leakage_in_core_modules():
    core_files = [
        ROOT / "budget.py",
        ROOT / "config.py",
        ROOT / "tasks.py",
        ROOT / "manifest.py",
        ROOT / "planner.py",
        ROOT / "context_loader.py",
        ROOT / "scheduler.py",
        ROOT / "audit.py",
        ROOT / "cli.py",
        *(p for p in sorted((ROOT / "context").glob("*.py")) if p.is_file()),
        *(p for p in sorted((ROOT / "agent").glob("*.py")) if p.is_file()),
    ]
    forbidden = ("vueadapter", "el-dialog", "el-table", "v-if=", "v-model", "probecontroller")
    for fp in core_files:
        low = fp.read_text(encoding="utf-8").lower()
        for tok in forbidden:
            assert tok not in low, f"Forbidden framework/project token {tok!r} found in {fp}"


def test_no_protocol_or_language_suffix_hardcoding_in_core():
    """Prevent .do/.action and Java-only VO/DTO suffix hardcoding from regressing into core modules or GraphStore."""
    orchestration_files = [
        ROOT / "manifest.py",
        ROOT / "planner.py",
        ROOT / "context_loader.py",
        ROOT / "scheduler.py",
        *(p for p in sorted((ROOT / "context").glob("*.py")) if p.is_file()),
        *(p for p in sorted((ROOT / "agent").glob("*.py")) if p.is_file()),
    ]
    java_suffixes = ("formvo", "queryvo", "resultvo", "requestdto", "responsedto")
    for fp in orchestration_files:
        low = fp.read_text(encoding="utf-8").lower()
        assert ".do" not in re.findall(r"['\"]\.do['\"]", low), f"Forbidden .do hardcode in {fp}"
        assert ".action" not in re.findall(r"['\"]\.action['\"]", low), f"Forbidden .action hardcode in {fp}"
        for tok in java_suffixes:
            assert tok not in low, f"Forbidden Java-only suffix {tok!r} found in {fp}"

    gs_low = (ROOT / "workspace" / "graph_store.py").read_text(encoding="utf-8").lower()
    for tok in java_suffixes:
        assert tok not in gs_low, f"Forbidden Java-only suffix {tok!r} found in graph_store.py"


def test_no_norm_path_bug_or_debug_sidechannel_in_production():
    """Prevent .lstrip('./') dotfile corruption and progressive_debug sidechannels."""
    for py in sorted(ROOT.rglob("*.py")):
        if "tests" in py.parts or "__pycache__" in py.parts:
            continue
        text = py.read_text(encoding="utf-8")
        assert '.lstrip("./")' not in text and ".lstrip('./')" not in text, f"Use utils.norm_rel_path() in {py}"
        assert "progressive_debug" not in text, f"Forbidden metadata sidechannel progressive_debug in {py}"


def test_strict_v5_import_dag():
    """Enforce strict bottom-up v5 dependency DAG across all production modules via AST."""
    layer_map = {
        "budget": 0,
        "config": 0,
        "entities": 0,
        "languages": 0,
        "tasks": 0,
        "utils": 0,
        "manifest": 1,
        "workspace": 1,
        "context": 2,
        "context_loader": 3,
        "planner": 3,
        "llm": 4,
        "agent": 5,
        "store": 6,
        "scheduler": 7,
        "audit": 7,
        "cli": 7,
    }

    def _layer_of(mod_name: str) -> int:
        parts = [p for p in mod_name.split(".") if p]
        if not parts:
            return -1
        top = parts[1] if parts[0] == "case_builder" and len(parts) > 1 else parts[0]
        return layer_map.get(top, -1)

    violations: list[str] = []
    for py in sorted(ROOT.rglob("*.py")):
        if "tests" in py.parts or "__pycache__" in py.parts or py.name == "__init__.py":
            continue
        rel = py.relative_to(ROOT)
        src_top = rel.parts[0].replace(".py", "")
        src_layer = layer_map.get(src_top, -1)
        assert src_layer >= 0, f"Unregistered production module {rel}; add it to layer_map"
        mod_parts = list(rel.with_suffix("").parts)
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    parent = mod_parts[: max(0, len(mod_parts) - node.level)]
                    target_mod = ".".join([*parent, *(node.module.split(".") if node.module else [])])
                elif node.module and node.module.startswith("case_builder"):
                    target_mod = node.module
                else:
                    continue
                tgt_layer = _layer_of(target_mod)
                if tgt_layer > src_layer:
                    violations.append(f"L{src_layer} {rel}:{node.lineno} -> L{tgt_layer} {target_mod}")
    assert not violations, "v5 DAG upward import violation(s):\n" + "\n".join(violations)


def test_no_obsolete_directories_legacy_modules_or_compat_shims_exist():
    """All obsolete v2/v3/v4 directories, modules, dual-track flags, duck-typed shims, and retired fixtures must stay deleted."""
    for obsolete in ("client", "graph", "normalizer", "knowledge", "facts", "rules", "profile", "model", "exporter", "frontend"):
        assert not (ROOT / obsolete).exists(), f"Obsolete directory still exists: {obsolete}"
    assert not (ROOT / "tests" / "semantic_fixtures").exists(), "Retired semantic_fixtures/ directory must stay deleted"

    deleted_files = (
        ROOT / "pipeline.py",
        ROOT / "context" / "builder.py",
        ROOT / "context" / "formatter.py",
        ROOT / "context" / "progressive.py",
        ROOT / "context" / "models.py",
        ROOT / "agent" / "planner.py",
        ROOT / "agent" / "stage1.py",
        ROOT / "agent" / "stage2.py",
        ROOT / "agent" / "merger.py",
        ROOT / "agent" / "runner.py",
        ROOT / "agent" / "models.py",
    )
    for fp in deleted_files:
        assert not fp.exists(), f"Deleted legacy module regressed: {fp.relative_to(ROOT)}"

    deleted_symbols = (
        "VueAdapter", "GenericClientAdapter", "detect_client_framework", "UIExtractionSection",
        "api_prefix_var_names", "ManifestClientAdapter", "ContextBuilder", "SliceFormatter",
        "UnitProjector", "PageFacts", "UnitScope", "ExecutionPlanner", "ExecutionPlan",
        "SrsSynthesizer", "AssetMerger", "TestCaseSynthesizer", "FeatureRunner",
        "FeatureInvestigator", "PipelineOrchestrator", "ProgressivePolicy", "EntryContext",
        "BehaviorUnitPlan", "PageBehaviorPlan", "reconcile_plan", "should_decompose",
        "build_lightweight_fact_index", "compute_fact_clusters", "build_s1_decompose_prompt",
        "_heal_s4_missing_ui_buttons", "enrich_deterministic_appendix",
        "is_progressive", "is_unit_scoped", "is_unit_scope", "assigned_action_specs",
        "max_steps", "max_critic_retries", "max_unit_workers", "max_tool_turns",
        "max_gate_retries", "max_history_tool_chars", "soft_tool_output_chars",
        "_TaskGateView", "_EntryView", "_ActionView", "_NetworkView", "_UIRulesView",
        "SrsDraftOutput", "SrsDraftWithFlowchartOutput", "FeaturePatchWithFlowchartOutput", "apply_feature_patch",
    )
    for py in sorted(ROOT.rglob("*.py")):
        if "tests" in py.parts or "__pycache__" in py.parts:
            continue
        text = py.read_text(encoding="utf-8")
        for sym in deleted_symbols:
            assert sym not in text, f"Deleted legacy/compat symbol {sym!r} regressed into {py}"

    allowed_pool_files = {ROOT / "scheduler.py", ROOT / "agent" / "loop.py", ROOT / "agent" / "verifier.py"}
    for py in sorted(ROOT.rglob("*.py")):
        if "tests" in py.parts or "__pycache__" in py.parts or py in allowed_pool_files:
            continue
        assert "ThreadPoolExecutor" not in py.read_text(encoding="utf-8"), (
            f"Forbidden nested ThreadPoolExecutor in {py}; all task scheduling must go through scheduler.py"
        )


def test_manifest_v3_planner_and_boundaries():
    """Enforce strict Manifest v3, 0-LLM/0-read planner.py, pure context/, ORM-agnostic GraphStore, and no compat shims."""
    manifest_text = (ROOT / "manifest.py").read_text(encoding="utf-8")
    low = manifest_text.lower()
    for forbidden in ("javafx", "fxml2vue", "serviceutil", "httputil", "pyqt", "tkinter", "winforms", "android", "uikit"):
        assert forbidden not in low, f"Framework-specific token {forbidden!r} leaked into manifest.py"
    for forbidden_ver in ("version == 1", "version == 2", "entries.json", "ui_markup", "allocate_fair_budget"):
        assert forbidden_ver not in manifest_text, f"Forbidden v1/v2 pattern {forbidden_ver!r} in manifest.py"
    assert "MANIFEST_SCHEMA_VERSION = 3" in manifest_text and 'extra="forbid"' in manifest_text

    planner_text = (ROOT / "planner.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(planner_text)):
        if isinstance(node, ast.ImportFrom):
            assert not ({a.name for a in node.names} & {"IModelProvider", "llm_call_stage", "GatewayRequestError"})
            assert not (node.module or "").endswith("llm.provider")
        elif isinstance(node, ast.Import):
            assert all("llm.provider" not in a.name for a in node.names)
    for forbidden_call in (".slice_by_route(", ".slice_by_symbol(", ".read_lines(", ".read_text("):
        assert forbidden_call not in planner_text, f"planner.py must remain 0-source-read, found {forbidden_call!r}"

    for py in sorted((ROOT / "context").glob("*.py")):
        if not py.is_file():
            continue
        text = py.read_text(encoding="utf-8")
        assert "USER_PROMPT_TEMPLATE" not in text
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Import):
                assert all(a.name != "subprocess" for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "") != "subprocess" and "FeatureAsset" not in {a.name for a in node.names}

    gs_text = (ROOT / "workspace" / "graph_store.py").read_text(encoding="utf-8")
    for orm_tok in ("@TableName", "BaseMapper", "JpaRepository", "resultMap"):
        assert orm_tok not in gs_text, f"ORM-specific token {orm_tok!r} leaked into graph_store.py"

    for node in ast.walk(ast.parse((ROOT / "llm" / "__init__.py").read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("entities"):
            raise AssertionError("llm/__init__.py must not re-export symbols from entities")
    for dead_tok in ("RuntimeConfigSpec", "runtime_configs", "unresolved_codes", "def merge_from"):
        assert dead_tok not in (ROOT / "context" / "catalog.py").read_text(encoding="utf-8")
    for dead_tok in ("FullFeatureDraftOutput", "FieldDictionaryEntity", "data_dictionary"):
        assert dead_tok not in (ROOT / "entities.py").read_text(encoding="utf-8")


def test_all_exports_bound_and_no_private_hardcodes():
    """Verify every __all__ export is bound and no private/legacy project hardcodes exist."""
    for py in sorted(ROOT.rglob("*.py")):
        if "tests" in py.parts or "__pycache__" in py.parts:
            continue
        tree = ast.parse(py.read_text(encoding="utf-8"))
        has_all = any(
            isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in n.targets)
            for n in tree.body
        )
        if not has_all:
            continue
        rel_parts = list(py.relative_to(ROOT).with_suffix("").parts)
        if rel_parts[-1] == "__init__":
            rel_parts.pop()
        mod_name = ".".join(["case_builder", *rel_parts])
        mod = importlib.import_module(mod_name)
        missing = [sym for sym in getattr(mod, "__all__", ()) if not hasattr(mod, sym)]
        assert not missing, f"Dangling __all__ export(s) in {mod_name}: {missing}"

    forbidden_tokens = (
        "Qoder-", "getSqlMapClientTemplate", "getNamespace", "_kingbase", "_dm|",
        '"x-"', '"workflow"', "defHttp", "$enum.load", "dict.type.",
        "v-hasPermi", "v-has-permi", "tablelist", "/prod-api", "/dev-api",
        '"/facade"', "views/business", "probecontroller", "custom.js", "custom.ts",
        "dicCode", "dicCodes", '".do"', "'.do'", '".action"', "'.action'",
    )
    critic_py = ROOT / "agent" / "critic.py"
    for py in sorted(ROOT.rglob("*.py")):
        if "tests" in py.parts or "__pycache__" in py.parts:
            continue
        text = py.read_text(encoding="utf-8")
        for tok in forbidden_tokens:
            assert tok not in text, f"Forbidden private/legacy customization token {tok!r} found in {py}"
        if py != critic_py:
            assert not ('"确定"' in text and '"确认"' in text and '"取消"' in text), (
                f"Duplicate implicit dialog button literal set found in {py}; import IMPLICIT_DIALOG_BUTTONS from agent.critic"
            )
    assert "核心原子规则" not in (ROOT / "agent" / "loop.py").read_text(encoding="utf-8")
