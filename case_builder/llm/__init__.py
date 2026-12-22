"""LLM schema prompt/error utilities and OpenAI-compatible model provider."""
from .provider import (
    GatewayRequestError,
    IModelProvider,
    RunTelemetry,
    ToolCall,
    TurnResponse,
    UniversalOpenAICompatibleProvider,
    bind_run_telemetry,
    llm_call_stage,
    summarize_llm_timings,
    telemetry_entry_scope,
)
from .schema import (
    PartialListParseResult,
    format_validation_error,
    parse_model_list_resilient,
    render_pydantic_prompt_template,
)

__all__ = [
    "GatewayRequestError",
    "IModelProvider",
    "PartialListParseResult",
    "RunTelemetry",
    "ToolCall",
    "TurnResponse",
    "UniversalOpenAICompatibleProvider",
    "bind_run_telemetry",
    "format_validation_error",
    "llm_call_stage",
    "parse_model_list_resilient",
    "render_pydantic_prompt_template",
    "summarize_llm_timings",
    "telemetry_entry_scope",
]
