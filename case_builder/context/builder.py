"""Static project analysis, dual-channel slicing, anomaly detection, and prompt context assembly."""
from __future__ import annotations

import inspect
import logging
import os
import re
import subprocess
from typing import Any, Dict, List, Optional, Set, Tuple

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
from ..llm.entities import AccessControlSpec, ApiContractEntity, FeatureAsset
from ..workspace import BackendSlice, GraphStore, PathNormalizer, RepoIndex
from .catalog import DictCatalog, load_catalog
from .formatter import (
    SliceFormatter,
    is_executable_kind,
    is_write_slice,
    is_xml_snippet,
)
from .models import AnomalySignal, EntryContext, USER_PROMPT_TEMPLATE
from .progressive import ProgressiveProjector

logger = logging.getLogger(__name__)

_NETWORK_HINT_RE = re.compile(r"/api/|request\s*\(|axios\b|fetch\s*\(|invoke\s*\(|dispatch\s*\(", re.I)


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
        init_max_slice_chars = int(self.project_config.backend_slicing.max_prompt_slice_chars or self.DEFAULT_MAX_BACKEND_SLICE_CHARS)
        init_max_single_chars = int(self.project_config.backend_slicing.max_single_snippet_chars or self.DEFAULT_MAX_SINGLE_SNIPPET_CHARS)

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

        self.formatter = SliceFormatter(
            normalizer=self.normalizer,
            repo_index=self.repo_index,
            client_index=self.client_index,
            graph_store=self.graph_store,
            noise_backend_symbols=self.noise_backend_symbols,
            max_backend_slice_chars=init_max_slice_chars,
            max_single_snippet_chars=init_max_single_chars,
            to_project_rel=self._to_project_rel,
        )
        self.progressive = ProgressiveProjector(
            formatter=self.formatter,
            normalizer=self.normalizer,
            client_root=self.client_root,
            client_index=self.client_index,
            graph_store=self.graph_store,
            client_adapter=self.client_adapter,
            catalog=self.catalog,
            registered_routes=self.registered_routes,
            project_config=self.project_config,
            policy=config.progressive,
            to_project_rel=self._to_project_rel,
            detect_anomalies_fn=detect_anomalies,
        )

    @property
    def max_backend_slice_chars(self) -> int:
        return self.formatter.max_backend_slice_chars

    @max_backend_slice_chars.setter
    def max_backend_slice_chars(self, value: int) -> None:
        self.formatter.max_backend_slice_chars = int(value)

    @property
    def max_single_snippet_chars(self) -> int:
        return self.formatter.max_single_snippet_chars

    @max_single_snippet_chars.setter
    def max_single_snippet_chars(self, value: int) -> None:
        self.formatter.max_single_snippet_chars = int(value)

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

    # --- Thin Facade delegations to SliceFormatter & ProgressiveProjector ---
    @staticmethod
    def _is_write_slice(s: BackendSlice) -> bool:
        return is_write_slice(s)

    @staticmethod
    def _is_xml_snippet(fp: str, kind: str) -> bool:
        return is_xml_snippet(fp, kind)

    @staticmethod
    def _is_executable_kind(kind: str) -> bool:
        return is_executable_kind(kind)

    def _is_noise_call_item(self, item: Any) -> bool:
        return self.formatter.is_noise_call_item(item)

    def _find_frontend_callsites(
        self, bs: BackendSlice, network_calls: Optional[List[NetworkCall]], ui_rules: Optional[UIRules],
    ) -> List[str]:
        return self.formatter.find_frontend_callsites(bs, network_calls, ui_rules)

    def _format_backend_slices_detailed(
        self, slices: List[BackendSlice], *, network_calls: Optional[List[NetworkCall]] = None,
        ui_rules: Optional[UIRules] = None, max_slice_chars: Optional[int] = None,
    ) -> Tuple[str, Dict[str, Optional[List[Tuple[int, int]]]], int, int]:
        return self.formatter.format_backend_slices_detailed(
            slices, network_calls=network_calls, ui_rules=ui_rules, max_slice_chars=max_slice_chars,
        )

    def format_backend_slices_with_ranges(
        self, slices: List[BackendSlice], *, network_calls: Optional[List[NetworkCall]] = None,
        ui_rules: Optional[UIRules] = None, max_slice_chars: Optional[int] = None,
    ) -> Tuple[str, Dict[str, Optional[List[Tuple[int, int]]]]]:
        return self.formatter.format_backend_slices_with_ranges(
            slices, network_calls=network_calls, ui_rules=ui_rules, max_slice_chars=max_slice_chars,
        )

    def build_evidence_manifest(
        self, entry: ClientEntry, ui_rules: UIRules, network_calls: List[NetworkCall],
        backend_slices: List[BackendSlice], unresolved_api_imports: Dict[str, List[str]],
        observed_backend_files: Set[str],
    ) -> str:
        return self.formatter.build_evidence_manifest(
            entry, ui_rules, network_calls, backend_slices, unresolved_api_imports, observed_backend_files,
        )

    def _is_call_matched_in_slices(self, method: str, raw_path: str, backend_slices: List[BackendSlice]) -> bool:
        return self.formatter.is_call_matched_in_slices(method, raw_path, backend_slices)

    def format_locked_skeleton(self, network_calls: List[NetworkCall], backend_slices: List[BackendSlice]) -> str:
        return self.formatter.format_locked_skeleton(network_calls, backend_slices)

    def _select_representative_leaf(self, s: BackendSlice) -> Optional[Any]:
        return self.progressive.select_representative_leaf(s)

    @staticmethod
    def _compact_module_label(path: str) -> str:
        return ProgressiveProjector.compact_module_label(path)

    def compute_fact_clusters(
        self, ctx: EntryContext,
    ) -> Dict[Tuple[str, str], List[Tuple[BackendSlice, List[str]]]]:
        return self.progressive.compute_fact_clusters(ctx)

    def build_lightweight_fact_index(self, ctx: EntryContext) -> str:
        return self.progressive.build_lightweight_fact_index(ctx)

    def _estimate_dynamic_backend_budget(self, slices: List[BackendSlice], *, ceiling: Optional[int] = None) -> int:
        return self.progressive.estimate_dynamic_backend_budget(slices, ceiling=ceiling)

    def build_unit_context(
        self, ctx: EntryContext, *, unit_id: str, unit_name: str, route_paths: List[str],
        frontend_files: List[str], frontend_focus: str = "", shared_context: str = "",
        sibling_units_summary: str = "", allow_full_fallback: bool = False,
    ) -> EntryContext:
        return self.progressive.build_unit_context(
            ctx, unit_id=unit_id, unit_name=unit_name, route_paths=route_paths,
            frontend_files=frontend_files, frontend_focus=frontend_focus, shared_context=shared_context,
            sibling_units_summary=sibling_units_summary, allow_full_fallback=allow_full_fallback,
        )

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
        backend_text, included_ranges, unread_index_count, truncated_snippet_count = self.formatter.format_backend_slices_detailed(
            slices, network_calls=calls, ui_rules=ui_rules
        )
        manifest = self.formatter.build_evidence_manifest(entry, ui_rules, calls, slices, unresolved_apis, set(included_ranges.keys()))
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
        if skel := self.formatter.format_locked_skeleton(calls, slices):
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
                is_m = self.formatter.is_call_matched_in_slices(nc.method, nc.path, ctx.backend_slices)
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
