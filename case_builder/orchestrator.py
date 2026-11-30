import datetime
import logging
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Set, Tuple

from .agent.critic import EvidenceContext
from .agent.investigator import AgenticInvestigator
from .agent.toolkit import LocalCodeGraphToolkit
from .analyzer import ProjectAnalyzer
from .client.base import ClientEntry, NetworkCall, ProjectBaseline, UIRules
from .exporter.markdown_exporter import MarkdownExporter
from .exporter.repository import AssetRepository
from .graph.graph_slicer import BackendSlice
from .knowledge import BaselineDistiller, DictCatalog, IDictProvider
from .memory import ProjectMemoryStore
from .model.entities import FeatureAsset, FieldDictionaryEntity
from .model.prompts import USER_PROMPT_TEMPLATE
from .model.provider import IModelProvider
from .utils import atomic_write_json

logger = logging.getLogger(__name__)


class PipelineOrchestrator:
    """
    核心调度微内核 (Pipeline Orchestrator)：
    组合 ProjectAnalyzer（纯静态分析内核）+ AgenticInvestigator（内循环 I）+
    ProjectMemoryStore（实证项目记忆）+ AssetRepository（持久化与导出），
    负责并发先锋波调度、断点续跑与运行账单统计。
    """

    NOISE_BACKEND_SYMBOLS = ProjectAnalyzer.NOISE_BACKEND_SYMBOLS
    MAX_BACKEND_SLICE_CHARS = ProjectAnalyzer.DEFAULT_MAX_BACKEND_SLICE_CHARS
    MAX_SINGLE_SNIPPET_CHARS = ProjectAnalyzer.DEFAULT_MAX_SINGLE_SNIPPET_CHARS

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
        self.analyzer = ProjectAnalyzer(
            project_root=project_root,
            client_dir=client_dir,
            framework=framework,
            auto_index=auto_index,
            include_standalone=include_standalone,
            dict_file=dict_file,
            context_file=context_file,
            dict_provider=dict_provider,
            include_patterns=include_patterns,
            exclude_patterns=exclude_patterns,
            only_menu=only_menu,
            changed_since=changed_since,
            noise_backend_symbols=noise_backend_symbols,
            profile_path=profile_path,
        )
        self.project_root = self.analyzer.project_root
        self.client_root = self.analyzer.client_root
        self.dialect_profile = self.analyzer.dialect_profile
        self.profile_source_path = self.analyzer.profile_source_path
        self.framework = self.analyzer.framework
        self.include_standalone = self.analyzer.include_standalone
        self.dict_file = self.analyzer.dict_file
        self.context_file = self.analyzer.context_file
        self.include_patterns = self.analyzer.include_patterns
        self.exclude_patterns = self.analyzer.exclude_patterns
        self.only_menu = self.analyzer.only_menu
        self.changed_since = self.analyzer.changed_since
        self.noise_backend_symbols = self.analyzer.noise_backend_symbols
        self.MAX_BACKEND_SLICE_CHARS = self.analyzer.max_backend_slice_chars
        self.MAX_SINGLE_SNIPPET_CHARS = self.analyzer.max_single_snippet_chars

        self.client_adapter = self.analyzer.client_adapter
        self.normalizer = self.analyzer.normalizer
        self.slicer = self.analyzer.slicer
        self.registered_routes = self.analyzer.registered_routes
        self.dict_catalog = self.analyzer.dict_catalog

        self.model_provider = model_provider
        self.output_dir = output_dir or os.path.join(self.project_root, "output_cases")
        self.max_steps = max(1, max_steps)
        self.max_critic_retries = max(0, max_critic_retries)
        self.mode = mode if mode in ("full", "srs") else "full"

        self._baseline_lock = threading.Lock()
        self.project_baseline: Optional[ProjectBaseline] = None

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
        self.repository = AssetRepository(self.output_dir, self.dict_catalog)

    # ── 向后兼容代理方法（供已有单测与外部调用方复用） ──
    @staticmethod
    def _resolve_project_root(raw_root: str) -> str:
        return ProjectAnalyzer.resolve_project_root(raw_root)

    def scan_entries(self) -> List[ClientEntry]:
        return self.analyzer.scan_entries()

    def _get_git_changed_files(self, git_ref: str) -> Set[str]:
        return self.analyzer.get_git_changed_files(git_ref, run_fn=subprocess.run)

    def _filter_entries_by_git_changes(self, entries: List[ClientEntry], git_ref: str) -> List[ClientEntry]:
        return self.analyzer.filter_entries_by_git_changes(entries, git_ref)

    def _extract_and_slice_full(self, entry: ClientEntry):
        return self.analyzer.extract_and_slice(entry, memory_store=self.memory_store)

    def _extract_and_slice(self, entry: ClientEntry):
        return self._extract_and_slice_full(entry)[:4]

    def _match_and_slice_call(self, raw_path: str, http_method: str, fallback_external: bool = True) -> Optional[BackendSlice]:
        return self.analyzer.match_and_slice_call(raw_path, http_method, fallback_external=fallback_external)

    @staticmethod
    def _format_locked_skeleton(network_calls: List[NetworkCall], backend_slices: List[BackendSlice]) -> str:
        return ProjectAnalyzer.format_locked_skeleton(network_calls, backend_slices)

    def _format_client_rules(self, rules: UIRules) -> str:
        return ProjectAnalyzer.format_client_rules(rules)

    def _format_backend_slices_with_files(self, slices: List[BackendSlice]) -> Tuple[str, Set[str]]:
        return ProjectAnalyzer.format_backend_slices_with_files(
            slices,
            noise_symbols=getattr(self, "noise_backend_symbols", ProjectAnalyzer.NOISE_BACKEND_SYMBOLS),
            max_total_chars=getattr(self, "MAX_BACKEND_SLICE_CHARS", ProjectAnalyzer.DEFAULT_MAX_BACKEND_SLICE_CHARS),
            max_single_chars=getattr(self, "MAX_SINGLE_SNIPPET_CHARS", ProjectAnalyzer.DEFAULT_MAX_SINGLE_SNIPPET_CHARS),
        )

    def _format_backend_slices(self, slices: List[BackendSlice]) -> str:
        text, _included = self._format_backend_slices_with_files(slices)
        return text

    @staticmethod
    def _collect_dict_codes(ui_rules: UIRules) -> List[str]:
        return ProjectAnalyzer.collect_dict_codes(ui_rules)

    @staticmethod
    def _build_prefused_fields(ui_rules: UIRules, dict_catalog: Optional[DictCatalog] = None) -> List[FieldDictionaryEntity]:
        return ProjectAnalyzer.build_prefused_fields(ui_rules, dict_catalog)

    @staticmethod
    def _merge_deterministic_srs(
        asset: FeatureAsset,
        ui_rules: UIRules,
        network_calls: List[NetworkCall],
        backend_slices: List[BackendSlice],
        dict_catalog: Optional[DictCatalog] = None,
    ):
        ProjectAnalyzer.merge_deterministic_srs(asset, ui_rules, network_calls, backend_slices, dict_catalog=dict_catalog)

    @staticmethod
    def _safe_filename(entry_title: str) -> str:
        return AssetRepository.safe_filename(entry_title)

    @staticmethod
    def _sanitize_template_url_noise(text: str) -> str:
        return AssetRepository.sanitize_template_url_noise(text)

    @classmethod
    def _allocate_unique_feature_file(cls, title: str, route_path: str, entry_id: str, used_files: set) -> str:
        return AssetRepository.allocate_unique_feature_file(title, route_path, entry_id, used_files)

    def reexport_assets(self) -> List[FeatureAsset]:
        return self.repository.reexport_all(
            project_root=self.project_root,
            client_root=self.client_root,
            client_adapter=self.client_adapter,
            dialect_profile=self.dialect_profile,
        )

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

    def build_feature(self, entry: ClientEntry) -> FeatureAsset:
        """端到端构建单个业务功能点的业务规则矩阵与测试用例"""
        ui_rules, network_calls, backend_slices, anomalies, unresolved_api_imports = self._extract_and_slice_full(entry)

        client_rules_text = self._format_client_rules(ui_rules)
        client_snippets_text = "\n\n".join(ui_rules.raw_snippets) if ui_rules.raw_snippets else "无额外脚本片段"
        backend_slice_text, included_backend_files = self._format_backend_slices_with_files(backend_slices)
        net_summary = "; ".join([f"{c.method} {c.path}" for c in network_calls]) or "无显式网络调用"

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
            backend_slice_text=backend_slice_text,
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
        for inc_file in sorted(included_backend_files):
            toolkit.register_observed_file(inc_file)

        expected_action_names = list(dict.fromkeys(
            a.name.strip() for a in ui_rules.actions if a.name and a.name.strip()
        ))

        raw_source_corpus = "\n\n".join(filter(None, [client_rules_text, client_snippets_text, backend_slice_text]))
        evidence_ctx = EvidenceContext(
            observed_files=toolkit.get_observed_files(),
            network_calls=network_calls,
            backend_slices=backend_slices,
            unresolved_dict_codes=unresolved_dict_codes,
            field_label_to_dict={
                f.label.strip().lower(): f.dict_code
                for f in prefused_fields
                if f.label and f.dict_code
            },
            expected_field_labels=[
                f.label.strip()
                for f in prefused_fields
                if f.label and (f.required or f.dict_code)
            ],
            expected_action_names=expected_action_names,
            known_roles=known_roles,
            source_corpus=raw_source_corpus,
            project_root=self.project_root,
            client_root=self.client_root,
        )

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
            deterministic_merger=_pre_critic_merge,
            evidence_context=evidence_ctx,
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

    @staticmethod
    def _is_sub_entry(e: ClientEntry) -> bool:
        low_all = f"{e.route_path or ''} {e.entry_title or ''}".lower()
        return any(k in low_all for k in ("detail", "edit", "add", "report", "详情", "编辑", "报告"))

    def _split_pioneer_waves(self, pending_entries: List[ClientEntry]) -> List[List[Tuple[int, ClientEntry]]]:
        """
        依赖图先锋波调度：
        - 优先按共享未解析 API 文件分组，每组挑选 1 个代表（优先主列表页）进 Wave 1 探明接口映射并沉淀记忆；
        - 无未解析 API 文件时按路由域分组，主列表/首页进 Wave 1，详情/编辑/报告子页进 Wave 2。
        """
        indexed = list(enumerate(pending_entries, 1))
        wave1: List[Tuple[int, ClientEntry]] = []
        wave2: List[Tuple[int, ClientEntry]] = []
        seen_api_pioneer: Set[Tuple[str, ...]] = set()

        for idx, entry in indexed:
            is_sub = self._is_sub_entry(entry)
            unresolved_keys: Tuple[str, ...] = ()
            try:
                _calls, unres = self.client_adapter.extract_network_calls_with_unresolved(
                    self.client_root, entry.component_path
                )
                if unres:
                    unresolved_keys = tuple(sorted(unres.keys()))
            except Exception:
                pass

            if unresolved_keys:
                if unresolved_keys not in seen_api_pioneer and not is_sub:
                    seen_api_pioneer.add(unresolved_keys)
                    wave1.append((idx, entry))
                else:
                    wave2.append((idx, entry))
            else:
                if is_sub:
                    wave2.append((idx, entry))
                else:
                    wave1.append((idx, entry))

        return [w for w in (wave1, wave2) if w]

    def run_pipeline(
        self,
        target_entry_id: Optional[str] = None,
        max_entries: Optional[int] = None,
        resume: bool = False,
        workers: int = 1,
    ) -> List[FeatureAsset]:
        """执行端到端处理流水线并导出交付资产 (支持断点续跑与先锋波并发)"""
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

        os.makedirs(self.repository.feature_dir, exist_ok=True)
        cumulative_dict = self.repository.load_cumulative_assets()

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

        if len(pending_entries) > 1:
            def _entry_wave_key(e: ClientEntry):
                rp = (e.route_path or "").strip("/")
                segs = [s for s in rp.split("/") if s]
                parent_pfx = "/".join(segs[:-1]).lower() if len(segs) > 1 else rp.lower()
                return (1 if self._is_sub_entry(e) else 0, parent_pfx, rp.lower())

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
            self.repository.export_summary_bundle(cumulative_dict, project_baseline=self.project_baseline)
            cached_baseline = self.project_baseline or BaselineDistiller.build_or_load(
                project_root=self.project_root,
                client_root=self.client_root,
                adapter=self.client_adapter,
                model_provider=None,
                use_llm=False,
                dialect_profile=self.dialect_profile,
            )
            if (cached_baseline and not cached_baseline.is_empty()) or self.dict_catalog.runtime_configs or self.dict_catalog.workflows:
                MarkdownExporter.export_global_baseline(cached_baseline, self.dict_catalog, self.repository.global_baseline_path)
            logger.info("[Orchestrator] 所有目标入口均已完成（已通过断点续跑跳过）。")
            return all_assets

        baseline = self._ensure_project_baseline()
        if not baseline.is_empty() or self.dict_catalog.runtime_configs or self.dict_catalog.workflows:
            MarkdownExporter.export_global_baseline(baseline, self.dict_catalog, self.repository.global_baseline_path)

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
                self.repository.persist_incremental(entry, asset, cumulative_dict)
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
                waves = self._split_pioneer_waves(pending_entries)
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
            if generated_assets:
                self.repository.export_summary_bundle(cumulative_dict, project_baseline=self.project_baseline)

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
            atomic_write_json(summary_path, summary_payload)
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
        print(f"  - 总览文档: {self.repository.catalog_path}")
        if os.path.isfile(self.repository.global_baseline_path):
            print(f"  - 全局基线: {self.repository.global_baseline_path}")
        if os.path.isfile(self.repository.data_dict_path):
            print(f"  - 全局字典: {self.repository.data_dict_path}")
        print(f"  - 完整 JSON: {self.repository.all_json_path}")
        print(f"  - Excel/CSV: {self.repository.csv_path}")
        if os.path.isfile(summary_path):
            print(f"  - 运行账单: {summary_path}")
        if failed_entries:
            print(f"  - 失败清单 (可用 --resume 续跑): {len(failed_entries)} 项")
            for fe in failed_entries[:10]:
                print(f"    * {fe['entry']} ({fe['route']}): {fe['error'][:120]}")
        print(f"==========================================")

        return generated_assets
