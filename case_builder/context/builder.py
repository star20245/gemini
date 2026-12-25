"""Pure static project analysis, dual-channel slicing, anomaly detection, and PageFacts/UnitScope construction."""
from __future__ import annotations

import hashlib
import logging
import os
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from ..config import PipelineConfig, ProjectConfig, load_project_config
from ..entities import BehaviorUnitPlan
from ..frontend import (
    ClientAdapterRegistry,
    ClientEntry,
    IClientAdapter,
    NetworkCall,
    UIRules,
    detect_client_framework,
    has_client_manifest,
    resolve_client_root,
    resolve_project_root,
)
from ..utils import is_path_within, norm_rel_path
from ..workspace import BackendSlice, GraphStore, PathNormalizer, RepoIndex
from .catalog import DictCatalog, load_catalog
from .formatter import SliceFormatter
from .models import AnomalySignal, PageFacts, UnitScope
from .progressive import UnitProjector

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
    integrity_issues: Optional[List[str]] = None,
) -> List[AnomalySignal]:
    """Pure structural blind-spot detector (zero framework regexes in core)."""
    signals: List[AnomalySignal] = []
    if integrity_issues:
        preview = "; ".join(integrity_issues[:3])
        extra = f" (另有 {len(integrity_issues) - 3} 项)" if len(integrity_issues) > 3 else ""
        signals.append(AnomalySignal(
            code="ANOMALY_MANIFEST_DRIFT",
            severity="HIGH",
            message=f"入口清单与磁盘源码不一致: {preview}{extra}，请同步修正清单路径或行号。",
        ))
    comp_full = os.path.normpath(os.path.join(client_root, entry.component_path))
    in_sandbox = is_path_within(client_root, comp_full)
    content = ((repo_index.read_text(comp_full) if repo_index is not None else None) or "") if in_sandbox else ""
    if in_sandbox and not content and os.path.isfile(comp_full):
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

    if any(sb.truncated for sb in ui_rules.source_blocks):
        signals.append(AnomalySignal(
            code="ANOMALY_TRUNCATED_SOURCE", severity="LOW",
            message="部分前端源码切片已按预算截断，如涉及深层校验或状态分支请用 `read_code_lines` 定向补读。",
        ))
    return signals


