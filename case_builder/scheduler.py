"""Single-layer global TaskScheduler with content-addressed `.cache/tasks/` resume and K=1 warm KV-Cache pass-through."""
from __future__ import annotations

import heapq
import json
import logging
import os
import re
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

from .budget import ModelBudgetProfile, est_messages_tokens
from .tasks import FeatureDagPlan, TaskKind, TaskResult, TaskSpec
from .utils import atomic_write_json

logger = logging.getLogger(__name__)

_SAFE_CACHE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_KIND_PRIORITY: Dict[TaskKind, int] = {"reduce": 0, "testcase": 1, "analyze": 2}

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
            heapq.heappush(
                ready_heap,
                (feature_remaining[t.feature_id], _KIND_PRIORITY[t.kind], -t.est_tokens, tid),
            )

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
                if res.passed and analyze_cnt == 1 and len(task.deps) == 1:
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

                    fut = pool.submit(_run_one, task, dep_res)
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


__all__ = [
    "ScheduleRunReport",
    "TaskCacheStore",
    "TaskExecutorFn",
    "TaskScheduler",
]
