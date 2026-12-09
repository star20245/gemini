"""Unified SourceLedger: single source of truth for observed files, line spans, disk excerpts, and unobserved spans."""
from __future__ import annotations

import os
import posixpath
import re
import threading
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

from ..llm.entities import CodeAnchor
from ..utils import safe_resolve_within
from ..workspace.graph_store import GraphStore
from ..workspace.repo_index import RepoIndex


class SourceLedger:
    """Tracks every file and line span shown to the agent, and resolves/excerpts anchors against disk."""

    def __init__(
        self,
        project_root: Optional[str] = None,
        client_root: Optional[str] = None,
        *,
        repo_index: Optional[RepoIndex] = None,
        graph_store: Optional[GraphStore] = None,
    ) -> None:
        self.project_root = os.path.abspath(project_root) if project_root else ""
        self.client_root = os.path.abspath(client_root) if client_root else self.project_root
        self.roots: Tuple[Path, ...] = tuple(
            dict.fromkeys(Path(r).resolve() for r in (self.client_root, self.project_root) if r and os.path.isdir(r))
        )
        self.on_disk = bool(self.roots)
        self.repo_index = repo_index
        self.graph_store = graph_store

        self._lock = threading.RLock()
        self._observed_files: Set[str] = set()
        self._tool_files: Set[str] = set()
        self._observed_ranges: Dict[Path, Optional[List[Tuple[int, int]]]] = {}
        self._tool_ranges: Dict[Path, List[Tuple[int, int]]] = {}
        self._by_name: Dict[str, Set[Path]] = defaultdict(set)
        self._observed_paths: Set[Path] = set()
        self._corpus_parts: List[str] = []

    def safe_resolve(self, file_path: str) -> Optional[str]:
        raw = (file_path or "").strip()
        if not raw or not self.on_disk:
            return None
        bases = [str(r) for r in self.roots]
        hit = safe_resolve_within(bases, raw, require_file=True)
        if hit:
            return hit[2]
        if not os.path.isabs(raw):
            clean = raw.replace("\\", "/").lstrip("./")
            cname = os.path.basename(self.client_root).strip("/\\")
            if cname and clean.startswith(cname + "/"):
                if hit2 := safe_resolve_within(bases, clean[len(cname) + 1:], require_file=True):
                    return hit2[2]
        return None

    def register(
        self,
        path: str,
        *,
        start_line: Optional[int] = None,
        end_line: Optional[int] = None,
        origin: str = "initial",
    ) -> Optional[str]:
        raw = (path or "").strip().replace("\\", "/")
        if not raw:
            return None
        norm_rel = raw.lstrip("./")
        abs_p = self.safe_resolve(raw) if self.on_disk else None
        key_path = Path(abs_p).resolve() if abs_p else Path(norm_rel)

        if abs_p and self.project_root:
            try:
                norm_rel = os.path.relpath(abs_p, self.project_root).replace("\\", "/")
            except ValueError:
                pass

        span: Optional[Tuple[int, int]] = None
        if start_line is not None and start_line > 0:
            s = int(start_line)
            e = int(end_line) if (end_line is not None and end_line >= s) else s
            span = (s, e)

        with self._lock:
            self._observed_paths.add(key_path)
            self._by_name[key_path.name].add(key_path)
            self._observed_files.add(norm_rel)
            if raw != norm_rel:
                self._observed_files.add(raw)
            if origin == "tool":
                self._tool_files.add(norm_rel)

            if span is None:
                self._observed_ranges[key_path] = None
            else:
                cur = self._observed_ranges.get(key_path)
                if key_path not in self._observed_ranges:
                    self._observed_ranges[key_path] = [span]
                elif cur is not None:
                    cur.append(span)
                if origin == "tool":
                    self._tool_ranges.setdefault(key_path, []).append(span)
        return norm_rel

    def record_corpus(self, text: str) -> None:
        if text:
            with self._lock:
                self._corpus_parts.append(text)

    def get_source_corpus(self) -> str:
        with self._lock:
            return "\n\n".join(self._corpus_parts)

    def get_observed_files(self) -> Set[str]:
        with self._lock:
            return set(self._observed_files)

    def get_tool_queried_files(self) -> Set[str]:
        with self._lock:
            return set(self._tool_files)

    def is_tool_range_covered(self, path: str, start: int, end: int) -> bool:
        abs_p = self.safe_resolve(path) if self.on_disk else None
        key_path = Path(abs_p).resolve() if abs_p else Path((path or "").replace("\\", "/").lstrip("./"))
        with self._lock:
            spans = self.merge_spans(self._tool_ranges.get(key_path, ()))
        return any(rs <= start and end <= re_ln for rs, re_ln in spans)

    @staticmethod
    def merge_spans(spans: Sequence[Tuple[int, int]], gap: int = 1) -> List[Tuple[int, int]]:
        valid = sorted((max(1, int(s)), max(1, int(e))) for s, e in spans if e >= s)
        if not valid:
            return []
        merged: List[Tuple[int, int]] = [valid[0]]
        for s, e in valid[1:]:
            if s <= merged[-1][1] + gap:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))
        return merged

    def match(self, ref: str) -> Optional[Path]:
        raw = (ref or "").strip().replace("\\", "/")
        if not raw:
            return None
        if ".." in raw.split("/"):
            norm = posixpath.normpath(raw)
            if not norm or norm == "." or norm.startswith(".."):
                return None
            raw = norm
        with self._lock:
            if self.on_disk:
                if abs_p := self.safe_resolve(raw):
                    cand = Path(abs_p).resolve()
                    if cand in self._observed_paths:
                        return cand
            p = Path(raw.lstrip("./"))
            if p in self._observed_paths:
                return p
            cands = self._by_name.get(p.name, set())
            if len(cands) == 1:
                return next(iter(cands))
            if p.parent != Path("."):
                parts = tuple(x.lower() for x in p.parts)
                hits = [obs for obs in cands if len(obs.parts) >= len(parts) and tuple(x.lower() for x in obs.parts[-len(parts):]) == parts]
                if len(hits) == 1:
                    return hits[0]
        return None

    def read_lines(self, source: Path) -> Optional[List[str]]:
        if not self.on_disk:
            return None
        if self.repo_index is not None:
            if (lines := self.repo_index.read_lines(str(source))) is not None:
                return lines
        try:
            return source.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return None

    def is_range_observed(self, source: Path, start: int, end: int, tolerance: int = 2) -> Tuple[bool, Optional[List[Tuple[int, int]]]]:
        with self._lock:
            if source not in self._observed_ranges or self._observed_ranges[source] is None:
                return True, None
            raw = list(self._observed_ranges[source] or [])
        if not raw:
            return False, []
        merged = self.merge_spans(raw, gap=max(1, tolerance))
        for rs, re_ln in merged:
            if start >= rs - tolerance and end <= re_ln + tolerance:
                return True, None
        return False, merged

    def extract_excerpt(
        self,
        anchor: CodeAnchor,
        *,
        radius: int = 8,
        max_lines: int = 60,
        expand_enclosing: bool = True,
    ) -> Optional[str]:
        source = self.match(anchor.file)
        if source is None:
            return None
        lines = self.read_lines(source)
        if not lines:
            return None
        total = len(lines)
        ls = max(1, min(total, anchor.line_start or 1))
        le = max(ls, min(total, anchor.line_end or ls))

        win_s, win_e = max(1, ls - radius), min(total, le + radius)
        if expand_enclosing and self.graph_store is not None and self.project_root:
            try:
                rel = source.relative_to(Path(self.project_root).resolve()).as_posix()
            except ValueError:
                rel = source.as_posix()
            if enc := self.graph_store.find_enclosing_node(rel, ls):
                es, ee = max(1, enc[0]), min(total, enc[1])
                if (ee - es + 1) <= max_lines:
                    win_s, win_e = min(win_s, es), max(win_e, ee)

        if (win_e - win_s + 1) > max_lines:
            win_e = min(total, win_s + max_lines - 1)
        return "\n".join(f"{ln}: {lines[ln - 1]}" for ln in range(win_s, win_e + 1))

    @classmethod
    def parse_excerpt_line_spans(cls, excerpt: str) -> List[Tuple[int, int]]:
        nums = [int(m.group(1)) for ln in (excerpt or "").splitlines() if (m := re.match(r"^\s*(\d+):\s", ln))]
        return cls.merge_spans([(n, n) for n in nums]) if nums else []

    def compute_unobserved_spans(self, visible_spans_by_file: Dict[str, Sequence[Tuple[int, int]]]) -> List[str]:
        summaries: List[str] = []
        for raw_file, raw_spans in visible_spans_by_file.items():
            vis = self.merge_spans(raw_spans)
            if not vis:
                continue
            source = self.match(raw_file)
            lines = self.read_lines(source) if (source is not None and self.on_disk) else None
            total = len(lines) if lines else 0
            vis_str = ", ".join(f"L{s}-{e}" if e > s else f"L{s}" for s, e in vis)
            if total <= 0:
                summaries.append(f"{raw_file}: judge-visible {vis_str} (total lines unknown)")
                continue
            unobs: List[Tuple[int, int]] = []
            cursor = 1
            for s, e in vis:
                if s > cursor:
                    unobs.append((cursor, min(total, s - 1)))
                cursor = max(cursor, e + 1)
            if cursor <= total:
                unobs.append((cursor, total))
            unobs_str = ", ".join(f"L{s}-{e}" if e > s else f"L{s}" for s, e in unobs) if unobs else "(none)"
            summaries.append(f"{raw_file}: judge-visible {vis_str} / total {total}; unobserved: {unobs_str}")
        return summaries
