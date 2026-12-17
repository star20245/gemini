from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Generic, List, Optional, Type, TypeVar

from pydantic import BaseModel

from case_builder.llm.provider import IModelProvider, llm_call_stage
from case_builder.llm.schema import format_validation_error, render_pydantic_prompt_template

TModel = TypeVar("TModel", bound=BaseModel)


def compact_assistant_msg(content: str, limit: int = 2400) -> Dict[str, Any]:
    """Fold oversized assistant responses before appending to retry conversation history."""
    txt = (content or "").strip()
    if len(txt) > limit:
        txt = txt[:limit] + "\n... [内容过长已折叠]"
    return {"role": "assistant", "content": txt or "[空响应]"}


@dataclass
class StructuredCallResult(Generic[TModel]):
    """Outcome of a single bounded tool-less structured JSON LLM call."""

    model: Optional[TModel]
    last_raw_dict: Optional[Dict[str, Any]]
    format_retries: int = 0
    semantic_retries: int = 0
    llm_turns: int = 0
    warnings: List[str] = field(default_factory=list)
    last_preview: str = ""


def run_toolless_structured_call(
    *,
    stage_name: str,
    sys_prompt: str,
    user_prompt: str,
    model_cls: Type[TModel],
    provider: IModelProvider,
    template_json: Optional[str] = None,
    field_examples: Optional[Dict[str, Any]] = None,
    max_format_retries: int = 2,
    max_semantic_retries: int = 0,
    shared_retry_budget: bool = False,
    max_tokens: int = 16384,
    default_reasoning_effort: Optional[str] = None,
    truncation_hint: Optional[str] = None,
    post_validate: Optional[Callable[[TModel], TModel]] = None,
    best_candidate_key: Optional[Callable[[TModel], Any]] = None,
    semantic_checker: Optional[Callable[[TModel], List[str]]] = None,
    semantic_feedback_builder: Optional[Callable[[TModel, List[str]], str]] = None,
    error_max_groups: int = 6,
    error_max_chars: int = 800,
) -> StructuredCallResult[TModel]:
    """Single source of truth for tool-less structured JSON calls across S1a, S1b, and S4.

    Enforces:
    - Gateway `response_schema` fallback when a provider rejects json_schema mode.
    - Truncation recovery (`reasoning_effort="none"` on retry).
    - Strict Pydantic `model_validate` self-correction with exact field errors.
    - Optional deterministic semantic/coverage/provenance self-correction loop.
    """
    template = template_json or render_pydantic_prompt_template(
        model_cls, field_examples=field_examples, indent=2
    )
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_prompt},
    ]

    eff_fmt_budget = max(0, int(max_format_retries))
    eff_sem_budget = max(0, int(max_semantic_retries))
    total_retry_budget = eff_fmt_budget if shared_retry_budget else (eff_fmt_budget + eff_sem_budget)
    # +1 initial attempt, +1 headroom for one-time schema_mode_fallback without burning retry budget
    max_attempts = total_retry_budget + 2

    warnings: List[str] = []
    use_schema = True
    disable_reasoning_next = False
    format_retries = 0
    semantic_retries = 0
    llm_turns = 0
    last_raw_dict: Optional[Dict[str, Any]] = None
    last_preview = ""
    best_model: Optional[TModel] = None
    best_score: Any = None

    def _can_retry_format() -> bool:
        if shared_retry_budget:
            return (format_retries + semantic_retries) < eff_fmt_budget
        return format_retries < eff_fmt_budget

    def _can_retry_semantic() -> bool:
        if shared_retry_budget:
            return (format_retries + semantic_retries) < eff_fmt_budget
        return semantic_retries < eff_sem_budget

    with llm_call_stage(stage_name):
        for attempt in range(1, max_attempts + 1):
            effort = "none" if disable_reasoning_next else default_reasoning_effort
            disable_reasoning_next = False
            try:
                turn = provider.chat_turn(
                    messages,
                    tools=None,
                    tool_choice=None,
                    temperature=0.0,
                    max_tokens=max_tokens,
                    reasoning_effort=effort,
                    response_schema=model_cls if use_schema else None,
                )
            except Exception as exc:
                if use_schema:
                    use_schema = False
                    warnings.append(
                        f"{stage_name} schema_mode_fallback: {str(exc).splitlines()[0][:160]}"
                    )
                    continue
                raise

            llm_turns += 1
            last_preview = (turn.content or "").strip()[:240]

            if turn.truncated:
                disable_reasoning_next = True
                warnings.append(
                    f"{stage_name} attempt {attempt}: truncated (content_chars={len(turn.content or '')})"
                )
                if not _can_retry_format():
                    break
                format_retries += 1
                messages.append(compact_assistant_msg(turn.content, limit=1200))
                messages.append(
                    {
                        "role": "user",
                        "content": truncation_hint
                        or (
                            f"上一轮输出因触及长度上限被截断，请精简字段措辞并直接输出完整合法的 {model_cls.__name__} JSON。"
                        ),
                    }
                )
                continue

            if not isinstance(turn.parsed_dict, dict):
                warnings.append(
                    f"{stage_name} attempt {attempt}: invalid_json (content_chars={len(turn.content or '')})"
                )
                if not _can_retry_format():
                    break
                format_retries += 1
                messages.append(compact_assistant_msg(turn.content))
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"输出不是合法 JSON 对象，请直接输出以 `{{` 开头、以 `}}` 结尾的 {model_cls.__name__} JSON：\n"
                            f"```json\n{template}\n```"
                        ),
                    }
                )
                continue

            last_raw_dict = turn.parsed_dict
            try:
                parsed = model_cls.model_validate(turn.parsed_dict)
                if post_validate is not None:
                    parsed = post_validate(parsed)
            except Exception as exc:
                err_msg = format_validation_error(
                    exc,
                    raw_data=turn.parsed_dict,
                    root_model=model_cls,
                    max_groups=error_max_groups,
                    max_chars=error_max_chars,
                )
                warnings.append(f"{stage_name} attempt {attempt} validation_error: {err_msg}")
                if not _can_retry_format():
                    break
                format_retries += 1
                messages.append(compact_assistant_msg(turn.content))
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"### [JSON Schema 校验失败 - 请仅修正以下字段并输出完整合法的 {model_cls.__name__} JSON]\n"
                            f"{err_msg}\n\n"
                            f"请严格对照标准字段名与枚举取值：\n```json\n{template}\n```"
                        ),
                    }
                )
                continue

            if best_candidate_key is not None:
                score = best_candidate_key(parsed)
                if best_model is None or score >= best_score:
                    best_model = parsed
                    best_score = score
            else:
                best_model = parsed

            if semantic_checker is None:
                return StructuredCallResult(
                    model=best_model,
                    last_raw_dict=last_raw_dict,
                    format_retries=format_retries,
                    semantic_retries=semantic_retries,
                    llm_turns=llm_turns,
                    warnings=warnings,
                    last_preview=last_preview,
                )

            sem_errors = semantic_checker(parsed)
            if not sem_errors:
                return StructuredCallResult(
                    model=parsed,
                    last_raw_dict=last_raw_dict,
                    format_retries=format_retries,
                    semantic_retries=semantic_retries,
                    llm_turns=llm_turns,
                    warnings=warnings,
                    last_preview=last_preview,
                )

            warnings.append(
                f"{stage_name} attempt {attempt} semantic_error: {'; '.join(sem_errors[:6])}"
            )
            if not _can_retry_semantic():
                break
            semantic_retries += 1

            assistant_text = turn.content or json.dumps(turn.parsed_dict, ensure_ascii=False)
            messages.append(compact_assistant_msg(assistant_text))
            feedback = (
                semantic_feedback_builder(parsed, sem_errors)
                if semantic_feedback_builder is not None
                else (
                    "### [一致性校验未通过 - 请修正以下问题并输出完整 JSON]\n"
                    + "\n".join(f"- {e}" for e in sem_errors)
                )
            )
            messages.append({"role": "user", "content": feedback})

    return StructuredCallResult(
        model=best_model,
        last_raw_dict=last_raw_dict,
        format_retries=format_retries,
        semantic_retries=semantic_retries,
        llm_turns=llm_turns,
        warnings=warnings,
        last_preview=last_preview,
    )
