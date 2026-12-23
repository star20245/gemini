"""Shared data models and Stage-1 prompt template for the context package."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from pydantic import BaseModel

from ..frontend import ClientEntry, NetworkCall, UIActionSpec, UIRules
from ..workspace import BackendSlice, PathNormalizer

USER_PROMPT_TEMPLATE = """请对以下业务功能进行端到端分析，输出标准功能需求规格说明书（SRS）与技术溯源资产：

### 1. 业务功能入口信息
- **功能名称**: {feature_title}
- **前端路由**: `{menu_path}`
- **关联视图组件**: `{component_path}`
- **触发的网络接口**: {network_calls_summary}

### 2. 关联证据文件地图 (按需调工具精读)
{evidence_manifest_text}

### 3. 前端界面规则与关键源码切片
{client_snippets_text}

### 4. 后端 CodeGraph 拓扑调用链路切片
{backend_slice_text}
"""


class AnomalySignal(BaseModel):
    code: str
    severity: str = "MEDIUM"  # HIGH | MEDIUM | LOW
    message: str


@dataclass
class EntryContext:
    """Complete deterministic context prepared for investigating one feature entry."""

    entry: ClientEntry
    ui_rules: UIRules
    network_calls: List[NetworkCall]
    backend_slices: List[BackendSlice]
    anomalies: List[AnomalySignal]
    unresolved_api_imports: Dict[str, List[str]]
    user_prompt: str
    source_corpus: str
    included_backend_ranges: Dict[str, Optional[List[Tuple[int, int]]]] = field(default_factory=dict)
    dict_context_text: str = ""
    unresolved_dict_codes: List[str] = field(default_factory=list)
    referenced_dict_codes: List[str] = field(default_factory=list)
    known_roles: List[str] = field(default_factory=list)
    menu_breadcrumb: str = ""
    menu_code: str = ""
    net_summary: str = ""
    supplemental_context: str = ""
    unread_index_count: int = 0
    truncated_snippet_count: int = 0
    assigned_action_names: List[str] = field(default_factory=list)
    assigned_action_specs: List[UIActionSpec] = field(default_factory=list)
    route_normalizer: Optional[PathNormalizer] = None
