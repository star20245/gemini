"""EvidenceLedger and sandboxed read-only investigation toolkit with unified ToolRegistry."""
from __future__ import annotations

import fnmatch
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Sequence, Set, Tuple, Type

from pydantic import AliasChoices, BaseModel, Field, ValidationError

from ..substrate.codegraph import CodeGraphStore
from ..substrate.workspace import (
    ALL_TEXT_EXTS,
    BACKEND_EXTS,
    CLIENT_EXTS,
    CONFIG_EXTS,
    RepoIndex,
    render_numbered_lines,
    safe_resolve_within,
)


# ---------------------------------------------------------------------------
# EvidenceLedger — Observed Files, Merged Line Ranges & Tool Corpus
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AdmittedSpan:
    rel_path: str
    start_line: int
    end_line: int
    origin: Literal["initial", "tool"]


class EvidenceLedger:
    """Thread-safe single source of truth for per-entry observed files and merged line spans."""

    def __init__(
        self,
        project_root: str | Path,
        client_root: Optional[str | Path] = None,
        *,
        repo_index: Optional[RepoIndex] = None,
    ) -> None:
        self.project_root = os.path.realpath(os.path.abspath(str(project_root)))
        self.client_root = os.path.realpath(os.path.abspath(str(client_root))) if client_root else self.project_root
        self.repo_index = repo_index
        self._lock = threading.RLock()
        self._observed_files: Set[str] = set()
        self._observed_ranges: Dict[str, Optional[List[Tuple[int, int]]]] = {}
        self._tool_ranges: Dict[str, Optional[List[Tuple[int, int]]]] = {}
        self._tool_queried_files: Set[str] = set()
        self._corpus_parts: List[str] = []

    @staticmethod
    def _merge_range(ranges: List[Tuple[int, int]], new_range: Tuple[int, int]) -> List[Tuple[int, int]]:
        merged: List[Tuple[int, int]] = []
        for s, e in sorted([*ranges, new_range]):
            if not merged or s > merged[-1][1] + 1:
                merged.append((s, e))
            else:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        return merged

    def safe_resolve(self, raw_path: str) -> Optional[str]:
        hit = safe_resolve_within((self.project_root, self.client_root), raw_path, require_file=True)
        return hit[2] if hit else None

    def _canon_rel(self, raw_path: str) -> Tuple[str, str]:
        norm = (raw_path or "").replace("\\", "/").lstrip("/")
        abs_p = self.safe_resolve(raw_path)
        canon = os.path.relpath(abs_p, self.project_root).replace("\\", "/") if abs_p else norm
        return norm, canon

    def register_range(
        self,
        path: str,
        start_line: Optional[int] = None,
        end_line: Optional[int] = None,
        *,
        origin: Literal["initial", "tool"] = "initial",
    ) -> str:
        if not path:
            return ""
        norm, canon = self._canon_rel(path)
        with self._lock:
            self._observed_files.update((norm, canon, os.path.basename(norm)))
            if origin == "tool" and canon and ("/" in canon or "." in canon):
                self._tool_queried_files.add(canon)
            if start_line is None:
                self._observed_ranges[canon] = None
                if origin == "tool":
                    self._tool_ranges[canon] = None
            else:
                s = max(1, int(start_line))
                e = max(s, int(end_line) if end_line is not None else s)
                cur = self._observed_ranges.get(canon)
                if canon not in self._observed_ranges:
                    self._observed_ranges[canon] = [(s, e)]
                elif cur is not None:
                    self._observed_ranges[canon] = self._merge_range(cur, (s, e))
                if origin == "tool":
                    tcur = self._tool_ranges.get(canon)
                    if canon not in self._tool_ranges:
                        self._tool_ranges[canon] = [(s, e)]
                    elif tcur is not None:
                        self._tool_ranges[canon] = self._merge_range(tcur, (s, e))
        return canon

    def is_tool_range_covered(self, path: str, start_line: int, end_line: int) -> bool:
        if not path:
            return False
        _, canon = self._canon_rel(path)
        with self._lock:
            if canon not in self._tool_ranges:
                return False
            spans = self._tool_ranges[canon]
            if spans is None:
                return True
            return any(rs <= start_line and end_line <= re_ln for rs, re_ln in spans)

    def admit_lines(
        self,
        raw_path: str,
        lines: Sequence[str],
        *,
        start_line: int = 1,
        end_line: Optional[int] = None,
        char_budget: Optional[int] = None,
        origin: Literal["initial", "tool"] = "initial",
    ) -> Tuple[str, Optional[AdmittedSpan], bool]:
        rendered, actual_end, truncated = render_numbered_lines(
            lines, start_line=start_line, end_line=end_line, char_budget=char_budget
        )
        if not rendered:
            return "", None, False
        s = max(1, int(start_line))
        canon = self.register_range(raw_path, start_line=s, end_line=actual_end, origin=origin)
        self.record_corpus(rendered)
        return rendered, AdmittedSpan(rel_path=canon, start_line=s, end_line=actual_end, origin=origin), truncated

    def record_corpus(self, text: str) -> None:
        if text:
            with self._lock:
                self._corpus_parts.append(text)

    def get_observed_files(self) -> Set[str]:
        with self._lock:
            return set(self._observed_files)

    def get_observed_ranges(self) -> Dict[str, Optional[List[Tuple[int, int]]]]:
        with self._lock:
            return {k: (None if v is None else list(v)) for k, v in self._observed_ranges.items()}

    def get_tool_queried_files(self) -> Set[str]:
        with self._lock:
            return set(self._tool_queried_files)

    def get_source_corpus(self) -> str:
        with self._lock:
            return "\n".join(p for p in self._corpus_parts if p)

    def stats(self) -> Dict[str, int]:
        with self._lock:
            return {
                "observed_files": len(self._observed_ranges),
                "tool_queried_files": len(self._tool_queried_files),
                "corpus_chars": sum(len(p) for p in self._corpus_parts),
            }