class ContextBuilder:
    """Zero-LLM static analysis engine: discovers entries, slices backend via dual channels, and produces PageFacts."""

    NOISE_BACKEND_SYMBOLS = frozenset({"success", "fail"})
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
        manifest_path = self.project_config.project.manifest_path
        explicit_fw = (config.framework or self.project_config.project.framework or "").strip().lower() or None

        if explicit_fw == "manifest":
            self.framework = "manifest"
            cand_root = (
                resolve_client_root(self.project_root, eff_client_dir)
                if eff_client_dir
                else self.project_root
            )
            if (
                eff_client_dir
                and not has_client_manifest(cand_root, manifest_path=manifest_path)
                and has_client_manifest(self.project_root, manifest_path=manifest_path)
            ):
                logger.info(
                    "[ContextBuilder] manifest 模式下 `%s` 未发现清单，已回落锚定至工程根目录 %s",
                    cand_root,
                    self.project_root,
                )
                self.client_root = self.project_root
            else:
                self.client_root = cand_root
        elif explicit_fw:
            self.framework = explicit_fw
            self.client_root = resolve_client_root(self.project_root, eff_client_dir)
        elif not eff_client_dir and has_client_manifest(self.project_root, manifest_path=manifest_path):
            self.framework = "manifest"
            self.client_root = self.project_root
        else:
            self.client_root = resolve_client_root(self.project_root, eff_client_dir)
            self.framework = detect_client_framework(self.client_root, manifest_path=manifest_path)

        self.client_index = (
            self.repo_index
            if os.path.abspath(self.client_root) == os.path.abspath(self.project_root)
            else RepoIndex(self.client_root)
        )

        eff_inc = config.include_patterns if config.include_patterns is not None else self.project_config.project.include_patterns
        eff_exc = config.exclude_patterns if config.exclude_patterns is not None else self.project_config.project.exclude_patterns
        self.include_patterns = [p.strip() for p in (eff_inc or []) if p and p.strip()]
        self.exclude_patterns = [p.strip() for p in (eff_exc or []) if p and p.strip()]
        self.only_menu = config.only_menu
        self.include_standalone = config.include_standalone

        self.noise_backend_symbols = frozenset(set(self.NOISE_BACKEND_SYMBOLS) | set(self.project_config.backend_slicing.noise_methods))
        init_max_slice_chars = int(self.project_config.backend_slicing.max_prompt_slice_chars or self.DEFAULT_MAX_BACKEND_SLICE_CHARS)
        init_max_single_chars = int(self.project_config.backend_slicing.max_single_snippet_chars or self.DEFAULT_MAX_SINGLE_SNIPPET_CHARS)

        adapter = ClientAdapterRegistry.get(self.framework)
        if not self.project_config.is_empty():
            adapter = adapter.with_dialect_profile(self.project_config)
        self.client_adapter: IClientAdapter = adapter.with_repo_index(self.client_index)
        adapter_fp = self.client_adapter.content_fingerprint(self.client_root)
        if adapter_fp:
            self.profile_hash = hashlib.sha256(f"{self.profile_hash}:{adapter_fp}".encode("utf-8")).hexdigest()[:12]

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

        base_progressive = self.project_config.progressive
        prog_overrides = {
            k: getattr(config.progressive, k)
            for k in config.progressive.model_fields_set
        }
        self.progressive_policy = (
            base_progressive.model_copy(update=prog_overrides)
            if prog_overrides
            else base_progressive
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
        self.projector = UnitProjector(
            formatter=self.formatter,
            normalizer=self.normalizer,
            client_root=self.client_root,
            client_index=self.client_index,
            client_adapter=self.client_adapter,
            graph_store=self.graph_store,
            registered_routes=self.registered_routes,
            project_config=self.project_config,
            progressive_policy=self.progressive_policy,
            to_project_rel=self._to_project_rel,
            detect_anomalies_fn=detect_anomalies,
        )

    def _to_project_rel(self, client_rel: str) -> str:
        raw = norm_rel_path(client_rel)
        if not raw:
            return ""
        if os.path.abspath(self.client_root) != os.path.abspath(self.project_root):
            rel = os.path.relpath(os.path.join(self.client_root, raw), self.project_root).replace("\\", "/")
            return "" if rel.startswith("..") else norm_rel_path(rel)
        return raw

    def _to_client_rel(self, proj_rel: str) -> str:
        raw = norm_rel_path(proj_rel)
        if not raw:
            return ""
        if os.path.abspath(self.client_root) != os.path.abspath(self.project_root):
            rel = os.path.relpath(os.path.join(self.project_root, raw), self.client_root).replace("\\", "/")
            return raw if rel.startswith("..") else norm_rel_path(rel)
        return raw

    def scan_entries(self) -> List[ClientEntry]:
        entries = self.client_adapter.discover_entries(self.client_root, include_standalone=self.include_standalone)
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
        return entries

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

        integrity_issues = self.client_adapter.validate_entry_integrity(self.client_root, entry.component_path)
        anomalies = detect_anomalies(
            client_root=self.client_root, entry=entry, ui_rules=ui_rules, network_calls=network_calls,
            backend_slices=backend_slices, registered_routes=self.registered_routes,
            project_config=self.project_config, unresolved_api_imports=unresolved_api_imports,
            repo_index=self.client_index, integrity_issues=integrity_issues,
        )
        return ui_rules, network_calls, backend_slices, anomalies, unresolved_api_imports

    @staticmethod
    def collect_dict_codes(ui_rules: UIRules) -> List[str]:
        seen: Set[str] = set()
        out: List[str] = []
        for raw in ui_rules.referenced_dict_codes:
            code = (raw or "").strip()
            if code and code.upper() not in seen:
                seen.add(code.upper())
                out.append(code)
        return out

    def extract_page_facts(self, entry: ClientEntry) -> PageFacts:
        """Extract immutable whole-page static facts with pre-built route_index and action_index (zero Prompt assembly)."""
        ui_rules, calls, slices, anomalies, unresolved_apis = self.extract_and_slice(entry)
        net_summary = "; ".join(f"{c.method} {c.path}" for c in calls) or "无显式网络调用"
        menu_code = str((entry.meta or {}).get("menu_code", "") or "")
        breadcrumb = self.catalog.resolve_menu_breadcrumb(entry.route_path, menu_code=menu_code, entry_title=entry.entry_title)
        known_roles = self.catalog.resolve_roles_for_entry(entry.route_path, menu_code=menu_code, menu_name=entry.entry_title)
        roles_text = self.catalog.format_roles_for_prompt(entry.route_path, menu_code=menu_code, menu_name=entry.entry_title)
        ref_dicts = self.collect_dict_codes(ui_rules)
        dict_text = self.catalog.format_for_prompt(ref_dicts) if ref_dicts else ""
        unresolved_dicts = [c for c in ref_dicts if not (self.catalog.get(c) and self.catalog.get(c).items)]

        facts = PageFacts(
            entry=entry,
            ui_rules=ui_rules,
            network_calls=calls,
            backend_slices=slices,
            anomalies=anomalies,
            unresolved_api_imports=unresolved_apis,
            dict_context_text=dict_text,
            unresolved_dict_codes=unresolved_dicts,
            referenced_dict_codes=ref_dicts,
            known_roles=known_roles,
            roles_text=roles_text,
            menu_breadcrumb=breadcrumb,
            menu_code=menu_code,
            net_summary=net_summary,
            route_normalizer=self.normalizer,
        )
        facts.route_index = self.projector.build_route_index(facts)
        facts.action_index = self.projector.build_action_index(facts)
        return facts

    def project_unit(
        self,
        facts: PageFacts,
        unit_plan: Optional[BehaviorUnitPlan] = None,
        *,
        is_unit_scoped: bool = False,
        shared_context: str = "",
        sibling_summary: str = "",
    ) -> UnitScope:
        """Statelessly project `PageFacts` into a full-page or unit-scoped `UnitScope`."""
        return self.projector.project_unit(
            facts,
            unit_plan,
            is_unit_scoped=is_unit_scoped,
            shared_context=shared_context,
            sibling_summary=sibling_summary,
        )
