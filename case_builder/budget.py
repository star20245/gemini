"""Unified Token estimation (Plan 0-read / Execute in-memory) and ModelBudgetProfile SSOT."""
from __future__ import annotations

import json
import math
import os
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from pydantic import Field, model_validator

from .utils import LLMBaseModel, allocate_fair_budget, clamp_budget

PLAN_FRONTEND_TOKENS_PER_BYTE: float = 0.30
PLAN_BACKEND_TOKENS_PER_LINE: int = 12
DEFAULT_MAX_NODE_LINES: int = 100
DEFAULT_MISSING_NODE_LINES: int = 25
EXEC_NON_ASCII_TOKEN_WEIGHT: float = 0.70
EXEC_ASCII_TOKEN_WEIGHT: float = 0.28
THINKING_OUTPUT_MULTIPLIER: float = 1.80

BUDGET_PRESETS: Dict[str, Dict[str, Any]] = {
    "compact-16k": {
        "profile_name": "compact-16k",
        "fixed_scaffold_tokens": 2_800,
        "max_frontend_tokens": 4_000,
        "split_backend_tokens": 3_500,
        "max_backend_tokens": 5_000,
        "max_single_snippet_tokens": 800,
        "tool_pool_tokens": 3_000,
        "soft_tool_output_tokens": 500,
        "repair_feedback_tokens": 1_500,
        "max_output_tokens": 8_192,
        "output_split_ratio": 0.60,
        "verifier_batch_tokens": 3_000,
        "verifier_batch_max_rules": 6,
        "stage2_prefix_cache_tokens": 16_000,
        "max_task_total_tokens": 45_000,
        "max_routes_per_task": 4,
        "max_task_llm_calls": 5,
        "explore_turns": 2,
        "repair_turns": 1,
        "format_retries": 1,
        "testcase_repair_turns": 1,
    },
    "standard-32k": {
        "profile_name": "standard-32k",
        "fixed_scaffold_tokens": 3_500,
        "max_frontend_tokens": 7_500,
        "split_backend_tokens": 6_500,
        "max_backend_tokens": 9_000,
        "max_single_snippet_tokens": 1_200,
        "tool_pool_tokens": 6_000,
        "soft_tool_output_tokens": 800,
        "repair_feedback_tokens": 2_500,
        "max_output_tokens": 16_384,
        "output_split_ratio": 0.60,
        "verifier_batch_tokens": 4_500,
        "verifier_batch_max_rules": 10,
        "stage2_prefix_cache_tokens": 35_000,
        "max_task_total_tokens": 80_000,
        "max_routes_per_task": 6,
        "max_task_llm_calls": 5,
        "explore_turns": 2,
        "repair_turns": 1,
        "format_retries": 1,
        "testcase_repair_turns": 1,
    },
    "extended-64k": {
        "profile_name": "extended-64k",
        "fixed_scaffold_tokens": 4_500,
        "max_frontend_tokens": 14_000,
        "split_backend_tokens": 12_000,
        "max_backend_tokens": 16_000,
        "max_single_snippet_tokens": 2_000,
        "tool_pool_tokens": 10_000,
        "soft_tool_output_tokens": 1_200,
        "repair_feedback_tokens": 4_000,
        "max_output_tokens": 16_384,
        "output_split_ratio": 0.65,
        "verifier_batch_tokens": 6_000,
        "verifier_batch_max_rules": 12,
        "stage2_prefix_cache_tokens": 60_000,
        "max_task_total_tokens": 120_000,
        "max_routes_per_task": 10,
        "max_task_llm_calls": 5,
        "explore_turns": 2,
        "repair_turns": 1,
        "format_retries": 1,
        "testcase_repair_turns": 1,
    },
}


def est_tokens(text: Optional[str]) -> int:
    """Zero-dependency Execute-stage token estimator handling mixed CJK/ASCII code accurately."""
    if not text:
        return 0
    if text.isascii():
        return math.ceil(round(EXEC_ASCII_TOKEN_WEIGHT * len(text), 9))
    ascii_cnt = len(text.encode("ascii", "ignore"))
    non_ascii_cnt = len(text) - ascii_cnt
    return math.ceil(round(EXEC_NON_ASCII_TOKEN_WEIGHT * non_ascii_cnt + EXEC_ASCII_TOKEN_WEIGHT * ascii_cnt, 9))


def est_messages_tokens(messages: Sequence[Mapping[str, Any]]) -> int:
    """Estimate total prompt tokens across an OpenAI-style chat message list."""
    total = 0
    for msg in messages or ():
        total += 4  # per-message role/framing overhead
        content = msg.get("content")
        if isinstance(content, str) and content:
            total += est_tokens(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, Mapping) and isinstance(part.get("text"), str):
                    total += est_tokens(part["text"])
        tool_calls = msg.get("tool_calls")
        if tool_calls:
            try:
                total += est_tokens(json.dumps(tool_calls, ensure_ascii=False))
            except (TypeError, ValueError):
                total += est_tokens(str(tool_calls))
    return total


