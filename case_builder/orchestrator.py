import datetime
import logging
import os
import re
import json
import inspect
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, List, Optional, Dict, Set, Tuple

logger = logging.getLogger(__name__)

from .client.base import ClientEntry, UIRules, NetworkCall, ProjectBaseline
from .client.registry import ClientAdapterRegistry
from .normalizer.path_normalizer import PathNormalizer
from .graph.graph_slicer import GraphSlicer, BackendSlice
from .model.provider import IModelProvider
from .model.entities import (
    FeatureAsset,
    AccessControlSpec,
    FieldDictionaryEntity,
    TableSchemaEntity,
    ApiContractEntity,
)
from .model.prompts import USER_PROMPT_TEMPLATE
from .exporter.markdown_exporter import MarkdownExporter
from .exporter.json_exporter import JsonExporter
from .exporter.csv_exporter import CsvExporter
from .agent.toolkit import LocalCodeGraphToolkit
from .agent.anomaly_detector import AnomalyDetector
from .agent.investigator import AgenticInvestigator
from .knowledge import (
    DictCatalog,
    IDictProvider,
    StaticRepoDictProvider,
    SnapshotDictProvider,
    CompositeDictProvider,
    BaselineDistiller,
)
from .profile import load_project_profile
from .memory import ProjectMemoryStore


