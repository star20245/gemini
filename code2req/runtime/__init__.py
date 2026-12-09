"""Runtime layer: LLM gateway with RunTelemetry, read-only investigation tools, and linear engine."""
from __future__ import annotations

from .engine import Engine, EngineConfig, EntryBundle, EntryOutcome, GateResult, LoopConfig, LoopResult, LoopState
from .llm import (
    GatewayRequestError,
    IModelProvider,
    OpenAICompatibleProvider,
    RunTelemetry,
    ToolCall,
    TurnResponse,
    bind_run_telemetry,
    current_entry_label,
    llm_call_stage,
    record_llm_timings,
    summarize_llm_timings,
    telemetry_entry_scope,
)
from .tools import AdmittedSpan, EvidenceLedger, ReadOnlyToolkit, ToolRegistry, ToolResult, ToolSpec

__all__ = [
    "AdmittedSpan",
    "Engine",
    "EngineConfig",
    "EntryBundle",
    "EntryOutcome",
    "EvidenceLedger",
    "GateResult",
    "GatewayRequestError",
    "IModelProvider",
    "LoopConfig",
    "LoopResult",
    "LoopState",
    "OpenAICompatibleProvider",
    "ReadOnlyToolkit",
    "RunTelemetry",
    "ToolCall",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "TurnResponse",
    "bind_run_telemetry",
    "current_entry_label",
    "llm_call_stage",
    "record_llm_timings",
    "summarize_llm_timings",
    "telemetry_entry_scope",
]
