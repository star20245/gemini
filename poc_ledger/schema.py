from __future__ import annotations

from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, Field


class ProbeHit(BaseModel):
    kind: Literal[
        "async_dispatch",
        "state_transition",
        "strategy_dispatch",
        "side_effect_guard",
    ]
    file_path: str
    line: int
    symbol: str
    clue: str
    candidates: List[str] = Field(default_factory=list)


class MethodNodeSummary(BaseModel):
    symbol: str
    file_path: str
    start_line: int
    end_line: int
    depth: int
    is_executable: bool = True
    is_thin_wrapper: bool = False
    branch_count: int = 0
    probes: List[ProbeHit] = Field(default_factory=list)


class EndpointIndex(BaseModel):
    method: str
    path: str
    is_write_op: bool
    frontend_call_sites: List[str] = Field(default_factory=list)
    call_chain: List[MethodNodeSummary] = Field(default_factory=list)


class FactIndex(BaseModel):
    entry_id: str
    page_title: str
    frontend_actions: List[Dict[str, str]] = Field(default_factory=list)
    endpoints: List[EndpointIndex] = Field(default_factory=list)


class EvidenceAnchor(BaseModel):
    file_path: str
    start_line: int
    end_line: int
    symbol: Optional[str] = None
    tier: Literal["frontend", "backend_entry", "backend_domain", "sql"]


class SharedContextAtom(BaseModel):
    context_id: str
    name: str
    kind: Literal["state_var", "dict_enum", "permission", "shared_guard"]
    summary: str
    dict_code: Optional[str] = None
    anchors: List[EvidenceAnchor] = Field(default_factory=list)


class BehaviorUnit(BaseModel):
    action_id: str
    module_group: str
    name: str
    trigger_type: Literal[
        "button",
        "row_action",
        "form_submit",
        "filter_query",
        "tree_event",
        "auto_load",
    ]
    ui_label: Optional[str] = None
    is_write_op: bool
    inputs: List[str] = Field(default_factory=list)
    outputs: List[str] = Field(default_factory=list)
    api_endpoints: List[str] = Field(default_factory=list)
    affected_tables: List[str] = Field(default_factory=list)
    shared_context_refs: List[str] = Field(default_factory=list)
    anchors: List[EvidenceAnchor] = Field(default_factory=list)


class RuleAtom(BaseModel):
    rule_id: str
    action_ids: List[str]
    category: Literal[
        "validation",
        "permission_guard",
        "state_transition",
        "calculation",
        "ui_interaction",
    ]
    condition: str
    constraint_or_logic: str
    outcome: str
    is_negative_branch: bool
    shared_context_refs: List[str] = Field(default_factory=list)
    anchors: List[EvidenceAnchor] = Field(default_factory=list)


class PageRuleLedger(BaseModel):
    entry_id: str
    page_title: str
    shared_contexts: List[SharedContextAtom] = Field(default_factory=list)
    behaviors: List[BehaviorUnit] = Field(default_factory=list)
    rules: List[RuleAtom] = Field(default_factory=list)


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
    patch_targets: List[Dict[str, str]] = Field(default_factory=list)
