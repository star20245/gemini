"""Mechanical architecture purity guards for pure v5 Task-First architecture (zero compat layers)."""
from __future__ import annotations

import ast
import importlib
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
    """Prevent .do/.action and Java-only VO/DTO suffix hardcoding from regressing into core modules or GraphStore."""
    orchestration_files = [
        ROOT / "manifest.py",
        ROOT / "planner.py",
        ROOT / "context_loader.py",
        ROOT / "scheduler.py",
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

    gs_low = (ROOT / "workspace" / "graph_store.py").read_text(encoding="utf-8").lower()
    for tok in java_suffixes:
        assert tok not in gs_low, f"Forbidden Java-only suffix {tok!r} found in graph_store.py"


def test_no_norm_path_bug_or_debug_sidechannel_in_production():
    """Prevent .lstrip('./') dotfile corruption and progressive_debug sidechannels."""
    for py in sorted(ROOT.rglob("*.py")):
        if "tests" in py.parts or "__pycache__" in py.parts:
            continue
        text = py.read_text(encoding="utf-8")
        assert '.lstrip("./")' not in text and ".lstrip('./')" not in text, (
            f"Use utils.norm_rel_path() instead of .lstrip('./') in {py}"
        )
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
        parts = mod_name.split(".")
        if len(parts) < 2:
            return 0
        assert parts[1] in layer_map, f"Unclassified production module {mod_name!r}; register it in layer_map"
        return layer_map[parts[1]]

    violations = []
    for py in sorted(ROOT.rglob("*.py")):
        if "tests" in py.parts or "__pycache__" in py.parts or py == ROOT / "__init__.py":
            continue
        rel = py.relative_to(ROOT.parent).with_suffix("")
        mod = ".".join(rel.parts)
        pkg = mod[:-9] if mod.endswith(".__init__") else mod.rsplit(".", 1)[0]
        src_layer = _layer_of(mod)
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level > 0:
                base = pkg.split(".")
                up = base[: len(base) - (node.level - 1)]
                target = ".".join(up + ([node.module] if node.module else []))
                if target == "case_builder":
                    continue
                tgt_layer = _layer_of(target)
                if tgt_layer > src_layer:
                    violations.append(f"L{src_layer} {mod}:{node.lineno} -> L{tgt_layer} {target}")
            elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("case_builder."):
                tgt_layer = _layer_of(node.module)
                if tgt_layer > src_layer:
                    violations.append(f"L{src_layer} {mod}:{node.lineno} -> L{tgt_layer} {node.module}")
    assert not violations, "v5 DAG upward import violation(s):\n" + "\n".join(violations)


def test_no_obsolete_directories_legacy_modules_or_compat_shims_exist():
    """All obsolete v2/v3/v4 directories, modules, dual-track flags, and duck-typed compat shims must stay permanently deleted."""
    for obsolete in ("client", "graph", "normalizer", "knowledge", "facts", "rules", "profile", "model", "exporter", "frontend"):
        assert not (ROOT / obsolete).exists(), f"Obsolete directory still exists: {obsolete}"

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
        "VueAdapter",
        "GenericClientAdapter",
        "detect_client_framework",
        "UIExtractionSection",
        "api_prefix_var_names",
        "ManifestClientAdapter",
        "ContextBuilder",
        "SliceFormatter",
        "UnitProjector",
        "PageFacts",
        "UnitScope",
        "ExecutionPlanner",
        "ExecutionPlan",
        "SrsSynthesizer",
        "AssetMerger",
        "TestCaseSynthesizer",
        "FeatureRunner",
        "FeatureInvestigator",
        "PipelineOrchestrator",
        "ProgressivePolicy",
        "EntryContext",
        "BehaviorUnitPlan",
        "PageBehaviorPlan",
        "reconcile_plan",
        "should_decompose",
        "build_lightweight_fact_index",
        "compute_fact_clusters",
        "build_s1_decompose_prompt",
        "_heal_s4_missing_ui_buttons",
        "enrich_deterministic_appendix",
        # Zero compat-layer red lines (docs/09 Red Lines #2 & #5)
        "is_progressive",
        "is_unit_scoped",
        "is_unit_scope",
        "assigned_action_specs",
        "max_steps",
        "max_critic_retries",
        "max_unit_workers",
        "max_tool_turns",
        "max_gate_retries",
        "max_history_tool_chars",
        "soft_tool_output_chars",
        "_TaskGateView",
        "_EntryView",
        "_ActionView",
        "_NetworkView",
        "_UIRulesView",
    )
    for py in sorted(ROOT.rglob("*.py")):
        if "tests" in py.parts or "__pycache__" in py.parts:
            continue
        text = py.read_text(encoding="utf-8")
        for sym in deleted_symbols:
            assert sym not in text, f"Deleted legacy/compat symbol {sym!r} regressed into {py}"

    # Single-layer global scheduler guard: only scheduler.py may schedule Tasks with ThreadPoolExecutor;
    # agent/loop.py (parallel read-only tool calls) and agent/verifier.py (parallel rule micro-batches) are the only local pools.
    allowed_pool_files = {
        ROOT / "scheduler.py",
        ROOT / "agent" / "loop.py",
        ROOT / "agent" / "verifier.py",
    }
    for py in sorted(ROOT.rglob("*.py")):
        if "tests" in py.parts or "__pycache__" in py.parts or py in allowed_pool_files:
            continue
        assert "ThreadPoolExecutor" not in py.read_text(encoding="utf-8"), (
            f"Forbidden nested ThreadPoolExecutor in {py}; all task scheduling must go through scheduler.py"
        )


