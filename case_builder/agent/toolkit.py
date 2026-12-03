"""Read-only CodeGraph & sandboxed file investigation toolkit backed by RepoIndex and GraphSlicer."""
from __future__ import annotations

import fnmatch
import logging
import os
import re
import shutil
import subprocess
from abc import ABC, abstractmethod
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from ..graph.graph_slicer import GraphSlicer
from ..languages import ALL_CODEGRAPH_TEXT_EXTS, BACKEND_CODE_EXTS, CLIENT_CODE_EXTS, CODE_FILE_PATTERN, CONFIG_DATA_EXTS
from ..profile.loader import load_project_profile
from ..repo_index import RepoIndex
from ..utils import DEFAULT_IGNORE_DIRS
from .evidence_ledger import EvidenceLedger

logger = logging.getLogger(__name__)


class IInvestigationToolkit(ABC):
    @abstractmethod
    def codegraph_explore(self, query: str) -> str: pass
    @abstractmethod
    def read_code_lines(self, file_path: str, start: int = 1, end: int = 120) -> str: pass
    @abstractmethod
    def search_code(self, keyword: str, scope: str = "all", path_glob: str = "", regex: bool = False, context_lines: int = 0) -> str: pass
    def outline_file(self, file_path: str) -> str:
        return f"[outline_file] 当前工具箱未实现文件大纲查看: {file_path}"
    @abstractmethod
    def get_observed_files(self) -> Set[str]: pass
    def get_observed_ranges(self) -> Dict[str, Optional[List[Tuple[int, int]]]]: return {}
    def get_tool_queried_files(self) -> Set[str]: return set()
    def get_source_corpus(self) -> str: return ""


