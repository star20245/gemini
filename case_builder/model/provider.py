import json
import logging
import re
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, Union

import json_repair
import requests

from .entities import FeatureAsset

logger = logging.getLogger(__name__)


@dataclass
class ToolCall:
    """统一工具调用表达（屏蔽 OpenAI 原生 tool_calls 与 JSON 降级协议差异）"""
    id: str
    name: str
    arguments: Union[Dict[str, Any], str] = field(default_factory=dict)


@dataclass
class TurnResponse:
    """单轮多轮对话的统一返回结构"""
    content: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    parsed_dict: Optional[Dict[str, Any]] = None
    raw_assistant_msg: Dict[str, Any] = field(default_factory=dict)
    protocol: str = "json"   # "native" | "json" | "legacy"
    thought: str = ""
    aborted: bool = False
    truncated: bool = False
    used_json_repair: bool = False
    empty_tool_call_intent: bool = False


def _extract_tool_calls_from_list(raw_items: Any, id_prefix: str = "call") -> List[ToolCall]:
    """将统一 JSON 或旧协议中的工具调用列表归一化为 List[ToolCall]"""
    calls: List[ToolCall] = []
    if not isinstance(raw_items, list):
        return calls
    for idx, item in enumerate(raw_items, 1):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("tool_name") or item.get("tool") or "").strip()
        if not name:
            continue
        raw_args = item.get("arguments")
        if raw_args is None:
            raw_args = item.get("tool_args")
        if raw_args is None:
            raw_args = item.get("args")
        if raw_args is None:
            # 兼容扁平写法：{"tool": "read_code_lines", "file_path": "...", "start": 1}
            raw_args = {
                k: v for k, v in item.items()
                if k not in ("tool", "tool_name", "name", "id", "type")
            }
        cid = str(item.get("id") or f"{id_prefix}_{idx}")
        calls.append(ToolCall(id=cid, name=name, arguments=raw_args))
    return calls


def extract_turn_from_dict(
    data: Dict[str, Any],
    raw_text: str = "",
    protocol: str = "json",
    truncated: bool = False,
    used_json_repair: bool = False,
) -> TurnResponse:
    """
    将模型 JSON 字典（支持统一信封及旧版 NEED_CONTEXT / CALL_TOOL）归一化为 TurnResponse。
    """
    content_str = raw_text if raw_text else json.dumps(data, ensure_ascii=False)
    raw_msg = {"role": "assistant", "content": content_str}
    thought = str(data.get("thought") or data.get("reasoning") or "").strip()

    status = str(data.get("status") or "").strip().upper()
    action = str(data.get("action") or "").strip().upper()

    if action == "ABORT":
        return TurnResponse(
            content=content_str,
            parsed_dict=data,
            raw_assistant_msg=raw_msg,
            protocol=protocol,
            thought=thought,
            aborted=True,
            truncated=truncated,
            used_json_repair=used_json_repair,
        )

    # 1. 统一 JSON 工具信封: {"tool_calls": [...]} 或旧版 CALL_TOOL / NEED_CONTEXT
    calls: List[ToolCall] = []
    explicit_tool_intent = False

    if status == "NEED_CONTEXT":
        explicit_tool_intent = True
        calls = _extract_tool_calls_from_list(
            data.get("requests") if data.get("requests") is not None else data.get("tool_calls"),
            id_prefix="req",
        )
    elif action == "CALL_TOOL":
        explicit_tool_intent = True
        if data.get("tool_calls"):
            calls = _extract_tool_calls_from_list(data.get("tool_calls"), id_prefix="call")
        elif data.get("tool_name") or data.get("tool"):
            tname = str(data.get("tool_name") or data.get("tool") or "").strip()
            targs = data.get("tool_args") if data.get("tool_args") is not None else (data.get("args") or data.get("arguments") or {})
            if tname:
                calls = [ToolCall(id="call_1", name=tname, arguments=targs)]
    elif isinstance(data.get("tool_calls"), list) and len(data.get("tool_calls")) > 0:
        # 统一极简协议：顶层存在非空 tool_calls 即表示调工具
        explicit_tool_intent = True
        calls = _extract_tool_calls_from_list(data.get("tool_calls"), id_prefix="call")

    if explicit_tool_intent:
        return TurnResponse(
            content=content_str,
            tool_calls=calls,
            parsed_dict=data,
            raw_assistant_msg=raw_msg,
            protocol=protocol,
            thought=thought,
            truncated=truncated,
            used_json_repair=used_json_repair,
            empty_tool_call_intent=(len(calls) == 0),
        )

    return TurnResponse(
        content=content_str,
        tool_calls=[],
        parsed_dict=data,
        raw_assistant_msg=raw_msg,
        protocol=protocol,
        thought=thought,
        truncated=truncated,
        used_json_repair=used_json_repair,
    )


