import fnmatch
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import threading
from abc import ABC, abstractmethod
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from ..graph.graph_slicer import GraphSlicer
from ..profile.loader import load_project_profile
from ..utils import DEFAULT_IGNORE_DIRS, safe_resolve_within

logger = logging.getLogger(__name__)


class IInvestigationToolkit(ABC):
    """运行期按需取证只读工具箱接口"""

    @abstractmethod
    def codegraph_explore(self, query: str) -> str:
        """在 CodeGraph 知识图谱中按符号名或关键字检索节点、调用边与源码片段"""
        pass

    @abstractmethod
    def read_code_lines(self, file_path: str, start: int = 1, end: int = 120) -> str:
        """按行号范围安全读取工程内指定源码文件内容"""
        pass

    @abstractmethod
    def search_code(self, keyword: str, scope: str = "all", path_glob: str = "") -> str:
        """在工程源码中按关键字检索匹配行 (用于补充 Store、权限码、字典、XML SQL 等)"""
        pass

    @abstractmethod
    def get_observed_files(self) -> Set[str]:
        """返回本轮调查已实际查证过的文件路径集合"""
        pass

    def get_observed_ranges(self) -> Dict[str, Optional[List[Tuple[int, int]]]]:
        """返回本轮调查已实际查证过的文件行区间账本（None 表示整文件已观察）"""
        return {}