def est_frontend_bytes_tokens(
    utf8_bytes: int,
    *,
    line_span: Optional[Tuple[int, int]] = None,
    total_lines: Optional[int] = None,
) -> int:
    """Zero-read Plan-stage frontend token estimate from UTF-8 byte size (optionally scaled by line span)."""
    size = max(0, int(utf8_bytes or 0))
    if size <= 0:
        return 0
    eff_bytes: float = float(size)
    if line_span is not None and total_lines is not None and int(total_lines) > 0:
        s_ln, e_ln = int(line_span[0]), int(line_span[1])
        if s_ln > 0 and e_ln >= s_ln:
            ratio = min(1.0, (e_ln - s_ln + 1) / float(int(total_lines)))
            eff_bytes = size * ratio
    return math.ceil(round(PLAN_FRONTEND_TOKENS_PER_BYTE * eff_bytes, 9))


def est_frontend_file_tokens(
    file_path: str,
    *,
    line_span: Optional[Tuple[int, int]] = None,
    total_lines: Optional[int] = None,
) -> int:
    """Zero-content-read Plan-stage frontend token estimate via `os.stat(file_path).st_size`."""
    if not file_path:
        return 0
    try:
        st_size = os.stat(file_path).st_size
    except OSError:
        return 0
    return est_frontend_bytes_tokens(st_size, line_span=line_span, total_lines=total_lines)


def est_backend_line_tokens(
    merged_lines: int,
    *,
    tokens_per_line: int = PLAN_BACKEND_TOKENS_PER_LINE,
) -> int:
    """Zero-read Plan-stage backend token estimate from deduplicated executable line count."""
    lines = max(0, int(merged_lines or 0))
    return lines * max(1, int(tokens_per_line))


def est_output_tokens(
    *,
    active_actions: int = 0,
    write_targets: int = 0,
    read_targets: int = 0,
    thinking_mode: bool = False,
) -> int:
    """Estimate Stage-1 FactDraft completion tokens to guard against long-output truncation during planning."""
    base = (
        350
        + 45 * max(0, int(active_actions or 0))
        + 450 * max(0, int(write_targets or 0))
        + 250 * max(0, int(read_targets or 0))
    )
    return math.ceil(round(base * THINKING_OUTPUT_MULTIPLIER, 9)) if thinking_mode else base


def allocate_token_budget(needs: Dict[str, int], total_token_cap: int) -> Dict[str, int]:
    """Max-min fair integer token allocation guaranteeing `sum(alloc) <= total_token_cap`."""
    return allocate_fair_budget(needs, total_token_cap)


def truncate_to_token_budget(
    text: str,
    max_tokens: int,
    *,
    truncation_hint: str = "",
) -> Tuple[str, bool]:
    """Truncate text cleanly on line boundaries to fit within `max_tokens`."""
    cap = max(0, int(max_tokens))
    if not text or cap <= 0:
        return "", bool(text)
    if est_tokens(text) <= cap:
        return text, False

    hint_tokens = est_tokens(truncation_hint) + 1 if truncation_hint else 0
    body_cap = max(1, cap - hint_tokens)
    kept_lines = []
    used = 0
    for line in text.splitlines():
        ln_tok = est_tokens(line) + 1
        if used + ln_tok > body_cap:
            if not kept_lines:
                # Single oversized line: proportionally slice by character ratio
                est_all = max(1, est_tokens(line))
                keep_chars = max(1, int(len(line) * (body_cap / est_all)))
                kept_lines.append(line[:keep_chars])
            break
        kept_lines.append(line)
        used += ln_tok
    result = "\n".join(kept_lines)
    if truncation_hint:
        result = f"{result}\n{truncation_hint}" if result else truncation_hint
    return result, True


