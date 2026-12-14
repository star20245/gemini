"""Static project analysis, dual-channel slicing, anomaly detection, and prompt context assembly."""
from __future__ import annotations

import inspect
import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from pydantic import BaseModel

from ..config import PipelineConfig, ProjectConfig, load_project_config
from ..frontend import (
    ClientAdapterRegistry,
    ClientEntry,
    IClientAdapter,
    NetworkCall,
    UIRules,
    detect_client_framework,
    resolve_client_root,
    resolve_project_root,
)
from ..languages import fence_language_for_path
from ..llm.entities import AccessControlSpec, ApiContractEntity, FeatureAsset, TableSchemaEntity
from ..workspace import BackendSlice, GraphStore, PathNormalizer, RepoIndex
from .catalog import DictCatalog, load_catalog

logger = logging.getLogger(__name__)

_NETWORK_HINT_RE = re.compile(r"/api/|request\s*\(|axios\b|fetch\s*\(|invoke\s*\(|dispatch\s*\(", re.I)
_WRITE_ENDPOINT_STEMS = frozenset({
    "save", "create", "add", "update", "edit", "delete", "remove", "submit",
    "publish", "approve", "reject", "export", "import", "upload", "login",
})
_READ_ENDPOINT_STEMS = frozenset({
    "list", "page", "query", "search", "get", "detail", "info", "view",
    "find", "count", "stat", "overview", "tree", "dict", "select", "load", "fetch",
})

USER_PROMPT_TEMPLATE = """请对以下业务功能进行端到端分析，输出标准功能需求规格说明书（SRS）与技术溯源资产：

### 1. 业务功能入口信息
- **功能名称**: {feature_title}
- **前端路由**: `{menu_path}`
- **关联视图组件**: `{component_path}`
- **触发的网络接口**: {network_calls_summary}

### 2. 关联证据文件地图 (按需调工具精读)
{evidence_manifest_text}

### 3. 前端界面规则与关键源码切片
{client_snippets_text}

### 4. 后端 CodeGraph 拓扑调用链路切片
{backend_slice_text}
"""


class AnomalySignal(BaseModel):
    code: str
    severity: str = "MEDIUM"  # HIGH | MEDIUM | LOW
    message: str


