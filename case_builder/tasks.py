"""First-class Task-First domain contracts for v5 (`ResolvedTarget`, `TaskSpec`, `TaskResult`, `FeatureDagPlan`)."""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import ConfigDict, Field, model_validator

from .utils import LLMBaseModel, norm_rel_path

TaskKind = Literal["analyze", "reduce", "render_srs", "testcase"]
TaskStatus = Literal["pending", "running", "passed", "failed", "skipped", "cached"]
TargetKind = Literal["route", "symbol", "external"]
TargetSource = Literal["codegraph", "manifest"]


class TaskFileSpec(LLMBaseModel):
    """One private client file (or 1-based inclusive line span) bound to an AnalyzeTask."""

    model_config = ConfigDict(extra="forbid")

    path: str
    lines: Optional[Tuple[int, int]] = Field(default=None)

    @model_validator(mode="after")
    def _normalize(self) -> "TaskFileSpec":
        self.path = norm_rel_path(self.path)
        if self.lines is not None:
            s_ln, e_ln = int(self.lines[0]), int(self.lines[1])
            if s_ln > e_ln:
                s_ln, e_ln = e_ln, s_ln
            self.lines = (max(1, s_ln), max(1, e_ln))
        return self


class TaskWidgetRef(LLMBaseModel):
    """Lightweight shared component pointer (metadata only; strictly never inlined into prompts)."""

    model_config = ConfigDict(extra="forbid")

    tag: str = Field(default="")
    file: str
    summary: str = Field(default="")

    @model_validator(mode="after")
    def _normalize(self) -> "TaskWidgetRef":
        self.tag = (self.tag or "").strip()
        self.file = norm_rel_path(self.file)
        self.summary = (self.summary or "").strip()
        return self


class TaskAction(LLMBaseModel):
    """One declarative UI action assigned to an AnalyzeTask."""

    model_config = ConfigDict(extra="forbid")

    name: str
    scope_id: str = Field(default="")
    position: str = Field(default="")
    handler: str = Field(default="")
    permission: str = Field(default="")
    trigger_condition: str = Field(default="")
    api_ref: str = Field(default="")
    file: str = Field(default="")
    line: int = Field(default=0, ge=0)
    status: str = Field(default="active")
    origin: str = Field(default="local")
    widget_tag: str = Field(default="")

    @model_validator(mode="after")
    def _normalize(self) -> "TaskAction":
        self.name = (self.name or "").strip()
        self.scope_id = (self.scope_id or "").strip()
        self.file = norm_rel_path(self.file)
        self.status = (self.status or "active").strip().lower()
        self.origin = (self.origin or "local").strip().lower()
        return self


