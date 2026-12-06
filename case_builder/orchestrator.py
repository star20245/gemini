import asyncio
import datetime
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Set, Tuple

from .agent.critic import EvidenceContext
from .agent.evidence_ledger import EvidenceLedger
from .agent.investigator import AgenticInvestigator
from .agent.toolkit import LocalCodeGraphToolkit
from .analyzer import ProjectAnalyzer
from .client.base import ClientEntry, ProjectBaseline
from .config import EntryEvidenceBundle, PipelineConfig
from .exporter.markdown_exporter import MarkdownExporter
from .exporter.repository import AssetRepository, DeliveryRejected
from .facts import VerifiedFactStore
from .knowledge import BaselineDistiller, IDictProvider
from .model.entities import CRITIC_GATE_VERSION, FeatureAsset
from .model.prompts import USER_PROMPT_TEMPLATE
from .model.provider import IModelProvider, record_llm_timings, summarize_llm_timings
from .repo_index import RepoIndex
from .utils import atomic_write_json

logger = logging.getLogger(__name__)


class PipelineOrchestrator:
    """
    核心调度微内核 (Pipeline Orchestrator)：
    组合 ProjectAnalyzer（纯静态分析内核）+ AgenticInvestigator（内循环 I）+
    VerifiedFactStore（统一实证事实库）+ AssetRepository（持久化与导出），
    负责并发调度、断点续跑与运行账单统计。
    """

    def __init__(
        self,
        project_root: Optional[str] = None,
        model_provider: Optional[IModelProvider] = None,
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
        verify_sql_dicts: bool = True,
        semantic_critic: str = "strict",
        verifier_provider: Optional[IModelProvider] = None,
        *,
        config: Optional[PipelineConfig] = None,
    ):
        from .knowledge.sql_mapping import discover_dictionary_mappings

        cfg = config or PipelineConfig(
            project_root=project_root or ".",
            client_dir=client_dir,
            framework=framework,
            output_dir=output_dir,
            auto_index=auto_index,
            max_steps=max_steps,
            max_critic_retries=max_critic_retries,
            mode=mode,
            include_standalone=include_standalone,
            dict_file=dict_file,
            context_file=context_file,
            include_patterns=include_patterns,
            exclude_patterns=exclude_patterns,
            only_menu=only_menu,
            changed_since=changed_since,
            noise_backend_symbols=noise_backend_symbols,
            profile_path=profile_path,
            use_memory=use_memory,
            clear_memory=clear_memory,
            memory_path=memory_path,
            verify_sql_dicts=verify_sql_dicts,
            semantic_critic=semantic_critic,
        )
        self.config = cfg

        resolved_root = ProjectAnalyzer.resolve_project_root(os.path.abspath(cfg.project_root))
        shared_repo_index = RepoIndex(resolved_root)
        self.fact_store = VerifiedFactStore(
            resolved_root,
            resolved_root,
            facts_path=cfg.memory_path,
            clear=(cfg.clear_memory and cfg.use_memory),
            load_existing=cfg.use_memory,
        )

        sql_result = None
        if dict_provider is None and cfg.verify_sql_dicts is not False:
            sql_result = discover_dictionary_mappings(
                resolved_root,
                model_provider,
                fact_store=self.fact_store if cfg.use_memory else None,
                repo_index=shared_repo_index,
                use_cache=True,
                write_cache=cfg.use_memory,
            )
        self.analyzer = ProjectAnalyzer(
            config=cfg,
            project_root=resolved_root if sql_result is not None else cfg.project_root,
            dict_provider=dict_provider,
            sql_dictionary_result=sql_result,
            repo_index=shared_repo_index,
        )
        self.fact_store.client_root = os.path.abspath(self.client_root)

        self.model_provider = model_provider
        self.output_dir = cfg.output_dir or os.path.join(self.project_root, "output_cases")
        self.max_steps = max(1, cfg.max_steps)
        self.max_critic_retries = max(0, cfg.max_critic_retries)
        self.mode = cfg.mode if cfg.mode in ("full", "srs") else "full"

        self._baseline_lock = threading.Lock()
        self.project_baseline: Optional[ProjectBaseline] = None

        self.investigator = (
            AgenticInvestigator(
                model_provider,
                self.max_steps,
                self.max_critic_retries,
                semantic_critic=cfg.semantic_critic,
                verifier_provider=verifier_provider,
                adaptive_explore=cfg.adaptive_explore,
                split_stage2_parallel=cfg.split_stage2_parallel,
                include_user_rules=cfg.include_user_rules,
            )
            if model_provider is not None else None
        )
        self.repository = AssetRepository(self.output_dir, self.dict_catalog)
        self.last_failed_entries: List[Dict[str, str]] = []

    @property
    def project_root(self) -> str:
        return self.analyzer.project_root

    @property
    def client_root(self) -> str:
        return self.analyzer.client_root

    @property
    def dialect_profile(self):
        return self.analyzer.dialect_profile

    @property
    def profile_source_path(self) -> Optional[str]:
        return self.analyzer.profile_source_path

    @property
    def framework(self) -> str:
        return self.analyzer.framework

    @property
    def include_standalone(self) -> bool:
        return self.analyzer.include_standalone

    @property
    def dict_file(self) -> Optional[str]:
        return self.analyzer.dict_file

    @property
    def context_file(self) -> Optional[str]:
        return self.analyzer.context_file

    @property
    def include_patterns(self) -> List[str]:
        return self.analyzer.include_patterns

    @property
    def exclude_patterns(self) -> List[str]:
        return self.analyzer.exclude_patterns

    @property
    def only_menu(self) -> bool:
        return self.analyzer.only_menu

    @property
    def changed_since(self) -> Optional[str]:
        return self.analyzer.changed_since

    @property
    def client_adapter(self):
        return self.analyzer.client_adapter

    @property
    def normalizer(self):
        return self.analyzer.normalizer

    @property
    def slicer(self):
        return self.analyzer.slicer

    @property
    def registered_routes(self):
        return self.analyzer.registered_routes

    @property
    def dict_catalog(self):
        return self.analyzer.dict_catalog

    def scan_entries(self) -> List[ClientEntry]:
        return self.analyzer.scan_entries()

    def _model_usage(self) -> Dict[str, int]:
        usage = getattr(self.model_provider, "get_usage_stats", None)
        return dict(usage()) if callable(usage) else {}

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
                    repo_index=self.analyzer.repo_index,
                    fact_store=self.fact_store if self.config.use_memory else None,
                    use_cache=self.config.use_memory,
                )
        return self.project_baseline

    def _prepare_feature_bundle(self, entry: ClientEntry) -> Dict[str, Any]:
        """构建单入口证据包、证据账本与只读工具箱（供同步/异步复用）"""
        ui_rules, network_calls, backend_slices, anomalies, unresolved_api_imports = self.analyzer.extract_and_slice(
            entry,
            fact_store=self.fact_store if self.config.use_memory else None,
            model_provider=self.model_provider if self.config.use_memory else None,
        )

        client_snippets_text = "\n\n".join(ui_rules.raw_snippets) if ui_rules.raw_snippets else "无额外脚本片段"
        backend_slice_text, included_backend_ranges = self.analyzer.format_backend_slices_with_ranges(
            backend_slices, noise_symbols=self.analyzer.noise_backend_symbols,
            max_total_chars=self.analyzer.max_backend_slice_chars,
            max_single_chars=self.analyzer.max_single_snippet_chars,
            repo_index=self.analyzer.repo_index,
        )
        evidence_manifest_text = self.analyzer.build_evidence_manifest(
            entry,
            ui_rules,
            network_calls,
            backend_slices,
            unresolved_api_imports=unresolved_api_imports,
            observed_backend_files=set(included_backend_ranges.keys()),
        )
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
        referenced_dict_codes = self.analyzer.collect_dict_codes(ui_rules)
        dict_context_text = self.dict_catalog.format_for_prompt(referenced_dict_codes) if referenced_dict_codes else ""
        baseline = self._ensure_project_baseline()
        baseline_text = baseline.format_for_prompt(client_snippets_text) if not baseline.is_empty() else ""

        user_prompt = USER_PROMPT_TEMPLATE.format(
            feature_title=entry.entry_title,
            menu_path=entry.route_path,
            component_path=entry.component_path,
            network_calls_summary=net_summary,
            evidence_manifest_text=evidence_manifest_text,
            client_snippets_text=client_snippets_text,
            backend_slice_text=backend_slice_text,
        )
        locked_skeleton_text = self.analyzer.format_locked_skeleton(network_calls, backend_slices)
        if locked_skeleton_text:
            user_prompt += f"\n\n【已锁定的确定性主键骨架 (禁止改名或加括号注释，仅补齐语义字段)】\n{locked_skeleton_text}"
        child_entry_refs = list(getattr(ui_rules, "child_entry_refs", None) or [])
        if child_entry_refs:
            nav_lines = [
                f"- `{ref.get('entry_title', '')}` (`{ref.get('route_path', '')}`) -> `{ref.get('component_path', '')}`"
                for ref in child_entry_refs[:15]
            ]
            user_prompt += (
                "\n\n【嵌套独立子页面导航 (已独立建档，勿重复展开其内部细节；本页仅描述容器页签编排与跨页联动)】\n"
                + "\n".join(nav_lines)
            )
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
        if self.config.use_memory:
            memory_context_text = self.fact_store.format_context_for_prompt(
                entry=entry,
                ui_rules=ui_rules,
                network_calls=network_calls,
                unresolved_api_imports=unresolved_api_imports,
                max_chars=2500,
            )
            if memory_context_text:
                user_prompt += f"\n\n【项目实证记忆与历史避坑参考 (经源码指纹与确定性校验)】\n{memory_context_text}"

        unresolved_dict_codes = [
            code for code in referenced_dict_codes
            if not (self.dict_catalog.get(code) and self.dict_catalog.get(code).items)
        ]

        ledger = EvidenceLedger(
            self.project_root,
            self.client_root,
            repo_index=self.analyzer.repo_index,
        )
        toolkit = LocalCodeGraphToolkit(
            self.project_root,
            self.client_root,
            dialect_profile=self.dialect_profile,
            graph_slicer=self.slicer,
            focus_dir=os.path.dirname(entry.component_path or ""),
            ledger=ledger,
            repo_index=self.analyzer.repo_index,
        )
        source_blocks = list(getattr(ui_rules, "source_blocks", None) or [])
        if source_blocks:
            sb_files = set()
            for sb in source_blocks:
                sb_files.add(sb.rel_path.replace("\\", "/"))
                ledger.register_range(sb.rel_path, start_line=sb.start_line, end_line=sb.end_line, origin="initial")
            if entry.component_path and entry.component_path.replace("\\", "/") not in sb_files:
                ledger.register_range(entry.component_path, origin="initial")
            for agg_comp in ui_rules.aggregated_components:
                if agg_comp.replace("\\", "/") not in sb_files:
                    ledger.register_range(agg_comp, origin="initial")
        else:
            ledger.register_range(entry.component_path, origin="initial")
            for agg_comp in ui_rules.aggregated_components:
                ledger.register_range(agg_comp, origin="initial")

        if baseline_text:
            for bfile in baseline.source_files:
                ledger.register_range(bfile, origin="initial")
        comp_dirs = [os.path.dirname(entry.component_path)]
        for agg_comp in ui_rules.aggregated_components:
            agg_dir = os.path.dirname(agg_comp)
            if agg_dir and agg_dir not in comp_dirs:
                comp_dirs.append(agg_dir)
        sb_rel_set = {sb.rel_path.replace("\\", "/") for sb in source_blocks}
        for comp_dir in comp_dirs:
            for extra in ("custom.js", "custom.ts", "config.js", "rules.js"):
                extra_rel = os.path.join(comp_dir, extra).replace("\\", "/")
                if extra_rel not in sb_rel_set and os.path.isfile(os.path.join(self.client_root, extra_rel)):
                    ledger.register_range(extra_rel, origin="initial")
        for call in network_calls:
            if call.api_file:
                ledger.register_range(call.api_file, origin="initial")
        for inc_file, inc_ranges in sorted(included_backend_ranges.items()):
            if inc_ranges is None:
                ledger.register_range(inc_file, origin="initial")
            else:
                for s_ln, e_ln in inc_ranges:
                    ledger.register_range(inc_file, start_line=s_ln, end_line=e_ln, origin="initial")

        raw_source_corpus = "\n\n".join(filter(None, [client_snippets_text, backend_slice_text]))
        ledger.record_corpus(raw_source_corpus)
        evidence_ctx = EvidenceContext(
            observed_files=toolkit.get_observed_files(),
            observed_ranges=toolkit.get_observed_ranges(),
            network_calls=network_calls,
            backend_slices=backend_slices,
            unresolved_dict_codes=unresolved_dict_codes,
            known_roles=known_roles,
            source_corpus=raw_source_corpus,
            project_root=self.project_root,
            client_root=self.client_root,
            repo_index=self.analyzer.repo_index,
            has_high_anomalies=any(a.severity == "HIGH" for a in anomalies),
            supplemental_context=self.analyzer.client_adapter.extract_verification_context(raw_source_corpus),
        )

        bundle = EntryEvidenceBundle(
            entry=entry,
            base_user_prompt=user_prompt,
            evidence_context=evidence_ctx,
            anomalies=anomalies,
            network_calls=network_calls,
            backend_slices=backend_slices,
            dict_context_text=dict_context_text,
            ui_rules=ui_rules,
            unresolved_api_imports=unresolved_api_imports,
            memory_context_text=memory_context_text,
        )
        return {
            "bundle": bundle,
            "toolkit": toolkit,
            "ui_rules": ui_rules,
            "network_calls": network_calls,
            "backend_slices": backend_slices,
            "net_summary": net_summary,
            "menu_code": menu_code,
            "menu_breadcrumb": menu_breadcrumb,
            "referenced_dict_codes": referenced_dict_codes,
            "baseline": baseline,
            "memory_context_text": memory_context_text,
        }

    def _finalize_feature_asset(
        self,
        entry: ClientEntry,
        asset: FeatureAsset,
        critic_report: Any,
        prep: Dict[str, Any],
        llm_timings: Optional[List[Dict[str, Any]]] = None,
    ) -> FeatureAsset:
        ui_rules = prep["ui_rules"]
        toolkit = prep["toolkit"]
        network_calls = prep["network_calls"]
        net_summary = prep["net_summary"]
        menu_code = prep["menu_code"]
        menu_breadcrumb = prep["menu_breadcrumb"]
        referenced_dict_codes = prep["referenced_dict_codes"]
        baseline = prep["baseline"]
        memory_context_text = prep["memory_context_text"]

        if critic_report.passed:
            self.analyzer.enrich_deterministic_appendix(
                asset,
                ui_rules,
                dict_catalog=self.dict_catalog,
                network_calls=network_calls,
                backend_slices=prep["backend_slices"],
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

        if self.analyzer.sql_dictionary_revision:
            asset.agent_metadata["sql_dictionary_revision"] = self.analyzer.sql_dictionary_revision
        asset.agent_metadata["critic_passed"] = critic_report.passed
        asset.agent_metadata["critic_gate_version"] = critic_report.gate_version
        asset.agent_metadata["critic_issues"] = list(critic_report.issues)
        asset.agent_metadata["baseline_used"] = not baseline.is_empty()
        asset.agent_metadata["evidence_hashes"] = self.fact_store.compute_file_hashes(toolkit.get_observed_files())
        asset.agent_metadata["profile_hash"] = self.analyzer.profile_hash
        if menu_code:
            asset.agent_metadata["menu_code"] = menu_code
        if referenced_dict_codes:
            asset.agent_metadata["referenced_dict_codes"] = referenced_dict_codes
            asset.agent_metadata["dict_sources"] = {
                code: (self.dict_catalog.get(code).source if self.dict_catalog.get(code) else "UNRESOLVED")
                for code in referenced_dict_codes
            }

        if self.config.use_memory:
            asset.agent_metadata["memory_context_injected"] = bool(memory_context_text)
        if llm_timings:
            asset.agent_metadata["llm_timings"] = list(llm_timings)
            asset.agent_metadata["llm_stage_summary"] = summarize_llm_timings(llm_timings)

        return asset

    def build_feature(self, entry: ClientEntry) -> FeatureAsset:
        """端到端构建单个业务功能点的业务规则矩阵与测试用例"""
        if self.investigator is None:
            raise ValueError("构建业务规则与测试用例需要配置模型")
        llm_timings: List[Dict[str, Any]] = []
        with record_llm_timings(llm_timings):
            prep = self._prepare_feature_bundle(entry)
            asset, critic_report = self.investigator.investigate_bundle(
                prep["bundle"],
                prep["toolkit"],
                mode=self.mode,
            )
        return self._finalize_feature_asset(entry, asset, critic_report, prep, llm_timings=llm_timings)

    async def abuild_feature(self, entry: ClientEntry) -> FeatureAsset:
        """异步端到端构建单个业务功能点的业务规则矩阵与测试用例"""
        if self.investigator is None:
            raise ValueError("构建业务规则与测试用例需要配置模型")
        llm_timings: List[Dict[str, Any]] = []
        with record_llm_timings(llm_timings):
            prep = await asyncio.to_thread(self._prepare_feature_bundle, entry)
            asset, critic_report = await self.investigator.ainvestigate_bundle(
                prep["bundle"],
                prep["toolkit"],
                mode=self.mode,
            )
        return self._finalize_feature_asset(entry, asset, critic_report, prep, llm_timings=llm_timings)

    @staticmethod
    def _is_sub_entry(e: ClientEntry) -> bool:
        low_all = f"{e.route_path or ''} {e.entry_title or ''}".lower()
        return any(k in low_all for k in ("detail", "edit", "add", "report", "详情", "编辑", "报告"))

    def _plan_pipeline_run(
        self,
        target_entry_id: Optional[str] = None,
        max_entries: Optional[int] = None,
        resume: bool = False,
        workers: int = 1,
    ) -> Optional[Dict[str, Any]]:
        run_t0 = time.monotonic()
        self.last_failed_entries = []
        usage_before = self._model_usage()

        entries = self.scan_entries()
        if not entries:
            logger.warning("[Orchestrator] 未发现任何业务入口，请检查客户端路径与适配器配置。")
            return None

        if target_entry_id:
            entries = [
                e for e in entries
                if e.entry_id == target_entry_id
                or target_entry_id in e.entry_title
                or target_entry_id in e.route_path
            ]
            if not entries:
                logger.warning("[Orchestrator] 未找到指定的入口: %s", target_entry_id)
                return None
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
                    critic_ok = meta.get("critic_passed") is True and meta.get("critic_gate_version") == CRITIC_GATE_VERSION
                    rel_f = meta.get("feature_file")
                    file_ok = True if not rel_f else os.path.isfile(os.path.join(self.output_dir, rel_f.replace("/", os.sep)))
                    content_ok = (
                        (self.mode == "srs" and (len(existing.business_rules) > 0 or len(existing.data_dictionary) > 0))
                        or len(existing.test_cases) > 0
                    )
                    mapping_ok = meta.get("sql_dictionary_revision", "") == self.analyzer.sql_dictionary_revision
                    profile_ok = meta.get("profile_hash", "") == self.analyzer.profile_hash
                    ev_hashes = meta.get("evidence_hashes")
                    comp_exists = bool(e.component_path) and os.path.isfile(os.path.join(self.client_root, e.component_path))
                    if isinstance(ev_hashes, dict) and ev_hashes:
                        evidence_ok = self.fact_store.is_fresh(ev_hashes)
                    else:
                        evidence_ok = not comp_exists
                    if critic_ok and file_ok and content_ok and mapping_ok and profile_ok and evidence_ok:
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
        mem_desc = "ON" if self.config.use_memory else "OFF"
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

        if pending_entries:
            baseline = self._ensure_project_baseline()
        else:
            baseline = self.project_baseline or BaselineDistiller.build_or_load(
                project_root=self.project_root,
                client_root=self.client_root,
                adapter=self.client_adapter,
                model_provider=None,
                use_llm=False,
                dialect_profile=self.dialect_profile,
                repo_index=self.analyzer.repo_index,
                fact_store=self.fact_store if self.config.use_memory else None,
                use_cache=self.config.use_memory,
            )
            logger.info("[Orchestrator] 所有目标入口均已完成（已通过断点续跑跳过）。")
        if not baseline.is_empty() or self.dict_catalog.runtime_configs or self.dict_catalog.workflows:
            MarkdownExporter.export_global_baseline(baseline, self.dict_catalog, self.repository.global_baseline_path)
        return {
            "run_t0": run_t0,
            "usage_before": usage_before,
            "entries": entries,
            "skipped_cnt": skipped_cnt,
            "pending_entries": pending_entries,
            "cumulative_dict": cumulative_dict,
            "baseline": baseline,
            "workers": workers,
        }

    def _finish_pipeline_run(
        self,
        plan: Dict[str, Any],
        generated_assets: List[FeatureAsset],
        rejected_assets: List[FeatureAsset],
    ) -> List[FeatureAsset]:
        run_t0 = plan["run_t0"]
        usage_before = plan["usage_before"]
        entries = plan["entries"]
        skipped_cnt = plan["skipped_cnt"]
        cumulative_dict = plan["cumulative_dict"]
        workers = plan["workers"]
        failed_entries = self.last_failed_entries

        elapsed_s = round(time.monotonic() - run_t0, 2)
        usage_after = self._model_usage()
        usage_keys = ("calls", "prompt_tokens", "completion_tokens", "total_tokens", "retries", "length_truncations", "json_repairs")
        usage_delta = {k: max(0, int(usage_after.get(k, 0)) - int(usage_before.get(k, 0))) for k in usage_keys}

        gen_cnt = len(generated_assets)
        evaluated = generated_assets + rejected_assets
        first_pass_cnt = sum(1 for a in evaluated if (a.agent_metadata or {}).get("critic_first_pass"))
        final_pass_cnt = gen_cnt
        avg_steps = round(
            sum(int((a.agent_metadata or {}).get("steps_taken") or 1) for a in evaluated) / len(evaluated), 2
        ) if evaluated else 0.0
        top_slow = [
            {
                "entry": a.feature_name,
                "route": a.menu_path,
                "duration_ms": int((a.agent_metadata or {}).get("duration_ms") or 0),
                "steps": int((a.agent_metadata or {}).get("steps_taken") or 1),
            }
            for a in sorted(
                evaluated,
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
                "critic_evaluated": len(evaluated),
                "critic_rejected": len(rejected_assets),
                "critic_first_pass": first_pass_cnt,
                "critic_final_pass": final_pass_cnt,
                "avg_steps": avg_steps,
            },
            "failed_entries": failed_entries,
            "top_slow_entries": top_slow,
        }
        all_timings = [
            t
            for a in evaluated
            for t in ((a.agent_metadata or {}).get("llm_timings") or [])
            if isinstance(t, dict)
        ]
        stage_breakdown = summarize_llm_timings(all_timings)
        if stage_breakdown:
            summary_payload["llm_stage_breakdown"] = stage_breakdown
        if self.analyzer.sql_dictionary_report is not None:
            summary_payload["sql_dictionary_discovery"] = self.analyzer.sql_dictionary_report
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
        if stage_breakdown:
            stage_desc = " | ".join(
                f"{st}:{info['calls']}次/{info['elapsed_ms'] / 1000:.1f}s"
                for st, info in stage_breakdown.items()
            )
            print(f"  - 分阶段耗时: {stage_desc}")
        if evaluated:
            print(f"  - 质量概览: Critic 首过 {first_pass_cnt}/{len(evaluated)} | 终过 {final_pass_cnt}/{len(evaluated)} | 平均轮次 {avg_steps}")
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

    def run_pipeline(
        self,
        target_entry_id: Optional[str] = None,
        max_entries: Optional[int] = None,
        resume: bool = False,
        workers: int = 1,
    ) -> List[FeatureAsset]:
        """执行端到端处理流水线并导出交付资产 (支持断点续跑与先锋波并发)"""
        plan = self._plan_pipeline_run(
            target_entry_id=target_entry_id,
            max_entries=max_entries,
            resume=resume,
            workers=workers,
        )
        if plan is None:
            return []
        pending_entries = plan["pending_entries"]
        cumulative_dict = plan["cumulative_dict"]
        baseline = plan["baseline"]
        eff_workers = plan["workers"]
        if not pending_entries:
            self.repository.export_summary_bundle(cumulative_dict, project_baseline=baseline)
            return list(cumulative_dict.values())

        generated_assets: List[FeatureAsset] = []
        rejected_assets: List[FeatureAsset] = []

        def record_failure(entry: ClientEntry, exc: Exception) -> None:
            record = {"entry": entry.entry_title, "route": entry.route_path, "error": str(exc)}
            if isinstance(exc, DeliveryRejected):
                rejected_assets.append(exc.asset)
                record["draft_file"] = exc.draft_file
            self.last_failed_entries.append(record)
            logger.error("✗ [%s] 处理失败: %s", entry.entry_title, exc)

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
            if eff_workers == 1 or len(pending_entries) == 1:
                for idx, entry in enumerate(pending_entries, 1):
                    try:
                        generated_assets.append(process_one(idx, entry))
                    except Exception as e:
                        record_failure(entry, e)
            else:
                with ThreadPoolExecutor(max_workers=eff_workers) as executor:
                    future_map = {
                        executor.submit(process_one, idx, entry): entry
                        for idx, entry in enumerate(pending_entries, 1)
                    }
                    for fut in as_completed(future_map):
                        entry = future_map[fut]
                        try:
                            generated_assets.append(fut.result())
                        except Exception as e:
                            record_failure(entry, e)
        finally:
            self.repository.export_summary_bundle(cumulative_dict, project_baseline=baseline)

        return self._finish_pipeline_run(plan, generated_assets, rejected_assets)

    async def arun_pipeline(
        self,
        target_entry_id: Optional[str] = None,
        max_entries: Optional[int] = None,
        resume: bool = False,
        workers: int = 1,
    ) -> List[FeatureAsset]:
        """异步端到端处理流水线：使用 asyncio 并发调度 abuild_feature 与原子汇总导出"""
        plan = await asyncio.to_thread(
            self._plan_pipeline_run,
            target_entry_id=target_entry_id,
            max_entries=max_entries,
            resume=resume,
            workers=workers,
        )
        if plan is None:
            return []
        pending_entries = plan["pending_entries"]
        cumulative_dict = plan["cumulative_dict"]
        baseline = plan["baseline"]
        eff_workers = plan["workers"]
        if not pending_entries:
            await asyncio.to_thread(self.repository.export_summary_bundle, cumulative_dict, project_baseline=baseline)
            return list(cumulative_dict.values())

        generated_assets: List[FeatureAsset] = []
        rejected_assets: List[FeatureAsset] = []
        sem = asyncio.Semaphore(eff_workers)

        async def _aprocess_one(idx: int, entry: ClientEntry) -> Optional[FeatureAsset]:
            async with sem:
                entry_t0 = time.monotonic()
                try:
                    logger.info("[%s/%s] 正在异步分析: %s (%s)...", idx, len(pending_entries), entry.entry_title, entry.route_path)
                    asset = await self.abuild_feature(entry)
                    asset.agent_metadata["duration_ms"] = int((time.monotonic() - entry_t0) * 1000)
                    await asyncio.to_thread(self.repository.persist_incremental, entry, asset, cumulative_dict)
                    logger.info(
                        "✓ [%s] 完成: %s 条规则, %s 条测试用例 (%sms)",
                        entry.entry_title,
                        len(asset.business_rules),
                        len(asset.test_cases),
                        asset.agent_metadata["duration_ms"],
                    )
                    return asset
                except Exception as exc:
                    record = {"entry": entry.entry_title, "route": entry.route_path, "error": str(exc)}
                    if isinstance(exc, DeliveryRejected):
                        rejected_assets.append(exc.asset)
                        record["draft_file"] = exc.draft_file
                    self.last_failed_entries.append(record)
                    logger.error("✗ [%s] 异步处理失败: %s", entry.entry_title, exc)
                    return None

        try:
            results = await asyncio.gather(*[_aprocess_one(idx, entry) for idx, entry in enumerate(pending_entries, 1)])
            generated_assets.extend(a for a in results if a is not None)
        finally:
            await asyncio.to_thread(self.repository.export_summary_bundle, cumulative_dict, project_baseline=baseline)

        return self._finish_pipeline_run(plan, generated_assets, rejected_assets)
