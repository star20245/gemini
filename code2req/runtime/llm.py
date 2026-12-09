"""Sync-only OpenAI-compatible LLM gateway with pooled HTTP, RunTelemetry, and schema_guard retries."""
from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import threading
import time
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Tuple, Type, TypeVar, Union

import json_repair
import requests
from pydantic import BaseModel
from requests.adapters import HTTPAdapter

from ..deliver.schema import format_validation_error

SchemaT = TypeVar("SchemaT", bound=BaseModel)
SchemaSpec = Union[Type[BaseModel], Tuple[str, Dict[str, Any]]]

logger = logging.getLogger(__name__)

_SCHEMA_CACHE_LOCK = threading.Lock()
_SCHEMA_CACHE: Dict[Type[BaseModel], Dict[str, Any]] = {}
_TIMING_LOCK = threading.Lock()
_LLM_TIMING_SINK: contextvars.ContextVar[Optional[List[Dict[str, Any]]]] = contextvars.ContextVar(
    "_CODE2REQ_LLM_TIMING_SINK", default=None
)
_LLM_CALL_STAGE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "_CODE2REQ_LLM_CALL_STAGE", default="UNSPECIFIED"
)


class RunTelemetry:
    """Thread-safe single source of truth for all LLM calls within one pipeline run."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: List[Tuple[str, Dict[str, Any]]] = []

    def record(self, item: Dict[str, Any], *, entry_id: Optional[str] = None) -> None:
        eid = entry_id if entry_id is not None else _ACTIVE_ENTRY_ID.get()
        with self._lock:
            self._records.append((eid, dict(item)))

    def all_timings(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(rec) for _, rec in self._records]

    def timings_for_entry(self, entry_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(rec) for eid, rec in self._records if eid == entry_id]


_ACTIVE_RUN_TELEMETRY: contextvars.ContextVar[Optional[RunTelemetry]] = contextvars.ContextVar(
    "_CODE2REQ_ACTIVE_RUN_TELEMETRY", default=None
)
_ACTIVE_ENTRY_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "_CODE2REQ_ACTIVE_ENTRY_ID", default="__global__"
)
_ACTIVE_ENTRY_LABEL: contextvars.ContextVar[str] = contextvars.ContextVar(
    "_CODE2REQ_ACTIVE_ENTRY_LABEL", default=""
)


def current_entry_label() -> str:
    """Return the active human-readable entry label propagated across contextvars/threads."""
    return _ACTIVE_ENTRY_LABEL.get()


@contextmanager
def record_llm_timings(sink: List[Dict[str, Any]]) -> Iterator[List[Dict[str, Any]]]:
    tok = _LLM_TIMING_SINK.set(sink)
    try:
        yield sink
    finally:
        _LLM_TIMING_SINK.reset(tok)


@contextmanager
def llm_call_stage(stage: str) -> Iterator[str]:
    norm = (stage or "UNSPECIFIED").strip().upper() or "UNSPECIFIED"
    tok = _LLM_CALL_STAGE.set(norm)
    try:
        yield norm
    finally:
        _LLM_CALL_STAGE.reset(tok)


@contextmanager
def bind_run_telemetry(telemetry: Optional[RunTelemetry]) -> Iterator[Optional[RunTelemetry]]:
    tok = _ACTIVE_RUN_TELEMETRY.set(telemetry)
    try:
        yield telemetry
    finally:
        _ACTIVE_RUN_TELEMETRY.reset(tok)


@contextmanager
def telemetry_entry_scope(entry_id: str, *, label: str = "") -> Iterator[str]:
    norm = (entry_id or "__global__").strip() or "__global__"
    disp = (label or ("" if norm == "__global__" else norm)).strip()[:28]
    tok_id = _ACTIVE_ENTRY_ID.set(norm)
    tok_lbl = _ACTIVE_ENTRY_LABEL.set(disp)
    try:
        yield norm
    finally:
        _ACTIVE_ENTRY_LABEL.reset(tok_lbl)
        _ACTIVE_ENTRY_ID.reset(tok_id)


def summarize_llm_timings(timings: List[Dict[str, Any]]) -> Dict[str, Dict[str, int]]:
    summary: Dict[str, Dict[str, int]] = {}
    for item in timings or []:
        if not isinstance(item, dict):
            continue
        stage = str(item.get("stage") or "UNSPECIFIED")
        bucket = summary.setdefault(
            stage,
            {
                "calls": 0,
                "elapsed_ms": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "reasoning_tokens": 0,
                "cached_tokens": 0,
            },
        )
        bucket["calls"] += 1
        for key in ("elapsed_ms", "prompt_tokens", "completion_tokens", "reasoning_tokens", "cached_tokens"):
            bucket[key] += int(item.get(key) or 0)
    return summary


def _strip_schema_titles(node: Any) -> Any:
    if isinstance(node, list):
        return [_strip_schema_titles(x) for x in node]
    if not isinstance(node, dict):
        return node
    out: Dict[str, Any] = {}
    for k, v in node.items():
        if k == "title" and isinstance(v, str):
            continue
        if k in ("properties", "$defs", "definitions") and isinstance(v, dict):
            out[k] = {pk: _strip_schema_titles(pv) for pk, pv in v.items()}
        else:
            out[k] = _strip_schema_titles(v)
    return out


def _cached_json_schema(schema_model: Type[BaseModel]) -> Dict[str, Any]:
    with _SCHEMA_CACHE_LOCK:
        cached = _SCHEMA_CACHE.get(schema_model)
        if cached is not None:
            return cached
    built = _strip_schema_titles(schema_model.model_json_schema())
    with _SCHEMA_CACHE_LOCK:
        return _SCHEMA_CACHE.setdefault(schema_model, built)


class _TransientEmptyChoicesError(ValueError):
    """Raised when an OpenAI-compatible gateway returns an empty choices array."""


class GatewayRequestError(RuntimeError):
    """Raised when the gateway rejects a request or exhausts transient retries."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: Dict[str, Any] = field(default_factory=dict)


