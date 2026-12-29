"""Single-layer global TaskScheduler, content-addressed `.cache/tasks/` resume, and v5 TaskEngine."""
from __future__ import annotations

import contextvars
import datetime
import hashlib
import heapq
import json
import logging
import os
import re
import subprocess
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .agent.executors import TaskExecutionRuntime, build_task_executor
from .agent.reducer import assemble_final_feature_asset
from .budget import ModelBudgetProfile, est_messages_tokens
from .config import PipelineConfig, ProjectConfig, load_project_config
from .context.catalog import DictCatalog, load_catalog
from .context.rules import load_rules
from .context_loader import TaskContextLoader
from .entities import CRITIC_GATE_VERSION, FeatureAsset
from .llm.provider import IModelProvider, RunTelemetry, bind_run_telemetry
from .manifest import (
    FeatureSpec,
    ManifestLoader,
    ManifestV3,
    ManifestValidator,
    resolve_v3_client_root,
    resolve_v3_project_root,
)
from .planner import TaskPlanner
from .store import AssetRepository, DeliveryRejected
from .tasks import FeatureDagPlan, TaskKind, TaskResult, TaskSpec
from .utils import atomic_write_json, norm_rel_path
from .workspace import GraphStore, PathNormalizer, RepoIndex

logger = logging.getLogger(__name__)

_SAFE_CACHE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_KIND_PRIORITY: Dict[TaskKind, int] = {"reduce": 0, "render_srs": 1, "testcase": 1, "analyze": 2}

TaskExecutorFn = Callable[[TaskSpec, Dict[str, TaskResult]], TaskResult]


class TaskCacheStore:
    """Content-addressed disk cache stored under `{output_dir}/.cache/tasks/{task_id}.{input_hash}.json`."""

    def __init__(self, output_dir: str) -> None:
        self.output_dir = os.path.abspath(output_dir)
        self.cache_dir = os.path.join(self.output_dir, ".cache", "tasks")

    def cache_path(self, task_id: str, input_hash: str) -> str:
        safe_id = _SAFE_CACHE_NAME_RE.sub("__", (task_id or "task").strip())
        safe_hash = _SAFE_CACHE_NAME_RE.sub("", (input_hash or "0").strip())[:32]
        return os.path.join(self.cache_dir, f"{safe_id}.{safe_hash}.json")

    def load(self, task: TaskSpec) -> Optional[TaskResult]:
        """Return a cached passing `TaskResult` matching exact `(task_id, input_hash)`, or None."""
        path = self.cache_path(task.task_id, task.input_hash)
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            result = TaskResult.model_validate(data)
        except Exception as exc:
            logger.debug("[TaskCacheStore] 忽略损坏缓存 %s: %s", path, exc)
            return None
        if result.task_id != task.task_id or result.input_hash != task.input_hash or not result.passed:
            return None
        result.cached = True
        result.status = "cached"
        result.warm_messages = None
        return result

    def save(self, result: TaskResult) -> Optional[str]:
        """Atomically persist passing `TaskResult` (strictly excluding in-memory `warm_messages`)."""
        if not result.passed:
            return None
        path = self.cache_path(result.task_id, result.input_hash)
        payload = result.model_dump(mode="json")
        payload.pop("warm_messages", None)
        payload["cached"] = False
        payload["status"] = "passed"
        atomic_write_json(path, payload)
        return path


@dataclass
class ScheduleRunReport:
    """Aggregated outcome for one single-layer global `TaskScheduler.run()` execution."""

    results: Dict[str, TaskResult] = field(default_factory=dict)
    feature_statuses: Dict[str, str] = field(default_factory=dict)
    counts: Dict[str, int] = field(default_factory=dict)
    elapsed_seconds: float = 0.0


