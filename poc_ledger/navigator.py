from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

_SKIP_DIRS = frozenset(
    {
        ".git",
        ".svn",
        ".hg",
        ".idea",
        ".vscode",
        ".codegraph",
        "node_modules",
        "target",
        "build",
        "dist",
        "out",
        "__pycache__",
        ".venv",
        "venv",
        ".pytest_cache",
    }
)
_TEXT_EXTS = frozenset(
    {
        ".java",
        ".kt",
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".vue",
        ".go",
        ".rs",
        ".cs",
        ".cpp",
        ".c",
        ".h",
        ".rb",
        ".php",
        ".xml",
        ".sql",
        ".yml",
        ".yaml",
        ".json",
    }
)


def merge_ranges(ranges: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    if not ranges:
        return []
    ordered = sorted((min(a, b), max(a, b)) for a, b in ranges)
    merged = [ordered[0]]
    for s, e in ordered[1:]:
        ps, pe = merged[-1]
        if s <= pe + 1:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def is_range_covered(
    observed: List[Tuple[int, int]], start_line: int, end_line: int
) -> bool:
    for os_ln, oe_ln in merge_ranges(observed):
        if os_ln <= start_line and end_line <= oe_ln:
            return True
    return False


class CodeNavigator:
    """Language-agnostic, bounded read-only code navigation primitives for S2."""

    def __init__(
        self,
        repo_root: Path,
        *,
        client_root: Optional[Path] = None,
        max_read_chars: int = 12_000,
        max_lines_per_call: int = 120,
        _shared_file_list: Optional[List[Tuple[str, Path]]] = None,
        _shared_line_cache: Optional[Dict[str, List[str]]] = None,
    ) -> None:
        self.repo_root = repo_root.resolve()
        self.client_root = client_root.resolve() if client_root else None
        self.max_read_chars = max_read_chars
        self.max_lines_per_call = max_lines_per_call
        self.chars_read = 0
        self.observed_ranges: Dict[str, List[Tuple[int, int]]] = {}
        self._file_list: Optional[List[Tuple[str, Path]]] = _shared_file_list
        self._line_cache: Dict[str, List[str]] = (
            _shared_line_cache if _shared_line_cache is not None else {}
        )

    def fork_for_action(
        self,
        *,
        max_read_chars: Optional[int] = None,
        max_lines_per_call: Optional[int] = None,
    ) -> "CodeNavigator":
        """Create a per-action navigator with isolated budget & observed_ranges."""
        return CodeNavigator(
            self.repo_root,
            client_root=self.client_root,
            max_read_chars=max_read_chars or self.max_read_chars,
            max_lines_per_call=max_lines_per_call or self.max_lines_per_call,
            _shared_file_list=self._get_indexed_files(),
            _shared_line_cache=self._line_cache,
        )

    @property
    def remaining_chars(self) -> int:
        return max(0, self.max_read_chars - self.chars_read)

    def _normalize_rel(self, file_path: str) -> str:
        return file_path.replace("\\", "/").lstrip("./")

    def _resolve_path(self, file_path: str) -> Optional[Path]:
        rel = self._normalize_rel(file_path)
        for root in (self.repo_root, self.client_root):
            if root is None:
                continue
            cand = (root / rel).resolve()
            try:
                cand.relative_to(root)
            except ValueError:
                continue
            if cand.is_file():
                return cand
        return None

    def get_file_lines(self, file_path: str) -> Optional[List[str]]:
        rel = self._normalize_rel(file_path)
        if rel in self._line_cache:
            return self._line_cache[rel]
        resolved = self._resolve_path(rel)
        if resolved is None:
            return None
        lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
        self._line_cache[rel] = lines
        return lines

    def _get_indexed_files(self) -> List[Tuple[str, Path]]:
        if self._file_list is not None:
            return self._file_list
        files: List[Tuple[str, Path]] = []
        seen_real = set()
        roots = [self.repo_root]
        if self.client_root and self.client_root != self.repo_root:
            roots.append(self.client_root)
        for root in roots:
            if not root.exists():
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
                for fn in sorted(filenames):
                    p = Path(dirpath) / fn
                    if p.suffix.lower() not in _TEXT_EXTS:
                        continue
                    rp = p.resolve()
                    if rp in seen_real:
                        continue
                    seen_real.add(rp)
                    rel = rp.relative_to(root).as_posix()
                    files.append((rel, rp))
        self._file_list = files
        return files

    def read_code_lines(
        self,
        file_path: str,
        start_line: int = 1,
        end_line: Optional[int] = None,
    ) -> str:
        """Read numbered lines from file_path, recording exact observed ranges."""
        rel = self._normalize_rel(file_path)
        lines = self.get_file_lines(rel)
        if lines is None:
            return f"[ERROR] 文件不存在: {rel}"
        if not lines:
            return f"[INFO] 文件为空: {rel}"
        if self.remaining_chars < 80:
            return (
                f"[BUDGET_EXHAUSTED] 当前动作已达字符预算上限 ({self.max_read_chars})，"
                "请基于已读取证据立即总结并输出 JSON。"
            )

        s = max(1, int(start_line))
        req_end = int(end_line) if end_line and int(end_line) >= s else s + self.max_lines_per_call - 1
        e = min(len(lines), s + self.max_lines_per_call - 1, req_end)

        rendered: List[str] = []
        used = 0
        kept_end = s
        budget = self.remaining_chars

        for ln in range(s, e + 1):
            row = f"{ln:4d} | {lines[ln - 1]}"
            if rendered and used + len(row) + 1 > budget:
                rendered.append("// ... (触及当前动作预算上限，按行截断)")
                break
            rendered.append(row)
            used += len(row) + 1
            kept_end = ln

        if kept_end >= s and rendered:
            self.observed_ranges.setdefault(rel, []).append((s, kept_end))
            self.observed_ranges[rel] = merge_ranges(self.observed_ranges[rel])
            self.chars_read += used

        header = f"// {rel}:{s}-{kept_end} (共 {len(lines)} 行)"
        return header + "\n" + "\n".join(rendered)

    def find_symbol(
        self,
        symbol: str,
        file_hint: Optional[str] = None,
        limit: int = 8,
    ) -> str:
        """Find class/interface/function/method declarations across the workspace."""
        sym = symbol.strip()
        if not sym:
            return "[ERROR] symbol 不能为空"
        short_sym = sym.split(".")[-1]
        esc = re.escape(short_sym)

        decl_re = re.compile(
            rf"\b(?:class|interface|enum|record|struct|trait|def|function|func)\s+{esc}\b"
            rf"|(?:^|\s){esc}\s*\("
        )
        hint_norm = (file_hint or "").replace("\\", "/").lower()

        scored_hits: List[Tuple[int, str, int, str]] = []
        for rel, _ in self._get_indexed_files():
            lines = self.get_file_lines(rel)
            if not lines:
                continue
            rel_lower = rel.lower()
            stem_lower = Path(rel).stem.lower()
            is_exact_stem = stem_lower == short_sym.lower()
            is_hint_match = bool(hint_norm and hint_norm in rel_lower)

            for idx, raw in enumerate(lines, start=1):
                if short_sym not in raw:
                    continue
                stripped = raw.strip()
                if stripped.startswith(("//", "/*", "*", "#", "import ", "from ", "package ")):
                    continue
                if decl_re.search(stripped):
                    # Prioritize exact filename match (e.g. RegenerateSlice.java), then class decl, then hint.
                    is_type_decl = bool(
                        re.search(
                            rf"\b(?:class|interface|enum|record|struct|trait)\s+{esc}\b",
                            stripped,
                        )
                    )
                    score = (
                        (0 if is_exact_stem else 2)
                        + (0 if is_hint_match else 1)
                        + (0 if is_type_decl else 1)
                    )
                    scored_hits.append((score, rel, idx, stripped[:140]))
                    break  # max 1 primary declaration per file

        if not scored_hits:
            return f"[NOT_FOUND] 未找到符号定义: {sym}"

        scored_hits.sort(key=lambda x: (x[0], x[1], x[2]))
        out = [f"符号 `{sym}` 候选定义（前 {min(limit, len(scored_hits))} 条，请用 read_code_lines 精读）："]
        for _, rel, ln, sig in scored_hits[:limit]:
            out.append(f"- {rel}:{ln} | {sig}")
        return "\n".join(out)

    def search_code(
        self,
        query: str,
        path_prefix: Optional[str] = None,
        max_per_file: int = 3,
        limit: int = 15,
    ) -> str:
        """Bounded literal substring search across workspace files."""
        q = query.strip()
        if not q:
            return "[ERROR] query 不能为空"
        prefix_norm = (path_prefix or "").replace("\\", "/").lower()
        hits: List[str] = []

        for rel, _ in self._get_indexed_files():
            if prefix_norm and prefix_norm not in rel.lower():
                continue
            lines = self.get_file_lines(rel)
            if not lines:
                continue
            file_hits = 0
            for idx, raw in enumerate(lines, start=1):
                if q in raw:
                    hits.append(f"- {rel}:{idx} | {raw.strip()[:140]}")
                    file_hits += 1
                    if len(hits) >= limit or file_hits >= max_per_file:
                        break
            if len(hits) >= limit:
                break

        if not hits:
            return f"[NOT_FOUND] 未检索到 `{q}`"
        return f"关键词 `{q}` 命中（{len(hits)} 条）：\n" + "\n".join(hits)