@dataclass
class TurnResponse:
    content: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    parsed_dict: Optional[Dict[str, Any]] = None
    raw_assistant_msg: Optional[Dict[str, Any]] = None
    protocol: str = "native"
    truncated: bool = False


class IModelProvider(ABC):
    """Minimal sync interface for tool turns and structured JSON outputs."""

    @abstractmethod
    def chat_turn(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 16384,
        reasoning_effort: Optional[str] = None,
        *,
        response_schema: Optional[SchemaSpec] = None,
    ) -> TurnResponse:
        raise NotImplementedError

    def generate_structured_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema_model: Type[SchemaT],
        temperature: float = 0.2,
        max_tokens: int = 16384,
        reasoning_effort: Optional[str] = None,
        *,
        max_attempts: int = 2,
    ) -> SchemaT:
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        for attempt in range(1, max_attempts + 1):
            turn = self.chat_turn(
                messages,
                temperature=temperature,
                max_tokens=max_tokens,
                reasoning_effort=reasoning_effort,
                response_schema=schema_model,
            )
            try:
                if turn.truncated:
                    raise ValueError("输出因长度限制截断，请精简后重新输出完整 JSON")
                if turn.tool_calls or turn.parsed_dict is None:
                    raise ValueError("此步骤需要单个合法 JSON 对象")
                return schema_model.model_validate(turn.parsed_dict)
            except ValueError as exc:
                if attempt == max_attempts:
                    raise
                self._record_retry()
                if turn.content and not turn.tool_calls:
                    messages.append({"role": "assistant", "content": turn.content})
                compact = format_validation_error(
                    exc, raw_data=turn.parsed_dict, root_model=schema_model, max_groups=5, max_chars=600
                )
                messages.append({"role": "user", "content": f"请根据以下校验反馈修正字段后重新输出 JSON：\n{compact}"})
        raise RuntimeError("Unreachable")

    def _record_retry(self) -> None:
        pass

    def get_usage_stats(self) -> Dict[str, int]:
        return {}


_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.I)


