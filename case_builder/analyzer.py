import hashlib
import inspect
import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .agent.anomaly_detector import AnomalyDetector, AnomalySignal
from .client.base import ClientEntry, IClientAdapter, NetworkCall, UIRules
from .client.registry import ClientAdapterRegistry
from .config import PipelineConfig
from .graph.graph_slicer import BackendSlice, GraphSlicer
from .knowledge import (
    DictCatalog,
    IDictProvider,
    SnapshotDictProvider,
    StaticRepoDictProvider,
)
from .knowledge.sql_mapping import DiscoveryResult, discover_dictionary_mappings
from .languages import CLIENT_CODE_EXTS, fence_language_for_path
from .model.entities import (
    AccessControlSpec,
    ApiContractEntity,
    FeatureAsset,
    FieldDictionaryEntity,
    TableSchemaEntity,
)
from .normalizer.path_normalizer import PathNormalizer
from .profile import load_project_profile
from .repo_index import RepoIndex
from .utils import DEFAULT_IGNORE_DIRS

logger = logging.getLogger(__name__)


class ProjectAnalyzer:
    """
    纯本地、零 LLM、无副作用的工程静态分析内核：
    负责根目录探测、项目方言加载、客户端入口发现、网络调用与后端切片提取、
    字典目录装载及确定性 SRS 骨架格式化/合并。
    同时被 PipelineOrchestrator（运行期）与 AuditRunner（离线体检）共享复用。
    """

    NOISE_BACKEND_SYMBOLS = frozenset({
        "success", "fail", "getNamespace", "getSqlMapClientTemplate"
    })
    DEFAULT_MAX_BACKEND_SLICE_CHARS = 18000
    DEFAULT_MAX_SINGLE_SNIPPET_CHARS = 4000

    def __init__(
        self,
        project_root: str = ".",
        client_dir: Optional[str] = None,
        framework: Optional[str] = None,
        auto_index: bool = False,
        include_standalone: bool = False,
        dict_file: Optional[str] = None,
        context_file: Optional[str] = None,
        dict_provider: Optional[IDictProvider] = None,
        include_patterns: Optional[List[str]] = None,
        exclude_patterns: Optional[List[str]] = None,
        only_menu: bool = False,
        changed_since: Optional[str] = None,
        noise_backend_symbols: Optional[List[str]] = None,
        profile_path: Optional[str] = None,
        sql_dictionary_result: Optional[DiscoveryResult] = None,
        config: Optional[PipelineConfig] = None,
        repo_index: Optional[RepoIndex] = None,
    ):
        if config is not None:
            project_root = config.project_root if project_root == "." else project_root
            client_dir = client_dir if client_dir is not None else config.client_dir
            framework = framework if framework is not None else config.framework
            auto_index = auto_index or config.auto_index
            include_standalone = include_standalone or config.include_standalone
            dict_file = dict_file if dict_file is not None else config.dict_file
            context_file = context_file if context_file is not None else config.context_file
            include_patterns = include_patterns if include_patterns is not None else config.include_patterns
            exclude_patterns = exclude_patterns if exclude_patterns is not None else config.exclude_patterns
            only_menu = only_menu or config.only_menu
            changed_since = changed_since if changed_since is not None else config.changed_since
            noise_backend_symbols = noise_backend_symbols if noise_backend_symbols is not None else config.noise_backend_symbols
            profile_path = profile_path if profile_path is not None else config.profile_path
        raw_abs_root = os.path.abspath(project_root)
        self.project_root = raw_abs_root if sql_dictionary_result is not None else self.resolve_project_root(raw_abs_root)
        self.repo_index = (
            repo_index
            if (repo_index is not None and os.path.abspath(repo_index.root) == os.path.abspath(self.project_root))
            else RepoIndex(self.project_root)
        )
        self.dialect_profile, self.profile_source_path = load_project_profile(
            self.project_root, explicit_path=profile_path, raw_root=raw_abs_root
        )
        self.profile_hash = (
            ""
            if (self.dialect_profile is None or self.dialect_profile.is_empty())
            else hashlib.sha256(self.dialect_profile.model_dump_json().encode("utf-8")).hexdigest()[:12]
        )
        eff_client_dir = client_dir or self.dialect_profile.project.client_dir
        self.client_root = self.resolve_client_root(self.project_root, eff_client_dir)
        self.client_index = (
            self.repo_index
            if os.path.abspath(self.client_root) == os.path.abspath(self.project_root)
            else RepoIndex(self.client_root)
        )
        self.framework = (
            framework
            or self.dialect_profile.project.framework
            or self.detect_client_framework(self.client_root)
        )
        self.include_standalone = include_standalone
        self.dict_file = dict_file
        self.context_file = context_file

        eff_include = include_patterns if include_patterns is not None else self.dialect_profile.project.include_patterns
        eff_exclude = exclude_patterns if exclude_patterns is not None else self.dialect_profile.project.exclude_patterns
        self.include_patterns = [p.strip() for p in (eff_include or []) if p and p.strip()]
        self.exclude_patterns = [p.strip() for p in (eff_exclude or []) if p and p.strip()]
        self.only_menu = only_menu
        self.changed_since = (changed_since or "").strip() or None

        profile_noise = set(self.dialect_profile.backend_slicing.noise_methods or [])
        if noise_backend_symbols is not None:
            self.noise_backend_symbols = frozenset(set(noise_backend_symbols) | profile_noise)
        else:
            self.noise_backend_symbols = frozenset(set(self.NOISE_BACKEND_SYMBOLS) | profile_noise)

        self.max_backend_slice_chars = int(
            self.dialect_profile.backend_slicing.max_prompt_slice_chars or self.DEFAULT_MAX_BACKEND_SLICE_CHARS
        )
        self.max_single_snippet_chars = int(
            self.dialect_profile.backend_slicing.max_single_snippet_chars or self.DEFAULT_MAX_SINGLE_SNIPPET_CHARS
        )

        self.client_adapter = self._make_client_adapter()
        self.normalizer = PathNormalizer.from_project(
            self.project_root,
            self.client_root,
            extra_prefixes=self.dialect_profile.routing.gateway_prefixes,
            extra_context_paths=self.dialect_profile.routing.context_paths,
            extra_strip_suffixes=self.dialect_profile.routing.strip_suffixes,
            repo_index=self.repo_index,
        )
        self.slicer = GraphSlicer(
            self.project_root,
            auto_index=auto_index,
            dialect_profile=self.dialect_profile,
            repo_index=self.repo_index,
        )
        self.registered_routes = self.slicer.get_all_routes()

        self.sql_dictionary_revision = ""
        self.sql_dictionary_report = None
        if dict_provider is not None:
            self.dict_catalog = dict_provider.load(self.project_root)
        else:
            if sql_dictionary_result is None:
                sql_dictionary_result = discover_dictionary_mappings(self.project_root, repo_index=self.repo_index)
            self.dict_catalog = DictCatalog()
            static = StaticRepoDictProvider(repo_index=self.repo_index)
            self.dict_catalog.merge_from(static.load(self.project_root))
            if sql_dictionary_result is not None and (
                sql_dictionary_result.accepted or sql_dictionary_result.status in ("verified", "partial", "unconfirmed")
            ):
                self.dict_catalog.merge_from(sql_dictionary_result.catalog)
                self.sql_dictionary_report = sql_dictionary_result.model_dump(exclude={"catalog"})
                # Bind resume to both the evidence and the accepted column roles.
                state = sql_dictionary_result.model_dump(include={"fingerprint", "accepted"})
                self.sql_dictionary_revision = hashlib.sha256(
                    json.dumps(state, ensure_ascii=False, sort_keys=True).encode("utf-8")
                ).hexdigest()
                logger.info("SQL 字典映射 %s，已确认 %d 张表，拒绝 %d 张表",
                            sql_dictionary_result.status, len(sql_dictionary_result.accepted),
                            len(sql_dictionary_result.rejected))
            snapshots = SnapshotDictProvider(dict_file=dict_file, context_file=context_file)
            self.dict_catalog.merge_from(snapshots.load(self.project_root))

    @staticmethod
    def resolve_project_root(raw_root: str) -> str:
        """若传入外层工作区目录，按工程优先级向下探测实际工程根目录 (.codegraph.db > pom/go.mod/pyproject > package.json)"""
        root_markers = (".codegraph/codegraph.db", "pom.xml", "build.gradle", "go.mod", "pyproject.toml", "package.json", ".casebuilder/facts.json")
        if any(os.path.isfile(os.path.join(raw_root, marker)) for marker in root_markers):
            return raw_root
        if os.path.isdir(raw_root) and any(f.lower().endswith(".sql") for f in os.listdir(raw_root) if os.path.isfile(os.path.join(raw_root, f))):
            return raw_root
        if os.path.isdir(raw_root):
            candidates = []
            for item in sorted(os.listdir(raw_root)):
                if item.startswith("."):
                    continue
                sub = os.path.join(raw_root, item)
                if not os.path.isdir(sub):
                    continue
                score = 0
                if os.path.isfile(os.path.join(sub, ".codegraph", "codegraph.db")):
                    score += 100
                elif os.path.isdir(os.path.join(sub, ".codegraph")):
                    score += 60
                if any(os.path.isfile(os.path.join(sub, f)) for f in ("pom.xml", "build.gradle", "go.mod", "pyproject.toml")):
                    score += 40
                if os.path.isfile(os.path.join(sub, "package.json")):
                    score += 10
                if score > 0:
                    candidates.append((-score, item, sub))
            if candidates:
                candidates.sort()
                return candidates[0][2]
        return raw_root

    @staticmethod
    def _has_client_sources(dir_path: str) -> bool:
        if not os.path.isdir(dir_path):
            return False
        for root, dirs, files in os.walk(dir_path):
            dirs[:] = [d for d in dirs if d not in DEFAULT_IGNORE_DIRS and not d.startswith(".")]
            for fn in files:
                if fn.lower().endswith(CLIENT_CODE_EXTS) and not fn.lower().endswith(".html"):
                    return True
        return False

    @staticmethod
    def _count_client_sources(cand_dir: str, excluded_abs: Set[str]) -> int:
        src_sub = os.path.join(cand_dir, "src")
        scan_root = src_sub if os.path.isdir(src_sub) else cand_dir
        count = 0
        for root, dirs, files in os.walk(scan_root):
            dirs[:] = [
                d for d in dirs
                if d not in DEFAULT_IGNORE_DIRS
                and not d.startswith(".")
                and os.path.abspath(os.path.join(root, d)) not in excluded_abs
            ]
            for fn in files:
                low = fn.lower()
                if low.endswith(CLIENT_CODE_EXTS) and not low.endswith(".html"):
                    count += 1
        return count

    @classmethod
    def resolve_client_root(cls, project_root: str, client_dir: Optional[str]) -> str:
        if client_dir:
            path = os.path.join(project_root, client_dir) if not os.path.isabs(client_dir) else client_dir
            if os.path.isdir(path):
                return path

        root_abs = os.path.abspath(project_root)
        candidates: List[str] = []
        seen_abs: Set[str] = set()

        def _add_candidate(path: str) -> None:
            ap = os.path.abspath(path)
            if ap not in seen_abs and os.path.isdir(ap):
                seen_abs.add(ap)
                candidates.append(path)

        if os.path.isdir(project_root):
            for item in sorted(os.listdir(project_root)):
                sub = os.path.join(project_root, item)
                if os.path.isdir(sub) and item.endswith(("-vue", "-web", "-frontend", "-ui", "-client")):
                    if os.path.isdir(os.path.join(sub, "src")):
                        _add_candidate(sub)

        for candidate in ("vue", "frontend", "client", "web", "ui", "src/client"):
            p = os.path.join(project_root, candidate)
            if os.path.isdir(p):
                _add_candidate(p)

        has_root_pkg = os.path.isfile(os.path.join(project_root, "package.json"))
        if has_root_pkg or cls._has_client_sources(os.path.join(project_root, "src")):
            _add_candidate(project_root)

        if not candidates:
            return project_root
        if len(candidates) == 1:
            return candidates[0]

        scored: List[Tuple[int, int, int, str, str]] = []
        for cand in candidates:
            c_abs = os.path.abspath(cand)
            excluded = seen_abs - {c_abs}
            file_count = cls._count_client_sources(cand, excluded)
            is_not_root = 0 if c_abs == root_abs else 1
            rel = os.path.relpath(c_abs, root_abs).replace("\\", "/")
            scored.append((-file_count, is_not_root, len(rel), rel, cand))

        scored.sort()
        chosen = scored[0][4]
        logger.info(
            "[ClientDetect] 发现多个前端候选目录 %s，按源码文件数择优选择: %s",
            [(s[3], -s[0]) for s in scored],
            os.path.relpath(os.path.abspath(chosen), root_abs).replace("\\", "/"),
        )
        return chosen

    @staticmethod
    def detect_client_framework(client_root: str) -> str:
        """极简二元探测：判定前端目录是否为 Vue，否则统一归入通用适配器。"""
        pkg_path = os.path.join(client_root, "package.json")
        if os.path.isfile(pkg_path):
            try:
                with open(pkg_path, "r", encoding="utf-8", errors="ignore") as f:
                    pkg = json.load(f)
                deps: Dict[str, Any] = {}
                for sec in ("dependencies", "devDependencies", "peerDependencies"):
                    if isinstance(pkg.get(sec), dict):
                        deps.update(pkg[sec])
                dep_names = {str(k).lower() for k in deps.keys()}
                if any(d in ("vue", "nuxt", "nuxt3") or d.startswith("@vue/") for d in dep_names):
                    return "vue"
                if any(
                    d in ("react", "react-dom", "next", "svelte", "@angular/core", "preact", "solid-js")
                    for d in dep_names
                ):
                    return "generic"
            except Exception:
                pass

        src_dir = os.path.join(client_root, "src")
        scan_root = src_dir if os.path.isdir(src_dir) else client_root
        has_vue = False
        has_other_client = False
        scanned = 0
        if os.path.isdir(scan_root):
            for root, dirs, files in os.walk(scan_root):
                dirs[:] = [d for d in dirs if d not in DEFAULT_IGNORE_DIRS and not d.startswith(".")]
                for fn in files:
                    scanned += 1
                    low = fn.lower()
                    if low.endswith(".vue"):
                        has_vue = True
                        break
                    if low.endswith(CLIENT_CODE_EXTS) and not low.endswith(".html"):
                        has_other_client = True
                    if scanned >= 200:
                        break
                if has_vue or scanned >= 200:
                    break

        if has_vue:
            return "vue"
        if has_other_client:
            return "generic"
        return "generic"

    def _make_client_adapter(self) -> IClientAdapter:
        """获取客户端适配器实例；当存在项目方言配置或共享索引时返回隔离实例避免污染全局单例"""
        base_adapter = ClientAdapterRegistry.get(self.framework)
        adapter = base_adapter
        if self.dialect_profile and not self.dialect_profile.is_empty():
            adapter = adapter.with_dialect_profile(self.dialect_profile)
        return adapter.with_repo_index(self.client_index)

    def scan_entries(self) -> List[ClientEntry]:
        """扫描并返回所有业务功能入口/菜单 (支持 --include / --exclude / --only-menu / --changed-since 过滤)"""
        sig = inspect.signature(self.client_adapter.discover_entries)
        if "include_standalone" in sig.parameters:
            entries = self.client_adapter.discover_entries(self.client_root, include_standalone=self.include_standalone)
        else:
            entries = self.client_adapter.discover_entries(self.client_root)

        if self.include_patterns:
            entries = [
                e for e in entries
                if any(p in e.route_path or p in e.entry_title for p in self.include_patterns)
            ]
        if self.exclude_patterns:
            entries = [
                e for e in entries
                if not any(p in e.route_path or p in e.entry_title for p in self.exclude_patterns)
            ]
        if self.only_menu:
            if not self.dict_catalog.menus:
                logger.warning("[Analyzer] 已指定 --only-menu，但当前未从 SQL 或 --context-file 解析到任何系统菜单节点，返回空列表。")
                return []
            entries = [
                e for e in entries
                if self.dict_catalog.match_menu_node(
                    e.route_path,
                    menu_code=str((e.meta or {}).get("menu_code", "") or ""),
                    entry_title=e.entry_title,
                ) is not None
            ]
        if self.changed_since:
            entries = self.filter_entries_by_git_changes(entries, self.changed_since)
        return entries

    def get_git_changed_files(self, git_ref: str, run_fn: Optional[Any] = None) -> Set[str]:
        """获取相对指定 git_ref（及未提交工作区）变更的相对路径集合（保留 porcelain 前导空格并对齐 git 根目录）"""
        runner = run_fn or subprocess.run
        changed: Set[str] = set()
        git_root = self.project_root
        try:
            top = runner(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=self.project_root, capture_output=True, text=True, timeout=10,
            )
            if top.returncode == 0 and (top.stdout or "").strip():
                git_root = os.path.abspath(top.stdout.strip())
        except Exception:
            pass

        def _add_git_path(rel_to_git: str) -> None:
            norm = (rel_to_git or "").strip().strip('"').replace("\\", "/").lstrip("./")
            if not norm:
                return
            changed.add(norm)
            try:
                abs_p = os.path.abspath(os.path.join(git_root, norm.replace("/", os.sep)))
                rel_proj = os.path.relpath(abs_p, self.project_root).replace("\\", "/")
                if not rel_proj.startswith(".."):
                    changed.add(rel_proj.lstrip("./"))
            except Exception:
                pass

        for cmd in (
            ["git", "diff", "--name-only", git_ref],
            ["git", "status", "--porcelain"],
        ):
            try:
                proc = runner(
                    cmd, cwd=self.project_root, capture_output=True, text=True, timeout=15,
                )
                if proc.returncode != 0:
                    continue
                for line in (proc.stdout or "").splitlines():
                    raw = line.rstrip("\r\n")
                    if not raw.strip():
                        continue
                    if cmd[1] == "status":
                        s = raw[3:].strip() if len(raw) > 3 else ""
                        if " -> " in s:
                            s = s.split(" -> ", 1)[1].strip()
                    else:
                        s = raw.strip()
                    _add_git_path(s)
            except Exception:
                continue
        return changed

    def filter_entries_by_git_changes(self, entries: List[ClientEntry], git_ref: str) -> List[ClientEntry]:
        """结合前端组件/子组件/API 文件及后端调用链切片，筛选受 Git 代码变更影响的功能入口"""
        changed_files = self.get_git_changed_files(git_ref)
        if not changed_files:
            logger.info("[Analyzer] 相对 `%s` 未检测到变更文件。", git_ref)
            return []

        client_prefix = os.path.relpath(self.client_root, self.project_root).replace("\\", "/")
        client_prefix = "" if client_prefix in (".", "") else client_prefix.strip("/") + "/"

        def _norm_client_path(rel: str) -> Set[str]:
            r = (rel or "").replace("\\", "/").lstrip("./")
            return {r, f"{client_prefix}{r}"} if client_prefix else {r}

        ui_d = getattr(self.dialect_profile, "ui_extraction", None) if self.dialect_profile else None
        extra_cfgs = [c for c in (getattr(ui_d, "field_config_files", None) or []) if c]
        affected: List[ClientEntry] = []
        for entry in entries:
            entry_files: Set[str] = set()
            entry_files.update(_norm_client_path(entry.component_path))
            for c in entry.consumed_components:
                entry_files.update(_norm_client_path(c))
            comp_dir = os.path.dirname(entry.component_path)
            for extra in extra_cfgs:
                entry_files.update(_norm_client_path(os.path.join(comp_dir, extra)))
            try:
                ui_rules = self.client_adapter.extract_ui_rules(self.client_root, entry.component_path)
                for c in ui_rules.aggregated_components:
                    entry_files.update(_norm_client_path(c))
                for sb in getattr(ui_rules, "source_blocks", None) or []:
                    if sb.rel_path:
                        entry_files.update(_norm_client_path(sb.rel_path))
                calls = self.client_adapter.extract_network_calls(self.client_root, entry.component_path)
                for call in calls:
                    if call.api_file:
                        entry_files.update(_norm_client_path(call.api_file))
                    bs = self.match_and_slice_call(call.path, call.method, fallback_external=False)
                    if bs:
                        if bs.controller_file:
                            entry_files.add(bs.controller_file.replace("\\", "/"))
                        for node in bs.call_tree:
                            if node.file_path:
                                entry_files.add(node.file_path.replace("\\", "/"))
                if self.slicer.is_indexed():
                    fe_proj = [
                        self._to_project_rel(r)
                        for r in [entry.component_path, *list(entry.consumed_components or [])]
                        if r
                    ]
                    for tgt in self.slicer.discover_cross_tier_targets(fe_proj, max_fe_depth=4):
                        if tgt.get("source_file"):
                            entry_files.add(tgt["source_file"].replace("\\", "/"))
                        bs = self._slice_cross_tier_target(tgt)
                        if bs:
                            if bs.controller_file:
                                entry_files.add(bs.controller_file.replace("\\", "/"))
                            for node in bs.call_tree:
                                if node.file_path:
                                    entry_files.add(node.file_path.replace("\\", "/"))
            except Exception:
                pass

            if any(
                cf in entry_files or any(cf.endswith("/" + ef) or ef.endswith("/" + cf) for ef in entry_files if ef)
                for cf in changed_files
            ):
                affected.append(entry)

        logger.info("[Analyzer] 增量变更筛选 (`%s`): 变更文件 %s 个 -> 受影响入口 %s/%s 个", git_ref, len(changed_files), len(affected), len(entries))
        return affected

    def _to_project_rel(self, client_rel: str) -> str:
        """将相对 client_root 的路径转为相对 project_root 的 POSIX 路径。"""
        raw = (client_rel or "").replace("\\", "/").lstrip("./")
        if not raw:
            return ""
        if os.path.abspath(self.client_root) != os.path.abspath(self.project_root):
            rel = os.path.relpath(os.path.join(self.client_root, raw), self.project_root).replace("\\", "/")
            return "" if rel.startswith("..") else rel.lstrip("./")
        return raw

    def _to_client_rel(self, proj_rel: str) -> str:
        """将相对 project_root 的路径转为相对 client_root 的 POSIX 路径。"""
        raw = (proj_rel or "").replace("\\", "/").lstrip("./")
        if not raw:
            return ""
        if os.path.abspath(self.client_root) != os.path.abspath(self.project_root):
            rel = os.path.relpath(os.path.join(self.project_root, raw), self.client_root).replace("\\", "/")
            return raw if rel.startswith("..") else rel.lstrip("./")
        return raw

    def _slice_cross_tier_target(
        self,
        tgt: Dict[str, Any],
        route_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Optional[BackendSlice]:
        """将 CodeGraph 跨层边命中的目标节点（route 或函数符号）统一转为后端调用树切片。"""
        if tgt.get("target_kind") == "route":
            rmap = route_by_id if route_by_id is not None else {
                r["id"]: r for r in self.registered_routes if r.get("id")
            }
            rdict = rmap.get(tgt["target_id"]) or {
                "id": tgt["target_id"],
                "name": tgt.get("target_name") or f"{tgt.get('method', 'POST')} {tgt.get('path', '')}".strip(),
                "method": tgt.get("method") or "POST",
                "path": tgt.get("path") or tgt.get("target_name") or "",
                "file_path": tgt.get("target_file") or "",
                "start_line": tgt.get("target_start_line") or 0,
                "language": tgt.get("target_language") or "",
            }
            return self.slicer.slice_by_route(rdict, max_depth=4)
        return self.slicer.slice_by_symbol(tgt, max_depth=3)

    def match_and_slice_call(
        self, raw_path: str, http_method: str, fallback_external: bool = True
    ) -> Optional[BackendSlice]:
        matched_route = self.normalizer.find_best_route_match(
            raw_path=raw_path,
            http_method=http_method,
            registered_routes=self.registered_routes,
        )
        if matched_route:
            return self.slicer.slice_by_route(matched_route, max_depth=4)

        if fallback_external:
            return self.slicer.create_external_slice(raw_path, http_method)
        return None

    def extract_and_slice(
        self,
        entry: ClientEntry,
        memory_store: Optional[Any] = None,
        *,
        fact_store: Optional[Any] = None,
        model_provider: Optional[Any] = None,
    ) -> Tuple[UIRules, List[NetworkCall], List[BackendSlice], List[AnomalySignal], Dict[str, List[str]]]:
        """确定性提取单入口 UI 规则、网络调用、后端切片与异常信号（可选融合实证事实库与单文件 API 解析）"""
        adapter = self.client_adapter
        ui_rules = adapter.extract_ui_rules(self.client_root, entry.component_path)
        if self.dict_catalog.dictionaries:
            matched_codes = self._match_catalog_dicts_in_components(
                [
                    entry.component_path,
                    *ui_rules.aggregated_components,
                    *(sb.rel_path for sb in (getattr(ui_rules, "source_blocks", None) or []) if sb.rel_path),
                ]
            )
            existing_upper = {c.upper() for c in ui_rules.referenced_dict_codes}
            for code in matched_codes:
                if code.upper() not in existing_upper:
                    existing_upper.add(code.upper())
                    ui_rules.referenced_dict_codes.append(code)
        network_calls, unresolved_api_imports = adapter.extract_network_calls_with_unresolved(
            self.client_root, entry.component_path
        )

        store = fact_store if fact_store is not None else memory_store
        if store is not None and unresolved_api_imports:
            from .facts.store import VerifiedFactStore
            from .knowledge.api_mapping import discover_api_file_mappings

            seen_call_keys = {f"{c.method.upper()}:{c.path}" for c in network_calls}
            for api_rel, funcs in list(unresolved_api_imports.items()):
                mem_calls = store.lookup_api_mappings(api_rel, funcs)
                resolved_names = set()
                for mc in mem_calls:
                    if mc.callee_name:
                        resolved_names.add(mc.callee_name)
                    ckey = f"{mc.method.upper()}:{mc.path}"
                    if ckey not in seen_call_keys:
                        seen_call_keys.add(ckey)
                        network_calls.append(mc)
                remaining = [fn for fn in funcs if fn not in resolved_names]
                if remaining and model_provider is not None and isinstance(store, VerifiedFactStore):
                    disc = discover_api_file_mappings(
                        self.project_root,
                        self.client_root,
                        api_rel,
                        remaining,
                        fact_store=store,
                        model_provider=model_provider,
                        registered_routes=self.registered_routes,
                        normalizer=self.normalizer,
                    )
                    for af in disc.accepted:
                        if af.func_name:
                            resolved_names.add(af.func_name)
                        ckey = f"{af.method.upper()}:{af.path}"
                        if ckey not in seen_call_keys:
                            seen_call_keys.add(ckey)
                            network_calls.append(
                                NetworkCall(
                                    method=af.method.upper(),
                                    path=af.path,
                                    callee_name=af.func_name,
                                    api_file=af.api_file,
                                    source="memory",
                                )
                            )
                    remaining = [fn for fn in funcs if fn not in resolved_names]
                if not remaining:
                    unresolved_api_imports.pop(api_rel, None)
                else:
                    unresolved_api_imports[api_rel] = remaining

        backend_slices: List[BackendSlice] = []
        seen_slice_keys = set()
        if network_calls:
            for call in network_calls:
                bslice = self.match_and_slice_call(call.path, call.method)
                if bslice is None:
                    continue
                skey = bslice.route_id or f"{call.method}:{call.path}"
                if skey not in seen_slice_keys:
                    seen_slice_keys.add(skey)
                    backend_slices.append(bslice)
        else:
            bslice = self.match_and_slice_call(entry.route_path, "GET", fallback_external=False)
            if bslice:
                backend_slices.append(bslice)

        # 消费 CodeGraph 合成的跨层调用边 (`tier = 'client→server'`)，框架无关地补齐 Tauri IPC / HTTP / Socket / Event 后端切片
        if self.slicer.is_indexed():
            fe_proj_files = list(dict.fromkeys(
                pr for pr in (
                    self._to_project_rel(rel)
                    for rel in [entry.component_path, *list(ui_rules.aggregated_components or [])]
                )
                if pr
            ))
            cross_targets = self.slicer.discover_cross_tier_targets(fe_proj_files, max_fe_depth=4)
            if cross_targets:
                route_by_id = {r["id"]: r for r in self.registered_routes if r.get("id")}
                matched_ctrl_locs = {
                    (s.controller_file, s.controller_line)
                    for s in backend_slices
                    if s.matched and s.controller_file
                }
                seen_call_keys = {f"{c.method.upper()}:{c.path}" for c in network_calls}
                resolved_src_by_file: Dict[str, Tuple[Set[str], Set[int]]] = {}

                for tgt in cross_targets:
                    src_file = tgt.get("source_file") or ""
                    if src_file:
                        sym_set, line_set = resolved_src_by_file.setdefault(src_file, (set(), set()))
                        if tgt.get("source_symbol"):
                            sym_set.add(tgt["source_symbol"])
                        if tgt.get("source_line"):
                            line_set.add(int(tgt["source_line"]))

                    bslice = self._slice_cross_tier_target(tgt, route_by_id=route_by_id)
                    if bslice is None:
                        continue

                    skey = bslice.route_id or f"{tgt['method']}:{tgt['path']}"
                    ctrl_loc = (bslice.controller_file, bslice.controller_line)
                    is_dup_slice = (
                        skey in seen_slice_keys
                        or (bool(bslice.controller_file) and ctrl_loc in matched_ctrl_locs)
                    )
                    if not is_dup_slice:
                        # 若先前 HTTP 正则路径产生了同端点的未命中兜底切片，用已命中的跨层切片替代
                        ep_key = f"{bslice.route_method.upper()}:{bslice.route_path}"
                        backend_slices = [
                            s for s in backend_slices
                            if s.matched or f"{s.route_method.upper()}:{s.route_path}" != ep_key
                        ]
                        seen_slice_keys.add(skey)
                        if bslice.controller_file:
                            matched_ctrl_locs.add(ctrl_loc)
                        backend_slices.append(bslice)

                    ckey = f"{tgt['method'].upper()}:{tgt['path']}"
                    if ckey not in seen_call_keys:
                        seen_call_keys.add(ckey)
                        network_calls.append(
                            NetworkCall(
                                method=tgt["method"].upper(),
                                path=tgt["path"],
                                callee_name=tgt.get("source_symbol") or tgt.get("target_name") or "cross_tier",
                                api_file=self._to_client_rel(src_file) if src_file else entry.component_path,
                                source="codegraph",
                            )
                        )

                # 按实际产生跨层边的源文件与行号覆盖范围，以及纯类型符号过滤，精准消解 unresolved_api_imports
                if unresolved_api_imports:
                    for api_rel, funcs in list(unresolved_api_imports.items()):
                        api_proj = self._to_project_rel(api_rel)
                        resolved_names: Set[str] = self.slicer.get_non_callable_symbol_names(api_proj)
                        if api_proj in resolved_src_by_file:
                            src_syms, src_lines = resolved_src_by_file[api_proj]
                            covering_syms = self.slicer.get_covering_symbol_names(api_proj, src_lines)
                            resolved_names |= src_syms | covering_syms
                        if not resolved_names:
                            continue
                        remaining = [fn for fn in funcs if fn not in resolved_names]
                        if not remaining:
                            unresolved_api_imports.pop(api_rel, None)
                        else:
                            unresolved_api_imports[api_rel] = remaining

        anomalies = AnomalyDetector.inspect(
            client_root=self.client_root,
            entry=entry,
            ui_rules=ui_rules,
            network_calls=network_calls,
            backend_slices=backend_slices,
            registered_routes=self.registered_routes,
            dialect_profile=self.dialect_profile,
            unresolved_api_imports=unresolved_api_imports,
            repo_index=self.client_index,
        )
        return ui_rules, network_calls, backend_slices, anomalies, unresolved_api_imports

    @staticmethod
    def format_backend_slices_with_ranges(
        slices: List[BackendSlice],
        noise_symbols: Optional[frozenset] = None,
        max_total_chars: int = DEFAULT_MAX_BACKEND_SLICE_CHARS,
        max_single_chars: int = DEFAULT_MAX_SINGLE_SNIPPET_CHARS,
        repo_index: Optional[Any] = None,
    ) -> Tuple[str, Dict[str, Optional[List[Tuple[int, int]]]]]:
        if not slices:
            return "未关联或未检测到后端调用切片。", {}

        noise_set = noise_symbols if noise_symbols is not None else ProjectAnalyzer.NOISE_BACKEND_SYMBOLS
        summary_entries: List[Tuple[str, Any]] = []
        unique_snippets: Dict[Tuple[str, int, int], Tuple[int, str, str, str]] = {}
        included_ranges: Dict[str, Optional[List[Tuple[int, int]]]] = {}

        for s in slices:
            if not s.matched:
                summary_entries.append(("raw", s.markdown_context.strip()))
                continue
            summary_entries.append(("raw", f"- 接口端点: `{s.route_name}` (入口: `{s.controller_file}:{s.controller_line}`)"))
            if s.notes:
                summary_entries.append(("raw", f"  * {s.notes}"))
            if s.controller_file and not s.call_tree:
                included_ranges[s.controller_file] = None
            for item in s.call_tree:
                if item.name in noise_set:
                    continue
                fl = item.file_path.lower()
                if item.kind == "method" and (
                    "/dto/" in fl or "/vo/" in fl or "/model/" in fl
                    or fl.endswith(("dto.java", "dtos.java", "vo.java", "vos.java"))
                    or (len(item.name) > 3 and item.name.startswith(("get", "set")) and item.name[3].isupper())
                ):
                    continue
                summary_entries.append(("item", item))
                key = (item.file_path, item.start_line, item.end_line)
                if item.code_snippet and key not in unique_snippets:
                    unique_snippets[key] = (item.depth, item.kind, item.name, item.code_snippet)

        snippet_blocks: List[str] = []
        inlined_keys: Set[Tuple[str, int, int]] = set()
        if unique_snippets:
            # 合并同文件间距 <= 30 行的相邻片段，消除切片之间的行号黑洞
            merged_candidates: Dict[Tuple[str, int, int], Tuple[int, str, str, str, Set[Tuple[str, int, int]]]] = {}
            by_file: Dict[str, List[Tuple[Tuple[str, int, int], Tuple[int, str, str, str]]]] = {}
            for k, v in sorted(unique_snippets.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2])):
                by_file.setdefault(k[0], []).append((k, v))

            file_lines_cache: Dict[str, Optional[List[str]]] = {}
            for fpath, flist in by_file.items():
                for k, (depth, kind, name, code) in flist:
                    sline, eline = k[1], k[2]
                    merged = False
                    if repo_index is not None and sline > 0 and eline >= sline:
                        prev_match = None
                        for mk in merged_candidates:
                            if mk[0] == fpath and mk[1] > 0 and 0 < sline - mk[2] - 1 <= 30:
                                prev_match = mk
                        if prev_match is not None:
                            if fpath not in file_lines_cache:
                                file_lines_cache[fpath] = repo_index.read_lines(fpath)
                            flines = file_lines_cache[fpath]
                            if flines and eline <= len(flines):
                                new_end = max(prev_match[2], eline)
                                mcode = "\n".join(flines[prev_match[1] - 1:new_end]).strip()
                                if len(mcode) <= max_single_chars:
                                    p_depth, p_kind, p_name, _p_code, p_orig = merged_candidates.pop(prev_match)
                                    m_name = p_name if name in p_name else f"{p_name}, {name}"
                                    merged_candidates[(fpath, prev_match[1], new_end)] = (
                                        min(p_depth, depth), p_kind, m_name, mcode, p_orig | {k}
                                    )
                                    merged = True
                    if not merged:
                        merged_candidates[k] = (depth, kind, name, code, {k})

            def _snippet_priority(kv):
                (fpath, _sl, _el), (depth, kind, _name, _code, _orig) = kv
                is_xml = fpath.endswith(".xml") or kind == "xml_mapper"
                if not is_xml and depth <= 1:
                    return (depth, 0, fpath)
                if is_xml:
                    return (2, 0, fpath)
                return (3, depth, fpath)

            ordered = sorted(merged_candidates.items(), key=_snippet_priority)
            used_chars = 0
            omitted = 0
            for (fpath, sline, eline), (_depth, kind, name, code, orig_keys) in ordered:
                lang = fence_language_for_path(fpath)
                trimmed_code = code
                kept_end = eline
                if len(trimmed_code) > max_single_chars:
                    cut = trimmed_code[:max_single_chars]
                    nl_pos = cut.rfind("\n")
                    if nl_pos > 0:
                        cut = cut[:nl_pos]
                    kept_lines = max(1, len(cut.splitlines()))
                    trimmed_code = (
                        cut
                        + "\n// ... (单文件切片已截断，可按需使用 read_code_lines 补读)"
                    )
                    if sline > 0:
                        kept_end = min(eline, sline + kept_lines - 1) if eline >= sline else sline + kept_lines - 1
                block = f"#### `{name}` ({fpath}:{sline}-{eline})\n```{lang}\n{trimmed_code}\n```"
                if used_chars + len(block) > max_total_chars and used_chars > 0:
                    omitted += 1
                    continue
                snippet_blocks.append(block)
                inlined_keys.update(orig_keys)
                if sline > 0 and kept_end >= sline:
                    cur_list = included_ranges.get(fpath)
                    if fpath not in included_ranges:
                        included_ranges[fpath] = [(sline, kept_end)]
                    elif cur_list is not None:
                        cur_list.append((sline, kept_end))
                else:
                    included_ranges[fpath] = None
                used_chars += len(block)
            if omitted > 0:
                snippet_blocks.append(f"\n// ... (另有 {omitted} 个深层代码片段已截断，可按需使用 read_code_lines 补读)")

        summary_lines: List[str] = []
        for etype, payload in summary_entries:
            if etype == "raw":
                summary_lines.append(payload)
            else:
                item = payload
                indent = "  " * (item.depth + 1)
                ikey = (item.file_path, item.start_line, item.end_line)
                if ikey in inlined_keys:
                    summary_lines.append(
                        f"{indent}* [深度 {item.depth} | 已内联源码] `{item.kind}` **{item.name}** (`{item.file_path}:{item.start_line}-{item.end_line}`)"
                    )
                else:
                    summary_lines.append(
                        f"{indent}* [深度 {item.depth} | 仅索引·未内联源码·严禁直接引用] `{item.kind}` **{item.name}** (`{item.file_path}`，需先调 `read_code_lines` 查证)"
                    )

        parts = ["### 3.1 后端接口与调用树概览", "\n".join(summary_lines[:80])]
        if len(summary_lines) > 80:
            parts.append(f"... (调用树概览共 {len(summary_lines)} 项，其余已省略)")
        if snippet_blocks:
            parts.append("\n### 3.2 后端源码切片 (已去重并按深度受控裁剪)")
            parts.extend(snippet_blocks)

        return "\n".join(parts), included_ranges

    @staticmethod
    def format_backend_slices_with_files(
        slices: List[BackendSlice],
        noise_symbols: Optional[frozenset] = None,
        max_total_chars: int = DEFAULT_MAX_BACKEND_SLICE_CHARS,
        max_single_chars: int = DEFAULT_MAX_SINGLE_SNIPPET_CHARS,
    ) -> Tuple[str, Set[str]]:
        text, included_ranges = ProjectAnalyzer.format_backend_slices_with_ranges(
            slices,
            noise_symbols=noise_symbols,
            max_total_chars=max_total_chars,
            max_single_chars=max_single_chars,
        )
        return text, set(included_ranges.keys())

    def format_backend_slices(self, slices: List[BackendSlice]) -> str:
        text, _included = self.format_backend_slices_with_files(
            slices,
            noise_symbols=self.noise_backend_symbols,
            max_total_chars=self.max_backend_slice_chars,
            max_single_chars=self.max_single_snippet_chars,
        )
        return text

    def build_evidence_manifest(
        self,
        entry: ClientEntry,
        ui_rules: UIRules,
        network_calls: List[NetworkCall],
        backend_slices: List[BackendSlice],
        unresolved_api_imports: Optional[Dict[str, List[str]]] = None,
        observed_backend_files: Optional[Set[str]] = None,
    ) -> str:
        """构建紧凑的证据地图（文件清单、行数、关键符号与权限标识），替代冗长的正则规则摘要。"""
        def _line_cnt(base_dir: str, rel_path: str) -> Optional[int]:
            if not rel_path:
                return None
            full = os.path.join(base_dir, rel_path.replace("/", os.sep))
            if not os.path.isfile(full):
                return None
            try:
                with open(full, "r", encoding="utf-8", errors="ignore") as f:
                    return sum(1 for _ in f)
            except OSError:
                return None

        lines: List[str] = []
        fe_files: List[str] = []
        for rel in [entry.component_path, *list(ui_rules.aggregated_components or [])]:
            if rel and rel not in fe_files:
                fe_files.append(rel)
        if fe_files:
            lines.append("- 前端组件:")
            for idx, rel in enumerate(fe_files):
                tag = "入口" if idx == 0 else "子组件"
                lc = _line_cnt(self.client_root, rel)
                lc_str = f"{lc} 行" if lc is not None else "未知行数"
                sym_str = ""
                if getattr(self, "slicer", None) is not None and self.slicer.is_indexed():
                    proj_rel = (
                        os.path.relpath(os.path.join(self.client_root, rel), self.project_root).replace("\\", "/")
                        if os.path.abspath(self.client_root) != os.path.abspath(self.project_root)
                        else rel.replace("\\", "/")
                    )
                    syms = self.slicer.get_file_symbols(proj_rel, limit=12)
                    if syms:
                        sym_str = " | 符号: " + ", ".join(
                            f"{s['name']}(L{s['start_line']}-{s['end_line']})" for s in syms[:10]
                        )
                lines.append(f"  * [{tag}] `{rel}` ({lc_str}{sym_str})")
            fe_seen = {r.replace("\\", "/") for r in fe_files}
            for sb in getattr(ui_rules, "source_blocks", None) or []:
                sb_rel = (sb.rel_path or "").replace("\\", "/")
                if sb_rel and sb_rel not in fe_seen:
                    fe_seen.add(sb_rel)
                    lc = _line_cnt(self.client_root, sb_rel)
                    if lc is not None:
                        tag = sb.title or "伴随文件"
                        lines.append(f"  * [{tag}] `{sb_rel}` ({lc} 行)")
            ui_d = getattr(self.dialect_profile, "ui_extraction", None) if self.dialect_profile else None
            comp_dir = os.path.dirname(entry.component_path or "")
            for cfg in (getattr(ui_d, "field_config_files", None) or []):
                cfg_rel = os.path.join(comp_dir, cfg).replace("\\", "/") if comp_dir else cfg
                if cfg_rel not in fe_seen:
                    fe_seen.add(cfg_rel)
                    lc = _line_cnt(self.client_root, cfg_rel)
                    if lc is not None:
                        lines.append(f"  * [同级配置] `{cfg_rel}` ({lc} 行)")

        api_funcs: Dict[str, List[str]] = {}
        for nc in network_calls:
            if nc.api_file:
                api_funcs.setdefault(nc.api_file, [])
                if nc.callee_name and nc.callee_name not in api_funcs[nc.api_file]:
                    api_funcs[nc.api_file].append(nc.callee_name)
        for af, fns in (unresolved_api_imports or {}).items():
            api_funcs.setdefault(af, [])
            for fn in (fns or []):
                if fn and fn not in api_funcs[af]:
                    api_funcs[af].append(fn)
        if api_funcs:
            lines.append("- 前端 API 模块:")
            for af, fns in api_funcs.items():
                lc = _line_cnt(self.client_root, af)
                lc_str = f"{lc} 行" if lc is not None else "未知行数"
                fn_str = f" | 函数: {', '.join(fns[:8])}" if fns else ""
                lines.append(f"  * `{af}` ({lc_str}{fn_str})")

        be_files: Dict[str, List[str]] = {}
        for bs in backend_slices:
            if not bs.matched:
                continue
            for item in bs.call_tree:
                fp = (item.file_path or "").strip()
                if not fp:
                    continue
                be_files.setdefault(fp, [])
                if item.name and item.name not in be_files[fp]:
                    be_files[fp].append(item.name)
        if be_files:
            if observed_backend_files is not None:
                inlined_be = {fp: syms for fp, syms in be_files.items() if fp in observed_backend_files}
                index_only_be = {fp: syms for fp, syms in be_files.items() if fp not in observed_backend_files}
                if inlined_be:
                    lines.append("- 后端已内联源码文件（可直接作为 code_anchor 引用）:")
                    for fp, syms in inlined_be.items():
                        lc = _line_cnt(self.project_root, fp)
                        lc_str = f"{lc} 行" if lc is not None else "未知行数"
                        sym_str = f" | 符号: {', '.join(syms[:6])}" if syms else ""
                        lines.append(f"  * `{fp}` ({lc_str}{sym_str})")
                if index_only_be:
                    lines.append("- 后端关联索引文件（未内联正文，严禁直接作为 code_anchor 引用；如需引用规则请先调 read_code_lines/codegraph_explore 查证）:")
                    for fp, syms in index_only_be.items():
                        lc = _line_cnt(self.project_root, fp)
                        lc_str = f"{lc} 行" if lc is not None else "未知行数"
                        sym_str = f" | 符号: {', '.join(syms[:6])}" if syms else ""
                        lines.append(f"  * `{fp}` ({lc_str}{sym_str})")
            else:
                lines.append("- 后端切片文件:")
                for fp, syms in be_files.items():
                    lc = _line_cnt(self.project_root, fp)
                    lc_str = f"{lc} 行" if lc is not None else "未知行数"
                    sym_str = f" | 符号: {', '.join(syms[:6])}" if syms else ""
                    lines.append(f"  * `{fp}` ({lc_str}{sym_str})")

        if ui_rules.permissions:
            lines.append(f"- 权限标识: {', '.join(f'`{p}`' for p in ui_rules.permissions[:15])}")

        if not lines:
            return "暂无关联文件索引"
        lines.append("> 以上文件均可按需使用 `read_code_lines` / `codegraph_explore` 精读；下方仅内联核心源码切片。")
        return "\n".join(lines)

    @staticmethod
    def format_locked_skeleton(
        network_calls: List[NetworkCall],
        backend_slices: List[BackendSlice],
    ) -> str:
        """构造确定性主键骨架提示，锁定 endpoint 与物理表名，让 LLM 聚焦语义槽位补全"""
        lines: List[str] = []
        if network_calls:
            matched_map = {f"{s.route_method} {s.route_path}": s.matched for s in backend_slices}
            seen_eps: Set[str] = set()
            ep_lines: List[str] = []
            for c in network_calls:
                ep = f"{c.method} {c.path}"
                if ep.lower() in seen_eps:
                    continue
                seen_eps.add(ep.lower())
                is_matched = matched_map.get(ep, any(s.matched and c.path in s.route_path for s in backend_slices))
                gtype = "源码实证" if is_matched else "契约推演"
                src_val = getattr(c, "source", "static")
                src_tag = (
                    ", 来源=实证记忆" if src_val == "memory"
                    else (", 来源=CodeGraph跨层图谱" if src_val == "codegraph" else "")
                )
                ep_lines.append(f"  * `{ep}` [{gtype}{src_tag}]")
            if ep_lines:
                lines.append("- 已锁定接口主键 (`api_contracts[].endpoint` 请原样复用，仅补齐用途/入参/响应/异常处理):")
                lines.extend(ep_lines[:15])

        seen_tables: Set[str] = set()
        tbl_lines: List[str] = []
        for bs in backend_slices:
            for raw_ts in bs.table_schemas:
                ts = raw_ts if isinstance(raw_ts, TableSchemaEntity) else TableSchemaEntity.model_validate(raw_ts)
                tname = (ts.table_name or "").strip()
                if not tname or tname.lower() in seen_tables:
                    continue
                seen_tables.add(tname.lower())
                meta_parts = []
                if ts.entity_name:
                    meta_parts.append(f"entity={ts.entity_name}")
                if ts.primary_key:
                    meta_parts.append(f"pk={ts.primary_key}")
                if ts.source_anchor:
                    meta_parts.append(f"anchor={ts.source_anchor}")
                suffix = f" ({', '.join(meta_parts)})" if meta_parts else ""
                tbl_lines.append(f"  * `{tname}`{suffix}")
        if tbl_lines:
            lines.append("- 已锁定物理表主键 (`table_schemas[].table_name` 请原样复用，严禁加括号注释，仅补齐约束与业务语义):")
            lines.extend(tbl_lines[:12])

        return "\n".join(lines)

    def _match_catalog_dicts_in_components(self, component_paths: List[str]) -> List[str]:
        """反向词元匹配：用已验真/已加载 DictCatalog 的 dict_code 集合反向扫描入口及子组件源码。"""
        chunks: List[str] = []
        seen_paths: Set[str] = set()
        for rel in component_paths:
            if not rel or rel in seen_paths:
                continue
            seen_paths.add(rel)
            full_p = os.path.join(self.client_root, rel)
            if os.path.isfile(full_p):
                try:
                    with open(full_p, "r", encoding="utf-8", errors="ignore") as f:
                        chunks.append(f.read())
                except OSError:
                    pass
        if not chunks:
            return []
        joined = "\n".join(chunks)
        matched: List[str] = []
        for code in self.dict_catalog.dictionaries:
            if not code or len(code) < 2 or code.isdigit():
                continue
            if re.search(rf"(?<![A-Za-z0-9_$]){re.escape(code)}(?![A-Za-z0-9_$])", joined):
                matched.append(code)
        return matched

    @staticmethod
    def collect_dict_codes(ui_rules: UIRules) -> List[str]:
        seen = set()
        codes: List[str] = []
        for f in ui_rules.fields:
            code = (f.dict_code or "").strip()
            if code and code.upper() not in seen:
                seen.add(code.upper())
                codes.append(code)
        for raw_code in getattr(ui_rules, "referenced_dict_codes", []) or []:
            code = (raw_code or "").strip()
            if code and code.upper() not in seen:
                seen.add(code.upper())
                codes.append(code)
        return codes

    @classmethod
    def enrich_deterministic_appendix(
        cls,
        asset: FeatureAsset,
        ui_rules: UIRules,
        dict_catalog: Optional[DictCatalog] = None,
        *,
        network_calls: Optional[List[NetworkCall]] = None,
        backend_slices: Optional[List[BackendSlice]] = None,
    ) -> None:
        """Critic 通过后装配确定性权限标签、接口主键与库表骨架，不覆盖模型已生成的语义说明"""
        if ui_rules.permissions:
            if asset.access_control is None:
                asset.access_control = AccessControlSpec(roles_or_permissions=list(ui_rules.permissions))
            else:
                existing_perms = set(asset.access_control.roles_or_permissions)
                for p in ui_rules.permissions:
                    if p not in existing_perms:
                        asset.access_control.roles_or_permissions.append(p)

        if network_calls:
            def _ep_key(ep: str) -> str:
                return " ".join((ep or "").split()).upper()

            matched_map = {
                f"{s.route_method.upper()} {s.route_path}".upper(): s.matched
                for s in (backend_slices or [])
            }
            by_ep: Dict[str, ApiContractEntity] = {}
            for c in asset.api_contracts:
                ek = _ep_key(c.endpoint)
                if ek and ek not in by_ep:
                    by_ep[ek] = c
            for nc in network_calls:
                ep = f"{(nc.method or 'POST').upper()} {nc.path}".strip()
                ek = _ep_key(ep)
                if not ek:
                    continue
                is_matched = matched_map.get(
                    ek,
                    any(s.matched and nc.path and nc.path in s.route_path for s in (backend_slices or [])),
                )
                gtype = "源码实证" if is_matched else "契约推演"
                if ek in by_ep:
                    if not (by_ep[ek].grounding_type or "").strip():
                        by_ep[ek].grounding_type = gtype
                else:
                    purpose = f"前端调用 {nc.callee_name}" if nc.callee_name else "关联业务接口"
                    new_ac = ApiContractEntity(endpoint=ep, purpose=purpose, grounding_type=gtype)
                    by_ep[ek] = new_ac
                    asset.api_contracts.append(new_ac)

        if backend_slices:
            def _tbl_key(name: str) -> str:
                return re.split(r"[（(\s]", (name or "").strip(), 1)[0].strip().lower()

            by_tbl: Dict[str, TableSchemaEntity] = {}
            for ts in asset.table_schemas:
                tk = _tbl_key(ts.table_name)
                if tk and tk not in by_tbl:
                    by_tbl[tk] = ts
            for bs in backend_slices:
                for raw_ts in (bs.table_schemas or []):
                    det_ts = raw_ts if isinstance(raw_ts, TableSchemaEntity) else TableSchemaEntity.model_validate(raw_ts)
                    tk = _tbl_key(det_ts.table_name)
                    if not tk:
                        continue
                    if tk in by_tbl:
                        cur = by_tbl[tk]
                        if not cur.entity_name and det_ts.entity_name:
                            cur.entity_name = det_ts.entity_name
                        if not cur.primary_key and det_ts.primary_key:
                            cur.primary_key = det_ts.primary_key
                        if not cur.key_columns and det_ts.key_columns:
                            cur.key_columns = list(det_ts.key_columns)
                        if not cur.source_anchor and det_ts.source_anchor:
                            cur.source_anchor = det_ts.source_anchor
                    else:
                        new_ts = det_ts.model_copy(deep=True)
                        by_tbl[tk] = new_ts
                        asset.table_schemas.append(new_ts)