def test_manifest_v3_is_strict_and_framework_agnostic():
    """manifest.py must remain strictly version=3, extra='forbid', and framework-agnostic."""
    manifest_text = (ROOT / "manifest.py").read_text(encoding="utf-8")
    low = manifest_text.lower()
    for forbidden in ("javafx", "fxml2vue", "serviceutil", "httputil", "pyqt", "tkinter", "winforms", "android", "uikit"):
        assert forbidden not in low, f"Framework-specific token {forbidden!r} leaked into manifest.py"
    for forbidden_ver in ("version == 1", "version == 2", "entries.json", "ui_markup", "allocate_fair_budget"):
        assert forbidden_ver not in manifest_text, f"Forbidden v1/v2 pattern {forbidden_ver!r} in manifest.py"
    assert "MANIFEST_SCHEMA_VERSION = 3" in manifest_text
    assert 'extra="forbid"' in manifest_text


def test_v5_planner_is_zero_llm_and_zero_source_read():
    """case_builder/planner.py must be strictly 0-LLM and 0-source-read (AST guard)."""
    planner_py = ROOT / "planner.py"
    text = planner_py.read_text(encoding="utf-8")
    tree = ast.parse(text)
    forbidden_imports = {"IModelProvider", "llm_call_stage", "GatewayRequestError"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported = {a.name for a in node.names}
            overlap = imported & forbidden_imports
            assert not overlap, f"planner.py:{node.lineno} must be strictly 0-LLM, found {sorted(overlap)}"
            assert not (node.module or "").endswith("llm.provider"), f"planner.py:{node.lineno} imports llm.provider"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert "llm.provider" not in alias.name, f"planner.py:{node.lineno} imports {alias.name}"
    for forbidden_call in (".slice_by_route(", ".slice_by_symbol(", ".read_lines(", ".read_text("):
        assert forbidden_call not in text, f"planner.py must remain 0-source-read, found {forbidden_call!r}"


def test_v5_context_and_workspace_boundaries():
    """context/ holds only lightweight prior metadata (zero FeatureAsset/subprocess/prompts); GraphStore stays ORM-agnostic."""
    for py in sorted((ROOT / "context").glob("*.py")):
        if not py.is_file():
            continue
        text = py.read_text(encoding="utf-8")
        assert "USER_PROMPT_TEMPLATE" not in text, f"Prompt template leaked into {py}"
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "subprocess", f"Forbidden subprocess import in {py}:{node.lineno}"
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "") != "subprocess", f"Forbidden subprocess import in {py}:{node.lineno}"
                assert "FeatureAsset" not in {a.name for a in node.names}, f"Forbidden FeatureAsset import in {py}:{node.lineno}"

    gs_text = (ROOT / "workspace" / "graph_store.py").read_text(encoding="utf-8")
    for orm_tok in ("@TableName", "BaseMapper", "JpaRepository", "resultMap"):
        assert orm_tok not in gs_text, f"ORM-specific token {orm_tok!r} leaked back into workspace/graph_store.py"


