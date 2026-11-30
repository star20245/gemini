import inspect
import logging
import os
import re
import subprocess
from typing import Any, Dict, List, Optional, Set, Tuple

from .agent.anomaly_detector import AnomalyDetector, AnomalySignal
from .client.base import ClientEntry, IClientAdapter, NetworkCall, UIRules
from .client.registry import ClientAdapterRegistry
from .graph.graph_slicer import BackendSlice, GraphSlicer
from .knowledge import (
    CompositeDictProvider,
    DictCatalog,
    IDictProvider,
    SnapshotDictProvider,
    StaticRepoDictProvider,
)
from .model.entities import (
    AccessControlSpec,
    ApiContractEntity,
    FeatureAsset,
    FieldDictionaryEntity,
    TableSchemaEntity,
)
from .normalizer.path_normalizer import PathNormalizer
from .profile import load_project_profile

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
        project_root: str,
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
    ):
        raw_abs_root = os.path.abspath(project_root)
        self.project_root = self.resolve_project_root(raw_abs_root)
        self.dialect_profile, self.profile_source_path = load_project_profile(
            self.project_root, explicit_path=profile_path, raw_root=raw_abs_root
        )
        self.framework = framework or self.dialect_profile.project.framework or "vue"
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

        eff_client_dir = client_dir or self.dialect_profile.project.client_dir
        self.client_root = self.resolve_client_root(self.project_root, eff_client_dir)
        self.client_adapter = self._make_client_adapter()
        self.normalizer = PathNormalizer.from_project(
            self.project_root,
            self.client_root,
            extra_prefixes=self.dialect_profile.routing.gateway_prefixes,
            extra_context_paths=self.dialect_profile.routing.context_paths,
            extra_strip_suffixes=self.dialect_profile.routing.strip_suffixes,
        )
        self.slicer = GraphSlicer(self.project_root, auto_index=auto_index, dialect_profile=self.dialect_profile)
        self.registered_routes = self.slicer.get_all_routes()

        provider_chain = dict_provider or CompositeDictProvider([
            StaticRepoDictProvider(),
            SnapshotDictProvider(dict_file=dict_file, context_file=context_file),
        ])
        self.dict_catalog: DictCatalog = provider_chain.load(self.project_root)

    @staticmethod
    def resolve_project_root(raw_root: str) -> str:
        """若传入外层工作区目录，按工程优先级向下探测实际工程根目录 (.codegraph.db > pom/go.mod/pyproject > package.json)"""
        if os.path.exists(os.path.join(raw_root, ".codegraph", "codegraph.db")) or os.path.exists(os.path.join(raw_root, "pom.xml")):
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
    def resolve_client_root(project_root: str, client_dir: Optional[str]) -> str:
        if client_dir:
            path = os.path.join(project_root, client_dir) if not os.path.isabs(client_dir) else client_dir
            if os.path.isdir(path):
                return path

        if os.path.isdir(project_root):
            for item in sorted(os.listdir(project_root)):
                sub = os.path.join(project_root, item)
                if os.path.isdir(sub) and item.endswith(("-vue", "-web", "-frontend", "-ui", "-client")):
                    if os.path.isdir(os.path.join(sub, "src")):
                        return sub

        for candidate in ("vue", "frontend", "client", "web", "ui", "src/client"):
            p = os.path.join(project_root, candidate)
            if os.path.isdir(p):
                return p

        return project_root

    def _make_client_adapter(self) -> IClientAdapter:
        """获取客户端适配器实例；当存在项目方言配置且使用 Vue 适配器时返回隔离实例避免污染全局单例"""
        base_adapter = ClientAdapterRegistry.get(self.framework)
        if self.dialect_profile and not self.dialect_profile.is_empty():
            from .client.vue_adapter import VueAdapter
            if isinstance(base_adapter, VueAdapter):
                return type(base_adapter)(dialect_profile=self.dialect_profile)
        return base_adapter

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

        affected: List[ClientEntry] = []
        for entry in entries:
            entry_files: Set[str] = set()
            entry_files.update(_norm_client_path(entry.component_path))
            for c in entry.consumed_components:
                entry_files.update(_norm_client_path(c))
            comp_dir = os.path.dirname(entry.component_path)
            for extra in ("custom.js", "custom.ts", "config.js", "rules.js"):
                entry_files.update(_norm_client_path(os.path.join(comp_dir, extra)))
            try:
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
            except Exception:
                pass

            if any(
                cf in entry_files or any(cf.endswith("/" + ef) or ef.endswith("/" + cf) for ef in entry_files if ef)
                for cf in changed_files
            ):
                affected.append(entry)

        logger.info("[Analyzer] 增量变更筛选 (`%s`): 变更文件 %s 个 -> 受影响入口 %s/%s 个", git_ref, len(changed_files), len(affected), len(entries))
        return affected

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

        inherited_slice = self.slicer.match_inherited_controller_route(
            raw_path=raw_path,
            http_method=http_method,
            normalizer=self.normalizer,
            registered_routes=self.registered_routes,
        )
        if inherited_slice:
            return inherited_slice

        if fallback_external:
            return self.slicer.create_external_slice(raw_path, http_method)
        return None

    def extract_and_slice(
        self,
        entry: ClientEntry,
        memory_store: Optional[Any] = None,
    ) -> Tuple[UIRules, List[NetworkCall], List[BackendSlice], List[AnomalySignal], Dict[str, List[str]]]:
        """确定性提取单入口 UI 规则、网络调用、后端切片与异常信号（可选融合实证项目记忆）"""
        adapter = self.client_adapter
        ui_rules = adapter.extract_ui_rules(self.client_root, entry.component_path)
        network_calls, unresolved_api_imports = adapter.extract_network_calls_with_unresolved(
            self.client_root, entry.component_path
        )

        if memory_store is not None and unresolved_api_imports:
            seen_call_keys = {f"{c.method.upper()}:{c.path}" for c in network_calls}
            for api_rel, funcs in list(unresolved_api_imports.items()):
                mem_calls = memory_store.lookup_api_mappings(api_rel, funcs)
                if not mem_calls:
                    continue
                resolved_names = set()
                for mc in mem_calls:
                    if mc.callee_name:
                        resolved_names.add(mc.callee_name)
                    ckey = f"{mc.method.upper()}:{mc.path}"
                    if ckey not in seen_call_keys:
                        seen_call_keys.add(ckey)
                        network_calls.append(mc)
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

        anomalies = AnomalyDetector.inspect(
            client_root=self.client_root,
            entry=entry,
            ui_rules=ui_rules,
            network_calls=network_calls,
            backend_slices=backend_slices,
            registered_routes=self.registered_routes,
            dialect_profile=self.dialect_profile,
            unresolved_api_imports=unresolved_api_imports,
        )
        return ui_rules, network_calls, backend_slices, anomalies, unresolved_api_imports

    @staticmethod
    def format_backend_slices_with_files(
        slices: List[BackendSlice],
        noise_symbols: Optional[frozenset] = None,
        max_total_chars: int = DEFAULT_MAX_BACKEND_SLICE_CHARS,
        max_single_chars: int = DEFAULT_MAX_SINGLE_SNIPPET_CHARS,
    ) -> Tuple[str, Set[str]]:
        if not slices:
            return "未关联或未检测到后端调用切片。", set()

        noise_set = noise_symbols if noise_symbols is not None else ProjectAnalyzer.NOISE_BACKEND_SYMBOLS
        summary_lines = []
        unique_snippets = {}
        included_files: Set[str] = set()

        for s in slices:
            if not s.matched:
                summary_lines.append(s.markdown_context.strip())
                continue
            summary_lines.append(f"- 接口端点: `{s.route_name}` (入口: `{s.controller_file}:{s.controller_line}`)")
            if s.notes:
                summary_lines.append(f"  * {s.notes}")
            if s.controller_file and not s.call_tree:
                included_files.add(s.controller_file)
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
                indent = "  " * (item.depth + 1)
                summary_lines.append(
                    f"{indent}* [深度 {item.depth}] `{item.kind}` **{item.name}** (`{item.file_path}:{item.start_line}-{item.end_line}`)"
                )
                key = (item.file_path, item.start_line, item.end_line)
                if item.code_snippet and key not in unique_snippets:
                    unique_snippets[key] = (item.depth, item.kind, item.name, item.code_snippet)

        parts = ["### 3.1 后端接口与调用树概览", "\n".join(summary_lines[:80])]
        if len(summary_lines) > 80:
            parts.append(f"... (调用树概览共 {len(summary_lines)} 项，其余已省略)")
        if unique_snippets:
            parts.append("\n### 3.2 后端源码切片 (已去重并按深度受控裁剪)")

            def _snippet_priority(kv):
                (fpath, _sl, _el), (depth, kind, _name, _code) = kv
                is_xml = fpath.endswith(".xml") or kind == "xml_mapper"
                if not is_xml and depth <= 1:
                    return (depth, 0, fpath)
                if is_xml:
                    return (2, 0, fpath)
                return (3, depth, fpath)

            ordered = sorted(unique_snippets.items(), key=_snippet_priority)
            used_chars = 0
            omitted = 0
            for (fpath, sline, eline), (_depth, kind, name, code) in ordered:
                lang = "xml" if fpath.endswith(".xml") else ("java" if fpath.endswith((".java", ".kt")) else "javascript")
                trimmed_code = code
                if len(trimmed_code) > max_single_chars:
                    trimmed_code = (
                        trimmed_code[:max_single_chars]
                        + "\n// ... (单文件切片已截断，可按需使用 read_code_lines 补读)"
                    )
                block = f"#### `{name}` ({fpath}:{sline}-{eline})\n```{lang}\n{trimmed_code}\n```"
                if used_chars + len(block) > max_total_chars and used_chars > 0:
                    omitted += 1
                    continue
                parts.append(block)
                included_files.add(fpath)
                used_chars += len(block)
            if omitted > 0:
                parts.append(f"\n// ... (另有 {omitted} 个深层代码片段已截断，可按需使用 read_code_lines 补读)")

        return "\n".join(parts), included_files

    def format_backend_slices(self, slices: List[BackendSlice]) -> str:
        text, _included = self.format_backend_slices_with_files(
            slices,
            noise_symbols=self.noise_backend_symbols,
            max_total_chars=self.max_backend_slice_chars,
            max_single_chars=self.max_single_snippet_chars,
        )
        return text

    @staticmethod
    def format_client_rules(rules: UIRules) -> str:
        parts = []
        if rules.validation_rules:
            parts.append("- 界面表单与操作校验规则:")
            for r in rules.validation_rules:
                parts.append(f"  * {r}")
        if rules.state_controls:
            parts.append("- 按钮与控件交互状态控制:")
            for s in rules.state_controls:
                parts.append(f"  * {s}")
        if rules.data_mappings:
            parts.append("- 字段列与数据展示映射:")
            for d in rules.data_mappings:
                parts.append(f"  * {d}")
        return "\n".join(parts) if parts else "暂未提取到显性表单校验规则 (请结合脚本源码切片或使用调查工具查证)"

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
                src_tag = ", 来源=实证记忆" if getattr(c, "source", "static") == "memory" else ""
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

    @staticmethod
    def _build_field_extra_parts(f: Any, dict_catalog: Optional[DictCatalog]) -> List[str]:
        extra_parts: List[str] = []
        if f.constraints:
            extra_parts.append(f.constraints)
        if f.dict_code:
            if dict_catalog:
                extra_parts.append(dict_catalog.format_field_annotation(f.dict_code))
            else:
                extra_parts.append(f"字典:{f.dict_code}")
        if f.options:
            extra_parts.append(f"选项:[{', '.join(f.options)}]")
        if f.show_if:
            extra_parts.append(f"显隐:{f.show_if}")
        if f.disabled:
            extra_parts.append(f.disabled)
        return extra_parts

    @classmethod
    def build_prefused_fields(
        cls,
        ui_rules: UIRules,
        dict_catalog: Optional[DictCatalog] = None,
    ) -> List[FieldDictionaryEntity]:
        fields: List[FieldDictionaryEntity] = []
        by_key: Dict[str, FieldDictionaryEntity] = {}
        for f in ui_rules.fields:
            if (f.widget_type or "").lower() == "hidden" or (f.prop or "").lower() == "btns":
                continue
            key = (f.prop or f.label).lower()
            extra_parts = cls._build_field_extra_parts(f, dict_catalog)

            if key in by_key:
                prev = by_key[key]
                if f.dict_code and not prev.dict_code:
                    prev.dict_code = f.dict_code
                if f.required and not prev.required:
                    prev.required = True
                if extra_parts:
                    merged_extra = "；".join(extra_parts)
                    if merged_extra not in (prev.constraints_or_dict or ""):
                        prev.constraints_or_dict = (
                            f"{prev.constraints_or_dict}；{merged_extra}" if prev.constraints_or_dict else merged_extra
                        )
                continue

            entity = FieldDictionaryEntity(
                label=f.label,
                prop=f.prop,
                widget_type=f.widget_type,
                required=f.required,
                dict_code=f.dict_code,
                constraints_or_dict="；".join(extra_parts),
                display_scope=f.source_section,
            )
            by_key[key] = entity
            fields.append(entity)
        return fields

    @classmethod
    def merge_deterministic_srs(
        cls,
        asset: FeatureAsset,
        ui_rules: UIRules,
        network_calls: List[NetworkCall],
        backend_slices: List[BackendSlice],
        dict_catalog: Optional[DictCatalog] = None,
    ) -> None:
        """将静态/图谱确定性提取的结构化要素直通补全到 FeatureAsset"""
        if ui_rules.permissions:
            if asset.access_control is None:
                asset.access_control = AccessControlSpec(roles_or_permissions=list(ui_rules.permissions))
            else:
                existing_perms = set(asset.access_control.roles_or_permissions)
                for p in ui_rules.permissions:
                    if p not in existing_perms:
                        asset.access_control.roles_or_permissions.append(p)

        if ui_rules.fields:
            asset.data_dictionary = [
                f for f in asset.data_dictionary
                if not (
                    (f.widget_type or "").lower() == "hidden"
                    or (f.prop or "").lower() == "btns"
                    or ((f.widget_type or "").lower() == "custom" and f.label == "操作")
                    or (f.display_scope or "").strip() in ("后端", "后端/接口", "后端/数据权限")
                )
            ]
            existing_props = {(f.prop or f.label).lower() for f in asset.data_dictionary}
            label_to_dict_code: Dict[str, str] = {}
            for f in ui_rules.fields:
                if f.dict_code and f.label:
                    label_to_dict_code[f.label.strip().lower()] = f.dict_code
                if (f.widget_type or "").lower() == "hidden" or (f.prop or "").lower() == "btns":
                    continue
                key = (f.prop or f.label).lower()
                if key not in existing_props:
                    existing_props.add(key)
                    extra_parts = cls._build_field_extra_parts(f, dict_catalog)
                    asset.data_dictionary.append(FieldDictionaryEntity(
                        label=f.label,
                        prop=f.prop,
                        widget_type=f.widget_type,
                        required=f.required,
                        dict_code=f.dict_code,
                        constraints_or_dict="；".join(extra_parts),
                        display_scope=f.source_section,
                    ))

            if label_to_dict_code:
                for uc in asset.sub_use_cases:
                    for ff in uc.form_fields:
                        if not ff.dict_code and ff.label:
                            matched_code = label_to_dict_code.get(ff.label.strip().lower(), "")
                            if matched_code:
                                ff.dict_code = matched_code

        def _base_table_name(raw_t: str) -> str:
            return re.split(r'[（(\s]', (raw_t or "").strip(), maxsplit=1)[0].strip().lower()

        det_tables: List[TableSchemaEntity] = []
        det_names_lower: Set[str] = set()
        for bs in backend_slices:
            for raw_ts in bs.table_schemas:
                ts_ent = raw_ts if isinstance(raw_ts, TableSchemaEntity) else TableSchemaEntity.model_validate(raw_ts)
                tname = (ts_ent.table_name or "").strip()
                if tname and tname.lower() not in det_names_lower:
                    det_names_lower.add(tname.lower())
                    det_tables.append(ts_ent)

        existing_by_base: Dict[str, TableSchemaEntity] = {}
        for t in asset.table_schemas:
            b = _base_table_name(t.table_name)
            if b:
                existing_by_base[b] = t

        for ts in det_tables:
            tname = ts.table_name.strip()
            tl = tname.lower()
            matched_existing = existing_by_base.get(tl)
            if matched_existing is None:
                for llm_base, llm_obj in list(existing_by_base.items()):
                    if llm_base and llm_base not in det_names_lower and tl.endswith("_" + llm_base):
                        matched_existing = llm_obj
                        llm_obj.table_name = tname
                        existing_by_base[tl] = llm_obj
                        break
            if matched_existing is not None:
                if not matched_existing.primary_key and ts.primary_key:
                    matched_existing.primary_key = ts.primary_key
                if not matched_existing.entity_name and ts.entity_name:
                    matched_existing.entity_name = ts.entity_name
                if not matched_existing.source_anchor and ts.source_anchor:
                    matched_existing.source_anchor = ts.source_anchor
                for col in (ts.key_columns or []):
                    if col not in matched_existing.key_columns:
                        matched_existing.key_columns.append(col)
            else:
                new_ent = ts.model_copy(deep=True)
                asset.table_schemas.append(new_ent)
                existing_by_base[tl] = new_ent

        if network_calls:
            existing_eps = {c.endpoint.strip().lower() for c in asset.api_contracts}
            matched_map = {f"{s.route_method} {s.route_path}": s.matched for s in backend_slices}
            for c in network_calls:
                ep = f"{c.method} {c.path}"
                if ep.lower() not in existing_eps:
                    existing_eps.add(ep.lower())
                    is_matched = matched_map.get(ep, any(s.matched and c.path in s.route_path for s in backend_slices))
                    asset.api_contracts.append(ApiContractEntity(
                        endpoint=ep,
                        purpose=c.callee_name or "接口调用",
                        grounding_type="源码实证" if is_matched else "契约推演",
                    ))
