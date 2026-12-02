"""统一流水线配置与单入口证据包契约，收敛跨层参数透传。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from pydantic import BaseModel

if TYPE_CHECKING:
    from .agent.anomaly_detector import AnomalySignal
    from .agent.critic import EvidenceContext
    from .client.base import ClientEntry, NetworkCall, UIRules
    from .graph.graph_slicer import BackendSlice
    from .model.entities import FieldDictionaryEntity


class PipelineConfig(BaseModel):
    """ProjectAnalyzer 与 PipelineOrchestrator 共享的强类型配置对象。"""

    project_root: str = "."
    client_dir: Optional[str] = None
    framework: Optional[str] = None
    output_dir: Optional[str] = None
    auto_index: bool = True
    max_steps: int = 5
    max_critic_retries: int = 1
    mode: str = "full"
    include_standalone: bool = False
    dict_file: Optional[str] = None
    context_file: Optional[str] = None
    include_patterns: Optional[List[str]] = None
    exclude_patterns: Optional[List[str]] = None
    only_menu: bool = False
    changed_since: Optional[str] = None
    noise_backend_symbols: Optional[List[str]] = None
    profile_path: Optional[str] = None
    use_memory: bool = True
    clear_memory: bool = False
    memory_path: Optional[str] = None
    verify_sql_dicts: bool = True
    semantic_critic: str = "strict"

    def analyzer_kwargs(self) -> Dict[str, Any]:
        return {
            "project_root": self.project_root,
            "client_dir": self.client_dir,
            "framework": self.framework,
            "auto_index": self.auto_index,
            "include_standalone": self.include_standalone,
            "dict_file": self.dict_file,
            "context_file": self.context_file,
            "include_patterns": self.include_patterns,
            "exclude_patterns": self.exclude_patterns,
            "only_menu": self.only_menu,
            "changed_since": self.changed_since,
            "noise_backend_symbols": self.noise_backend_symbols,
            "profile_path": self.profile_path,
        }


@dataclass
class EntryEvidenceBundle:
    """单业务入口静态提取与上下文证据包，避免跨层传递十余个散装参数。"""

    entry: "ClientEntry"
    base_user_prompt: str
    evidence_context: "EvidenceContext"
    anomalies: List["AnomalySignal"] = field(default_factory=list)
    network_calls: List["NetworkCall"] = field(default_factory=list)
    backend_slices: List["BackendSlice"] = field(default_factory=list)
    prefused_data_dictionary: List["FieldDictionaryEntity"] = field(default_factory=list)
    dict_context_text: str = ""
    ui_rules: Optional["UIRules"] = None
    unresolved_api_imports: Dict[str, List[str]] = field(default_factory=dict)
    memory_context_text: str = ""
