"""Pure Manifest v3 (`Feature -> Scope`) loader and zero-render 5-rule mechanical validator."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from pydantic import ConfigDict, Field, field_validator, model_validator

from .utils import LLMBaseModel, is_path_within, norm_rel_path
from .workspace.models import FileSpanSpec, ScopeSeedSpec
from .workspace.normalizer import PathNormalizer
from .workspace.repo_index import RepoIndex

DEFAULT_MANIFEST_REL_PATH = ".casebuilder/manifest.json"
DEFAULT_MANIFEST_DIR_REL_PATH = ".casebuilder/manifest"
MANIFEST_SCHEMA_VERSION = 3

_ALNUM_RE = re.compile(r"[^a-z0-9]")
_IDENT_RE = re.compile(r"^[A-Za-z_$][\w$]*$")
_VALID_ACTION_STATUSES = frozenset({"active", "commented"})
_VALID_ACTION_ORIGINS = frozenset({"local", "widget", "runtime"})


def _collect_json_files_under(dir_path: str, client_abs: str) -> List[str]:
    paths: List[str] = []
    for root, dirs, files in os.walk(dir_path):
        dirs.sort()
        for fname in sorted(files):
            if not fname.lower().endswith(".json"):
                continue
            fp = os.path.normpath(os.path.join(root, fname))
            if is_path_within(client_abs, fp) and os.path.isfile(fp):
                paths.append(fp)
    return paths


def resolve_manifest_v3_paths(client_root: str, manifest_path: Optional[str] = None) -> List[str]:
    """Resolve and sandbox-check v3 manifest file(s) (`.casebuilder/manifest.json` and/or `manifest/*.json`)."""
    client_abs = os.path.abspath(client_root)
    explicit = (manifest_path or "").strip()
    rel = explicit or DEFAULT_MANIFEST_REL_PATH
    cand = os.path.normpath(rel if os.path.isabs(rel) else os.path.join(client_abs, rel))

    paths: List[str] = []
    if is_path_within(client_abs, cand):
        if os.path.isfile(cand):
            paths.append(cand)
        elif os.path.isdir(cand):
            paths.extend(_collect_json_files_under(cand, client_abs))

    if not explicit or norm_rel_path(explicit) == DEFAULT_MANIFEST_REL_PATH:
        sdir = os.path.normpath(os.path.join(client_abs, DEFAULT_MANIFEST_DIR_REL_PATH))
        if is_path_within(client_abs, sdir) and os.path.isdir(sdir):
            for fp in _collect_json_files_under(sdir, client_abs):
                if fp not in paths:
                    paths.append(fp)
    return paths


def has_manifest_v3(client_root: str, manifest_path: Optional[str] = None) -> bool:
    """Return True when at least one v3 manifest file exists inside `client_root`."""
    return bool(resolve_manifest_v3_paths(client_root, manifest_path=manifest_path))


def resolve_v3_project_root(raw_root: str) -> str:
    """Resolve project root, descending one level if `raw_root` is a thin workspace wrapper."""
    raw_abs = os.path.abspath(raw_root or ".")
    markers = (".codegraph/codegraph.db", ".casebuilder.yml", "pom.xml", "build.gradle", "pyproject.toml", "package.json")
    if any(os.path.isfile(os.path.join(raw_abs, m)) for m in markers) or has_manifest_v3(raw_abs):
        return raw_abs
    if os.path.isdir(raw_abs):
        cands: List[Tuple[int, str, str]] = []
        for item in sorted(os.listdir(raw_abs)):
            sub = os.path.join(raw_abs, item)
            if not os.path.isdir(sub) or item.startswith("."):
                continue
            if has_manifest_v3(sub) or os.path.isfile(os.path.join(sub, ".codegraph", "codegraph.db")):
                cands.append((0, item, sub))
            elif any(os.path.isfile(os.path.join(sub, m)) for m in markers[1:]):
                cands.append((1, item, sub))
        if len(cands) == 1:
            return cands[0][2]
        if cands and sum(1 for c in cands if c[0] == 0) == 1:
            return next(c[2] for c in cands if c[0] == 0)
    return raw_abs


def resolve_v3_client_root(
    project_root: str,
    client_dir: Optional[str] = None,
    *,
    manifest_path: Optional[str] = None,
) -> str:
    """Resolve client root prioritizing explicit `client_dir` and `.casebuilder/manifest[.json]` location."""
    proj_abs = os.path.abspath(project_root)
    if client_dir:
        cand = client_dir if os.path.isabs(client_dir) else os.path.join(proj_abs, client_dir)
        if os.path.isdir(cand):
            if not has_manifest_v3(cand, manifest_path=manifest_path) and has_manifest_v3(proj_abs, manifest_path=manifest_path):
                return proj_abs
            return os.path.abspath(cand)
    if has_manifest_v3(proj_abs, manifest_path=manifest_path):
        return proj_abs
    if os.path.isdir(proj_abs):
        for item in sorted(os.listdir(proj_abs)):
            sub = os.path.join(proj_abs, item)
            if os.path.isdir(sub) and item.endswith(("-vue", "-web", "-frontend", "-ui", "-client")):
                if has_manifest_v3(sub, manifest_path=manifest_path):
                    return sub
        for cand_name in ("vue", "frontend", "client", "web", "ui", "src/client"):
            sub = os.path.join(proj_abs, cand_name)
            if os.path.isdir(sub) and has_manifest_v3(sub, manifest_path=manifest_path):
                return sub
    return proj_abs


def extract_handler_symbol(handler: str) -> str:
    """Extract base identifier from a handler expression (e.g. `this.handleSave(row)` -> `handleSave`)."""
    raw = (handler or "").strip()
    if not raw:
        return ""
    head = re.split(r"[\s(=]", raw, maxsplit=1)[0].strip().lstrip("#")
    sym = head.split(".")[-1].strip()
    return sym


class ScopeFileSpec(LLMBaseModel):
    """One private source file (or explicit 1-based inclusive line span) owned by a Scope."""

    model_config = ConfigDict(extra="forbid")

    path: str
    lines: Optional[Tuple[int, int]] = Field(default=None)

    @field_validator("lines", mode="before")
    @classmethod
    def _validate_lines_pair(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, (list, tuple)) and len(value) == 2:
            try:
                s_ln, e_ln = int(value[0]), int(value[1])
            except (TypeError, ValueError) as exc:
                raise ValueError("scope file lines 必须是两个正整数 [start, end]") from exc
            if s_ln < 1 or e_ln < s_ln:
                raise ValueError(f"scope file lines 非法区间: [{s_ln}, {e_ln}] (要求 1 <= start <= end)")
            return (s_ln, e_ln)
        raise ValueError("scope file lines 必须是长度为 2 的区间 [start, end]")

    @model_validator(mode="after")
    def _normalize_fields(self) -> "ScopeFileSpec":
        self.path = norm_rel_path(self.path)
        if not self.path:
            raise ValueError("scope file path 不能为空")
        return self

    def to_file_span(self) -> FileSpanSpec:
        if self.lines is not None:
            return FileSpanSpec(path=self.path, start_line=self.lines[0], end_line=self.lines[1])
        return FileSpanSpec(path=self.path)


class WidgetRefSpec(LLMBaseModel):
    """Shared reusable component pointer (strictly prohibited from appearing in `scope.files[]`)."""

    model_config = ConfigDict(extra="forbid")

    tag: str = Field(default="")
    file: str
    summary: str = Field(default="")

    @model_validator(mode="after")
    def _normalize_fields(self) -> "WidgetRefSpec":
        self.tag = (self.tag or "").strip()
        self.file = norm_rel_path(self.file)
        self.summary = (self.summary or "").strip()
        if not self.file:
            raise ValueError("manifest widget_ref file 不能为空")
        return self


class ActionSpec(LLMBaseModel):
    """One declarative UI action belonging to a Scope."""

    model_config = ConfigDict(extra="forbid")

    name: str
    position: str = Field(default="")
    handler: str = Field(default="")
    permission: str = Field(default="")
    trigger_condition: str = Field(default="")
    api_ref: str = Field(default="")
    file: str = Field(default="")
    line: int = Field(default=0, ge=0)
    status: str = Field(default="active")
    origin: str = Field(default="local")
    widget_tag: str = Field(default="")

    @model_validator(mode="after")
    def _normalize_fields(self) -> "ActionSpec":
        self.name = (self.name or "").strip()
        if not self.name:
            raise ValueError("manifest action name 不能为空")
        for attr in ("position", "handler", "permission", "trigger_condition", "api_ref", "widget_tag"):
            setattr(self, attr, (getattr(self, attr) or "").strip())
        self.file = norm_rel_path(self.file)
        self.status = (self.status or "active").strip().lower()
        if self.status not in _VALID_ACTION_STATUSES:
            raise ValueError(f"不支持的 action status={self.status!r} (仅支持 active | commented)")
        self.origin = (self.origin or "local").strip().lower()
        if self.origin not in _VALID_ACTION_ORIGINS:
            raise ValueError(f"不支持的 action origin={self.origin!r} (仅支持 local | widget | runtime)")
        return self


class EndpointSpec(LLMBaseModel):
    """One optional fallback backend endpoint declared on a Scope."""

    model_config = ConfigDict(extra="forbid")

    method: str = Field(default="POST")
    path: str
    callee: str = Field(default="")
    file: str = Field(default="")
    line: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _normalize_fields(self) -> "EndpointSpec":
        self.method = (self.method or "POST").strip().upper() or "POST"
        self.path = (self.path or "").strip()
        if not self.path:
            raise ValueError("manifest endpoint path 不能为空")
        self.callee = (self.callee or "").strip()
        self.file = norm_rel_path(self.file)
        return self


class ScopeSpec(LLMBaseModel):
    """One objective interaction closure (main view, dialog, drawer, tab, or backend sub-module)."""

    model_config = ConfigDict(extra="forbid")

    scope_id: str
    title: str = Field(default="")
    files: List[ScopeFileSpec] = Field(default_factory=list)
    symbols: List[str] = Field(default_factory=list)
    actions: List[ActionSpec] = Field(default_factory=list)
    endpoints: List[EndpointSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _normalize_fields(self) -> "ScopeSpec":
        self.scope_id = (self.scope_id or "").strip()
        if not self.scope_id:
            raise ValueError("manifest scope 必须提供非空的 scope_id")
        self.title = (self.title or "").strip() or self.scope_id
        self.symbols = [s for s in dict.fromkeys((x or "").strip() for x in self.symbols) if s]

        dedup_files: List[ScopeFileSpec] = []
        seen_files: Set[Tuple[str, Optional[Tuple[int, int]]]] = set()
        for fspec in self.files:
            key = (fspec.path, fspec.lines)
            if key not in seen_files:
                seen_files.add(key)
                dedup_files.append(fspec)
        self.files = dedup_files
        return self

    def file_paths(self) -> List[str]:
        """Ordered deduplicated relative file paths owned by this Scope."""
        return list(dict.fromkeys(f.path for f in self.files if f.path))

    def to_seed_spec(self, *, include_action_handlers: bool = True) -> ScopeSeedSpec:
        """Build a `ScopeSeedSpec` keeping explicit `symbols` distinct from derived `handler_symbols`."""
        explicit_syms = tuple(self.symbols)
        explicit_set = set(explicit_syms)
        handler_syms: List[str] = []
        if include_action_handlers:
            for act in self.actions:
                if act.status != "active" or act.origin != "local":
                    continue
                hsym = extract_handler_symbol(act.handler)
                if hsym and _IDENT_RE.match(hsym) and hsym not in explicit_set and hsym not in handler_syms:
                    handler_syms.append(hsym)
        return ScopeSeedSpec(
            scope_id=self.scope_id,
            files=tuple(f.to_file_span() for f in self.files),
            symbols=explicit_syms,
            handler_symbols=tuple(handler_syms),
        )


class FeatureSpec(LLMBaseModel):
    """One deliverable business feature unit containing objective `scopes[]`."""

    model_config = ConfigDict(extra="forbid")

    feature_id: str
    title: str
    module: str = Field(default="manifest")
    entry_ref: str = Field(default="")
    primary_file: str = Field(default="")
    permissions: List[str] = Field(default_factory=list)
    dict_codes: List[str] = Field(default_factory=list)
    widget_refs: List[WidgetRefSpec] = Field(default_factory=list)
    scopes: List[ScopeSpec]
    meta: Dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _normalize_fields(self) -> "FeatureSpec":
        self.feature_id = (self.feature_id or "").strip()
        self.title = (self.title or "").strip()
        self.module = (self.module or "manifest").strip() or "manifest"
        self.entry_ref = (self.entry_ref or "").strip()
        self.primary_file = norm_rel_path(self.primary_file)
        if not (self.feature_id and self.title):
            raise ValueError("manifest feature 必须提供非空的 feature_id 与 title")
        if not self.scopes:
            raise ValueError(f"manifest feature `{self.feature_id}` 必须声明非空 scopes[]")
        seen_sids: Set[str] = set()
        for sc in self.scopes:
            if sc.scope_id in seen_sids:
                raise ValueError(f"manifest feature `{self.feature_id}` 存在重复 scope_id: {sc.scope_id}")
            seen_sids.add(sc.scope_id)
        self.permissions = [p for p in dict.fromkeys((x or "").strip() for x in self.permissions) if p]
        self.dict_codes = [d for d in dict.fromkeys((x or "").strip() for x in self.dict_codes) if d]
        return self

    def all_private_files(self) -> List[str]:
        """Ordered deduplicated union of private files across all scopes (no implicit primary_file privilege)."""
        return list(dict.fromkeys(f.path for sc in self.scopes for f in sc.files if f.path))

    def effective_permissions(self) -> List[str]:
        """Feature-level permissions merged with active actions' permissions across all scopes."""
        perms = list(self.permissions)
        for sc in self.scopes:
            for act in sc.actions:
                if act.status == "active" and act.permission and act.permission not in perms:
                    perms.append(act.permission)
        return perms

    def to_scope_seeds(self, *, include_action_handlers: bool = True) -> List[ScopeSeedSpec]:
        return [sc.to_seed_spec(include_action_handlers=include_action_handlers) for sc in self.scopes]


