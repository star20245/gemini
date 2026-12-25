"""Mechanical architecture purity guards for v3-clean."""
from __future__ import annotations

import ast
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
        ROOT / "entities.py": 400,
        ROOT / "context" / "builder.py": 450,
        ROOT / "agent" / "loop.py": 450,
        ROOT / "agent" / "runner.py": 220,
        ROOT / "agent" / "gate.py": 220,
        ROOT / "agent" / "stage1.py": 260,
        ROOT / "agent" / "stage2.py": 260,
        ROOT / "context" / "models.py": 200,
        ROOT / "context" / "formatter.py": 650,
        ROOT / "context" / "progressive.py": 420,
        ROOT / "agent" / "prompts.py": 300,
        ROOT / "agent" / "planner.py": 320,
        ROOT / "agent" / "merger.py": 480,
        ROOT / "frontend" / "manifest.py": 450,
        ROOT / "frontend" / "ui_markup.py": 400,
        ROOT / "frontend" / "js_ast.py": 780,
        ROOT / "frontend" / "vue.py": 980,
        ROOT / "workspace" / "graph_store.py": 760,
        ROOT / "workspace" / "schema_extractor.py": 260,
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
        assert "from ..context.builder import PageFacts" not in text and "from ..context.builder import UnitScope" not in text, (
            f"Agent module {fp} must import PageFacts/UnitScope from context.models, not context.builder"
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

    builder_text = (ROOT / "context" / "builder.py").read_text(encoding="utf-8")
    assert '"已截断" in sn' not in builder_text, (
        "builder.py must use structured sb.truncated flag rather than Chinese text matching"
    )

    pipeline_text = (ROOT / "pipeline.py").read_text(encoding="utf-8")
    assert "progressive_debug" not in pipeline_text, (
        "Forbidden metadata sidechannel progressive_debug in pipeline.py"
    )

    for py in sorted(ROOT.rglob("*.py")):
        if "tests" in py.parts or "__pycache__" in py.parts:
            continue
        text = py.read_text(encoding="utf-8")
        assert '.lstrip("./")' not in text and ".lstrip('./')" not in text, (
            f"Use utils.norm_rel_path() instead of .lstrip('./') which corrupts dotfile prefixes in {py}"
        )


def test_strict_five_layer_import_dag():
    """Enforce strict bottom-up 5-layer dependency DAG across all production modules via AST."""
    layer_map = {
        "config": 0,
        "entities": 0,
        "languages": 0,
        "utils": 0,
        "workspace": 1,
        "frontend": 2,
        "context": 3,
        "llm": 4,
        "agent": 5,
        "store": 6,
        "pipeline": 7,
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
    assert not violations, "5-layer DAG upward import violation(s):\n" + "\n".join(violations)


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


def test_no_compat_reexports_or_builder_facades():
    """Prevent compat re-export shims, Builder delegation facades, and deleted dead APIs from creeping back."""
    # 1. llm/__init__.py must never re-export entities; production code must import entities directly
    llm_init_tree = ast.parse((ROOT / "llm" / "__init__.py").read_text(encoding="utf-8"))
    for node in ast.walk(llm_init_tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("entities"):
            raise AssertionError("llm/__init__.py must not re-export symbols from entities")
    llm_exports: set[str] = set()
    for node in llm_init_tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "__all__" and isinstance(node.value, (ast.List, ast.Tuple)):
                    llm_exports = {
                        elt.value for elt in node.value.elts
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                    }
    entities_tree = ast.parse((ROOT / "entities.py").read_text(encoding="utf-8"))
    entity_defs = {
        n.name for n in entities_tree.body
        if isinstance(n, (ast.ClassDef, ast.FunctionDef))
    }
    assert not (llm_exports & entity_defs), (
        f"llm/__init__.py __all__ must not list entities symbols: {sorted(llm_exports & entity_defs)}"
    )
    entity_names = {"FeatureAsset", "SrsDraftOutput", "CRITIC_GATE_VERSION", "BusinessRuleEntity", "TestCaseEntity"}
    for py in sorted(ROOT.rglob("*.py")):
        if "tests" in py.parts or "__pycache__" in py.parts:
            continue
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "") in ("llm", "case_builder.llm"):
                imported = {a.name for a in node.names}
                overlap = imported & entity_names
                assert not overlap, f"{py}:{node.lineno} imports entities {sorted(overlap)} via llm compat shim"

    # 2. agent/runner.py must not re-export loop/prompt internals or accept redundant max_unit_workers
    runner_tree = ast.parse((ROOT / "agent" / "runner.py").read_text(encoding="utf-8"))
    runner_exports: set[str] = set()
    for node in runner_tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "__all__" and isinstance(node.value, (ast.List, ast.Tuple)):
                    runner_exports = {
                        elt.value for elt in node.value.elts
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                    }
        elif isinstance(node, ast.ClassDef) and node.name == "FeatureRunner":
            methods = {m.name for m in node.body if isinstance(m, ast.FunctionDef)}
            assert "_decompose_behavior_units" not in methods, "Dead _decompose_behavior_units regressed into runner.py"
            init_fn = next(m for m in node.body if isinstance(m, ast.FunctionDef) and m.name == "__init__")
            init_args = {a.arg for a in (*init_fn.args.args, *init_fn.args.kwonlyargs)}
            assert "max_unit_workers" not in init_args, "Redundant max_unit_workers param regressed into FeatureRunner.__init__"
    assert runner_exports == {"FeatureRunner", "ProgressivePlanCallback"}, (
        f"agent/runner.py __all__ must stay minimal, got {sorted(runner_exports)}"
    )

    # 3. context/builder.py must not reintroduce signature sniffing or Facade delegation wrappers
    builder_tree = ast.parse((ROOT / "context" / "builder.py").read_text(encoding="utf-8"))
    for node in ast.walk(builder_tree):
        if isinstance(node, ast.Import) and any(a.name == "inspect" for a in node.names):
            raise AssertionError("context/builder.py must not import inspect for adapter signature sniffing")
        if isinstance(node, ast.ClassDef) and node.name == "ContextBuilder":
            methods = {m.name for m in node.body if isinstance(m, ast.FunctionDef)}
            forbidden_facades = {
                "format_backend_slices_with_ranges",
                "build_evidence_manifest",
                "format_locked_skeleton",
                "format_ui_action_skeleton",
                "compute_fact_clusters",
                "build_lightweight_fact_index",
                "build_unit_context",
            }
            assert not (methods & forbidden_facades), (
                f"Removed ContextBuilder Facade wrapper(s) regressed: {sorted(methods & forbidden_facades)}"
            )

    # 4. Deleted dead compat APIs must remain absent
    fmt_tree = ast.parse((ROOT / "context" / "formatter.py").read_text(encoding="utf-8"))
    fmt_methods = {
        m.name for n in fmt_tree.body if isinstance(n, ast.ClassDef) and n.name == "SliceFormatter"
        for m in n.body if isinstance(m, ast.FunctionDef)
    }
    assert "format_backend_slices_with_ranges" not in fmt_methods
    catalog_text = (ROOT / "context" / "catalog.py").read_text(encoding="utf-8")
    for dead_tok in ("RuntimeConfigSpec", "runtime_configs", "unresolved_codes", "def merge_from"):
        assert dead_tok not in catalog_text, f"Deleted catalog symbol {dead_tok!r} regressed into catalog.py"
    fe_init_text = (ROOT / "frontend" / "__init__.py").read_text(encoding="utf-8")
    for dead_tok in ('"vue2"', '"vue3"', "list_supported", "FieldSpec", "resolve_manifest_path\""):
        assert dead_tok not in fe_init_text, f"Deleted frontend compat symbol {dead_tok!r} regressed into frontend/__init__.py"
    manifest_text = (ROOT / "frontend" / "manifest.py").read_text(encoding="utf-8")
    assert "def resolve_manifest_path(" not in manifest_text, "Dead resolve_manifest_path compat wrapper regressed into manifest.py"
    entities_text = (ROOT / "entities.py").read_text(encoding="utf-8")
    for dead_tok in ("FullFeatureDraftOutput", "FieldDictionaryEntity", "data_dictionary"):
        assert dead_tok not in entities_text, f"Deleted entity symbol {dead_tok!r} regressed into entities.py"


def test_all_exports_are_bound_in_production_modules():
    """Every symbol listed in a production module's __all__ must be actually bound (no dangling re-exports)."""
    import importlib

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
        "Qoder-",
        "getSqlMapClientTemplate",
        "getNamespace",
        "_kingbase",
        "_dm|",
        '"x-"',
        '"workflow"',
        "defHttp",
        "$enum.load",
        "dict.type.",
        "v-hasPermi",
        "v-has-permi",
        "tablelist",
        "/prod-api",
        "/dev-api",
        '"/facade"',
        "views/business",
        "probecontroller",
        "custom.js",
        "custom.ts",
        "dicCode",
        "dicCodes",
        '".do"',
        "'.do'",
        '".action"',
        "'.action'",
    )
    for py in sorted(ROOT.rglob("*.py")):
        if "tests" in py.parts or "__pycache__" in py.parts:
            continue
        text = py.read_text(encoding="utf-8")
        for tok in forbidden_tokens:
            assert tok not in text, f"Forbidden private/legacy customization token {tok!r} found in {py}"

    loop_text = (ROOT / "agent" / "loop.py").read_text(encoding="utf-8")
    assert "核心原子规则" not in loop_text, "agent/loop.py must stay domain-agnostic (parameterize truncation_retry_prompt)"

    models_py = ROOT / "context" / "models.py"
    for py in sorted(ROOT.rglob("*.py")):
        if "tests" in py.parts or "__pycache__" in py.parts or py == models_py:
            continue
        text = py.read_text(encoding="utf-8")
        assert not ('"确定"' in text and '"确认"' in text and '"取消"' in text), (
            f"Duplicate implicit dialog button literal set found in {py}; import IMPLICIT_DIALOG_BUTTONS from context.models"
        )


def test_step2_orthogonal_layer_and_stage_isolation_guards():
    """Enforce Step 2 architectural invariants: zero deleted legacy symbols, pure context/, agnostic graph_store, and zero cross-stage imports."""
    deleted_symbols = (
        "EntryContext",
        "FeatureInvestigator",
        "_heal_s4_missing_ui_buttons",
        "map_missing_actions_to_units",
        "merge_healed_sub_use_case_buttons",
        "_split_focus_for_routes",
        "enrich_deterministic_appendix",
    )
    for py in sorted(ROOT.rglob("*.py")):
        if "tests" in py.parts or "__pycache__" in py.parts:
            continue
        text = py.read_text(encoding="utf-8")
        for sym in deleted_symbols:
            assert sym not in text, f"Deleted legacy symbol {sym!r} regressed into {py}"

    # Pure L2-1 context/ boundary: no FeatureAsset, no subprocess, no USER_PROMPT_TEMPLATE
    for py in sorted((ROOT / "context").glob("*.py")):
        if not py.is_file():
            continue
        text = py.read_text(encoding="utf-8")
        assert "USER_PROMPT_TEMPLATE" not in text, f"Prompt template leaked into pure context module {py}"
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "subprocess", f"Forbidden subprocess import in {py}:{node.lineno}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert mod != "subprocess", f"Forbidden subprocess import in {py}:{node.lineno}"
                imported = {a.name for a in node.names}
                assert "FeatureAsset" not in imported, f"Forbidden FeatureAsset import in {py}:{node.lineno}"

    # Framework-agnostic workspace/graph_store.py: Java/MyBatis ORM tokens belong strictly to schema_extractor.py SPI
    gs_text = (ROOT / "workspace" / "graph_store.py").read_text(encoding="utf-8")
    for orm_tok in ("@TableName", "BaseMapper", "JpaRepository", "resultMap"):
        assert orm_tok not in gs_text, f"ORM-specific token {orm_tok!r} leaked back into workspace/graph_store.py"

    # Strict L2 cross-stage isolation: planner / stage1 / merger / stage2 must never import each other (handoff via agent/models.py only)
    stage_modules = {"planner", "stage1", "merger", "stage2"}
    for stage_name in sorted(stage_modules):
        py = ROOT / "agent" / f"{stage_name}.py"
        assert py.is_file(), f"Expected L2 stage module missing: {py}"
        tree = ast.parse(py.read_text(encoding="utf-8"))
        forbidden_peers = stage_modules - {stage_name}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if node.level == 1:
                    peer = mod.split(".")[0] if mod else ""
                    if peer in forbidden_peers:
                        raise AssertionError(f"Cross-stage import violation: agent/{stage_name}.py:{node.lineno} imports .{mod}")
                    if not mod:
                        for alias in node.names:
                            if alias.name in forbidden_peers:
                                raise AssertionError(f"Cross-stage import violation: agent/{stage_name}.py:{node.lineno} imports {alias.name}")
                elif mod.startswith("case_builder.agent."):
                    parts = mod.split(".")
                    if len(parts) >= 3 and parts[2] in forbidden_peers:
                        raise AssertionError(f"Cross-stage import violation: agent/{stage_name}.py:{node.lineno} imports {mod}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    if len(parts) >= 3 and parts[0] == "case_builder" and parts[1] == "agent" and parts[2] in forbidden_peers:
                        raise AssertionError(f"Cross-stage import violation: agent/{stage_name}.py:{node.lineno} imports {alias.name}")
