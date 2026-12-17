"""Read-only investigation toolkit and OpenAI tool registry backed by SourceLedger & GraphStore."""
from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Type

from pydantic import AliasChoices, BaseModel, Field, ValidationError

from ..languages import ALL_CODEGRAPH_TEXT_EXTS, BACKEND_CODE_EXTS, CLIENT_CODE_EXTS, CONFIG_DATA_EXTS
from ..utils import render_numbered_lines
from ..workspace.graph_store import GraphStore
from ..workspace.repo_index import RepoIndex
from .ledger import SourceLedger

logger = logging.getLogger(__name__)

_OUTLINE_RE = re.compile(
    r"^\s*(?:<(?:template|script)\b|(?:export\s+(?:default\s+)?)?(?:async\s+)?(?:function|class|interface|type|const|let|var)\s+[A-Za-z_$][\w$]*|"
    r"(?:public|private|protected|static|async|def|func)\s+[A-Za-z_][\w$]*)"
)


class CodeGraphExploreArgs(BaseModel):
    query: str = Field(default="", description="符号名或路径关键字", validation_alias=AliasChoices("query", "keyword", "symbol"))


class ReadCodeLinesArgs(BaseModel):
    file_path: str = Field(default="", description="工程内源码相对路径", validation_alias=AliasChoices("file_path", "file", "rel_path", "path"))
    start: int = Field(default=1, description="起始行号 (1-based)", validation_alias=AliasChoices("start", "start_line"))
    end: int = Field(default=120, description="结束行号 (单次最多 200 行)", validation_alias=AliasChoices("end", "end_line"))


class SearchCodeArgs(BaseModel):
    keyword: str = Field(default="", description="待搜索的关键字或正则表达式", validation_alias=AliasChoices("keyword", "query"))
    scope: str = Field(default="all", description="搜索范围: all | client | backend")
    path_glob: str = Field(default="", description="可选文件路径通配符，如 'src/api/*' 或 '*Controller*'")
    regex: bool = Field(default=False, description="是否按正则表达式匹配")
    context_lines: int = Field(default=0, description="命中行前后上下文行数 (0~5)")


class OutlineFileArgs(BaseModel):
    file_path: str = Field(default="", description="工程内源码相对路径", validation_alias=AliasChoices("file_path", "file", "rel_path", "path"))


@dataclass
class ToolResult:
    name: str
    output: str
    ok: bool = True
    normalized_args: Dict[str, Any] = field(default_factory=dict)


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
        return {"type": "function", "function": {"name": self.name, "description": self.description, "parameters": schema}}


class ToolRegistry:
    def __init__(self, specs: Optional[Sequence[ToolSpec]] = None) -> None:
        self._specs: Dict[str, ToolSpec] = {}
        for s in (specs or ()):
            self._specs[s.name] = s

    def __len__(self) -> int:
        return len(self._specs)

    def get(self, name: str) -> Optional[ToolSpec]:
        return self._specs.get(name)

    def to_openai_tools(self) -> List[Dict[str, Any]]:
        return [s.to_openai_tool() for s in self._specs.values()]

    def execute(self, name: str, raw_args: Any) -> ToolResult:
        spec = self._specs.get(name)
        if spec is None:
            return ToolResult(name=name, output=f"[{name}] 未知工具", ok=False)
        if isinstance(raw_args, str):
            try:
                raw_args = json.loads(raw_args) if raw_args.strip() else {}
            except json.JSONDecodeError as exc:
                return ToolResult(name=name, output=f"[{name}] 参数不是合法 JSON: {exc}", ok=False)
        if not isinstance(raw_args, dict):
            return ToolResult(name=name, output=f"[{name}] 参数必须是 JSON 对象", ok=False)
        try:
            args_obj = spec.args_model.model_validate(raw_args)
        except ValidationError as exc:
            return ToolResult(name=name, output=f"[{name}] 参数校验失败: {exc}", ok=False)
        try:
            text = str(spec.handler(args_obj) or "")
        except Exception as exc:
            return ToolResult(name=name, output=f"[{name}] 执行异常: {exc}", ok=False)
        if len(text) > spec.max_output_chars:
            text = text[:spec.max_output_chars] + "\n... (工具输出超长已截断)"
        return ToolResult(name=name, output=text, ok=True, normalized_args=args_obj.model_dump())