class LocalCodeGraphToolkit(IInvestigationToolkit):
    """Zero-overhead CodeGraph SQLite/FTS5 + RepoIndex file search/outline toolkit."""

    IGNORE_DIRS = DEFAULT_IGNORE_DIRS
    ALLOWED_EXTS = ALL_CODEGRAPH_TEXT_EXTS
    _PATH_TOKEN_RE = re.compile(CODE_FILE_PATTERN)
    _OUTLINE_RE = re.compile(
        r"^\s*(?:<(?:template|script)\b|(?:export\s+(?:default\s+)?)?(?:async\s+)?(?:function|class|interface|type|const|let|var)\s+[A-Za-z_$][\w$]*|"
        r"(?:public|private|protected|static|async|def|func)\s+[A-Za-z_][\w$]*)"
    )

    def __init__(
        self, project_root: str, client_root: Optional[str] = None, dialect_profile: Optional[Any] = None,
        graph_slicer: Optional[GraphSlicer] = None, ignore_path_patterns: Optional[List[str]] = None,
        explore_backend: Optional[str] = None, external_explore_fn: Optional[Callable[[str], Optional[str]]] = None,
        focus_dir: Optional[str] = None, ledger: Optional[EvidenceLedger] = None, repo_index: Optional[RepoIndex] = None,
    ):
        self.project_root = os.path.abspath(project_root)
        self.client_root = os.path.abspath(client_root) if client_root else self.project_root
        self.db_path = os.path.join(self.project_root, ".codegraph", "codegraph.db")
        self.focus_dir = (focus_dir or "").strip().replace("\\", "/").strip("/")
        if dialect_profile is None:
            dialect_profile = getattr(graph_slicer, "dialect_profile", None) if graph_slicer is not None else load_project_profile(self.project_root)[0]
        self.dialect_profile = dialect_profile
        self._extra_ignore_patterns: Tuple[str, ...] = tuple(dict.fromkeys(p.strip() for p in (ignore_path_patterns or []) if p and p.strip()))
        self.repo_index = repo_index or getattr(graph_slicer, "repo_index", None) or RepoIndex(self.project_root)
        self.ledger = ledger or EvidenceLedger(self.project_root, self.client_root, repo_index=self.repo_index)
        if self.ledger.repo_index is None:
            self.ledger.repo_index = self.repo_index
        self.graph_slicer = graph_slicer or GraphSlicer(
            self.project_root, auto_index=False, dialect_profile=self.dialect_profile,
            ignore_path_patterns=list(self._extra_ignore_patterns) or None, repo_index=self.repo_index,
        )
        bs_d = getattr(self.dialect_profile, "backend_slicing", None) if self.dialect_profile else None
        self.explore_backend = str(explore_backend or (getattr(bs_d, "explore_backend", None) if bs_d else None) or os.environ.get("CODEGRAPH_EXPLORE_BACKEND") or "sqlite").strip().lower() or "sqlite"
        self.external_explore_fn = external_explore_fn

    @property
    def observed_files(self) -> Set[str]: return self.ledger._observed_files
    @property
    def observed_ranges(self) -> Dict[str, Optional[List[Tuple[int, int]]]]: return self.ledger._observed_ranges
    def register_observed_file(self, path: str, start_line: Optional[int] = None, end_line: Optional[int] = None, *, origin: str = "initial"):
        self.ledger.register_range(path, start_line=start_line, end_line=end_line, origin="tool" if origin == "tool" else "initial")
    def get_observed_files(self) -> Set[str]: return self.ledger.get_observed_files()
    def get_observed_ranges(self) -> Dict[str, Optional[List[Tuple[int, int]]]]: return self.ledger.get_observed_ranges()
    def get_tool_queried_files(self) -> Set[str]: return self.ledger.get_tool_queried_files()
    def get_source_corpus(self) -> str: return self.ledger.get_source_corpus()
    def _safe_resolve(self, file_path: str) -> Optional[str]: return self.ledger.safe_resolve(file_path)
    def _is_ignored(self, rel_path: str) -> bool: return self.graph_slicer.is_ignored_path(rel_path, extra_patterns=self._extra_ignore_patterns)

    def _register_observed_from_text(self, text: str) -> None:
        span_re = re.compile(rf"(?P<_p>{CODE_FILE_PATTERN})(?::(?P<_s>\d+)(?:-(?P<_e>\d+))?)?")
        matched_spans: Dict[str, List[Tuple[Optional[int], Optional[int]]]] = {}
        for m in span_re.finditer(text or ""):
            s_ln = int(m.group("_s")) if m.group("_s") else None
            matched_spans.setdefault(m.group("_p"), []).append((s_ln, int(m.group("_e")) if m.group("_e") else s_ln))
        for raw, spans in matched_spans.items():
            if not (abs_p := self._safe_resolve(raw)):
                continue
            rel = os.path.relpath(abs_p, self.project_root).replace("\\", "/")
            if not self._is_ignored(rel):
                for s_ln, e_ln in spans:
                    self.register_observed_file(rel, start_line=s_ln, end_line=e_ln, origin="tool")

    def read_code_lines(self, file_path: str, start: int = 1, end: int = 120) -> str:
        abs_path = self._safe_resolve(file_path)
        if not abs_path:
            return f"[read_code_lines] 未找到工程内文件或路径受限: {file_path}"
        rel = os.path.relpath(abs_path, self.project_root).replace("\\", "/")
        lines = self.repo_index.read_lines(abs_path)
        if lines is None:
            return f"[read_code_lines] 读取失败: {file_path}"
        total = len(lines)
        s = max(1, int(start))
        e = min(total, max(s, int(end)), s + 199)
        if self.ledger.is_tool_range_covered(rel, s, e):
            return f"[read_code_lines] {rel} L{s}-L{e} 已在本轮工具历史中完整读取过，请直接复用前文源码或读取其他未读行区间。"
        self.register_observed_file(rel, start_line=s, end_line=e, origin="tool")
        if file_path and file_path != rel:
            self.register_observed_file(file_path, start_line=s, end_line=e, origin="tool")
        block = f"=== {rel} (L{s}-L{e} / total {total}) ===\n" + "\n".join(f"{idx}: {lines[idx - 1].rstrip()}" for idx in range(s, e + 1))
        self.ledger.record_corpus(block)
        return block

    def _try_cli_explore(self, query: str, max_chars: int = 6000) -> Optional[str]:
        cli_bin = shutil.which("codegraph")
        if not cli_bin:
            return None
        try:
            proc = subprocess.run([cli_bin, "explore", query], cwd=self.project_root, capture_output=True, text=True, timeout=15)
            out = (proc.stdout or "").strip()
            if proc.returncode != 0 or not out:
                return None
            clipped = out[:max_chars] + ("\n... (CLI 输出过长已截断)" if len(out) > max_chars else "")
            self._register_observed_from_text(clipped)
            return clipped
        except Exception:
            return None

    def codegraph_explore(self, query: str, max_chars: int = 6000) -> str:
        q = (query or "").strip()
        if not q:
            return "[codegraph_explore] 请提供有效的符号或路径关键字。"
        if self.external_explore_fn is not None:
            try:
                if isinstance(ext := self.external_explore_fn(q), str) and ext.strip():
                    clipped = ext.strip()[:max_chars] + ("\n... (外部探索输出过长已截断)" if len(ext.strip()) > max_chars else "")
                    self._register_observed_from_text(clipped)
                    return clipped
            except Exception as exc:
                logger.debug("[LocalCodeGraphToolkit] external_explore_fn 回退 SQLite: %s", exc)

        if self.explore_backend == "cli" and os.path.isfile(self.db_path):
            if cli_out := self._try_cli_explore(q, max_chars=max_chars):
                return cli_out
        if not os.path.isfile(self.db_path):
            return self.search_code(q)

        raw_tokens, ident_tokens = GraphSlicer._tokenize_explore_query(q)
        if not raw_tokens and not ident_tokens:
            return "[codegraph_explore] 请提供有效的符号或路径关键字。"
        try:
            with self.graph_slicer.db_session() as conn:
                if conn is None:
                    return self.search_code(q)
                ranked, used_fts5 = self.graph_slicer.search_nodes(q, limit=6, extra_ignore_patterns=self._extra_ignore_patterns, conn=conn)
                if not ranked:
                    return f"[codegraph_explore] 图谱中未找到与 '{q}' 匹配的节点，改用源码文本搜索结果:\n" + self.search_code(raw_tokens[0] if raw_tokens else ident_tokens[0])

                out = [f"=== CodeGraph 探索结果: '{q}' (命中 {len(ranked)} 个核心符号, 检索={'FTS5' if used_fts5 else 'SQLite'}) ==="]
                cur_len = len(out[0])
                for node in ranked:
                    if cur_len >= max_chars:
                        out.append("\n... (后续命中符号因预算限制已省略，请缩小查询关键字或按行读取)")
                        break
                    qname = node.get("qualified_name") or ""
                    disp = qname if (qname and qname != node["name"] and len(qname) <= 80) else node["name"]
                    parts = [f"\n[{node['kind']}] {disp} ({node['file_path']}:{node['start_line']}-{node['end_line']})"]
                    g = self.graph_slicer.explore_node_graph(node, max_depth=2, max_outgoing=10, max_incoming=4, extra_ignore_patterns=self._extra_ignore_patterns, conn=conn)
                    if g.get("outgoing"):
                        parts.append("  -> 出边关系: " + "; ".join(f"{'[2跳] ' if it.get('depth', 1) > 1 else ''}{it['edge_kind']} {it['kind']} {it['name']}({it['file_path']}:{it['start_line']})" for it in g["outgoing"]))
                    if g.get("implementations"):
                        parts.append("  -> 实现类: " + "; ".join(f"{im['kind']} {im['name']}({im['file_path']}:{im['start_line']})" for im in g["implementations"]))
                    if g.get("incoming"):
                        parts.append("  <- 入边调用: " + "; ".join(f"{inc['kind']} {inc['name']}({inc['file_path']}:{inc['start_line']})" for inc in g["incoming"]))
                    parts.append(self.read_code_lines(node["file_path"], node["start_line"], min(node["end_line"], node["start_line"] + 99)))
                    block = "\n".join(parts)
                    out.append(block)
                    cur_len += len(block) + 1
                return "\n".join(out)
        except Exception as e:
            return f"[codegraph_explore] 查询异常: {e}"

    def search_code(self, keyword: str, scope: str = "all", path_glob: str = "", regex: bool = False, context_lines: int = 0) -> str:
        kw = keyword.strip()
        if not kw:
            return "[search_code] 关键字为空。"
        rx = None
        if regex:
            try:
                rx = re.compile(kw, re.I)
            except re.error as exc:
                return f"[search_code] 正则表达式无效: {exc}"

        ctx_n, kw_l = max(0, min(5, int(context_lines or 0))), kw.lower()
        glob_pat = (path_glob or "").strip().replace("\\", "/")
        client_pfx = os.path.relpath(self.client_root, self.project_root).replace("\\", "/").strip("/")
        allowed_exts = (
            CLIENT_CODE_EXTS if scope == "client"
            else (BACKEND_CODE_EXTS + CONFIG_DATA_EXTS if scope == "backend" else self.ALLOWED_EXTS)
        )
        cands: List[Tuple[int, str, str]] = []
        for item in self.repo_index.all_files(exts=allowed_exts):
            if scope == "client" and client_pfx not in ("", ".") and not (item.rel_path == client_pfx or item.rel_path.startswith(client_pfx + "/")):
                continue
            if self._is_ignored(item.rel_path):
                continue
            fname = os.path.basename(item.rel_path)
            if glob_pat and not (fnmatch.fnmatch(item.rel_path, glob_pat) or fnmatch.fnmatch(fname, glob_pat)):
                continue
            prio = 0 if (self.focus_dir and (item.rel_path == self.focus_dir or item.rel_path.startswith(self.focus_dir + "/"))) else 1
            cands.append((prio, item.rel_path, item.abs_path))
        cands.sort(key=lambda x: (x[0], x[1]))

        shown, total_hits, matches = 0, 0, []
        for _prio, rel, full in cands:
            if not (lines := self.repo_index.read_lines(full)):
                continue
            hits = [ln for ln, line in enumerate(lines, 1) if (rx.search(line) is not None if rx is not None else kw_l in line.lower())]
            if not hits:
                continue
            total_hits += len(hits)
            if shown >= 16:
                continue
            for file_shown, lineno in enumerate(hits):
                if shown >= 16 or file_shown >= 3:
                    break
                shown += 1
                cs, ce = (lineno, lineno) if ctx_n == 0 else (max(1, lineno - ctx_n), min(len(lines), lineno + ctx_n))
                self.register_observed_file(rel, start_line=cs, end_line=ce, origin="tool")
                matches.append(f"{rel}:{lineno}: {lines[lineno - 1].strip()[:160]}")
                for cln in range(cs, ce + 1):
                    if cln != lineno:
                        matches.append(f"  {rel}:{cln}: {lines[cln - 1].strip()[:140]}")

        if not matches:
            return f"[search_code] 未在工程内搜到 '{kw}'。"
        header = f"=== 搜索 '{kw}' 展示前 {shown} 条 (共命中 {total_hits} 条) ===" if total_hits > shown else f"=== 搜索 '{kw}' 命中 {shown} 条 ==="
        res = f"{header}\n" + "\n".join(matches)
        self.ledger.record_corpus(res)
        return res

    def outline_file(self, file_path: str) -> str:
        abs_path = self._safe_resolve(file_path)
        if not abs_path:
            return f"[outline_file] 未找到工程内文件或路径受限: {file_path}"
        rel = os.path.relpath(abs_path, self.project_root).replace("\\", "/")
        hint = "\n> 提示：以上大纲仅用于定位符号起止行，写入 code_anchor 前请先用 read_code_lines 核实对应区段源码。"
        if self.graph_slicer.is_indexed() and (syms := self.graph_slicer.get_file_symbols(rel, limit=40)):
            lines = [f"- [{s.get('kind', 'symbol')}] {s['name']} (L{s['start_line']}-L{s['end_line']})" for s in syms]
            return f"=== 大纲 {rel} ({len(lines)} 个符号) ===\n" + "\n".join(lines) + hint
        raw_lines = self.repo_index.read_lines(abs_path)
        if raw_lines is None:
            return f"[outline_file] 读取失败: {file_path}"
        entries = [f"- L{i}: {ln.strip()[:100]}" for i, ln in enumerate(raw_lines, 1) if self._OUTLINE_RE.search(ln)][:40]
        if not entries:
            return f"=== 大纲 {rel} (共 {len(raw_lines)} 行，未识别出顶层符号，可直接 read_code_lines) ==="
        return f"=== 大纲 {rel} (共 {len(raw_lines)} 行，前 {len(entries)} 个定义) ===\n" + "\n".join(entries) + hint