class ManifestV3(LLMBaseModel):
    """Root schema for `.casebuilder/manifest.json` and `.casebuilder/manifest/*.json` (strictly version=3)."""

    model_config = ConfigDict(extra="forbid")

    version: int = Field(default=MANIFEST_SCHEMA_VERSION)
    features: List[FeatureSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_manifest(self) -> "ManifestV3":
        if self.version != MANIFEST_SCHEMA_VERSION:
            raise ValueError(
                f"不支持的 manifest version={self.version} (仅支持 version={MANIFEST_SCHEMA_VERSION} Feature/Scope 协议)"
            )
        seen_ids: Set[str] = set()
        for feat in self.features:
            if feat.feature_id in seen_ids:
                raise ValueError(f"manifest 存在重复 feature_id: {feat.feature_id}")
            seen_ids.add(feat.feature_id)
        return self


class ManifestLoader:
    """Thread-safe zero-render loader for Manifest v3 single-file or sharded directories."""

    def __init__(self, manifest_path: Optional[str] = None) -> None:
        self._explicit_manifest_path = manifest_path
        self._lock = threading.RLock()
        self._cache: Dict[str, Tuple[Tuple[Tuple[str, int, int], ...], ManifestV3, str]] = {}

    def load(self, client_root: str) -> Tuple[Optional[ManifestV3], str]:
        """Load and validate Manifest v3 with mtime/size caching; never reads or renders source files."""
        client_abs = os.path.abspath(client_root)
        rel = (self._explicit_manifest_path or DEFAULT_MANIFEST_REL_PATH).strip() or DEFAULT_MANIFEST_REL_PATH
        paths = resolve_manifest_v3_paths(client_abs, manifest_path=self._explicit_manifest_path)
        if not paths:
            return None, ""
        try:
            sig = tuple((p, (st := os.stat(p)).st_mtime_ns, st.st_size) for p in paths)
        except OSError:
            return None, ""

        cache_key = f"{client_abs}|{rel}"
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached is not None and cached[0] == sig:
                return cached[1], cached[2]

        merged_features: List[Any] = []
        hasher = hashlib.sha256()
        for full in paths:
            try:
                with open(full, "r", encoding="utf-8") as f:
                    raw_text = f.read()
                data = json.loads(raw_text)
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"无法读取或解析清单文件 {full}: {exc}") from exc
            if not isinstance(data, dict) or not isinstance(data.get("features"), list):
                raise ValueError(f"清单文件 {full} 顶层必须是含 features 数组的 JSON 对象")
            if data.get("version") != MANIFEST_SCHEMA_VERSION:
                raise ValueError(
                    f"清单文件 {full} 不支持的 manifest version={data.get('version')!r} "
                    f"(仅支持 version={MANIFEST_SCHEMA_VERSION} Feature/Scope 协议)"
                )
            extra_keys = set(data.keys()) - {"version", "features"}
            if extra_keys:
                raise ValueError(f"清单文件 {full} 包含未定义顶层字段: {sorted(extra_keys)}")
            merged_features.extend(data["features"])
            hasher.update(raw_text.encode("utf-8"))

        manifest = ManifestV3.model_validate({"version": MANIFEST_SCHEMA_VERSION, "features": merged_features})
        fp = hasher.hexdigest()[:12]
        with self._lock:
            self._cache[cache_key] = (sig, manifest, fp)
        return manifest, fp

    def content_fingerprint(self, client_root: str) -> str:
        _, fp = self.load(client_root)
        return fp


