"""Core data models for the workspace layer (call-tree nodes and backend route slices)."""
from __future__ import annotations

from typing import List

from pydantic import BaseModel, Field

from ..entities import TableSchemaEntity


class CallTreeNode(BaseModel):
    node_id: str
    kind: str
    name: str
    file_path: str
    start_line: int
    end_line: int
    depth: int
    code_snippet: str = ""


class BackendSlice(BaseModel):
    matched: bool = False
    route_id: str = ""
    route_name: str = ""
    route_method: str = ""
    route_path: str = ""
    controller_file: str = ""
    controller_line: int = 0
    call_tree: List[CallTreeNode] = Field(default_factory=list)
    table_schemas: List[TableSchemaEntity] = Field(default_factory=list)
    markdown_context: str = ""
    notes: str = ""
