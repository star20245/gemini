"""Single-pass thread-safe repository file index with mtime-validated text, line, and SHA256 caches."""
from __future__ import annotations

import hashlib
import os
import threading
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from ..utils import DEFAULT_IGNORE_DIRS, is_path_within, norm_rel_path, safe_resolve_within


@dataclass(frozen=True)
class IndexedFile:
    rel_path: str
    abs_path: str
    name_lower: str
    ext: str


class RepoIndex:
    """Single source of truth for repository files, contents, line counts, and SHA256[:12] digests."""

    def __init__(self, root_dir: str, *, extra_ignore_dirs: Iterable[str] = ()) -> None:
        self.root = os.path.abspath(root_dir)
        self._ignore_dirs = set(DEFAULT_IGNORE_DIRS) | {d for d in extra_ignore_dirs if d}
        self._lock = threading.RLock()
        self._files: Optional[List[IndexedFile]] = None
        self._by_rel: Dict[str, IndexedFile] = {}
        self._text_cache: Dict[str, Tuple[int, int, str]] = {}
        self._lines_cache: Dict[str, Tuple[int, int, List[str]]] = {}
        self._hash_cache: Dict[str, Tuple[int, int, str]] = {}

    def _ensure_walked(self) -> List[IndexedFile]:
        with self._lock:
            if self._files is not None:
                return self._files
            entries: List[IndexedFile] = []
            by_rel: Dict[str, IndexedFile] = {}
            if os.path.isdir(self.root):
                for cur, dirs, files in os.walk(self.root):
                    dirs[:] = sorted(
                        d for d in dirs
                        if d not in self._ignore_dirs
                        and not d.startswith(".")
                        and not d.startswith("output_cases")
                    )
                    for fname in sorted(files):
                        abs_p = os.path.join(cur, fname)
                        rel = os.path.relpath(abs_p, self.root).replace("\\", "/")
                        low = fname.lower()
                        ext = os.path.splitext(low)[1]
                        item = IndexedFile(rel_path=rel, abs_path=abs_p, name_lower=low, ext=ext)
                        entries.append(item)
                        by_rel[rel] = item
            self._files = entries
            self._by_rel = by_rel
            return entries

    def all_files(self, *, subdir: Optional[str] = None, exts: Sequence[str] = ()) -> List[IndexedFile]:
        files = self._ensure_walked()
        prefix = (subdir or "").replace("\\", "/").strip("/")
        pfx_slash = f"{prefix}/" if prefix else ""
        ext_set = {e.lower() for e in exts} if exts else None
        out: List[IndexedFile] = []
        for f in files:
            if pfx_slash and not (f.rel_path == prefix or f.rel_path.startswith(pfx_slash)):
                continue
            if ext_set is not None and f.ext not in ext_set:
                continue
            out.append(f)
        return out

    def resolve_abs(self, path_or_rel: str) -> Optional[str]:
        if not path_or_rel:
            return None
        if os.path.isabs(path_or_rel):
            cand = os.path.normpath(path_or_rel)
            return cand if (is_path_within(self.root, cand) and os.path.isfile(cand)) else None
        norm = norm_rel_path(path_or_rel)
        if not norm:
            return None
        self._ensure_walked()
        item = self._by_rel.get(norm)
        if item and os.path.isfile(item.abs_path):
            return item.abs_path
        cand = os.path.normpath(os.path.join(self.root, norm.replace("/", os.sep)))
        return cand if (is_path_within(self.root, cand) and os.path.isfile(cand)) else None

    def read_text(self, path_or_rel: str) -> Optional[str]:
        abs_p = self.resolve_abs(path_or_rel)
        if not abs_p:
            return None
        try:
            st = os.stat(abs_p)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return None
        with self._lock:
            cached = self._text_cache.get(abs_p)
            if cached and cached[0] == sig[0] and cached[1] == sig[1]:
                return cached[2]
        try:
            with open(abs_p, "r", encoding="utf-8", errors="ignore") as f:
                txt = f.read()
        except OSError:
            return None
        with self._lock:
            self._text_cache[abs_p] = (sig[0], sig[1], txt)
        return txt

    def read_lines(self, path_or_rel: str) -> Optional[List[str]]:
        abs_p = self.resolve_abs(path_or_rel)
        if not abs_p:
            return None
        try:
            st = os.stat(abs_p)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return None
        with self._lock:
            cached = self._lines_cache.get(abs_p)
            if cached and cached[0] == sig[0] and cached[1] == sig[1]:
                return cached[2]
        txt = self.read_text(abs_p)
        if txt is None:
            return None
        lines = txt.splitlines()
        with self._lock:
            self._lines_cache[abs_p] = (sig[0], sig[1], lines)
        return lines

    def line_count(self, path_or_rel: str) -> Optional[int]:
        lines = self.read_lines(path_or_rel)
        return len(lines) if lines is not None else None

    def _sha12_abs(self, abs_p: str) -> str:
        try:
            st = os.stat(abs_p)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return ""
        with self._lock:
            cached = self._hash_cache.get(abs_p)
            if cached and cached[0] == sig[0] and cached[1] == sig[1]:
                return cached[2]
        try:
            h = hashlib.sha256()
            with open(abs_p, "rb") as f:
                while chunk := f.read(65536):
                    h.update(chunk)
            digest = h.hexdigest()[:12]
        except OSError:
            return ""
        with self._lock:
            self._hash_cache[abs_p] = (sig[0], sig[1], digest)
        return digest

    def sha12(self, path_or_rel: str) -> str:
        abs_p = self.resolve_abs(path_or_rel)
        return self._sha12_abs(abs_p) if abs_p else ""

    def compute_hashes(self, paths: Iterable[str], *, extra_roots: Sequence[str] = ()) -> Dict[str, str]:
        """Compute `{rel_to_root: sha256[:12]}` for content-addressed resume checks."""
        bases = tuple(dict.fromkeys([self.root, *extra_roots]))
        hashes: Dict[str, str] = {}
        seen_abs: set = set()
        for raw in paths:
            if not raw:
                continue
            hit = safe_resolve_within(bases, raw, require_file=True)
            if not hit or hit[2] in seen_abs:
                continue
            seen_abs.add(hit[2])
            if digest := self._sha12_abs(hit[2]):
                rel = (
                    os.path.relpath(hit[2], self.root).replace("\\", "/")
                    if is_path_within(self.root, hit[2])
                    else hit[1]
                )
                hashes[rel] = digest
        return hashes

    def is_fresh(self, evidence_hashes: Dict[str, str], *, extra_roots: Sequence[str] = ()) -> bool:
        if not evidence_hashes:
            return False
        bases = tuple(dict.fromkeys([self.root, *extra_roots]))
        for rel_p, expected in evidence_hashes.items():
            if not rel_p or not expected:
                return False
            hit = safe_resolve_within(bases, rel_p, require_file=True)
            if not hit or self._sha12_abs(hit[2]) != expected:
                return False
        return True