class ManifestValidator:
    """Zero-token, zero-full-render mechanical validator enforcing all 5 Manifest v3 invariants."""

    ANCHOR_LINE_WINDOW = 3

    def __init__(
        self,
        *,
        normalizer: Optional[PathNormalizer] = None,
        repo_index: Optional[RepoIndex] = None,
        anchor_window: int = ANCHOR_LINE_WINDOW,
    ) -> None:
        self.normalizer = normalizer or PathNormalizer()
        self.repo_index = repo_index
        self.anchor_window = max(0, int(anchor_window))

    @staticmethod
    def _safe_abs(client_root: str, rel_path: str) -> Optional[str]:
        raw = (rel_path or "").strip()
        norm = norm_rel_path(raw)
        if not norm or os.path.isabs(raw) or os.path.splitdrive(raw)[0] or norm.startswith("/"):
            return None
        client_abs = os.path.abspath(client_root)
        cand = os.path.normpath(os.path.join(client_abs, norm))
        return cand if is_path_within(client_abs, cand) else None

    @staticmethod
    def _line_count(full_path: str) -> Optional[int]:
        """Streaming line count that never warms full-file caches in `RepoIndex`."""
        try:
            with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
                return sum(1 for _ in f)
        except OSError:
            return None

    def _read_anchor_window(self, full_path: str, line_no: int) -> Tuple[Optional[int], List[str]]:
        """Streaming window probe returning `(total_lines, lines_within_±window)` without caching full files."""
        lo_1 = max(1, line_no - self.anchor_window)
        hi_1 = line_no + self.anchor_window
        try:
            window: List[str] = []
            total = 0
            with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
                for idx, raw_ln in enumerate(f, 1):
                    total = idx
                    if lo_1 <= idx <= hi_1:
                        window.append(raw_ln.rstrip("\r\n"))
            if line_no > total:
                return total, []
            return total, window
        except OSError:
            return None, []

    @staticmethod
    def _token_matches_window(tok: str, window_low: str, window_compact: str) -> bool:
        if not tok.isascii():
            return re.sub(r"\s+", "", tok) in re.sub(r"\s+", "", window_low)
        if len(tok) < 4:
            return bool(re.search(rf"(?<![a-z0-9_]){re.escape(tok)}(?![a-z0-9_])", window_low))
        if tok in window_low:
            return True
        tok_compact = _ALNUM_RE.sub("", tok)
        return len(tok_compact) >= 4 and tok_compact in window_compact

    def validate_feature(self, client_root: str, feature: FeatureSpec) -> List[str]:
        """Run rules 2-5 on one FeatureSpec (rule 1 is enforced at schema parse time)."""
        issues: List[str] = []
        seen_missing: Set[str] = set()
        line_count_cache: Dict[str, Optional[int]] = {}

        def _check_file(raw_rel: str, label: str) -> Optional[str]:
            norm = norm_rel_path(raw_rel)
            full = self._safe_abs(client_root, raw_rel)
            if full is None:
                issues.append(f"{label}路径越界或非法: `{raw_rel}`")
                return None
            if not os.path.isfile(full):
                if norm not in seen_missing:
                    issues.append(f"{label}文件不存在: `{norm}`")
                    seen_missing.add(norm)
                return None
            return full

        def _get_line_count(full: str) -> Optional[int]:
            if full not in line_count_cache:
                line_count_cache[full] = self._line_count(full)
            return line_count_cache[full]

        def _check_anchor(
            label: str,
            rel_file: str,
            line_no: int,
            tokens: Sequence[str],
            loc_desc: str,
            tok_desc: str,
        ) -> None:
            if not rel_file:
                if line_no > 0:
                    issues.append(f"{label}声明了 line={line_no} 但缺少 file")
                return
            full = _check_file(rel_file, f"{label}的 ")
            if full is None or line_no <= 0:
                return
            total_lines, win_lines = self._read_anchor_window(full, line_no)
            if total_lines is None:
                issues.append(f"{label}无法读取 `{rel_file}`")
                return
            line_count_cache[full] = total_lines
            if line_no > total_lines:
                issues.append(f"{label}行号越界: `{rel_file}:{line_no}` (文件共 {total_lines} 行)")
                return
            if not tokens:
                return
            window_low = "\n".join(win_lines).lower()
            window_compact = _ALNUM_RE.sub("", window_low)
            if not any(self._token_matches_window(tok, window_low, window_compact) for tok in tokens):
                issues.append(
                    f"{label}声明{loc_desc} `{rel_file}:{line_no}` 附近未匹配到{tok_desc} ({', '.join(tokens[:2])})"
                )

        # Rule 2: Sandbox, file existence, and widget_refs isolation
        if feature.primary_file:
            _check_file(feature.primary_file, f"功能 `{feature.feature_id}` 主视图")

        widget_files: Set[str] = set()
        widget_tags: Set[str] = set()
        widget_tags_by_file: Dict[str, Set[str]] = {}
        for wr in feature.widget_refs:
            widget_files.add(wr.file)
            if wr.tag:
                widget_tags.add(wr.tag)
                widget_tags_by_file.setdefault(wr.file, set()).add(wr.tag)
            _check_file(wr.file, f"共用组件 `{wr.tag or wr.file}` 的 ")

        seen_endpoints: List[Tuple[str, EndpointSpec]] = []

        for sc in feature.scopes:
            scope_spans_by_file: Dict[str, List[Optional[Tuple[int, int]]]] = {}
            for fspec in sc.files:
                if fspec.path in widget_files:
                    issues.append(
                        f"闭环 `{sc.scope_id}` 私有 files[] 混入了共用组件 `{fspec.path}`"
                        "（共用组件仅允许声明在 feature.widget_refs[]，严禁进入 scope.files[]）"
                    )
                full = _check_file(fspec.path, f"闭环 `{sc.scope_id}` 私有")
                scope_spans_by_file.setdefault(fspec.path, []).append(fspec.lines)
                if full is not None and fspec.lines is not None:
                    total = _get_line_count(full)
                    if total is not None and fspec.lines[1] > total:
                        issues.append(
                            f"闭环 `{sc.scope_id}` 文件 `{fspec.path}` 行区间 [{fspec.lines[0]}, {fspec.lines[1]}] "
                            f"超出文件总行数 ({total})"
                        )

            # Rule 4: Cross-scope normalized endpoint mutual exclusion & Rule 5 anchor check
            for ep in sc.endpoints:
                conflict_scope = next(
                    (
                        prev_sid
                        for prev_sid, prev_ep in seen_endpoints
                        if prev_sid != sc.scope_id
                        and self.normalizer.routes_match(
                            prev_ep.path, ep.path, method_a=prev_ep.method, method_b=ep.method
                        )
                    ),
                    None,
                )
                if conflict_scope is not None:
                    issues.append(
                        f"端点 `{ep.method} {ep.path}` 与闭环 `{conflict_scope}` 的端点归一化冲突"
                        "（同一 Feature 内不同 Scope 的端点必须严格互斥）"
                    )
                else:
                    seen_endpoints.append((sc.scope_id, ep))

                non_param = [
                    seg for seg in ep.path.strip("/").split("/")
                    if seg and not seg.startswith((":", "{", "$"))
                ]
                tail = non_param[-1] if non_param else ""
                ep_tokens = [tok.lower() for tok in (ep.callee, ep.path, tail) if tok and len(tok) >= 2]
                _check_anchor(
                    f"闭环 `{sc.scope_id}` 端点 `{ep.method} {ep.path}` ",
                    ep.file,
                    ep.line,
                    ep_tokens,
                    "调用点",
                    "符号或路径片段",
                )

            # Rule 3: Dual action-ownership closure (local ∈ scope.files[+lines], widget ∈ widget_refs) & mustache guard
            for act in sc.actions:
                if act.origin == "local" and act.file:
                    if act.file not in scope_spans_by_file:
                        issues.append(
                            f"闭环 `{sc.scope_id}` 本地操作按钮 `{act.name}` 的 file=`{act.file}` "
                            "不在该闭环 files[] 范围内（v3 无 primary_file 隐式特权，请显式加入 scope.files[]）"
                        )
                    elif act.line > 0:
                        declared_spans = scope_spans_by_file[act.file]
                        if all(sp is not None for sp in declared_spans):
                            if not any(sp[0] <= act.line <= sp[1] for sp in declared_spans if sp is not None):
                                span_desc = ", ".join(f"[{sp[0]}, {sp[1]}]" for sp in declared_spans if sp is not None)
                                issues.append(
                                    f"闭环 `{sc.scope_id}` 本地操作按钮 `{act.name}` 的行号 `{act.file}:{act.line}` "
                                    f"未落入该闭环声明的行区间 ({span_desc})"
                                )
                elif act.origin == "widget":
                    if not act.file and not act.widget_tag:
                        issues.append(
                            f"闭环 `{sc.scope_id}` 共用组件按钮 `{act.name}` 缺少 file 或 widget_tag 归属声明"
                            "（origin='widget' 必须关联 feature.widget_refs[] 中已登记的 file 或 tag）"
                        )
                    else:
                        if act.file and act.file not in widget_files:
                            issues.append(
                                f"闭环 `{sc.scope_id}` 共用组件按钮 `{act.name}` 的 file=`{act.file}` "
                                "未声明在 feature.widget_refs[] 中"
                            )
                        if act.widget_tag and act.widget_tag not in widget_tags:
                            issues.append(
                                f"闭环 `{sc.scope_id}` 共用组件按钮 `{act.name}` 的 widget_tag=`{act.widget_tag}` "
                                "未声明在 feature.widget_refs[] 中"
                            )
                        elif act.file and act.widget_tag and act.file in widget_files:
                            reg_tags = widget_tags_by_file.get(act.file, set())
                            if reg_tags and act.widget_tag not in reg_tags:
                                issues.append(
                                    f"闭环 `{sc.scope_id}` 共用组件按钮 `{act.name}` 的 widget_tag=`{act.widget_tag}` "
                                    f"与 file=`{act.file}` 在 feature.widget_refs[] 中登记的 tag 不一致"
                                )

                if act.status == "active" and ("{{" in act.name or "}}" in act.name):
                    issues.append(
                        f"闭环 `{sc.scope_id}` 操作按钮 `{act.name}` 保留了模板插值占位符"
                        "（请改为可读业务名称并保留真实 handler/line）"
                    )

                handler_sym = extract_handler_symbol(act.handler)
                name_parts = [p.strip() for p in act.name.split("/") if p.strip()]
                act_tokens = [
                    t.lower()
                    for t in dict.fromkeys((act.name, *name_parts, handler_sym, act.permission, act.widget_tag))
                    if t and len(t) >= 2
                ]
                _check_anchor(
                    f"闭环 `{sc.scope_id}` 操作按钮 `{act.name}` ",
                    act.file,
                    act.line,
                    act_tokens,
                    "位置",
                    "文案或句柄",
                )

        return issues

    def validate_manifest(self, client_root: str, manifest: ManifestV3) -> Dict[str, List[str]]:
        """Validate every feature in a ManifestV3; returns `{feature_id: issues}` for failing features only."""
        report: Dict[str, List[str]] = {}
        for feat in manifest.features:
            if issues := self.validate_feature(client_root, feat):
                report[feat.feature_id] = issues
        return report


__all__ = [
    "ActionSpec",
    "DEFAULT_MANIFEST_DIR_REL_PATH",
    "DEFAULT_MANIFEST_REL_PATH",
    "EndpointSpec",
    "FeatureSpec",
    "MANIFEST_SCHEMA_VERSION",
    "ManifestLoader",
    "ManifestV3",
    "ManifestValidator",
    "ScopeFileSpec",
    "ScopeSpec",
    "WidgetRefSpec",
    "extract_handler_symbol",
    "has_manifest_v3",
    "resolve_manifest_v3_paths",
    "resolve_v3_client_root",
    "resolve_v3_project_root",
]
