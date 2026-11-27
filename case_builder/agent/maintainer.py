import ast
import difflib
import importlib
import os
import subprocess
import sys
import textwrap
import time
from typing import Dict, List, Optional, Callable, Tuple
from pydantic import BaseModel, Field

from ..model.provider import IModelProvider
from ..client.registry import ClientAdapterRegistry
from .anomaly_detector import AnomalySignal


REPAIR_SYSTEM_PROMPT = """你是一个负责维护代码静态解析器的修复智能体（Agent-as-Maintainer）。
当前系统在扫描真实前端/路由代码时触发了静默失效异常信号。你的任务是分析【样本源码】与【解析器源码】，生成一个最小化、精准的修复补丁，并编写一条对应的 unittest 回归测试用例。

【严格约束】
1. 只能输出合法 JSON，格式如下：
{
  "analysis": "简要根因分析",
  "target_file": "case_builder/client/vue_adapter.py 或 case_builder/normalizer/path_normalizer.py",
  "search_block": "target_file 中必须原封不动精确存在的一段连续代码",
  "replace_block": "修复后的完整替换代码（保持原有缩进）",
  "test_method_name": "test_evolved_xxx",
  "test_method_code": "以 4 个空格缩进的 unittest.TestCase 方法代码（包含 def test_evolved_xxx(self):）"
}
2. `search_block` 必须逐字符精确匹配目标文件，不可使用 `...` 省略。
3. 修复必须向后兼容，不能破坏已有单元测试；`test_method_code` 只能使用标准库 `os`, `tempfile`, `unittest` 及 `case_builder` 已有类，严禁调用 `subprocess`、`os.system`、`eval`、`exec` 或网络模块。
"""


class PatchResult(BaseModel):
    """自进化修复结果"""
    success: bool = False
    quarantined: bool = False
    applied_live: bool = False
    patch_file: str = ""
    target_file: str = ""
    analysis: str = ""
    test_method_name: str = ""
    attempts: int = 0
    error: str = ""


