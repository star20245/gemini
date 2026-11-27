import json
import re
import threading
import time
import requests
from abc import ABC, abstractmethod
from typing import Optional, Dict, Any
import json_repair

from .entities import FeatureAsset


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


class UniversalOpenAICompatibleProvider(IModelProvider):
    """
    通用 OpenAI 兼容协议大模型提供商
    支持通过 reasoning_effort="none" 在单模型上实现“快速探查态”与“深度推理态”切换
    """

    RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})

    def __init__(self, base_url: str, api_key: str, model_name: str, timeout: int = 360, max_retries: int = 3):
        self.endpoint = f"{base_url.rstrip('/')}/chat/completions"
        self.api_key = api_key
        self.model_name = model_name
        self.timeout = timeout
        self.max_retries = max(1, max_retries)
        self._local = threading.local()
        self._usage_lock = threading.Lock()
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0

    def _get_session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            self._local.session = sess
        return sess

    def _post_and_collect(self, headers: Dict[str, str], payload: Dict[str, Any], max_tokens: int) -> str:
        resp = self._get_session().post(self.endpoint, headers=headers, json=payload, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()
        usage = data.get("usage")
        if isinstance(usage, dict):
            with self._usage_lock:
                self.total_prompt_tokens += int(usage.get("prompt_tokens") or 0)
                self.total_completion_tokens += int(usage.get("completion_tokens") or 0)
        choice = data["choices"][0]
        if choice.get("finish_reason") == "length":
            print(f"[ModelProvider] 警告: 模型响应因达到 max_tokens={max_tokens} 被截断，将尝试修复 JSON。")
        return choice["message"].get("content", "")

    def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        max_tokens: int = 16384,
        reasoning_effort: Optional[str] = None
    ) -> str:
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}"
        }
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

        last_err: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            try:
                return self._post_and_collect(headers, payload, max_tokens)
            except requests.exceptions.HTTPError as e:
                last_err = e
                status = e.response.status_code if e.response is not None else 0
                # 若网关不支持 reasoning_effort 返回 400，移除该字段立即重试
                if status == 400 and "reasoning_effort" in payload:
                    print("[ModelProvider] 提示: 网关不支持 reasoning_effort 参数 (HTTP 400)，移除后重试...")
                    payload.pop("reasoning_effort", None)
                    continue
                if status in self.RETRYABLE_HTTP_STATUS and attempt < self.max_retries:
                    if status in (502, 504) and payload.get("reasoning_effort") not in ("low", "none"):
                        print(f"[ModelProvider] 提示: 网关异常 HTTP {status}，切换 reasoning_effort='low' 第 {attempt + 1} 次重试...")
                        payload["reasoning_effort"] = "low"
                    else:
                        backoff = min(2 ** (attempt - 1), 8)
                        print(f"[ModelProvider] 提示: 网关返回 HTTP {status}，{backoff}s 后第 {attempt + 1} 次重试...")
                        time.sleep(backoff)
                    continue
                raise RuntimeError(f"调用大模型网关失败 ({self.endpoint}): {str(e)}")
            except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError) as e:
                last_err = e
                if attempt < self.max_retries:
                    if isinstance(e, requests.exceptions.ReadTimeout) and payload.get("reasoning_effort") not in ("low", "none"):
                        print(f"[ModelProvider] 提示: 默认思考模式超时 ({type(e).__name__})，切换 reasoning_effort='low' 第 {attempt + 1} 次重试...")
                        payload["reasoning_effort"] = "low"
                    else:
                        backoff = min(2 ** (attempt - 1), 8)
                        print(f"[ModelProvider] 提示: 网络异常 ({type(e).__name__})，{backoff}s 后第 {attempt + 1} 次重试...")
                        time.sleep(backoff)
                    continue
                raise RuntimeError(f"调用大模型网关失败 ({self.endpoint}): {str(e)}")
            except Exception as e:
                raise RuntimeError(f"调用大模型网关失败 ({self.endpoint}): {str(e)}")

        raise RuntimeError(f"调用大模型网关失败 ({self.endpoint}): {str(last_err)}")

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        max_tokens: int = 16384,
        reasoning_effort: Optional[str] = None
    ) -> Dict[str, Any]:
        last_val_err: Optional[ValueError] = None
        for attempt in range(2):
            raw_text = self.complete(
                system_prompt,
                user_prompt,
                temperature=temperature,
                max_tokens=max_tokens,
                reasoning_effort=reasoning_effort
            )
            try:
                return self._clean_and_parse_dict(raw_text)
            except ValueError as ve:
                last_val_err = ve
                if attempt == 0:
                    print(f"[ModelProvider] 警告: 模型返回非合法 JSON 对象 ({ve})，自动重试一次...")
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
        text = raw_text.strip()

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

        # 3. 尝试直接标准反序列化
        try:
            cleaned_text = re.sub(r',\s*([\]}])', r'\1', text)
            parsed_dict = json.loads(cleaned_text)
        except Exception:
            # 4. 使用 json_repair 修复不完整或存在截断的 JSON 串
            try:
                parsed_dict = json_repair.loads(text)
            except Exception as e:
                raise ValueError(f"大模型输出未满足合法 JSON 契约且自动修复失败: {e}\n原始输出片段:\n{text[:500]}")

        if not isinstance(parsed_dict, dict):
            raise ValueError(f"解析后的 JSON 结构不是字典对象: {type(parsed_dict)}")

        return parsed_dict
