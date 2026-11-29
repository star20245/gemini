import ast
import json
import os
import re
import subprocess
import sys
import textwrap
from typing import Any, Dict, List, Optional, Set, Tuple

from .worktree_sandbox import WorktreeSandbox


class HealerToolkit:
    """
    Phase C 离线 SWE-Agent 受限工具箱：
    - 所有写与执行操作严格隔离在 WorktreeSandbox 内，绝不触碰主工作区；
    - 硬锁裁判与安全围栏路径（防 Reward Hacking）；
    - 强制整文件 AST 差集安全审计、修改文件数上限与无 shell 子进程执行。
    """

    FORBIDDEN_IMPORTS = frozenset({
        "subprocess", "socket", "http", "urllib", "requests", "ctypes", "shutil", "webbrowser", "ftplib", "smtplib", "importlib"
    })
    FORBIDDEN_CALLS = frozenset({
        "eval", "exec", "compile", "__import__", "import_module", "system", "popen", "spawn", "rmtree", "unlink"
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

    # 绝对只读的裁判与安全围栏（运动员与裁判隔离红线）
    FORBIDDEN_REFEREE_PREFIXES = (
        "case_builder/audit/",
        "case_builder/tests/golden_fixtures/",
    )
    FORBIDDEN_REFEREE_EXACT = frozenset({
        "case_builder/agent/critic.py",
        "case_builder/agent/anomaly_detector.py",
        "case_builder/agent/healer.py",
        "case_builder/agent/healer_toolkit.py",
        "case_builder/agent/worktree_sandbox.py",
        "case_builder/agent/loop.py",
        "case_builder/agent/tool_registry.py",
        "case_builder/tests/test_case_builder.py",
        "case_builder/tests/test_blind_spot_fixes.py",
        "case_builder/tests/test_audit_phase_a.py",
        "case_builder/tests/test_profile_phase_b.py",
        "case_builder/tests/test_healer_phase_c.py",
    })

    EVOLVED_TEST_REL = "case_builder/tests/test_evolved_cases.py"
    MAX_ENGINE_FILES = 3
    MAX_CHANGED_LINES = 250

    def __init__(
        self,
        sandbox: WorktreeSandbox,
        target_project_root: str,
        target_client_root: str,
        golden_dir: Optional[str] = None,
        audit_run_options: Optional[Any] = None,
    ):
        self.sandbox = sandbox
        self.sandbox_root = sandbox.sandbox_root or ""
        self.target_project_root = os.path.abspath(target_project_root)
        self.target_client_root = os.path.abspath(target_client_root)
        self.golden_dir = os.path.abspath(golden_dir) if golden_dir else None
        self.audit_run_options = audit_run_options

        self.modified_engine_files: Set[str] = set()
        self.repro_test_name: Optional[str] = None
        self.repro_test_red_verified: bool = False
        self.engine_edited_after_repro: bool = False

    @classmethod
    def _collect_ast_symbols(cls, tree: ast.AST) -> Tuple[Set[str], Set[str]]:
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
        """在写盘/执行前执行 AST 语法与危险调用安全审计"""
        try:
            tree = ast.parse(code)
        except SyntaxError as e:
            raise ValueError(f"{label} 存在 Python 语法错误: {e}")

        imports, calls = cls._collect_ast_symbols(tree)
        if strict_imports:
            bad_imps = sorted(imports & cls.FORBIDDEN_IMPORTS)
            if bad_imps:
                raise ValueError(f"{label} 包含安全策略禁止的导入模块: {', '.join(bad_imps)}")
        bad_calls = sorted(calls & cls.FORBIDDEN_CALLS)
        if bad_calls:
            raise ValueError(f"{label} 包含安全策略禁止的危险调用: {', '.join(f'{c}()' for c in bad_calls)}")

    @classmethod
    def validate_patch_ast_diff(cls, orig_code: str, new_code: str, label: str) -> None:
        """基于完整源码的 AST 差集审计：支持 elif/else 等局部补丁片段，同时严防新增危险导入或调用"""
        try:
            new_tree = ast.parse(new_code)
        except SyntaxError as e:
            raise ValueError(f"{label} 合入补丁后存在 Python 语法错误: {e}")
        try:
            orig_tree = ast.parse(orig_code)
            orig_imports, orig_calls = cls._collect_ast_symbols(orig_tree)
        except SyntaxError:
            orig_imports, orig_calls = set(), set()

        new_imports, new_calls = cls._collect_ast_symbols(new_tree)
        added_bad_imps = sorted((new_imports - orig_imports) & cls.FORBIDDEN_IMPORTS)
        if added_bad_imps:
            raise ValueError(f"{label} 补丁新增了安全策略禁止的导入模块: {', '.join(added_bad_imps)}")
        added_bad_calls = sorted((new_calls - orig_calls) & cls.FORBIDDEN_CALLS)
        if added_bad_calls:
            raise ValueError(f"{label} 补丁新增了安全策略禁止的危险调用: {', '.join(f'{c}()' for c in added_bad_calls)}")

    @classmethod
    def normalize_rel_path(cls, rel_path: str) -> str:
        return (rel_path or "").strip().replace("\\", "/").lstrip("./")

    @classmethod
    def check_write_permission(cls, rel_path: str) -> Tuple[bool, str]:
        """硬性判定某路径是否允许离线 Healer 修改（先查裁判黑名单，再查运动员白名单）"""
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
    def _safe_join(base_dir: str, rel_path: str) -> Optional[str]:
        norm = (rel_path or "").strip().replace("\\", "/")
        if not norm or os.path.isabs(norm):
            return None
        full = os.path.abspath(os.path.join(base_dir, norm))
        base_abs = os.path.abspath(base_dir)
        if full != base_abs and not full.startswith(base_abs + os.sep):
            return None
        return full

    def read_target_sample(self, rel_path: str, start_line: int = 1, end_line: int = 160) -> str:
        """只读查看目标仓库源码样本（同时兼容相对 client_root 或 project_root）"""
        full = None
        for base in (self.target_client_root, self.target_project_root):
            cand = self._safe_join(base, rel_path)
            if cand and os.path.isfile(cand):
                full = cand
                break
        if not full:
            return f"[ERROR] 目标仓库未找到文件: {rel_path}"
        return self._read_lines_numbered(full, start_line, end_line, max_lines=200)

    def read_engine_file(self, rel_path: str, start_line: int = 1, end_line: int = 220) -> str:
        """只读查看沙箱内的引擎源码"""
        full = self._safe_join(self.sandbox_root, rel_path)
        if not full or not os.path.isfile(full):
            return f"[ERROR] 引擎沙箱未找到文件: {rel_path}"
        return self._read_lines_numbered(full, start_line, end_line, max_lines=260)

    @staticmethod
    def _read_lines_numbered(abs_path: str, start_line: int, end_line: int, max_lines: int = 200) -> str:
        s = max(1, int(start_line or 1))
        e = max(s, int(end_line or (s + 140)))
        if e - s + 1 > max_lines:
            e = s + max_lines - 1
        try:
            with open(abs_path, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
        except Exception as exc:
            return f"[ERROR] 读取文件失败: {exc}"
        total = len(lines)
        chunk = [f"{i}: {lines[i - 1].rstrip()}" for i in range(s, min(total, e) + 1)]
        header = f"// File lines {s}-{min(total, e)} / {total}"
        out = header + "\n" + "\n".join(chunk)
        return out[:8000]

    def search_engine_code(self, keyword: str, path_prefix: str = "case_builder") -> str:
        """在沙箱引擎源码内做纯 Python 安全关键字检索"""
        kw = (keyword or "").strip()
        if not kw:
            return "[ERROR] keyword 不能为空"
        base = self._safe_join(self.sandbox_root, path_prefix) or self.sandbox_root
        if not os.path.isdir(base):
            return f"[ERROR] 目录不存在: {path_prefix}"
        hits: List[str] = []
        skip = {"__pycache__", ".git", "golden_fixtures"}
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in skip]
            for fn in sorted(files):
                if not fn.endswith(".py"):
                    continue
                fp = os.path.join(root, fn)
                rel = os.path.relpath(fp, self.sandbox_root).replace("\\", "/")
                try:
                    with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                        for idx, line in enumerate(f, 1):
                            if kw in line:
                                hits.append(f"{rel}:{idx}: {line.strip()[:140]}")
                                if len(hits) >= 40:
                                    return "\n".join(hits) + "\n... (命中超过 40 条已截断)"
                except Exception:
                    continue
        return "\n".join(hits) if hits else f"未在 `{path_prefix}` 中搜索到 `{kw}`"

    def add_repro_test(self, test_method_name: str, test_method_code: str) -> str:
        """
        向沙箱的 test_evolved_cases.py 追加最小复现单测，并立即单独执行以验证 Red（修改前必现 FAIL）。
        禁止在修改引擎后补写测试绕过 Red-to-Green 验证。
        """
        mname = (test_method_name or "").strip()
        if not re.match(r"^test_[A-Za-z0-9_]{3,80}$", mname):
            return "[ERROR] test_method_name 必须以 `test_` 开头且仅包含字母数字下划线"

        try:
            self.validate_python_safety(test_method_code or "", "test_method_code", strict_imports=True)
        except ValueError as ve:
            return f"[ERROR] 安全审计拦截: {ve}"

        if self.modified_engine_files:
            return "[ERROR] 请先编写并验证复现单测（Red）后再修改引擎源码，以确保 Red-to-Green 门禁有效"

        full = self._safe_join(self.sandbox_root, self.EVOLVED_TEST_REL)
        if not full:
            return "[ERROR] 无法定位测试文件"

        self.sandbox.snapshot_file_if_unseen(self.EVOLVED_TEST_REL)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        if os.path.isfile(full):
            with open(full, "r", encoding="utf-8") as f:
                orig = f.read()
        else:
            orig = (
                "import os\nimport tempfile\nimport unittest\n\n\n"
                "class TestEvolvedCases(unittest.TestCase):\n    pass\n"
            )

        # 统一先 dedent 再整体缩进 4 个空格，兼容未缩进与已缩进方法体
        dedented = textwrap.dedent(test_method_code or "").strip()
        indented = textwrap.indent(dedented, "    ")
        if f"def {mname}(" in orig:
            return f"[ERROR] 测试方法 `{mname}` 已存在，请使用唯一名称"

        marker = 'if __name__ == "__main__":'
        if marker in orig:
            head, tail = orig.split(marker, 1)
            new_src = head.rstrip() + "\n\n" + indented + "\n\n\n" + marker + tail
        else:
            new_src = orig.rstrip() + "\n\n" + indented + "\n"

        # 验证整文件语法合法且未删除既有 test_* 方法
        try:
            old_tests = {
                n.name for n in ast.walk(ast.parse(orig))
                if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")
            }
            new_tree = ast.parse(new_src)
            new_tests = {
                n.name for n in ast.walk(new_tree)
                if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")
            }
        except SyntaxError as se:
            return f"[ERROR] 追加测试后语法错误: {se}"

        if not old_tests.issubset(new_tests) or mname not in new_tests:
            return "[ERROR] 测试文件校验失败：禁止删除既有测试且必须包含新增方法"

        with open(full, "w", encoding="utf-8") as f:
            f.write(new_src)

        # 立刻单跑该复现单测：预期在修改引擎前 FAIL（证明非空壳测试）
        rc, out = self._exec_unittest(f"case_builder.tests.test_evolved_cases.TestEvolvedCases.{mname}")
        if rc == 0:
            # 空壳测试立即自动回滚磁盘，允许 Agent 重写同名/更严格复现单测
            with open(full, "w", encoding="utf-8") as f:
                f.write(orig)
            self.repro_test_name = None
            self.repro_test_red_verified = False
            return (
                f"[RED_GATE_WARNING] 复现单测 `{mname}` 在未修改引擎源码前已经 PASS（未复现问题，疑似空壳测试），"
                f"已自动回滚该测试追加。请重写能稳定复现缺陷的断言。\n输出:\n{out[-1200:]}"
            )
        self.repro_test_name = mname
        self.repro_test_red_verified = True
        return f"[OK] 复现单测 `{mname}` 已写入并确认修改前 FAIL (Red 已验证)。\n失败摘要:\n{out[-1200:]}"

    def edit_engine_file(self, rel_path: str, old_block: str, new_block: str) -> str:
        """在沙箱内执行受控代码块替换，强制裁判只读锁、白名单、文件数上限与整文件 AST 差集审计"""
        allowed, reason = self.check_write_permission(rel_path)
        if not allowed:
            return f"[ERROR] {reason}"

        norm = self.normalize_rel_path(rel_path)
        if norm == self.EVOLVED_TEST_REL:
            return "[ERROR] 请使用 add_repro_test 追加回归单测，禁止直接编辑测试文件"

        if norm not in self.modified_engine_files and len(self.modified_engine_files) >= self.MAX_ENGINE_FILES:
            return f"[ERROR] 已达到单次自愈修改文件上限 ({self.MAX_ENGINE_FILES} 个文件)"

        full = self._safe_join(self.sandbox_root, norm)
        if not full or not os.path.isfile(full):
            return f"[ERROR] 沙箱中不存在目标文件: {norm}"

        with open(full, "r", encoding="utf-8") as f:
            orig_src = f.read()

        if not old_block or old_block not in orig_src:
            return f"[ERROR] 未在 `{norm}` 中精确匹配到 old_block，请先 read_engine_file 确认上下文"
        match_cnt = orig_src.count(old_block)
        if match_cnt > 1:
            return f"[ERROR] old_block 在 `{norm}` 中命中了 {match_cnt} 处，请提供更长上下文确保唯一匹配"

        new_src = orig_src.replace(old_block, new_block, 1)
        try:
            self.validate_patch_ast_diff(orig_src, new_src, norm)
        except ValueError as ve:
            return f"[ERROR] AST 差集安全审计拦截: {ve}"

        self.sandbox.snapshot_file_if_unseen(norm)
        with open(full, "w", encoding="utf-8") as f:
            f.write(new_src)

        changed_lines = self.sandbox.count_changed_lines()
        if changed_lines > self.MAX_CHANGED_LINES:
            # 超过变更半径熔断上限，立即回滚该次编辑
            with open(full, "w", encoding="utf-8") as f:
                f.write(orig_src)
            return f"[ERROR] 变更总行数 ({changed_lines}) 超过熔断上限 ({self.MAX_CHANGED_LINES})，已回滚此次修改"

        self.modified_engine_files.add(norm)
        if self.repro_test_red_verified:
            self.engine_edited_after_repro = True
        return f"[OK] 已更新 `{norm}`（当前累计变更 {changed_lines} 行）"

    def _exec_unittest(self, test_target: str = "") -> Tuple[int, str]:
        target = (test_target or "").strip()
        if target and not re.match(r"^[A-Za-z0-9_.]+$", target):
            return 2, f"[ERROR] 非法 unittest 目标标识: {target}"
        cmd = (
            [sys.executable, "-m", "unittest", target, "-v"]
            if target
            else [sys.executable, "-m", "unittest", "discover", "-s", "case_builder/tests", "-v"]
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = self.sandbox_root
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["CODE2REQ_IN_HEALER_SANDBOX"] = "1"
        try:
            proc = subprocess.run(
                cmd,
                cwd=self.sandbox_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=90,
            )
            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            return proc.returncode, combined
        except subprocess.TimeoutExpired:
            return 124, "[ERROR] unittest 执行超时 (>90s)"
        except Exception as e:
            return 1, f"[ERROR] unittest 执行异常: {e}"

    def run_unit_tests(self, test_target: str = "") -> str:
        rc, out = self._exec_unittest(test_target)
        status = "PASS" if rc == 0 else f"FAIL (exit={rc})"
        return f"[UNITTEST {status}]\n{out[-3000:]}"

    def run_audit_in_sandbox(self, include_golden: bool = True) -> Tuple[bool, Dict[str, Any]]:
        """
        在独立子进程中使用沙箱代码（PYTHONPATH=sandbox_root）按与 before_report 完全一致的过滤口径
        执行目标仓 audit 与黄金基准套回归，保证评测口径 100% 对齐。
        """
        script = (
            "import json, sys\n"
            "from case_builder.audit import AuditRunner, run_golden_suite\n"
            "target = sys.argv[1]\n"
            "gdir = sys.argv[2]\n"
            "opts = json.loads(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3] else {}\n"
            "rep = AuditRunner.run(\n"
            "    project_root=target,\n"
            "    client_dir=opts.get('client_dir'),\n"
            "    framework=opts.get('framework') or 'vue',\n"
            "    include_standalone=bool(opts.get('include_standalone', False)),\n"
            "    include_patterns=opts.get('include_patterns') or None,\n"
            "    exclude_patterns=opts.get('exclude_patterns') or None,\n"
            "    only_menu=bool(opts.get('only_menu', False)),\n"
            "    dict_file=opts.get('dict_file'),\n"
            "    context_file=opts.get('context_file'),\n"
            "    profile_path=opts.get('profile_path'),\n"
            ")\n"
            "out = {'target_report': rep.model_dump(), 'golden_passed': True, 'golden_details': {}}\n"
            "if gdir:\n"
            "    gp, gd = run_golden_suite(gdir)\n"
            "    out['golden_passed'] = gp\n"
            "    out['golden_details'] = gd\n"
            "print('__AUDIT_JSON_BEGIN__')\n"
            "print(json.dumps(out, ensure_ascii=False))\n"
        )
        gdir_arg = self.golden_dir if (include_golden and self.golden_dir and os.path.isdir(self.golden_dir)) else ""
        opts_payload = {}
        if self.audit_run_options is not None:
            opts_payload = (
                self.audit_run_options.model_dump()
                if hasattr(self.audit_run_options, "model_dump")
                else dict(self.audit_run_options)
            )
        opts_json = json.dumps(opts_payload, ensure_ascii=False)
        env = os.environ.copy()
        env["PYTHONPATH"] = self.sandbox_root
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["CODE2REQ_IN_HEALER_SANDBOX"] = "1"
        try:
            proc = subprocess.run(
                [sys.executable, "-c", script, self.target_project_root, gdir_arg, opts_json],
                cwd=self.sandbox_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if proc.returncode != 0:
                return False, {"error": f"sandbox audit exit={proc.returncode}: {(proc.stderr or proc.stdout)[-1200:]}"}
            marker = "__AUDIT_JSON_BEGIN__"
            stdout = proc.stdout or ""
            if marker not in stdout:
                return False, {"error": f"sandbox audit 未输出 JSON 标记: {stdout[-800:]}"}
            payload = json.loads(stdout.split(marker, 1)[1].strip())
            return True, payload
        except Exception as e:
            return False, {"error": str(e)}

    def verify_final_changed_files_compliance(self) -> Tuple[bool, str]:
        """终审沙箱 git status / 快照文件列表，防止任何旁路篡改裁判文件"""
        changed = self.sandbox.get_changed_files()
        if not changed:
            return False, "未检测到任何文件修改"
        engine_changed = []
        for rel in changed:
            ok, reason = self.check_write_permission(rel)
            if not ok:
                return False, f"终审拦截: {reason}"
            if rel != self.EVOLVED_TEST_REL:
                engine_changed.append(rel)
        if not engine_changed:
            return False, "仅修改了测试文件，未修改任何引擎源码"
        if len(engine_changed) > self.MAX_ENGINE_FILES:
            return False, f"终审拦截: 修改引擎文件数 ({len(engine_changed)}) 超过上限 ({self.MAX_ENGINE_FILES})"
        lines = self.sandbox.count_changed_lines()
        if lines > self.MAX_CHANGED_LINES:
            return False, f"终审拦截: 净变更行数 ({lines}) 超过上限 ({self.MAX_CHANGED_LINES})"
        return True, ""
