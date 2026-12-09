"""Unified OpenAI-compatible model provider with pooled sync HTTP."""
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
from typing import Any, Dict, Iterator, List, Optional, Tuple, TypeVar, Union

import json_repair
import requests
from pydantic import BaseModel
from requests.adapters import HTTPAdapter

from .schema_guard import format_validation_error

Schema = TypeVar("Schema", bound=BaseModel)
logger = logging.getLogger(__name__)
_SCHEMA_CACHE: Dict[type[BaseModel], Dict[str, Any]] = {}
_TIMING_LOCK = threading.Lock()
_LLM_TIMING_SINK: contextvars.ContextVar[Optional[List[Dict[str, Any]]]] = contextvars.ContextVar("_LLM_TIMING_SINK", default=None)
_LLM_CALL_STAGE: contextvars.ContextVar[str] = contextvars.ContextVar("_LLM_CALL_STAGE", default="UNSPECIFIED")


@contextmanager
def record_llm_timings(sink: List[Dict[str, Any]]) -> Iterator[List[Dict[str, Any]]]:
    """Capture per-call LLM timing & token records within the active context."""
    tok = _LLM_TIMING_SINK.set(sink)
    try:
        yield sink
    finally:
        _LLM_TIMING_SINK.reset(tok)


@contextmanager
def llm_call_stage(stage: str) -> Iterator[str]:
    """Tag downstream LLM calls with a logical pipeline stage name."""
    norm = (stage or "UNSPECIFIED").strip().upper() or "UNSPECIFIED"
    tok = _LLM_CALL_STAGE.set(norm)
    try:
        yield norm
    finally:
        _LLM_CALL_STAGE.reset(tok)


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
    "_ACTIVE_RUN_TELEMETRY", default=None
)
_ACTIVE_ENTRY_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "_ACTIVE_ENTRY_ID", default="__global__"
)


@contextmanager
def bind_run_telemetry(telemetry: Optional[RunTelemetry]) -> Iterator[Optional[RunTelemetry]]:
    """Bind a run-scoped RunTelemetry collector to the active context."""
    tok = _ACTIVE_RUN_TELEMETRY.set(telemetry)
    try:
        yield telemetry
    finally:
        _ACTIVE_RUN_TELEMETRY.reset(tok)


@contextmanager
def telemetry_entry_scope(entry_id: str) -> Iterator[str]:
    """Tag downstream RunTelemetry records with the active entry_id."""
    norm = (entry_id or "__global__").strip() or "__global__"
    tok = _ACTIVE_ENTRY_ID.set(norm)
    try:
        yield norm
    finally:
        _ACTIVE_ENTRY_ID.reset(tok)


def summarize_llm_timings(timings: List[Dict[str, Any]]) -> Dict[str, Dict[str, int]]:
    """Aggregate per-call LLM timing & token records grouped by stage."""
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
        for k in ("elapsed_ms", "prompt_tokens", "completion_tokens", "reasoning_tokens", "cached_tokens"):
            bucket[k] += int(item.get(k) or 0)
    return summary


def _strip_schema_titles(node: Any, *, in_properties_map: bool = False) -> Any:
    """Drop redundant JSON Schema 'title' annotations without touching actual model property names."""
    if isinstance(node, list):
        return [_strip_schema_titles(x, in_properties_map=False) for x in node]
    if not isinstance(node, dict):
        return node
    out: Dict[str, Any] = {}
    for k, v in node.items():
        if k == "title" and not in_properties_map and isinstance(v, str):
            continue
        if k == "properties" and isinstance(v, dict):
            out[k] = {pk: _strip_schema_titles(pv, in_properties_map=False) for pk, pv in v.items()}
        elif k in ("$defs", "definitions") and isinstance(v, dict):
            out[k] = {dk: _strip_schema_titles(dv, in_properties_map=False) for dk, dv in v.items()}
        else:
            out[k] = _strip_schema_titles(v, in_properties_map=False)
    return out


def _cached_json_schema(schema_model: type[BaseModel]) -> Dict[str, Any]:
    cached = _SCHEMA_CACHE.get(schema_model)
    if cached is None:
        cached = _strip_schema_titles(schema_model.model_json_schema())
        _SCHEMA_CACHE[schema_model] = cached
    return cached


