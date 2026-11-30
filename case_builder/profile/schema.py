from typing import List, Optional
from pydantic import Field

from ..utils import LLMBaseModel


class ProjectSection(LLMBaseModel):
    client_dir: Optional[str] = None
    framework: Optional[str] = None
    include_patterns: List[str] = Field(default_factory=list)
    exclude_patterns: List[str] = Field(default_factory=list)
    ignore_path_patterns: List[str] = Field(default_factory=list)


class RoutingSection(LLMBaseModel):
    gateway_prefixes: List[str] = Field(default_factory=list)
    context_paths: List[str] = Field(default_factory=list)
    strip_suffixes: List[str] = Field(default_factory=list)
    api_prefix_var_names: List[str] = Field(default_factory=list)
    ignore_unmatched_prefixes: List[str] = Field(default_factory=list)


class UIExtractionSection(LLMBaseModel):
    field_config_files: List[str] = Field(default_factory=list)
    form_config_array_names: List[str] = Field(default_factory=list)
    dict_call_functions: List[str] = Field(default_factory=list)
    dict_code_arg_keys: List[str] = Field(default_factory=list)
    shell_component_tags: List[str] = Field(default_factory=list)
    component_barrel_globs: List[str] = Field(default_factory=list)


class BackendSlicingSection(LLMBaseModel):
    xml_vendor_suffixes: List[str] = Field(default_factory=list)
    noise_methods: List[str] = Field(default_factory=list)
    max_slice_nodes: Optional[int] = None
    max_prompt_slice_chars: Optional[int] = None
    max_single_snippet_chars: Optional[int] = None
    explore_backend: Optional[str] = None


class BaselineSection(LLMBaseModel):
    extra_guard_globs: List[str] = Field(default_factory=list)
    extra_backend_config_globs: List[str] = Field(default_factory=list)
    extra_redact_keys: List[str] = Field(default_factory=list)


class ProjectDialectProfile(LLMBaseModel):
    """项目级声明式方言契约 (.casebuilder.yml)"""
    version: int = 1
    project: ProjectSection = Field(default_factory=ProjectSection)
    routing: RoutingSection = Field(default_factory=RoutingSection)
    ui_extraction: UIExtractionSection = Field(default_factory=UIExtractionSection)
    backend_slicing: BackendSlicingSection = Field(default_factory=BackendSlicingSection)
    baseline: BaselineSection = Field(default_factory=BaselineSection)

    def is_empty(self) -> bool:
        return self.model_dump(exclude={"version"}) == type(self)().model_dump(exclude={"version"})