# ---------------------------------------------------------------------------
# ToolRegistry — Typed OpenAI Tool Specs
# ---------------------------------------------------------------------------

@dataclass
class ToolResult:
    output: str
    ok: bool = True
    normalized_args: Optional[Dict[str, Any]] = None


@dataclass
class ToolSpec:
    name: str
    description: str
    args_model: Type[BaseModel]
    handler: Callable[[Any], str]
    max_output_chars: int = 6000
    parallel_safe: bool = True

    def to_openai_tool(self) -> Dict[str, Any]:
        schema = self.args_model.model_json_schema()
        schema.pop("title", None)
        for prop in (schema.get("properties") or {}).values():
            if isinstance(prop, dict):
                prop.pop("title", None)
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": schema,
            },
        }


class ToolRegistry:
    def __init__(self, specs: Optional[Sequence[ToolSpec]] = None) -> None:
        self._specs: Dict[str, ToolSpec] = {}
        for sp in specs or ():
            self._specs[sp.name] = sp

    def __len__(self) -> int:
        return len(self._specs)

    def get(self, name: str) -> Optional[ToolSpec]:
        return self._specs.get(name)

    def to_openai_tools(self) -> List[Dict[str, Any]]:
        return [sp.to_openai_tool() for sp in self._specs.values()]

    def execute(self, name: str, raw_args: Any) -> ToolResult:
        spec = self._specs.get(name)
        if spec is None:
            return ToolResult(output=f"[错误] 未知工具: {name}", ok=False)
        args_dict = raw_args if isinstance(raw_args, dict) else {}
        try:
            validated = spec.args_model.model_validate(args_dict)
        except ValidationError as exc:
            first = exc.errors()[0] if exc.errors() else {}
            loc = ".".join(str(x) for x in first.get("loc", ())) or "args"
            return ToolResult(output=f"[{name}] 参数校验失败: {loc}: {first.get('msg', exc)}", ok=False)
        try:
            out = str(spec.handler(validated) or "")
        except Exception as exc:
            return ToolResult(output=f"[{name}] 执行异常: {exc}", ok=False, normalized_args=validated.model_dump())
        if spec.max_output_chars > 0 and len(out) > spec.max_output_chars:
            out = out[:spec.max_output_chars] + "\n... (工具输出过长已截断)"
        return ToolResult(output=out, ok=True, normalized_args=validated.model_dump())