class ResolvedTarget(LLMBaseModel):
    """Unified backend target normalized from CodeGraph cross-tier edges or Manifest endpoints."""

    model_config = ConfigDict(extra="forbid")

    target_id: str
    target_kind: TargetKind = Field(default="route")
    scope_id: str = Field(default="")
    method: str = Field(default="POST")
    path: str
    matched: bool = Field(default=False)
    controller_file: str = Field(default="")
    controller_line: int = Field(default=0, ge=0)
    language: str = Field(default="")
    source: TargetSource = Field(default="codegraph")
    is_write: bool = Field(default=False)
    source_file: str = Field(default="")
    source_symbol: str = Field(default="")
    source_line: int = Field(default=0, ge=0)
    channel: str = Field(default="")
    synthesized_by: str = Field(default="")
    registered_at: str = Field(default="")
    est_backend_lines: int = Field(default=0, ge=0)
    est_backend_tokens: int = Field(default=0, ge=0)
    backend_files: List[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _normalize(self) -> "ResolvedTarget":
        self.method = (self.method or "POST").strip().upper() or "POST"
        self.path = (self.path or "").strip()
        self.controller_file = norm_rel_path(self.controller_file)
        self.source_file = norm_rel_path(self.source_file)
        self.language = (self.language or "").strip().lower()
        self.backend_files = list(dict.fromkeys(norm_rel_path(f) for f in self.backend_files if f and f.strip()))
        return self

    @property
    def display_endpoint(self) -> str:
        return f"{self.method} {self.path}".strip()


class AnalyzePayload(LLMBaseModel):
    """Immutable input payload for one `AnalyzeTask` leaf node."""

    model_config = ConfigDict(extra="forbid")

    feature_id: str
    feature_title: str
    module: str = Field(default="")
    entry_ref: str = Field(default="")
    primary_file: str = Field(default="")
    scope_ids: List[str] = Field(default_factory=list)
    scope_titles: List[str] = Field(default_factory=list)
    files: List[TaskFileSpec] = Field(default_factory=list)
    widget_refs: List[TaskWidgetRef] = Field(default_factory=list)
    targets: List[ResolvedTarget] = Field(default_factory=list)
    mandatory_actions: List[TaskAction] = Field(default_factory=list)
    commented_actions: List[TaskAction] = Field(default_factory=list)
    permissions: List[str] = Field(default_factory=list)
    dict_codes: List[str] = Field(default_factory=list)
    is_primary_ui: bool = Field(default=True)
    sibling_summaries: List[str] = Field(default_factory=list)
    est_frontend_tokens: int = Field(default=0, ge=0)
    est_backend_tokens: int = Field(default=0, ge=0)
    est_output_tokens: int = Field(default=0, ge=0)


class ReducePayload(LLMBaseModel):
    """Immutable input payload for one 0-LLM `ReduceTask` aggregation node."""

    model_config = ConfigDict(extra="forbid")

    feature_id: str
    feature_title: str
    module: str = Field(default="")
    entry_ref: str = Field(default="")
    primary_file: str = Field(default="")
    analyze_task_ids: List[str] = Field(default_factory=list)
    permissions: List[str] = Field(default_factory=list)
    dict_codes: List[str] = Field(default_factory=list)
    all_mandatory_actions: List[TaskAction] = Field(default_factory=list)
    all_targets: List[ResolvedTarget] = Field(default_factory=list)


class RenderSrsPayload(LLMBaseModel):
    """Immutable input payload for one post-reduce `RenderSrsTask` target compilation node."""

    model_config = ConfigDict(extra="forbid")

    feature_id: str
    feature_title: str
    reduce_task_id: str
    include_flowchart: bool = Field(default=False)


class TestCasePayload(LLMBaseModel):
    """Immutable input payload for one post-reduce `TestCaseTask` shard."""

    __test__ = False
    model_config = ConfigDict(extra="forbid")

    feature_id: str
    feature_title: str
    reduce_task_id: str
    analyze_task_id: str
    shard_index: int = Field(default=0, ge=0)
    total_shards: int = Field(default=1, ge=1)
    scope_ids: List[str] = Field(default_factory=list)
    scope_titles: List[str] = Field(default_factory=list)


class TaskSpec(LLMBaseModel):
    """First-class schedulable unit in the flat global v5 Task DAG."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    feature_id: str
    kind: TaskKind
    deps: List[str] = Field(default_factory=list)
    input_hash: str
    est_tokens: int = Field(default=0, ge=0)
    analyze: Optional[AnalyzePayload] = Field(default=None)
    reduce: Optional[ReducePayload] = Field(default=None)
    render_srs: Optional[RenderSrsPayload] = Field(default=None)
    testcase: Optional[TestCasePayload] = Field(default=None)

    @model_validator(mode="after")
    def _validate_payload_binding(self) -> "TaskSpec":
        expected = {
            "analyze": self.analyze,
            "reduce": self.reduce,
            "render_srs": self.render_srs,
            "testcase": self.testcase,
        }
        if expected[self.kind] is None:
            raise ValueError(f"TaskSpec `{self.task_id}` (kind={self.kind}) 缺少对应的 {self.kind} payload")
        return self


class TaskResult(LLMBaseModel):
    """Execution outcome for one TaskSpec; `warm_messages` is strictly memory-only and excluded from disk cache."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    feature_id: str
    kind: TaskKind
    input_hash: str
    passed: bool = Field(default=False)
    status: TaskStatus = Field(default="pending")
    cached: bool = Field(default=False)
    error: str = Field(default="")
    artifact: Dict[str, Any] = Field(default_factory=dict)
    metrics: Dict[str, Any] = Field(default_factory=dict)
    warm_messages: Optional[List[Dict[str, Any]]] = Field(default=None, exclude=True)


class FeatureDagPlan(LLMBaseModel):
    """Standard 3-tier sub-DAG (`AnalyzeTask[] -> ReduceTask -> RenderSrsTask || TestCaseTask[]`) for one Feature."""

    model_config = ConfigDict(extra="forbid")

    feature_id: str
    title: str
    module: str = Field(default="")
    analyze_tasks: List[TaskSpec] = Field(default_factory=list)
    reduce_task: TaskSpec
    render_srs_task: TaskSpec
    testcase_tasks: List[TaskSpec] = Field(default_factory=list)
    est_frontend_tokens: int = Field(default=0, ge=0)
    est_backend_tokens: int = Field(default=0, ge=0)
    est_output_tokens: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _validate_non_empty_analyze_tasks(self) -> "FeatureDagPlan":
        if not self.analyze_tasks:
            raise ValueError(f"FeatureDagPlan `{self.feature_id}` 至少必须包含 1 个 AnalyzeTask")
        return self

    def all_tasks(self) -> List[TaskSpec]:
        return [*self.analyze_tasks, self.reduce_task, self.render_srs_task, *self.testcase_tasks]

    @property
    def is_light_page(self) -> bool:
        """Informational topology metric (`K == 1`); never used to fork execution paths."""
        return len(self.analyze_tasks) == 1


__all__ = [
    "AnalyzePayload",
    "FeatureDagPlan",
    "ReducePayload",
    "RenderSrsPayload",
    "ResolvedTarget",
    "TargetKind",
    "TargetSource",
    "TaskAction",
    "TaskFileSpec",
    "TaskKind",
    "TaskResult",
    "TaskSpec",
    "TaskStatus",
    "TaskWidgetRef",
    "TestCasePayload",
]