class ModelBudgetProfile(LLMBaseModel):
    """Single source of truth for Task-First token budgets, 4 orthogonal turn limits, and circuit breaker."""

    profile_name: str = Field(default="standard-32k")
    fixed_scaffold_tokens: int = Field(default=3_500, ge=500)
    max_frontend_tokens: int = Field(default=7_500, ge=1_000)
    split_backend_tokens: int = Field(default=6_500, ge=1_000)
    max_backend_tokens: int = Field(default=9_000, ge=1_000)
    max_single_snippet_tokens: int = Field(default=1_200, ge=200)
    tool_pool_tokens: int = Field(default=6_000, ge=500)
    soft_tool_output_tokens: int = Field(default=800, ge=100)
    repair_feedback_tokens: int = Field(default=2_500, ge=500)
    max_output_tokens: int = Field(default=16_384, ge=1_024)
    output_split_ratio: float = Field(default=0.60, gt=0.1, le=1.0)
    verifier_batch_tokens: int = Field(default=4_500, ge=1_000)
    verifier_batch_max_rules: int = Field(default=10, ge=1)
    stage2_prefix_cache_tokens: int = Field(default=35_000, ge=4_000)
    max_task_total_tokens: int = Field(default=80_000, ge=8_000)
    max_routes_per_task: int = Field(default=6, ge=1)
    max_task_llm_calls: int = Field(default=5, ge=1)

    # Four orthogonal turn controls for exploration, repair, formatting, and testcase retry
    explore_turns: int = Field(default=2, ge=0)
    repair_turns: int = Field(default=1, ge=0)
    format_retries: int = Field(default=1, ge=0)
    testcase_repair_turns: int = Field(default=1, ge=0)

    # Optional orthogonal model physical ceilings (OpenCode-style context/output limits)
    model_context_limit: Optional[int] = Field(default=None, ge=8_192)
    model_output_limit: Optional[int] = Field(default=None, ge=1_024)

    @model_validator(mode="after")
    def _enforce_envelope_invariants(self) -> "ModelBudgetProfile":
        if self.max_backend_tokens < self.split_backend_tokens:
            self.max_backend_tokens = self.split_backend_tokens
        if self.soft_tool_output_tokens > self.tool_pool_tokens:
            self.soft_tool_output_tokens = self.tool_pool_tokens
        if self.model_output_limit is not None:
            if self.model_output_limit < self.max_output_tokens:
                self.max_output_tokens = self.model_output_limit
            elif self.model_output_limit > self.max_output_tokens:
                self.max_task_total_tokens = max(
                    self.max_task_total_tokens,
                    self.peak_input_tokens + self.api_max_tokens * 2,
                )
        if self.model_context_limit is not None:
            usable_in = max(4_000, self.model_context_limit - self.api_max_tokens)
            self.stage2_prefix_cache_tokens = min(self.stage2_prefix_cache_tokens, usable_in)
        return self

    @classmethod
    def from_preset(cls, preset_name: str = "standard-32k", **overrides: Any) -> "ModelBudgetProfile":
        key = (preset_name or "standard-32k").strip().lower()
        if key not in BUDGET_PRESETS:
            supported = ", ".join(sorted(BUDGET_PRESETS.keys()))
            raise ValueError(f"不支持的预算档位 preset={preset_name!r} (支持: {supported})")
        merged = dict(BUDGET_PRESETS[key])
        for k, v in overrides.items():
            if v is not None:
                merged[k] = v
        return cls.model_validate(merged)

    def with_model_limits(
        self,
        *,
        context_limit: Optional[int] = None,
        output_limit: Optional[int] = None,
    ) -> "ModelBudgetProfile":
        """Overlay orthogonal model physical limits without overwriting task sweet-spot slots."""
        if context_limit is None and output_limit is None:
            return self
        data = self.model_dump()
        if context_limit is not None:
            data["model_context_limit"] = int(context_limit)
        if output_limit is not None:
            data["model_output_limit"] = int(output_limit)
        return type(self).model_validate(data)

    @property
    def api_max_tokens(self) -> int:
        """Exact `max_tokens` forwarded to provider `chat_turn` calls."""
        return int(self.model_output_limit) if self.model_output_limit is not None else int(self.max_output_tokens)

    @property
    def output_split_threshold_tokens(self) -> int:
        return math.floor(self.max_output_tokens * self.output_split_ratio)

    @property
    def peak_input_tokens(self) -> int:
        return (
            self.fixed_scaffold_tokens
            + self.max_frontend_tokens
            + self.max_backend_tokens
            + self.tool_pool_tokens
            + self.repair_feedback_tokens
        )

    def fits_single_task(
        self,
        *,
        routes: int,
        frontend_tokens: int,
        backend_tokens: int,
        output_tokens: int,
    ) -> bool:
        """Return True when a candidate feature/scope satisfies all 4 physical single-task bounds."""
        return (
            int(routes) <= self.max_routes_per_task
            and int(frontend_tokens) <= self.max_frontend_tokens
            and int(backend_tokens) <= self.split_backend_tokens
            and int(output_tokens) <= self.output_split_threshold_tokens
        )

    def clamp_explore_turns(self, desired: int) -> int:
        return clamp_budget(desired, hard_cap=self.explore_turns, floor=0)


__all__ = [
    "BUDGET_PRESETS",
    "DEFAULT_MAX_NODE_LINES",
    "DEFAULT_MISSING_NODE_LINES",
    "EXEC_ASCII_TOKEN_WEIGHT",
    "EXEC_NON_ASCII_TOKEN_WEIGHT",
    "ModelBudgetProfile",
    "PLAN_BACKEND_TOKENS_PER_LINE",
    "PLAN_FRONTEND_TOKENS_PER_BYTE",
    "THINKING_OUTPUT_MULTIPLIER",
    "allocate_token_budget",
    "est_backend_line_tokens",
    "est_frontend_bytes_tokens",
    "est_frontend_file_tokens",
    "est_messages_tokens",
    "est_output_tokens",
    "est_tokens",
    "truncate_to_token_budget",
]