class LocalCodeGraphToolkit(IInvestigationToolkit):
    """
    基于本地 .codegraph/codegraph.db 与沙箱文件读取的只读调查工具箱：
    - 默认直连 SQLite 零依赖快路径：优先使用原生 FTS5 (nodes_fts + BM25) 检索，
      并复用 GraphSlicer 的同语言域递归遍历、接口->实现类补全与噪声过滤；
    - 路径忽略规则统一由 .casebuilder.yml (project.ignore_path_patterns) 声明驱动；
    - 支持通过 explore_backend='cli' / CODEGRAPH_EXPLORE_BACKEND=cli 或 external_explore_fn
      （如 MCP 桥接）按需启用外部增强，失败时自动无感降级到 SQLite 快路径。
    """

    IGNORE_DIRS = DEFAULT_IGNORE_DIRS
    ALLOWED_EXTS = (
        ".vue", ".js", ".ts", ".jsx", ".tsx",
        ".java", ".kt", ".py", ".go",
        ".xml", ".yml", ".yaml", ".properties", ".sql", ".json", ".md"
    )
    _PATH_TOKEN_RE = re.compile(
        r"([A-Za-z0-9_./\\-]+\.(?:vue|js|ts|jsx|tsx|java|kt|py|go|cs|xml|yml|yaml|properties|sql|json|md))"
    )

    def __init__(
        self,
        project_root: str,
        client_root: Optional[str] = None,
        dialect_profile: Optional[Any] = None,
        graph_slicer: Optional[GraphSlicer] = None,
        ignore_path_patterns: Optional[List[str]] = None,
        explore_backend: Optional[str] = None,
        external_explore_fn: Optional[Callable[[str], Optional[str]]] = None,
        focus_dir: Optional[str] = None,
    ):
        self.project_root = os.path.abspath(project_root)
        self.client_root = os.path.abspath(client_root) if client_root else self.project_root
        self.db_path = os.path.join(self.project_root, ".codegraph", "codegraph.db")
        self.observed_files: Set[str] = set()
        self.observed_ranges: Dict[str, Optional[List[Tuple[int, int]]]] = {}
        self._obs_lock = threading.Lock()
        norm_focus = (focus_dir or "").strip().replace("\\", "/").strip("/")
        self.focus_dir = norm_focus

        if dialect_profile is None:
            if graph_slicer is not None:
                dialect_profile = getattr(graph_slicer, "dialect_profile", None)
            else:
                dialect_profile, _ = load_project_profile(self.project_root)
        self.dialect_profile = dialect_profile

        self._extra_ignore_patterns: Tuple[str, ...] = tuple(
            dict.fromkeys(p.strip() for p in (ignore_path_patterns or []) if p and p.strip())
        )
        if graph_slicer is not None:
            self.graph_slicer = graph_slicer
        else:
            self.graph_slicer = GraphSlicer(
                self.project_root,
                auto_index=False,
                dialect_profile=self.dialect_profile,
                ignore_path_patterns=list(self._extra_ignore_patterns) or None,
            )

        bs_d = getattr(self.dialect_profile, "backend_slicing", None) if self.dialect_profile else None
        raw_backend = (
            explore_backend
            or (getattr(bs_d, "explore_backend", None) if bs_d else None)
            or os.environ.get("CODEGRAPH_EXPLORE_BACKEND")
            or "sqlite"
        )
        self.explore_backend = str(raw_backend).strip().lower() or "sqlite"
        self.external_explore_fn = external_explore_fn

    @staticmethod
    def _merge_line_ranges(ranges: List[Tuple[int, int]], new_range: Tuple[int, int]) -> List[Tuple[int, int]]:
        merged: List[Tuple[int, int]] = []
        for s, e in sorted([*ranges, new_range]):
            if not merged or s > merged[-1][1] + 1:
                merged.append((s, e))
            else:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        return merged

    def register_observed_file(
        self,
        path: str,
        start_line: Optional[int] = None,
        end_line: Optional[int] = None,
    ):
        if not path:
            return
        norm = path.replace("\\", "/").lstrip("/")
        resolved_abs = self._safe_resolve(path)
        canon_rel = (
            os.path.relpath(resolved_abs, self.project_root).replace("\\", "/")
            if resolved_abs
            else norm
        )
        with self._obs_lock:
            self.observed_files.add(norm)
            self.observed_files.add(os.path.basename(norm))
            if start_line is None:
                self.observed_ranges[canon_rel] = None
            else:
                s = max(1, int(start_line))
                e = max(s, int(end_line) if end_line is not None else s)
                existing = self.observed_ranges.get(canon_rel)
                if canon_rel not in self.observed_ranges:
                    self.observed_ranges[canon_rel] = [(s, e)]
                elif existing is not None:
                    self.observed_ranges[canon_rel] = self._merge_line_ranges(existing, (s, e))

    def get_observed_files(self) -> Set[str]:
        with self._obs_lock:
            return set(self.observed_files)

    def get_observed_ranges(self) -> Dict[str, Optional[List[Tuple[int, int]]]]:
        with self._obs_lock:
            return {
                k: (None if v is None else list(v))
                for k, v in self.observed_ranges.items()
            }

    def _safe_resolve(self, file_path: str) -> Optional[str]:
        hit = safe_resolve_within((self.project_root, self.client_root), file_path, require_file=True)
        return hit[2] if hit else None

    def _is_ignored(self, rel_path: str) -> bool:
        return self.graph_slicer.is_ignored_path(rel_path, extra_patterns=self._extra_ignore_patterns)

    def _register_observed_from_text(self, text: str) -> None:
        """从外部 CLI / MCP 探索输出中识别并登记真实存在于沙箱内的文件路径"""
        for raw in set(self._PATH_TOKEN_RE.findall(text or "")):
            abs_p = self._safe_resolve(raw)
            if abs_p:
                rel = os.path.relpath(abs_p, self.project_root).replace("\\", "/")
                if not self._is_ignored(rel):
                    self.register_observed_file(rel)

    def read_code_lines(self, file_path: str, start: int = 1, end: int = 120) -> str:
        abs_path = self._safe_resolve(file_path)
        if not abs_path:
            return f"[read_code_lines] 未找到工程内文件或路径受限: {file_path}"

        rel = os.path.relpath(abs_path, self.project_root).replace("\\", "/")

        try:
            with open(abs_path, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
        except Exception as e:
            return f"[read_code_lines] 读取失败: {e}"

        total = len(lines)
        s = max(1, int(start))
        # 单次最多读取 200 行，减少长组件分页浪费轮次
        e = min(total, max(s, int(end)), s + 199)
        self.register_observed_file(rel, start_line=s, end_line=e)
        if file_path and file_path != rel:
            self.register_observed_file(file_path, start_line=s, end_line=e)

        numbered = [f"{idx}: {lines[idx - 1].rstrip()}" for idx in range(s, e + 1)]
        return f"=== {rel} (L{s}-L{e} / total {total}) ===\n" + "\n".join(numbered)

    def _try_cli_explore(self, query: str, max_chars: int = 8000) -> Optional[str]:
        """可选 CLI 增强（仅在 explore_backend='cli' 时触发；失败时返回 None 回退 SQLite）"""
        cli_bin = shutil.which("codegraph")
        if not cli_bin:
            return None
        try:
            proc = subprocess.run(
                [cli_bin, "explore", query],
                cwd=self.project_root,
                capture_output=True,
                text=True,
                timeout=15,
            )
            out = (proc.stdout or "").strip()
            if proc.returncode != 0 or not out:
                return None
            clipped = out[:max_chars] + ("\n... (CLI 输出过长已截断)" if len(out) > max_chars else "")
            self._register_observed_from_text(clipped)
            return clipped
        except Exception as exc:
            logger.debug("[LocalCodeGraphToolkit] codegraph CLI 探索降级至 SQLite: %s", exc)
            return None

    def codegraph_explore(self, query: str, max_chars: int = 8000) -> str:
        q = (query or "").strip()
        if not q:
            return "[codegraph_explore] 请提供有效的符号或路径关键字。"

        # 1. 可选外部/MCP 探索增强（注入 external_explore_fn 时优先调用，失败透明回退）
        if self.external_explore_fn is not None:
            try:
                ext_out = self.external_explore_fn(q)
                if isinstance(ext_out, str) and ext_out.strip():
                    clipped = ext_out.strip()
                    if len(clipped) > max_chars:
                        clipped = clipped[:max_chars] + "\n... (外部探索输出过长已截断)"
                    self._register_observed_from_text(clipped)
                    return clipped
            except Exception as exc:
                logger.debug("[LocalCodeGraphToolkit] 外部探索回调失败，回退 SQLite: %s", exc)

        # 2. 可选 CLI 增强（仅当显式开启 explore_backend='cli' 且图谱存在）
        if self.explore_backend == "cli" and os.path.isfile(self.db_path):
            cli_out = self._try_cli_explore(q, max_chars=max_chars)
            if cli_out:
                return cli_out

        # 3. 默认零依赖 SQLite 快路径（FTS5 BM25 + GraphSlicer 同语言域图遍历）
        if not os.path.isfile(self.db_path):
            return self.search_code(q)

        raw_tokens, ident_tokens = GraphSlicer._tokenize_explore_query(q)
        if not raw_tokens and not ident_tokens:
            return "[codegraph_explore] 请提供有效的符号或路径关键字。"

        conn = None
        try:
            conn = sqlite3.connect(self.db_path)
            ranked, used_fts5 = self.graph_slicer.search_nodes(
                q,
                limit=6,
                extra_ignore_patterns=self._extra_ignore_patterns,
                conn=conn,
            )
            if not ranked:
                fallback_kw = raw_tokens[0] if raw_tokens else ident_tokens[0]
                return f"[codegraph_explore] 图谱中未找到与 '{q}' 匹配的节点，改用源码文本搜索结果:\n" + self.search_code(fallback_kw)

            mode_tag = "FTS5" if used_fts5 else "SQLite"
            out = [f"=== CodeGraph 探索结果: '{q}' (命中 {len(ranked)} 个核心符号, 检索={mode_tag}) ==="]
            cur_len = len(out[0])
            for node in ranked:
                # 在预算耗尽前才读取并登记 observed_files，避免未送入模型的文件被误记为已查证
                if cur_len >= max_chars:
                    out.append("\n... (后续命中符号因预算限制已省略，请缩小查询关键字或按行读取)")
                    break

                qname = node.get("qualified_name") or ""
                display_name = qname if (qname and qname != node["name"] and len(qname) <= 80) else node["name"]
                node_parts = [f"\n[{node['kind']}] {display_name} ({node['file_path']}:{node['start_line']}-{node['end_line']})"]

                graph_info = self.graph_slicer.explore_node_graph(
                    node,
                    max_depth=2,
                    max_outgoing=10,
                    max_incoming=4,
                    extra_ignore_patterns=self._extra_ignore_patterns,
                    conn=conn,
                )
                outgoing = graph_info.get("outgoing") or []
                if outgoing:
                    out_desc = []
                    for item in outgoing:
                        hop_prefix = f"[{item['depth']}跳] " if item.get("depth", 1) > 1 else ""
                        out_desc.append(
                            f"{hop_prefix}{item['edge_kind']} {item['kind']} {item['name']}({item['file_path']}:{item['start_line']})"
                        )
                    node_parts.append("  -> 出边关系: " + "; ".join(out_desc))

                impls = graph_info.get("implementations") or []
                if impls:
                    impl_desc = [
                        f"{im['kind']} {im['name']}({im['file_path']}:{im['start_line']})"
                        for im in impls
                    ]
                    node_parts.append("  -> 实现类: " + "; ".join(impl_desc))

                incoming = graph_info.get("incoming") or []
                if incoming:
                    in_desc = [
                        f"{inc['kind']} {inc['name']}({inc['file_path']}:{inc['start_line']})"
                        for inc in incoming
                    ]
                    node_parts.append("  <- 入边调用: " + "; ".join(in_desc))

                # 附带精简源码（由 read_code_lines 精准登记实际读取行区间，不整文件登记）
                s = node["start_line"]
                e = min(node["end_line"], s + 45)
                snippet = self.read_code_lines(node["file_path"], s, e)
                node_parts.append(snippet)
                block = "\n".join(node_parts)
                out.append(block)
                cur_len += len(block) + 1

            return "\n".join(out)
        except Exception as e:
            return f"[codegraph_explore] 查询异常: {e}"
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def search_code(self, keyword: str, scope: str = "all", path_glob: str = "") -> str:
        kw = keyword.strip()
        if not kw:
            return "[search_code] 关键字为空。"

        kw_lower = kw.lower()
        glob_pat = (path_glob or "").strip().replace("\\", "/")
        search_root = self.client_root if scope == "client" else self.project_root
        candidates: List[Tuple[int, str, str]] = []

        for root, dirs, files in os.walk(search_root):
            pruned_dirs: List[str] = []
            for d in dirs:
                if d in self.IGNORE_DIRS:
                    continue
                dir_full = os.path.join(root, d)
                dir_rel = os.path.relpath(dir_full, self.project_root).replace("\\", "/")
                if self._is_ignored(dir_rel):
                    continue
                pruned_dirs.append(d)
            dirs[:] = pruned_dirs

            for f in files:
                if not f.endswith(self.ALLOWED_EXTS):
                    continue
                if scope == "backend" and not f.endswith((".java", ".kt", ".py", ".go", ".cs", ".xml", ".sql", ".yml", ".yaml", ".properties")):
                    continue
                if scope == "client" and not f.endswith((".vue", ".js", ".ts", ".jsx", ".tsx")):
                    continue
                full = os.path.join(root, f)
                rel = os.path.relpath(full, self.project_root).replace("\\", "/")
                if self._is_ignored(rel):
                    continue
                if glob_pat and not (fnmatch.fnmatch(rel, glob_pat) or fnmatch.fnmatch(f, glob_pat)):
                    continue
                priority = 1
                if self.focus_dir and (rel.startswith(self.focus_dir + "/") or rel == self.focus_dir):
                    priority = 0
                candidates.append((priority, rel, full))

        candidates.sort(key=lambda item: (item[0], item[1]))

        max_hits_per_file = 3
        max_total_hits = 24
        matches: List[str] = []
        for _prio, rel, full in candidates:
            file_hits = 0
            try:
                with open(full, "r", encoding="utf-8", errors="ignore") as fp:
                    for lineno, line in enumerate(fp, 1):
                        if kw_lower in line.lower():
                            self.register_observed_file(rel, start_line=lineno, end_line=lineno)
                            matches.append(f"{rel}:{lineno}: {line.strip()[:160]}")
                            file_hits += 1
                            if len(matches) >= max_total_hits:
                                return f"=== 搜索 '{kw}' 命中前 {max_total_hits} 条 ===\n" + "\n".join(matches)
                            if file_hits >= max_hits_per_file:
                                break
            except Exception:
                continue

        if not matches:
            return f"[search_code] 未在工程内搜到 '{kw}'。"
        return f"=== 搜索 '{kw}' 命中 {len(matches)} 条 ===\n" + "\n".join(matches)
