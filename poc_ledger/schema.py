from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple

from pydantic import BaseModel, Field

RuleCategory = Literal[
    "validation",
    "permission_guard",
    "state_transition",
    "calculation",
    "ui_interaction",
]

UiSurfaceKind = Literal[
    "table",
    "filter_bar",
    "form",
    "toolbar",
    "tree",
    "detail_panel",
]


BehaviorTriggerType = Literal[
    "user_action",
    "form_submit",
    "query_filter",
    "auto_load",
    "ui_event",
    "logic_only",
]


def normalize_table_names(tables: Sequence[str]) -> List[str]:
    """Canonicalize physical table names (strip whitespace/quotes/brackets per segment, lowercase, dedup)."""
    out: List[str] = []
    seen = set()
    for raw in tables:
        if not raw:
            continue
        parts = [seg.strip().strip("`\"'[]").strip().lower() for seg in str(raw).split(".")]
        t = ".".join(p for p in parts if p)
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


# --- S0: 轻量事实索引 (0-LLM 入口坐标，不预展开 call_tree) ---


class FrontendSourceRef(BaseModel):
    file_path: str
    start_line: int = 1
    end_line: int = 0
    role: str = "view"


class EndpointEntry(BaseModel):
    method: str
    path: str
    is_write_op: bool
    entry_symbol: str = ""
    entry_file: str = ""
    entry_start_line: int = 1
    entry_end_line: int = 0
    frontend_call_sites: List[str] = Field(default_factory=list)
    tables: List[str] = Field(default_factory=list)


class FactIndex(BaseModel):
    entry_id: str
    page_title: str
    frontend_files: List[FrontendSourceRef] = Field(default_factory=list)
    frontend_actions: List[Dict[str, str]] = Field(default_factory=list)
    endpoints: List[EndpointEntry] = Field(default_factory=list)


# --- S1: 业务动作拆解 (Behavior Units + 共享上下文) ---


class EvidenceAnchor(BaseModel):
    file_path: str
    start_line: int
    end_line: int
    symbol: Optional[str] = None
    tier: Literal["frontend", "backend_entry", "backend_domain", "data_access"] = "backend_domain"


class SharedContextAtom(BaseModel):
    context_id: str
    name: str
    kind: Literal["state_var", "dict_enum", "permission", "shared_guard"]
    summary: str
    code_key: Optional[str] = None
    anchors: List[EvidenceAnchor] = Field(default_factory=list)


class BehaviorUnit(BaseModel):
    action_id: str
    module_group: str
    name: str
    trigger_type: BehaviorTriggerType
    ui_label: Optional[str] = None
    covered_ui_labels: List[str] = Field(default_factory=list)
    is_write_op: bool
    inputs: List[str] = Field(default_factory=list)
    outputs: List[str] = Field(default_factory=list)
    api_endpoints: List[str] = Field(default_factory=list)
    affected_tables: List[str] = Field(default_factory=list)
    shared_context_refs: List[str] = Field(default_factory=list)
    anchors: List[EvidenceAnchor] = Field(default_factory=list)


class BehaviorPlan(BaseModel):
    entry_id: str
    page_title: str
    shared_contexts: List[SharedContextAtom] = Field(default_factory=list)
    behaviors: List[BehaviorUnit] = Field(default_factory=list)


# --- S2: 单动作按需渐进取证 ---


class RuleAtom(BaseModel):
    rule_id: str
    action_ids: List[str] = Field(default_factory=list)
    category: RuleCategory
    condition: str
    constraint_or_logic: str
    outcome: str
    is_negative_branch: bool
    shared_context_refs: List[str] = Field(default_factory=list)
    anchors: List[EvidenceAnchor] = Field(default_factory=list)


class ActionExtractionOutput(BaseModel):
    """Structured output schema for S2 DRAFT phase (tools XOR response_format)."""

    rules: List[RuleAtom] = Field(default_factory=list)
    updated_inputs: List[str] = Field(default_factory=list)
    updated_outputs: List[str] = Field(default_factory=list)
    affected_tables: List[str] = Field(default_factory=list)
    new_shared_contexts: List[SharedContextAtom] = Field(default_factory=list)


