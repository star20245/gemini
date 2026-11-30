import difflib
import os
import shutil
import subprocess
import tempfile
from typing import Dict, List, Optional


class WorktreeSandbox:
    """
    隔离沙箱上下文管理器：
    - 当 engine_repo_root 是有效 Git 仓库时，使用 `git worktree add --detach` 创建独立沙箱工作树，零污染主工作区；
    - 否则降级为临时目录深拷贝 + difflib unified diff，保证非 Git 环境也可运行；
    - 退出时无条件清理临时 worktree 与目录（兼容 Windows 文件句柄释放）。
    """

    def __init__(
        self,
        engine_repo_root: str,
        seed_files: Optional[Dict[str, str]] = None,
        base_ref: str = "HEAD",
    ):
        self.engine_repo_root = os.path.abspath(engine_repo_root)
        self._seed_files: Dict[str, str] = dict(seed_files or {})
        self.base_ref: str = (base_ref or "HEAD").strip() or "HEAD"
        self.sandbox_root: Optional[str] = None
        self._tmp_parent: Optional[str] = None
        self._use_git_worktree: bool = False
        self._baseline_snapshots: Dict[str, str] = {}

    def _is_git_repo_with_head(self) -> bool:
        try:
            r1 = subprocess.run(
                ["git", "rev-parse", "--is-inside-work-tree"],
                cwd=self.engine_repo_root,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if r1.returncode != 0 or r1.stdout.strip().lower() != "true":
                return False
            r2 = subprocess.run(
                ["git", "rev-parse", "--verify", self.base_ref],
                cwd=self.engine_repo_root,
                capture_output=True,
                text=True,
                timeout=10,
            )
            return r2.returncode == 0
        except Exception:
            return False

    def __enter__(self) -> "WorktreeSandbox":
        self._tmp_parent = tempfile.mkdtemp(prefix="code2req_heal_wt_")
        wt_dir = os.path.join(self._tmp_parent, "worktree")

        if self._is_git_repo_with_head():
            proc = subprocess.run(
                ["git", "worktree", "add", "--detach", wt_dir, self.base_ref],
                cwd=self.engine_repo_root,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if proc.returncode == 0 and os.path.isdir(wt_dir):
                self._use_git_worktree = True
                self.sandbox_root = wt_dir
                self._apply_seed_files()
                return self

        # 非 Git 或 worktree 创建失败时的安全临时拷贝兜底
        def _ignore(_dir, names):
            skip = {".git", "__pycache__", ".venv", "venv", "output_cases", "heal_reports", "node_modules"}
            return [n for n in names if n in skip]

        shutil.copytree(self.engine_repo_root, wt_dir, ignore=_ignore)
        self._use_git_worktree = False
        self.sandbox_root = wt_dir
        self._apply_seed_files()
        return self

    def _apply_seed_files(self) -> None:
        """顺序叠合补丁模式：将前置集群已通过门禁的改动预置到沙箱基线，使本次 diff 仅计量增量改动"""
        if not self._seed_files or not self.sandbox_root:
            return
        for rel, content in self._seed_files.items():
            norm = rel.replace("\\", "/").lstrip("./")
            full = os.path.join(self.sandbox_root, norm.replace("/", os.sep))
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8", newline="") as f:
                f.write(content)
        if self._use_git_worktree:
            st = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=self.sandbox_root,
                capture_output=True,
                text=True,
                timeout=15,
            )
            if st.returncode == 0 and (st.stdout or "").strip():
                subprocess.run(["git", "add", "-A"], cwd=self.sandbox_root, capture_output=True, text=True, timeout=15)
                subprocess.run(
                    [
                        "git", "-c", "user.name=Code2ReqHealer", "-c", "user.email=healer@local",
                        "commit", "--no-verify", "-m", "stack-prior-cluster-patches",
                    ],
                    cwd=self.sandbox_root,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )

    def read_changed_file_contents(self) -> Dict[str, str]:
        """读取沙箱内当前集群所有已变更文件的最新源码，供下一集群顺序叠加使用"""
        out: Dict[str, str] = {}
        if not self.sandbox_root:
            return out
        for rel in self.get_changed_files():
            full = os.path.join(self.sandbox_root, rel.replace("/", os.sep))
            if os.path.isfile(full):
                with open(full, "r", encoding="utf-8", errors="ignore") as f:
                    out[rel] = f.read()
        return out

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._use_git_worktree and self.sandbox_root:
            try:
                subprocess.run(
                    ["git", "worktree", "remove", "--force", self.sandbox_root],
                    cwd=self.engine_repo_root,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            except Exception:
                pass
            try:
                subprocess.run(
                    ["git", "worktree", "prune"],
                    cwd=self.engine_repo_root,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
            except Exception:
                pass
        if self._tmp_parent and os.path.isdir(self._tmp_parent):
            shutil.rmtree(self._tmp_parent, ignore_errors=True)
        self.sandbox_root = None

    def snapshot_file_if_unseen(self, rel_path: str) -> None:
        """首次编辑前记录文件原始内容快照，供统一 diff 与行变更审计使用"""
        norm = rel_path.replace("\\", "/").lstrip("./")
        if norm in self._baseline_snapshots or not self.sandbox_root:
            return
        full = os.path.join(self.sandbox_root, norm.replace("/", os.sep))
        if os.path.isfile(full):
            with open(full, "r", encoding="utf-8", errors="ignore") as f:
                self._baseline_snapshots[norm] = f.read()
        else:
            self._baseline_snapshots[norm] = ""

    def get_changed_files(self) -> List[str]:
        """独立核查沙箱内所有变更文件（Git 模式以 git status 为准，兜底模式以快照对比为准）"""
        if not self.sandbox_root:
            return []
        changed = set()
        if self._use_git_worktree:
            try:
                proc = subprocess.run(
                    ["git", "status", "--porcelain"],
                    cwd=self.sandbox_root,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                if proc.returncode == 0:
                    for raw_line in (proc.stdout or "").splitlines():
                        if len(raw_line) < 4:
                            continue
                        p = raw_line[3:].strip().strip('"')
                        if " -> " in p:
                            p = p.split(" -> ", 1)[1].strip().strip('"')
                        if p:
                            p_norm = p.replace("\\", "/")
                            if "__pycache__" in p_norm.split("/") or p_norm.endswith(".pyc"):
                                continue
                            changed.add(p_norm)
            except Exception:
                pass

        for rel, orig in self._baseline_snapshots.items():
            full = os.path.join(self.sandbox_root, rel.replace("/", os.sep))
            curr = ""
            if os.path.isfile(full):
                with open(full, "r", encoding="utf-8", errors="ignore") as f:
                    curr = f.read()
            if curr != orig:
                changed.add(rel)

        return sorted(changed)

    def count_changed_lines(self) -> int:
        """统计沙箱内所有变更文件的新增/删改总行数（用于变更半径熔断）"""
        if not self.sandbox_root:
            return 0
        total = 0
        for rel in self.get_changed_files():
            orig = self._baseline_snapshots.get(rel, "")
            full = os.path.join(self.sandbox_root, rel.replace("/", os.sep))
            curr = ""
            if os.path.isfile(full):
                with open(full, "r", encoding="utf-8", errors="ignore") as f:
                    curr = f.read()
            diff_lines = difflib.unified_diff(orig.splitlines(), curr.splitlines(), lineterm="")
            for dl in diff_lines:
                if (dl.startswith("+") and not dl.startswith("+++")) or (dl.startswith("-") and not dl.startswith("---")):
                    total += 1
        return total

    def generate_unified_diff(self) -> str:
        """生成可直接 `git apply` 的标准 unified diff"""
        if not self.sandbox_root:
            return ""
        if self._use_git_worktree:
            try:
                proc = subprocess.run(
                    ["git", "diff"],
                    cwd=self.sandbox_root,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                if proc.returncode == 0 and (proc.stdout or "").strip():
                    return proc.stdout
            except Exception:
                pass

        chunks: List[str] = []
        for rel in self.get_changed_files():
            orig = self._baseline_snapshots.get(rel, "")
            full = os.path.join(self.sandbox_root, rel.replace("/", os.sep))
            curr = ""
            if os.path.isfile(full):
                with open(full, "r", encoding="utf-8", errors="ignore") as f:
                    curr = f.read()
            udiff = "".join(difflib.unified_diff(
                orig.splitlines(keepends=True),
                curr.splitlines(keepends=True),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
            ))
            if udiff:
                chunks.append(udiff)
        return "\n".join(chunks)