def detect_anomalies(
    *,
    client_root: str,
    entry: ClientEntry,
    ui_rules: UIRules,
    network_calls: List[NetworkCall],
    backend_slices: List[BackendSlice],
    registered_routes: List[Dict[str, Any]],
    project_config: Optional[ProjectConfig] = None,
    unresolved_api_imports: Optional[Dict[str, List[str]]] = None,
    repo_index: Optional[RepoIndex] = None,
) -> List[AnomalySignal]:
    """Pure structural blind-spot detector (zero framework regexes in core)."""
    signals: List[AnomalySignal] = []
    comp_full = os.path.join(client_root, entry.component_path)
    content = (repo_index.read_text(comp_full) if repo_index is not None else None) or ""
    if not content and os.path.isfile(comp_full):
        try:
            with open(comp_full, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
        except OSError:
            content = ""

    shell_tags = [t.strip() for t in (project_config.ui_extraction.shell_component_tags if project_config else []) if t and t.strip()]
    unresolved_shells = list(ui_rules.unresolved_shells or [])
    if content:
        if unresolved_shells:
            signals.append(AnomalySignal(
                code="ANOMALY_SHELL_COMPONENT", severity="HIGH",
                message=f"组件 `{entry.component_path}` 引用动态薄壳 {', '.join(unresolved_shells[:3])} 且静态未能穿透，请用 `search_code` 定位真实子组件。",
            ))
        elif shell_tags and len(content) < 1800 and any(re.search(rf"<{re.escape(tag)}\b", content) for tag in shell_tags) and not ui_rules.aggregated_components:
            signals.append(AnomalySignal(
                code="ANOMALY_SHELL_COMPONENT", severity="HIGH",
                message=f"组件 `{entry.component_path}` 为薄壳入口且未聚合真实业务子组件，请主动检索内部视图实现。",
            ))

    if not network_calls and content and _NETWORK_HINT_RE.search(content):
        signals.append(AnomalySignal(
            code="ANOMALY_ZERO_API", severity="HIGH",
            message=f"组件 `{entry.component_path}` 含网络/状态调用特征但静态未提取出 URL，请补查 API 封装或调用链。",
        ))

    if unresolved_api_imports:
        desc = ", ".join(f"{af}({','.join(fns[:4])})" for af, fns in list(unresolved_api_imports.items())[:3])
        signals.append(AnomalySignal(
            code="ANOMALY_PARTIAL_API_LOSS", severity="HIGH",
            message=f"部分前端 API 导出函数未能静态解出 URL ({desc})，请用 `read_code_lines` 或 `codegraph_explore` 核实。",
        ))

    unmatched = [s for s in backend_slices if not s.matched]
    if unmatched and registered_routes:
        if not any(s.matched for s in backend_slices):
            eps = ", ".join(s.route_name for s in unmatched[:3])
            signals.append(AnomalySignal(
                code="ANOMALY_UNMATCHED_BACKEND", severity="MEDIUM",
                message=f"后端存在 {len(registered_routes)} 条注册路由，但本页接口 ({eps}) 未匹配到后端切片，请用 `codegraph_explore` 查证。",
            ))

    if any("已截断" in sn for sn in ui_rules.raw_snippets):
        signals.append(AnomalySignal(
            code="ANOMALY_TRUNCATED_SOURCE", severity="LOW",
            message="部分前端源码切片已按预算截断，如涉及深层校验或状态分支请用 `read_code_lines` 定向补读。",
        ))
    return signals


@dataclass
class EntryContext:
    """Complete deterministic context prepared for investigating one feature entry."""

    entry: ClientEntry
    ui_rules: UIRules
    network_calls: List[NetworkCall]
    backend_slices: List[BackendSlice]
    anomalies: List[AnomalySignal]
    unresolved_api_imports: Dict[str, List[str]]
    user_prompt: str
    source_corpus: str
    included_backend_ranges: Dict[str, Optional[List[Tuple[int, int]]]] = field(default_factory=dict)
    dict_context_text: str = ""
    unresolved_dict_codes: List[str] = field(default_factory=list)
    referenced_dict_codes: List[str] = field(default_factory=list)
    known_roles: List[str] = field(default_factory=list)
    menu_breadcrumb: str = ""
    menu_code: str = ""
    net_summary: str = ""
    supplemental_context: str = ""
    unread_index_count: int = 0
    truncated_snippet_count: int = 0


class ContextBuilder:
    """Zero-LLM static analysis engine: discovers entries, slices backend via dual channels, and assembles prompts."""

    NOISE_BACKEND_SYMBOLS = frozenset({"success", "fail", "getNamespace", "getSqlMapClientTemplate"})
    DEFAULT_MAX_BACKEND_SLICE_CHARS = 18000
    DEFAULT_MAX_SINGLE_SNIPPET_CHARS = 4000

    def __init__(self, config: PipelineConfig, *, repo_index: Optional[RepoIndex] = None) -> None:
        self.config = config
        raw_abs = os.path.abspath(config.project_root)
        self.project_root = resolve_project_root(raw_abs)
        self.repo_index = (
            repo_index
            if (repo_index is not None and os.path.abspath(repo_index.root) == os.path.abspath(self.project_root))
            else RepoIndex(self.project_root)
        )
        self.project_config, self.profile_source_path = load_project_config(
            self.project_root, explicit_path=config.profile_path, raw_root=raw_abs
        )
        self.profile_hash = self.project_config.fingerprint()

        eff_client_dir = config.client_dir or self.project_config.project.client_dir
        self.client_root = resolve_client_root(self.project_root, eff_client_dir)
        self.client_index = (
            self.repo_index
            if os.path.abspath(self.client_root) == os.path.abspath(self.project_root)
            else RepoIndex(self.client_root)
        )
        self.framework = (
            config.framework
            or self.project_config.project.framework
            or detect_client_framework(self.client_root)
        )

        eff_inc = config.include_patterns if config.include_patterns is not None else self.project_config.project.include_patterns
        eff_exc = config.exclude_patterns if config.exclude_patterns is not None else self.project_config.project.exclude_patterns
        self.include_patterns = [p.strip() for p in (eff_inc or []) if p and p.strip()]
        self.exclude_patterns = [p.strip() for p in (eff_exc or []) if p and p.strip()]
        self.only_menu = config.only_menu
        self.changed_since = (config.changed_since or "").strip() or None
        self.include_standalone = config.include_standalone

        self.noise_backend_symbols = frozenset(set(self.NOISE_BACKEND_SYMBOLS) | set(self.project_config.backend_slicing.noise_methods))
        self.max_backend_slice_chars = int(self.project_config.backend_slicing.max_prompt_slice_chars or self.DEFAULT_MAX_BACKEND_SLICE_CHARS)
        self.max_single_snippet_chars = int(self.project_config.backend_slicing.max_single_snippet_chars or self.DEFAULT_MAX_SINGLE_SNIPPET_CHARS)

        adapter = ClientAdapterRegistry.get(self.framework)
        if not self.project_config.is_empty():
            adapter = adapter.with_dialect_profile(self.project_config)
        self.client_adapter: IClientAdapter = adapter.with_repo_index(self.client_index)

        self.normalizer = PathNormalizer.from_project(
            self.project_root,
            self.client_root,
            extra_prefixes=self.project_config.routing.gateway_prefixes,
            extra_context_paths=self.project_config.routing.context_paths,
            extra_strip_suffixes=self.project_config.routing.strip_suffixes,
            repo_index=self.repo_index,
        )
        self.graph_store = GraphStore(
            self.project_root,
            auto_index=config.auto_index,
            project_config=self.project_config,
            repo_index=self.repo_index,
        )
        self.registered_routes = self.graph_store.get_all_routes()
        self.catalog: DictCatalog = load_catalog(
            self.project_root,
            dict_file=config.dict_file,
            context_file=config.context_file,
            repo_index=self.repo_index,
        )

    def _to_project_rel(self, client_rel: str) -> str:
        raw = (client_rel or "").replace("\\", "/").lstrip("./")
        if not raw:
            return ""
        if os.path.abspath(self.client_root) != os.path.abspath(self.project_root):
            rel = os.path.relpath(os.path.join(self.client_root, raw), self.project_root).replace("\\", "/")
            return "" if rel.startswith("..") else rel.lstrip("./")
        return raw

    def _to_client_rel(self, proj_rel: str) -> str:
        raw = (proj_rel or "").replace("\\", "/").lstrip("./")
        if not raw:
            return ""
        if os.path.abspath(self.client_root) != os.path.abspath(self.project_root):
            rel = os.path.relpath(os.path.join(self.project_root, raw), self.client_root).replace("\\", "/")
            return raw if rel.startswith("..") else rel.lstrip("./")
        return raw

    def scan_entries(self) -> List[ClientEntry]:
        sig = inspect.signature(self.client_adapter.discover_entries)
        if "include_standalone" in sig.parameters:
            entries = self.client_adapter.discover_entries(self.client_root, include_standalone=self.include_standalone)
        else:
            entries = self.client_adapter.discover_entries(self.client_root)
        if self.include_patterns:
            entries = [e for e in entries if any(p in e.route_path or p in e.entry_title for p in self.include_patterns)]
        if self.exclude_patterns:
            entries = [e for e in entries if not any(p in e.route_path or p in e.entry_title for p in self.exclude_patterns)]
        if self.only_menu:
            if not self.catalog.menus:
                logger.warning("[ContextBuilder] 指定了 --only-menu 但未加载到菜单树，返回空列表。")
                return []
            entries = [
                e for e in entries
                if self.catalog.match_menu_node(e.route_path, menu_code=str((e.meta or {}).get("menu_code", "")), entry_title=e.entry_title) is not None
            ]
        if self.changed_since:
            entries = self._filter_entries_by_git_changes(entries, self.changed_since)
        return entries

    def _get_git_changed_files(self, git_ref: str) -> Set[str]:
        changed: Set[str] = set()
        git_root = self.project_root
        try:
            top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=self.project_root, capture_output=True, text=True, timeout=10)
            if top.returncode == 0 and top.stdout.strip():
                git_root = os.path.abspath(top.stdout.strip())
        except Exception:
            pass
        for cmd in (["git", "diff", "--name-only", git_ref], ["git", "status", "--porcelain"]):
            try:
                proc = subprocess.run(cmd, cwd=self.project_root, capture_output=True, text=True, timeout=15)
                if proc.returncode != 0:
                    continue
                for line in (proc.stdout or "").splitlines():
                    raw = line.rstrip("\r\n")
                    if not raw.strip():
                        continue
                    s = raw[3:].strip().split(" -> ", 1)[-1].strip() if cmd[1] == "status" else raw.strip()
                    norm = s.strip('"').replace("\\", "/").lstrip("./")
                    if norm:
                        changed.add(norm)
                        abs_p = os.path.abspath(os.path.join(git_root, norm.replace("/", os.sep)))
                        rel_p = os.path.relpath(abs_p, self.project_root).replace("\\", "/")
                        if not rel_p.startswith(".."):
                            changed.add(rel_p.lstrip("./"))
            except Exception:
                continue
        return changed

    def _filter_entries_by_git_changes(self, entries: List[ClientEntry], git_ref: str) -> List[ClientEntry]:
        changed = self._get_git_changed_files(git_ref)
        if not changed:
            return []
        client_pfx = os.path.relpath(self.client_root, self.project_root).replace("\\", "/")
        client_pfx = "" if client_pfx in (".", "") else client_pfx.strip("/") + "/"

        def _norm_c(rel: str) -> Set[str]:
            r = (rel or "").replace("\\", "/").lstrip("./")
            return {r, f"{client_pfx}{r}"} if client_pfx else {r}

        affected: List[ClientEntry] = []
        for entry in entries:
            files: Set[str] = set()
            files.update(_norm_c(entry.component_path))
            for c in entry.consumed_components:
                files.update(_norm_c(c))
            try:
                ui, calls, slices, _, _ = self.extract_and_slice(entry)
                for c in ui.aggregated_components:
                    files.update(_norm_c(c))
                for sb in ui.source_blocks:
                    files.update(_norm_c(sb.rel_path))
                for nc in calls:
                    if nc.api_file:
                        files.update(_norm_c(nc.api_file))
                for bs in slices:
                    if bs.controller_file:
                        files.add(bs.controller_file.replace("\\", "/"))
                    for node in bs.call_tree:
                        if node.file_path:
                            files.add(node.file_path.replace("\\", "/"))
            except Exception:
                pass
            if any(cf in files or any(cf.endswith("/" + ef) or ef.endswith("/" + cf) for ef in files if ef) for cf in changed):
                affected.append(entry)
        return affected

    def _slice_cross_tier_target(self, tgt: Dict[str, Any], route_by_id: Dict[str, Dict[str, Any]]) -> Optional[BackendSlice]:
        if tgt.get("target_kind") == "route":
            rdict = route_by_id.get(tgt["target_id"]) or {
                "id": tgt["target_id"], "name": tgt.get("target_name") or f"{tgt.get('method', 'POST')} {tgt.get('path', '')}".strip(),
                "method": tgt.get("method") or "POST", "path": tgt.get("path") or tgt.get("target_name") or "",
                "file_path": tgt.get("target_file") or "", "start_line": tgt.get("target_start_line") or 0,
                "language": tgt.get("target_language") or "",
            }
            return self.graph_store.slice_by_route(rdict, max_depth=6)
        return self.graph_store.slice_by_symbol(tgt, max_depth=4)

    def match_and_slice_call(self, raw_path: str, http_method: str, *, fallback_external: bool = True) -> Optional[BackendSlice]:
        matched = self.normalizer.find_best_route_match(raw_path, http_method, self.registered_routes)
        if matched:
            return self.graph_store.slice_by_route(matched, max_depth=6)
        return self.graph_store.create_external_slice(raw_path, http_method) if fallback_external else None

    def _match_catalog_dicts_in_components(self, component_paths: List[str]) -> List[str]:
        chunks = [txt for rel in dict.fromkeys(p for p in component_paths if p) if (txt := self.client_index.read_text(rel))]
        if not chunks:
            return []
        joined = "\n".join(chunks)
        return [
            code for code in self.catalog.dictionaries
            if code and len(code) >= 2 and not code.isdigit()
            and re.search(rf"(?<![A-Za-z0-9_$]){re.escape(code)}(?![A-Za-z0-9_$])", joined)
        ]

    def extract_and_slice(
        self, entry: ClientEntry
    ) -> Tuple[UIRules, List[NetworkCall], List[BackendSlice], List[AnomalySignal], Dict[str, List[str]]]:
        ui_rules = self.client_adapter.extract_ui_rules(self.client_root, entry.component_path)
        if self.catalog.dictionaries:
            matched_codes = self._match_catalog_dicts_in_components(
                [entry.component_path, *ui_rules.aggregated_components, *(sb.rel_path for sb in ui_rules.source_blocks if sb.rel_path)]
            )
            seen_u = {c.upper() for c in ui_rules.referenced_dict_codes}
            for code in matched_codes:
                if code.upper() not in seen_u:
                    seen_u.add(code.upper())
                    ui_rules.referenced_dict_codes.append(code)

        network_calls, unresolved_api_imports = self.client_adapter.extract_network_calls_with_unresolved(
            self.client_root, entry.component_path
        )

        backend_slices: List[BackendSlice] = []
        seen_slice_keys: Set[str] = set()
        if network_calls:
            for call in network_calls:
                bs = self.match_and_slice_call(call.path, call.method)
                if bs is not None:
                    skey = bs.route_id or f"{call.method}:{call.path}"
                    if skey not in seen_slice_keys:
                        seen_slice_keys.add(skey)
                        backend_slices.append(bs)
        else:
            if bs := self.match_and_slice_call(entry.route_path, "GET", fallback_external=False):
                backend_slices.append(bs)

        # Channel B: CodeGraph cross-tier edges (HTTP / Tauri IPC / RPC / Event)
        if self.graph_store.is_indexed():
            fe_proj = list(dict.fromkeys(pr for pr in (self._to_project_rel(r) for r in [entry.component_path, *ui_rules.aggregated_components]) if pr))
            cross_targets = self.graph_store.discover_cross_tier_targets(fe_proj, max_fe_depth=4)
            if cross_targets:
                route_by_id = {r["id"]: r for r in self.registered_routes if r.get("id")}
                matched_locs = {(s.controller_file, s.controller_line) for s in backend_slices if s.matched and s.controller_file}
                seen_calls = {f"{c.method.upper()}:{c.path}" for c in network_calls}
                resolved_src: Dict[str, Tuple[Set[str], Set[int]]] = {}

                for tgt in cross_targets:
                    sf = tgt.get("source_file") or ""
                    if sf:
                        syms, lns = resolved_src.setdefault(sf, (set(), set()))
                        if tgt.get("source_symbol"):
                            syms.add(tgt["source_symbol"])
                        if tgt.get("source_line"):
                            lns.add(int(tgt["source_line"]))
                    bs = self._slice_cross_tier_target(tgt, route_by_id)
                    if bs is None:
                        continue
                    skey = bs.route_id or f"{tgt['method']}:{tgt['path']}"
                    loc = (bs.controller_file, bs.controller_line)
                    if skey not in seen_slice_keys and not (bs.controller_file and loc in matched_locs):
                        ep_key = f"{bs.route_method.upper()}:{bs.route_path}"
                        backend_slices = [s for s in backend_slices if s.matched or f"{s.route_method.upper()}:{s.route_path}" != ep_key]
                        seen_slice_keys.add(skey)
                        if bs.controller_file:
                            matched_locs.add(loc)
                        backend_slices.append(bs)
                    ckey = f"{tgt['method'].upper()}:{tgt['path']}"
                    if ckey not in seen_calls:
                        seen_calls.add(ckey)
                        network_calls.append(NetworkCall(
                            method=tgt["method"].upper(), path=tgt["path"],
                            callee_name=tgt.get("source_symbol") or tgt.get("target_name") or "cross_tier",
                            api_file=self._to_client_rel(sf) if sf else entry.component_path,
                            source_line=int(tgt.get("source_line") or 0),
                            source="codegraph",
                        ))

                if unresolved_api_imports:
                    for api_rel, funcs in list(unresolved_api_imports.items()):
                        api_proj = self._to_project_rel(api_rel)
                        resolved_names: Set[str] = self.graph_store.get_non_callable_symbol_names(api_proj)
                        if api_proj in resolved_src:
                            src_syms, src_lns = resolved_src[api_proj]
                            resolved_names |= src_syms | self.graph_store.get_covering_symbol_names(api_proj, src_lns)
                        if resolved_names:
                            rem = [fn for fn in funcs if fn not in resolved_names]
                            if rem:
                                unresolved_api_imports[api_rel] = rem
                            else:
                                unresolved_api_imports.pop(api_rel, None)

        anomalies = detect_anomalies(
            client_root=self.client_root, entry=entry, ui_rules=ui_rules, network_calls=network_calls,
            backend_slices=backend_slices, registered_routes=self.registered_routes,
            project_config=self.project_config, unresolved_api_imports=unresolved_api_imports,
            repo_index=self.client_index,
        )
        return ui_rules, network_calls, backend_slices, anomalies, unresolved_api_imports

    @staticmethod
    def _is_write_slice(s: BackendSlice) -> bool:
        method = (s.route_method or "").strip().upper()
        raw_path = (s.route_path or s.route_name or "").strip()
        segs = [seg for seg in raw_path.split("/") if seg and not seg.startswith((":", "{", "$"))]
        tail = segs[-1].split(".")[0].lower() if segs else ""
        if tail and any(tail == st or tail.startswith(st) for st in _WRITE_ENDPOINT_STEMS):
            return True
        if method in ("PUT", "DELETE", "PATCH"):
            return True
        if method == "POST" and not (tail and any(tail == st or tail.startswith(st) for st in _READ_ENDPOINT_STEMS)):
            return True
        return False

    @staticmethod
    def _is_xml_snippet(fp: str, kind: str) -> bool:
        return fp.endswith(".xml") or kind in ("sql_mapper", "xml_mapper")

    @staticmethod
    def _is_executable_kind(kind: str) -> bool:
        return (kind or "").strip().lower() in ("method", "function", "procedure", "handler")

    def _is_noise_call_item(self, item: Any) -> bool:
        if item.name in self.noise_backend_symbols:
            return True
        fl = (item.file_path or "").replace("\\", "/").lower()
        stem = os.path.splitext(os.path.basename(fl))[0]
        is_dto_or_vo_file = (
            "/dto/" in fl or fl.startswith("dto/")
            or "/vo/" in fl or fl.startswith("vo/")
            or "/vos/" in fl or fl.startswith("vos/")
            or "/model/" in fl or fl.startswith("model/")
            or stem.endswith(("dto", "dtos", "vo", "vos"))
        )
        return bool(
            item.kind in ("method", "function")
            and (
                is_dto_or_vo_file
                or (len(item.name) > 3 and item.name.startswith(("get", "set")) and item.name[3].isupper())
            )
        )

    def _find_frontend_callsites(
        self,
        bs: BackendSlice,
        network_calls: Optional[List[NetworkCall]],
        ui_rules: Optional[UIRules],
    ) -> List[str]:
        if not network_calls:
            return []
        matched_calls: List[NetworkCall] = [
            nc for nc in network_calls
            if self.normalizer.routes_match(
                bs.route_path or bs.route_name or "",
                nc.path or "",
                method_a=bs.route_method,
                method_b=nc.method,
            )
        ]
        if not matched_calls:
            return []

        pointers: List[str] = []
        seen_ptr: Set[str] = set()

        def _add_ptr(rel: str, ln: int, sym: str) -> None:
            if not rel or ln <= 0:
                return
            label = f"`{rel}:{ln}`" + (f" (`{sym}`)" if sym else "")
            if label not in seen_ptr and len(pointers) < 2:
                seen_ptr.add(label)
                pointers.append(label)

        # Channel B: direct cross-tier source location
        for nc in matched_calls:
            if nc.source_line > 0 and nc.api_file:
                _add_ptr(nc.api_file.replace("\\", "/"), nc.source_line, nc.callee_name)

        # Channel A: identifier word-boundary scan across full frontend files (skip import/export)
        if len(pointers) < 2 and ui_rules is not None:
            callees = list(dict.fromkeys((nc.callee_name or "").strip() for nc in matched_calls if (nc.callee_name or "").strip()))
            scan_rels = list(dict.fromkeys(
                r.replace("\\", "/")
                for r in [
                    *(ui_rules.aggregated_components or []),
                    *(sb.rel_path for sb in (ui_rules.source_blocks or []) if sb.rel_path),
                ]
                if r
            ))
            # Prefer view/component files over matched API definition modules when searching callsites
            api_files = {
                (nc.api_file or "").replace("\\", "/").lstrip("./").lower()
                for nc in matched_calls
                if nc.api_file
            }
            scan_rels.sort(key=lambda r: (1 if r.lstrip("./").lower() in api_files else 0))
            for callee in callees:
                if len(pointers) >= 2:
                    break
                pat = re.compile(rf"(?<![\w$]){re.escape(callee)}(?![\w$])")
                for rel in scan_rels:
                    if len(pointers) >= 2:
                        break
                    lines = self.client_index.read_lines(rel)
                    if not lines:
                        continue
                    in_import = False
                    for ln, raw_ln in enumerate(lines, 1):
                        st = raw_ln.strip()
                        if in_import:
                            if re.search(r"\bfrom\s*['\"]", st) or ";" in st or "}" in st:
                                in_import = False
                            continue
                        if not st or st.startswith(("//", "/*", "*")):
                            continue
                        if st.startswith("import ") or re.match(r"^export\s+(?:type\s+)?\{", st):
                            if "{" in st and not re.search(r"\bfrom\s*['\"]", st) and ";" not in st:
                                in_import = True
                            continue
                        if pat.search(raw_ln):
                            _add_ptr(rel, ln, callee)
                            if len(pointers) >= 2:
                                break
        return pointers

    def _merge_chain_snippets(
        self,
        exclusive_snippets: Dict[Tuple[str, int, int], Tuple[int, str, str, str]],
    ) -> List[Tuple[Tuple[str, int, int], Tuple[int, str, str, str, Set[Tuple[str, int, int]]]]]:
        """Merge adjacent same-file snippets (gap <= 30 lines) strictly within a single chain."""
        merged_cands: Dict[Tuple[str, int, int], Tuple[int, str, str, str, Set[Tuple[str, int, int]]]] = {}
        by_file: Dict[str, List[Tuple[Tuple[str, int, int], Tuple[int, str, str, str]]]] = {}
        for k, v in sorted(exclusive_snippets.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2])):
            by_file.setdefault(k[0], []).append((k, v))
        for fpath, flist in by_file.items():
            flines = self.repo_index.read_lines(fpath)
            for k, (depth, kind, name, code) in flist:
                sline, eline = k[1], k[2]
                merged = False
                if flines and sline > 0 and eline >= sline:
                    prev_k = next((mk for mk in merged_cands if mk[0] == fpath and mk[1] > 0 and 0 < sline - mk[2] - 1 <= 30), None)
                    if prev_k is not None and eline <= len(flines):
                        new_end = max(prev_k[2], eline)
                        mcode = "\n".join(flines[prev_k[1] - 1:new_end]).strip()
                        if len(mcode) <= self.max_single_snippet_chars:
                            pd, pk, pn, _, po = merged_cands.pop(prev_k)
                            merged_cands[(fpath, prev_k[1], new_end)] = (min(pd, depth), pk, pn if name in pn else f"{pn}, {name}", mcode, po | {k})
                            merged = True
                if not merged:
                    merged_cands[k] = (depth, kind, name, code, {k})
        return sorted(merged_cands.items(), key=lambda kv: (kv[1][0], 1 if self._is_xml_snippet(kv[0][0], kv[1][1]) else 0, kv[0][0], kv[0][1]))

    def _estimate_dynamic_backend_budget(self, slices: List[BackendSlice], *, ceiling: int = 32_000) -> int:
        """Estimate backend prompt budget from actual executable [start_line, end_line] snippet sizes."""
        seen: Set[Tuple[str, int, int]] = set()
        exec_chars = 0
        for s in slices or []:
            for it in s.call_tree:
                if not it.code_snippet or not self._is_executable_kind(it.kind) or self._is_xml_snippet(it.file_path, it.kind):
                    continue
                k = (it.file_path, it.start_line, it.end_line)
                if k not in seen:
                    seen.add(k)
                    exec_chars += min(len(it.code_snippet), self.max_single_snippet_chars)
        floor = self.max_backend_slice_chars
        if exec_chars <= 0:
            return floor
        return min(max(floor, ceiling), max(floor, int(exec_chars * 1.15) + 4_000))

    def format_backend_slices_with_ranges(
        self,
        slices: List[BackendSlice],
        *,
        network_calls: Optional[List[NetworkCall]] = None,
        ui_rules: Optional[UIRules] = None,
        max_slice_chars: Optional[int] = None,
    ) -> Tuple[str, Dict[str, Optional[List[Tuple[int, int]]]]]:
        text, included_ranges, _, _ = self._format_backend_slices_detailed(
            slices, network_calls=network_calls, ui_rules=ui_rules, max_slice_chars=max_slice_chars
        )
        return text, included_ranges

    def _format_backend_slices_detailed(
        self,
        slices: List[BackendSlice],
        *,
        network_calls: Optional[List[NetworkCall]] = None,
        ui_rules: Optional[UIRules] = None,
        max_slice_chars: Optional[int] = None,
    ) -> Tuple[str, Dict[str, Optional[List[Tuple[int, int]]]], int, int]:
        if not slices:
            return "未关联或未检测到后端调用切片。", {}, 0, 0
        effective_max_chars = int(max_slice_chars) if max_slice_chars is not None else self.max_backend_slice_chars

        # 1. Stable priority sort: matched write > matched read > unmatched external
        def _chain_prio(pair: Tuple[int, BackendSlice]) -> Tuple[int, int]:
            idx, s = pair
            if not s.matched:
                return (2, idx)
            return (0 if self._is_write_slice(s) else 1, idx)

        ordered_slices = [s for _, s in sorted(enumerate(slices), key=_chain_prio)]
        included_ranges: Dict[str, Optional[List[Tuple[int, int]]]] = {}

        # 2. Filter call_tree items per chain and count cross-chain snippet references
        chain_items: List[List[Any]] = []
        chain_raw_snips: List[Dict[Tuple[str, int, int], Tuple[int, str, str, str]]] = []
        key_ref_count: Dict[Tuple[str, int, int], int] = {}
        shared_pool: Dict[Tuple[str, int, int], Tuple[int, str, str, str]] = {}

        for s in ordered_slices:
            if not s.matched:
                chain_items.append([])
                chain_raw_snips.append({})
                continue
            if s.controller_file and not s.call_tree:
                included_ranges[s.controller_file] = None
            filtered: List[Any] = []
            snips: Dict[Tuple[str, int, int], Tuple[int, str, str, str]] = {}
            for item in s.call_tree:
                if self._is_noise_call_item(item):
                    continue
                filtered.append(item)
                key = (item.file_path, item.start_line, item.end_line)
                if item.code_snippet and key not in snips:
                    snips[key] = (item.depth, item.kind, item.name, item.code_snippet)
            chain_items.append(filtered)
            chain_raw_snips.append(snips)
            for k in snips:
                key_ref_count[k] = key_ref_count.get(k, 0) + 1

        # Partition snippets into shared (ref >= 2) vs exclusive (ref == 1) and merge exclusively within each chain
        chain_cands: List[List[Tuple[Tuple[str, int, int], Tuple[int, str, str, str, Set[Tuple[str, int, int]]]]]] = []
        for snips in chain_raw_snips:
            exclusive: Dict[Tuple[str, int, int], Tuple[int, str, str, str]] = {}
            for k, val in snips.items():
                if key_ref_count.get(k, 0) >= 2:
                    if k not in shared_pool or val[0] < shared_pool[k][0]:
                        shared_pool[k] = val
                else:
                    exclusive[k] = val
            chain_cands.append(self._merge_chain_snippets(exclusive) if exclusive else [])

        # 3. Three-round Round-Robin budget allocation
        used_chars = 0
        omitted = 0
        truncated_bodies = 0
        inlined_keys: Set[Tuple[str, int, int]] = set()
        shared_inlined_keys: Set[Tuple[str, int, int]] = set()
        chain_blocks: List[List[str]] = [[] for _ in ordered_slices]
        shared_blocks: List[str] = []

        def _try_inline(
            fp: str, sl: int, el: int, name: str, code: str, orig_keys: Set[Tuple[str, int, int]],
            *, is_shared: bool = False,
        ) -> Optional[str]:
            nonlocal used_chars, omitted, truncated_bodies
            if orig_keys and orig_keys.issubset(inlined_keys):
                return None
            lang = fence_language_for_path(fp)
            trimmed, kept_end = code, el
            body_truncated = False
            if len(trimmed) > self.max_single_snippet_chars:
                cut = trimmed[:self.max_single_snippet_chars]
                nl = cut.rfind("\n")
                if nl > 0:
                    cut = cut[:nl]
                trimmed = cut + "\n// ... (单文件切片已截断，可按需使用 read_code_lines 补读)"
                body_truncated = True
                if sl > 0:
                    kept_end = min(el, sl + max(1, len(cut.splitlines())) - 1) if el >= sl else sl + max(1, len(cut.splitlines())) - 1
            block = f"#### `{name}` ({fp}:{sl}-{el})\n```{lang}\n{trimmed}\n```"
            if used_chars + len(block) > effective_max_chars and used_chars > 0:
                omitted += 1
                return None
            used_chars += len(block)
            if body_truncated:
                truncated_bodies += 1
            inlined_keys.update(orig_keys)
            if is_shared:
                shared_inlined_keys.update(orig_keys)
            if sl > 0 and kept_end >= sl:
                if fp not in included_ranges:
                    included_ranges[fp] = [(sl, kept_end)]
                elif included_ranges[fp] is not None:
                    included_ranges[fp].append((sl, kept_end))
            else:
                included_ranges[fp] = None
            return block

        def _round_robin_chains(predicate) -> None:
            queues = [
                [cand for cand in cands if predicate(cand) and not cand[1][4].issubset(inlined_keys)]
                for cands in chain_cands
            ]
            while any(queues):
                progressed = False
                for ci, q in enumerate(queues):
                    if not q:
                        continue
                    (fp, sl, el), (_, _, name, code, orig_keys) = q.pop(0)
                    progressed = True
                    if blk := _try_inline(fp, sl, el, name, code, orig_keys):
                        chain_blocks[ci].append(blk)
                if not progressed:
                    break

        # Round 1: depth == 0 non-XML entry methods (floor guarantee per chain)
        _round_robin_chains(lambda c: c[1][0] == 0 and not self._is_xml_snippet(c[0][0], c[1][1]))
        # Round 2a: shared core executable methods (depth <= 1, non-XML) before DTO/class dumps
        shared_done_keys: Set[Tuple[str, int, int]] = set()
        for (fp, sl, el), (d, kind, name, code) in sorted(
            shared_pool.items(),
            key=lambda kv: (kv[1][0], kv[0][0], kv[0][1]),
        ):
            if d <= 1 and not self._is_xml_snippet(fp, kind) and self._is_executable_kind(kind):
                shared_done_keys.add((fp, sl, el))
                if blk := _try_inline(fp, sl, el, name, code, {(fp, sl, el)}, is_shared=True):
                    shared_blocks.append(blk)
        # Round 2b: exclusive depth == 1 non-XML executable methods (write chains first via ordered_slices)
        _round_robin_chains(lambda c: c[1][0] == 1 and not self._is_xml_snippet(c[0][0], c[1][1]) and self._is_executable_kind(c[1][1]))
        # Round 2c: deeper executable methods (depth >= 2, non-XML) BEFORE heavy DTO/Entity class dumps & XML mappers
        for (fp, sl, el), (d, kind, name, code) in sorted(
            shared_pool.items(),
            key=lambda kv: (kv[1][0], kv[0][0], kv[0][1]),
        ):
            if (fp, sl, el) in shared_done_keys:
                continue
            if d >= 2 and not self._is_xml_snippet(fp, kind) and self._is_executable_kind(kind):
                shared_done_keys.add((fp, sl, el))
                if blk := _try_inline(fp, sl, el, name, code, {(fp, sl, el)}, is_shared=True):
                    shared_blocks.append(blk)
        _round_robin_chains(lambda c: c[1][0] >= 2 and not self._is_xml_snippet(c[0][0], c[1][1]) and self._is_executable_kind(c[1][1]))
        # Round 3a: remaining shared cross-chain snippets (DTO/Entity classes, constants, enums, XML mappers)
        for (fp, sl, el), (d, kind, name, code) in sorted(
            shared_pool.items(),
            key=lambda kv: (1 if self._is_xml_snippet(kv[0][0], kv[1][1]) else 0, kv[1][0], kv[0][0], kv[0][1]),
        ):
            if (fp, sl, el) in shared_done_keys:
                continue
            if blk := _try_inline(fp, sl, el, name, code, {(fp, sl, el)}, is_shared=True):
                shared_blocks.append(blk)
        # Round 3b: remaining exclusive non-method snippets & XML mappers
        _round_robin_chains(lambda c: self._is_xml_snippet(c[0][0], c[1][1]) or not self._is_executable_kind(c[1][1]))

        # 4. Render grouped Markdown (global 80-line summary cap + compact overflow for unmatched external slices)
        matched_count = sum(1 for s in ordered_slices if s.matched)
        per_chain_tree_cap = max(2, min(12, 60 // max(1, matched_count)))
        remaining_tree_lines = 60
        unmatched_shown = 0
        unmatched_overflow: List[str] = []
        parts: List[str] = ["### 4.1 后端接口与调用链路切片 (按接口分组 · 共享代码去重)"]
        for ci, s in enumerate(ordered_slices, 1):
            if not s.matched:
                if unmatched_shown >= 8:
                    unmatched_overflow.append(f"`{s.route_name}`")
                    continue
                unmatched_shown += 1
                parts.append(f"\n#### 链路 {ci}：`{s.route_name}` [契约推演]")
                if callsites := self._find_frontend_callsites(s, network_calls, ui_rules):
                    parts.append(f"- 前端调用点: {', '.join(callsites)}")
                if s.markdown_context.strip():
                    parts.append(s.markdown_context.strip())
                continue

            parts.append(f"\n#### 链路 {ci}：`{s.route_name}` [源码实证]")
            if callsites := self._find_frontend_callsites(s, network_calls, ui_rules):
                parts.append(f"- 前端调用点: {', '.join(callsites)}")
            tables = list(dict.fromkeys((ts.table_name or "").strip() for ts in s.table_schemas if (ts.table_name or "").strip()))
            entry_meta = f"- 后端入口: `{s.controller_file}:{s.controller_line}`"
            if tables:
                entry_meta += " | 关联表: " + ", ".join(f"`{t}`" for t in tables[:8])
            parts.append(entry_meta)
            if s.notes:
                parts.append(f"- 说明: {s.notes}")

            items = chain_items[ci - 1]
            if items and remaining_tree_lines > 0:
                budget_here = min(len(items), per_chain_tree_cap, remaining_tree_lines)
                # Always keep inlined/shared nodes visible before index-only nodes when truncated
                inlined_or_shared = [
                    it for it in items
                    if (it.file_path, it.start_line, it.end_line) in inlined_keys
                ]
                index_only_raw = [
                    it for it in items
                    if (it.file_path, it.start_line, it.end_line) not in inlined_keys
                ]
                exec_idx = [it for it in index_only_raw if not self._is_xml_snippet(it.file_path, it.kind) and self._is_executable_kind(it.kind)]
                other_idx = [it for it in index_only_raw if it not in exec_idx]
                if len(exec_idx) >= 2:
                    deepest_exec = max(exec_idx, key=lambda it: (it.depth, len(it.code_snippet or "")))
                    exec_idx = [deepest_exec] + [it for it in exec_idx if it is not deepest_exec]
                other_idx.sort(key=lambda it: (1 if self._is_xml_snippet(it.file_path, it.kind) else 0, it.depth))
                index_only_items = exec_idx + other_idx
                shown_items = (inlined_or_shared + index_only_items)[:budget_here]
                remaining_tree_lines -= len(shown_items)
                parts.append("- 调用树:")
                for item in shown_items:
                    indent = "  " * (item.depth + 1)
                    ikey = (item.file_path, item.start_line, item.end_line)
                    if ikey in shared_inlined_keys:
                        parts.append(f"{indent}* [深度 {item.depth} | 共享片段·见 4.9] `{item.kind}` **{item.name}** (`{item.file_path}:{item.start_line}-{item.end_line}`)")
                    elif ikey in inlined_keys:
                        parts.append(f"{indent}* [深度 {item.depth} | 已内联源码] `{item.kind}` **{item.name}** (`{item.file_path}:{item.start_line}-{item.end_line}`)")
                    else:
                        parts.append(f"{indent}* [深度 {item.depth} | 仅索引·未内联源码·严禁直接引用] `{item.kind}` **{item.name}** (`{item.file_path}`，需先调 `read_code_lines` 查证)")
                if len(items) > len(shown_items):
                    parts.append(f"  * ... (该链路共 {len(items)} 项，其余 {len(items) - len(shown_items)} 项已省略)")

            # Decouple shared-snippet pointers from the 60-line call-tree cap so links to 4.9 never break
            shared_refs = list(dict.fromkeys(
                f"`{it.file_path}:{it.start_line}-{it.end_line}`"
                for it in items
                if (it.file_path, it.start_line, it.end_line) in shared_inlined_keys
            ))
            if shared_refs:
                parts.append(f"- 复用共享片段: {', '.join(shared_refs)} (见 4.9 节)")

            if chain_blocks[ci - 1]:
                parts.append("")
                parts.extend(chain_blocks[ci - 1])

        if unmatched_overflow:
            parts.append(f"\n- 其余 {len(unmatched_overflow)} 条外部未匹配接口（契约推演）: {', '.join(unmatched_overflow[:15])}" + (" 等" if len(unmatched_overflow) > 15 else ""))
        if shared_blocks:
            parts.append("\n### 4.9 跨链路共享后端片段 (被 2 条及以上链路复用，仅内联 1 次)")
            parts.extend(shared_blocks)
        if omitted:
            parts.append(f"\n// ... (另有 {omitted} 个深层代码片段已截断，可按需使用 read_code_lines 补读)")

        unread_index_keys: Set[Tuple[str, int, int]] = set()
        for items in chain_items:
            for it in items:
                ikey = (it.file_path, it.start_line, it.end_line)
                if ikey not in inlined_keys:
                    unread_index_keys.add(ikey)
        return "\n".join(parts), included_ranges, len(unread_index_keys), (truncated_bodies + omitted)

    def build_evidence_manifest(
        self,
        entry: ClientEntry,
        ui_rules: UIRules,
        network_calls: List[NetworkCall],
        backend_slices: List[BackendSlice],
        unresolved_api_imports: Dict[str, List[str]],
        observed_backend_files: Set[str],
    ) -> str:
        lines: List[str] = []
        fe_files = list(dict.fromkeys(r for r in [entry.component_path, *ui_rules.aggregated_components] if r))
        if fe_files:
            lines.append("- 前端组件:")
            for idx, rel in enumerate(fe_files):
                lc = self.client_index.line_count(rel)
                sym_str = ""
                if self.graph_store.is_indexed():
                    syms = self.graph_store.get_file_symbols(self._to_project_rel(rel), limit=10)
                    if syms:
                        sym_str = " | 符号: " + ", ".join(f"{s['name']}(L{s['start_line']}-{s['end_line']})" for s in syms)
                lines.append(f"  * [{'入口' if idx == 0 else '子组件'}] `{rel}` ({f'{lc} 行' if lc is not None else '未知行数'}{sym_str})")
            fe_seen = {r.replace("\\", "/") for r in fe_files}
            for sb in ui_rules.source_blocks:
                sb_rel = (sb.rel_path or "").replace("\\", "/")
                if sb_rel and sb_rel not in fe_seen and (lc := self.client_index.line_count(sb_rel)) is not None:
                    fe_seen.add(sb_rel)
                    lines.append(f"  * [{sb.title or '伴随文件'}] `{sb_rel}` ({lc} 行)")

        api_funcs: Dict[str, List[str]] = {}
        for nc in network_calls:
            if nc.api_file:
                api_funcs.setdefault(nc.api_file, [])
                if nc.callee_name and nc.callee_name not in api_funcs[nc.api_file]:
                    api_funcs[nc.api_file].append(nc.callee_name)
        for af, fns in unresolved_api_imports.items():
            api_funcs.setdefault(af, []).extend(fn for fn in fns if fn and fn not in api_funcs.get(af, []))
        if api_funcs:
            lines.append("- 前端 API 模块:")
            for af, fns in api_funcs.items():
                lc = self.client_index.line_count(af)
                fn_str = f" | 函数: {', '.join(fns[:8])}" if fns else ""
                lines.append(f"  * `{af}` ({f'{lc} 行' if lc is not None else '未知行数'}{fn_str})")

        be_files: Dict[str, List[str]] = {}
        for bs in backend_slices:
            if bs.matched:
                for item in bs.call_tree:
                    if fp := (item.file_path or "").strip():
                        be_files.setdefault(fp, [])
                        if item.name and item.name not in be_files[fp]:
                            be_files[fp].append(item.name)
        inlined = {fp: syms for fp, syms in be_files.items() if fp in observed_backend_files}
        index_only = {fp: syms for fp, syms in be_files.items() if fp not in observed_backend_files}
        if inlined:
            lines.append("- 后端已内联源码文件（可直接作为 code_anchor 引用）:")
            for fp, syms in inlined.items():
                lc = self.repo_index.line_count(fp)
                lines.append(f"  * `{fp}` ({f'{lc} 行' if lc is not None else '未知行数'} | 符号: {', '.join(syms[:6])})")
        if index_only:
            lines.append("- 后端关联索引文件（未内联正文，需先调 `read_code_lines`/`codegraph_explore` 再引用）:")
            for fp, syms in index_only.items():
                lc = self.repo_index.line_count(fp)
                lines.append(f"  * `{fp}` ({f'{lc} 行' if lc is not None else '未知行数'} | 符号: {', '.join(syms[:6])})")

        if ui_rules.permissions:
            lines.append(f"- 权限标识: {', '.join(f'`{p}`' for p in ui_rules.permissions[:15])}")
        return "\n".join(lines) if lines else "暂无关联文件索引"

    def _is_call_matched_in_slices(self, method: str, raw_path: str, backend_slices: List[BackendSlice]) -> bool:
        for s in backend_slices:
            if not s.matched:
                continue
            if self.normalizer.routes_match(
                raw_path or "",
                s.route_path or s.route_name or "",
                method_a=method,
                method_b=s.route_method,
            ):
                return True
        return False

    def format_locked_skeleton(self, network_calls: List[NetworkCall], backend_slices: List[BackendSlice]) -> str:
        lines: List[str] = []
        if network_calls:
            seen_eps: Set[str] = set()
            ep_lines: List[str] = []
            for c in network_calls:
                ep = f"{c.method} {c.path}"
                if ep.lower() not in seen_eps:
                    seen_eps.add(ep.lower())
                    is_m = self._is_call_matched_in_slices(c.method, c.path, backend_slices)
                    ep_lines.append(f"  * `{ep}` [{'源码实证' if is_m else '契约推演'}]")
            if ep_lines:
                lines.append("- 已锁定接口主键 (`api_contracts[].endpoint` 原样复用):")
                lines.extend(ep_lines[:15])
        seen_t: Set[str] = set()
        t_lines: List[str] = []
        for bs in backend_slices:
            for ts in bs.table_schemas:
                tn = (ts.table_name or "").strip()
                if tn and tn.lower() not in seen_t:
                    seen_t.add(tn.lower())
                    meta = ", ".join(filter(None, [f"entity={ts.entity_name}" if ts.entity_name else "", f"pk={ts.primary_key}" if ts.primary_key else "", f"anchor={ts.source_anchor}" if ts.source_anchor else ""]))
                    t_lines.append(f"  * `{tn}`{f' ({meta})' if meta else ''}")
        if t_lines:
            lines.append("- 已锁定物理表主键 (`table_schemas[].table_name` 原样复用):")
            lines.extend(t_lines[:12])
        return "\n".join(lines)

    @staticmethod
    def collect_dict_codes(ui_rules: UIRules) -> List[str]:
        seen: Set[str] = set()
        out: List[str] = []
        for raw in [*(f.dict_code for f in ui_rules.fields), *ui_rules.referenced_dict_codes]:
            code = (raw or "").strip()
            if code and code.upper() not in seen:
                seen.add(code.upper())
                out.append(code)
        return out

    def build_entry_context(self, entry: ClientEntry) -> EntryContext:
        ui_rules, calls, slices, anomalies, unresolved_apis = self.extract_and_slice(entry)
        client_snippets = "\n\n".join(ui_rules.raw_snippets) if ui_rules.raw_snippets else "无额外脚本片段"
        backend_text, included_ranges, unread_index_count, truncated_snippet_count = self._format_backend_slices_detailed(
            slices, network_calls=calls, ui_rules=ui_rules
        )
        manifest = self.build_evidence_manifest(entry, ui_rules, calls, slices, unresolved_apis, set(included_ranges.keys()))
        net_summary = "; ".join(f"{c.method} {c.path}" for c in calls) or "无显式网络调用"

        menu_code = str((entry.meta or {}).get("menu_code", "") or "")
        breadcrumb = self.catalog.resolve_menu_breadcrumb(entry.route_path, menu_code=menu_code, entry_title=entry.entry_title)
        known_roles = self.catalog.resolve_roles_for_entry(entry.route_path, menu_code=menu_code, menu_name=entry.entry_title)
        roles_text = self.catalog.format_roles_for_prompt(entry.route_path, menu_code=menu_code, menu_name=entry.entry_title)
        ref_dicts = self.collect_dict_codes(ui_rules)
        dict_text = self.catalog.format_for_prompt(ref_dicts) if ref_dicts else ""
        unresolved_dicts = [c for c in ref_dicts if not (self.catalog.get(c) and self.catalog.get(c).items)]

        prompt = USER_PROMPT_TEMPLATE.format(
            feature_title=entry.entry_title, menu_path=entry.route_path, component_path=entry.component_path,
            network_calls_summary=net_summary, evidence_manifest_text=manifest,
            client_snippets_text=client_snippets, backend_slice_text=backend_text,
        )
        if skel := self.format_locked_skeleton(calls, slices):
            prompt += f"\n\n【已锁定的确定性主键骨架 (禁止改名，仅补齐语义字段)】\n{skel}"
        if ui_rules.child_entry_refs:
            nav = "\n".join(f"- `{r.get('entry_title', '')}` (`{r.get('route_path', '')}`) -> `{r.get('component_path', '')}`" for r in ui_rules.child_entry_refs[:15])
            prompt += f"\n\n【嵌套独立子页面导航 (已独立建档，勿重复展开其内部细节)】\n{nav}"
        if breadcrumb:
            prompt += f"\n\n【菜单归属层级】\n- 完整菜单路径: `{breadcrumb}`"
        if roles_text:
            prompt += f"\n\n【参与者角色实证约束】\n{roles_text}"
        if dict_text:
            prompt += f"\n\n【业务字典上下文 (已解析枚举与来源标注)】\n{dict_text}"

        corpus = "\n\n".join(filter(None, [client_snippets, backend_text]))
        return EntryContext(
            entry=entry, ui_rules=ui_rules, network_calls=calls, backend_slices=slices,
            anomalies=anomalies, unresolved_api_imports=unresolved_apis, user_prompt=prompt,
            source_corpus=corpus, included_backend_ranges=included_ranges, dict_context_text=dict_text,
            unresolved_dict_codes=unresolved_dicts, referenced_dict_codes=ref_dicts,
            known_roles=known_roles, menu_breadcrumb=breadcrumb, menu_code=menu_code,
            net_summary=net_summary, supplemental_context=self.client_adapter.extract_verification_context(corpus),
            unread_index_count=unread_index_count, truncated_snippet_count=truncated_snippet_count,
        )

    def _select_representative_leaf(self, s: BackendSlice) -> Optional[Any]:
        """Select the most semantically representative executable method in a route slice using pure structural signals."""
        exec_items = [
            it for it in s.call_tree
            if it.depth > 0
            and not self._is_noise_call_item(it)
            and not self._is_xml_snippet(it.file_path, it.kind)
            and self._is_executable_kind(it.kind)
        ]
        if not exec_items:
            return None
        # Within the same source file, keep the shallowest entry method(s) to avoid picking deeper private helpers over the class's primary entry
        min_depth_by_file: Dict[str, int] = {}
        for it in exec_items:
            fp = (it.file_path or "").replace("\\", "/").lower()
            if fp not in min_depth_by_file or it.depth < min_depth_by_file[fp]:
                min_depth_by_file[fp] = it.depth
        exec_items = [
            it for it in exec_items
            if it.depth == min_depth_by_file.get((it.file_path or "").replace("\\", "/").lower(), it.depth)
        ]
        segs = [seg for seg in (s.route_path or s.route_name or "").split("/") if seg and not seg.startswith((":", "{", "$"))]
        raw_stems = [re.sub(r"\.[a-z0-9]+$", "", seg.lower()) for seg in segs[-2:]]
        stems: List[str] = []
        for seg in segs[-2:]:
            base = re.sub(r"\.[a-z0-9]+$", "", seg)
            if len(base) >= 3:
                stems.append(base.lower())
            for part in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z]|$)", base):
                if len(part) >= 4:
                    stems.append(part.lower())
        stems = list(dict.fromkeys(stems))

        def _score(it: Any) -> Tuple[int, int, int]:
            fname = os.path.splitext(os.path.basename(it.file_path or ""))[0].lower()
            mname = (it.name or "").lower()
            stem_score = 0
            for st in stems:
                if st in raw_stems and (st == mname or st in mname or st in fname):
                    stem_score = max(stem_score, 18)
                elif st in mname or st in fname:
                    stem_score = max(stem_score, 10)
            score = stem_score + min(it.depth, 4) * 5
            snip_len = len((it.code_snippet or "").strip())
            if 0 < snip_len < 120:
                score -= 10
            elif snip_len >= 120:
                score += min(12, snip_len // 50)
            return (score, min(it.depth, 4), snip_len)

        return max(exec_items, key=_score)

    @staticmethod
    def _compact_module_label(path: str) -> str:
        norm = (path or "").replace("\\", "/").strip().lstrip("./")
        if not norm:
            return ""
        parts = [p for p in norm.split("/") if p]
        return "/".join(parts[-2:]) if len(parts) >= 2 else parts[0]

    def compute_fact_clusters(
        self,
        ctx: EntryContext,
    ) -> Dict[Tuple[str, str], List[Tuple[BackendSlice, List[str]]]]:
        """Deterministically group backend slices by (frontend_callsite_file, backend_module_path)."""
        entry_fe_norm = (ctx.entry.component_path or "").replace("\\", "/").strip().lower()
        route_rows: List[Tuple[str, str, str, str, BackendSlice, List[str]]] = []
        for s in ctx.backend_slices:
            callsites = self._find_frontend_callsites(s, ctx.network_calls, ctx.ui_rules)
            first_fe = (
                callsites[0].split("`")[1].split(":")[0].replace("\\", "/")
                if (callsites and "`" in callsites[0])
                else (ctx.entry.component_path or "").replace("\\", "/")
            )
            ctrl_path = (
                (s.controller_file or "").replace("\\", "/").strip().lstrip("./")
                if (s.matched and s.controller_file)
                else "external"
            ) or "external"
            rpath = (s.route_path or s.route_name or "").strip()
            rmethod = (s.route_method or "").strip().upper()
            route_rows.append((first_fe, ctrl_path, rpath.lower(), rmethod, s, callsites))
        route_rows.sort(
            key=lambda item: (0 if item[0].lower() != entry_fe_norm else 1, item[0].lower(), item[1].lower(), item[2], item[3])
        )

        clusters: Dict[Tuple[str, str], List[Tuple[BackendSlice, List[str]]]] = {}
        for fe_f, ctrl_p, _, _, s, cs in route_rows:
            clusters.setdefault((fe_f, ctrl_p), []).append((s, cs))
        return clusters

    def build_lightweight_fact_index(self, ctx: EntryContext) -> str:
        """S0: 0-LLM lightweight fact index (~3k-8k chars) for progressive disclosure decomposition."""
        lines: List[str] = [
            f"## 页面骨架事实索引: {ctx.entry.entry_title} (`{ctx.entry.route_path}`)",
            f"- 入口文件: `{ctx.entry.component_path}`",
        ]
        if ctx.menu_breadcrumb:
            lines.append(f"- 菜单层级: `{ctx.menu_breadcrumb}`")

        fe_files = list(dict.fromkeys(
            r.replace("\\", "/") for r in [ctx.entry.component_path, *ctx.ui_rules.aggregated_components] if r
        ))
        for sb in ctx.ui_rules.source_blocks:
            rel = (sb.rel_path or "").replace("\\", "/")
            if rel and rel not in fe_files:
                fe_files.append(rel)
        if fe_files:
            lines.append("\n### 前端文件大纲")
            for idx, rel in enumerate(fe_files[:12]):
                lc = self.client_index.line_count(rel)
                sym_str = ""
                syms: List[Dict[str, Any]] = []
                if self.graph_store.is_indexed():
                    syms = self.graph_store.get_file_symbols(self._to_project_rel(rel), limit=12)
                    if syms:
                        sym_str = " | 符号: " + ", ".join(f"{s['name']}(L{s['start_line']}-{s['end_line']})" for s in syms)
                if lc is not None and lc >= 120:
                    fine_syms = [s for s in syms if (s["end_line"] - s["start_line"]) < int(lc * 0.8)]
                    if len(fine_syms) < 3:
                        if outline := self.client_adapter.extract_component_outline(self.client_root, rel):
                            sym_str += f" | {outline}"
                lines.append(f"- [{'主入口' if idx == 0 else '关联文件'}] `{rel}` ({f'{lc} 行' if lc is not None else '未知行数'}{sym_str})")

        if ctx.ui_rules.permissions:
            lines.append(f"\n### 权限标识\n- {', '.join(f'`{p}`' for p in ctx.ui_rules.permissions[:20])}")
        if ctx.referenced_dict_codes:
            lines.append(f"\n### 引用字典编码\n- {', '.join(f'`{d}`' for d in ctx.referenced_dict_codes[:20])}")

        lines.append("\n### 后端路由与确定性模块簇地图 (按前端调用组件 × 后端模块预聚簇)")
        entry_fe_norm = (ctx.entry.component_path or "").replace("\\", "/").strip().lower()
        clusters = self.compute_fact_clusters(ctx)

        r_idx = 0
        for (fe_f, ctrl_p), items in clusters.items():
            is_sub_comp = bool(fe_f and entry_fe_norm and fe_f.lower() != entry_fe_norm)
            if is_sub_comp and len(items) >= 3:
                tag = "独立子组件簇 · 单独成单元，不与主入口混装"
            elif len(items) > 6:
                tag = "大模块簇 · 请按交互闭环拆分为多个纯净单元"
            elif len(items) >= 2:
                tag = "独立模块原子簇 · 保持完整或仅与强调用闭环路由合并"
            else:
                tag = "单路由 · 按调用闭环归入关联单元"
            ctrl_label = self._compact_module_label(ctrl_p) or "external"
            lines.append(f"\n#### 簇: `{fe_f or 'entry'}` × `{ctrl_label}` ({len(items)} 路由 | {tag})")
            for s, callsites in items:
                r_idx += 1
                rw = "WRITE" if self._is_write_slice(s) else "READ"
                rpath = s.route_path or s.route_name
                cs_txt = f" | 前端: {', '.join(callsites)}" if callsites else ""
                if not s.matched:
                    lines.append(f"- R{r_idx:02d} | [{rw}|外部] `{s.route_method} {rpath}`{cs_txt}")
                    continue
                deepest = self._select_representative_leaf(s)
                leaf_txt = f" | 代表方法(d{deepest.depth}): {self._compact_module_label(deepest.file_path)}:{deepest.name}" if deepest else ""
                tables = list(dict.fromkeys((ts.table_name or "").strip() for ts in s.table_schemas if (ts.table_name or "").strip()))[:4]
                tbl_txt = f" | 表: {', '.join(tables)}" if tables else ""
                lines.append(
                    f"- R{r_idx:02d} | [{rw}] `{s.route_method} {rpath}` | 入口: {self._compact_module_label(s.controller_file)}:{s.controller_line}{leaf_txt}{tbl_txt}{cs_txt}"
                )
        return "\n".join(lines)

    def build_unit_context(
        self,
        ctx: EntryContext,
        *,
        unit_id: str,
        unit_name: str,
        route_paths: List[str],
        frontend_files: List[str],
        frontend_focus: str = "",
        shared_context: str = "",
        sibling_units_summary: str = "",
    ) -> EntryContext:
        """Build a self-contained EntryContext for one Behavior Unit with a dedicated 18K backend budget."""
        cleaned_targets = [raw_p.strip() for raw_p in route_paths if raw_p and raw_p.strip()]

        def _slice_matches(s: BackendSlice) -> bool:
            sp = (s.route_path or s.route_name or "").strip()
            sm = (s.route_method or "").strip().upper()
            return any(
                self.normalizer.routes_match(raw_t, sp, method_b=sm)
                or (s.route_name and self.normalizer.routes_match(raw_t, s.route_name, method_b=sm))
                for raw_t in cleaned_targets
            )

        unit_slices = [s for s in ctx.backend_slices if _slice_matches(s)]
        if not unit_slices:
            logger.warning(
                "[ContextBuilder] 单元 %s (%s) 路由过滤命中 0 条切片 (targets=%s)，回退为整页 %d 条切片。",
                unit_id, unit_name, cleaned_targets[:5], len(ctx.backend_slices),
            )
            unit_slices = list(ctx.backend_slices)

        unit_calls: List[NetworkCall] = [
            nc for nc in ctx.network_calls
            if any(
                self.normalizer.routes_match(
                    nc.path or "",
                    s.route_path or s.route_name or "",
                    method_a=nc.method,
                    method_b=s.route_method,
                )
                for s in unit_slices
            )
        ]

        wanted_fe = {f.replace("\\", "/").strip().lower() for f in frontend_files if f and f.strip()}
        entry_rel_l = (ctx.entry.component_path or "").replace("\\", "/").lower()
        wanted_dirs = {os.path.dirname(f) for f in wanted_fe if "/" in f}
        known_views = {
            r.replace("\\", "/").strip().lower()
            for r in [ctx.entry.component_path, *(ctx.ui_rules.aggregated_components or [])]
            if r
        }

        def _fe_selected(rel_path: str) -> bool:
            rl = (rel_path or "").replace("\\", "/").strip().lower()
            if not rl:
                return False
            if not wanted_fe:
                return True
            if rl in wanted_fe or any(rl.endswith("/" + w) or w.endswith("/" + rl) for w in wanted_fe):
                return True
            if os.path.dirname(rl) in wanted_dirs and rl not in known_views:
                return True
            return False

        unit_blocks = [sb for sb in ctx.ui_rules.source_blocks if _fe_selected(sb.rel_path)]
        unit_snips: List[str] = []
        for snip in ctx.ui_rules.raw_snippets:
            first_line = snip.splitlines()[0] if snip else ""
            m = re.search(r"\(([^()]+)\)", first_line)
            if m and _fe_selected(m.group(1)):
                unit_snips.append(snip)
        if not unit_snips:
            unit_blocks = [sb for sb in ctx.ui_rules.source_blocks if sb.rel_path.replace("\\", "/").lower() == entry_rel_l] or list(ctx.ui_rules.source_blocks)
            unit_snips = [
                snip for snip in ctx.ui_rules.raw_snippets
                if entry_rel_l and entry_rel_l in (snip.splitlines()[0].replace("\\", "/").lower() if snip else "")
            ] or list(ctx.ui_rules.raw_snippets)

        unit_ui_rules = ctx.ui_rules.model_copy(update={
            "raw_snippets": unit_snips,
            "source_blocks": unit_blocks,
        })

        unit_unresolved: Dict[str, List[str]] = {}
        if ctx.unresolved_api_imports:
            unit_fe_rels = list(dict.fromkeys(
                r.replace("\\", "/")
                for r in [*(sb.rel_path for sb in unit_blocks if sb.rel_path), *frontend_files]
                if r
            ))
            fe_chunks = [txt for rel in unit_fe_rels if (txt := self.client_index.read_text(rel))]
            if unit_snips:
                fe_chunks.extend(unit_snips)
            unit_fe_corpus = "\n".join(fe_chunks)
            unit_call_api_files = {
                (nc.api_file or "").replace("\\", "/").lstrip("./").lower()
                for nc in unit_calls
                if nc.api_file
            }
            for af, fns in ctx.unresolved_api_imports.items():
                af_norm = (af or "").replace("\\", "/").lstrip("./").lower()
                matched_fns = [
                    fn for fn in fns
                    if fn and (
                        (unit_fe_corpus and re.search(rf"(?<![A-Za-z0-9_$]){re.escape(fn)}(?![A-Za-z0-9_$])", unit_fe_corpus))
                        or (not unit_fe_corpus and af_norm in unit_call_api_files)
                    )
                ]
                if matched_fns:
                    unit_unresolved[af] = matched_fns

        unit_budget = self._estimate_dynamic_backend_budget(unit_slices, ceiling=32_000)
        backend_text, included_ranges, unread_index_count, truncated_snippet_count = self._format_backend_slices_detailed(
            unit_slices, network_calls=unit_calls, ui_rules=unit_ui_rules, max_slice_chars=unit_budget
        )
        manifest = self.build_evidence_manifest(
            ctx.entry, unit_ui_rules, unit_calls, unit_slices, unit_unresolved, set(included_ranges.keys())
        )
        client_snippets = "\n\n".join(unit_snips) if unit_snips else "无额外脚本片段"
        net_summary = "; ".join(f"{c.method} {c.path}" for c in unit_calls) or "; ".join(f"{s.route_method} {s.route_path}" for s in unit_slices) or "无显式网络调用"

        unit_anomalies = detect_anomalies(
            client_root=self.client_root, entry=ctx.entry, ui_rules=unit_ui_rules, network_calls=unit_calls,
            backend_slices=unit_slices, registered_routes=self.registered_routes,
            project_config=self.project_config, unresolved_api_imports=unit_unresolved, repo_index=self.client_index,
        )

        scope_banner_parts = [
            f"【渐进式披露 · 业务动作单元 {unit_id}：{unit_name}】",
            f"- 你只负责本单元归属的功能与接口：{net_summary}",
            "- **严禁**为其他单元归属的接口或功能编写子用例、业务规则或测试用例；仅针对本单元输出完整、精确、无幻觉的局部 SRS、规则与契约。",
            "- **子用例与规则凝练要求**：本单元仅产出 **1~3 个**高内聚子用例（同弹窗/同流程的查询、详情、提交或同组行操作请合理合并，禁止把单个简单按钮铺成独立长章节）；`business_rules` 按本单元各接口及深层业务逻辑的真实校验、状态流转、写库与异常分支如实提炼（不设条数压缩上限，严禁跳过任何写接口的深层业务实现），**严禁**编造仅描述“入口层接收参数并透传委派给下游模块，不含额外校验”的低价值规则，遇到委派层请直读下游核心实现。",
        ]
        if frontend_focus:
            scope_banner_parts.append(f"- 前端聚焦区域：{frontend_focus}（若本单元聚焦的前端代码段被截断，请优先调 `read_code_lines` 精读该区域，确保列表列/表单字段/弹窗文案 100% 源自源码）")
        if shared_context:
            scope_banner_parts.append(f"- 页面级共享状态与上下文：\n{shared_context}")
        if sibling_units_summary:
            scope_banner_parts.append(f"- 其他单元已负责范围（勿重复覆盖）：{sibling_units_summary}")

        prompt = "\n".join(scope_banner_parts) + "\n\n" + USER_PROMPT_TEMPLATE.format(
            feature_title=f"{ctx.entry.entry_title} — {unit_name}",
            menu_path=ctx.entry.route_path,
            component_path=ctx.entry.component_path,
            network_calls_summary=net_summary,
            evidence_manifest_text=manifest,
            client_snippets_text=client_snippets,
            backend_slice_text=backend_text,
        )
        if skel := self.format_locked_skeleton(unit_calls, unit_slices):
            prompt += f"\n\n【本单元已锁定的确定性主键骨架 (禁止改名，仅补齐语义字段)】\n{skel}"
        if ctx.menu_breadcrumb:
            prompt += f"\n\n【菜单归属层级】\n- 完整菜单路径: `{ctx.menu_breadcrumb}`"
        if ctx.known_roles:
            roles_text = self.catalog.format_roles_for_prompt(ctx.entry.route_path, menu_code=ctx.menu_code, menu_name=ctx.entry.entry_title)
            if roles_text:
                prompt += f"\n\n【参与者角色实证约束】\n{roles_text}"
        if ctx.dict_context_text:
            prompt += f"\n\n【业务字典上下文 (已解析枚举与来源标注)】\n{ctx.dict_context_text}"

        corpus = "\n\n".join(filter(None, [client_snippets, backend_text]))
        return EntryContext(
            entry=ctx.entry, ui_rules=unit_ui_rules, network_calls=unit_calls, backend_slices=unit_slices,
            anomalies=unit_anomalies, unresolved_api_imports=unit_unresolved, user_prompt=prompt,
            source_corpus=corpus, included_backend_ranges=included_ranges, dict_context_text=ctx.dict_context_text,
            unresolved_dict_codes=ctx.unresolved_dict_codes, referenced_dict_codes=ctx.referenced_dict_codes,
            known_roles=ctx.known_roles, menu_breadcrumb=ctx.menu_breadcrumb, menu_code=ctx.menu_code,
            net_summary=net_summary, supplemental_context=self.client_adapter.extract_verification_context(corpus),
            unread_index_count=unread_index_count, truncated_snippet_count=truncated_snippet_count,
        )

    def enrich_deterministic_appendix(self, asset: FeatureAsset, ctx: EntryContext) -> None:
        if ctx.ui_rules.permissions:
            if asset.access_control is None:
                asset.access_control = AccessControlSpec(roles_or_permissions=list(ctx.ui_rules.permissions))
            else:
                existing = set(asset.access_control.roles_or_permissions)
                asset.access_control.roles_or_permissions.extend(p for p in ctx.ui_rules.permissions if p not in existing)

        if ctx.network_calls:
            def _ek(ep: str) -> str:
                return " ".join((ep or "").split()).upper()

            by_ep = {_ek(c.endpoint): c for c in asset.api_contracts if _ek(c.endpoint)}
            for nc in ctx.network_calls:
                ep = f"{(nc.method or 'POST').upper()} {nc.path}".strip()
                ek = _ek(ep)
                if not ek:
                    continue
                is_m = self._is_call_matched_in_slices(nc.method, nc.path, ctx.backend_slices)
                gtype = "源码实证" if is_m else "契约推演"
                if ek in by_ep:
                    if is_m or not by_ep[ek].grounding_type.strip():
                        by_ep[ek].grounding_type = gtype
                else:
                    ac = ApiContractEntity(endpoint=ep, purpose=f"前端调用 {nc.callee_name}" if nc.callee_name else "关联业务接口", grounding_type=gtype)
                    by_ep[ek] = ac
                    asset.api_contracts.append(ac)

        if ctx.backend_slices:
            def _tk(name: str) -> str:
                return re.split(r"[（(\s]", (name or "").strip(), 1)[0].strip().lower()

            by_tbl = {_tk(t.table_name): t for t in asset.table_schemas if _tk(t.table_name)}
            for bs in ctx.backend_slices:
                for ts in bs.table_schemas:
                    tk = _tk(ts.table_name)
                    if not tk:
                        continue
                    if tk in by_tbl:
                        cur = by_tbl[tk]
                        cur.entity_name = cur.entity_name or ts.entity_name
                        cur.primary_key = cur.primary_key or ts.primary_key
                        cur.key_columns = cur.key_columns or list(ts.key_columns)
                        cur.source_anchor = cur.source_anchor or ts.source_anchor
                    else:
                        copy_ts = ts.model_copy(deep=True)
                        by_tbl[tk] = copy_ts
                        asset.table_schemas.append(copy_ts)
