import ast
import difflib
from typing import Dict, List, Set, Tuple


class PatchPolicy:
    """
    运动员与裁判隔离的统一静态策略与 AST 差集审计内核：
    同时供 HealerToolkit（编辑时实时拦截）与 PatchVerifier（Gate 0 终审）复用。
    """

    FORBIDDEN_IMPORTS = frozenset({
        "subprocess", "socket", "http", "urllib", "requests", "ctypes",
        "shutil", "webbrowser", "ftplib", "smtplib", "importlib",
    })
    FORBIDDEN_CALLS = frozenset({
        "eval", "exec", "compile", "__import__", "import_module",
        "system", "popen", "spawn", "rmtree", "unlink",
    })

    ALLOWED_ENGINE_PREFIXES = (
        "case_builder/client/",
        "case_builder/normalizer/",
    )
    ALLOWED_ENGINE_EXACT = frozenset({
        "case_builder/graph/graph_slicer.py",
        "case_builder/knowledge/dict_providers.py",
        "case_builder/tests/test_evolved_cases.py",
    })
    DISALLOWED_IN_ALLOWED_PREFIX = frozenset({
        "case_builder/client/base.py",
        "case_builder/client/registry.py",
        "case_builder/client/__init__.py",
    })

    FORBIDDEN_REFEREE_PREFIXES = (
        "case_builder/audit/",
        "case_builder/tests/golden_fixtures/",
    )
    FORBIDDEN_REFEREE_EXACT = frozenset({
        "case_builder/agent/critic.py",
        "case_builder/agent/anomaly_detector.py",
        "case_builder/agent/healer.py",
        "case_builder/agent/healer_toolkit.py",
        "case_builder/agent/patch_policy.py",
        "case_builder/agent/patch_verifier.py",
        "case_builder/agent/worktree_sandbox.py",
        "case_builder/agent/loop.py",
        "case_builder/agent/tool_registry.py",
        "case_builder/tests/test_case_builder.py",
        "case_builder/tests/test_blind_spot_fixes.py",
        "case_builder/tests/test_audit_phase_a.py",
        "case_builder/tests/test_profile_phase_b.py",
        "case_builder/tests/test_healer_phase_c.py",
        "case_builder/tests/test_patch_verifier.py",
    })

    EVOLVED_TEST_REL = "case_builder/tests/test_evolved_cases.py"
    MAX_ENGINE_FILES = 3
    MAX_CHANGED_LINES = 250

    @staticmethod
    def normalize_rel_path(rel_path: str) -> str:
        return (rel_path or "").strip().replace("\\", "/").lstrip("./")

    @classmethod
    def check_write_permission(cls, rel_path: str) -> Tuple[bool, str]:
        """硬性判定某路径是否允许修改（先查裁判黑名单，再查运动员白名单）"""
        norm = cls.normalize_rel_path(rel_path)
        if not norm or norm.startswith("/") or ".." in norm.split("/"):
            return False, f"非法或越界路径: {rel_path}"

        if norm in cls.FORBIDDEN_REFEREE_EXACT or any(norm.startswith(p) for p in cls.FORBIDDEN_REFEREE_PREFIXES):
            return False, f"安全红线拦截（运动员与裁判隔离）：禁止修改只读裁判/门禁文件 `{norm}`"

        if norm in cls.DISALLOWED_IN_ALLOWED_PREFIX:
            return False, f"接口基座受保护，禁止修改 `{norm}`"

        in_allow = (
            norm in cls.ALLOWED_ENGINE_EXACT
            or any(norm.startswith(p) and norm.endswith(".py") for p in cls.ALLOWED_ENGINE_PREFIXES)
        )
        if not in_allow:
            return False, f"路径 `{norm}` 不在自愈修改白名单内"
        return True, ""

    @staticmethod
    def collect_ast_symbols(tree: ast.AST) -> Tuple[Set[str], Set[str]]:
        imports: Set[str] = set()
        calls: Set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root_mod = (alias.name or "").split(".")[0]
                    if root_mod:
                        imports.add(root_mod)
            elif isinstance(node, ast.ImportFrom):
                root_mod = (node.module or "").split(".")[0]
                if root_mod:
                    imports.add(root_mod)
            elif isinstance(node, ast.Call):
                fn_name = ""
                if isinstance(node.func, ast.Name):
                    fn_name = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    fn_name = node.func.attr
                if fn_name:
                    calls.add(fn_name)
        return imports, calls

    @classmethod
    def validate_python_safety(cls, code: str, label: str, strict_imports: bool = False) -> None:
        try:
            tree = ast.parse(code)
        except SyntaxError as e:
            raise ValueError(f"{label} 存在 Python 语法错误: {e}")

        imports, calls = cls.collect_ast_symbols(tree)
        if strict_imports:
            bad_imps = sorted(imports & cls.FORBIDDEN_IMPORTS)
            if bad_imps:
                raise ValueError(f"{label} 包含安全策略禁止的导入模块: {', '.join(bad_imps)}")
        bad_calls = sorted(calls & cls.FORBIDDEN_CALLS)
        if bad_calls:
            raise ValueError(f"{label} 包含安全策略禁止的危险调用: {', '.join(f'{c}()' for c in bad_calls)}")

    @classmethod
    def validate_patch_ast_diff(cls, orig_code: str, new_code: str, label: str) -> None:
        try:
            new_tree = ast.parse(new_code)
        except SyntaxError as e:
            raise ValueError(f"{label} 合入补丁后存在 Python 语法错误: {e}")
        try:
            orig_tree = ast.parse(orig_code)
            orig_imports, orig_calls = cls.collect_ast_symbols(orig_tree)
        except SyntaxError:
            orig_imports, orig_calls = set(), set()

        new_imports, new_calls = cls.collect_ast_symbols(new_tree)
        added_bad_imps = sorted((new_imports - orig_imports) & cls.FORBIDDEN_IMPORTS)
        if added_bad_imps:
            raise ValueError(f"{label} 补丁新增了安全策略禁止的导入模块: {', '.join(added_bad_imps)}")
        added_bad_calls = sorted((new_calls - orig_calls) & cls.FORBIDDEN_CALLS)
        if added_bad_calls:
            raise ValueError(f"{label} 补丁新增了安全策略禁止的危险调用: {', '.join(f'{c}()' for c in added_bad_calls)}")

    @staticmethod
    def extract_test_methods(py_source: str) -> Set[str]:
        if not (py_source or "").strip():
            return set()
        tree = ast.parse(py_source)
        return {
            n.name
            for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")
        }

    @staticmethod
    def count_diff_lines(orig_map: Dict[str, str], new_map: Dict[str, str]) -> int:
        total = 0
        for rel in sorted(set(orig_map.keys()) | set(new_map.keys())):
            orig = orig_map.get(rel, "")
            curr = new_map.get(rel, "")
            for dl in difflib.unified_diff(orig.splitlines(), curr.splitlines(), lineterm=""):
                if (dl.startswith("+") and not dl.startswith("+++")) or (dl.startswith("-") and not dl.startswith("---")):
                    total += 1
        return total

    @classmethod
    def validate_changes_map(
        cls,
        orig_map: Dict[str, str],
        new_map: Dict[str, str],
        require_repro_test: bool = True,
    ) -> Tuple[bool, str, List[str], List[str]]:
        """
        统一 Gate 0 静态合规与裁判隔离核查。
        返回 `(ok, error_message, engine_files, added_tests)`。
        """
        changed_files = sorted(new_map.keys())
        if not changed_files:
            return False, "未检测到任何文件修改", [], []

        engine_files: List[str] = []
        for rel in changed_files:
            ok, reason = cls.check_write_permission(rel)
            if not ok:
                return False, reason, [], []
            if cls.normalize_rel_path(rel) != cls.EVOLVED_TEST_REL:
                engine_files.append(rel)

        if not engine_files:
            return False, "仅修改了测试文件，未修改任何引擎源码", [], []

        if len(engine_files) > cls.MAX_ENGINE_FILES:
            return False, f"修改引擎文件数 ({len(engine_files)}) 超过上限 ({cls.MAX_ENGINE_FILES})", engine_files, []

        changed_lines = cls.count_diff_lines(orig_map, new_map)
        if changed_lines > cls.MAX_CHANGED_LINES:
            return False, f"净变更行数 ({changed_lines}) 超过上限 ({cls.MAX_CHANGED_LINES})", engine_files, []

        for rel in changed_files:
            if not rel.endswith(".py"):
                continue
            try:
                cls.validate_patch_ast_diff(orig_map.get(rel, ""), new_map.get(rel, ""), rel)
            except ValueError as ve:
                return False, f"(AST 安全审计拦截): {ve}", engine_files, []

        added_tests: List[str] = []
        evolved_rel = cls.EVOLVED_TEST_REL
        if evolved_rel in new_map:
            try:
                old_tests = cls.extract_test_methods(orig_map.get(evolved_rel, ""))
                new_tests = cls.extract_test_methods(new_map.get(evolved_rel, ""))
            except SyntaxError as se:
                return False, f"`{evolved_rel}` 存在语法错误: {se}", engine_files, []
            if not old_tests.issubset(new_tests):
                removed = sorted(old_tests - new_tests)
                return False, f"禁止删除既有回归测试: {', '.join(removed)}", engine_files, []
            added_tests = sorted(new_tests - old_tests)
        elif require_repro_test:
            return False, f"未在 `{evolved_rel}` 中新增最小复现单测，无法完成 Red-to-Green 验真", engine_files, []

        if require_repro_test and not added_tests:
            return False, f"`{evolved_rel}` 未检测到新增 `test_*` 复现单测方法", engine_files, []

        return True, "", engine_files, added_tests
