"""Workspace substrate: language SSOT, sandboxed I/O, RepoIndex, and unified code2req.yml config."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Literal, Optional, Sequence, Tuple

import yaml
from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Language & Extension Single Source of Truth
# ---------------------------------------------------------------------------

CLIENT_EXTS: Tuple[str, ...] = (
    ".vue", ".tsx", ".jsx", ".ts", ".js", ".mjs", ".cjs", ".svelte", ".astro", ".html",
)
BACKEND_EXTS: Tuple[str, ...] = (
    ".java", ".kt", ".kts", ".scala", ".groovy",
    ".py", ".go", ".rs", ".cs", ".rb", ".php", ".c", ".cc", ".cpp", ".h", ".hpp", ".swift",
)
CONFIG_EXTS: Tuple[str, ...] = (
    ".xml", ".sql", ".yml", ".yaml", ".json", ".properties", ".toml", ".env", ".graphql", ".proto",
)
ALL_TEXT_EXTS: Tuple[str, ...] = tuple(dict.fromkeys((*CLIENT_EXTS, *BACKEND_EXTS, *CONFIG_EXTS, ".md")))

_EXT_NAMES_SORTED = sorted(
    {ext.lstrip(".") for ext in ALL_TEXT_EXTS},
    key=lambda x: (-len(x), x),
)
CODE_FILE_PATTERN: str = (
    rf"([\w./\\-]+\.(?:{'|'.join(re.escape(e) for e in _EXT_NAMES_SORTED)}))(?![\w.])"
)

_FENCE_LANG_MAP: Dict[str, str] = {
    ".vue": "vue",
    ".svelte": "svelte",
    ".astro": "astro",
    ".html": "html",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "jsx",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".java": "java",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".scala": "scala",
    ".py": "python",
    ".go": "go",
    ".rs": "rust",
    ".cs": "csharp",
    ".rb": "ruby",
    ".php": "php",
    ".sql": "sql",
    ".xml": "xml",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".json": "json",
    ".toml": "toml",
    ".properties": "properties",
    ".proto": "protobuf",
}

_LANG_FAMILY_MAP: Dict[str, str] = {
    "java": "jvm",
    "kotlin": "jvm",
    "scala": "jvm",
    "groovy": "jvm",
    "typescript": "js",
    "javascript": "js",
    "tsx": "js",
    "jsx": "js",
    "vue": "js",
    "svelte": "js",
    "astro": "js",
    "python": "python",
    "go": "go",
    "rust": "rust",
    "csharp": "dotnet",
    "c#": "dotnet",
    "php": "php",
    "ruby": "ruby",
    "c": "c_cpp",
    "cpp": "c_cpp",
    "c++": "c_cpp",
}

DEFAULT_IGNORE_DIRS = frozenset({
    ".git", ".hg", ".svn", ".codegraph", ".casebuilder", ".code2req",
    ".idea", ".vscode", ".venv", "venv", "__pycache__", ".pytest_cache",
    "node_modules", "dist", "build", "target", "out", "coverage",
    ".next", ".nuxt", ".turbo", "vendor",
})


def fence_language_for_path(path: str) -> str:
    ext = os.path.splitext((path or "").strip().lower())[1]
    return _FENCE_LANG_MAP.get(ext, "")


def language_family(lang: str) -> str:
    norm = (lang or "").strip().lower()
    return _LANG_FAMILY_MAP.get(norm, norm)


# ---------------------------------------------------------------------------
# Path Sandbox, Atomic Writes & Line Rendering
# ---------------------------------------------------------------------------

def is_path_within(root: str | Path, target: str | Path) -> bool:
    """Return True iff target resolves inside root (immune to sibling-prefix bypass)."""
    try:
        root_abs = os.path.realpath(os.path.abspath(str(root)))
        target_abs = os.path.realpath(os.path.abspath(str(target)))
        return os.path.commonpath([root_abs, target_abs]) == root_abs
    except ValueError:
        return False


def safe_resolve_within(
    roots: Sequence[str | Path],
    raw_path: str,
    *,
    require_file: bool = True,
) -> Optional[Tuple[str, str, str]]:
    """Resolve raw_path safely within one of `roots`, returning (root_abs, rel_posix, abs_path)."""
    cleaned = (raw_path or "").strip().replace("\\", "/")
    if not cleaned or "\x00" in cleaned:
        return None

    norm_roots: List[str] = []
    seen_roots: set[str] = set()
    for r in roots:
        if not r:
            continue
        rabs = os.path.realpath(os.path.abspath(str(r)))
        if rabs not in seen_roots and os.path.isdir(rabs):
            seen_roots.add(rabs)
            norm_roots.append(rabs)

    if not norm_roots:
        return None

    if os.path.isabs(cleaned):
        cand_abs = os.path.realpath(os.path.abspath(cleaned))
        for rabs in norm_roots:
            if is_path_within(rabs, cand_abs) and (not require_file or os.path.isfile(cand_abs)):
                rel = os.path.relpath(cand_abs, rabs).replace("\\", "/")
                return rabs, rel, cand_abs
        return None

    rel_clean = cleaned.lstrip("./")
    if ".." in rel_clean.split("/"):
        return None

    for rabs in norm_roots:
        cand_abs = os.path.realpath(os.path.normpath(os.path.join(rabs, rel_clean)))
        if is_path_within(rabs, cand_abs) and (not require_file or os.path.isfile(cand_abs)):
            rel = os.path.relpath(cand_abs, rabs).replace("\\", "/")
            return rabs, rel, cand_abs
    return None


def atomic_write_text(path: str | Path, content: str, *, encoding: str = "utf-8") -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".part", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(path: str | Path, data: Any, *, indent: int = 2) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=indent) + "\n"
    atomic_write_text(path, text)


def render_numbered_lines(
    lines: Sequence[str],
    *,
    start_line: int = 1,
    end_line: Optional[int] = None,
    display_start_line: Optional[int] = None,
    char_budget: Optional[int] = None,
    truncation_hint: str = "... (源码已截断，可按行补读)",
) -> Tuple[str, int, bool]:
    """Render 1-based numbered source lines within an optional char budget."""
    total = len(lines)
    if total == 0:
        return "", 0, False

    s = max(1, int(start_line))
    e = min(total, int(end_line)) if end_line is not None else total
    if s > e:
        return "", s - 1, False

    base_disp = int(display_start_line) if display_start_line is not None else s
    out: List[str] = []
    used = 0
    actual_end = base_disp - 1
    truncated = False

    for offset, idx in enumerate(range(s - 1, e)):
        disp_ln = base_disp + offset
        row = f"{disp_ln}: {lines[idx].rstrip()}"
        add_len = len(row) + (1 if out else 0)
        if char_budget is not None and char_budget > 0 and out and used + add_len > char_budget:
            truncated = True
            break
        out.append(row)
        used += add_len
        actual_end = disp_ln

    if truncated and truncation_hint:
        out.append(truncation_hint)
    return "\n".join(out), actual_end, truncated


# ---------------------------------------------------------------------------
# Thread-Safe Single-Walk RepoIndex
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class IndexedFile:
    rel_path: str
    abs_path: str
    ext: str
    name_lower: str


class RepoIndex:
    """Thread-safe single-walk repository file index with mtime-validated text & hash caches."""

    def __init__(self, root_dir: str | Path, *, extra_ignore_dirs: Iterable[str] = ()) -> None:
        self.root = os.path.realpath(os.path.abspath(str(root_dir)))
        self._ignore_dirs = set(DEFAULT_IGNORE_DIRS) | {d.strip() for d in extra_ignore_dirs if d and d.strip()}
        self._lock = threading.RLock()
        self._files: Optional[List[IndexedFile]] = None
        self._by_rel: Dict[str, IndexedFile] = {}
        self._text_cache: Dict[str, Tuple[int, int, str]] = {}
        self._hash_cache: Dict[str, Tuple[int, int, str]] = {}

    def _ensure_indexed(self) -> List[IndexedFile]:
        with self._lock:
            if self._files is not None:
                return self._files
            collected: List[IndexedFile] = []
            by_rel: Dict[str, IndexedFile] = {}
            if os.path.isdir(self.root):
                for cur_root, dirs, files in os.walk(self.root):
                    dirs[:] = sorted(
                        d for d in dirs
                        if d not in self._ignore_dirs
                        and not d.startswith("output_cases")
                    )
                    for fname in sorted(files):
                        abs_p = os.path.join(cur_root, fname)
                        rel = os.path.relpath(abs_p, self.root).replace("\\", "/")
                        ext = os.path.splitext(fname)[1].lower()
                        item = IndexedFile(rel_path=rel, abs_path=abs_p, ext=ext, name_lower=fname.lower())
                        collected.append(item)
                        by_rel[rel] = item
            self._files = collected
            self._by_rel = by_rel
            return collected

    def invalidate(self) -> None:
        with self._lock:
            self._files = None
            self._by_rel.clear()
            self._text_cache.clear()
            self._hash_cache.clear()

    def all_files(
        self,
        *,
        subdir: Optional[str] = None,
        exts: Optional[Iterable[str]] = None,
    ) -> List[IndexedFile]:
        files = self._ensure_indexed()
        ext_set = {e.lower() for e in exts} if exts is not None else None
        pfx = (subdir or "").replace("\\", "/").strip("/")
        out: List[IndexedFile] = []
        for f in files:
            if pfx and not (f.rel_path == pfx or f.rel_path.startswith(pfx + "/")):
                continue
            if ext_set is not None and f.ext not in ext_set:
                continue
            out.append(f)
        return out

    def get(self, rel_path: str) -> Optional[IndexedFile]:
        self._ensure_indexed()
        norm = (rel_path or "").replace("\\", "/").lstrip("./")
        with self._lock:
            return self._by_rel.get(norm)

    def _resolve_abs(self, path_or_rel: str) -> Optional[str]:
        if not path_or_rel:
            return None
        if os.path.isabs(path_or_rel):
            return path_or_rel if is_path_within(self.root, path_or_rel) else None
        cand = os.path.normpath(os.path.join(self.root, path_or_rel))
        return cand if is_path_within(self.root, cand) else None

    def read_text(self, path_or_rel: str) -> Optional[str]:
        abs_p = self._resolve_abs(path_or_rel)
        if not abs_p or not os.path.isfile(abs_p):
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
            with open(abs_p, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            return None
        with self._lock:
            self._text_cache[abs_p] = (sig[0], sig[1], text)
        return text

    def read_lines(self, path_or_rel: str) -> Optional[List[str]]:
        text = self.read_text(path_or_rel)
        return text.splitlines() if text is not None else None

    def file_sha12(self, path_or_rel: str) -> str:
        abs_p = self._resolve_abs(path_or_rel)
        if not abs_p or not os.path.isfile(abs_p):
            return ""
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
            with open(abs_p, "rb") as fh:
                while chunk := fh.read(65536):
                    h.update(chunk)
            digest = h.hexdigest()[:12]
        except OSError:
            return ""
        with self._lock:
            self._hash_cache[abs_p] = (sig[0], sig[1], digest)
        return digest


# ---------------------------------------------------------------------------
# Unified Project Config & 4-Field Portable Rules (code2req.yml)
# ---------------------------------------------------------------------------

ENV_NO_USER_RULES = "CODE2REQ_NO_USER_RULES"
LEGACY_ENV_NO_USER_RULES = "CASEBUILDER_NO_USER_RULES"
DEFAULT_MAX_RULES_PER_ROLE = 10
DEFAULT_WRITER_MAX_CHARS = 1000
DEFAULT_JUDGE_MAX_CHARS = 800


class RuleCondition(BaseModel):
    model_config = ConfigDict(extra="ignore")

    ext: List[str] = Field(default_factory=list)
    regex: str = ""
    scope: str = "*"

    def is_empty_for_shared(self) -> bool:
        has_ext = any(str(e or "").strip() for e in self.ext)
        has_regex = bool((self.regex or "").strip())
        return not has_ext and not has_regex


class ProjectRule(BaseModel):
    """Flat 4-field portable rule: id / role / when / text."""
    model_config = ConfigDict(extra="ignore")

    id: str
    role: Literal["writer", "judge"]
    when: RuleCondition = Field(default_factory=RuleCondition)
    text: str = ""


class RoutingConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    strip_prefixes: List[str] = Field(default_factory=list)
    ignore_prefixes: List[str] = Field(default_factory=list)
    api_prefix_vars: List[str] = Field(default_factory=list)


class ProjectConfig(BaseModel):
    """Single unified declarative configuration loaded from code2req.yml."""
    model_config = ConfigDict(extra="ignore")

    client_dir: Optional[str] = None
    framework: Literal["auto", "generic", "vue"] = "auto"
    ignore_paths: List[str] = Field(default_factory=list)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    rules: List[ProjectRule] = Field(default_factory=list)


def should_include_user_rules(include_user_rules: Optional[bool] = None) -> bool:
    if include_user_rules is not None:
        return bool(include_user_rules)
    for env_key in (ENV_NO_USER_RULES, LEGACY_ENV_NO_USER_RULES):
        val = (os.environ.get(env_key) or "").strip().lower()
        if val in ("1", "true", "yes", "on"):
            return False
    return True


def _parse_rules_list(raw_items: Any, *, is_shared: bool, source_label: str) -> List[ProjectRule]:
    if not isinstance(raw_items, list):
        return []
    parsed: List[ProjectRule] = []
    for idx, item in enumerate(raw_items, 1):
        if not isinstance(item, dict):
            continue
        try:
            rule = ProjectRule.model_validate(item)
        except Exception as exc:
            logger.warning("[Config] 跳过非法规则 %s#%d: %s", source_label, idx, exc)
            continue
        rid = (rule.id or "").strip()
        if not rid:
            continue
        if is_shared and rule.when.is_empty_for_shared():
            logger.warning("[Config] 共享规则 %s (%s) 缺少 ext 或 regex，已跳过以防跨栈污染", rid, source_label)
            continue
        parsed.append(rule.model_copy(update={"id": rid, "text": (rule.text or "").strip()}))
    return parsed


def load_project_config(
    project_root: str | Path,
    *,
    config_path: Optional[str | Path] = None,
    include_user_rules: Optional[bool] = None,
    user_rules_dir: Optional[Path] = None,
) -> ProjectConfig:
    """Load unified code2req.yml and merge optional shared user rules with id override."""
    root = Path(project_root)
    cfg_file = Path(config_path) if config_path is not None else (root / "code2req.yml")

    raw_cfg: Dict[str, Any] = {}
    if cfg_file.is_file():
        try:
            loaded = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw_cfg = loaded
        except Exception as exc:
            logger.warning("[Config] 读取 %s 失败，使用默认配置: %s", cfg_file, exc)

    merged_rules: Dict[str, ProjectRule] = {}
    if should_include_user_rules(include_user_rules):
        u_dir = user_rules_dir if user_rules_dir is not None else (Path.home() / ".code2req" / "rules")
        if u_dir.is_dir():
            for yml_p in sorted(u_dir.glob("*.yml")):
                try:
                    raw = yaml.safe_load(yml_p.read_text(encoding="utf-8"))
                    items = raw.get("rules") if isinstance(raw, dict) else raw
                    for r in _parse_rules_list(items, is_shared=True, source_label=str(yml_p)):
                        merged_rules[r.id] = r
                except Exception as exc:
                    logger.warning("[Config] 忽略无法解析的共享规则 %s: %s", yml_p, exc)

    for r in _parse_rules_list(raw_cfg.get("rules"), is_shared=False, source_label=str(cfg_file)):
        merged_rules[r.id] = r

    base_data = {k: v for k, v in raw_cfg.items() if k != "rules"}
    cfg = ProjectConfig.model_validate(base_data)
    cfg.rules = [r for r in merged_rules.values() if r.text]
    return cfg


def _norm_rule_path(p: str) -> str:
    return (p or "").replace("\\", "/").strip().lower()


def _scope_matches(scope: str, route_path: str, component_path: str, files: Sequence[str]) -> bool:
    sc = _norm_rule_path(scope)
    if not sc or sc == "*":
        return True
    candidates = [
        c for c in (_norm_rule_path(route_path), _norm_rule_path(component_path), *(_norm_rule_path(f) for f in files))
        if c
    ]
    if not candidates:
        return False
    if sc.startswith("/"):
        sc_clean = sc.rstrip("/")
        sc_no_lead = sc_clean.lstrip("/")
        return any(
            c == sc_clean or c.startswith(sc_clean + "/") or c == sc_no_lead or c.startswith(sc_no_lead + "/")
            for c in candidates
        )
    seg_pat = re.compile(rf"(?:^|/){re.escape(sc.strip('/'))}(?:/|$)")
    return any(bool(seg_pat.search(c)) for c in candidates)


def match_rules(
    rules: Sequence[ProjectRule],
    *,
    role: Literal["writer", "judge"],
    files: Sequence[str] = (),
    source_corpus: str = "",
    route_path: str = "",
    component_path: str = "",
    max_rules: int = DEFAULT_MAX_RULES_PER_ROLE,
    max_chars: Optional[int] = None,
) -> List[ProjectRule]:
    """Filter rules for a role using strict AND semantics and deterministic char budgets."""
    budget = max_chars if max_chars is not None else (
        DEFAULT_WRITER_MAX_CHARS if role == "writer" else DEFAULT_JUDGE_MAX_CHARS
    )
    all_files = [f for f in ([component_path] if component_path else []) + list(files) if f]
    norm_files = [_norm_rule_path(f) for f in all_files]

    matched: List[ProjectRule] = []
    for rule in sorted((r for r in rules if r.role == role and r.text), key=lambda r: r.id):
        when = rule.when
        if when.ext:
            exts = [("." + e.strip().lstrip(".")).lower() for e in when.ext if e and e.strip()]
            if exts and not any(nf.endswith(ext) for nf in norm_files for ext in exts):
                continue
        if when.regex:
            try:
                if not re.search(when.regex, source_corpus or ""):
                    continue
            except re.error:
                logger.warning("[Config] 规则 %s 正则无效: %r", rule.id, when.regex)
                continue
        if not _scope_matches(when.scope, route_path, component_path, all_files):
            continue
        matched.append(rule)

    selected: List[ProjectRule] = []
    used = 0
    for rule in matched[:max_rules]:
        cost = len(rule.id) + len(rule.text) + 6
        if selected and used + cost > budget:
            break
        selected.append(rule)
        used += cost
    return selected


def format_rules_prompt(rules: Sequence[ProjectRule], *, role: Literal["writer", "judge"]) -> str:
    if not rules:
        return ""
    header = "【项目语义与业务规范（Writer 规则）】" if role == "writer" else "【项目裁判补充标尺（Judge 规则）】"
    return "\n".join([header, *(f"- [{r.id}] {r.text}" for r in rules)])