class TaskScheduler:
    """Single global ThreadPoolExecutor scheduler for flat 3-tier Task DAGs (zero nested pools, zero dual-track)."""

    def __init__(
        self,
        *,
        output_dir: str,
        max_workers: int = 4,
        resume: bool = True,
        budget_profile: Optional[ModelBudgetProfile] = None,
        cache_store: Optional[TaskCacheStore] = None,
    ) -> None:
        self.output_dir = os.path.abspath(output_dir)
        self.max_workers = max(1, int(max_workers or 1))
        self.resume = bool(resume)
        self.budget_profile = budget_profile or ModelBudgetProfile()
        self.cache = cache_store or TaskCacheStore(self.output_dir)

    def _warm_messages_eligible(self, result: TaskResult, analyze_count: int) -> bool:
        if analyze_count != 1 or result.cached or not result.passed or not result.warm_messages:
            return False
        return est_messages_tokens(result.warm_messages) <= self.budget_profile.stage2_prefix_cache_tokens

    def run(
        self,
        plans: Sequence[FeatureDagPlan],
        executor_fn: TaskExecutorFn,
    ) -> ScheduleRunReport:
        """Schedule all features' Task DAGs in one flat global pool with atomic caching and K=1 warm KV-Cache."""
        started = time.monotonic()
        tasks_by_id: Dict[str, TaskSpec] = {}
        dependents: Dict[str, List[str]] = {}
        in_degree: Dict[str, int] = {}
        feature_remaining: Dict[str, int] = {}
        analyze_count_by_feature: Dict[str, int] = {}

        for plan in plans:
            analyze_count_by_feature[plan.feature_id] = len(plan.analyze_tasks)
            all_t = plan.all_tasks()
            feature_remaining[plan.feature_id] = len(all_t)
            for t in all_t:
                if t.task_id in tasks_by_id:
                    raise ValueError(f"重复的 task_id: {t.task_id}")
                tasks_by_id[t.task_id] = t
                dependents.setdefault(t.task_id, [])
                in_degree[t.task_id] = len(t.deps)

        for t in tasks_by_id.values():
            for dep_id in t.deps:
                if dep_id not in tasks_by_id:
                    raise ValueError(f"Task `{t.task_id}` 依赖不存在的前置任务 `{dep_id}`")
                dependents[dep_id].append(t.task_id)

        results: Dict[str, TaskResult] = {}
        ready_heap: List[Tuple[int, int, int, str]] = []
        enqueued: Set[str] = set()

        def _push_ready(tid: str) -> None:
            if tid in enqueued or tid in results:
                return
            t = tasks_by_id[tid]
            enqueued.add(tid)
            heapq.heappush(ready_heap, (feature_remaining[t.feature_id], _KIND_PRIORITY[t.kind], -t.est_tokens, tid))

        def _short_circuit_downstream(failed_tid: str, root_reason: str) -> None:
            queue = list(dependents.get(failed_tid, ()))
            while queue:
                child_id = queue.pop(0)
                if child_id in results:
                    continue
                child = tasks_by_id[child_id]
                results[child_id] = TaskResult(
                    task_id=child_id,
                    feature_id=child.feature_id,
                    kind=child.kind,
                    input_hash=child.input_hash,
                    passed=False,
                    status="skipped",
                    cached=False,
                    error=f"前置任务 `{failed_tid}` 失败，已短路跳过" + (f" ({root_reason})" if root_reason else ""),
                )
                feature_remaining[child.feature_id] = max(0, feature_remaining[child.feature_id] - 1)
                queue.extend(dependents.get(child_id, ()))

        def _finalize_result(task: TaskSpec, res: TaskResult, dep_results: Dict[str, TaskResult]) -> None:
            analyze_cnt = analyze_count_by_feature.get(task.feature_id, 0)
            if task.kind == "analyze":
                if not self._warm_messages_eligible(res, analyze_cnt):
                    res.warm_messages = None
            elif task.kind == "reduce":
                if res.passed and not res.cached and analyze_cnt == 1 and len(task.deps) == 1:
                    single_dep = dep_results.get(task.deps[0])
                    if single_dep is not None and self._warm_messages_eligible(single_dep, analyze_cnt):
                        if res.warm_messages is None:
                            res.warm_messages = single_dep.warm_messages
                    else:
                        res.warm_messages = None
                else:
                    res.warm_messages = None
            else:
                res.warm_messages = None

            if res.passed:
                if not res.cached:
                    res.status = "passed"
                    self.cache.save(res)
                results[task.task_id] = res
                feature_remaining[task.feature_id] = max(0, feature_remaining[task.feature_id] - 1)
                for child_id in dependents.get(task.task_id, ()):
                    if child_id in results:
                        continue
                    in_degree[child_id] -= 1
                    if in_degree[child_id] == 0:
                        _push_ready(child_id)
            else:
                res.status = "failed"
                res.warm_messages = None
                results[task.task_id] = res
                feature_remaining[task.feature_id] = max(0, feature_remaining[task.feature_id] - 1)
                _short_circuit_downstream(task.task_id, res.error)

        for tid, deg in in_degree.items():
            if deg == 0:
                _push_ready(tid)

        def _run_one(task: TaskSpec, dep_results: Dict[str, TaskResult]) -> TaskResult:
            try:
                out = executor_fn(task, dep_results)
                if not isinstance(out, TaskResult):
                    raise TypeError(f"executor_fn 必须返回 TaskResult，实际返回 {type(out).__name__}")
                return out
            except Exception as exc:
                logger.warning("[TaskScheduler] Task `%s` 执行异常: %s", task.task_id, exc)
                return TaskResult(
                    task_id=task.task_id,
                    feature_id=task.feature_id,
                    kind=task.kind,
                    input_hash=task.input_hash,
                    passed=False,
                    status="failed",
                    error=str(exc),
                )

        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            inflight: Dict[Future[TaskResult], Tuple[TaskSpec, Dict[str, TaskResult]]] = {}

            while ready_heap or inflight:
                while ready_heap and len(inflight) < self.max_workers:
                    _, _, _, tid = heapq.heappop(ready_heap)
                    if tid in results:
                        continue
                    task = tasks_by_id[tid]
                    dep_res = {d: results[d] for d in task.deps if d in results}

                    if self.resume:
                        cached_res = self.cache.load(task)
                        if cached_res is not None:
                            _finalize_result(task, cached_res, dep_res)
                            continue

                    fut = pool.submit(contextvars.copy_context().run, _run_one, task, dep_res)
                    inflight[fut] = (task, dep_res)

                if not inflight:
                    continue

                done, _ = wait(inflight.keys(), return_when=FIRST_COMPLETED)
                for fut in done:
                    task, dep_res = inflight.pop(fut)
                    res = fut.result()
                    _finalize_result(task, res, dep_res)

        feature_statuses: Dict[str, str] = {}
        for plan in plans:
            all_ids = [t.task_id for t in plan.all_tasks()]
            feature_statuses[plan.feature_id] = (
                "passed" if all(results.get(tid) and results[tid].passed for tid in all_ids) else "failed"
            )

        counts = {
            "total": len(tasks_by_id),
            "passed": sum(1 for r in results.values() if r.passed),
            "cached": sum(1 for r in results.values() if r.passed and r.cached),
            "executed": sum(1 for r in results.values() if r.passed and not r.cached),
            "failed": sum(1 for r in results.values() if r.status == "failed"),
            "skipped": sum(1 for r in results.values() if r.status == "skipped"),
        }
        return ScheduleRunReport(
            results=results,
            feature_statuses=feature_statuses,
            counts=counts,
            elapsed_seconds=round(time.monotonic() - started, 4),
        )