# ---------------------------------------------------------------------------
# Sandboxed ReadOnlyToolkit (4 Core Tools)
# ---------------------------------------------------------------------------

class _CodeGraphExploreArgs(BaseModel):
    query: str = Field(default="", description="符号名或路径关键字", validation_alias=AliasChoices("query", "keyword", "symbol"))


class _ReadCodeLinesArgs(BaseModel):
    file_path: str = Field(default="", description="工程内源码相对路径", validation_alias=AliasChoices("file_path", "file", "rel_path", "path"))
    start: int = Field(default=1, description="起始行号 (1-based)", validation_alias=AliasChoices("start", "start_line"))
    end: int = Field(default=120, description="结束行号 (单次最多 200 行)", validation_alias=AliasChoices("end", "end_line"))


class _SearchCodeArgs(BaseModel):
    keyword: str = Field(default="", description="检索关键字或正则", validation_alias=AliasChoices("keyword", "query", "pattern"))
    scope: str = Field(default="all", description="检索范围: all | client | backend")
    path_glob: str = Field(default="", description="可选路径通配符如 '*.java'")
    regex: bool = Field(default=False, description="是否按正则表达式检索")
    context_lines: int = Field(default=0, description="命中行前后上下文行数 (0~5)")


class _OutlineFileArgs(BaseModel):
    file_path: str = Field(default="", description="工程内源码相对路径", validation_alias=AliasChoices("file_path", "file", "rel_path", "path"))


_OUTLINE_RE = re.compile(
    r"^\s*(?:<(?:template|script)\b|(?:export\s+(?:default\s+)?)?(?:async\s+)?(?:function|class|interface|type|const|let|var)\s+[A-Za-z_$][\w$]*|"
    r"(?:public|private|protected|static|async|def|func|fn|pub\s+fn)\s+[A-Za-z_][\w$]*)"
)


