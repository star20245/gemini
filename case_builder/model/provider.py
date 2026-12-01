import json
import logging
import re
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, TypeVar, Union

import json_repair
import requests
from pydantic import BaseModel

Schema = TypeVar("Schema", bound=BaseModel)

logger = logging.getLogger(__name__)


class GatewayRequestError(RuntimeError):
    """The gateway rejected the request or exhausted its transient-error retry budget."""


@dataclass
class ToolCall:
    """一次原生工具调用及其关联 ID"""
    id: str
    name: str
    arguments: Union[Dict[str, Any], str] = field(default_factory=dict)


@dataclass
class TurnResponse:
    """模型一轮响应的正文、原生工具请求及结构化结果。"""
    content: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    parsed_dict: Optional[Dict[str, Any]] = None
    raw_assistant_msg: Dict[str, Any] = field(default_factory=dict)
    protocol: str = "native"
    truncated: bool = False


class IModelProvider(ABC):
    """工具回合与一次性结构化输出共用同一个消息接口。"""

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
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        for attempt in range(1, max_attempts + 1):
            turn = self.chat_turn(
                messages, temperature=temperature, max_tokens=max_tokens, reasoning_effort=reasoning_effort,
                response_schema=schema_model,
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
                messages.append({"role": "user", "content": f"请根据以下校验反馈重新输出 JSON。{str(exc)[:800]}"})

    def _record_retry(self) -> None:
        """由网关统计重试次数。"""

    def get_usage_stats(self) -> Dict[str, int]:
        """返回累计模型调用与 Token 用量统计（供运行结束账单使用）"""
        return {}


class UniversalOpenAICompatibleProvider(IModelProvider):
    """
    通用 OpenAI 兼容协议大模型提供商：
    - 支持通过 reasoning_effort="none" 在单模型上实现“快速探查态”与“深度推理态”切换；
    - 支持原生多轮 messages 与 tools (Function Calling)，工具结果通过 role=tool 回传。
    """

    RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model_name: str,
        timeout: int = 360,
        max_retries: int = 3,
    ):
        self.endpoint = f"{base_url.rstrip('/')}/chat/completions"
        self.api_key = api_key
        self.model_name = model_name
        self.timeout = timeout
        self.max_retries = max(1, max_retries)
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
            logger.warning("[ModelProvider] 模型响应因达到 max_tokens=%s 被截断。", max_tokens)
        return choice.get("message") or {}, truncated

    def _request_with_retries(
        self,
        payload: Dict[str, Any],
        max_tokens: int,
    ) -> Tuple[Dict[str, Any], bool]:
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        for attempt in range(1, self.max_retries + 1):
            try:
                return self._post_and_collect_message(headers, payload, max_tokens)
            except requests.exceptions.HTTPError as e:
                status = e.response.status_code if e.response is not None else 0
                if status not in self.RETRYABLE_HTTP_STATUS or attempt == self.max_retries:
                    raise GatewayRequestError(f"调用大模型网关失败 (HTTP {status}): {e}") from e
                reason = f"HTTP {status}"
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                if attempt == self.max_retries:
                    raise GatewayRequestError(f"调用大模型网关失败: {e}") from e
                reason = type(e).__name__
            backoff = min(2 ** (attempt - 1), 8)
            logger.info("[ModelProvider] %s，%ss 后重试原请求 (%s/%s)", reason, backoff, attempt + 1, self.max_retries)
            self._record_retry()
            time.sleep(backoff)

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
        payload: Dict[str, Any] = {
            "model": self.model_name, "messages": list(messages),
            "temperature": temperature, "max_tokens": max_tokens,
        }
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
        use_tools = bool(tools) and (tool_choice or "auto") != "none"
        if use_tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice or "auto"
        elif response_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": response_schema.__name__,
                    "schema": response_schema.model_json_schema(),
                    # Our models use defaults and arbitrary dictionary keys. Validate locally.
                    "strict": False,
                },
            }
        msg, truncated = self._request_with_retries(payload, max_tokens)
        return self._message_to_native_turn(msg, truncated)

    def _message_to_native_turn(self, msg: Dict[str, Any], truncated: bool) -> TurnResponse:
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
                name = fn.get("name")
                cid = item.get("id")
                if not isinstance(name, str) or not name.strip():
                    raise ValueError("原生工具调用缺少函数名称")
                if not isinstance(cid, str) or not cid.strip() or cid in ids:
                    raise ValueError("原生工具调用需要非空且唯一的 ID")
                args = fn.get("arguments")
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
            return TurnResponse(
                content=content,
                tool_calls=calls,
                raw_assistant_msg={"role": "assistant", "content": content, "tool_calls": raw_tcs},
            )

        raw_msg = {"role": "assistant", "content": content}
        if truncated:
            return TurnResponse(content=content, raw_assistant_msg=raw_msg, truncated=True)
        try:
            parsed, repaired = self._parse_dict_with_meta(content)
        except ValueError:
            parsed, repaired = None, False
        if parsed is not None and (
            "tool_calls" in parsed
            or str(parsed.get("status", "")).strip().upper() == "NEED_CONTEXT"
            or str(parsed.get("action", "")).strip().upper() == "CALL_TOOL"
        ):
            parsed = None
        if repaired:
            with self._usage_lock:
                self.total_json_repairs += 1
        return TurnResponse(
            content=content, parsed_dict=parsed, raw_assistant_msg=raw_msg, truncated=truncated,
        )

    @staticmethod
    def _clean_and_parse_dict(raw_text: str) -> Dict[str, Any]:
        """剥离思考内容、外层 Markdown 围栏（兼容内嵌 ```mermaid``` 块）与修复常见 JSON 语法瑕疵"""
        parsed, _ = UniversalOpenAICompatibleProvider._parse_dict_with_meta(raw_text)
        return parsed

    @staticmethod
    def _parse_dict_with_meta(raw_text: str) -> Tuple[Dict[str, Any], bool]:
        """解析模型 JSON 输出并返回 (字典, 是否触发了 json_repair 修复)"""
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