class _TransientEmptyChoicesError(ValueError):
    """Raised when an OpenAI-compatible gateway returns an empty choices list."""


class GatewayRequestError(RuntimeError):
    """The gateway rejected the request or exhausted its transient-error retry budget."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: Union[Dict[str, Any], str] = field(default_factory=dict)


@dataclass
class TurnResponse:
    content: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    parsed_dict: Optional[Dict[str, Any]] = None
    raw_assistant_msg: Dict[str, Any] = field(default_factory=dict)
    protocol: str = "native"
    truncated: bool = False


class IModelProvider(ABC):
    """Unified message interface for tool turns and structured outputs."""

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
        response_schema: Optional[type[BaseModel]] = None,
    ) -> TurnResponse:
        pass

    def generate_structured_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema_model: type[Schema],
        temperature: float = 0.2,
        max_tokens: int = 16384,
        reasoning_effort: Optional[str] = None,
        *,
        max_attempts: int = 2,
    ) -> Schema:
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        for attempt in range(1, max_attempts + 1):
            turn = self.chat_turn(
                messages, temperature=temperature, max_tokens=max_tokens,
                reasoning_effort=reasoning_effort, response_schema=schema_model,
            )
            try:
                if turn.truncated:
                    raise ValueError("输出因长度限制截断，请精简后重新输出完整 JSON")
                if turn.tool_calls or turn.parsed_dict is None:
                    raise ValueError("此步骤需要一个 JSON 对象")
                return schema_model.model_validate(turn.parsed_dict)
            except ValueError as exc:
                if attempt == max_attempts:
                    raise
                self._record_retry()
                if turn.content and not turn.tool_calls:
                    messages.append({"role": "assistant", "content": turn.content})
                compact_err = format_validation_error(
                    exc, raw_data=turn.parsed_dict, root_model=schema_model, max_groups=5, max_chars=600
                )
                messages.append({"role": "user", "content": f"请根据以下校验反馈修正字段后重新输出 JSON：\n{compact_err}"})

    def _record_retry(self) -> None:
        pass

    def get_usage_stats(self) -> Dict[str, int]:
        return {}


class UniversalOpenAICompatibleProvider(IModelProvider):
    """OpenAI-compatible provider with pooled sync HTTP and concurrency limiting."""

    RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model_name: str,
        timeout: int = 360,
        max_retries: int = 3,
        max_concurrency: Optional[int] = None,
    ):
        self.endpoint = f"{base_url.rstrip('/')}/chat/completions"
        self.api_key = api_key
        self.model_name = model_name
        self.timeout = timeout
        self.max_retries = max(1, max_retries)
        env_conc = os.environ.get("CODEGRAPH_LLM_MAX_CONCURRENCY", "8")
        self.max_concurrency = max(1, int(max_concurrency if max_concurrency is not None else env_conc))
        self._sync_sem = threading.BoundedSemaphore(self.max_concurrency)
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
            adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32)
            sess.mount("http://", adapter)
            sess.mount("https://", adapter)
            self._local.session = sess
        return sess

    def _record_response_with_usage(self, data: Dict[str, Any], max_tokens: int) -> Tuple[Dict[str, Any], bool, Dict[str, int]]:
        usage = data.get("usage")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise _TransientEmptyChoicesError(f"模型网关返回空 choices 响应: {str(data)[:240]}")
        choice = choices[0] or {}
        truncated = choice.get("finish_reason") == "length"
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
            logger.warning("[ModelProvider] 模型响应因达到 max_tokens=%s 被截断。", max_tokens)
        return choice.get("message") or {}, truncated, {
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            "reasoning_tokens": r_tok,
            "cached_tokens": cached_tok,
        }

    def _record_response(self, data: Dict[str, Any], max_tokens: int) -> Tuple[Dict[str, Any], bool]:
        msg, truncated, _usage = self._record_response_with_usage(data, max_tokens)
        return msg, truncated

    def _build_payload(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
        tool_choice: Optional[str],
        temperature: float,
        max_tokens: int,
        reasoning_effort: Optional[str],
        response_schema: Optional[type[BaseModel]],
    ) -> Tuple[Dict[str, str], Dict[str, Any]]:
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"}
        payload: Dict[str, Any] = {
            "model": self.model_name, "messages": list(messages),
            "temperature": temperature, "max_tokens": max_tokens,
        }
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
        if tools and (tool_choice or "auto") != "none":
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice or "auto"
        elif response_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": response_schema.__name__,
                    "schema": _cached_json_schema(response_schema),
                    "strict": False,
                },
            }
        return headers, payload

    def _post_and_collect_message_with_usage(
        self, headers: Dict[str, str], payload: Dict[str, Any], max_tokens: int
    ) -> Tuple[Dict[str, Any], bool, Dict[str, int]]:
        with self._sync_sem:
            resp = self._get_session().post(self.endpoint, headers=headers, json=payload, timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
        return self._record_response_with_usage(data, max_tokens)

    def _post_and_collect_message(self, headers: Dict[str, str], payload: Dict[str, Any], max_tokens: int) -> Tuple[Dict[str, Any], bool]:
        msg, truncated, _usage = self._post_and_collect_message_with_usage(headers, payload, max_tokens)
        return msg, truncated

    def _request_with_retries_with_usage(
        self, headers: Dict[str, str], payload: Dict[str, Any], max_tokens: int
    ) -> Tuple[Dict[str, Any], bool, Dict[str, int]]:
        effective_retries = self.max_retries
        attempt = 0
        while attempt < effective_retries:
            attempt += 1
            http_status = 0
            try:
                return self._post_and_collect_message_with_usage(headers, payload, max_tokens)
            except requests.exceptions.HTTPError as e:
                status = e.response.status_code if e.response is not None else 0
                http_status = status
                if status in (429, 502, 503, 504) and self.max_retries >= 3:
                    effective_retries = max(effective_retries, self.max_retries + 1)
                body = (e.response.text or "").strip()[:300] if e.response is not None else ""
                if status not in self.RETRYABLE_HTTP_STATUS or attempt >= effective_retries:
                    detail = f" - {body}" if body else ""
                    raise GatewayRequestError(f"调用大模型网关失败 (HTTP {status}): {e}{detail}") from e
                reason = f"HTTP {status}"
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError, _TransientEmptyChoicesError) as e:
                if attempt >= effective_retries:
                    raise GatewayRequestError(f"调用大模型网关失败: {e}") from e
                reason = type(e).__name__
            backoff = min(2 ** attempt, 16) if http_status in (429, 502, 503, 504) else min(2 ** (attempt - 1), 8)
            logger.info("[ModelProvider] %s，%ss 后重试原请求 (%s/%s)", reason, backoff, attempt + 1, effective_retries)
            self._record_retry()
            time.sleep(backoff)
        raise GatewayRequestError("调用大模型网关失败")

    def _request_with_retries(self, headers: Dict[str, str], payload: Dict[str, Any], max_tokens: int) -> Tuple[Dict[str, Any], bool]:
        msg, truncated, _usage = self._request_with_retries_with_usage(headers, payload, max_tokens)
        return msg, truncated

    @staticmethod
    def _emit_llm_timing(
        elapsed_ms: int,
        usage: Dict[str, int],
        *,
        has_tools: bool,
        has_schema: bool,
        truncated: bool,
        at_token_limit: bool = False,
    ) -> None:
        stage = _LLM_CALL_STAGE.get()
        p_tok = int(usage.get("prompt_tokens") or 0)
        c_tok = int(usage.get("completion_tokens") or 0)
        r_tok = int(usage.get("reasoning_tokens") or 0)
        cached_tok = int(usage.get("cached_tokens") or 0)
        logger.info(
            "[LLM] stage=%s | %sms | in=%s(cached=%s) out=%s(think=%s) | tools=%s schema=%s",
            stage, elapsed_ms, p_tok, cached_tok, c_tok, r_tok, has_tools, has_schema,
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

    def _record_retry(self) -> None:
        with self._usage_lock:
            self.total_retries += 1

    def chat_turn(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 16384,
        reasoning_effort: Optional[str] = None,
        *,
        response_schema: Optional[type[BaseModel]] = None,
    ) -> TurnResponse:
        headers, payload = self._build_payload(messages, tools, tool_choice, temperature, max_tokens, reasoning_effort, response_schema)
        t0 = time.monotonic()
        msg, truncated, usage = self._request_with_retries_with_usage(headers, payload, max_tokens)
        c_tok = int(usage.get("completion_tokens") or 0)
        turn = self._message_to_native_turn(msg, truncated, completion_tokens=c_tok, max_tokens=max_tokens)
        self._emit_llm_timing(
            int((time.monotonic() - t0) * 1000),
            usage,
            has_tools="tools" in payload,
            has_schema="response_format" in payload,
            truncated=turn.truncated,
            at_token_limit=bool(max_tokens > 0 and c_tok >= max_tokens),
        )
        return turn

    def _message_to_native_turn(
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
            if truncated or not isinstance(raw_tcs, list):
                raise ValueError("原生工具调用不完整，请重新发出完整调用")
            calls: List[ToolCall] = []
            ids: set[str] = set()
            for item in raw_tcs:
                if not isinstance(item, dict) or item.get("type") != "function" or not isinstance(item.get("function"), dict):
                    raise ValueError("原生工具调用缺少 function 对象")
                fn = item["function"]
                name, cid, args = fn.get("name"), item.get("id"), fn.get("arguments")
                if not isinstance(name, str) or not name.strip():
                    raise ValueError("原生工具调用缺少函数名称")
                if not isinstance(cid, str) or not cid.strip() or cid in ids:
                    raise ValueError("原生工具调用需要非空且唯一的 ID")
                if not isinstance(args, str):
                    raise ValueError("原生工具调用缺少 JSON 参数字符串")
                try:
                    args_obj = json.loads(args)
                except ValueError as exc:
                    raise ValueError("原生工具调用的参数不是合法 JSON") from exc
                if not isinstance(args_obj, dict):
                    raise ValueError("原生工具调用的参数必须是 JSON 对象")
                ids.add(cid)
                calls.append(ToolCall(id=cid, name=name, arguments=args_obj))
            return TurnResponse(content=content, tool_calls=calls, raw_assistant_msg={"role": "assistant", "content": content, "tool_calls": raw_tcs})

        raw_msg = {"role": "assistant", "content": content}
        if truncated:
            return TurnResponse(content=content, raw_assistant_msg=raw_msg, truncated=True)
        try:
            parsed, repaired = self._parse_dict_with_meta(content)
        except ValueError:
            parsed, repaired = None, False
        if max_tokens > 0 and completion_tokens >= max_tokens and (repaired or parsed is None or not content.strip()):
            with self._usage_lock:
                self.total_length_truncations += 1
            logger.warning(
                "[ModelProvider] 模型输出触及 max_tokens=%s 且 JSON 残缺，强制判定为截断 (忽略网关 stop)。",
                max_tokens,
            )
            return TurnResponse(content=content, parsed_dict=None, raw_assistant_msg=raw_msg, truncated=True)
        if parsed is not None and (
            "tool_calls" in parsed
            or str(parsed.get("status", "")).strip().upper() == "NEED_CONTEXT"
            or str(parsed.get("action", "")).strip().upper() == "CALL_TOOL"
        ):
            parsed = None
        if repaired:
            with self._usage_lock:
                self.total_json_repairs += 1
        return TurnResponse(content=content, parsed_dict=parsed, raw_assistant_msg=raw_msg, truncated=truncated)

    @staticmethod
    def _clean_and_parse_dict(raw_text: str) -> Dict[str, Any]:
        parsed, _ = UniversalOpenAICompatibleProvider._parse_dict_with_meta(raw_text)
        return parsed

    @staticmethod
    def _parse_dict_with_meta(raw_text: str) -> Tuple[Dict[str, Any], bool]:
        text = re.sub(r"^<think>.*?</think>\s*", "", (raw_text or "").strip(), count=1, flags=re.S)
        fence = re.fullmatch(r"```(?:json)?\s*\n(.*)\n?\s*```", text, re.S | re.I)
        if fence:
            text = fence[1].strip()
        if not text.startswith("{"):
            raise ValueError("结构化输出必须是 JSON 对象")
        used_repair = False
        try:
            parsed_dict = json.loads(text)
        except ValueError:
            try:
                parsed_dict = json_repair.loads(text)
                used_repair = True
            except Exception as e:
                raise ValueError("大模型输出未满足 JSON 对象契约，且自动修复失败") from e
        if not isinstance(parsed_dict, dict):
            raise ValueError(f"解析后的 JSON 结构不是字典对象: {type(parsed_dict)}")
        return parsed_dict, used_repair