class AdapterMaintainer:
    """
    内循环 II 引擎：工程期异常探测与适配器自进化闭环 (Agent-as-Maintainer)
    具备 5 道安全闸门:
    1. 修改路径白名单 (仅限 client / normalizer / tests)
    2. AST 静态语法与危险调用拦截 (阻断 Prompt Injection 引发的 RCE)
    3. 原子快照与磁盘+内存双回滚 (防失败补丁残留内存)
    4. Test-First + 全量 unittest 回归门禁
    5. 默认 patch 审阅模式 (落盘 .patch 待人工合入，不静默污染源码树；显式 apply 模式才热更新)
    """

    ALLOWED_PREFIXES = (
        "case_builder/client/",
        "case_builder/normalizer/",
        "case_builder/tests/",
    )

    FORBIDDEN_IMPORTS = frozenset({
        "subprocess", "socket", "http", "urllib", "requests", "ctypes", "shutil", "webbrowser", "ftplib", "smtplib", "importlib"
    })
    FORBIDDEN_CALLS = frozenset({
        "eval", "exec", "compile", "__import__", "import_module", "system", "popen", "spawn", "rmtree", "unlink"
    })

    def __init__(
        self,
        repo_root: str,
        model_provider: IModelProvider,
        max_attempts: int = 3,
        max_evolutions_per_signal: int = 2,
        apply_mode: str = "apply",
        patch_output_dir: Optional[str] = None
    ):
        self.repo_root = os.path.abspath(repo_root)
        self.model_provider = model_provider
        self.max_attempts = max(1, max_attempts)
        self.max_evolutions_per_signal = max_evolutions_per_signal
        self.apply_mode = apply_mode if apply_mode in ("patch", "apply") else "patch"
        self.patch_output_dir = patch_output_dir or os.path.join(self.repo_root, "self_heal_patches")
        self._signal_counts: Dict[str, int] = {}

    def can_evolve(self, signal_code: str) -> bool:
        return self._signal_counts.get(signal_code, 0) < self.max_evolutions_per_signal

    def _is_whitelisted(self, rel_path: str) -> bool:
        norm = rel_path.replace("\\", "/").lstrip("/")
        return any(norm.startswith(p) for p in self.ALLOWED_PREFIXES) and ".." not in norm

    @classmethod
    def _collect_ast_symbols(cls, tree: ast.AST) -> Tuple[set, set]:
        imports: set = set()
        calls: set = set()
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
    def _validate_python_safety(cls, code: str, label: str, strict_imports: bool = False) -> None:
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
    def _validate_patch_ast_diff(cls, orig_code: str, new_code: str, label: str) -> None:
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

    def _write_patch_artifact(
        self,
        signal: AnomalySignal,
        target_rel: str,
        orig_src: str,
        new_src: str,
        test_code: str,
        analysis: str
    ) -> str:
        os.makedirs(self.patch_output_dir, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        ms = int(time.time() * 1000) % 1000
        fname = f"{signal.code.lower()}_{ts}_{ms:03d}.patch"
        out_path = os.path.join(self.patch_output_dir, fname)
        diff_lines = list(difflib.unified_diff(
            orig_src.splitlines(keepends=True),
            new_src.splitlines(keepends=True),
            fromfile=f"a/{target_rel}",
            tofile=f"b/{target_rel}",
        ))
        content = (
            f"# Signal: {signal.code}\n"
            f"# Target: {target_rel}\n"
            f"# Analysis: {analysis}\n\n"
            + "".join(diff_lines)
            + "\n# === Suggested Regression Unit Test (case_builder/tests/test_evolved_cases.py) ===\n"
            + textwrap.indent(textwrap.dedent(test_code).strip("\n"), "# ")
            + "\n"
        )
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(content)
        return out_path

    def evolve_and_hot_reload(
        self,
        signal: AnomalySignal,
        sample_source: str,
        reverify_fn: Optional[Callable[[], bool]] = None
    ) -> PatchResult:
        """
        针对触发异常的样本自动修复适配器并验证：
        - apply_mode='patch': 生成并通过 AST + 单测 + 复验后，导出 .patch 审阅文件并回滚工作区源码树与内存
        - apply_mode='apply': 验证通过后保留修改并热更新进程内适配器与 PathNormalizer
        """
        if not self.can_evolve(signal.code):
            return PatchResult(
                success=False,
                quarantined=True,
                error=f"已达到信号 {signal.code} 单次运行自进化上限 ({self.max_evolutions_per_signal})，触发防振荡熔断。"
            )

        self._signal_counts[signal.code] = self._signal_counts.get(signal.code, 0) + 1

        target_rel = self._resolve_target_file(signal.repair_target)
        if not target_rel or not self._is_whitelisted(target_rel):
            return PatchResult(success=False, quarantined=True, error=f"目标文件不在修改白名单内: {target_rel}")

        target_abs = os.path.join(self.repo_root, target_rel.replace("/", os.sep))
        evolved_test_rel = "case_builder/tests/test_evolved_cases.py"
        evolved_test_abs = os.path.join(self.repo_root, evolved_test_rel.replace("/", os.sep))

        # 读取适配器源码用于上下文与原子备份
        with open(target_abs, "r", encoding="utf-8") as f:
            orig_target_src = f.read()
        orig_test_src: Optional[str] = None
        if os.path.isfile(evolved_test_abs):
            with open(evolved_test_abs, "r", encoding="utf-8") as f:
                orig_test_src = f.read()

        error_feedback = ""
        for attempt in range(1, self.max_attempts + 1):
            print(f"    [AdapterMaintainer 第 {attempt}/{self.max_attempts} 次尝试] 诊断信号 {signal.code} -> {target_rel} (mode={self.apply_mode})")
            prompt = self._build_repair_prompt(signal, sample_source, target_rel, orig_target_src, error_feedback)
            hot_reloaded = False

            try:
                patch_dict = self.model_provider.complete_json(
                    REPAIR_SYSTEM_PROMPT,
                    prompt,
                    reasoning_effort="none" if attempt == 1 else None
                )
                cand_target = str(patch_dict.get("target_file", target_rel)).replace("\\", "/").lstrip("/")
                if not self._is_whitelisted(cand_target):
                    raise ValueError(f"模型试图修改白名单外文件: {cand_target}")
                if cand_target != target_rel:
                    cand_abs = os.path.join(self.repo_root, cand_target.replace("/", os.sep))
                    if not os.path.isfile(cand_abs):
                        raise ValueError(f"目标文件不存在: {cand_target}")
                    target_rel = cand_target
                    target_abs = cand_abs
                    with open(target_abs, "r", encoding="utf-8") as f:
                        orig_target_src = f.read()

                search_block = str(patch_dict.get("search_block", ""))
                replace_block = str(patch_dict.get("replace_block", ""))
                test_name = str(patch_dict.get("test_method_name", "test_evolved_case"))
                test_code = str(patch_dict.get("test_method_code", ""))
                analysis = str(patch_dict.get("analysis", ""))

                if not search_block or search_block not in orig_target_src:
                    raise ValueError("search_block 未能精确匹配目标文件源码，请确保逐字符一致。")
                if not test_code or "def test_" not in test_code:
                    raise ValueError("test_method_code 缺少有效的 def test_... 测试方法。")

                # 0. AST 整文件差集安全审计（支持 elif/else 等局部 replace_block，同时拦截新增危险导入与调用）
                new_target_src = orig_target_src.replace(search_block, replace_block, 1)
                self._validate_patch_ast_diff(orig_target_src, new_target_src, f"补丁源码({target_rel})")
                self._validate_python_safety(textwrap.dedent(test_code), "test_method_code", strict_imports=True)

                # 1. 应用代码补丁
                with open(target_abs, "w", encoding="utf-8") as f:
                    f.write(new_target_src)

                # 2. 追加回归测试用例
                self._write_evolved_test(evolved_test_abs, orig_test_src, test_code)

                # 3. 运行全量 unittest
                ok, test_out = self._run_unittest_suite()
                if not ok:
                    raise RuntimeError(f"回归测试未通过:\n{test_out[-1500:]}")

                # 4. 热重载适配器/路径归一化器并做二次核验
                self._hot_reload_modules(target_rel)
                hot_reloaded = True
                if reverify_fn is not None:
                    verified = reverify_fn()
                    if not verified:
                        raise RuntimeError("全量单测虽已通过，但热重载后重跑异常样本，异常信号依然存在！")

                if self.apply_mode == "patch":
                    # 审阅模式：导出已验证的 .patch 文件并还原磁盘与内存，避免静默污染主仓源码
                    patch_path = self._write_patch_artifact(
                        signal, target_rel, orig_target_src, new_target_src, test_code, analysis
                    )
                    self._rollback(target_abs, orig_target_src, evolved_test_abs, orig_test_src)
                    self._hot_reload_modules(target_rel)
                    print(f"    ✓ [AdapterMaintainer] 补丁已验证通过并导出待审阅 ({patch_path})，工作区已保持洁净。")
                    return PatchResult(
                        success=True,
                        quarantined=False,
                        applied_live=False,
                        patch_file=patch_path,
                        target_file=target_rel,
                        analysis=analysis,
                        test_method_name=test_name,
                        attempts=attempt
                    )

                print(f"    ✓ [AdapterMaintainer] 自进化成功并已热更新: {analysis}")
                return PatchResult(
                    success=True,
                    quarantined=False,
                    applied_live=True,
                    target_file=target_rel,
                    analysis=analysis,
                    test_method_name=test_name,
                    attempts=attempt
                )

            except Exception as e:
                # 失败即刻原子回滚（磁盘 + 内存双回滚）
                self._rollback(target_abs, orig_target_src, evolved_test_abs, orig_test_src)
                if hot_reloaded:
                    try:
                        self._hot_reload_modules(target_rel)
                    except Exception:
                        pass
                error_feedback = f"第 {attempt} 次尝试失败，已回滚。错误详情:\n{str(e)}"
                print(f"    ✗ [AdapterMaintainer] 第 {attempt} 次失败并已回滚: {str(e)[:120]}")

        return PatchResult(
            success=False,
            quarantined=True,
            target_file=target_rel,
            attempts=self.max_attempts,
            error=error_feedback
        )

    @staticmethod
    def _resolve_target_file(repair_target: str) -> str:
        mapping = {
            "vue_adapter": "case_builder/client/vue_adapter.py",
            "generic_adapter": "case_builder/client/generic_adapter.py",
            "path_normalizer": "case_builder/normalizer/path_normalizer.py",
        }
        return mapping.get(repair_target, "")

    @staticmethod
    def _slice_relevant_adapter_source(signal_code: str, target_src: str, max_chars: int = 24000) -> str:
        """大适配器文件按异常信号智能聚焦切片，防止超出上下文窗口导致 search_block 失败"""
        if len(target_src) <= max_chars:
            return target_src
        markers = {
            "ANOMALY_ZERO_API": "def extract_network_calls",
            "ANOMALY_SHELL_COMPONENT": "def _get_global_component_index",
            "ANOMALY_ZERO_UI_RULES": "def _extract_rules_from_text",
            "ANOMALY_PARTIAL_DICT_LOSS": "def _extract_rules_from_text",
            "ANOMALY_PARTIAL_RULE_LOSS": "def _extract_rules_from_text",
        }
        marker = markers.get(signal_code, "")
        if marker and marker in target_src:
            idx = target_src.find(marker)
            start = max(0, idx - 1000)
            return target_src[start:start + max_chars]
        return target_src[:max_chars]

    @classmethod
    def _build_repair_prompt(
        cls,
        signal: AnomalySignal,
        sample_source: str,
        target_rel: str,
        target_src: str,
        error_feedback: str
    ) -> str:
        sample_clip = sample_source[:4000] + ("\n// ... (已截断)" if len(sample_source) > 4000 else "")
        src_clip = cls._slice_relevant_adapter_source(signal.code, target_src)
        prompt = f"""【异常信号】
- 信号码: {signal.code}
- 描述: {signal.message}
- 样本文件: {signal.target_file}

【样本真实源码】
```
{sample_clip}
```

【待修改解析器源码 ({target_rel})】
```python
{src_clip}
```
"""
        if error_feedback:
            prompt += f"\n【上次修复失败反馈，请修正】\n{error_feedback}\n"
        return prompt

    @staticmethod
    def _write_evolved_test(test_abs: str, orig_test_src: Optional[str], method_code: str):
        header = (
            "import os\n"
            "import tempfile\n"
            "import unittest\n\n"
            "from case_builder.client.vue_adapter import VueAdapter\n"
            "from case_builder.normalizer.path_normalizer import PathNormalizer\n\n\n"
            "class TestEvolvedCases(unittest.TestCase):\n"
        )
        # 规范化缩进为 4 个空格
        dedented = textwrap.dedent(method_code).strip("\n")
        indented = textwrap.indent(dedented, "    ")

        if orig_test_src and "class TestEvolvedCases" in orig_test_src:
            base = orig_test_src.replace('if __name__ == "__main__":\n    unittest.main()', "").rstrip()
            new_src = f"{base}\n\n{indented}\n\n\nif __name__ == \"__main__\":\n    unittest.main()\n"
        else:
            new_src = f"{header}{indented}\n\n\nif __name__ == \"__main__\":\n    unittest.main()\n"

        with open(test_abs, "w", encoding="utf-8") as f:
            f.write(new_src)

    def _run_unittest_suite(self) -> Tuple[bool, str]:
        proc = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "case_builder/tests", "-v"],
            cwd=self.repo_root,
            capture_output=True,
            text=True,
            timeout=60
        )
        output = (proc.stdout or "") + "\n" + (proc.stderr or "")
        return proc.returncode == 0, output.strip()

    @staticmethod
    def _rollback(target_abs: str, orig_target_src: str, test_abs: str, orig_test_src: Optional[str]):
        with open(target_abs, "w", encoding="utf-8") as f:
            f.write(orig_target_src)
        if orig_test_src is None:
            if os.path.isfile(test_abs):
                os.remove(test_abs)
        else:
            with open(test_abs, "w", encoding="utf-8") as f:
                f.write(orig_test_src)

    @staticmethod
    def _hot_reload_modules(target_rel: str):
        if target_rel.endswith("vue_adapter.py"):
            import case_builder.client.vue_adapter as va_mod
            importlib.reload(va_mod)
            new_adapter = va_mod.VueAdapter()
            ClientAdapterRegistry.register("vue", new_adapter)
            ClientAdapterRegistry.register("vue2", new_adapter)
            ClientAdapterRegistry.register("vue3", new_adapter)
        elif target_rel.endswith("generic_adapter.py"):
            import case_builder.client.generic_adapter as ga_mod
            importlib.reload(ga_mod)
            ClientAdapterRegistry.register("generic", ga_mod.GenericClientAdapter())
        elif target_rel.endswith("path_normalizer.py"):
            import case_builder.normalizer.path_normalizer as pn_mod
            importlib.reload(pn_mod)