def flatten_messages_to_prompts(messages: List[Dict[str, Any]]) -> Tuple[str, str]:
    """将多轮 messages 折叠为 (system_prompt, user_prompt)，供仅实现旧接口的 Provider/测试 Mock 无缝复用"""
    sys_parts: List[str] = []
    usr_parts: List[str] = []
    for msg in messages:
        role = str(msg.get("role") or "").lower()
        content = str(msg.get("content") or "").strip()
        if role == "system":
            if content:
                sys_parts.append(content)
        elif role == "user":
            if content:
                usr_parts.append(content)
        elif role == "tool":
            tname = msg.get("name") or "tool"
            if content:
                usr_parts.append(f"#### 工具返回: `{tname}`\n{content}")
        # assistant 历史在旧单轮 Mock 折叠中不拼接，避免干扰旧单测对 user_prompt 的断言
    return "\n\n".join(sys_parts), "\n\n".join(usr_parts)


def _render_tools_for_json_fallback(tools: List[Dict[str, Any]], prompt_docs: Optional[str] = None) -> str:
    """在网关不支持原生 tools 时，向系统提示追加统一的极简 JSON 工具调用信封说明"""
    if prompt_docs:
        docs_block = prompt_docs
    else:
        lines: List[str] = []
        for idx, t in enumerate(tools, 1):
            fn = t.get("function") or {}
            fname = fn.get("name") or ""
            fdesc = fn.get("description") or ""
            params = fn.get("parameters") or {}
            props = list((params.get("properties") or {}).keys())
            lines.append(f"{idx}. `{fname}` ({', '.join(props)}): {fdesc}")
        docs_block = "\n".join(lines)

    return (
        "\n\n【统一 JSON 工具调用协议（当前网关使用文本 JSON 兼容模式）】\n"
        "如需调用只读/调试工具获取信息，请输出合法 JSON：\n"
        '{"thought": "简要说明原因", "tool_calls": [{"name": "工具名", "arguments": {...}}]}\n'
        "（每轮最多在 tool_calls 中批量请求 4 个工具。）\n"
        "当证据充足准备交付最终结果时，请不要输出 tool_calls，直接输出目标结果 JSON。\n"
        f"可用工具清单：\n{docs_block}"
    )