class TaskEngine:
    """Top-level v5 Task-First engine wiring ManifestV3, 0-read TaskPlanner, single-layer TaskScheduler, and AssetRepository."""

    def __init__(
        self,
        config: PipelineConfig,
        *,
        model_provider: Optional[IModelProvider] = None,
        verifier_provider: Optional[IModelProvider] = None,
        budget_profile: Optional[ModelBudgetProfile] = None,
        explore_turns: Optional[int] = None,
        repair_turns: Optional[int] = None,
        format_retries: Optional[int] = None,
    ) -> None:
        self.config = config
        self.provider = model_provider
        self.verifier_provider = verifier_provider or model_provider
        self.project_root = resolve_v3_project_root(config.project_root)
        self.project_config: ProjectConfig
        self.project_config, self.profile_source_path = load_project_config(
            self.project_root, explicit_path=config.profile_path
        )
        eff_client_dir = config.client_dir or self.project_config.project.client_dir
        self.client_root = resolve_v3_client_root(
            self.project_root, eff_client_dir, manifest_path=self.project_config.project.manifest_path
        )
        self.output_dir = os.path.abspath(config.output_dir or os.path.join(self.project_root, "output_cases"))
        self.mode = config.mode if config.mode in ("full", "srs") else "full"
        self.include_flowchart = bool(config.include_flowchart or self.project_config.project.include_flowchart)
        base_budget = budget_profile or self.project_config.budget
        self.budget_profile = base_budget.with_model_limits(
            context_limit=config.model_context_limit,
            output_limit=config.model_output_limit,
        )
        self.explore_turns = config.explore_turns if explore_turns is None else explore_turns
        self.repair_turns = config.repair_turns if repair_turns is None else repair_turns
        self.format_retries = config.format_retries if format_retries is None else format_retries

        self.repo_index = RepoIndex(self.project_root)
        self.client_index = (
            self.repo_index if os.path.abspath(self.client_root) == os.path.abspath(self.project_root)
            else RepoIndex(self.client_root)
        )
        self.normalizer = PathNormalizer(
            global_prefixes=self.project_config.routing.gateway_prefixes,
            context_paths=self.project_config.routing.context_paths,
            strip_suffixes=self.project_config.routing.strip_suffixes,
        )
        self.graph_store = GraphStore(
            self.project_root,
            auto_index=bool(config.auto_index),
            repo_index=self.repo_index,
            project_config=self.project_config,
        )
        self.catalog: DictCatalog = load_catalog(
            self.project_root,
            dict_file=config.dict_file,
            context_file=config.context_file,
            repo_index=self.repo_index,
        )
        self.manifest_loader = ManifestLoader(manifest_path=self.project_config.project.manifest_path)
        self.repository = AssetRepository(self.output_dir, self.catalog)
        self.last_failed_entries: List[str] = []

        loaded_rules = load_rules(self.project_root, include_user_rules=config.include_user_rules)
        rules_fp = hashlib.sha256(
            json.dumps([r.model_dump(mode="json") for r in loaded_rules], sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:12]
        dict_fp = hashlib.sha256(
            json.dumps(
                {k: v.model_dump(mode="json") for k, v in sorted(self.catalog.dictionaries.items())},
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()[:12]
        self.planner = TaskPlanner(
            project_root=self.project_root,
            client_root=self.client_root,
            graph_store=self.graph_store,
            normalizer=self.normalizer,
            budget_profile=self.budget_profile,
            repo_index=self.repo_index,
            client_index=self.client_index,
            rules_fingerprint=rules_fp,
            dict_fingerprint=dict_fp,
            gate_version=CRITIC_GATE_VERSION,
        )
        self.context_loader = TaskContextLoader(
            project_root=self.project_root,
            client_root=self.client_root,
            graph_store=self.graph_store,
            repo_index=self.repo_index,
            client_index=self.client_index,
            budget_profile=self.budget_profile,
            dict_catalog=self.catalog,
        )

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
                    norm = norm_rel_path(s.strip('"'))
                    if norm:
                        changed.add(norm)
                        abs_p = os.path.abspath(os.path.join(git_root, norm.replace("/", os.sep)))
                        rel_p = os.path.relpath(abs_p, self.project_root).replace("\\", "/")
                        if not rel_p.startswith(".."):
                            changed.add(norm_rel_path(rel_p))
            except Exception:
                continue
        return changed

    def scan_features(self) -> List[FeatureSpec]:
        """Load ManifestV3 features applying include/exclude/only_menu/changed_since filters (0 source reads)."""
        manifest, _ = self.manifest_loader.load(self.client_root)
        features = list(manifest.features) if manifest is not None else []
        inc = self.config.include_patterns if self.config.include_patterns is not None else self.project_config.project.include_patterns
        exc = self.config.exclude_patterns if self.config.exclude_patterns is not None else self.project_config.project.exclude_patterns
        if inc:
            features = [f for f in features if any(p in f.entry_ref or p in f.title or p in f.feature_id for p in inc)]
        if exc:
            features = [f for f in features if not any(p in f.entry_ref or p in f.title or p in f.feature_id for p in exc)]
        if self.config.only_menu and self.catalog.menus:
            features = [
                f for f in features
                if self.catalog.match_menu_node(f.entry_ref, menu_code=str((f.meta or {}).get("menu_code", "")), entry_title=f.title) is not None
            ]
        changed_since = (self.config.changed_since or "").strip()
        if changed_since and features:
            changed = self._get_git_changed_files(changed_since)
            if not changed:
                return []
            client_pfx = os.path.relpath(self.client_root, self.project_root).replace("\\", "/")
            client_pfx = "" if client_pfx in (".", "") else client_pfx.strip("/") + "/"
            affected: List[FeatureSpec] = []
            for feat in features:
                plan = self.planner.plan_feature(feat, include_testcases=False, hash_mode="stat")
                files: Set[str] = set()
                for pf in feat.all_private_files():
                    files.add(pf)
                    if client_pfx:
                        files.add(f"{client_pfx}{pf}")
                for t in plan.reduce_task.reduce.all_targets if plan.reduce_task.reduce else ():
                    files.update(t.backend_files)
                if any(cf in files or any(cf.endswith("/" + ef) or ef.endswith("/" + cf) for ef in files if ef) for cf in changed):
                    affected.append(feat)
            features = affected
        return features

    def reexport_assets(self) -> List[FeatureAsset]:
        return self.repository.reexport_all()

    def run_pipeline(
        self,
        *,
        target_entry_id: Optional[str] = None,
        max_entries: Optional[int] = None,
        resume: bool = True,
        workers: int = 3,
    ) -> List[FeatureAsset]:
        """Plan features (0 reads) -> execute flat global TaskScheduler -> assemble & persist via AssetRepository."""
        if self.provider is None:
            raise ValueError("构建需求规格与测试用例需要配置模型提供者")

        features = self.scan_features()
        if target_entry_id:
            kw = target_entry_id.strip()
            features = [f for f in features if kw in f.feature_id or kw in f.title or kw in f.entry_ref]
            if not features:
                raise ValueError(f"未找到匹配功能入口: {target_entry_id!r}")
        if max_entries is not None and max_entries > 0:
            features = features[: int(max_entries)]

        # Enforce 0-drift Manifest v3 gate before spending any LLM tokens
        validator = ManifestValidator(normalizer=self.normalizer)
        drift_map = validator.validate_manifest(self.client_root, ManifestV3(features=features))
        if drift_map:
            first_fid, first_errs = next(iter(drift_map.items()))
            raise ValueError(f"Manifest v3 存在漂移错误 ({len(drift_map)} 个功能)，例如 `{first_fid}`: {first_errs[0]}")

        os.makedirs(self.output_dir, exist_ok=True)
        pkg_logger = logging.getLogger("case_builder")
        prev_level = pkg_logger.level
        file_handler = logging.FileHandler(os.path.join(self.output_dir, "run.log"), mode="w", encoding="utf-8")
        file_handler.setLevel(logging.INFO)
        file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] [%(threadName)s] %(message)s", "%H:%M:%S"))
        pkg_logger.addHandler(file_handler)
        if pkg_logger.level > logging.INFO:
            pkg_logger.setLevel(logging.INFO)

        try:
            include_tc = self.mode == "full"
            plans = [
                self.planner.plan_feature(
                    f,
                    include_testcases=include_tc,
                    include_flowchart=self.include_flowchart,
                    hash_mode="content",
                )
                for f in features
            ]
            logger.info("[TaskEngine] 分析中: 共 %d 个功能, %d 个规划任务 (budget=%s, workers=%d)", len(plans), sum(len(p.all_tasks()) for p in plans), self.budget_profile.profile_name, max(1, int(workers or 1)))
            runtime = TaskExecutionRuntime(
                project_root=self.project_root,
                client_root=self.client_root,
                provider=self.provider,
                verifier_provider=self.verifier_provider,
                graph_store=self.graph_store,
                context_loader=self.context_loader,
                repo_index=self.repo_index,
                client_index=self.client_index,
                normalizer=self.normalizer,
                budget_profile=self.budget_profile,
                semantic_critic=self.config.semantic_critic,
                include_flowchart=self.include_flowchart,
                include_user_rules=self.config.include_user_rules,
                explore_turns=self.explore_turns,
                repair_turns=self.repair_turns,
                format_retries=self.format_retries,
                dict_catalog=self.catalog,
            )

            telemetry = RunTelemetry()
            scheduler = TaskScheduler(
                output_dir=self.output_dir,
                max_workers=max(1, int(workers or 1)),
                resume=bool(resume),
                budget_profile=self.budget_profile,
            )
            with bind_run_telemetry(telemetry):
                run_report = scheduler.run(plans, build_task_executor(runtime))

            cumulative = self.repository.load_cumulative_assets()
            delivered: List[FeatureAsset] = []
            failed: List[str] = []
            feat_by_id = {f.feature_id: f for f in features}
            sem_checked = sem_supported = 0

            for plan in plans:
                feat = feat_by_id[plan.feature_id]
                asset, fact_ir, _critic = assemble_final_feature_asset(plan, run_report.results)
                if not asset.feature_name or asset.feature_name == "功能名称":
                    asset.feature_name = feat.title
                asset.menu_path = feat.entry_ref or asset.menu_path or feat.feature_id
                if bc := self.catalog.resolve_menu_breadcrumb(feat.entry_ref, menu_code=str((feat.meta or {}).get("menu_code", "")), entry_title=feat.title):
                    asset.menu_breadcrumb = bc
                if fact_ir is not None:
                    fact_ir.feature_id = feat.feature_id
                    fact_ir.feature_name = asset.feature_name
                    fact_ir.menu_path = asset.menu_path
                    rel_ir = self.repository.persist_fact_ir(fact_ir)
                    asset.agent_metadata["fact_ir_file"] = rel_ir
                for v in (asset.agent_metadata or {}).get("semantic_verdicts") or ():
                    if isinstance(v, dict) and str(v.get("rule_id") or "").strip().upper() != "SRS_BODY":
                        sem_checked += 1
                        if v.get("verdict") == "SUPPORTED":
                            sem_supported += 1
                try:
                    self.repository.persist_incremental(asset, cumulative)
                    delivered.append(asset)
                    logger.info("✓ 完成: [%s] 交付完成: %d 规则, %d 用例", feat.title, len(asset.business_rules), len(asset.test_cases))
                except DeliveryRejected as exc:
                    failed.append(feat.feature_id)
                    logger.warning("✗ [%s] 未通过门禁，已隔离至 %s: %s", feat.title, exc.draft_file, exc)

            self.repository.export_summary_bundle(cumulative)
            self.last_failed_entries = failed

            tel_summary = telemetry.summary(provider_usage=self.provider.get_usage_stats())
            summary_payload = {
                "engine": "v5-task-first",
                "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
                "project_root": self.project_root,
                "client_root": self.client_root,
                "budget_profile": self.budget_profile.profile_name,
                "mode": self.mode,
                "features_total": len(plans),
                "features_passed": len(delivered),
                "features_failed": len(failed),
                "failed_features": failed,
                "task_counts": run_report.counts,
                "elapsed_seconds": run_report.elapsed_seconds,
                "quality": {
                    "semantic_checked_rules": sem_checked,
                    "semantic_supported_rules": sem_supported,
                    "semantic_verified_ratio": round(sem_supported / sem_checked, 4) if sem_checked else None,
                },
                "usage": tel_summary["usage"],
                "telemetry": tel_summary,
            }
            atomic_write_json(os.path.join(self.output_dir, "run_summary.json"), summary_payload)
            return delivered
        finally:
            pkg_logger.removeHandler(file_handler)
            file_handler.close()
            pkg_logger.setLevel(prev_level)


__all__ = [
    "ScheduleRunReport",
    "TaskCacheStore",
    "TaskEngine",
    "TaskExecutorFn",
    "TaskScheduler",
]