class OpenAICompatibleProvider(IModelProvider):
    """Sync OpenAI-compatible provider with pooled sessions, concurrency cap, and resilient retries."""

    RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model_name: str,
        *,
        timeout: int = 360,
        max_retries: int = 3,
        max_concurrency: Optional[int] = None,
    ) -> None:
        self.endpoint = f"{base_url.rstrip('/')}/chat/completions"
        self.api_key = api_key or ""
        self.model_name = model_name
        self.timeout = max(1, int(timeout))
        self.max_retries = max(1, int(max_retries))
        env_conc = os.environ.get("CODE2REQ_LLM_MAX_CONCURRENCY") or os.environ.get("CODEGRAPH_LLM_MAX_CONCURRENCY") or "8"
        self.max_concurrency = max(1, int(max_concurrency if max_concurrency is not None else env_conc))
        self._sem = threading.BoundedSemaphore(self.max_concurrency)
        self._local = threading.local()
        self._usage_lock = threading.Lock()
        self.total_calls = 0
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.total_retries = 0
        self.total_length_truncations = 0
        self.total_json_repairs = 0

    def get_usage_stats(self) -> Dict[str, int]:
        with self._usage_lock:
            return {
                "calls": self.total_calls,
                "prompt_tokens": self.total_prompt_tokens,
                "completion_tokens": self.total_completion_tokens,
                "total_tokens": self.total_prompt_tokens + self.total_completion_tokens,
                "retries": self.total_retries,
                "length_truncations": self.total_length_truncations,
                "json_repairs": self.total_json_repairs,
            }

    def _get_session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
            sess.mount("http://", adapter)
            sess.mount("https://", adapter)
            self._local.session = sess
        return sess

    def _record_retry(self) -> None:
        with self._usage_lock:
            self.total_retries += 1

    def _build_payload(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
        tool_choice: Optional[str],
        temperature: float,
        max_tokens: int,
        reasoning_effort: Optional[str],
        response_schema: Optional[SchemaSpec],
    ) -> Tuple[Dict[str, str], Dict[str, Any]]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        payload: Dict[str, Any] = {
            "model": self.model_name,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if reasoning_effort is not None:
            payload["reasoning_effort"] = reasoning_effort

        if tools:
            payload["tools"] = tools
            if tool_choice:
                payload["tool_choice"] = tool_choice
        elif response_schema is not None:
            if isinstance(response_schema, tuple):
                schema_name, schema_dict = response_schema
            else:
                schema_name, schema_dict = response_schema.__name__, _cached_json_schema(response_schema)
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "schema": schema_dict,
                },
            }
        return headers, payload

    def _record_response(self, data: Dict[str, Any], max_tokens: int) -> Tuple[Dict[str, Any], bool, Dict[str, int]]:
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise _TransientEmptyChoicesError(f"模型网关返回空 choices 响应: {str(data)[:240]}")
        choice = choices[0] or {}
        truncated = choice.get("finish_reason") == "length"
        usage = data.get("usage")
        p_tok = c_tok = r_tok = cached_tok = 0
        if isinstance(usage, dict):
            p_tok = int(usage.get("prompt_tokens") or 0)
            c_tok = int(usage.get("completion_tokens") or 0)
            c_det = usage.get("completion_tokens_details")
            if isinstance(c_det, dict):
                r_tok = int(c_det.get("reasoning_tokens") or 0)
            if not r_tok:
                r_tok = int(usage.get("reasoning_tokens") or 0)
            p_det = usage.get("prompt_tokens_details")
            if isinstance(p_det, dict):
                cached_tok = int(p_det.get("cached_tokens") or 0)

        with self._usage_lock:
            self.total_calls += 1
            self.total_prompt_tokens += p_tok
            self.total_completion_tokens += c_tok
            if truncated:
                self.total_length_truncations += 1
        if truncated:
            tag = f"[{lbl}] " if (lbl := _ACTIVE_ENTRY_LABEL.get()) else ""
            logger.warning("[LLM] %s模型响应因达到 max_tokens=%s 被截断。", tag, max_tokens)

        return choice.get("message") or {}, truncated, {
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            "reasoning_tokens": r_tok,
            "cached_tokens": cached_tok,
        }

    def _post_once(self, headers: Dict[str, str], payload: Dict[str, Any], max_tokens: int) -> Tuple[Dict[str, Any], bool, Dict[str, int]]:
        with self._sem:
            resp = self._get_session().post(self.endpoint, headers=headers, json=payload, timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
        return self._record_response(data, max_tokens)

    def _request_with_retries(self, headers: Dict[str, str], payload: Dict[str, Any], max_tokens: int) -> Tuple[Dict[str, Any], bool, Dict[str, int]]:
        effective_retries = self.max_retries
        attempt = 0
        while attempt < effective_retries:
            attempt += 1
            http_status = 0
            try:
                return self._post_once(headers, payload, max_tokens)
            except requests.exceptions.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else 0
                http_status = status
                if status in (429, 502, 503, 504) and self.max_retries >= 3:
                    effective_retries = max(effective_retries, self.max_retries + 1)
                body = (exc.response.text or "").strip()[:300] if exc.response is not None else ""
                if status not in self.RETRYABLE_HTTP_STATUS or attempt >= effective_retries:
                    detail = f" - {body}" if body else ""
                    raise GatewayRequestError(f"调用大模型网关失败 (HTTP {status}): {exc}{detail}") from exc
                reason = f"HTTP {status}"
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError, _TransientEmptyChoicesError) as exc:
                if attempt >= effective_retries:
                    raise GatewayRequestError(f"调用大模型网关失败: {exc}") from exc
                reason = type(exc).__name__

            backoff = min(2 ** attempt, 16) if http_status in (429, 502, 503, 504) else min(2 ** (attempt - 1), 8)
            tag = f"[{lbl}] " if (lbl := _ACTIVE_ENTRY_LABEL.get()) else ""
            logger.warning("[LLM] %s%s，%ss 后重试 (%s/%s)", tag, reason, backoff, attempt + 1, effective_retries)
            self._record_retry()
            time.sleep(backoff)
        raise GatewayRequestError("调用大模型网关失败")

    @staticmethod
    def _emit_llm_timing(
        elapsed_ms: int,
        usage: Dict[str, int],
        *,
        has_tools: bool,
        has_schema: bool,
        truncated: bool,
        at_token_limit: bool = False,
        reasoning_effort: Optional[str] = None,
    ) -> None:
        stage = _LLM_CALL_STAGE.get()
        p_tok = int(usage.get("prompt_tokens") or 0)
        c_tok = int(usage.get("completion_tokens") or 0)
        r_tok = int(usage.get("reasoning_tokens") or 0)
        cached_tok = int(usage.get("cached_tokens") or 0)

        tag = f"[{lbl}] " if (lbl := _ACTIVE_ENTRY_LABEL.get()) else ""
        stage_disp = f"{stage}({reasoning_effort})" if reasoning_effort else stage
        cache_txt = f" cache={cached_tok * 100 // p_tok}%" if (p_tok > 0 and cached_tok > 0) else ""
        think_txt = f" think={r_tok}" if r_tok > 0 else ""
        trunc_txt = " [TRUNCATED]" if truncated else ""
        logger.info(
            "[LLM] %s%s | %.1fs | in=%s%s out=%s%s%s",
            tag, stage_disp, elapsed_ms / 1000.0, p_tok, cache_txt, c_tok, think_txt, trunc_txt,
        )

        sink = _LLM_TIMING_SINK.get()
        telemetry = _ACTIVE_RUN_TELEMETRY.get()
        if sink is not None or telemetry is not None:
            record = {
                "stage": stage,
                "elapsed_ms": elapsed_ms,
                "prompt_tokens": p_tok,
                "completion_tokens": c_tok,
                "reasoning_tokens": r_tok,
                "cached_tokens": cached_tok,
                "has_tools": has_tools,
                "has_schema": has_schema,
                "truncated": truncated,
                "at_token_limit": bool(at_token_limit),
            }
            if sink is not None:
                with _TIMING_LOCK:
                    sink.append(record)
            if telemetry is not None:
                telemetry.record(record)

    def _parse_dict_with_meta(self, raw_text: str) -> Tuple[Optional[Dict[str, Any]], bool]:
        txt = (raw_text or "").strip()
        if not txt:
            return None, False

        candidates = [txt]
        for m in _CODE_FENCE_RE.finditer(txt):
            body = m.group(1).strip()
            if body:
                candidates.append(body)
        if "{" in txt and "}" in txt:
            candidates.append(txt[txt.find("{"): txt.rfind("}") + 1])

        for cand in candidates:
            try:
                obj = json.loads(cand)
                if isinstance(obj, dict):
                    return obj, False
            except ValueError:
                continue

        for cand in candidates:
            try:
                repaired = json_repair.loads(cand)
                if isinstance(repaired, dict) and repaired:
                    with self._usage_lock:
                        self.total_json_repairs += 1
                    return repaired, True
            except Exception:
                continue
        return None, False

    def _message_to_turn(
        self,
        msg: Dict[str, Any],
        truncated: bool,
        *,
        completion_tokens: int = 0,
        max_tokens: int = 0,
    ) -> TurnResponse:
        content = msg.get("content") or ""
        raw_tcs = msg.get("tool_calls") or []
        if raw_tcs:
            parsed_calls: List[ToolCall] = []
            for idx, tc in enumerate(raw_tcs, 1):
                fn = tc.get("function") or {}
                name = str(fn.get("name") or "").strip()
                raw_args = fn.get("arguments")
                args: Dict[str, Any] = {}
                if isinstance(raw_args, dict):
                    args = raw_args
                elif isinstance(raw_args, str) and raw_args.strip():
                    try:
                        loaded = json.loads(raw_args)
                        if isinstance(loaded, dict):
                            args = loaded
                    except ValueError:
                        rep = json_repair.loads(raw_args)
                        if isinstance(rep, dict):
                            args = rep
                if name:
                    parsed_calls.append(ToolCall(id=str(tc.get("id") or f"call_{idx}"), name=name, arguments=args))
            return TurnResponse(content=content, tool_calls=parsed_calls, raw_assistant_msg=msg, truncated=truncated)

        raw_msg = {"role": "assistant", "content": content}
        if truncated:
            return TurnResponse(content=content, parsed_dict=None, raw_assistant_msg=raw_msg, truncated=True)

        parsed, repaired = self._parse_dict_with_meta(content)
        if max_tokens > 0 and completion_tokens >= max_tokens and (repaired or parsed is None or not content.strip()):
            with self._usage_lock:
                self.total_length_truncations += 1
            tag = f"[{lbl}] " if (lbl := _ACTIVE_ENTRY_LABEL.get()) else ""
            logger.warning("[LLM] %s输出触及 max_tokens=%s 且 JSON 残缺，强制判定为截断。", tag, max_tokens)
            return TurnResponse(content=content, parsed_dict=None, raw_assistant_msg=raw_msg, truncated=True)

        return TurnResponse(content=content, parsed_dict=parsed, raw_assistant_msg=raw_msg, truncated=False)

    def chat_turn(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 16384,
        reasoning_effort: Optional[str] = None,
        *,
        response_schema: Optional[SchemaSpec] = None,
    ) -> TurnResponse:
        headers, payload = self._build_payload(
            messages, tools, tool_choice, temperature, max_tokens, reasoning_effort, response_schema
        )
        t0 = time.monotonic()
        msg, truncated, usage = self._request_with_retries(headers, payload, max_tokens)
        c_tok = int(usage.get("completion_tokens") or 0)
        turn = self._message_to_turn(msg, truncated, completion_tokens=c_tok, max_tokens=max_tokens)
        self._emit_llm_timing(
            int((time.monotonic() - t0) * 1000),
            usage,
            has_tools="tools" in payload,
            has_schema="response_format" in payload,
            truncated=turn.truncated,
            at_token_limit=bool(max_tokens > 0 and c_tok >= max_tokens),
            reasoning_effort=reasoning_effort,
        )
        return turn
