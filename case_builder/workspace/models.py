"""Core data models for the workspace layer (call-tree nodes, zero-IO metadata, scope seeds, and backend slices)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from pydantic import BaseModel, Field

from ..budget import (
    DEFAULT_MAX_NODE_LINES,
    DEFAULT_MISSING_NODE_LINES,
    PLAN_BACKEND_TOKENS_PER_LINE,
    est_backend_line_tokens,
)
from ..entities import TableSchemaEntity
from ..utils import norm_rel_path

EXECUTABLE_NODE_KINDS = frozenset({"method", "function"})


@dataclass(frozen=True)
class FileSpanSpec:
    """One client file or explicit 1-based inclusive line span owned by a Scope."""

    path: str
    start_line: Optional[int] = None
    end_line: Optional[int] = None

    def normalized(self) -> "FileSpanSpec":
        s = int(self.start_line) if (self.start_line is not None and int(self.start_line) > 0) else None
        e = int(self.end_line) if (self.end_line is not None and int(self.end_line) > 0) else None
        if s is not None and e is not None and e < s:
            s, e = e, s
        return FileSpanSpec(path=norm_rel_path(self.path), start_line=s, end_line=e)


@dataclass(frozen=True)
class ScopeSeedSpec:
    """Explicit symbols, derived action handler symbols, and line-span seeds for one Manifest v3 Scope."""

    scope_id: str
    files: Tuple[FileSpanSpec, ...] = ()
    symbols: Tuple[str, ...] = ()
    handler_symbols: Tuple[str, ...] = ()


@dataclass(frozen=True)
class NodeSpanMeta:
    """Zero-disk-IO CodeGraph topology node metadata returned by `query_call_tree_meta`."""

    node_id: str
    kind: str
    name: str
    file_path: str
    start_line: int
    end_line: int
    depth: int

    def is_executable_code(self) -> bool:
        fp = (self.file_path or "").lower()
        return (self.kind or "").lower() in EXECUTABLE_NODE_KINDS and not fp.endswith(".xml")


def merge_line_spans(spans: Sequence[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """Merge overlapping or directly adjacent 1-based inclusive `[start, end]` line spans."""
    valid = sorted((int(s), int(e)) for s, e in spans if int(s) > 0 and int(e) >= int(s))
    if not valid:
        return []
    merged: List[Tuple[int, int]] = [valid[0]]
    for s, e in valid[1:]:
        ps, pe = merged[-1]
        if s <= pe + 1:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


@dataclass(frozen=True)
class CallTreeMeta:
    """Zero-disk-IO call-tree metadata for one backend route or symbol target."""

    target_id: str
    target_kind: str
    nodes: Tuple[NodeSpanMeta, ...] = ()

    def exec_spans_by_file(
        self,
        *,
        max_node_lines: int = DEFAULT_MAX_NODE_LINES,
    ) -> Tuple[Dict[str, List[Tuple[int, int]]], int]:
        """Return `(merged_spans_by_file, missing_line_node_count)` for executable non-XML nodes."""
        raw_by_file: Dict[str, List[Tuple[int, int]]] = {}
        missing_count = 0
        cap = max(1, int(max_node_lines))
        for nd in self.nodes:
            if not nd.is_executable_code():
                continue
            fp = norm_rel_path(nd.file_path)
            if not fp:
                continue
            if nd.start_line > 0 and nd.end_line >= nd.start_line:
                capped_end = min(nd.end_line, nd.start_line + cap - 1)
                raw_by_file.setdefault(fp, []).append((nd.start_line, capped_end))
            else:
                missing_count += 1
        return {fp: merge_line_spans(spans) for fp, spans in raw_by_file.items()}, missing_count

    def estimate_backend_lines(
        self,
        *,
        max_node_lines: int = DEFAULT_MAX_NODE_LINES,
        default_missing_lines: int = DEFAULT_MISSING_NODE_LINES,
    ) -> int:
        by_file, missing_cnt = self.exec_spans_by_file(max_node_lines=max_node_lines)
        known_lines = sum((e - s + 1) for spans in by_file.values() for s, e in spans)
        return known_lines + missing_cnt * max(1, int(default_missing_lines))

    def estimate_backend_tokens(
        self,
        *,
        tokens_per_line: int = PLAN_BACKEND_TOKENS_PER_LINE,
        max_node_lines: int = DEFAULT_MAX_NODE_LINES,
        default_missing_lines: int = DEFAULT_MISSING_NODE_LINES,
    ) -> int:
        lines = self.estimate_backend_lines(
            max_node_lines=max_node_lines,
            default_missing_lines=default_missing_lines,
        )
        return est_backend_line_tokens(lines, tokens_per_line=tokens_per_line)


def estimate_merged_backend_budget(
    metas: Sequence[CallTreeMeta],
    *,
    max_node_lines: int = DEFAULT_MAX_NODE_LINES,
    default_missing_lines: int = DEFAULT_MISSING_NODE_LINES,
    tokens_per_line: int = PLAN_BACKEND_TOKENS_PER_LINE,
) -> Tuple[int, int]:
    """Deduplicate executable line spans across multiple targets and return `(merged_lines, est_tokens)`."""
    raw_by_file: Dict[str, List[Tuple[int, int]]] = {}
    missing_ids: set[str] = set()
    cap = max(1, int(max_node_lines))
    for meta in metas or ():
        for nd in meta.nodes:
            if not nd.is_executable_code():
                continue
            fp = norm_rel_path(nd.file_path)
            if not fp:
                continue
            if nd.start_line > 0 and nd.end_line >= nd.start_line:
                capped_end = min(nd.end_line, nd.start_line + cap - 1)
                raw_by_file.setdefault(fp, []).append((nd.start_line, capped_end))
            else:
                missing_ids.add(nd.node_id or f"{fp}:{nd.name}")
    known_lines = sum(
        (e - s + 1)
        for spans in raw_by_file.values()
        for s, e in merge_line_spans(spans)
    )
    total_lines = known_lines + len(missing_ids) * max(1, int(default_missing_lines))
    return total_lines, est_backend_line_tokens(total_lines, tokens_per_line=tokens_per_line)


class CallTreeNode(BaseModel):
    node_id: str
    kind: str
    name: str
    file_path: str
    start_line: int
    end_line: int
    depth: int
    code_snippet: str = ""


class BackendSlice(BaseModel):
    matched: bool = False
    route_id: str = ""
    route_name: str = ""
    route_method: str = ""
    route_path: str = ""
    controller_file: str = ""
    controller_line: int = 0
    call_tree: List[CallTreeNode] = Field(default_factory=list)
    table_schemas: List[TableSchemaEntity] = Field(default_factory=list)
    markdown_context: str = ""
    notes: str = ""


__all__ = [
    "BackendSlice",
    "CallTreeMeta",
    "CallTreeNode",
    "EXECUTABLE_NODE_KINDS",
    "FileSpanSpec",
    "NodeSpanMeta",
    "ScopeSeedSpec",
    "estimate_merged_backend_budget",
    "merge_line_spans",
]
