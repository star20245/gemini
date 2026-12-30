"""Unified OpenAI-compatible model provider with pooled sync HTTP and RunTelemetry."""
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
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union

import json_repair
import requests
from pydantic import BaseModel
from requests.adapters import HTTPAdapter

logger = logging.getLogger(__name__)
_SCHEMA_CACHE: Dict[type[BaseModel], Dict[str, Any]] = {}


class RunTelemetry:
    """Thread-safe single source of truth for LLM timings and token usage within a run."""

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

    def summary(self, *, provider_usage: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
        timings = self.all_timings()
        stage_breakdown = summarize_llm_timings(timings)
        p_in = sum(b["prompt_tokens"] for b in stage_breakdown.values())
        p_cached = sum(b["cached_tokens"] for b in stage_breakdown.values())
        c_out = sum(b["completion_tokens"] for b in stage_breakdown.values())
        c_reason = sum(b["reasoning_tokens"] for b in stage_breakdown.values())
        calls = sum(b["calls"] for b in stage_breakdown.values())
        usage: Dict[str, Any] = {
            "calls": calls,
            "prompt_tokens": p_in,
            "cached_tokens": p_cached,
            "completion_tokens": c_out,
            "reasoning_tokens": c_reason,
            "total_tokens": p_in + c_out,
            "cache_hit_ratio": round(p_cached / p_in, 4) if p_in else 0.0,
        }
        if provider_usage:
            usage["retries"] = int(provider_usage.get("retries") or 0)
            usage["length_truncations"] = int(provider_usage.get("length_truncations") or 0)
            usage["json_repairs"] = int(provider_usage.get("json_repairs") or 0)
        return {"usage": usage, "llm_stage_breakdown": stage_breakdown}


_ACTIVE_TELEMETRY: contextvars.ContextVar[Optional[RunTelemetry]] = contextvars.ContextVar("_ACTIVE_TELEMETRY", default=None)
_ACTIVE_ENTRY_ID: contextvars.ContextVar[str] = contextvars.ContextVar("_ACTIVE_ENTRY_ID", default="__global__")
_ACTIVE_STAGE: contextvars.ContextVar[str] = contextvars.ContextVar("_ACTIVE_STAGE", default="UNSPECIFIED")


@contextmanager
def bind_run_telemetry(telemetry: Optional[RunTelemetry]) -> Iterator[Optional[RunTelemetry]]:
    tok = _ACTIVE_TELEMETRY.set(telemetry)
    try:
        yield telemetry
    finally:
        _ACTIVE_TELEMETRY.reset(tok)


@contextmanager
def telemetry_entry_scope(entry_id: str) -> Iterator[str]:
    norm = (entry_id or "__global__").strip() or "__global__"
    tok = _ACTIVE_ENTRY_ID.set(norm)
    try:
        yield norm
    finally:
        _ACTIVE_ENTRY_ID.reset(tok)


@contextmanager
def llm_call_stage(stage: str) -> Iterator[str]:
    norm = (stage or "UNSPECIFIED").strip().upper() or "UNSPECIFIED"
    tok = _ACTIVE_STAGE.set(norm)
    try:
        yield norm
    finally:
        _ACTIVE_STAGE.reset(tok)


def summarize_llm_timings(timings: List[Dict[str, Any]]) -> Dict[str, Dict[str, int]]:
    summary: Dict[str, Dict[str, int]] = {}
    for item in timings or []:
        if not isinstance(item, dict):
            continue
        stage = str(item.get("stage") or "UNSPECIFIED")
        bucket = summary.setdefault(
            stage, {"calls": 0, "elapsed_ms": 0, "prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0, "cached_tokens": 0}
        )
        bucket["calls"] += 1
        for k in ("elapsed_ms", "prompt_tokens", "completion_tokens", "reasoning_tokens", "cached_tokens"):
            bucket[k] += int(item.get(k) or 0)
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


def _cached_json_schema(schema_model: type[BaseModel]) -> Dict[str, Any]:
    if schema_model not in _SCHEMA_CACHE:
        _SCHEMA_CACHE[schema_model] = _strip_schema_titles(schema_model.model_json_schema())
    return _SCHEMA_CACHE[schema_model]


class _TransientEmptyChoicesError(ValueError):
    pass


class GatewayRequestError(RuntimeError):
    """Raised when the LLM gateway rejects a request or exhausts transient retries."""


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
    truncated: bool = False


class IModelProvider(ABC):
    """Unified chat-completions contract with native tools XOR structured JSON schema."""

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

    def _record_retry(self) -> None:
        pass

    def downgrade_json_schema(self, reason: str = "") -> None:
        """Session-level hook to downgrade response_format from json_schema to json_object."""
        pass

    def get_usage_stats(self) -> Dict[str, int]:
        return {}


class UniversalOpenAICompatibleProvider(IModelProvider):
    """OpenAI-compatible provider with thread-local requests.Session pooling and concurrency semaphore."""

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
        self.default_reasoning_effort: Optional[str] = (os.environ.get("CODEGRAPH_LLM_REASONING_EFFORT") or "").strip() or None
        raw_rf = (os.environ.get("CODEGRAPH_LLM_RESPONSE_FORMAT") or "auto").strip().lower()
        self.response_format_mode: str = raw_rf if raw_rf in ("auto", "json_schema", "json_object", "none", "off") else "auto"
        self._json_schema_downgraded: bool = self.response_format_mode == "json_object"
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

    def _record_retry(self) -> None:
        with self._usage_lock:
            self.total_retries += 1

    def downgrade_json_schema(self, reason: str = "") -> None:
        with self._usage_lock:
            if self.response_format_mode in ("none", "off") or self._json_schema_downgraded:
                return
            self._json_schema_downgraded = True
        logger.warning(
            "[ModelProvider] 会话级降级 response_format: json_schema -> json_object (model=%s, reason=%s)",
            self.model_name,
            reason or "unspecified",
        )

    def _get_session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32)
            sess.mount("http://", adapter)
            sess.mount("https://", adapter)
            self._local.session = sess
        return sess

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
        eff = reasoning_effort if reasoning_effort is not None else self.default_reasoning_effort
        if eff:
            payload["reasoning_effort"] = eff
        tc = (tool_choice or "auto").strip().lower()
        if tools and tc != "none":
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice or "auto"
        else:
            use_json_schema = (
                response_schema is not None
                and self.response_format_mode not in ("none", "off")
                and not self._json_schema_downgraded
            )
            # Keep tools + tool_choice="none" when not using strict json_schema to preserve prefix KV-Cache across EXPLORE -> SYNTHESIZE/PATCH
            if tools and tc == "none" and not use_json_schema:
                payload["tools"] = tools
                payload["tool_choice"] = "none"
            if response_schema is not None and self.response_format_mode not in ("none", "off"):
                if self._json_schema_downgraded:
                    payload["response_format"] = {"type": "json_object"}
                else:
                    payload["response_format"] = {
                        "type": "json_schema",
                        "json_schema": {"name": response_schema.__name__, "schema": _cached_json_schema(response_schema), "strict": False},
                    }
        return headers, payload

    def _request_with_retries(
        self, headers: Dict[str, str], payload: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], bool, Dict[str, int]]:
        effective_retries = self.max_retries
        attempt = 0
        while attempt < effective_retries:
            attempt += 1
            http_status = 0
            try:
                with self._sync_sem:
                    resp = self._get_session().post(self.endpoint, headers=headers, json=payload, timeout=self.timeout)
                    resp.raise_for_status()
                    data = resp.json()
                if not isinstance(data, dict):
                    raise _TransientEmptyChoicesError(f"模型网关返回非对象 JSON: {type(data).__name__}")
                choices = data.get("choices")
                if not isinstance(choices, list) or not choices:
                    raise _TransientEmptyChoicesError(f"模型网关返回空 choices: {str(data)[:200]}")
                choice = choices[0] or {}
                truncated = choice.get("finish_reason") == "length"
                usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                p_tok = int(usage.get("prompt_tokens") or 0)
                c_tok = int(usage.get("completion_tokens") or 0)
                c_det = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
                p_det = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
                r_tok = int(c_det.get("reasoning_tokens") or usage.get("reasoning_tokens") or 0)
                cached_tok = int(p_det.get("cached_tokens") or 0)
                with self._usage_lock:
                    self.total_calls += 1
                    self.total_prompt_tokens += p_tok
                    self.total_completion_tokens += c_tok
                    if truncated:
                        self.total_length_truncations += 1
                return choice.get("message") or {}, truncated, {
                    "prompt_tokens": p_tok, "completion_tokens": c_tok, "reasoning_tokens": r_tok, "cached_tokens": cached_tok,
                }
            except requests.exceptions.HTTPError as e:
                status = e.response.status_code if e.response is not None else 0
                http_status = status
                if status in (429, 502, 503, 504) and self.max_retries >= 3:
                    effective_retries = max(effective_retries, self.max_retries + 1)
                if status not in self.RETRYABLE_HTTP_STATUS or attempt >= effective_retries:
                    body = (e.response.text or "").strip()[:300] if e.response is not None else ""
                    raise GatewayRequestError(f"调用大模型网关失败 (HTTP {status}): {e}" + (f" - {body}" if body else "")) from e
                reason = f"HTTP {status}"
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError, requests.exceptions.JSONDecodeError, ValueError, _TransientEmptyChoicesError) as e:
                if attempt >= effective_retries:
                    raise GatewayRequestError(f"调用大模型网关失败: {e}") from e
                reason = type(e).__name__
            backoff = min(2 ** attempt, 16) if http_status in (429, 502, 503, 504) else min(2 ** (attempt - 1), 8)
            logger.info("[ModelProvider] %s，%ss 后重试 (%s/%s)", reason, backoff, attempt + 1, effective_retries)
            self._record_retry()
            time.sleep(backoff)
        raise GatewayRequestError("调用大模型网关失败")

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
        msg, truncated, usage = self._request_with_retries(headers, payload)
        c_tok = usage["completion_tokens"]
        rf = payload.get("response_format")
        rf_type = rf.get("type") if isinstance(rf, dict) else False
        turn: Optional[TurnResponse] = None
        try:
            turn = self._parse_message(msg, truncated, completion_tokens=c_tok, max_tokens=max_tokens)
            if turn.truncated and rf_type == "json_schema":
                self.downgrade_json_schema("max_tokens_truncation")
            return turn
        finally:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            stage = _ACTIVE_STAGE.get()
            is_trunc = turn.truncated if turn is not None else truncated
            logger.info(
                "[LLM] stage=%s | %sms | in=%s(cached=%s) out=%s(think=%s) | tools=%s schema=%s",
                stage, elapsed_ms, usage["prompt_tokens"], usage["cached_tokens"], c_tok, usage["reasoning_tokens"],
                "tools" in payload, rf_type,
            )
            if tel := _ACTIVE_TELEMETRY.get():
                tel.record({
                    "stage": stage, "elapsed_ms": elapsed_ms, **usage,
                    "has_tools": "tools" in payload, "has_schema": "response_format" in payload,
                    "truncated": is_trunc,
                })

    def _parse_message(
        self, msg: Dict[str, Any], truncated: bool, *, completion_tokens: int = 0, max_tokens: int = 0
    ) -> TurnResponse:
        content = msg.get("content") or ""
        raw_tcs = msg.get("tool_calls") or []
        if raw_tcs:
            if truncated or not isinstance(raw_tcs, list):
                raise ValueError("原生工具调用不完整")
            calls: List[ToolCall] = []
            ids: set[str] = set()
            for item in raw_tcs:
                fn = item.get("function") if isinstance(item, dict) else None
                if not isinstance(fn, dict) or item.get("type") != "function":
                    raise ValueError("原生工具调用缺少 function 对象")
                name, cid, args = fn.get("name"), item.get("id"), fn.get("arguments")
                if not isinstance(name, str) or not name.strip() or not isinstance(cid, str) or not cid.strip() or cid in ids:
                    raise ValueError("原生工具调用缺少有效 name/id")
                if not isinstance(args, str):
                    raise ValueError("原生工具调用缺少 JSON 参数字符串")
                args_obj = json.loads(args)
                if not isinstance(args_obj, dict):
                    raise ValueError("原生工具调用参数必须是 JSON 对象")
                ids.add(cid)
                calls.append(ToolCall(id=cid, name=name, arguments=args_obj))
            return TurnResponse(content=content, tool_calls=calls, raw_assistant_msg={"role": "assistant", "content": content, "tool_calls": raw_tcs})

        raw_msg = {"role": "assistant", "content": content}
        if truncated:
            return TurnResponse(content=content, raw_assistant_msg=raw_msg, truncated=True)
        unclosed_json = False
        try:
            parsed, repaired = self._parse_json_object(content)
        except ValueError as exc:
            parsed, repaired = None, False
            unclosed_json = str(exc) == "JSON 对象未闭合"
        if unclosed_json or (max_tokens > 0 and completion_tokens >= max_tokens and (repaired or parsed is None or not content.strip())):
            with self._usage_lock:
                self.total_length_truncations += 1
            return TurnResponse(content=content, parsed_dict=None, raw_assistant_msg=raw_msg, truncated=True)
        if parsed is not None and "tool_calls" in parsed:
            parsed = None
            repaired = False
        if repaired:
            with self._usage_lock:
                self.total_json_repairs += 1
        return TurnResponse(content=content, parsed_dict=parsed, raw_assistant_msg=raw_msg, truncated=False)

    @staticmethod
    def _parse_json_object(raw_text: str) -> Tuple[Dict[str, Any], bool]:
        text = (raw_text or "").strip()
        text = re.sub(r"^(?:<think>.*?</think>\s*)+", "", text, flags=re.S | re.I)
        if not text.startswith("{") and (m_close := re.search(r"</think>\s*", text, flags=re.I)):
            text = text[m_close.end():].strip()
        if m := re.fullmatch(r"```(?:json)?\s*(?:\n|\s+)(.*?)\s*```", text, re.S | re.I):
            text = m[1].strip()
        if not text.startswith("{"):
            raise ValueError("结构化输出必须是 JSON 对象")
        repaired = False
        try:
            obj = json.loads(text)
        except ValueError:
            if not text.rstrip().endswith("}"):
                raise ValueError("JSON 对象未闭合")
            obj = json_repair.loads(text)
            repaired = True
        if not isinstance(obj, dict):
            raise ValueError(f"解析后的 JSON 不是对象: {type(obj)}")
        return obj, repaired