class LocalCodeGraphToolkit:
    """Four-tool read-only code investigation kit: codegraph_explore, read_code_lines, search_code, outline_file."""

    def __init__(
        self,
        *,
        project_root: str,
        client_root: str,
        repo_index: RepoIndex,
        graph_store: GraphStore,
        ledger: SourceLedger,
        focus_dir: str = "",
        client_index: Optional[RepoIndex] = None,
    ) -> None:
        self.project_root = os.path.abspath(project_root)
        self.client_root = os.path.abspath(client_root)
        self.repo_index = repo_index
        self.graph_store = graph_store
        self.ledger = ledger
        self.focus_dir = (focus_dir or "").strip().replace("\\", "/").strip("/")
        if (
            os.path.normcase(self.client_root) != os.path.normcase(self.project_root)
            and os.path.isdir(self.client_root)
        ):
            self.client_index: Optional[RepoIndex] = (
                client_index if client_index is not None else RepoIndex(self.client_root)
            )
        else:
            self.client_index = None

    def _format_rel_path(self, abs_p: str) -> str:
        resolved = Path(abs_p).resolve()
        for base in (self.project_root, self.client_root):
            if not base:
                continue
            try:
                return resolved.relative_to(Path(base).resolve()).as_posix()
            except ValueError:
                continue
        return os.path.relpath(abs_p, self.project_root).replace("\\", "/")

    def read_code_lines(self, file_path: str, start: int = 1, end: int = 120) -> str:
        abs_p = self.ledger.safe_resolve(file_path)
        if not abs_p:
            return f"[read_code_lines] 未找到工程内文件或路径受限: {file_path}"
        rel = self._format_rel_path(abs_p)
        lines = self.repo_index.read_lines(abs_p)
        if lines is None:
            return f"[read_code_lines] 读取失败: {file_path}"
        total = len(lines)
        s = max(1, int(start))
        e = min(total, max(s, int(end)), s + 199)
        if not self.ledger.claim_tool_range(abs_p, s, e):
            return f"[read_code_lines] {rel} L{s}-L{e} 已读取过，请直接复用前文源码或读取其他行区间。"
        block = f"=== {rel} (L{s}-L{e} / total {total}) ===\n" + "\n".join(f"{i}: {lines[i - 1].rstrip()}" for i in range(s, e + 1))
        self.ledger.record_corpus(block)
        return block

    def outline_file(self, file_path: str) -> str:
        abs_p = self.ledger.safe_resolve(file_path)
        if not abs_p:
            return f"[outline_file] 未找到工程内文件: {file_path}"
        rel = self._format_rel_path(abs_p)
        lines = self.repo_index.read_lines(abs_p)
        if lines is None:
            return f"[outline_file] 读取失败: {file_path}"
        syms = self.graph_store.get_file_symbols(rel, limit=40) if self.graph_store.is_indexed() else []
        if syms:
            body = "\n".join(f"  L{s['start_line']}-{s['end_line']}: [{s['kind']}] {s['name']}" for s in syms)
            return f"=== {rel} 大纲 (total {len(lines)} 行, CodeGraph) ===\n{body}"
        hits = [f"  L{idx}: {ln.strip()[:100]}" for idx, ln in enumerate(lines, 1) if _OUTLINE_RE.match(ln)][:40]
        return f"=== {rel} 大纲 (total {len(lines)} 行) ===\n" + ("\n".join(hits) if hits else "  (未识别到显式符号)")

    def codegraph_explore(self, query: str, max_chars: int = 6000) -> str:
        q = (query or "").strip()
        if not q:
            return "[codegraph_explore] 请提供有效的符号或路径关键字。"
        if not self.graph_store.is_indexed():
            return self.search_code(q, scope="all", context_lines=2)
        nodes, _ = self.graph_store.search_nodes(q, limit=5)
        if not nodes:
            return f"[codegraph_explore] 图谱未命中 `{q}`，建议改用 `search_code`。"

        blocks: List[str] = []
        used = 0
        with self.graph_store.db_session() as conn:
            for node in nodes[:3]:
                fp = node["file_path"]
                sl, el = node["start_line"], min(node["end_line"], node["start_line"] + 90)
                lines = self.repo_index.read_lines(fp)
                reg_span: Optional[Tuple[int, int]] = None
                if lines:
                    s_c, e_c = max(1, sl), min(len(lines), el)
                    code, actual_end, _ = render_numbered_lines(
                        lines,
                        start_line=s_c,
                        end_line=e_c,
                        char_budget=2200,
                        truncation_hint="// ... (片段已截断，请用 read_code_lines 补读)",
                    )
                    if code:
                        reg_span = (s_c, actual_end)
                else:
                    code = "// [磁盘未找到源码]"
                graph = self.graph_store.explore_node_graph(node, max_depth=2, max_outgoing=8, max_incoming=3, conn=conn)
                rel_lines = []
                for out_n in graph["outgoing"][:6]:
                    rel_lines.append(f"  -> [{out_n['kind']}] {out_n['name']} ({out_n['file_path']}:{out_n['start_line']}-{out_n['end_line']})")
                for impl_n in graph["implementations"][:3]:
                    rel_lines.append(f"  => [impl] {impl_n['name']} ({impl_n['file_path']}:{impl_n['start_line']}-{impl_n['end_line']})")
                blk = f"### [{node['kind']}] {node['name']} ({fp}:{sl}-{el})\n```\n{code}\n```"
                if rel_lines:
                    blk += "\n调用关系:\n" + "\n".join(rel_lines)
                if used + len(blk) > max_chars and blocks:
                    break
                if reg_span is not None:
                    self.ledger.register(fp, start_line=reg_span[0], end_line=reg_span[1], origin="tool")
                blocks.append(blk)
                used += len(blk)
        result = "\n\n".join(blocks)
        self.ledger.record_corpus(result)
        return result

    def search_code(self, keyword: str, scope: str = "all", path_glob: str = "", regex: bool = False, context_lines: int = 0) -> str:
        kw = (keyword or "").strip()
        if not kw:
            return "[search_code] keyword 不能为空。"
        try:
            pat = re.compile(kw, re.I) if regex else re.compile(re.escape(kw), re.I)
        except re.error as exc:
            return f"[search_code] 正则无效: {exc}"

        sc = (scope or "all").strip().lower()
        exts = CLIENT_CODE_EXTS if sc == "client" else (BACKEND_CODE_EXTS + (".xml", ".sql") if sc == "backend" else ALL_CODEGRAPH_TEXT_EXTS)
        req_ctx = int(context_lines or 0)
        ctx_n = max(0, min(5, req_ctx))
        glob_p = (path_glob or "").strip().replace("\\", "/")
        # Exclude prose .md documents by default so survey/README notes cannot pollute code evidence;
        # callers that explicitly target markdown via path_glob (e.g. '*.md') still work.
        if ".md" not in glob_p.lower():
            exts = tuple(e for e in exts if e != ".md")

        hits: List[str] = []
        candidates: List[Tuple[RepoIndex, Any, str]] = []
        seen_abs: set[str] = set()
        index_owners: List[RepoIndex] = [self.repo_index]
        if self.client_index is not None:
            index_owners.append(self.client_index)
        for owner in index_owners:
            for item in owner.all_files(exts=exts):
                canon_abs = os.path.normcase(os.path.abspath(item.abs_path))
                if canon_abs in seen_abs:
                    continue
                seen_abs.add(canon_abs)
                rel = self._format_rel_path(item.abs_path)
                candidates.append((owner, item, rel))
        if self.focus_dir:
            candidates.sort(key=lambda t: (0 if self.focus_dir in t[2] else 1, t[2]))

        # When searching across all files without an explicit path_glob, reserve balanced
        # quota for runtime structured configs (excluding prose .md docs) so high-frequency
        # source imports or markdown docs cannot starve out external config/schema files.
        balanced_cfg = sc == "all" and not glob_p
        cfg_ext_set = set(CONFIG_DATA_EXTS) - {".md"}
        if balanced_cfg:
            candidates.sort(
                key=lambda t: (
                    1 if t[1].ext == ".md" else 0,
                    0 if (self.focus_dir and self.focus_dir in t[2]) else 1,
                    t[2],
                )
            )
        code_hits: List[str] = []
        cfg_hits: List[str] = []
        max_total = 20
        reserved_cfg = 6
        client_root_resolved = (
            Path(self.client_root).resolve()
            if (glob_p and self.client_index is not None)
            else None
        )

        for owner, item, rel in candidates:
            if self.graph_store.is_ignored_path(rel):
                continue
            if glob_p:
                matched_glob = (
                    fnmatch.fnmatch(rel, glob_p)
                    or fnmatch.fnmatch(item.rel_path, glob_p)
                    or fnmatch.fnmatch(item.name_lower, glob_p.lower())
                )
                if not matched_glob and client_root_resolved is not None:
                    try:
                        crel = (
                            Path(item.abs_path)
                            .resolve()
                            .relative_to(client_root_resolved)
                            .as_posix()
                        )
                        matched_glob = fnmatch.fnmatch(crel, glob_p)
                    except ValueError:
                        pass
                if not matched_glob:
                    continue
            is_cfg = item.ext in cfg_ext_set
            if balanced_cfg:
                if is_cfg and len(cfg_hits) >= max_total:
                    continue
                if (not is_cfg) and len(code_hits) >= max_total:
                    continue
                if len(code_hits) >= (max_total - reserved_cfg) and len(cfg_hits) >= reserved_cfg:
                    break
            elif len(hits) >= max_total:
                break

            lines = owner.read_lines(item.abs_path)
            if not lines:
                continue
            file_hits = 0
            for idx, ln in enumerate(lines, 1):
                if pat.search(ln):
                    s_ln, e_ln = max(1, idx - ctx_n), min(len(lines), idx + ctx_n)
                    self.ledger.register(item.abs_path, start_line=s_ln, end_line=e_ln, origin="tool")
                    excerpt = "\n".join(f"  {i}: {lines[i - 1].rstrip()[:200]}" for i in range(s_ln, e_ln + 1))
                    last_line_stripped = lines[e_ln - 1].rstrip() if e_ln <= len(lines) else ""
                    if e_ln < len(lines) and (
                        req_ctx > ctx_n
                        or (ctx_n > 0 and last_line_stripped.endswith(("{", ":")))
                    ):
                        read_end = min(len(lines), e_ln + 40)
                        excerpt += (
                            f"\n  // ... (search_code 仅展示前后 {ctx_n} 行窗口，已截断；"
                            f"勿凭残片推断完整逻辑，请用 read_code_lines('{rel}', {s_ln}, {read_end}) 精读)"
                        )
                    entry_txt = f"- `{rel}:{idx}`\n{excerpt}"
                    if balanced_cfg:
                        if is_cfg:
                            cfg_hits.append(entry_txt)
                        else:
                            code_hits.append(entry_txt)
                    else:
                        hits.append(entry_txt)
                    file_hits += 1
                    if file_hits >= 3:
                        break
                    if (not balanced_cfg) and len(hits) >= max_total:
                        break
                    if balanced_cfg:
                        if is_cfg and len(cfg_hits) >= max_total:
                            break
                        if (not is_cfg) and len(code_hits) >= max_total:
                            break

        if balanced_cfg:
            take_cfg = min(len(cfg_hits), max(reserved_cfg, max_total - len(code_hits)))
            take_code = min(len(code_hits), max_total - take_cfg)
            sel_cfg = cfg_hits[:take_cfg]
            sel_code = code_hits[:take_code]
            # Interleave config and code hits so downstream char-cap truncation never drops
            # config/schema definitions hidden behind 10+ source imports.
            hits = []
            for idx_m in range(max(len(sel_cfg), len(sel_code))):
                if idx_m < len(sel_cfg):
                    hits.append(sel_cfg[idx_m])
                if idx_m < len(sel_code):
                    hits.append(sel_code[idx_m])

        if not hits:
            return f"[search_code] 未在 scope={sc} 中匹配到 `{kw}`。"
        out = f"[search_code] 命中 {len(hits)} 处 `{kw}`:\n" + "\n".join(hits)
        self.ledger.record_corpus(out)
        return out

    def build_registry(
        self,
        max_output_chars: int = 6000,
        *,
        read_lines_max_output_chars: Optional[int] = None,
        codegraph_max_chars_fn: Optional[Callable[[], int]] = None,
    ) -> ToolRegistry:
        read_cap = max(max_output_chars, int(read_lines_max_output_chars or 0))
        cg_handler = (
            (lambda a: self.codegraph_explore(a.query, max_chars=codegraph_max_chars_fn()))
            if codegraph_max_chars_fn is not None
            else (lambda a: self.codegraph_explore(a.query, max_chars=max_output_chars))
        )
        return ToolRegistry([
            ToolSpec("codegraph_explore", "【首选】在 CodeGraph 图谱中按符号/路径检索定义体与 2 跳调用链", CodeGraphExploreArgs, cg_handler, max_output_chars),
            ToolSpec("read_code_lines", "按行号范围精读指定源码文件（单次最多 200 行）", ReadCodeLinesArgs, lambda a: self.read_code_lines(a.file_path, a.start, a.end), read_cap, parallel_safe=False),
            ToolSpec("search_code", "在源码中按关键字/正则检索匹配行（支持 path_glob 与 context_lines）", SearchCodeArgs, lambda a: self.search_code(a.keyword, a.scope, a.path_glob, a.regex, a.context_lines), max_output_chars),
            ToolSpec("outline_file", "查看文件符号与行号大纲，便于精准调用 read_code_lines", OutlineFileArgs, lambda a: self.outline_file(a.file_path), max_output_chars),
        ])
