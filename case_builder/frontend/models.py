"""Frontend adapter contracts and structured UI/network extraction models."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Tuple
from pydantic import BaseModel, Field


class ClientEntry(BaseModel):
    """Generic business entry (menu item, route page, or standalone view)."""

    entry_id: str = Field(description="入口唯一标识")
    entry_title: str = Field(description="菜单或功能名称")
    route_path: str = Field(description="前端路由/页面标识")
    component_path: str = Field(description="关联视图组件相对路径")
    module: Optional[str] = Field(default="", description="所属模块")
    is_standalone: bool = Field(default=False, description="是否为未被路由引用的孤立视图")
    consumed_components: List[str] = Field(default_factory=list, description="已聚合子组件路径")
    meta: Dict[str, Any] = Field(default_factory=dict, description="附加元数据")


class FieldSpec(BaseModel):
    label: str = ""
    prop: str = ""
    widget_type: str = ""
    source_section: str = ""
    required: bool = False
    constraints: str = ""
    options: List[str] = Field(default_factory=list)
    dict_code: str = ""
    show_if: str = ""
    disabled: str = ""


class UIActionSpec(BaseModel):
    name: str
    handler: str = ""
    permission: str = ""
    trigger_condition: str = ""
    api_ref: str = ""
    source_file: str = ""
    source_line: int = 0
    container: str = ""
    status: str = "active"  # active | commented
    origin: str = "local"  # local | widget
    widget_tag: str = ""


class SourceBlockSpec(BaseModel):
    """Source slice range metadata for exact EvidenceLedger accounting."""

    rel_path: str
    title: str = ""
    lang: str = ""
    start_line: int = 1
    end_line: int = 1
    truncated: bool = False
    rendered_snippet: str = ""


class UIRules(BaseModel):
    validation_rules: List[str] = Field(default_factory=list)
    state_controls: List[str] = Field(default_factory=list)
    data_mappings: List[str] = Field(default_factory=list)
    raw_snippets: List[str] = Field(default_factory=list)
    source_blocks: List[SourceBlockSpec] = Field(default_factory=list)
    fields: List[FieldSpec] = Field(default_factory=list)
    actions: List[UIActionSpec] = Field(default_factory=list)
    permissions: List[str] = Field(default_factory=list)
    aggregated_components: List[str] = Field(default_factory=list)
    widget_refs: List[Dict[str, str]] = Field(default_factory=list)
    child_entry_refs: List[Dict[str, str]] = Field(default_factory=list)
    unresolved_shells: List[str] = Field(default_factory=list)
    referenced_dict_codes: List[str] = Field(default_factory=list)


class NetworkCall(BaseModel):
    method: str = Field(default="POST")
    path: str
    callee_name: str = Field(default="")
    api_file: Optional[str] = Field(default="")
    source_line: int = Field(default=0)
    params: List[str] = Field(default_factory=list)
    source: str = Field(default="static")


class IClientAdapter(ABC):
    """Minimal 3-method SPI for frontend scanners."""

    @abstractmethod
    def discover_entries(self, client_root: str) -> List[ClientEntry]:
        pass

    @abstractmethod
    def extract_ui_rules(self, client_root: str, component_path: str) -> UIRules:
        pass

    @abstractmethod
    def extract_network_calls(self, client_root: str, component_path: str) -> List[NetworkCall]:
        pass

    def extract_network_calls_with_unresolved(
        self, client_root: str, component_path: str
    ) -> Tuple[List[NetworkCall], Dict[str, List[str]]]:
        return self.extract_network_calls(client_root, component_path), {}

    def with_dialect_profile(self, dialect_profile: Optional[Any]) -> "IClientAdapter":
        return self

    def with_repo_index(self, repo_index: Optional[Any]) -> "IClientAdapter":
        return self

    def with_routed_components(self, routed_components: Optional[Dict[str, Tuple[str, str]]]) -> "IClientAdapter":
        return self

    def extract_verification_context(self, source_corpus: str, max_chars: int = 3000) -> str:
        return ""

    def extract_component_outline(self, client_root: str, rel_path: str) -> str:
        return ""

    def validate_entry_integrity(self, client_root: str, component_path: str) -> List[str]:
        return []

    def content_fingerprint(self, client_root: str) -> str:
        return ""