class ToolCallRecord(BaseModel):
    turn: int
    tool: str
    args: Dict[str, Any] = Field(default_factory=dict)
    ok: bool = True
    result_chars: int = 0


class ActionPullTrace(BaseModel):
    action_id: str
    api_endpoints: List[str] = Field(default_factory=list)
    tool_turns: int = 0
    total_llm_turns: int = 0
    format_retries: int = 0
    draft_errors: List[str] = Field(default_factory=list)
    chars_read: int = 0
    elapsed_ms: int = 0
    codegraph_indexed: bool = False
    observed_ranges: Dict[str, List[Tuple[int, int]]] = Field(default_factory=dict)
    tool_calls: List[ToolCallRecord] = Field(default_factory=list)
    stop_reason: str = "done"


class ActionEvidenceResult(BaseModel):
    action_id: str
    rules: List[RuleAtom] = Field(default_factory=list)
    updated_inputs: List[str] = Field(default_factory=list)
    updated_outputs: List[str] = Field(default_factory=list)
    affected_tables: List[str] = Field(default_factory=list)
    new_shared_contexts: List[SharedContextAtom] = Field(default_factory=list)
    trace: ActionPullTrace


# --- S1c: 受控按需界面结构取证 (UI Surfaces: 表格列/筛选栏/表单/工具栏/详情面板) ---


class UiItemAtom(BaseModel):
    """Single source-verified static UI display item or interactive control."""

    label: str
    field_key: Optional[str] = None
    widget_type: Optional[str] = None
    note: str = ""
    anchors: List[EvidenceAnchor] = Field(default_factory=list)


class UiSurfaceAtom(BaseModel):
    """Page-level cohesive static UI structure region."""

    surface_id: str
    module_group: str
    kind: UiSurfaceKind
    name: str
    action_ids: List[str] = Field(default_factory=list)
    items: List[UiItemAtom] = Field(default_factory=list)
    anchors: List[EvidenceAnchor] = Field(default_factory=list)


class UiSurfaceExtractionOutput(BaseModel):
    """Structured output schema for S1c DRAFT phase (tools XOR response_format)."""

    ui_surfaces: List[UiSurfaceAtom] = Field(default_factory=list)


class UiSurfacePullResult(BaseModel):
    """Persisted S1c artifact (03_ui_surfaces.json) reusing ActionPullTrace."""

    entry_id: str
    ui_surfaces: List[UiSurfaceAtom] = Field(default_factory=list)
    trace: ActionPullTrace


# --- S3: 规则账本与门禁回流 ---


class PageRuleLedger(BaseModel):
    entry_id: str
    page_title: str
    shared_contexts: List[SharedContextAtom] = Field(default_factory=list)
    behaviors: List[BehaviorUnit] = Field(default_factory=list)
    rules: List[RuleAtom] = Field(default_factory=list)
    ui_surfaces: List[UiSurfaceAtom] = Field(default_factory=list)
    observed_ranges: Dict[str, List[Tuple[int, int]]] = Field(default_factory=dict)
    observed_ranges_by_action: Dict[str, Dict[str, List[Tuple[int, int]]]] = Field(
        default_factory=dict
    )
    ui_observed_ranges: Dict[str, List[Tuple[int, int]]] = Field(default_factory=dict)


class GateFinding(BaseModel):
    gate: Literal["G1", "G2", "G3", "G4", "G5"]
    severity: Literal["ERROR", "WARNING"]
    code: str
    target_id: str
    message: str


class GateReport(BaseModel):
    passed: bool
    findings: List[GateFinding] = Field(default_factory=list)
    metrics: Dict[str, float] = Field(default_factory=dict)
    reflow_action_ids: List[str] = Field(default_factory=list)
    reflow_ui: bool = False
    patch_targets: List[Dict[str, str]] = Field(default_factory=list)
