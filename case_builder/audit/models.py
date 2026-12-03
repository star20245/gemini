from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field


class AuditMetrics(BaseModel):
    total_entries: int = 0
    registered_routes: int = 0
    backend_controller_files: int = 0
    zero_call_entries: int = 0
    matched_be_entries: int = 0
    matched_unique_routes: int = 0
    entries_with_tables: int = 0
    total_unique_tables: int = 0
    unique_dict_codes: int = 0
    max_call_tree_nodes: int = 0
    max_prompt_slice_chars: int = 0
    controller_survival_rate: float = 1.0
    unmatched_calls_total: int = 0
    param_prefix_unmatched_calls: int = 0
    unmatched_prefix_counts: Dict[str, int] = Field(default_factory=dict)
    anomaly_counts: Dict[str, int] = Field(default_factory=dict)


class SampleEvidence(BaseModel):
    entry_title: str
    route_path: str
    component_path: str
    detail: str
    related_files: List[str] = Field(default_factory=list)


class RootCauseCluster(BaseModel):
    cluster_id: str
    probe_id: str
    severity: str
    impact_score: int = 0
    affected_entries: int = 0
    recommended_layer: str
    suggested_targets: List[str] = Field(default_factory=list)
    summary: str
    samples: List[SampleEvidence] = Field(default_factory=list)


class AuditRunOptions(BaseModel):
    client_dir: Optional[str] = None
    framework: Optional[str] = None
    include_standalone: bool = False
    include_patterns: List[str] = Field(default_factory=list)
    exclude_patterns: List[str] = Field(default_factory=list)
    only_menu: bool = False
    dict_file: Optional[str] = None
    context_file: Optional[str] = None
    profile_path: Optional[str] = None


class AuditReport(BaseModel):
    schema_version: str = "1.0"
    project_root: str
    client_root: str
    generated_at: str
    dialect_profile_used: Optional[str] = None
    run_options: AuditRunOptions = Field(default_factory=AuditRunOptions)
    metrics: AuditMetrics
    clusters: List[RootCauseCluster] = Field(default_factory=list)
    telemetry_hotspots: List[Dict[str, Any]] = Field(default_factory=list)
    generation_telemetry: Dict[str, Any] = Field(default_factory=dict)


class MetricRegression(BaseModel):
    metric: str
    before: Any
    after: Any
    reason: str


class AuditDiffReport(BaseModel):
    passed: bool = True
    regressions: List[MetricRegression] = Field(default_factory=list)
    improvements: List[str] = Field(default_factory=list)
    metric_deltas: Dict[str, Any] = Field(default_factory=dict)
    cluster_deltas: Dict[str, Dict[str, int]] = Field(default_factory=dict)
    summary: str = ""
