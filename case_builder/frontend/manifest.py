"""Declarative manifest client adapter reading real source entries from `.casebuilder/entries.json`."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from typing import Any, Dict, List, Optional, Set, Tuple

from pydantic import Field, model_validator

from ..languages import UI_MARKUP_EXTS, fence_language_for_path
from ..utils import LLMBaseModel, allocate_fair_budget, is_path_within, norm_rel_path, render_numbered_lines
from ..workspace.repo_index import RepoIndex
from . import ui_markup
from .models import ClientEntry, IClientAdapter, NetworkCall, SourceBlockSpec, UIActionSpec, UIRules

logger = logging.getLogger(__name__)
DEFAULT_MANIFEST_REL_PATH = ".casebuilder/entries.json"
DEFAULT_MANIFEST_DIR_REL_PATH = ".casebuilder/entries"
_ALNUM_RE = re.compile(r"[^a-z0-9]")
_VALID_ACTION_STATUSES = frozenset({"active", "commented"})
_VALID_ACTION_ORIGINS = frozenset({"local", "widget", "runtime"})
_norm_rel = norm_rel_path


def _collect_json_files_under(dir_path: str, client_abs: str) -> List[str]:
    return [
        fp
        for root, dirs, files in os.walk(dir_path)
        for _ in (dirs.sort(),)
        for fname in sorted(files)
        if fname.lower().endswith(".json")
        and is_path_within(client_abs, (fp := os.path.normpath(os.path.join(root, fname))))
        and os.path.isfile(fp)
    ]


def resolve_manifest_paths(client_root: str, manifest_path: Optional[str] = None) -> List[str]:
    """Resolve and sandbox-check manifest file(s) inside `client_root` (single file and/or `.casebuilder/entries/*.json`)."""
    client_abs = os.path.abspath(client_root)
    explicit = (manifest_path or "").strip()
    rel = explicit or DEFAULT_MANIFEST_REL_PATH
    cand = os.path.normpath(rel if os.path.isabs(rel) else os.path.join(client_abs, rel))
    paths: List[str] = []
    if is_path_within(client_abs, cand):
        paths = [cand] if os.path.isfile(cand) else (_collect_json_files_under(cand, client_abs) if os.path.isdir(cand) else [])
    if not explicit or _norm_rel(explicit) == DEFAULT_MANIFEST_REL_PATH:
        sdir = os.path.normpath(os.path.join(client_abs, DEFAULT_MANIFEST_DIR_REL_PATH))
        if is_path_within(client_abs, sdir) and os.path.isdir(sdir):
            paths.extend(fp for fp in _collect_json_files_under(sdir, client_abs) if fp not in paths)
    return paths


def resolve_manifest_path(client_root: str, manifest_path: Optional[str] = None) -> Optional[str]:
    paths = resolve_manifest_paths(client_root, manifest_path=manifest_path)
    return paths[0] if paths else None


def has_client_manifest(client_root: str, manifest_path: Optional[str] = None) -> bool:
    return bool(resolve_manifest_paths(client_root, manifest_path=manifest_path))


class ManifestEndpointSpec(LLMBaseModel):
    """One declarative backend endpoint invoked by a client entry."""

    method: str = Field(default="POST")
    path: str
    callee_name: str = Field(default="")
    api_file: str = Field(default="")
    source_line: int = Field(default=0, ge=0)
    params: List[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _normalize_fields(self) -> "ManifestEndpointSpec":
        self.method = (self.method or "POST").strip().upper() or "POST"
        self.path = (self.path or "").strip()
        if not self.path:
            raise ValueError("manifest endpoint path 不能为空")
        self.callee_name = (self.callee_name or "").strip()
        self.api_file = _norm_rel(self.api_file)
        return self


class ManifestWidgetRefSpec(LLMBaseModel):
    """Shared reusable component pointer (never inlined into raw_snippets; read on demand)."""

    tag: str = Field(default="")
    rel_path: str
    summary: str = Field(default="")

    @model_validator(mode="after")
    def _normalize_fields(self) -> "ManifestWidgetRefSpec":
        self.tag, self.rel_path, self.summary = (self.tag or "").strip(), _norm_rel(self.rel_path), (self.summary or "").strip()
        if not self.rel_path:
            raise ValueError("manifest widget_ref rel_path 不能为空")
        return self


class ManifestActionSpec(LLMBaseModel):
    """Declarative UI action from repo pre-compilation or runtime observation."""

    name: str
    handler: str = Field(default="")
    permission: str = Field(default="")
    trigger_condition: str = Field(default="")
    api_ref: str = Field(default="")
    source_file: str = Field(default="")
    source_line: int = Field(default=0, ge=0)
    container: str = Field(default="")
    status: str = Field(default="active")
    origin: str = Field(default="local")
    widget_tag: str = Field(default="")

    @model_validator(mode="after")
    def _normalize_fields(self) -> "ManifestActionSpec":
        self.name = (self.name or "").strip()
        if not self.name:
            raise ValueError("manifest action name 不能为空")
        for attr in ("handler", "permission", "trigger_condition", "api_ref", "container", "widget_tag"):
            setattr(self, attr, (getattr(self, attr) or "").strip())
        self.source_file = _norm_rel(self.source_file)
        self.status = (self.status or "active").strip().lower()
        if self.status not in _VALID_ACTION_STATUSES:
            raise ValueError(f"不支持的 action status={self.status!r} (仅支持 active | commented)")
        self.origin = (self.origin or "local").strip().lower()
        if self.origin not in _VALID_ACTION_ORIGINS:
            raise ValueError(f"不支持的 action origin={self.origin!r} (仅支持 local | widget | runtime)")
        return self


class ManifestEntrySpec(LLMBaseModel):
    """One business entry declaring its real primary view, companion files, widgets, actions, and endpoints."""

    entry_id: str
    entry_title: str
    route_path: str
    component_path: str
    module: str = Field(default="manifest")
    files: List[str] = Field(default_factory=list)
    widget_refs: List[ManifestWidgetRefSpec] = Field(default_factory=list)
    actions: List[ManifestActionSpec] = Field(default_factory=list)
    permissions: List[str] = Field(default_factory=list)
    endpoints: List[ManifestEndpointSpec] = Field(default_factory=list)
    meta: Dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _normalize_fields(self) -> "ManifestEntrySpec":
        self.entry_id, self.entry_title, self.route_path = (self.entry_id or "").strip(), (self.entry_title or "").strip(), (self.route_path or "").strip()
        self.component_path, self.module = _norm_rel(self.component_path), (self.module or "manifest").strip() or "manifest"
        if not (self.entry_id and self.entry_title and self.route_path and self.component_path):
            raise ValueError("manifest entry 必须提供非空的 entry_id / entry_title / route_path / component_path")
        self.files = [nf for nf in dict.fromkeys(_norm_rel(f) for f in self.files) if nf and nf != self.component_path]
        self.permissions = [p for p in dict.fromkeys((x or "").strip() for x in self.permissions) if p]
        return self


class ClientManifest(LLMBaseModel):
    """Root schema for `.casebuilder/entries.json` and `.casebuilder/entries/*.json`."""

    version: int = Field(default=1)
    entries: List[ManifestEntrySpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_manifest(self) -> "ClientManifest":
        if self.version != 1:
            raise ValueError(f"不支持的 manifest version={self.version} (当前仅支持 version=1)")
        seen: Dict[str, Set[str]] = {"entry_id": set(), "route_path": set(), "component_path": set()}
        for e in self.entries:
            for field, bucket in seen.items():
                val = getattr(e, field)
                if val in bucket:
                    raise ValueError(f"manifest 存在重复 {field}: {val}")
                bucket.add(val)
        return self


class ManifestClientAdapter(IClientAdapter):
    """Framework-agnostic client adapter backed by declarative `.casebuilder/entries.json`."""

    MAX_SNIPPET_CHARS = 24000
    MAX_TOTAL_SNIPPET_CHARS = 24000
    MAX_INLINE_FILES = 16
    CALLSITE_LINE_WINDOW = 3

    def __init__(self, dialect_profile: Optional[Any] = None, repo_index: Optional[RepoIndex] = None, manifest_path: Optional[str] = None) -> None:
        self.dialect_profile, self._injected_index, self._explicit_manifest_path = dialect_profile, repo_index, manifest_path
        self._lock = threading.RLock()
        self._manifest_cache: Dict[str, Tuple[Tuple[Tuple[str, int, int], ...], ClientManifest, str]] = {}

    def with_dialect_profile(self, dialect_profile: Optional[Any]) -> "IClientAdapter":
        return type(self)(dialect_profile=dialect_profile, repo_index=self._injected_index, manifest_path=self._explicit_manifest_path)

    def with_repo_index(self, repo_index: Optional[Any]) -> "IClientAdapter":
        return type(self)(dialect_profile=self.dialect_profile, repo_index=repo_index, manifest_path=self._explicit_manifest_path)

    def _effective_manifest_rel(self) -> str:
        cfg_mp = getattr(getattr(self.dialect_profile, "project", None), "manifest_path", None) if self.dialect_profile else None
        return (self._explicit_manifest_path or cfg_mp or DEFAULT_MANIFEST_REL_PATH).strip() or DEFAULT_MANIFEST_REL_PATH

    def _read_lines(self, full_path: str) -> Optional[List[str]]:
        if self._injected_index is not None and (lines := self._injected_index.read_lines(full_path)) is not None:
            return lines
        try:
            with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
                return f.read().splitlines()
        except OSError:
            return None

    def _load_manifest(self, client_root: str) -> Tuple[Optional[ClientManifest], str]:
        client_abs, rel = os.path.abspath(client_root), self._effective_manifest_rel()
        paths = resolve_manifest_paths(client_abs, manifest_path=rel)
        if not paths:
            return None, ""
        try:
            sig = tuple((p, (st := os.stat(p)).st_mtime_ns, st.st_size) for p in paths)
        except OSError:
            return None, ""

        cache_key = f"{client_abs}|{rel}"
        with self._lock:
            cached = self._manifest_cache.get(cache_key)
            if cached is not None and cached[0] == sig:
                return cached[1], cached[2]

        merged_entries: List[Any] = []
        hasher = hashlib.sha256()
        for full in paths:
            try:
                with open(full, "r", encoding="utf-8") as f:
                    raw_text = f.read()
                data = json.loads(raw_text)
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"无法读取或解析清单文件 {full}: {exc}") from exc
            if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
                raise ValueError(f"清单文件 {full} 顶层必须是含 entries 数组的 JSON 对象")
            if data.get("version", 1) != 1:
                raise ValueError(f"清单文件 {full} 不支持的 manifest version={data.get('version')} (当前仅支持 version=1)")
            merged_entries.extend(data["entries"])
            hasher.update(raw_text.encode("utf-8"))

        manifest, fp = ClientManifest.model_validate({"version": 1, "entries": merged_entries}), hasher.hexdigest()[:12]
        with self._lock:
            self._manifest_cache[cache_key] = (sig, manifest, fp)
        return manifest, fp

    def _find_entry(self, client_root: str, component_path: str) -> Optional[ManifestEntrySpec]:
        manifest, _ = self._load_manifest(client_root)
        if manifest is None:
            return None
        target = _norm_rel(component_path)
        return next((item for item in manifest.entries if item.component_path == target), None)

    @staticmethod
    def _safe_abs(client_root: str, rel_path: str) -> Optional[str]:
        raw = (rel_path or "").strip()
        norm = _norm_rel(raw)
        if not norm or os.path.isabs(raw) or os.path.splitdrive(raw)[0] or norm.startswith("/"):
            return None
        client_abs = os.path.abspath(client_root)
        cand = os.path.normpath(os.path.join(client_abs, norm))
        return cand if is_path_within(client_abs, cand) else None

    def content_fingerprint(self, client_root: str) -> str:
        _, fp = self._load_manifest(client_root)
        return fp

    def discover_entries(self, client_root: str) -> List[ClientEntry]:
        manifest, _ = self._load_manifest(client_root)
        if manifest is None:
            logger.warning("[ManifestClientAdapter] 未找到清单文件 %s (root=%s)", self._effective_manifest_rel(), os.path.abspath(client_root))
            return []
        return [
            ClientEntry(
                entry_id=item.entry_id, entry_title=item.entry_title, route_path=item.route_path,
                component_path=item.component_path, module=item.module,
                consumed_components=list(item.files), meta=dict(item.meta),
            )
            for item in manifest.entries
        ]

    def extract_ui_rules(self, client_root: str, component_path: str) -> UIRules:
        rules = UIRules()
        entry = self._find_entry(client_root, component_path)
        if entry is None:
            return rules

        valid_extra = [rel for rel in entry.files if (full := self._safe_abs(client_root, rel)) and os.path.isfile(full)]
        rules.aggregated_components = valid_extra
        seen_wr: Set[str] = set()
        for wr in entry.widget_refs:
            full_w = self._safe_abs(client_root, wr.rel_path)
            if not full_w or not os.path.isfile(full_w) or wr.rel_path in seen_wr:
                continue
            seen_wr.add(wr.rel_path)
            lc = self._injected_index.line_count(wr.rel_path) if self._injected_index is not None else None
            if lc is None:
                w_lines = self._read_lines(full_w)
                lc = len(w_lines) if w_lines is not None else 0
            rules.widget_refs.append({
                "tag": wr.tag or os.path.splitext(os.path.basename(wr.rel_path))[0],
                "rel_path": wr.rel_path, "lines": str(lc or ""), "summary": wr.summary,
            })

        has_declared_actions = bool(entry.actions)
        if has_declared_actions:
            rules.actions = [UIActionSpec(**act.model_dump()) for act in entry.actions]

        ordered_files = [(entry.component_path, "主入口源码"), *((rel, "关联源码") for rel in valid_extra)]
        loaded: List[Tuple[str, str, List[str]]] = []
        needs: Dict[str, int] = {}
        for rel, title in ordered_files[: self.MAX_INLINE_FILES]:
            full = self._safe_abs(client_root, rel)
            lines = self._read_lines(full) if (full and os.path.isfile(full)) else None
            if not lines:
                continue
            loaded.append((rel, title, lines))
            needs[rel] = min(self.MAX_SNIPPET_CHARS, sum(len(ln) + 7 for ln in lines))

        budgets = allocate_fair_budget(needs, self.MAX_TOTAL_SNIPPET_CHARS)
        _markup_exts = (*UI_MARKUP_EXTS, ".html", ".vue", ".svelte", ".astro")
        perm_dirs = list(getattr(getattr(self.dialect_profile, "ui_extraction", None), "permission_directives", None) or [])
        for rel, title, lines in loaded:
            if not has_declared_actions and rel.lower().endswith(_markup_exts):
                rules.actions.extend(ui_markup.extract_markup_actions(
                    "\n".join(lines), rel_path=rel, line_offset=1, permission_directives=perm_dirs, origin="local",
                ))
            budget = max(1, budgets.get(rel, self.MAX_SNIPPET_CHARS))
            snippet, actual_end, truncated = render_numbered_lines(
                lines, start_line=1, char_budget=budget,
                truncation_hint="// ... (已截断，可按证据地图符号行号用 read_code_lines 定向补读)",
            )
            lang = fence_language_for_path(rel)
            rendered = f"### {title} ({rel})\n```{lang}\n{snippet}\n```"
            rules.raw_snippets.append(rendered)
            rules.source_blocks.append(SourceBlockSpec(
                rel_path=rel, title=title, lang=lang, start_line=1, end_line=actual_end,
                truncated=truncated, rendered_snippet=rendered,
            ))

        perms = list(entry.permissions)
        for act in rules.actions:
            if act.status == "active" and act.permission and act.permission not in perms:
                perms.append(act.permission)
        rules.permissions = perms

        if len(ordered_files) > self.MAX_INLINE_FILES:
            omitted = [rel for rel, _ in ordered_files[self.MAX_INLINE_FILES:]]
            rules.raw_snippets.append(
                f"<!-- 另有 {len(omitted)} 个关联源码文件未内联 ({', '.join(omitted[:5])}{'...' if len(omitted) > 5 else ''})，请按证据地图用 read_code_lines 定向补读 -->"
            )
        return rules

    def extract_network_calls(self, client_root: str, component_path: str) -> List[NetworkCall]:
        return self.extract_network_calls_with_unresolved(client_root, component_path)[0]

    def extract_network_calls_with_unresolved(self, client_root: str, component_path: str) -> Tuple[List[NetworkCall], Dict[str, List[str]]]:
        entry = self._find_entry(client_root, component_path)
        if entry is None:
            return [], {}
        calls: List[NetworkCall] = []
        seen: Set[str] = set()
        for ep in entry.endpoints:
            api_file = ep.api_file if (ep.api_file and self._safe_abs(client_root, ep.api_file)) else ""
            key = f"{ep.method}:{ep.path}:{api_file}:{ep.source_line}:{ep.callee_name}"
            if key in seen:
                continue
            seen.add(key)
            calls.append(NetworkCall(method=ep.method, path=ep.path, callee_name=ep.callee_name, api_file=api_file, source_line=ep.source_line, params=list(ep.params), source="manifest"))
        return calls, {}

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

    def validate_entry_integrity(self, client_root: str, component_path: str) -> List[str]:
        """Deterministic drift & anti-hallucination verification against disk source files."""
        entry = self._find_entry(client_root, component_path)
        if entry is None:
            return [f"清单中未找到入口 `{_norm_rel(component_path)}`"]

        issues: List[str] = []
        seen_missing: Set[str] = set()

        def _check_file(raw_rel: str, label: str) -> Optional[str]:
            norm = _norm_rel(raw_rel)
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

        def _check_anchor(label: str, file_field: str, rel_file: str, line_no: int, tokens: List[str], loc_desc: str, tok_desc: str) -> None:
            if not rel_file:
                if line_no > 0:
                    issues.append(f"{label}声明了 source_line={line_no} 但缺少 {file_field}")
                return
            full = _check_file(rel_file, f"{label}的 {file_field} " if file_field == "api_file" else f"{label}的 ")
            if full is None or line_no <= 0:
                return
            lines = self._read_lines(full)
            if lines is None:
                issues.append(f"{label}无法读取 `{rel_file}`")
                return
            if line_no > len(lines):
                issues.append(f"{label}行号越界: `{rel_file}:{line_no}` (文件共 {len(lines)} 行)")
                return
            if not tokens:
                return
            lo, hi = max(0, line_no - 1 - self.CALLSITE_LINE_WINDOW), min(len(lines), line_no + self.CALLSITE_LINE_WINDOW)
            window_low = "\n".join(lines[lo:hi]).lower()
            window_compact = _ALNUM_RE.sub("", window_low)
            if not any(self._token_matches_window(tok, window_low, window_compact) for tok in tokens):
                issues.append(f"{label}声明{loc_desc} `{rel_file}:{line_no}` 附近未匹配到{tok_desc} ({', '.join(tokens[:2])})")

        _check_file(entry.component_path, "主入口")
        for rel in entry.files:
            _check_file(rel, "关联")
        for wr in entry.widget_refs:
            _check_file(wr.rel_path, f"共用组件 `{wr.tag or wr.rel_path}` 的 ")

        for ep in entry.endpoints:
            non_param = [s for s in ep.path.strip("/").split("/") if s and not s.startswith((":", "{", "$"))]
            tail = non_param[-1] if non_param else ""
            tokens = [tok.lower() for tok in (ep.callee_name, ep.path, tail) if tok and len(tok) >= 2]
            _check_anchor(f"端点 `{ep.method} {ep.path}` ", "api_file", ep.api_file, ep.source_line, tokens, "调用点", "符号或路径片段")

        for act in entry.actions:
            if act.status == "active" and ("{{" in act.name or "}}" in act.name):
                issues.append(f"操作按钮 `{act.name}` 保留了模板插值占位符（会导致下游按钮门禁跳过），请改为可读业务名称并保留真实 handler/source_line")
            handler_sym = re.split(r"[\s(]", act.handler, maxsplit=1)[0].strip().split(".")[-1] if act.handler else ""
            name_parts = [p.strip() for p in act.name.split("/") if p.strip()]
            tokens = [t.lower() for t in dict.fromkeys((act.name, *name_parts, handler_sym, act.permission, act.widget_tag)) if t and len(t) >= 2]
            _check_anchor(f"操作按钮 `{act.name}` ", "source_file", act.source_file, act.source_line, tokens, "位置", "文案或句柄")
        return issues
