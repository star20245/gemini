"""Unified configuration models: PipelineConfig, ProjectConfig (.casebuilder.yml), and ModelBudgetProfile."""
from __future__ import annotations

import hashlib
import logging
import os
from typing import Any, List, Optional, Tuple

import yaml
from pydantic import BaseModel, Field, field_validator

from .budget import BUDGET_PRESETS, ModelBudgetProfile
from .utils import LLMBaseModel

logger = logging.getLogger(__name__)


class ProjectSection(LLMBaseModel):
    client_dir: Optional[str] = None
    manifest_path: Optional[str] = None
    include_flowchart: bool = False
    include_patterns: List[str] = Field(default_factory=list)
    exclude_patterns: List[str] = Field(default_factory=list)
    ignore_path_patterns: List[str] = Field(default_factory=list)


class RoutingSection(LLMBaseModel):
    gateway_prefixes: List[str] = Field(default_factory=list)
    context_paths: List[str] = Field(default_factory=list)
    strip_suffixes: List[str] = Field(default_factory=list)
    ignore_unmatched_prefixes: List[str] = Field(default_factory=list)


class BackendSlicingSection(LLMBaseModel):
    xml_vendor_suffixes: List[str] = Field(default_factory=list)
    noise_methods: List[str] = Field(default_factory=list)
    max_slice_nodes: Optional[int] = None
    max_prompt_slice_chars: Optional[int] = None
    max_single_snippet_chars: Optional[int] = None


class ProgressivePolicy(LLMBaseModel):
    """Single source of truth for 0-LLM physical task planning limits and unit concurrency."""

    enabled: bool = True
    max_routes_per_unit: int = Field(default=6, ge=1)
    max_unit_exec_chars: int = Field(default=22_000, ge=4_000)
    max_unit_workers: int = Field(default=4, ge=1)
    unit_backend_budget_ceiling: int = Field(default=32_000, ge=4_000)


def _coerce_budget_profile(value: Any) -> Any:
    """Coerce `.casebuilder.yml` `budget` values (preset name, `{preset: ..., ...}`, or mapping) into ModelBudgetProfile."""
    if value is None:
        return ModelBudgetProfile()
    if isinstance(value, ModelBudgetProfile):
        return value
    if isinstance(value, str):
        preset = value.strip()
        return ModelBudgetProfile.from_preset(preset) if preset else ModelBudgetProfile()
    if isinstance(value, dict):
        data = dict(value)
        raw_preset = data.pop("preset", None)
        if raw_preset is not None:
            preset_str = str(raw_preset).strip()
            if preset_str:
                return ModelBudgetProfile.from_preset(preset_str, **data)
        raw_name = data.get("profile_name")
        if isinstance(raw_name, str) and raw_name.strip().lower() in BUDGET_PRESETS:
            preset_key = raw_name.strip().lower()
            overrides = {k: v for k, v in data.items() if k != "profile_name"}
            return ModelBudgetProfile.from_preset(preset_key, **overrides)
        return data
    return value


class ProjectConfig(LLMBaseModel):
    """Declarative project dialect configuration loaded from `.casebuilder.yml`."""

    version: int = 1
    project: ProjectSection = Field(default_factory=ProjectSection)
    routing: RoutingSection = Field(default_factory=RoutingSection)
    backend_slicing: BackendSlicingSection = Field(default_factory=BackendSlicingSection)
    progressive: ProgressivePolicy = Field(default_factory=ProgressivePolicy)
    budget: ModelBudgetProfile = Field(default_factory=ModelBudgetProfile)

    @field_validator("budget", mode="before")
    @classmethod
    def _validate_budget(cls, value: Any) -> Any:
        return _coerce_budget_profile(value)

    def is_empty(self) -> bool:
        return self.model_dump(exclude={"version"}) == type(self)().model_dump(exclude={"version"})

    def fingerprint(self) -> str:
        if self.is_empty():
            return ""
        return hashlib.sha256(self.model_dump_json().encode("utf-8")).hexdigest()[:12]


DEFAULT_CONFIG_FILENAMES = (".casebuilder.yml", ".casebuilder.yaml")


def find_project_config_file(
    project_root: str,
    explicit_path: Optional[str] = None,
    raw_root: Optional[str] = None,
) -> Optional[str]:
    if explicit_path:
        p = explicit_path if os.path.isabs(explicit_path) else os.path.join(project_root, explicit_path)
        if os.path.isfile(p):
            return os.path.abspath(p)
        if os.path.isfile(explicit_path):
            return os.path.abspath(explicit_path)
        return None
    for base in filter(None, dict.fromkeys([project_root, raw_root])):
        for name in DEFAULT_CONFIG_FILENAMES:
            cand = os.path.join(base, name)
            if os.path.isfile(cand):
                return os.path.abspath(cand)
    return None


def load_project_config(
    project_root: str,
    explicit_path: Optional[str] = None,
    raw_root: Optional[str] = None,
) -> Tuple[ProjectConfig, Optional[str]]:
    path = find_project_config_file(project_root, explicit_path=explicit_path, raw_root=raw_root)
    if not path:
        return ProjectConfig(), None
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            raw = yaml.safe_load(f) or {}
        if not isinstance(raw, dict):
            return ProjectConfig(), path
        return ProjectConfig.model_validate(raw), path
    except Exception as exc:
        logger.warning("[Config] 加载项目配置 %s 失败，将使用默认配置: %s", path, exc)
        return ProjectConfig(), None


class PipelineConfig(BaseModel):
    """Typed runtime configuration shared across ContextBuilder, Pipeline, and CLI."""

    project_root: str = "."
    client_dir: Optional[str] = None
    output_dir: Optional[str] = None
    profile_path: Optional[str] = None
    auto_index: bool = True
    mode: str = "full"  # full | srs
    max_steps: int = 5
    max_critic_retries: int = 1
    semantic_critic: str = "strict"  # strict | warn | off
    include_patterns: Optional[List[str]] = None
    exclude_patterns: Optional[List[str]] = None
    only_menu: bool = False
    changed_since: Optional[str] = None
    dict_file: Optional[str] = None
    context_file: Optional[str] = None
    include_user_rules: Optional[bool] = None
    include_flowchart: bool = False
    progressive: ProgressivePolicy = Field(default_factory=ProgressivePolicy)
