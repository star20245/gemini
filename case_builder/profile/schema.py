from typing import Any, List, Optional
from pydantic import BaseModel, Field, model_validator


def _strip_none_recursive(data: Any) -> Any:
    """将大模型输出的显式 null 字段剔除，以便回退到 Pydantic 默认值（如 [] / {}）"""
    if isinstance(data, dict):
        cleaned = {}
        for k, v in data.items():
            if v is None:
                continue
            cleaned[k] = _strip_none_recursive(v)
        return cleaned
    if isinstance(data, list):
        return [_strip_none_recursive(x) for x in data if x is not None]
    return data


class ProjectSection(BaseModel):
    client_dir: Optional[str] = None
    framework: Optional[str] = None
    include_patterns: List[str] = Field(default_factory=list)
    exclude_patterns: List[str] = Field(default_factory=list)
    ignore_path_patterns: List[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _coerce_nulls(cls, data: Any) -> Any:
        return _strip_none_recursive(data) if isinstance(data, dict) else data


class RoutingSection(BaseModel):
    gateway_prefixes: List[str] = Field(default_factory=list)
    context_paths: List[str] = Field(default_factory=list)
    strip_suffixes: List[str] = Field(default_factory=list)
    api_prefix_var_names: List[str] = Field(default_factory=list)
    ignore_unmatched_prefixes: List[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _coerce_nulls(cls, data: Any) -> Any:
        return _strip_none_recursive(data) if isinstance(data, dict) else data


class UIExtractionSection(BaseModel):
    field_config_files: List[str] = Field(default_factory=list)
    form_config_array_names: List[str] = Field(default_factory=list)
    dict_call_functions: List[str] = Field(default_factory=list)
    dict_code_arg_keys: List[str] = Field(default_factory=list)
    shell_component_tags: List[str] = Field(default_factory=list)
    component_barrel_globs: List[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _coerce_nulls(cls, data: Any) -> Any:
        return _strip_none_recursive(data) if isinstance(data, dict) else data


class BackendSlicingSection(BaseModel):
    xml_vendor_suffixes: List[str] = Field(default_factory=list)
    noise_methods: List[str] = Field(default_factory=list)
    max_slice_nodes: Optional[int] = None
    max_prompt_slice_chars: Optional[int] = None
    max_single_snippet_chars: Optional[int] = None
    explore_backend: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def _coerce_nulls(cls, data: Any) -> Any:
        return _strip_none_recursive(data) if isinstance(data, dict) else data


class BaselineSection(BaseModel):
    extra_guard_globs: List[str] = Field(default_factory=list)
    extra_backend_config_globs: List[str] = Field(default_factory=list)
    extra_redact_keys: List[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _coerce_nulls(cls, data: Any) -> Any:
        return _strip_none_recursive(data) if isinstance(data, dict) else data


class ProjectDialectProfile(BaseModel):
    """项目级声明式方言契约 (.casebuilder.yml)"""
    version: int = 1
    project: ProjectSection = Field(default_factory=ProjectSection)
    routing: RoutingSection = Field(default_factory=RoutingSection)
    ui_extraction: UIExtractionSection = Field(default_factory=UIExtractionSection)
    backend_slicing: BackendSlicingSection = Field(default_factory=BackendSlicingSection)
    baseline: BaselineSection = Field(default_factory=BaselineSection)

    @model_validator(mode="before")
    @classmethod
    def _coerce_nulls(cls, data: Any) -> Any:
        return _strip_none_recursive(data) if isinstance(data, dict) else data

    def is_empty(self) -> bool:
        return (
            not self.project.client_dir
            and not self.project.framework
            and not self.project.include_patterns
            and not self.project.exclude_patterns
            and not self.project.ignore_path_patterns
            and not self.routing.gateway_prefixes
            and not self.routing.context_paths
            and not self.routing.strip_suffixes
            and not self.routing.api_prefix_var_names
            and not self.routing.ignore_unmatched_prefixes
            and not self.ui_extraction.field_config_files
            and not self.ui_extraction.form_config_array_names
            and not self.ui_extraction.dict_call_functions
            and not self.ui_extraction.dict_code_arg_keys
            and not self.ui_extraction.shell_component_tags
            and not self.ui_extraction.component_barrel_globs
            and not self.backend_slicing.xml_vendor_suffixes
            and not self.backend_slicing.noise_methods
            and self.backend_slicing.max_slice_nodes is None
            and self.backend_slicing.max_prompt_slice_chars is None
            and self.backend_slicing.max_single_snippet_chars is None
            and self.backend_slicing.explore_backend is None
            and not self.baseline.extra_guard_globs
            and not self.baseline.extra_backend_config_globs
            and not self.baseline.extra_redact_keys
        )
