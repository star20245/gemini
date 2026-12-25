"""Declarative manifest client adapter reading pure v2 `sections[]` entries from `.casebuilder/entries.json`."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from typing import Any, Dict, List, Optional, Set, Tuple

from pydantic import ConfigDict, Field, model_validator

from ..languages import fence_language_for_path
from ..utils import LLMBaseModel, is_path_within, norm_rel_path, render_numbered_lines
from ..workspace.repo_index import RepoIndex
from .models import (
    ClientEntry,
    ClientSectionSpec,
    IClientAdapter,
    NetworkCall,
    SourceBlockSpec,
    UIActionSpec,
    UIRules,
)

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


def has_client_manifest(client_root: str, manifest_path: Optional[str] = None) -> bool:
    return bool(resolve_manifest_paths(client_root, manifest_path=manifest_path))


def _format_action_container(section_title: str, position: str) -> str:
    title = (section_title or "").strip()
    pos = (position or "").strip()
    if title and pos:
        return f"{title} > {pos}"
    return title or pos


class ManifestEndpointSpec(LLMBaseModel):
    """One declarative backend endpoint invoked by a client section."""

    model_config = ConfigDict(extra="forbid")

    method: str = Field(default="POST")
    path: str
    callee_name: str = Field(default="")
    api_file: str = Field(default="")
    source_line: int = Field(default=0, ge=0)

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

    model_config = ConfigDict(extra="forbid")

    tag: str = Field(default="")
    rel_path: str
    summary: str = Field(default="")

    @model_validator(mode="after")
    def _normalize_fields(self) -> "ManifestWidgetRefSpec":
        self.tag, self.rel_path, self.summary = (
            (self.tag or "").strip(),
            _norm_rel(self.rel_path),
            (self.summary or "").strip(),
        )
        if not self.rel_path:
            raise ValueError("manifest widget_ref rel_path 不能为空")
        return self


class ManifestActionSpec(LLMBaseModel):
    """Declarative UI action belonging to a specific UI section."""

    model_config = ConfigDict(extra="forbid")

    name: str
    position: str = Field(default="")
    handler: str = Field(default="")
    permission: str = Field(default="")
    trigger_condition: str = Field(default="")
    api_ref: str = Field(default="")
    source_file: str = Field(default="")
    source_line: int = Field(default=0, ge=0)
    status: str = Field(default="active")
    origin: str = Field(default="local")
    widget_tag: str = Field(default="")

    @model_validator(mode="after")
    def _normalize_fields(self) -> "ManifestActionSpec":
        self.name = (self.name or "").strip()
        if not self.name:
            raise ValueError("manifest action name 不能为空")
        for attr in ("position", "handler", "permission", "trigger_condition", "api_ref", "widget_tag"):
            setattr(self, attr, (getattr(self, attr) or "").strip())
        self.source_file = _norm_rel(self.source_file)
        self.status = (self.status or "active").strip().lower()
        if self.status not in _VALID_ACTION_STATUSES:
            raise ValueError(f"不支持的 action status={self.status!r} (仅支持 active | commented)")
        self.origin = (self.origin or "local").strip().lower()
        if self.origin not in _VALID_ACTION_ORIGINS:
            raise ValueError(f"不支持的 action origin={self.origin!r} (仅支持 local | widget | runtime)")
        return self


class ManifestSectionSpec(LLMBaseModel):
    """One objective UI section (main view, dialog, drawer, tab, etc.) within a page entry."""

    model_config = ConfigDict(extra="forbid")

    section_id: str
    title: str = Field(default="")
    files: List[str] = Field(default_factory=list)
    actions: List[ManifestActionSpec] = Field(default_factory=list)
    endpoints: List[ManifestEndpointSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _normalize_fields(self) -> "ManifestSectionSpec":
        self.section_id = (self.section_id or "").strip()
        if not self.section_id:
            raise ValueError("manifest section 必须提供非空的 section_id")
        self.title = (self.title or "").strip() or self.section_id
        self.files = [nf for nf in dict.fromkeys(_norm_rel(f) for f in self.files) if nf]
        return self


class ManifestEntrySpec(LLMBaseModel):
    """One business entry declaring its primary view, shared widget refs, permissions, and objective `sections[]`."""

    model_config = ConfigDict(extra="forbid")

    entry_id: str
    entry_title: str
    route_path: str
    component_path: str
    module: str = Field(default="manifest")
    widget_refs: List[ManifestWidgetRefSpec] = Field(default_factory=list)
    permissions: List[str] = Field(default_factory=list)
    sections: List[ManifestSectionSpec]
    meta: Dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _normalize_fields(self) -> "ManifestEntrySpec":
        self.entry_id = (self.entry_id or "").strip()
        self.entry_title = (self.entry_title or "").strip()
        self.route_path = (self.route_path or "").strip()
        self.component_path = _norm_rel(self.component_path)
        self.module = (self.module or "manifest").strip() or "manifest"
        if not (self.entry_id and self.entry_title and self.route_path and self.component_path):
            raise ValueError("manifest entry 必须提供非空的 entry_id / entry_title / route_path / component_path")
        if not self.sections:
            raise ValueError(f"manifest entry `{self.entry_id}` 必须声明非空 sections[]")
        seen_sids: Set[str] = set()
        for sec in self.sections:
            if sec.section_id in seen_sids:
                raise ValueError(f"manifest entry `{self.entry_id}` 存在重复 section_id: {sec.section_id}")
            seen_sids.add(sec.section_id)
        self.permissions = [p for p in dict.fromkeys((x or "").strip() for x in self.permissions) if p]
        return self

    def all_section_files(self) -> List[str]:
        """Ordered deduplicated union of companion files across all sections (excluding component_path)."""
        return [
            nf
            for nf in dict.fromkeys(f for sec in self.sections for f in sec.files)
            if nf and nf != self.component_path
        ]


class ClientManifest(LLMBaseModel):
    """Root schema for `.casebuilder/entries.json` and `.casebuilder/entries/*.json` (strictly version=2)."""

    model_config = ConfigDict(extra="forbid")

    version: int = Field(default=2)
    entries: List[ManifestEntrySpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_manifest(self) -> "ClientManifest":
        if self.version != 2:
            raise ValueError(f"不支持的 manifest version={self.version} (仅支持 version=2 纯嵌套 sections[] 协议)")
        seen: Dict[str, Set[str]] = {"entry_id": set(), "route_path": set(), "component_path": set()}
        for e in self.entries:
            for field, bucket in seen.items():
                val = getattr(e, field)
                if val in bucket:
                    raise ValueError(f"manifest 存在重复 {field}: {val}")
                bucket.add(val)
        return self


class ManifestClientAdapter(IClientAdapter):
    """Framework-agnostic client adapter backed by pure v2 declarative `.casebuilder/entries.json`."""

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
            if data.get("version") != 2:
                raise ValueError(
                    f"清单文件 {full} 不支持的 manifest version={data.get('version')!r} (仅支持 version=2 纯嵌套 sections[] 协议)"
                )
            merged_entries.extend(data["entries"])
            hasher.update(raw_text.encode("utf-8"))

        manifest, fp = ClientManifest.model_validate({"version": 2, "entries": merged_entries}), hasher.hexdigest()[:12]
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

    @staticmethod
    def _to_ui_action(sec: ManifestSectionSpec, act: ManifestActionSpec) -> UIActionSpec:
        return UIActionSpec(
            name=act.name,
            handler=act.handler,
            permission=act.permission,
            trigger_condition=act.trigger_condition,
            api_ref=act.api_ref,
            source_file=act.source_file,
            source_line=act.source_line,
            container=_format_action_container(sec.title, act.position),
            section_id=sec.section_id,
            status=act.status,
            origin=act.origin,
            widget_tag=act.widget_tag,
        )

    @classmethod
    def _to_network_call(cls, client_root: str, sec: ManifestSectionSpec, ep: ManifestEndpointSpec) -> NetworkCall:
        api_file = ep.api_file if (ep.api_file and cls._safe_abs(client_root, ep.api_file)) else ""
        return NetworkCall(
            method=ep.method,
            path=ep.path,
            callee_name=ep.callee_name,
            api_file=api_file,
            source_line=ep.source_line,
            source="manifest",
            section_id=sec.section_id,
        )

    def content_fingerprint(self, client_root: str) -> str:
        _, fp = self._load_manifest(client_root)
        return fp

    def discover_entries(self, client_root: str) -> List[ClientEntry]:
        manifest, _ = self._load_manifest(client_root)
        if manifest is None:
            logger.warning(
                "[ManifestClientAdapter] 未找到预编译清单 %s (root=%s)，请先运行 code2req-compiler Skill 生成 version=2 的 .casebuilder/entries.json",
                self._effective_manifest_rel(),
                os.path.abspath(client_root),
            )
            return []
        entries: List[ClientEntry] = []
        for item in manifest.entries:
            sections = [
                ClientSectionSpec(
                    section_id=sec.section_id,
                    title=sec.title,
                    files=[rel for rel in sec.files if (full := self._safe_abs(client_root, rel)) and os.path.isfile(full)],
                    actions=[self._to_ui_action(sec, act) for act in sec.actions],
                    endpoints=[self._to_network_call(client_root, sec, ep) for ep in sec.endpoints],
                )
                for sec in item.sections
            ]
            entries.append(ClientEntry(
                entry_id=item.entry_id,
                entry_title=item.entry_title,
                route_path=item.route_path,
                component_path=item.component_path,
                module=item.module,
                consumed_components=item.all_section_files(),
                sections=sections,
                meta=dict(item.meta),
            ))
        return entries

    def extract_ui_rules(self, client_root: str, component_path: str) -> UIRules:
        rules = UIRules()
        entry = self._find_entry(client_root, component_path)
        if entry is None:
            return rules

        valid_extra = [
            rel for rel in entry.all_section_files()
            if (full := self._safe_abs(client_root, rel)) and os.path.isfile(full)
        ]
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
                "rel_path": wr.rel_path,
                "lines": str(lc or ""),
                "summary": wr.summary,
            })

        # Pure pre-compiled ground truth: strictly collect declared actions from sections[] (no markup heuristic fallback)
        rules.actions = [
            self._to_ui_action(sec, act)
            for sec in entry.sections
            for act in sec.actions
        ]

        # Do NOT prematurely truncate page-wide files to 24K at load time;
        # per-Task 24K fair-budget rendering is handled when projecting each Task.
        ordered_files = [(entry.component_path, "主入口源码"), *((rel, "关联源码") for rel in valid_extra)]
        for rel, title in ordered_files:
            full = self._safe_abs(client_root, rel)
            lines = self._read_lines(full) if (full and os.path.isfile(full)) else None
            if not lines:
                continue
            unbounded_budget = max(1, sum(len(ln) + 12 for ln in lines) + 64)
            snippet, actual_end, truncated = render_numbered_lines(lines, start_line=1, char_budget=unbounded_budget)
            lang = fence_language_for_path(rel)
            rendered = f"### {title} ({rel})\n```{lang}\n{snippet}\n```"
            rules.raw_snippets.append(rendered)
            rules.source_blocks.append(SourceBlockSpec(
                rel_path=rel,
                title=title,
                lang=lang,
                start_line=1,
                end_line=actual_end,
                truncated=truncated,
                rendered_snippet=rendered,
            ))

        perms = list(entry.permissions)
        for act in rules.actions:
            if act.status == "active" and act.permission and act.permission not in perms:
                perms.append(act.permission)
        rules.permissions = perms
        return rules

    def extract_network_calls_with_unresolved(self, client_root: str, component_path: str) -> Tuple[List[NetworkCall], Dict[str, List[str]]]:
        entry = self._find_entry(client_root, component_path)
        if entry is None:
            return [], {}
        calls: List[NetworkCall] = []
        seen: Set[str] = set()
        for sec in entry.sections:
            for ep in sec.endpoints:
                nc = self._to_network_call(client_root, sec, ep)
                key = f"{nc.method}:{nc.path}:{nc.api_file}:{nc.source_line}:{nc.callee_name}:{nc.section_id}"
                if key in seen:
                    continue
                seen.add(key)
                calls.append(nc)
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
        """Deterministic v2 drift, section-ownership, endpoint-exclusivity, and anchor verification."""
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
            lo = max(0, line_no - 1 - self.CALLSITE_LINE_WINDOW)
            hi = min(len(lines), line_no + self.CALLSITE_LINE_WINDOW)
            window_low = "\n".join(lines[lo:hi]).lower()
            window_compact = _ALNUM_RE.sub("", window_low)
            if not any(self._token_matches_window(tok, window_low, window_compact) for tok in tokens):
                issues.append(f"{label}声明{loc_desc} `{rel_file}:{line_no}` 附近未匹配到{tok_desc} ({', '.join(tokens[:2])})")

        # 2. File existence & sandbox checks
        _check_file(entry.component_path, "主入口")
        for wr in entry.widget_refs:
            _check_file(wr.rel_path, f"共用组件 `{wr.tag or wr.rel_path}` 的 ")

        ep_owner: Dict[Tuple[str, str], str] = {}
        for sec in entry.sections:
            for rel in sec.files:
                _check_file(rel, f"区块 `{sec.section_id}` 关联")

            # 4. Cross-section endpoint mutual exclusion & anchor check
            for ep in sec.endpoints:
                ep_key = (ep.method.upper(), ep.path)
                prev_sec = ep_owner.get(ep_key)
                if prev_sec is not None and prev_sec != sec.section_id:
                    issues.append(
                        f"端点 `{ep.method} {ep.path}` 在区块 `{prev_sec}` 与 `{sec.section_id}` 重复声明"
                        "（同一入口内不同区块的端点必须严格互斥）"
                    )
                else:
                    ep_owner[ep_key] = sec.section_id
                non_param = [s for s in ep.path.strip("/").split("/") if s and not s.startswith((":", "{", "$"))]
                tail = non_param[-1] if non_param else ""
                tokens = [tok.lower() for tok in (ep.callee_name, ep.path, tail) if tok and len(tok) >= 2]
                _check_anchor(
                    f"区块 `{sec.section_id}` 端点 `{ep.method} {ep.path}` ",
                    "api_file",
                    ep.api_file,
                    ep.source_line,
                    tokens,
                    "调用点",
                    "符号或路径片段",
                )

            # 3. Action section-ownership & anchor closure
            allowed_files = set(sec.files) | {entry.component_path}
            for act in sec.actions:
                if act.origin == "local" and act.source_file and act.source_file not in allowed_files:
                    issues.append(
                        f"区块 `{sec.section_id}` 操作按钮 `{act.name}` 的 source_file=`{act.source_file}` "
                        "不在该区块 files[] 或主入口 component_path 范围内"
                    )
                if act.status == "active" and ("{{" in act.name or "}}" in act.name):
                    issues.append(
                        f"操作按钮 `{act.name}` 保留了模板插值占位符（会导致下游按钮门禁跳过），请改为可读业务名称并保留真实 handler/source_line"
                    )
                handler_sym = re.split(r"[\s(]", act.handler, maxsplit=1)[0].strip().split(".")[-1] if act.handler else ""
                name_parts = [p.strip() for p in act.name.split("/") if p.strip()]
                tokens = [
                    t.lower()
                    for t in dict.fromkeys((act.name, *name_parts, handler_sym, act.permission, act.widget_tag))
                    if t and len(t) >= 2
                ]
                _check_anchor(
                    f"区块 `{sec.section_id}` 操作按钮 `{act.name}` ",
                    "source_file",
                    act.source_file,
                    act.source_line,
                    tokens,
                    "位置",
                    "文案或句柄",
                )
        return issues
