"""Unified SourceLedger: single source of truth for observed files, line spans, disk excerpts, and unobserved spans."""
from __future__ import annotations

import os
import posixpath
import re
import threading
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Optional, Sequence, Set, Tuple

from ..entities import CodeAnchor
from ..utils import is_path_within, norm_rel_path, safe_resolve_within
from ..workspace.graph_store import GraphStore
from ..workspace.repo_index import RepoIndex

if TYPE_CHECKING:
    from ..context.models import UnitScope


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

    @classmethod
    def from_unit_scope(
        cls,
        scope: UnitScope,
        *,
        project_root: Optional[str] = None,
        client_root: Optional[str] = None,
        repo_index: Optional[RepoIndex] = None,
        graph_store: Optional[GraphStore] = None,
    ) -> SourceLedger:
        """Build and populate an initial SourceLedger from a static UnitScope."""
        ledger = cls(
            project_root,
            client_root,
            repo_index=repo_index,
            graph_store=graph_store,
        )
        sb_files: Set[str] = set()
        for sb in scope.ui_rules.source_blocks:
            if not sb.rel_path:
                continue
            sb_files.add(norm_rel_path(sb.rel_path))
            ledger.register(
                sb.rel_path,
                start_line=sb.start_line,
                end_line=sb.end_line,
                origin="initial",
            )
        if scope.entry.component_path and norm_rel_path(scope.entry.component_path) not in sb_files:
            ledger.register(scope.entry.component_path, origin="initial")
        for inc_file, inc_ranges in sorted(scope.included_backend_ranges.items()):
            if inc_ranges is None:
                ledger.register(inc_file, origin="initial")
            else:
                for s_ln, e_ln in inc_ranges:
                    ledger.register(inc_file, start_line=s_ln, end_line=e_ln, origin="initial")
        ledger.record_corpus(scope.source_corpus)
        return ledger

    def safe_resolve(self, file_path: str) -> Optional[str]:
        raw = (file_path or "").strip()
        if not raw or not self.on_disk:
            return None
        bases = [str(r) for r in self.roots]
        hit = safe_resolve_within(bases, raw, require_file=True)
        if hit:
            return hit[2]
        if not os.path.isabs(raw):
            clean = norm_rel_path(raw)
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
        norm_rel = norm_rel_path(raw)
        abs_p = self.safe_resolve(raw) if self.on_disk else None
        key_path = Path(abs_p).resolve() if abs_p else Path(norm_rel)

        if abs_p and self.project_root and is_path_within(self.project_root, abs_p):
            norm_rel = os.path.relpath(abs_p, self.project_root).replace("\\", "/")
        elif abs_p and self.client_root and is_path_within(self.client_root, abs_p):
            norm_rel = os.path.relpath(abs_p, self.client_root).replace("\\", "/")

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
        key_path = Path(abs_p).resolve() if abs_p else Path(norm_rel_path(path))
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
            p = Path(norm_rel_path(raw))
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

    @staticmethod
    def _is_trivial_bridge_line(line: str) -> bool:
        s = (line or "").strip()
        if not s:
            return True
        if s.startswith(("//", "#", "--", "/*", "*", "*/", "<!--", "-->", "@", "#[")):
            return True
        if re.fullmatch(r"</?(?:template|script|style)(?:\s[^>]*)?>", s, re.I):
            return True
        return False

    def is_range_observed(self, source: Path, start: int, end: int, tolerance: int = 2) -> Tuple[bool, Optional[List[Tuple[int, int]]]]:
        with self._lock:
            if source not in self._observed_ranges or self._observed_ranges[source] is None:
                return True, None
            raw = list(self._observed_ranges[source] or [])
        if not raw:
            return False, []
        merged = self.merge_spans(raw, gap=max(1, tolerance))
        lines: Optional[List[str]] = None
        if self.on_disk and len(merged) > 1:
            lines = self.read_lines(source)
            if lines:
                bridged: List[Tuple[int, int]] = [merged[0]]
                for s_ln, e_ln in merged[1:]:
                    prev_s, prev_e = bridged[-1]
                    gap_len = s_ln - prev_e - 1
                    if 1 <= gap_len <= 12 and s_ln - 1 <= len(lines) and all(
                        self._is_trivial_bridge_line(lines[ln - 1]) for ln in range(prev_e + 1, s_ln)
                    ):
                        bridged[-1] = (prev_s, max(prev_e, e_ln))
                    else:
                        bridged.append((s_ln, e_ln))
                merged = bridged
        for rs, re_ln in merged:
            if start >= rs - tolerance and end <= re_ln + tolerance:
                return True, None
        if self.on_disk and start >= 1:
            for rs, re_ln in merged:
                if start < rs <= end <= re_ln + tolerance and (rs - start) <= 12:
                    if lines is None:
                        lines = self.read_lines(source)
                    if lines and rs - 1 <= len(lines) and all(
                        self._is_trivial_bridge_line(lines[ln - 1]) for ln in range(start, rs)
                    ):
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
        if anchor.line_start is None:
            sym = (anchor.symbol or "").strip()
            if sym:
                base_sym = sym.split(".")[-1].split("#")[-1].strip()
                pat = re.compile(rf"(?<![\w$]){re.escape(base_sym)}(?![\w$])") if base_sym else None
                hit_ln = next((i for i, ln in enumerate(lines, 1) if pat and pat.search(ln)), None)
                if hit_ln is None:
                    return None
                ls = le = hit_ln
            else:
                ls = le = 1
        else:
            ls = max(1, min(total, anchor.line_start))
            le = max(ls, min(total, anchor.line_end or ls))

        win_s, win_e = max(1, ls - radius), min(total, le + radius)
        header_end: Optional[int] = None
        enclosing_start: Optional[int] = None
        if expand_enclosing and self.graph_store is not None and self.project_root:
            try:
                rel = source.relative_to(Path(self.project_root).resolve()).as_posix()
            except ValueError:
                rel = source.as_posix()
            if enc := self.graph_store.find_enclosing_node(rel, ls):
                es, ee = max(1, enc[0]), min(total, enc[1])
                # Look back up to 6 lines for immediately adjacent annotations (@ / #[)
                scan_ln = es - 1
                steps = 0
                while scan_ln >= 1 and steps < 6:
                    st = lines[scan_ln - 1].strip()
                    if st.startswith(("@", "#[")):
                        es = scan_ln
                        scan_ln -= 1
                        steps += 1
                    elif not st and scan_ln > 1 and lines[scan_ln - 2].strip().startswith(("@", "#[")):
                        scan_ln -= 1
                        steps += 1
                    else:
                        break
                if (ee - es + 1) <= max_lines:
                    win_s, win_e = min(win_s, es), max(win_e, ee)
                elif win_s > es:
                    enclosing_start = es
                    header_end = min(win_s - 1, es + 5, ee)

        if enclosing_start is not None and header_end is not None and header_end >= enclosing_start:
            hdr_count = header_end - enclosing_start + 1
            body_budget = max(1, max_lines - hdr_count)
            if (win_e - win_s + 1) > body_budget:
                win_e = min(total, win_s + body_budget - 1)
            hdr_lines = [f"{ln}: {lines[ln - 1]}" for ln in range(enclosing_start, header_end + 1)]
            body_lines = [f"{ln}: {lines[ln - 1]}" for ln in range(win_s, win_e + 1)]
            return "\n".join(hdr_lines + ["... (方法体中间省略)"] + body_lines)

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
