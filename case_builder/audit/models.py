from typing import List, Dict, Any, Optional
from pydantic import BaseModel, Field


class AuditMetrics(BaseModel):
    """仓库级聚合健康指标快照（用于基线对比与回归门禁）"""
    total_entries: int = 0
    registered_routes: int = 0
    backend_controller_files: int = 0
    total_fields: int = 0
    zero_field_entries: int = 0
    zero_field_with_hint_entries: int = 0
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
    """最小定位样本，供人工审查或离线 Healer 复现"""
    entry_title: str
    route_path: str
    component_path: str
    detail: str
    related_files: List[str] = Field(default_factory=list)


class RootCauseCluster(BaseModel):
    """按根因指纹聚类的缺陷集群"""
    cluster_id: str = Field(description="如 INV03_ZERO_TABLE_CONVERSION")
    probe_id: str = Field(description="INV-01 .. INV-06")
    severity: str = Field(description="HIGH | MEDIUM | LOW")
    impact_score: int = 0
    affected_entries: int = 0
    recommended_layer: str = Field(
        description="建议修复层级: DIALECT_CONFIG | ENGINE_HEAL | INDEX_REFRESH | MANUAL"
    )
    suggested_targets: List[str] = Field(
        default_factory=list,
        description="建议检查的引擎模块或配置段 (如 vue_adapter, graph_slicer, .casebuilder.yml)"
    )
    summary: str
    samples: List[SampleEvidence] = Field(default_factory=list, description="最多保留 3 条代表性样本")


class AuditRunOptions(BaseModel):
    """记录生成 AuditReport 时的扫描过滤口径，确保离线 Healer 门禁 3 同口径复跑对比"""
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
