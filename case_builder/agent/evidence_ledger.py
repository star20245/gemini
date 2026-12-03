"""Thread-safe runtime evidence ledger for observed files, merged line ranges, and tool corpus."""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Set, Tuple

from ..utils import render_numbered_lines, safe_resolve_within


@dataclass(frozen=True)
class AdmittedSpan:
    rel_path: str
    start_line: int
    end_line: int
    origin: Literal["initial", "tool"]


class EvidenceLedger:
    """Single source of truth for per-feature observed files, merged line spans, and tool corpus budgets."""

    def __init__(
        self, project_root: str, client_root: Optional[str] = None,
        *, repo_index: Optional[Any] = None,
    ):
        self.project_root = os.path.abspath(project_root)
        self.client_root = os.path.abspath(client_root) if client_root else self.project_root
        self.repo_index = repo_index
        self._lock = threading.RLock()
        self._observed_files: Set[str] = set()
        self._observed_ranges: Dict[str, Optional[List[Tuple[int, int]]]] = {}
        self._tool_ranges: Dict[str, Optional[List[Tuple[int, int]]]] = {}
        self._tool_queried_files: Set[str] = set()
        self._corpus_parts: List[str] = []

    @staticmethod
    def _merge_line_ranges(ranges: List[Tuple[int, int]], new_range: Tuple[int, int]) -> List[Tuple[int, int]]:
        merged: List[Tuple[int, int]] = []
        for s, e in sorted([*ranges, new_range]):
            if not merged or s > merged[-1][1] + 1:
                merged.append((s, e))
            else:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        return merged

    def safe_resolve(self, file_path: str) -> Optional[str]:
        hit = safe_resolve_within((self.project_root, self.client_root), file_path, require_file=True)
        return hit[2] if hit else None

    def register_range(
        self, path: str, start_line: Optional[int] = None, end_line: Optional[int] = None,
        *, origin: Literal["initial", "tool"] = "initial",
    ) -> str:
        if not path:
            return ""
        norm = path.replace("\\", "/").lstrip("/")
        resolved_abs = self.safe_resolve(path)
        canon_rel = os.path.relpath(resolved_abs, self.project_root).replace("\\", "/") if resolved_abs else norm
        with self._lock:
            self._observed_files.update((norm, os.path.basename(norm)))
            if origin == "tool" and canon_rel and ("/" in canon_rel or "." in canon_rel):
                self._tool_queried_files.add(canon_rel)
            if start_line is None:
                self._observed_ranges[canon_rel] = None
                if origin == "tool":
                    self._tool_ranges[canon_rel] = None
            else:
                s = max(1, int(start_line))
                e = max(s, int(end_line) if end_line is not None else s)
                existing = self._observed_ranges.get(canon_rel)
                if canon_rel not in self._observed_ranges:
                    self._observed_ranges[canon_rel] = [(s, e)]
                elif existing is not None:
                    self._observed_ranges[canon_rel] = self._merge_line_ranges(existing, (s, e))
                if origin == "tool":
                    texisting = self._tool_ranges.get(canon_rel)
                    if canon_rel not in self._tool_ranges:
                        self._tool_ranges[canon_rel] = [(s, e)]
                    elif texisting is not None:
                        self._tool_ranges[canon_rel] = self._merge_line_ranges(texisting, (s, e))
        return canon_rel

    def is_tool_range_covered(self, path: str, start_line: int, end_line: int) -> bool:
        """判断指定文件行区间是否已被本轮工具调用完整读取过，避免重复消耗工具轮次。"""
        if not path:
            return False
        resolved_abs = self.safe_resolve(path)
        canon_rel = (
            os.path.relpath(resolved_abs, self.project_root).replace("\\", "/")
            if resolved_abs
            else path.replace("\\", "/").lstrip("/")
        )
        with self._lock:
            if canon_rel not in self._tool_ranges:
                return False
            spans = self._tool_ranges.get(canon_rel)
            if spans is None:
                return True
            return any(rs <= start_line and end_line <= re_ln for rs, re_ln in spans)

    def admit_lines(
        self, raw_path: str, lines: Sequence[str], *, start_line: int = 1, end_line: Optional[int] = None,
        char_budget: Optional[int] = None, origin: Literal["initial", "tool"] = "initial",
        truncation_hint: str = "... (源码已截断，可按文件补查)",
    ) -> Tuple[str, Optional[AdmittedSpan], bool]:
        rendered, actual_end, truncated = render_numbered_lines(
            lines, start_line=start_line, end_line=end_line, char_budget=char_budget, truncation_hint=truncation_hint,
        )
        if not rendered:
            return "", None, False
        s = max(1, int(start_line))
        canon_rel = self.register_range(raw_path, start_line=s, end_line=actual_end, origin=origin)
        with self._lock:
            self._corpus_parts.append(rendered)
        return rendered, AdmittedSpan(rel_path=canon_rel, start_line=s, end_line=actual_end, origin=origin), truncated

    def admit_file(
        self, raw_path: str, *, start_line: int = 1, end_line: Optional[int] = None,
        char_budget: Optional[int] = None, origin: Literal["initial", "tool"] = "initial",
        truncation_hint: str = "... (源码已截断，可按文件补查)",
    ) -> Tuple[str, Optional[AdmittedSpan], bool]:
        abs_path = self.safe_resolve(raw_path)
        if not abs_path:
            return "", None, False
        lines = self.repo_index.read_lines(abs_path) if self.repo_index is not None else None
        if lines is None:
            try:
                lines = Path(abs_path).read_text(encoding="utf-8", errors="ignore").splitlines()
            except OSError:
                return "", None, False
        return self.admit_lines(raw_path, lines, start_line=start_line, end_line=end_line, char_budget=char_budget, origin=origin, truncation_hint=truncation_hint)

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