def _sanitize_messages_for_json_mode(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """当 auto 模式在中途降级为 json 模式时，将历史中的 role=tool / assistant.tool_calls 转为普通对话消息"""
    sanitized: List[Dict[str, Any]] = []
    pending_tool_blocks: List[str] = []

    def _flush_tools():
        nonlocal pending_tool_blocks
        if pending_tool_blocks:
            sanitized.append({"role": "user", "content": "\n\n".join(pending_tool_blocks)})
            pending_tool_blocks = []

    for msg in messages:
        role = str(msg.get("role") or "")
        if role == "tool":
            tname = msg.get("name") or "tool"
            pending_tool_blocks.append(f"#### 工具返回: `{tname}`\n{msg.get('content') or ''}")
            continue
        _flush_tools()
        if role == "assistant" and msg.get("tool_calls"):
            tcs = []
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                tcs.append({"name": fn.get("name", ""), "arguments": fn.get("arguments", "{}")})
            payload = {"thought": msg.get("content") or "", "tool_calls": tcs}
            sanitized.append({"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)})
        else:
            sanitized.append({"role": role, "content": str(msg.get("content") or "")})
    _flush_tools()
    return sanitized


class _NativeToolsRejectedError(Exception):
    """内部信号：网关返回 HTTP 400/422 明确拒绝原生 tools 参数，触发 auto 降级"""


class IModelProvider(ABC):
    """大模型提供商统一顶层抽象接口 (Model Gateway SPI)"""

    @abstractmethod
    def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        max_tokens: int = 16384,
        reasoning_effort: Optional[str] = None
    ) -> str:
        """接收标准系统与用户 Prompt，返回模型输出的原始文本"""
        pass

    @abstractmethod
    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        max_tokens: int = 16384,
        reasoning_effort: Optional[str] = None
    ) -> Dict[str, Any]:
        """调用模型并清洗修复后返回 JSON 字典"""
        pass

    @abstractmethod
    def generate_feature_asset(
        self,
        system_prompt: str,
        user_prompt: str,
        reasoning_effort: Optional[str] = None
    ) -> FeatureAsset:
        """调用模型并强类型解析为 FeatureAsset 领域实体"""
        pass

    def generate_structured_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema_model: Any,
        temperature: float = 0.2,
        max_tokens: int = 16384,
        reasoning_effort: Optional[str] = None,
    ) -> Any:
        """调用 complete_json 并强类型校验为指定 Pydantic schema_model"""
        raw = self.complete_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
        )
        return schema_model.model_validate(raw)

    def chat_turn(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 16384,
        reasoning_effort: Optional[str] = None,
        tool_prompt_docs: Optional[str] = None,
    ) -> TurnResponse:
        """
        多轮对话与工具调用统一回合接口。
        默认降级实现将 messages 折叠后委托给 complete_json，确保所有既有 IModelProvider 子类与测试 Mock 零改造兼容。
        """
        sys_prompt, usr_prompt = flatten_messages_to_prompts(messages)
        parsed = self.complete_json(
            sys_prompt,
            usr_prompt,
            reasoning_effort=reasoning_effort,
        )
        return extract_turn_from_dict(parsed, protocol="legacy")

    def get_usage_stats(self) -> Dict[str, int]:
        """返回累计模型调用与 Token 用量统计（供运行结束账单使用）"""
        return {}


