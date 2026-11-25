import json
import re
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


class UniversalOpenAICompatibleProvider(IModelProvider):
    """
    通用 OpenAI 兼容协议大模型提供商
    支持通过 reasoning_effort="none" 在单模型上实现“快速探查态”与“深度推理态”切换
    """

    def __init__(self, base_url: str, api_key: str, model_name: str, timeout: int = 360):
        self.endpoint = f"{base_url.rstrip('/')}/chat/completions"
        self.api_key = api_key
        self.model_name = model_name
        self.timeout = timeout

    def _post_and_collect(self, headers: Dict[str, str], payload: Dict[str, Any], max_tokens: int) -> str:
        resp = requests.post(self.endpoint, headers=headers, json=payload, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()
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

        try:
            return self._post_and_collect(headers, payload, max_tokens)
        except (requests.exceptions.ReadTimeout, requests.exceptions.HTTPError) as e:
            is_retryable_http = isinstance(e, requests.exceptions.HTTPError) and (
                e.response is not None and e.response.status_code in (502, 504)
            )
            if isinstance(e, requests.exceptions.ReadTimeout) or is_retryable_http:
                # 若默认深度思考超时/网关502/504，自动降级为 low 思考强度重试一次
                if payload.get("reasoning_effort") != "low" and payload.get("reasoning_effort") != "none":
                    print(f"[ModelProvider] 提示: 默认思考模式超时/网关异常 ({type(e).__name__})，自动切换 reasoning_effort='low' 重试...")
                    payload["reasoning_effort"] = "low"
                    return self._post_and_collect(headers, payload, max_tokens)
            raise RuntimeError(f"调用大模型网关失败 ({self.endpoint}): {str(e)}")
        except Exception as e:
            raise RuntimeError(f"调用大模型网关失败 ({self.endpoint}): {str(e)}")

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        max_tokens: int = 16384,
        reasoning_effort: Optional[str] = None
    ) -> Dict[str, Any]:
        raw_text = self.complete(
            system_prompt,
            user_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort
        )
        return self._clean_and_parse_dict(raw_text)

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
        """剥离思考内容、Markdown 块与修复常见 JSON 语法瑕疵"""
        text = raw_text.strip()

        # 1. 过滤思考标签 <think>...</think>
        text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL).strip()

        # 2. 提取 ```json ... ``` 或 ``` ... ``` 中的内容
        json_match = re.search(r'```(?:json)?\s*([\s\S]*?)\s*```', text)
        if json_match:
            text = json_match.group(1).strip()
        else:
            first_brace = text.find('{')
            last_brace = text.rfind('}')
            if first_brace != -1 and last_brace != -1 and last_brace > first_brace:
                text = text[first_brace:last_brace + 1]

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