class ReadOnlyToolkit:
    """Zero-overhead sandboxed read-only toolkit backed by CodeGraphStore, RepoIndex, and EvidenceLedger."""

    def __init__(
        self,
        project_root: str | Path,
        *,
        client_root: Optional[str | Path] = None,
        repo_index: Optional[RepoIndex] = None,
        codegraph: Optional[CodeGraphStore] = None,
        ledger: Optional[EvidenceLedger] = None,
        focus_dir: str = "",
    ) -> None:
        self.project_root = os.path.realpath(os.path.abspath(str(project_root)))
        self.client_root = os.path.realpath(os.path.abspath(str(client_root))) if client_root else self.project_root
        self.repo_index = repo_index or RepoIndex(self.project_root)
        self.codegraph = codegraph or CodeGraphStore(self.project_root, repo_index=self.repo_index)
        self.ledger = ledger or EvidenceLedger(self.project_root, self.client_root, repo_index=self.repo_index)
        self.focus_dir = (focus_dir or "").replace("\\", "/").strip("/")

    def read_code_lines(self, file_path: str, start: int = 1, end: int = 120) -> str:
        abs_p = self.ledger.safe_resolve(file_path)
        if not abs_p:
            return f"[read_code_lines] 未找到工程内文件或路径受限: {file_path}"
        rel = os.path.relpath(abs_p, self.project_root).replace("\\", "/")
        lines = self.repo_index.read_lines(abs_p)
        if lines is None:
            try:
                lines = Path(abs_p).read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                return f"[read_code_lines] 读取失败: {file_path}"
        total = len(lines)
        s = max(1, int(start))
        e = min(total, max(s, int(end)), s + 199)
        if self.ledger.is_tool_range_covered(rel, s, e):
            return f"[read_code_lines] {rel} L{s}-L{e} 已在本轮工具历史中完整读取过，请直接复用前文源码或读取其他未读行区间。"
        self.ledger.register_range(rel, start_line=s, end_line=e, origin="tool")
        if file_path and file_path != rel:
            self.ledger.register_range(file_path, start_line=s, end_line=e, origin="tool")
        body = "\n".join(f"{ln}: {lines[ln - 1].rstrip()}" for ln in range(s, e + 1))
        block = f"=== {rel} (L{s}-L{e} / total {total}) ===\n{body}"
        self.ledger.record_corpus(block)
        return block

    def codegraph_explore(self, query: str, *, max_chars: int = 6000) -> str:
        q = (query or "").strip()
        if not q:
            return "[codegraph_explore] 请提供有效的符号或路径关键字。"
        if not self.codegraph.is_indexed():
            return self.search_code(q)

        with self.codegraph:
            ranked, used_fts = self.codegraph.search_nodes(q, limit=6)
            if not ranked:
                return f"[codegraph_explore] 图谱未命中 '{q}'，回退文本搜索:\n" + self.search_code(q)

            out = [f"=== CodeGraph 探索: '{q}' (命中 {len(ranked)} 节点, 检索={'FTS5' if used_fts else 'SQLite'}) ==="]
            used = len(out[0])
            for node in ranked:
                if used >= max_chars:
                    out.append("\n... (后续命中符号因预算限制已省略)")
                    break
                fp = str(node.get("file_path") or "").replace("\\", "/")
                sline = int(node.get("start_line") or 1)
                eline = int(node.get("end_line") or sline)
                disp = str(node.get("qualified_name") or node.get("name") or "")
                snippet = self.read_code_lines(fp, sline, min(eline, sline + 79))
                block = f"\n[{node.get('kind', 'symbol')}] {disp} ({fp}:{sline}-{eline})\n{snippet}"
                out.append(block)
                used += len(block) + 1
            return "\n".join(out)

    def search_code(
        self,
        keyword: str,
        *,
        scope: str = "all",
        path_glob: str = "",
        regex: bool = False,
        context_lines: int = 0,
    ) -> str:
        kw = (keyword or "").strip()
        if not kw:
            return "[search_code] 关键字为空。"
        rx = None
        if regex:
            try:
                rx = re.compile(kw, re.I)
            except re.error as exc:
                return f"[search_code] 正则表达式无效: {exc}"

        ctx_n = max(0, min(5, int(context_lines or 0)))
        kw_l = kw.lower()
        glob_pat = (path_glob or "").strip().replace("\\", "/")
        client_pfx = os.path.relpath(self.client_root, self.project_root).replace("\\", "/").strip("/")
        allowed_exts = (
            CLIENT_EXTS if scope == "client"
            else (BACKEND_EXTS + CONFIG_EXTS if scope == "backend" else ALL_TEXT_EXTS)
        )

        cands: List[Tuple[int, str, str]] = []
        for item in self.repo_index.all_files(exts=allowed_exts):
            if scope == "client" and client_pfx not in ("", ".") and not (
                item.rel_path == client_pfx or item.rel_path.startswith(client_pfx + "/")
            ):
                continue
            fname = os.path.basename(item.rel_path)
            if glob_pat and not (fnmatch.fnmatch(item.rel_path, glob_pat) or fnmatch.fnmatch(fname, glob_pat)):
                continue
            prio = 0 if (self.focus_dir and (item.rel_path == self.focus_dir or item.rel_path.startswith(self.focus_dir + "/"))) else 1
            cands.append((prio, item.rel_path, item.abs_path))
        cands.sort(key=lambda x: (x[0], x[1]))

        shown = total_hits = 0
        matches: List[str] = []
        for _prio, rel, full in cands:
            lines = self.repo_index.read_lines(full)
            if not lines:
                continue
            hits = [
                ln for ln, line in enumerate(lines, 1)
                if (rx.search(line) is not None if rx is not None else kw_l in line.lower())
            ]
            if not hits:
                continue
            total_hits += len(hits)
            if shown >= 16:
                continue
            for per_file, lineno in enumerate(hits):
                if shown >= 16 or per_file >= 3:
                    break
                shown += 1
                cs = max(1, lineno - ctx_n) if ctx_n else lineno
                ce = min(len(lines), lineno + ctx_n) if ctx_n else lineno
                self.ledger.register_range(rel, start_line=cs, end_line=ce, origin="tool")
                matches.append(f"{rel}:{lineno}: {lines[lineno - 1].strip()[:160]}")
                for cln in range(cs, ce + 1):
                    if cln != lineno:
                        matches.append(f"  {rel}:{cln}: {lines[cln - 1].strip()[:140]}")

        if not matches:
            return f"[search_code] 未在工程内搜到 '{kw}'。"
        header = f"=== 搜索 '{kw}' 展示前 {shown} 条 (共命中 {total_hits} 条) ===" if total_hits > shown else f"=== 搜索 '{kw}' 命中 {shown} 条 ==="
        res = header + "\n" + "\n".join(matches)
        self.ledger.record_corpus(res)
        return res

    def outline_file(self, file_path: str) -> str:
        abs_p = self.ledger.safe_resolve(file_path)
        if not abs_p:
            return f"[outline_file] 未找到工程内文件或路径受限: {file_path}"
        rel = os.path.relpath(abs_p, self.project_root).replace("\\", "/")
        hint = "\n> 提示：以上大纲仅用于定位符号起止行，写入 code_anchor 前请先用 read_code_lines 核实对应区段源码。"
        if self.codegraph.is_indexed():
            syms = self.codegraph.get_file_symbols(rel, limit=40)
            if syms:
                rows = [f"- [{s.get('kind', 'symbol')}] {s['name']} (L{s['start_line']}-L{s['end_line']})" for s in syms]
                return f"=== 大纲 {rel} ({len(rows)} 个符号) ===\n" + "\n".join(rows) + hint
        lines = self.repo_index.read_lines(abs_p)
        if lines is None:
            return f"[outline_file] 读取失败: {file_path}"
        entries = [f"- L{i}: {ln.strip()[:100]}" for i, ln in enumerate(lines, 1) if _OUTLINE_RE.search(ln)][:40]
        if not entries:
            return f"=== 大纲 {rel} (共 {len(lines)} 行，未识别顶层符号，可直接 read_code_lines) ==="
        return f"=== 大纲 {rel} (共 {len(lines)} 行，前 {len(entries)} 个定义) ===\n" + "\n".join(entries) + hint

    def build_registry(self, *, max_output_chars: int = 6000) -> ToolRegistry:
        return ToolRegistry([
            ToolSpec(
                name="codegraph_explore",
                description="【首选】在 CodeGraph 图谱中按函数/接口/命令名检索定义体及源码（无索引时自动回退搜索）",
                args_model=_CodeGraphExploreArgs,
                handler=lambda a: self.codegraph_explore(a.query, max_chars=max_output_chars),
                max_output_chars=max_output_chars,
                parallel_safe=True,
            ),
            ToolSpec(
                name="read_code_lines",
                description="按行号范围只读查看工程内指定源码文件内容（单次最多 200 行）",
                args_model=_ReadCodeLinesArgs,
                handler=lambda a: self.read_code_lines(a.file_path, start=a.start, end=a.end),
                max_output_chars=max_output_chars,
                parallel_safe=True,
            ),
            ToolSpec(
                name="search_code",
                description="在工程源码中按关键字或正则检索匹配行（支持 context_lines 查看上下文）",
                args_model=_SearchCodeArgs,
                handler=lambda a: self.search_code(
                    a.keyword, scope=a.scope, path_glob=a.path_glob, regex=a.regex, context_lines=a.context_lines
                ),
                max_output_chars=max_output_chars,
                parallel_safe=True,
            ),
            ToolSpec(
                name="outline_file",
                description="查看指定文件的符号与行号大纲（定位起止行后再按需调 read_code_lines）",
                args_model=_OutlineFileArgs,
                handler=lambda a: self.outline_file(a.file_path),
                max_output_chars=max_output_chars,
                parallel_safe=True,
            ),
        ])