class UniversalOpenAICompatibleProvider(IModelProvider):
    """
    通用 OpenAI 兼容协议大模型提供商：
    - 支持通过 reasoning_effort="none" 在单模型上实现“快速探查态”与“深度推理态”切换；
    - 支持原生多轮 messages 与 tools (Function Calling)，并在 tool_mode="auto" 下遇 400/422 自动降级为统一文本 JSON 协议。
    """

    RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})
    VALID_TOOL_MODES = frozenset({"auto", "native", "json"})

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model_name: str,
        timeout: int = 360,
        max_retries: int = 3,
        tool_mode: str = "auto",
    ):
        self.endpoint = f"{base_url.rstrip('/')}/chat/completions"
        self.api_key = api_key
        self.model_name = model_name
        self.timeout = timeout
        self.max_retries = max(1, max_retries)
        norm_mode = (tool_mode or "auto").strip().lower()
        self.tool_mode = norm_mode if norm_mode in self.VALID_TOOL_MODES else "auto"
        self._native_tools_supported: Optional[bool] = (
            True if self.tool_mode == "native" else (False if self.tool_mode == "json" else None)
        )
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
            self._local.session = sess
        return sess

    def _post_and_collect_message(
        self,
        headers: Dict[str, str],
        payload: Dict[str, Any],
        max_tokens: int,
    ) -> Tuple[Dict[str, Any], bool]:
        resp = self._get_session().post(self.endpoint, headers=headers, json=payload, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()
        usage = data.get("usage")
        choice = data["choices"][0]
        truncated = choice.get("finish_reason") == "length"
        with self._usage_lock:
            self.total_calls += 1
            if isinstance(usage, dict):
                self.total_prompt_tokens += int(usage.get("prompt_tokens") or 0)
                self.total_completion_tokens += int(usage.get("completion_tokens") or 0)
            if truncated:
                self.total_length_truncations += 1
        if truncated:
            logger.warning("[ModelProvider] 模型响应因达到 max_tokens=%s 被截断，将尝试修复或重试。", max_tokens)
        return choice.get("message") or {}, truncated

    def _post_and_collect(self, headers: Dict[str, str], payload: Dict[str, Any], max_tokens: int) -> str:
        msg, _truncated = self._post_and_collect_message(headers, payload, max_tokens)
        return msg.get("content") or ""

    def _request_with_retries(
        self,
        payload: Dict[str, Any],
        max_tokens: int,
        allow_native_tools_fallback: bool = False,
    ) -> Tuple[Dict[str, Any], bool]:
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        last_err: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            try:
                return self._post_and_collect_message(headers, payload, max_tokens)
            except requests.exceptions.HTTPError as e:
                last_err = e
                status = e.response.status_code if e.response is not None else 0
                # 1. 若网关不支持 reasoning_effort 返回 400，先移除该字段重试
                if status == 400 and "reasoning_effort" in payload:
                    logger.info("[ModelProvider] 网关不支持 reasoning_effort 参数 (HTTP 400)，移除后重试...")
                    payload.pop("reasoning_effort", None)
                    with self._usage_lock:
                        self.total_retries += 1
                    continue
                # 2. 若仅因 tool_choice 返回 400/422，先尝试去掉 tool_choice
                if status in (400, 422) and "tool_choice" in payload and payload.get("tool_choice") == "none":
                    logger.info("[ModelProvider] 网关不支持 tool_choice='none' (HTTP %s)，移除后重试...", status)
                    payload.pop("tool_choice", None)
                    with self._usage_lock:
                        self.total_retries += 1
                    continue
                # 3. auto 模式下若网关拒绝 tools 参数，上抛内部信号交由 chat_turn 降级为 json 模式
                if status in (400, 422) and allow_native_tools_fallback and "tools" in payload:
                    raise _NativeToolsRejectedError(f"HTTP {status}: {e}") from e
                if status in self.RETRYABLE_HTTP_STATUS and attempt < self.max_retries:
                    with self._usage_lock:
                        self.total_retries += 1
                    if status in (502, 504) and payload.get("reasoning_effort") not in ("low", "none"):
                        logger.info("[ModelProvider] 网关异常 HTTP %s，切换 reasoning_effort='low' 第 %s 次重试...", status, attempt + 1)
                        payload["reasoning_effort"] = "low"
                    else:
                        backoff = min(2 ** (attempt - 1), 8)
                        logger.info("[ModelProvider] 网关返回 HTTP %s，%ss 后第 %s 次重试...", status, backoff, attempt + 1)
                        time.sleep(backoff)
                    continue
                raise RuntimeError(f"调用大模型网关失败 ({self.endpoint}): {str(e)}")
            except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError) as e:
                last_err = e
                if attempt < self.max_retries:
                    with self._usage_lock:
                        self.total_retries += 1
                    if isinstance(e, requests.exceptions.ReadTimeout) and payload.get("reasoning_effort") not in ("low", "none"):
                        logger.info("[ModelProvider] 默认思考模式超时 (%s)，切换 reasoning_effort='low' 第 %s 次重试...", type(e).__name__, attempt + 1)
                        payload["reasoning_effort"] = "low"
                    else:
                        backoff = min(2 ** (attempt - 1), 8)
                        logger.info("[ModelProvider] 网络异常 (%s)，%ss 后第 %s 次重试...", type(e).__name__, backoff, attempt + 1)
                        time.sleep(backoff)
                    continue
                raise RuntimeError(f"调用大模型网关失败 ({self.endpoint}): {str(e)}")
            except _NativeToolsRejectedError:
                raise
            except Exception as e:
                raise RuntimeError(f"调用大模型网关失败 ({self.endpoint}): {str(e)}")

        raise RuntimeError(f"调用大模型网关失败 ({self.endpoint}): {str(last_err)}")

    def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        max_tokens: int = 16384,
        reasoning_effort: Optional[str] = None
    ) -> str:
        payload: Dict[str, Any] = {
            "model": self.model_name,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            "temperature": temperature,
            "max_tokens": max_tokens
        }
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
        msg, truncated = self._request_with_retries(payload, max_tokens)
        self._local.last_truncated = truncated
        return msg.get("content") or ""

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        max_tokens: int = 16384,
        reasoning_effort: Optional[str] = None
    ) -> Dict[str, Any]:
        last_val_err: Optional[ValueError] = None
        cur_user_prompt = user_prompt
        for attempt in range(2):
            self._local.last_truncated = False
            raw_text = self.complete(
                system_prompt,
                cur_user_prompt,
                temperature=temperature,
                max_tokens=max_tokens,
                reasoning_effort=reasoning_effort
            )
            was_truncated = bool(getattr(self._local, "last_truncated", False))
            if was_truncated and attempt == 0:
                with self._usage_lock:
                    self.total_retries += 1
                logger.warning("[ModelProvider] complete_json 响应达到 max_tokens=%s 被截断，拒绝静默修补，精简重试一次...", max_tokens)
                cur_user_prompt = (
                    user_prompt
                    + "\n\n【重要提示】上次输出因达到最大长度上限被截断，请精简冗长描述，确保完整闭合输出全部 JSON 字段。"
                )
                continue
            try:
                parsed, used_repair = self._parse_dict_with_meta(raw_text)
                if used_repair:
                    with self._usage_lock:
                        self.total_json_repairs += 1
                return parsed
            except ValueError as ve:
                last_val_err = ve
                if attempt == 0:
                    with self._usage_lock:
                        self.total_retries += 1
                    logger.warning("[ModelProvider] 模型返回非合法 JSON 对象 (%s)，自动重试一次...", ve)
        assert last_val_err is not None
        raise last_val_err

    def _should_try_native_tools(self) -> bool:
        with self._usage_lock:
            if self.tool_mode == "json":
                return False
            if self.tool_mode == "native":
                return True
            return self._native_tools_supported is not False

    def _mark_native_tools_supported(self, supported: bool) -> None:
        with self._usage_lock:
            if self.tool_mode == "auto":
                self._native_tools_supported = supported

    def chat_turn(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 16384,
        reasoning_effort: Optional[str] = None,
        tool_prompt_docs: Optional[str] = None,
    ) -> TurnResponse:
        """
        多轮 messages 对话接口：
        - 优先使用 OpenAI 原生 tools (Function Calling)，保留完整 assistant/tool 历史命中前缀缓存；
        - auto 模式下若网关返回 400/422 拒绝 tools，记住降级状态并无缝切至统一文本 JSON 协议重试。
        """
        has_tool_history = any(m.get("role") == "tool" or m.get("tool_calls") for m in messages)
        try_native = self._should_try_native_tools() and (bool(tools) or has_tool_history)

        if try_native:
            payload: Dict[str, Any] = {
                "model": self.model_name,
                "messages": list(messages),
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            if reasoning_effort:
                payload["reasoning_effort"] = reasoning_effort

            if tools and tool_choice != "none":
                payload["tools"] = tools
                payload["tool_choice"] = tool_choice or "auto"
            elif tools and tool_choice == "none" and has_tool_history:
                # 历史已出现 role=tool 时必须保留 tools 定义并显式 tool_choice="none"
                payload["tools"] = tools
                payload["tool_choice"] = "none"

            try:
                msg, truncated = self._request_with_retries(
                    payload,
                    max_tokens,
                    allow_native_tools_fallback=(self.tool_mode == "auto"),
                )
                if "tools" in payload:
                    self._mark_native_tools_supported(True)
                return self._message_to_native_turn(msg, truncated)
            except _NativeToolsRejectedError as rej:
                logger.info(
                    "[ModelProvider] 网关不支持原生 tools (%s)，自动降级为统一文本 JSON 协议重试...",
                    rej,
                )
                self._mark_native_tools_supported(False)
                with self._usage_lock:
                    self.total_retries += 1

        # 文本 JSON 兼容模式（仍使用真正的多轮 messages，不重拼大字符串）
        return self._chat_turn_json_fallback(
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            temperature=temperature,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
            tool_prompt_docs=tool_prompt_docs,
        )

    def _message_to_native_turn(self, msg: Dict[str, Any], truncated: bool) -> TurnResponse:
        content = msg.get("content") or ""
        raw_tcs = msg.get("tool_calls") or []
        if isinstance(raw_tcs, list) and len(raw_tcs) > 0:
            calls: List[ToolCall] = []
            for idx, tc in enumerate(raw_tcs, 1):
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                name = str(fn.get("name") or tc.get("name") or "").strip()
                if not name:
                    continue
                args = fn.get("arguments")
                if args is None:
                    args = tc.get("arguments", {})
                cid = str(tc.get("id") or f"call_{idx}")
                calls.append(ToolCall(id=cid, name=name, arguments=args))
            if calls:
                raw_msg = {
                    "role": "assistant",
                    "content": content,
                    "tool_calls": raw_tcs,
                }
                return TurnResponse(
                    content=content,
                    tool_calls=calls,
                    raw_assistant_msg=raw_msg,
                    protocol="native",
                    thought=content.strip(),
                    truncated=truncated,
                )

        # 未触发原生 tool_calls：解析正文 JSON（同时兼容个别代理把 tool_calls 写成纯文本 JSON 的情况）
        raw_msg = {"role": "assistant", "content": content}
        try:
            parsed, used_repair = self._parse_dict_with_meta(content)
            if used_repair:
                with self._usage_lock:
                    self.total_json_repairs += 1
            turn = extract_turn_from_dict(
                parsed,
                raw_text=content,
                protocol="native",
                truncated=truncated,
                used_json_repair=used_repair,
            )
            turn.raw_assistant_msg = raw_msg
            return turn
        except ValueError:
            return TurnResponse(
                content=content,
                tool_calls=[],
                parsed_dict=None,
                raw_assistant_msg=raw_msg,
                protocol="native",
                truncated=truncated,
            )

    def _chat_turn_json_fallback(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
        tool_choice: Optional[str],
        temperature: float,
        max_tokens: int,
        reasoning_effort: Optional[str],
        tool_prompt_docs: Optional[str],
    ) -> TurnResponse:
        sanitized = _sanitize_messages_for_json_mode(messages)
        # 只要存在 tools 定义，全会话保持 messages[0] 静态前缀字节一致，避免末轮 tool_choice="none" 破坏前缀 KV-Cache
        if tools:
            proto_note = _render_tools_for_json_fallback(tools, prompt_docs=tool_prompt_docs)
            if sanitized and sanitized[0].get("role") == "system":
                if "统一 JSON 工具调用协议" not in sanitized[0]["content"]:
                    sanitized[0] = {
                        "role": "system",
                        "content": sanitized[0]["content"] + proto_note,
                    }
            else:
                sanitized.insert(0, {"role": "system", "content": proto_note.strip()})

        last_val_err: Optional[ValueError] = None
        for attempt in range(2):
            payload: Dict[str, Any] = {
                "model": self.model_name,
                "messages": sanitized,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            if reasoning_effort:
                payload["reasoning_effort"] = reasoning_effort
            msg, truncated = self._request_with_retries(payload, max_tokens)
            raw_text = msg.get("content") or ""
            try:
                parsed, used_repair = self._parse_dict_with_meta(raw_text)
                if used_repair:
                    with self._usage_lock:
                        self.total_json_repairs += 1
                return extract_turn_from_dict(
                    parsed,
                    raw_text=raw_text,
                    protocol="json",
                    truncated=truncated,
                    used_json_repair=used_repair,
                )
            except ValueError as ve:
                last_val_err = ve
                if attempt == 0:
                    with self._usage_lock:
                        self.total_retries += 1
                    logger.warning("[ModelProvider] JSON 模式返回非合法 JSON 对象 (%s)，自动重试一次...", ve)
        assert last_val_err is not None
        raise last_val_err

    def generate_feature_asset(
        self,
        system_prompt: str,
        user_prompt: str,
        reasoning_effort: Optional[str] = None
    ) -> FeatureAsset:
        parsed_dict = self.complete_json(system_prompt, user_prompt, reasoning_effort=reasoning_effort)
        return FeatureAsset.model_validate(parsed_dict)

    @staticmethod
    def _clean_and_parse_dict(raw_text: str) -> Dict[str, Any]:
        """剥离思考内容、外层 Markdown 围栏（兼容内嵌 ```mermaid``` 块）与修复常见 JSON 语法瑕疵"""
        parsed, _ = UniversalOpenAICompatibleProvider._parse_dict_with_meta(raw_text)
        return parsed

    @staticmethod
    def _parse_dict_with_meta(raw_text: str) -> Tuple[Dict[str, Any], bool]:
        """解析模型 JSON 输出并返回 (字典, 是否触发了 json_repair 修复)"""
        text = (raw_text or "").strip()

        # 1. 过滤思考标签 <think>...</think>
        text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL).strip()

        # 2. 提取最外层 JSON：若存在外层 ```json / ``` 围栏，按最后一个闭合 ``` 截界而非非贪婪匹配，
        #    避免 JSON 字符串内嵌 ```mermaid ... ``` 时被提前截断
        open_fence = re.search(r'```(?:json)?\s*\n?', text)
        first_brace = text.find('{')
        if open_fence and (first_brace == -1 or open_fence.start() < first_brace):
            inner = text[open_fence.end():]
            last_fence = inner.rfind('```')
            if last_fence != -1:
                inner_candidate = inner[:last_fence].strip()
                if '{' in inner_candidate:
                    text = inner_candidate
                else:
                    text = inner.strip()
            else:
                text = inner.strip()

        first_brace = text.find('{')
        last_brace = text.rfind('}')
        if first_brace != -1 and last_brace != -1 and last_brace > first_brace:
            text = text[first_brace:last_brace + 1]
        elif first_brace != -1:
            text = text[first_brace:]

        parsed_dict = None
        used_repair = False

        # 3. 优先标准 json.loads（不使用正则去尾逗号，避免破坏 Mermaid 等字符串内容）
        try:
            parsed_dict = json.loads(text)
        except Exception:
            # 4. 使用 json_repair 修复尾逗号、未闭合引号或截断 JSON
            try:
                parsed_dict = json_repair.loads(text)
                used_repair = True
            except Exception as e:
                raise ValueError(f"大模型输出未满足合法 JSON 契约且自动修复失败: {e}\n原始输出片段:\n{text[:500]}")

        if not isinstance(parsed_dict, dict):
            raise ValueError(f"解析后的 JSON 结构不是字典对象: {type(parsed_dict)}")

        return parsed_dict, used_repair