class PipelineOrchestrator:
    """
    核心调度微内核 (Pipeline Orchestrator)
    支持：
    - 确定性快路径 + 内循环 I (Allow-Ask 按需补查与 Critic 自检)
    - 实证项目记忆复用 + 断点续跑 (resume) + 增量实时落盘 + ThreadPoolExecutor 并发加速 (workers)
    """

    NOISE_BACKEND_SYMBOLS = frozenset({
        "success", "fail", "getNamespace", "getSqlMapClientTemplate"
    })

    def __init__(
        self,
        project_root: str,
        model_provider: IModelProvider,
        client_dir: Optional[str] = None,
        framework: Optional[str] = None,
        output_dir: Optional[str] = None,
        auto_index: bool = True,
        max_steps: int = 5,
        max_critic_retries: int = 1,
        mode: str = "full",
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
        use_memory: bool = True,
        clear_memory: bool = False,
        memory_path: Optional[str] = None,
    ):
        raw_abs_root = os.path.abspath(project_root)
        self.project_root = self._resolve_project_root(raw_abs_root)
        self.dialect_profile, self.profile_source_path = load_project_profile(
            self.project_root, explicit_path=profile_path, raw_root=raw_abs_root
        )
        self.model_provider = model_provider
        self.framework = framework or self.dialect_profile.project.framework or "vue"
        self.output_dir = output_dir or os.path.join(self.project_root, "output_cases")
        self.max_steps = max(1, max_steps)
        self.max_critic_retries = max(0, max_critic_retries)
        self.mode = mode if mode in ("full", "srs") else "full"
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

        if self.dialect_profile.backend_slicing.max_prompt_slice_chars:
            self.MAX_BACKEND_SLICE_CHARS = int(self.dialect_profile.backend_slicing.max_prompt_slice_chars)
        if self.dialect_profile.backend_slicing.max_single_snippet_chars:
            self.MAX_SINGLE_SNIPPET_CHARS = int(self.dialect_profile.backend_slicing.max_single_snippet_chars)

        self._export_lock = threading.Lock()
        self._baseline_lock = threading.Lock()
        self.project_baseline: Optional[ProjectBaseline] = None

        # 1. 探测或绑定客户端前端根目录 (CLI 参数优先，其次 .casebuilder.yml)
        eff_client_dir = client_dir or self.dialect_profile.project.client_dir
        self.client_root = self._resolve_client_root(eff_client_dir)

        # 2. 初始化核心组件（注入项目方言配置）
        self.client_adapter = self._make_client_adapter()
        self.normalizer = PathNormalizer.from_project(
            self.project_root,
            self.client_root,
            extra_prefixes=self.dialect_profile.routing.gateway_prefixes,
            extra_context_paths=self.dialect_profile.routing.context_paths,
            extra_strip_suffixes=self.dialect_profile.routing.strip_suffixes,
        )
        self.slicer = GraphSlicer(self.project_root, auto_index=auto_index, dialect_profile=self.dialect_profile)

        # 3. 初始化智能体引擎与实证项目记忆底座
        self.investigator = AgenticInvestigator(
            model_provider=model_provider,
            max_steps=self.max_steps,
            max_critic_retries=self.max_critic_retries,
        )
        self.memory_store = (
            ProjectMemoryStore(
                self.project_root,
                self.client_root,
                memory_path=memory_path,
                clear=clear_memory,
            )
            if use_memory else None
        )

        # 4. 预先拉取后端所有 Route 节点与静态/快照字典目录 (纯本地离线，不触发 LLM)
        self.registered_routes = self.slicer.get_all_routes()
        provider_chain = dict_provider or CompositeDictProvider([
            StaticRepoDictProvider(),
            SnapshotDictProvider(dict_file=dict_file, context_file=context_file),
        ])
        self.dict_catalog: DictCatalog = provider_chain.load(self.project_root)

    @staticmethod
    def _resolve_project_root(raw_root: str) -> str:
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

    def _resolve_client_root(self, client_dir: Optional[str]) -> str:
        if client_dir:
            path = os.path.join(self.project_root, client_dir) if not os.path.isabs(client_dir) else client_dir
            if os.path.isdir(path):
                return path

        if os.path.isdir(self.project_root):
            for item in sorted(os.listdir(self.project_root)):
                sub = os.path.join(self.project_root, item)
                if os.path.isdir(sub) and item.endswith(("-vue", "-web", "-frontend", "-ui", "-client")):
                    if os.path.isdir(os.path.join(sub, "src")):
                        return sub

        for candidate in ["vue", "frontend", "client", "web", "ui", "src/client"]:
            p = os.path.join(self.project_root, candidate)
            if os.path.isdir(p):
                return p

        return self.project_root

    def scan_entries(self) -> List[ClientEntry]:
        """扫描并返回所有业务功能入口/菜单 (支持 --include / --exclude / --only-menu 过滤)"""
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
                logger.warning("[Orchestrator] 已指定 --only-menu，但当前未从 SQL 或 --context-file 解析到任何系统菜单节点，返回空列表。")
                return []
            entries = [
                e for e in entries
                if self.dict_catalog.match_menu_node(
                    e.route_path,
                    menu_code=str((e.meta or {}).get("menu_code", "") or ""),
                    entry_title=e.entry_title
                ) is not None
            ]
        if self.changed_since:
            entries = self._filter_entries_by_git_changes(entries, self.changed_since)
        return entries

    def _get_git_changed_files(self, git_ref: str) -> Set[str]:
        """获取相对指定 git_ref（及未提交工作区）变更的相对路径集合（保留 porcelain 前导空格并对齐 git 根目录）"""
        changed: Set[str] = set()
        git_root = self.project_root
        try:
            top = subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=self.project_root, capture_output=True, text=True, timeout=10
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
                proc = subprocess.run(
                    cmd, cwd=self.project_root, capture_output=True, text=True, timeout=15
                )
                if proc.returncode != 0:
                    continue
                for line in (proc.stdout or "").splitlines():
                    raw = line.rstrip("\r\n")
                    if not raw.strip():
                        continue
                    if cmd[1] == "status":
                        # 严格保留 porcelain 前 2 位状态码 + 第 3 位空格 (如 ' M src/a.vue')，绝不可先 strip()
                        s = raw[3:].strip() if len(raw) > 3 else ""
                        if " -> " in s:
                            s = s.split(" -> ", 1)[1].strip()
                    else:
                        s = raw.strip()
                    _add_git_path(s)
            except Exception:
                continue
        return changed

    def _filter_entries_by_git_changes(self, entries: List[ClientEntry], git_ref: str) -> List[ClientEntry]:
        """结合前端组件/子组件/API 文件及后端调用链切片，筛选受 Git 代码变更影响的功能入口"""
        changed_files = self._get_git_changed_files(git_ref)
        if not changed_files:
            logger.info("[Orchestrator] 相对 `%s` 未检测到变更文件。", git_ref)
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
            # 检查同目录配置文件与引用的 API / 后端切片文件
            comp_dir = os.path.dirname(entry.component_path)
            for extra in ("custom.js", "custom.ts", "config.js", "rules.js"):
                entry_files.update(_norm_client_path(os.path.join(comp_dir, extra)))
            try:
                calls = self.client_adapter.extract_network_calls(self.client_root, entry.component_path)
                for call in calls:
                    if call.api_file:
                        entry_files.update(_norm_client_path(call.api_file))
                    bs = self._match_and_slice_call(call.path, call.method, fallback_external=False)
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

        logger.info("[Orchestrator] 增量变更筛选 (`%s`): 变更文件 %s 个 -> 受影响入口 %s/%s 个", git_ref, len(changed_files), len(affected), len(entries))
        return affected

    def _make_client_adapter(self):
        """获取客户端适配器实例；当存在项目方言配置且使用 Vue 适配器时返回隔离实例避免污染全局单例"""
        base_adapter = ClientAdapterRegistry.get(self.framework)
        if self.dialect_profile and not self.dialect_profile.is_empty():
            from .client.vue_adapter import VueAdapter
            if isinstance(base_adapter, VueAdapter):
                return type(base_adapter)(dialect_profile=self.dialect_profile)
        return base_adapter

    def _extract_and_slice(self, entry: ClientEntry):
        return self._extract_and_slice_full(entry)[:4]

    def _extract_and_slice_full(self, entry: ClientEntry):
        # 复用当前 PipelineOrchestrator 持有的隔离 adapter 实例，保留 _global_comp_cache 避免每页重复全盘扫描
        adapter = self.client_adapter
        ui_rules = adapter.extract_ui_rules(self.client_root, entry.component_path)
        network_calls, unresolved_api_imports = adapter.extract_network_calls_with_unresolved(
            self.client_root, entry.component_path
        )

        # 快环记忆回流：若存在已实证且指纹有效的 ApiMappingFact，直接补充为确定性 NetworkCall 命中后端切片
        if self.memory_store and unresolved_api_imports:
            seen_call_keys = {f"{c.method.upper()}:{c.path}" for c in network_calls}
            for api_rel, funcs in list(unresolved_api_imports.items()):
                mem_calls = self.memory_store.lookup_api_mappings(api_rel, funcs)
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
                bslice = self._match_and_slice_call(call.path, call.method)
                skey = bslice.route_id or f"{call.method}:{call.path}"
                if skey not in seen_slice_keys:
                    seen_slice_keys.add(skey)
                    backend_slices.append(bslice)
        else:
            bslice = self._match_and_slice_call(entry.route_path, "GET", fallback_external=False)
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

    def build_feature(self, entry: ClientEntry) -> FeatureAsset:
        """
        端到端构建单个业务功能点的业务规则矩阵与测试用例
        """
        ui_rules, network_calls, backend_slices, anomalies, unresolved_api_imports = self._extract_and_slice_full(entry)

        client_rules_text = self._format_client_rules(ui_rules)
        client_snippets_text = "\n\n".join(ui_rules.raw_snippets) if ui_rules.raw_snippets else "无额外脚本片段"
        backend_slice_text, included_backend_files = self._format_backend_slices_with_files(backend_slices)
        net_summary = "; ".join([f"{c.method} {c.path}" for c in network_calls]) or "无显式网络调用"

        # Phase 1 前置融合：收集本页字典编码、菜单归属层级与角色约束
        menu_code = str((entry.meta or {}).get("menu_code", "") or "")
        menu_breadcrumb = self.dict_catalog.resolve_menu_breadcrumb(
            entry.route_path, menu_code=menu_code, entry_title=entry.entry_title
        )
        known_roles = self.dict_catalog.resolve_roles_for_entry(
            entry.route_path, menu_code=menu_code, menu_name=entry.entry_title
        )
        roles_context_text = self.dict_catalog.format_roles_for_prompt(
            entry.route_path, menu_code=menu_code, menu_name=entry.entry_title
        )
        workflows_context_text = self.dict_catalog.format_workflows_for_prompt(
            entry.route_path, menu_code=menu_code, menu_name=entry.entry_title
        )
        referenced_dict_codes = self._collect_dict_codes(ui_rules)
        dict_context_text = self.dict_catalog.format_for_prompt(referenced_dict_codes) if referenced_dict_codes else ""
        prefused_fields = self._build_prefused_fields(ui_rules, self.dict_catalog)
        baseline = self._ensure_project_baseline()
        baseline_text = baseline.format_for_prompt(client_snippets_text) if not baseline.is_empty() else ""

        user_prompt = USER_PROMPT_TEMPLATE.format(
            feature_title=entry.entry_title,
            menu_path=entry.route_path,
            component_path=entry.component_path,
            network_calls_summary=net_summary,
            client_rules_text=client_rules_text,
            client_snippets_text=client_snippets_text,
            backend_slice_text=backend_slice_text
        )
        locked_skeleton_text = self._format_locked_skeleton(network_calls, backend_slices)
        if locked_skeleton_text:
            user_prompt += f"\n\n【已锁定的确定性主键骨架 (禁止改名或加括号注释，仅补齐语义字段)】\n{locked_skeleton_text}"
        if menu_breadcrumb:
            user_prompt += f"\n\n【菜单归属层级】\n- 完整菜单路径: `{menu_breadcrumb}`"
        if roles_context_text:
            user_prompt += f"\n\n【参与者角色实证约束】\n{roles_context_text}"
        if workflows_context_text:
            user_prompt += f"\n\n### 关联流程与工作流先验契约\n{workflows_context_text}"
        if baseline_text:
            user_prompt += f"\n\n【工程全局基线提示 (前置守卫与通用契约摘要)】\n{baseline_text}"
        if dict_context_text:
            user_prompt += f"\n\n【业务字典上下文 (已解析枚举与来源标注)】\n{dict_context_text}"

        memory_context_text = ""
        if self.memory_store:
            memory_context_text = self.memory_store.format_context_for_prompt(
                entry=entry,
                ui_rules=ui_rules,
                network_calls=network_calls,
                backend_slices=backend_slices,
                unresolved_api_imports=unresolved_api_imports,
                max_chars=2500,
            )
            if memory_context_text:
                user_prompt += f"\n\n【项目实证记忆与历史避坑参考 (经源码指纹与 Critic 核验)】\n{memory_context_text}"

        unresolved_dict_codes = [
            code for code in referenced_dict_codes
            if not (self.dict_catalog.get(code) and self.dict_catalog.get(code).items)
        ]

        toolkit = LocalCodeGraphToolkit(
            self.project_root,
            self.client_root,
            dialect_profile=self.dialect_profile,
            graph_slicer=self.slicer,
        )
        toolkit.register_observed_file(entry.component_path)
        if baseline_text:
            for bfile in baseline.source_files:
                toolkit.register_observed_file(bfile)
        for agg_comp in ui_rules.aggregated_components:
            toolkit.register_observed_file(agg_comp)
        comp_dir = os.path.dirname(entry.component_path)
        for extra in ("custom.js", "custom.ts", "config.js", "rules.js"):
            extra_rel = os.path.join(comp_dir, extra)
            if os.path.isfile(os.path.join(self.client_root, extra_rel)):
                toolkit.register_observed_file(extra_rel)
        for call in network_calls:
            if call.api_file:
                toolkit.register_observed_file(call.api_file)
        # 仅登记实际送入 Prompt 源码切片的后端文件，防止被 18K 预算裁掉或 DTO 过滤掉的文件被误标为已查证
        for inc_file in sorted(included_backend_files):
            toolkit.register_observed_file(inc_file)

        expected_action_names = list(dict.fromkeys(
            a.name.strip() for a in ui_rules.actions if a.name and a.name.strip()
        ))

        raw_source_corpus = "\n\n".join(filter(None, [client_rules_text, client_snippets_text, backend_slice_text]))

        def _pre_critic_merge(draft: FeatureAsset) -> None:
            self._merge_deterministic_srs(
                draft,
                ui_rules,
                network_calls,
                backend_slices,
                dict_catalog=self.dict_catalog,
            )

        asset, critic_report = self.investigator.investigate_and_build(
            base_user_prompt=user_prompt,
            entry=entry,
            toolkit=toolkit,
            anomalies=anomalies,
            network_calls=network_calls,
            backend_slices=backend_slices,
            mode=self.mode,
            prefused_data_dictionary=prefused_fields,
            dict_context_text=dict_context_text,
            unresolved_dict_codes=unresolved_dict_codes,
            expected_action_names=expected_action_names,
            known_roles=known_roles,
            source_corpus=raw_source_corpus,
            deterministic_merger=_pre_critic_merge,
        )
        steps = asset.agent_metadata.get("steps_taken", 1)
        tools_used = len(asset.agent_metadata.get("tool_calls", []))
        logger.info(
            "[%s] InnerLoop I: 轮次=%s | 补查=%s | Critic=%s (实证分=%s)",
            entry.entry_title,
            steps,
            tools_used,
            "PASS" if critic_report.passed else "WARN",
            critic_report.grounding_score,
        )

        # 确定性元信息回填（结构化骨架已在 Critic 前由 _pre_critic_merge 完成，此处仅补顶层路由元信息并保持幂等兜底）
        if not asset.feature_name or asset.feature_name == "功能名称":
            asset.feature_name = entry.entry_title
        asset.menu_path = entry.route_path or asset.menu_path
        if menu_breadcrumb:
            asset.menu_breadcrumb = menu_breadcrumb
        if network_calls:
            asset.api_endpoint = net_summary
        elif not asset.api_endpoint or asset.api_endpoint == "请求方式与路径":
            asset.api_endpoint = net_summary

        _pre_critic_merge(asset)
        asset.agent_metadata["baseline_used"] = not baseline.is_empty()
        if menu_code:
            asset.agent_metadata["menu_code"] = menu_code
        if referenced_dict_codes:
            asset.agent_metadata["referenced_dict_codes"] = referenced_dict_codes
            asset.agent_metadata["dict_sources"] = {
                code: (self.dict_catalog.get(code).source if self.dict_catalog.get(code) else "UNRESOLVED")
                for code in referenced_dict_codes
            }

        if self.memory_store:
            raw_disc = asset.agent_metadata.get("memory_discoveries")
            queried_set = set(asset.agent_metadata.get("tool_queried_files") or [])
            mem_stats = self.memory_store.record_from_run(
                entry=entry,
                asset=asset,
                critic_report=critic_report,
                observed_files=toolkit.get_observed_files(),
                tool_queried_files=queried_set,
                unresolved_api_imports=unresolved_api_imports,
                backend_slices=backend_slices,
                registered_routes=self.registered_routes,
                normalizer=self.normalizer,
                raw_discoveries=raw_disc if isinstance(raw_disc, dict) else None,
            )
            asset.agent_metadata["memory_context_injected"] = bool(memory_context_text)
            asset.agent_metadata["memory_learned"] = mem_stats

        return asset

    def _ensure_project_baseline(self) -> ProjectBaseline:
        """懒加载工程全局基座 (仅在需要推理时触发一次，不阻塞 cli.py scan)"""
        if self.project_baseline is not None:
            return self.project_baseline
        with self._baseline_lock:
            if self.project_baseline is None:
                self.project_baseline = BaselineDistiller.build_or_load(
                    project_root=self.project_root,
                    client_root=self.client_root,
                    adapter=self.client_adapter,
                    model_provider=self.model_provider,
                    use_llm=True,
                    dialect_profile=self.dialect_profile,
                )
        return self.project_baseline

    @staticmethod
    def _collect_dict_codes(ui_rules: UIRules) -> List[str]:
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
    def _build_prefused_fields(
        ui_rules: UIRules,
        dict_catalog: Optional[DictCatalog] = None
    ) -> List[FieldDictionaryEntity]:
        fields: List[FieldDictionaryEntity] = []
        by_key: Dict[str, FieldDictionaryEntity] = {}
        for f in ui_rules.fields:
            if (f.widget_type or "").lower() == "hidden" or (f.prop or "").lower() == "btns":
                continue
            key = (f.prop or f.label).lower()
            extra_parts = []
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

            if key in by_key:
                # 同名字段在列表与表单均出现时，保留更丰富的表单约束与 dict_code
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
                display_scope=f.source_section
            )
            by_key[key] = entity
            fields.append(entity)
        return fields

    @staticmethod
    def _merge_deterministic_srs(
        asset: FeatureAsset,
        ui_rules: UIRules,
        network_calls: List[NetworkCall],
        backend_slices: List[BackendSlice],
        dict_catalog: Optional[DictCatalog] = None
    ):
        """将静态/图谱确定性提取的结构化要素直通补全到 FeatureAsset"""
        # 1. 权限标识
        if ui_rules.permissions:
            if asset.access_control is None:
                asset.access_control = AccessControlSpec(roles_or_permissions=list(ui_rules.permissions))
            else:
                existing_perms = set(asset.access_control.roles_or_permissions)
                for p in ui_rules.permissions:
                    if p not in existing_perms:
                        asset.access_control.roles_or_permissions.append(p)

        # 2. 业务字段字典 (按 prop/label 差集补齐，过滤纯隐藏技术字段与操作列)
        if ui_rules.fields:
            # 过滤 LLM 误放进业务字段表的纯隐藏/后端技术字段或表格操作列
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
                    extra_parts = []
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
                    asset.data_dictionary.append(FieldDictionaryEntity(
                        label=f.label,
                        prop=f.prop,
                        widget_type=f.widget_type,
                        required=f.required,
                        dict_code=f.dict_code,
                        constraints_or_dict="；".join(extra_parts),
                        display_scope=f.source_section
                    ))

            # 将静态识别出的 dict_code 同步回填到统一用例模板的 form_fields 中
            if label_to_dict_code:
                for uc in asset.sub_use_cases:
                    for ff in uc.form_fields:
                        if not ff.dict_code and ff.label:
                            matched_code = label_to_dict_code.get(ff.label.strip().lower(), "")
                            if matched_code:
                                ff.dict_code = matched_code

        # 4. 后端库表模型 (清洗括号注释并合并带表前缀的同源实体，避免 LLM 注释名与真实 SQL 表名重复)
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

        # 将 LLM 输出的近似/带括号表名对齐到真实物理表名，消除重复条目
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
                # 若 LLM 写了去前缀简称 (如 "assistant（...）") 而真实物理表是 "kb_assistant" / "t_assistant"
                for llm_base, llm_obj in list(existing_by_base.items()):
                    if llm_base and llm_base not in det_names_lower and tl.endswith("_" + llm_base):
                        matched_existing = llm_obj
                        # 升级为真实物理表名并更新索引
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

        # 5. 接口契约保底 (按 endpoint 差集补齐)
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
                        grounding_type="源码实证" if is_matched else "契约推演"
                    ))

    def _match_and_slice_call(self, raw_path: str, http_method: str, fallback_external: bool = True) -> Optional[BackendSlice]:
        matched_route = self.normalizer.find_best_route_match(
            raw_path=raw_path,
            http_method=http_method,
            registered_routes=self.registered_routes
        )
        if matched_route:
            return self.slicer.slice_by_route(matched_route, max_depth=4)

        inherited_slice = self.slicer.match_inherited_controller_route(
            raw_path=raw_path,
            http_method=http_method,
            normalizer=self.normalizer,
            registered_routes=self.registered_routes
        )
        if inherited_slice:
            return inherited_slice

        if fallback_external:
            return self.slicer.create_external_slice(raw_path, http_method)
        return None

    @staticmethod
    def _safe_filename(entry_title: str) -> str:
        safe_name = "".join([c if c.isalnum() or c in ("-", "_") else "_" for c in entry_title]).strip("_")
        return "_".join(filter(None, safe_name.split("_"))) or "feature"

    def _load_cumulative_assets(self, all_json_path: str, feature_dir: Optional[str] = None) -> Dict[str, FeatureAsset]:
        cumulative_dict: Dict[str, FeatureAsset] = {}
        all_mtime = os.path.getmtime(all_json_path) if os.path.exists(all_json_path) else -1.0
        if os.path.exists(all_json_path):
            try:
                with open(all_json_path, "r", encoding="utf-8") as f:
                    old_list = json.load(f)
                for item in old_list:
                    asset_obj = FeatureAsset.model_validate(item)
                    key = asset_obj.menu_path or asset_obj.feature_name
                    cumulative_dict[key] = asset_obj
            except Exception as e:
                logger.warning("[Orchestrator] 读取历史用例总表失败: %s", e)

        # 断点续跑容灾合并：若上次批量运行中途中断（尚未写入总表），自动从单页 features/*.json 恢复已完成模块
        if feature_dir and os.path.isdir(feature_dir):
            for fname in sorted(os.listdir(feature_dir)):
                if not fname.endswith(".json"):
                    continue
                fpath = os.path.join(feature_dir, fname)
                try:
                    fmtime = os.path.getmtime(fpath)
                    with open(fpath, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                    asset_obj = FeatureAsset.model_validate(raw)
                    key = asset_obj.menu_path or asset_obj.feature_name
                    if not (asset_obj.agent_metadata or {}).get("feature_file"):
                        asset_obj.agent_metadata["feature_file"] = f"features/{fname[:-5]}.md"
                    if key not in cumulative_dict or fmtime > all_mtime:
                        cumulative_dict[key] = asset_obj
                except Exception:
                    continue
        return cumulative_dict

    @staticmethod
    def _sanitize_template_url_noise(text: str) -> str:
        """清洗历史资产中可能残留的模板字符串截断 URL 噪音 (如 /workflowCall/${name.replace( -> /workflowCall/{param})"""
        if not text or "${" not in text:
            return text
        return re.sub(r'\$\{[^;}\s]*\}?', '{param}', text)

    @classmethod
    def _allocate_unique_feature_file(
        cls,
        title: str,
        route_path: str,
        entry_id: str,
        used_files: set
    ) -> str:
        """为功能单页分配全局唯一的 features/*.md 相对路径，支持多级路径段与序号兜底防覆盖"""
        base = cls._safe_filename(title)
        cand = f"features/{base}.md"
        if cand not in used_files:
            used_files.add(cand)
            return cand

        segs = [cls._safe_filename(s) for s in (route_path or "").strip("/").split("/") if s and s.strip()]
        if segs:
            for k in (1, 2):
                suffix = "_".join(segs[-k:])
                if suffix and suffix.lower() not in base.lower():
                    cand2 = f"features/{base}_{suffix}.md"
                    if cand2 not in used_files:
                        used_files.add(cand2)
                        return cand2

        eid_safe = cls._safe_filename(entry_id)
        if eid_safe and eid_safe.lower() not in base.lower():
            cand3 = f"features/{base}_{eid_safe}.md"
            if cand3 not in used_files:
                used_files.add(cand3)
                return cand3

        idx = 2
        while True:
            cand_n = f"features/{base}_{idx}.md"
            if cand_n not in used_files:
                used_files.add(cand_n)
                return cand_n
            idx += 1

    def reexport_assets(self) -> List[FeatureAsset]:
        """纯离线重新导出：不调用大模型，基于最新菜单树/字典/导出模板批量刷新所有已生成文档、章节号与统一导航"""
        feature_dir = os.path.join(self.output_dir, "features")
        catalog_path = os.path.join(self.output_dir, "README.md")
        all_json_path = os.path.join(self.output_dir, "all_test_cases.json")
        csv_path = os.path.join(self.output_dir, "test_cases_matrix.csv")
        data_dict_path = os.path.join(self.output_dir, "DATA_DICTIONARY.md")
        global_baseline_path = os.path.join(self.output_dir, "GLOBAL_BASELINE.md")

        cumulative_dict = self._load_cumulative_assets(all_json_path, feature_dir=feature_dir)
        if not cumulative_dict:
            logger.warning("[Export] 未在 %s 找到已生成的资产，请先执行 build 或 all。", all_json_path)
            return []

        # 建立 menu_path -> 实际 features/*.md 路径映射，确保已有文件名不漂移
        path_to_rel_md: Dict[str, str] = {}
        if os.path.isdir(feature_dir):
            for fname in sorted(os.listdir(feature_dir)):
                if not fname.endswith(".json"):
                    continue
                try:
                    with open(os.path.join(feature_dir, fname), "r", encoding="utf-8") as f:
                        obj = json.load(f)
                    mp = obj.get("menu_path", "")
                    if mp:
                        path_to_rel_md[mp] = f"features/{fname[:-5]}.md"
                except Exception:
                    continue

        all_assets = list(cumulative_dict.values())

        # 1. 按最新菜单树自动编排 section_no 与 menu_breadcrumb，并清洗 URL 噪音与防重名覆盖
        self.dict_catalog.assign_section_numbers(all_assets)
        used_files: set = set()
        for a in all_assets:
            mcode = str((a.agent_metadata or {}).get("menu_code", "") or "")
            bc = self.dict_catalog.resolve_menu_breadcrumb(a.menu_path, menu_code=mcode, entry_title=a.feature_name)
            if bc:
                a.menu_breadcrumb = bc
            a.api_endpoint = self._sanitize_template_url_noise(a.api_endpoint)
            for c in a.api_contracts:
                c.endpoint = self._sanitize_template_url_noise(c.endpoint)
            rel_md = path_to_rel_md.get(a.menu_path) or a.agent_metadata.get("feature_file")
            if rel_md and rel_md not in used_files:
                used_files.add(rel_md)
            else:
                rel_md = self._allocate_unique_feature_file(a.feature_name, a.menu_path, a.menu_path, used_files)
            a.agent_metadata["feature_file"] = rel_md

        # 2. 重新渲染所有单页 Markdown + JSON 与汇总交付物
        os.makedirs(feature_dir, exist_ok=True)
        for a in all_assets:
            rel_md = a.agent_metadata["feature_file"]
            abs_md = os.path.join(self.output_dir, rel_md)
            abs_json = abs_md[:-3] + ".json" if abs_md.endswith(".md") else abs_md + ".json"
            MarkdownExporter.export_feature(a, abs_md, dict_catalog=self.dict_catalog)
            JsonExporter.export_feature(a, abs_json)

        # 若存在缓存的 ProjectBaseline（纯本地读取，不触发 LLM）则一并刷新 GLOBAL_BASELINE.md
        baseline = BaselineDistiller.build_or_load(
            project_root=self.project_root,
            client_root=self.client_root,
            adapter=self.client_adapter,
            model_provider=None,
            use_llm=False,
            dialect_profile=self.dialect_profile,
        )
        if not baseline.is_empty() or self.dict_catalog.runtime_configs or self.dict_catalog.workflows:
            MarkdownExporter.export_global_baseline(baseline, self.dict_catalog, global_baseline_path)

        MarkdownExporter.export_summary_catalog(
            all_assets, catalog_path, dict_catalog=self.dict_catalog, project_baseline=baseline
        )
        JsonExporter.export_all(all_assets, all_json_path)
        CsvExporter.export_test_cases(all_assets, csv_path)
        MarkdownExporter.export_data_dictionary(all_assets, self.dict_catalog, data_dict_path)

        logger.info("[Export] 纯离线重导出完成：共刷新 %s 份单页文档与统一导航 -> %s", len(all_assets), catalog_path)
        return all_assets

    def _persist_asset_incremental(
        self,
        entry: ClientEntry,
        asset: FeatureAsset,
        feature_dir: str,
        cumulative_dict: Dict[str, FeatureAsset],
        catalog_path: str,
        all_json_path: str,
        csv_path: str,
        data_dict_path: Optional[str] = None
    ):
        """O(1) 单页增量落盘：仅持久化当前模块单页 Markdown/JSON（断点续跑自动从 features/*.json 恢复），避免每页 O(N^2) 全量重写总表"""
        with self._export_lock:
            key = asset.menu_path or asset.feature_name
            used_files = {
                (other_a.agent_metadata or {}).get("feature_file")
                for other_k, other_a in cumulative_dict.items()
                if other_k != key and (other_a.agent_metadata or {}).get("feature_file")
            }
            prev_self_file = (cumulative_dict.get(key).agent_metadata or {}).get("feature_file") if key in cumulative_dict else None
            if prev_self_file and prev_self_file not in used_files:
                cand_rel = prev_self_file
            else:
                cand_rel = self._allocate_unique_feature_file(
                    entry.entry_title, entry.route_path, entry.entry_id, used_files
                )

            md_path = os.path.join(self.output_dir, cand_rel.replace("/", os.sep))
            json_path = md_path[:-3] + ".json" if md_path.endswith(".md") else md_path + ".json"
            asset.agent_metadata["feature_file"] = cand_rel
            cumulative_dict[key] = asset

            MarkdownExporter.export_feature(asset, md_path, dict_catalog=self.dict_catalog)
            JsonExporter.export_feature(asset, json_path)

    def _export_final_summary_bundle(
        self,
        cumulative_dict: Dict[str, FeatureAsset],
        catalog_path: str,
        all_json_path: str,
        csv_path: str,
        data_dict_path: Optional[str] = None,
    ) -> None:
        """批量任务收尾一次性导出全部汇总产物，并仅刷新 section_no 发生变化的单页文件"""
        if not cumulative_dict:
            return
        all_assets_final = list(cumulative_dict.values())
        prev_sections = {id(a): a.section_no for a in all_assets_final}
        self.dict_catalog.assign_section_numbers(all_assets_final)

        for a in all_assets_final:
            rel_f = (a.agent_metadata or {}).get("feature_file")
            if not rel_f:
                continue
            abs_md = os.path.join(self.output_dir, rel_f.replace("/", os.sep))
            abs_json = abs_md[:-3] + ".json" if abs_md.endswith(".md") else abs_md + ".json"
            if a.section_no != prev_sections.get(id(a)) or not os.path.isfile(abs_md) or not os.path.isfile(abs_json):
                MarkdownExporter.export_feature(a, abs_md, dict_catalog=self.dict_catalog)
                JsonExporter.export_feature(a, abs_json)

        MarkdownExporter.export_summary_catalog(
            all_assets_final, catalog_path, dict_catalog=self.dict_catalog, project_baseline=self.project_baseline
        )
        JsonExporter.export_all(all_assets_final, all_json_path)
        CsvExporter.export_test_cases(all_assets_final, csv_path)
        if data_dict_path:
            MarkdownExporter.export_data_dictionary(all_assets_final, self.dict_catalog, data_dict_path)

    def run_pipeline(
        self,
        target_entry_id: Optional[str] = None,
        max_entries: Optional[int] = None,
        resume: bool = False,
        workers: int = 1
    ) -> List[FeatureAsset]:
        """执行端到端处理流水线并导出交付资产 (支持断点续跑与可控并发)"""
        run_t0 = time.monotonic()
        usage_fn = getattr(self.model_provider, "get_usage_stats", None)
        usage_before: Dict[str, int] = dict(usage_fn()) if callable(usage_fn) else {}

        entries = self.scan_entries()
        if not entries:
            logger.warning("[Orchestrator] 未发现任何业务入口，请检查客户端路径与适配器配置。")
            return []

        if target_entry_id:
            entries = [
                e for e in entries
                if e.entry_id == target_entry_id
                or target_entry_id in e.entry_title
                or target_entry_id in e.route_path
            ]
            if not entries:
                logger.warning("[Orchestrator] 未找到指定的入口: %s", target_entry_id)
                return []
        elif max_entries:
            entries = entries[:max_entries]

        feature_dir = os.path.join(self.output_dir, "features")
        os.makedirs(feature_dir, exist_ok=True)
        catalog_path = os.path.join(self.output_dir, "README.md")
        all_json_path = os.path.join(self.output_dir, "all_test_cases.json")
        csv_path = os.path.join(self.output_dir, "test_cases_matrix.csv")
        data_dict_path = os.path.join(self.output_dir, "DATA_DICTIONARY.md")
        global_baseline_path = os.path.join(self.output_dir, "GLOBAL_BASELINE.md")

        cumulative_dict = self._load_cumulative_assets(all_json_path, feature_dir=feature_dir)

        # 断点续跑过滤：跳过已有有效结果（Critic 通过且单模块文件存在）的入口
        pending_entries: List[ClientEntry] = []
        skipped_cnt = 0
        for e in entries:
            if resume:
                existing = cumulative_dict.get(e.route_path) or cumulative_dict.get(e.entry_title)
                if existing:
                    meta = existing.agent_metadata or {}
                    critic_ok = meta.get("critic_passed") is not False
                    rel_f = meta.get("feature_file")
                    file_ok = True if not rel_f else os.path.isfile(os.path.join(self.output_dir, rel_f.replace("/", os.sep)))
                    content_ok = (
                        (self.mode == "srs" and (len(existing.business_rules) > 0 or len(existing.data_dictionary) > 0))
                        or len(existing.test_cases) > 0
                    )
                    if critic_ok and file_ok and content_ok:
                        skipped_cnt += 1
                        continue
            pending_entries.append(e)

        # 两波并发排序：Wave 1 主列表/首页先完成并沉淀快环记忆，Wave 2 详情/编辑/报告子页随后并发复用
        def _is_sub_entry(e: ClientEntry) -> bool:
            low_all = f"{e.route_path or ''} {e.entry_title or ''}".lower()
            return any(k in low_all for k in ("detail", "edit", "add", "report", "详情", "编辑", "报告"))

        if len(pending_entries) > 1:
            def _entry_wave_key(e: ClientEntry):
                rp = (e.route_path or "").strip("/")
                segs = [s for s in rp.split("/") if s]
                parent_pfx = "/".join(segs[:-1]).lower() if len(segs) > 1 else rp.lower()
                return (1 if _is_sub_entry(e) else 0, parent_pfx, rp.lower())

            pending_entries.sort(key=_entry_wave_key)

        workers = max(1, workers)
        mem_desc = "ON" if self.memory_store else "OFF"
        mode_desc = f"MaxSteps={self.max_steps} | Memory={mem_desc} | Workers={workers} | Resume={'ON' if resume else 'OFF'}"
        logger.info("[Orchestrator] 目标工程: %s | 客户端目录: %s", self.project_root, self.client_root)
        logger.info(
            "[Orchestrator] 后端已索引路由数: %s | 已加载字典: %s / 菜单节点: %s / 角色: %s / 流程: %s | "
            "总入口: %s | 断点跳过: %s | 待处理: %s | 模式: %s",
            len(self.registered_routes),
            len(self.dict_catalog.dictionaries),
            len(self.dict_catalog.menus),
            len(self.dict_catalog.roles),
            len(self.dict_catalog.workflows),
            len(entries),
            skipped_cnt,
            len(pending_entries),
            mode_desc,
        )

        if not pending_entries:
            all_assets = list(cumulative_dict.values())
            self._export_final_summary_bundle(
                cumulative_dict, catalog_path, all_json_path, csv_path, data_dict_path
            )
            cached_baseline = self.project_baseline or BaselineDistiller.build_or_load(
                project_root=self.project_root,
                client_root=self.client_root,
                adapter=self.client_adapter,
                model_provider=None,
                use_llm=False,
                dialect_profile=self.dialect_profile,
            )
            if (cached_baseline and not cached_baseline.is_empty()) or self.dict_catalog.runtime_configs or self.dict_catalog.workflows:
                MarkdownExporter.export_global_baseline(cached_baseline, self.dict_catalog, global_baseline_path)
            logger.info("[Orchestrator] 所有目标入口均已完成（已通过断点续跑跳过）。")
            return all_assets

        # Phase 0 懒加载：存在待处理入口时，在并发处理前构建/加载一次工程全局基座
        baseline = self._ensure_project_baseline()
        if not baseline.is_empty() or self.dict_catalog.runtime_configs or self.dict_catalog.workflows:
            MarkdownExporter.export_global_baseline(baseline, self.dict_catalog, global_baseline_path)

        generated_assets: List[FeatureAsset] = []
        failed_entries: List[Dict[str, str]] = []

        def process_one(idx: int, entry: ClientEntry):
            cur_thread = threading.current_thread()
            orig_tname = cur_thread.name
            cur_thread.name = (entry.entry_title or entry.route_path or f"entry-{idx}")[:24]
            entry_t0 = time.monotonic()
            try:
                logger.info("[%s/%s] 正在分析: %s (%s)...", idx, len(pending_entries), entry.entry_title, entry.route_path)
                asset = self.build_feature(entry)
                asset.agent_metadata["duration_ms"] = int((time.monotonic() - entry_t0) * 1000)
                self._persist_asset_incremental(
                    entry, asset, feature_dir, cumulative_dict, catalog_path, all_json_path, csv_path, data_dict_path
                )
                logger.info(
                    "✓ [%s] 完成: %s 条规则, %s 条测试用例 (%sms)",
                    entry.entry_title,
                    len(asset.business_rules),
                    len(asset.test_cases),
                    asset.agent_metadata["duration_ms"],
                )
                return asset
            finally:
                cur_thread.name = orig_tname

        try:
            if workers == 1 or len(pending_entries) == 1:
                for idx, entry in enumerate(pending_entries, 1):
                    try:
                        generated_assets.append(process_one(idx, entry))
                    except Exception as e:
                        logger.error("✗ [%s] 处理失败: %s", entry.entry_title, e)
                        failed_entries.append({"entry": entry.entry_title, "route": entry.route_path, "error": str(e)})
            else:
                # 真正按两波并发调度：Wave 1 (主列表/首页) 全部完成落盘记忆后，再并发提交 Wave 2 (详情/编辑/报告子页)
                indexed = list(enumerate(pending_entries, 1))
                wave1 = [(i, e) for i, e in indexed if not _is_sub_entry(e)]
                wave2 = [(i, e) for i, e in indexed if _is_sub_entry(e)]
                waves = [w for w in (wave1, wave2) if w]
                with ThreadPoolExecutor(max_workers=workers) as executor:
                    for wave_idx, wave in enumerate(waves, 1):
                        if len(waves) > 1:
                            logger.info("[Orchestrator] 启动并发第 %s/%s 波 (%s 个入口)...", wave_idx, len(waves), len(wave))
                        future_map = {
                            executor.submit(process_one, idx, entry): entry
                            for idx, entry in wave
                        }
                        for fut in as_completed(future_map):
                            entry = future_map[fut]
                            try:
                                generated_assets.append(fut.result())
                            except Exception as e:
                                logger.error("✗ [%s] 处理失败: %s", entry.entry_title, e)
                                failed_entries.append({"entry": entry.entry_title, "route": entry.route_path, "error": str(e)})
        finally:
            # 统一在收尾一次性导出全部汇总产物 (README / all_test_cases.json / CSV / DATA_DICTIONARY)，消除 O(N^2) 写盘
            if generated_assets:
                self._export_final_summary_bundle(
                    cumulative_dict, catalog_path, all_json_path, csv_path, data_dict_path
                )

        # 计算本次运行账单并落盘轻量 run_summary.json
        elapsed_s = round(time.monotonic() - run_t0, 2)
        usage_after: Dict[str, int] = dict(usage_fn()) if callable(usage_fn) else {}
        usage_keys = ("calls", "prompt_tokens", "completion_tokens", "total_tokens", "retries", "length_truncations", "json_repairs")
        usage_delta = {k: max(0, int(usage_after.get(k, 0)) - int(usage_before.get(k, 0))) for k in usage_keys}

        gen_cnt = len(generated_assets)
        first_pass_cnt = sum(1 for a in generated_assets if (a.agent_metadata or {}).get("critic_first_pass"))
        final_pass_cnt = sum(1 for a in generated_assets if (a.agent_metadata or {}).get("critic_passed"))
        avg_steps = round(
            sum(int((a.agent_metadata or {}).get("steps_taken") or 1) for a in generated_assets) / gen_cnt, 2
        ) if gen_cnt else 0.0
        top_slow = [
            {
                "entry": a.feature_name,
                "route": a.menu_path,
                "duration_ms": int((a.agent_metadata or {}).get("duration_ms") or 0),
                "steps": int((a.agent_metadata or {}).get("steps_taken") or 1),
            }
            for a in sorted(
                generated_assets,
                key=lambda x: int((x.agent_metadata or {}).get("duration_ms") or 0),
                reverse=True,
            )[:5]
        ]

        summary_path = os.path.join(self.output_dir, "run_summary.json")
        summary_payload: Dict[str, Any] = {
            "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "project_root": self.project_root,
            "mode": self.mode,
            "workers": workers,
            "elapsed_seconds": elapsed_s,
            "entries": {
                "total": len(entries),
                "skipped_resume": skipped_cnt,
                "succeeded": gen_cnt,
                "failed": len(failed_entries),
            },
            "usage": usage_delta,
            "quality": {
                "critic_first_pass": first_pass_cnt,
                "critic_final_pass": final_pass_cnt,
                "avg_steps": avg_steps,
            },
            "failed_entries": failed_entries,
            "top_slow_entries": top_slow,
        }
        try:
            tmp_sum = f"{summary_path}.tmp.{os.getpid()}.{threading.get_ident()}"
            with open(tmp_sum, "w", encoding="utf-8") as sf:
                json.dump(summary_payload, sf, ensure_ascii=False, indent=2)
            os.replace(tmp_sum, summary_path)
        except Exception as exc:
            logger.warning("[Orchestrator] 写入 run_summary.json 失败: %s", exc)

        print(f"\n==========================================")
        print(f"🎉 处理完成！本次成功 {gen_cnt} 个，失败 {len(failed_entries)} 个，累计总计 {len(cumulative_dict)} 个功能 | 耗时 {elapsed_s:.2f}s | 导出至: {self.output_dir}")
        if usage_delta["calls"] > 0:
            print(
                f"  - 模型用量: 调用 {usage_delta['calls']} 次 | "
                f"Tokens={usage_delta['total_tokens']} (in={usage_delta['prompt_tokens']}, out={usage_delta['completion_tokens']}) | "
                f"重试={usage_delta['retries']} | 截断={usage_delta['length_truncations']} | JSON修复={usage_delta['json_repairs']}"
            )
        if gen_cnt > 0:
            print(f"  - 质量概览: Critic 首过 {first_pass_cnt}/{gen_cnt} | 终过 {final_pass_cnt}/{gen_cnt} | 平均轮次 {avg_steps}")
        print(f"  - 总览文档: {catalog_path}")
        if os.path.isfile(global_baseline_path):
            print(f"  - 全局基线: {global_baseline_path}")
        if os.path.isfile(data_dict_path):
            print(f"  - 全局字典: {data_dict_path}")
        print(f"  - 完整 JSON: {all_json_path}")
        print(f"  - Excel/CSV: {csv_path}")
        if os.path.isfile(summary_path):
            print(f"  - 运行账单: {summary_path}")
        if failed_entries:
            print(f"  - 失败清单 (可用 --resume 续跑): {len(failed_entries)} 项")
            for fe in failed_entries[:10]:
                print(f"    * {fe['entry']} ({fe['route']}): {fe['error'][:120]}")
        print(f"==========================================")

        return generated_assets

    @staticmethod
    def _format_locked_skeleton(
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

    def _format_client_rules(self, rules: UIRules) -> str:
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

    MAX_BACKEND_SLICE_CHARS = 18000
    MAX_SINGLE_SNIPPET_CHARS = 4000

    def _format_backend_slices(self, slices: List[BackendSlice]) -> str:
        text, _included = self._format_backend_slices_with_files(slices)
        return text

    def _format_backend_slices_with_files(self, slices: List[BackendSlice]) -> Tuple[str, Set[str]]:
        if not slices:
            return "未关联或未检测到后端调用切片。", set()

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
                if item.name in self.noise_backend_symbols:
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
            # 优先级: depth 0 Controller -> depth 1 Service -> MyBatis XML/Entity -> depth >= 2 DAO/工具
            # 同时对单个巨型文件切片做 4000 字符上限，防止单份超大 XML 独占预算并饿死 Controller/Service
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
                if len(trimmed_code) > self.MAX_SINGLE_SNIPPET_CHARS:
                    trimmed_code = (
                        trimmed_code[:self.MAX_SINGLE_SNIPPET_CHARS]
                        + "\n// ... (单文件切片已截断，可按需使用 read_code_lines 补读)"
                    )
                block = f"#### `{name}` ({fpath}:{sline}-{eline})\n```{lang}\n{trimmed_code}\n```"
                if used_chars + len(block) > self.MAX_BACKEND_SLICE_CHARS and used_chars > 0:
                    omitted += 1
                    continue
                parts.append(block)
                included_files.add(fpath)
                used_chars += len(block)
            if omitted > 0:
                parts.append(f"\n// ... (另有 {omitted} 个深层代码片段已截断，可按需使用 read_code_lines 补读)")

        return "\n".join(parts), included_files
