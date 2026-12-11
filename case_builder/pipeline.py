"""Clean PipelineOrchestrator: scheduling, ThreadPoolExecutor, content-addressed resume, and run summary."""
from __future__ import annotations

import datetime
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple

from .agent import FeatureInvestigator, LocalCodeGraphToolkit, SourceLedger
from .config import PipelineConfig
from .context import ContextBuilder, EntryContext
from .frontend import ClientEntry
from .llm import (
    CRITIC_GATE_VERSION,
    FeatureAsset,
    IModelProvider,
    RunTelemetry,
    bind_run_telemetry,
    summarize_llm_timings,
    telemetry_entry_scope,
)
from .store import AssetRepository, DeliveryRejected
from .utils import atomic_write_json

logger = logging.getLogger(__name__)


class PipelineOrchestrator:
    """Thin, single-track orchestrator wiring ContextBuilder, FeatureInvestigator, and AssetRepository."""

    def __init__(
        self,
        config: PipelineConfig,
        *,
        model_provider: Optional[IModelProvider] = None,
        verifier_provider: Optional[IModelProvider] = None,
    ) -> None:
        self.config = config
        self.model_provider = model_provider
        self.context = ContextBuilder(config)
        self.output_dir = os.path.abspath(config.output_dir or os.path.join(self.context.project_root, "output_cases"))
        self.mode = config.mode if config.mode in ("full", "srs") else "full"
        self.investigator = (
            FeatureInvestigator(
                model_provider,
                max_steps=config.max_steps,
                max_critic_retries=config.max_critic_retries,
                semantic_critic=config.semantic_critic,
                verifier_provider=verifier_provider,
                include_user_rules=config.include_user_rules,
            )
            if model_provider is not None else None
        )
        self.repository = AssetRepository(self.output_dir, self.context.catalog)
        self.last_failed_entries: List[Dict[str, str]] = []

    @property
    def project_root(self) -> str:
        return self.context.project_root

    @property
    def client_root(self) -> str:
        return self.context.client_root

    def scan_entries(self) -> List[ClientEntry]:
        return self.context.scan_entries()

    def reexport_assets(self) -> List[FeatureAsset]:
        return self.repository.reexport_all()

    def _build_ledger(self, ctx: EntryContext) -> SourceLedger:
        ledger = SourceLedger(
            self.project_root,
            self.client_root,
            repo_index=self.context.repo_index,
            graph_store=self.context.graph_store,
        )
        sb_files = set()
        for sb in ctx.ui_rules.source_blocks:
            sb_files.add(sb.rel_path.replace("\\", "/"))
            ledger.register(sb.rel_path, start_line=sb.start_line, end_line=sb.end_line, origin="initial")
        if ctx.entry.component_path and ctx.entry.component_path.replace("\\", "/") not in sb_files:
            ledger.register(ctx.entry.component_path, origin="initial")
        for call in ctx.network_calls:
            if call.api_file:
                ledger.register(call.api_file, origin="initial")
        for inc_file, inc_ranges in sorted(ctx.included_backend_ranges.items()):
            if inc_ranges is None:
                ledger.register(inc_file, origin="initial")
            else:
                for s_ln, e_ln in inc_ranges:
                    ledger.register(inc_file, start_line=s_ln, end_line=e_ln, origin="initial")
        ledger.record_corpus(ctx.source_corpus)
        return ledger

    def build_feature(self, entry: ClientEntry) -> FeatureAsset:
        if self.investigator is None:
            raise ValueError("构建需求规格与测试用例需要配置模型提供者")
        with telemetry_entry_scope(entry.entry_id):
            ctx = self.context.build_entry_context(entry)
            ledger = self._build_ledger(ctx)
            toolkit = LocalCodeGraphToolkit(
                project_root=self.project_root,
                client_root=self.client_root,
                repo_index=self.context.repo_index,
                graph_store=self.context.graph_store,
                ledger=ledger,
                focus_dir=os.path.dirname(entry.component_path or ""),
            )
            asset, critic = self.investigator.investigate(ctx, toolkit, mode=self.mode, context_builder=self.context)

        if critic.passed:
            self.context.enrich_deterministic_appendix(asset, ctx)
        if not asset.feature_name or asset.feature_name == "功能名称":
            asset.feature_name = entry.entry_title
        asset.menu_path = entry.route_path or asset.menu_path
        if ctx.menu_breadcrumb:
            asset.menu_breadcrumb = ctx.menu_breadcrumb
        if ctx.network_calls:
            asset.api_endpoint = ctx.net_summary
        elif not asset.api_endpoint:
            asset.api_endpoint = ctx.net_summary

        hash_files = set(ledger.get_observed_files()) | set(asset.agent_metadata.get("observed_files") or []) | set(ctx.ui_rules.aggregated_components)
        asset.agent_metadata["evidence_hashes"] = self.context.repo_index.compute_hashes(
            hash_files, extra_roots=(self.client_root,)
        )
        asset.agent_metadata["profile_hash"] = self.context.profile_hash
        if ctx.menu_code:
            asset.agent_metadata["menu_code"] = ctx.menu_code
        if ctx.referenced_dict_codes:
            asset.agent_metadata["referenced_dict_codes"] = ctx.referenced_dict_codes
        prog_dbg = asset.agent_metadata.pop("progressive_debug", None)
        if isinstance(prog_dbg, dict) and prog_dbg.get("s0_fact_index"):
            try:
                dbg_dir = os.path.join(self.output_dir, "progressive_index")
                os.makedirs(dbg_dir, exist_ok=True)
                safe_name = re.sub(r'[\\/:*?"<>|\s]+', "_", entry.entry_title or entry.entry_id).strip("_") or "entry"
                s1_plan = prog_dbg.get("s1_plan") or {}
                s1_lines = ["\n## S1 业务动作拆解结果"]
                if s1_plan.get("shared_context"):
                    s1_lines.append(f"- 共享上下文: {s1_plan['shared_context']}")
                for u in s1_plan.get("units") or []:
                    s1_lines.append(f"- `{u.get('unit_id')}` **{u.get('unit_name')}** ({len(u.get('route_paths') or [])} 路由): {', '.join(u.get('route_paths') or [])}")
                    if u.get("frontend_focus"):
                        s1_lines.append(f"  - 前端聚焦: {u['frontend_focus']}")
                with open(os.path.join(dbg_dir, f"{safe_name}.md"), "w", encoding="utf-8") as df:
                    df.write(prog_dbg["s0_fact_index"].rstrip() + "\n" + "\n".join(s1_lines) + "\n")
            except OSError:
                pass

        logger.info(
            "[%s] steps=%s | tools=%s | Critic=%s (grounding=%.2f)",
            entry.entry_title,
            asset.agent_metadata.get("steps_taken", 1),
            asset.agent_metadata.get("tool_calls_count", 0),
            "PASS" if critic.passed else "FAIL",
            critic.grounding_score,
        )
        return asset

    @staticmethod
    def _entry_sort_key(e: ClientEntry) -> Tuple[int, str]:
        rp = (e.route_path or "").strip("/")
        has_param = any(seg.startswith(":") or (seg.startswith("{") and seg.endswith("}")) for seg in rp.split("/") if seg)
        return (1 if has_param else 0, rp.lower())

    def _can_resume_skip(self, entry: ClientEntry, existing: Optional[FeatureAsset]) -> bool:
        if existing is None:
            return False
        meta = existing.agent_metadata or {}
        if meta.get("critic_passed") is not True or meta.get("critic_gate_version") != CRITIC_GATE_VERSION:
            return False
        rel_f = meta.get("feature_file")
        if rel_f and not os.path.isfile(os.path.join(self.output_dir, rel_f.replace("/", os.sep))):
            return False
        content_ok = (self.mode == "srs" and len(existing.business_rules) > 0) or len(existing.test_cases) > 0
        if not content_ok or meta.get("profile_hash", "") != self.context.profile_hash:
            return False
        ev_hashes = meta.get("evidence_hashes")
        if isinstance(ev_hashes, dict) and ev_hashes:
            return self.context.repo_index.is_fresh(ev_hashes, extra_roots=(self.client_root,))
        return not (entry.component_path and os.path.isfile(os.path.join(self.client_root, entry.component_path)))

    def run_pipeline(
        self,
        *,
        target_entry_id: Optional[str] = None,
        max_entries: Optional[int] = None,
        resume: bool = False,
        workers: int = 1,
    ) -> List[FeatureAsset]:
        run_t0 = time.monotonic()
        self.last_failed_entries = []
        usage_before = dict(self.model_provider.get_usage_stats()) if self.model_provider else {}
        telemetry = RunTelemetry()

        entries = self.scan_entries()
        if not entries:
            logger.warning("[Pipeline] 未发现任何业务入口。")
            return []
        if target_entry_id:
            entries = [e for e in entries if e.entry_id == target_entry_id or target_entry_id in e.entry_title or target_entry_id in e.route_path]
            if not entries:
                logger.warning("[Pipeline] 未找到匹配入口: %s", target_entry_id)
                return []
        elif max_entries:
            entries = entries[:max_entries]

        os.makedirs(self.repository.feature_dir, exist_ok=True)
        cumulative = self.repository.load_cumulative_assets()
        pending: List[ClientEntry] = []
        skipped = 0
        for e in entries:
            existing = cumulative.get(e.route_path) or cumulative.get(e.entry_title)
            if resume and self._can_resume_skip(e, existing):
                skipped += 1
            else:
                pending.append(e)
        pending.sort(key=self._entry_sort_key)

        eff_workers = max(1, int(workers))
        logger.info(
            "[Pipeline] 工程=%s | 路由=%s | 总入口=%s | 断点跳过=%s | 待处理=%s | workers=%s",
            self.project_root, len(self.context.registered_routes), len(entries), skipped, len(pending), eff_workers,
        )
        if not pending:
            self.repository.export_summary_bundle(cumulative)
            return list(cumulative.values())

        generated: List[FeatureAsset] = []
        rejected: List[FeatureAsset] = []

        # Attach run.log file handler (ensure INFO reaches run.log even under -q quiet console mode)
        pkg_logger = logging.getLogger("case_builder")
        orig_pkg_level = pkg_logger.level
        adjusted_pkg_level = False
        file_handler: Optional[logging.FileHandler] = None
        try:
            os.makedirs(self.output_dir, exist_ok=True)
            file_handler = logging.FileHandler(os.path.join(self.output_dir, "run.log"), mode=("a" if resume else "w"), encoding="utf-8")
            file_handler.setLevel(logging.INFO)
            file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] [%(threadName)s] %(message)s", "%H:%M:%S"))
            pkg_logger.addHandler(file_handler)
            if pkg_logger.getEffectiveLevel() > logging.INFO:
                pkg_logger.setLevel(logging.INFO)
                adjusted_pkg_level = True
        except OSError:
            file_handler = None

        def record_fail(entry: ClientEntry, exc: Exception) -> None:
            rec = {"entry": entry.entry_title, "route": entry.route_path, "error": str(exc)}
            if isinstance(exc, DeliveryRejected):
                rejected.append(exc.asset)
                rec["draft_file"] = exc.draft_file
            self.last_failed_entries.append(rec)
            logger.error("✗ [%s] 失败: %s", entry.entry_title, exc)

        def run_one(idx: int, entry: ClientEntry) -> FeatureAsset:
            t = threading.current_thread()
            orig_name = t.name
            t.name = (entry.entry_title or entry.route_path or f"entry-{idx}")[:24]
            t0 = time.monotonic()
            try:
                with bind_run_telemetry(telemetry), telemetry_entry_scope(entry.entry_id):
                    logger.info("[%s/%s] 分析中: %s (%s)", idx, len(pending), entry.entry_title, entry.route_path)
                    asset = self.build_feature(entry)
                    asset.agent_metadata["duration_ms"] = int((time.monotonic() - t0) * 1000)
                    asset.agent_metadata["llm_timings"] = telemetry.timings_for_entry(entry.entry_id)
                    self.repository.persist_incremental(entry, asset, cumulative)
                    logger.info("✓ [%s] 完成: %s 规则, %s 用例 (%sms)", entry.entry_title, len(asset.business_rules), len(asset.test_cases), asset.agent_metadata["duration_ms"])
                    return asset
            finally:
                t.name = orig_name

        try:
            if eff_workers == 1 or len(pending) == 1:
                for idx, e in enumerate(pending, 1):
                    try:
                        generated.append(run_one(idx, e))
                    except Exception as exc:
                        record_fail(e, exc)
            else:
                with ThreadPoolExecutor(max_workers=eff_workers) as pool:
                    futs = {pool.submit(run_one, idx, e): e for idx, e in enumerate(pending, 1)}
                    for fut in as_completed(futs):
                        try:
                            generated.append(fut.result())
                        except Exception as exc:
                            record_fail(futs[fut], exc)
        finally:
            self.repository.export_summary_bundle(cumulative)
            if adjusted_pkg_level:
                pkg_logger.setLevel(orig_pkg_level)
            if file_handler is not None:
                pkg_logger.removeHandler(file_handler)
                file_handler.close()

        elapsed_s = round(time.monotonic() - run_t0, 2)
        usage_after = dict(self.model_provider.get_usage_stats()) if self.model_provider else {}
        usage_delta = {
            k: max(0, int(usage_after.get(k, 0)) - int(usage_before.get(k, 0)))
            for k in ("calls", "prompt_tokens", "completion_tokens", "total_tokens", "retries", "length_truncations", "json_repairs")
        }
        evaluated = generated + rejected
        first_pass = sum(1 for a in evaluated if (a.agent_metadata or {}).get("critic_first_pass"))
        avg_steps = round(sum(int((a.agent_metadata or {}).get("steps_taken") or 0) for a in evaluated) / len(evaluated), 2) if evaluated else 0.0
        sem_checked = sem_supported = sem_incomplete_pages = 0
        for a in evaluated:
            am = a.agent_metadata or {}
            verdicts = [v for v in (am.get("semantic_verdicts") or []) if isinstance(v, dict) and (v.get("rule_id") or "").strip().upper() != "SRS_BODY"]
            non_inferred = sum(1 for r in a.business_rules if r.verification_tier != "INFERRED")
            sem_checked += len(verdicts)
            sem_supported += sum(1 for v in verdicts if v.get("verdict") == "SUPPORTED")
            if (am.get("semantic_critic_mode") or "strict") != "off" and non_inferred > 0:
                if not verdicts or any(v.get("degraded") or v.get("omitted") for v in verdicts):
                    sem_incomplete_pages += 1
        sem_ratio = round(sem_supported / sem_checked, 4) if sem_checked > 0 else None
        top_slow = [
            {
                "entry": a.feature_name,
                "route": a.menu_path,
                "duration_ms": int((a.agent_metadata or {}).get("duration_ms") or 0),
                "steps": int((a.agent_metadata or {}).get("steps_taken") or 0),
                "critic_passed": bool((a.agent_metadata or {}).get("critic_passed")),
            }
            for a in sorted(evaluated, key=lambda x: int((x.agent_metadata or {}).get("duration_ms") or 0), reverse=True)[:5]
        ]
        summary = {
            "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "project_root": self.project_root,
            "mode": self.mode,
            "workers": eff_workers,
            "elapsed_seconds": elapsed_s,
            "entries": {"total": len(entries), "skipped_resume": skipped, "succeeded": len(generated), "failed": len(self.last_failed_entries)},
            "usage": usage_delta,
            "quality": {
                "critic_evaluated": len(evaluated),
                "critic_first_pass": first_pass,
                "critic_final_pass": len(generated),
                "critic_rejected": len(rejected),
                "avg_steps": avg_steps,
                "semantic_checked_rules": sem_checked,
                "semantic_supported_rules": sem_supported,
                "semantic_verified_ratio": sem_ratio,
                "semantic_incomplete_pages": sem_incomplete_pages,
            },
            "llm_stage_breakdown": summarize_llm_timings(telemetry.all_timings()),
            "top_slow_entries": top_slow,
            "failed_entries": self.last_failed_entries,
        }
        atomic_write_json(os.path.join(self.output_dir, "run_summary.json"), summary)
        print(f"\n处理完成: 成功 {len(generated)} / 失败 {len(self.last_failed_entries)} / 累计 {len(cumulative)} | 耗时 {elapsed_s:.2f}s | 输出: {self.output_dir}")
        return generated