def test_no_compat_reexports_or_deleted_apis():
    """Prevent llm/entities compat shims and deleted catalog/entities APIs from creeping back."""
    llm_init_tree = ast.parse((ROOT / "llm" / "__init__.py").read_text(encoding="utf-8"))
    for node in ast.walk(llm_init_tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("entities"):
            raise AssertionError("llm/__init__.py must not re-export symbols from entities")

    catalog_text = (ROOT / "context" / "catalog.py").read_text(encoding="utf-8")
    for dead_tok in ("RuntimeConfigSpec", "runtime_configs", "unresolved_codes", "def merge_from"):
        assert dead_tok not in catalog_text, f"Deleted catalog symbol {dead_tok!r} regressed into catalog.py"

    entities_text = (ROOT / "entities.py").read_text(encoding="utf-8")
    for dead_tok in ("FullFeatureDraftOutput", "FieldDictionaryEntity", "data_dictionary"):
        assert dead_tok not in entities_text, f"Deleted entity symbol {dead_tok!r} regressed into entities.py"


def test_all_exports_are_bound_in_production_modules():
    """Every symbol listed in a production module's __all__ must be actually bound (no dangling re-exports)."""
    for py in sorted(ROOT.rglob("*.py")):
        if "tests" in py.parts or "__pycache__" in py.parts:
            continue
        tree = ast.parse(py.read_text(encoding="utf-8"))
        has_all = any(
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets)
            for node in tree.body
        )
        if not has_all:
            continue
        rel = py.relative_to(ROOT.parent).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts.pop()
        mod_name = ".".join(parts)
        mod = importlib.import_module(mod_name)
        exports = getattr(mod, "__all__", ())
        missing = [name for name in exports if not hasattr(mod, name)]
        assert not missing, f"{mod_name}.__all__ contains unbound symbol(s): {missing}"


def test_no_private_customization_or_duplicate_shared_constants_in_production():
    """Enforce zero private/legacy project hardcodes, generic AgentLoop, and SSOT for shared UI constants."""
    forbidden_tokens = (
        "Qoder-", "getSqlMapClientTemplate", "getNamespace", "_kingbase", "_dm|",
        '"x-"', '"workflow"', "defHttp", "$enum.load", "dict.type.",
        "v-hasPermi", "v-has-permi", "tablelist", "/prod-api", "/dev-api",
        '"/facade"', "views/business", "probecontroller", "custom.js", "custom.ts",
        "dicCode", "dicCodes", '".do"', "'.do'", '".action"', "'.action'",
    )
    for py in sorted(ROOT.rglob("*.py")):
        if "tests" in py.parts or "__pycache__" in py.parts:
            continue
        text = py.read_text(encoding="utf-8")
        for tok in forbidden_tokens:
            assert tok not in text, f"Forbidden private/legacy customization token {tok!r} found in {py}"

    loop_text = (ROOT / "agent" / "loop.py").read_text(encoding="utf-8")
    assert "核心原子规则" not in loop_text, "agent/loop.py must stay domain-agnostic"

    critic_py = ROOT / "agent" / "critic.py"
    for py in sorted(ROOT.rglob("*.py")):
        if "tests" in py.parts or "__pycache__" in py.parts or py == critic_py:
            continue
        text = py.read_text(encoding="utf-8")
        assert not ('"确定"' in text and '"确认"' in text and '"取消"' in text), (
            f"Duplicate implicit dialog button literal set found in {py}; import IMPLICIT_DIALOG_BUTTONS from agent.critic"
        )
