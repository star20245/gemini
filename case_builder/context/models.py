"""Pure static data models (`PageFacts`, `UnitScope`) and shared UI/endpoint SSOT constants."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from pydantic import BaseModel

from ..frontend import ClientEntry, NetworkCall, UIActionSpec, UIRules
from ..workspace import BackendSlice, PathNormalizer

IMPLICIT_DIALOG_BUTTONS: FrozenSet[str] = frozenset({
    "确定", "确认", "取消", "关闭", "ok", "cancel", "close", "confirm",
})
MAX_ACTIVE_UI_BUTTONS: int = 60
WRITE_ENDPOINT_STEMS: FrozenSet[str] = frozenset({
    "save", "create", "add", "update", "edit", "delete", "remove", "submit",
    "publish", "approve", "reject", "export", "import", "upload", "login",
})


class AnomalySignal(BaseModel):
    code: str
    severity: str = "MEDIUM"  # HIGH | MEDIUM | LOW
    message: str


@dataclass
class PageFacts:
    """Whole-page deterministic static fact ground truth (zero Prompt text, zero service handles)."""

    entry: ClientEntry
    ui_rules: UIRules = field(default_factory=UIRules)
    network_calls: List[NetworkCall] = field(default_factory=list)
    backend_slices: List[BackendSlice] = field(default_factory=list)
    anomalies: List[AnomalySignal] = field(default_factory=list)
    unresolved_api_imports: Dict[str, List[str]] = field(default_factory=dict)
    route_index: Dict[str, BackendSlice] = field(default_factory=dict)
    action_index: Dict[str, UIActionSpec] = field(default_factory=dict)
    dict_context_text: str = ""
    unresolved_dict_codes: List[str] = field(default_factory=list)
    referenced_dict_codes: List[str] = field(default_factory=list)
    known_roles: List[str] = field(default_factory=list)
    roles_text: str = ""
    menu_breadcrumb: str = ""
    menu_code: str = ""
    net_summary: str = ""
    route_normalizer: Optional[PathNormalizer] = None
    _fact_clusters_cache: Optional[Tuple[Any, Dict[Tuple[str, str], List[Tuple[BackendSlice, List[str]]]]]] = field(
        default=None, repr=False, compare=False
    )


@dataclass
class UnitScope:
    """Projected static execution scope for one unit (unified for both U=1 full-page and U=K units)."""

    entry: ClientEntry
    unit_id: str = "U1"
    unit_name: str = ""
    is_unit_scoped: bool = False
    ui_rules: UIRules = field(default_factory=UIRules)
    network_calls: List[NetworkCall] = field(default_factory=list)
    backend_slices: List[BackendSlice] = field(default_factory=list)
    anomalies: List[AnomalySignal] = field(default_factory=list)
    unresolved_api_imports: Dict[str, List[str]] = field(default_factory=dict)
    route_ids: List[str] = field(default_factory=list)
    action_ids: List[str] = field(default_factory=list)
    assigned_action_specs: List[UIActionSpec] = field(default_factory=list)
    frontend_focus: str = ""
    shared_context: str = ""
    sibling_units_summary: str = ""
    client_snippets_text: str = ""
    backend_slice_text: str = ""
    evidence_manifest_text: str = ""
    locked_skeleton_text: str = ""
    ui_action_skeleton_text: str = ""
    source_corpus: str = ""
    included_backend_ranges: Dict[str, Optional[List[Tuple[int, int]]]] = field(default_factory=dict)
    supplemental_context: str = ""
    unread_index_count: int = 0
    truncated_snippet_count: int = 0
    dict_context_text: str = ""
    unresolved_dict_codes: List[str] = field(default_factory=list)
    referenced_dict_codes: List[str] = field(default_factory=list)
    known_roles: List[str] = field(default_factory=list)
    roles_text: str = ""
    menu_breadcrumb: str = ""
    menu_code: str = ""
    net_summary: str = ""
    route_normalizer: Optional[PathNormalizer] = None
