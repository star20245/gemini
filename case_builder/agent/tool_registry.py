import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple, Type, Union

from pydantic import BaseModel, ValidationError


@dataclass
class ToolResult:
    """单次工具执行的标准化返回"""
    output: str
    stop_batch: bool = False
    stop_batch_reason: str = ""
    is_error: bool = False
    normalized_args: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolSpec:
    """
    工具单一数据源定义：
    由同一 Pydantic 参数模型驱动原生 tools Schema 生成、参数校验与受控执行。
    """
    name: str
    description: str
    args_model: Type[BaseModel]
    handler: Callable[[Any], Union[str, ToolResult]]
    max_output_chars: int = 8000
    parallel_safe: bool = False


class ToolRegistry:
    """统一工具注册表：供 AgentLoop / AgenticInvestigator 使用"""

    def __init__(self, specs: Optional[List[ToolSpec]] = None):
        self._specs: Dict[str, ToolSpec] = {}
        for spec in (specs or []):
            self.register(spec)

    def register(self, spec: ToolSpec) -> "ToolRegistry":
        self._specs[spec.name] = spec
        return self

    def get(self, name: str) -> Optional[ToolSpec]:
        return self._specs.get((name or "").strip())

    def names(self) -> List[str]:
        return list(self._specs.keys())

    def __len__(self) -> int:
        return len(self._specs)

    def __bool__(self) -> bool:
        return bool(self._specs)

    def to_openai_tools(self) -> List[Dict[str, Any]]:
        """生成标准 OpenAI Chat Completions `tools` 列表"""
        tools_payload: List[Dict[str, Any]] = []
        for spec in self._specs.values():
            tools_payload.append({
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": spec.args_model.model_json_schema(),
                },
            })
        return tools_payload

    @staticmethod
    def _coerce_raw_args(raw_args: Union[Dict[str, Any], str, None]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        if raw_args is None:
            return {}, None
        if isinstance(raw_args, dict):
            return raw_args, None
        if isinstance(raw_args, str):
            text = raw_args.strip()
            if not text:
                return {}, None
            try:
                parsed = json.loads(text)
            except ValueError as exc:
                return None, f"参数 JSON 解析失败: {exc}"
            if not isinstance(parsed, dict):
                return None, f"工具参数必须为 JSON 对象，实际得到 {type(parsed).__name__}"
            return parsed, None
        return None, f"不支持的参数类型: {type(raw_args).__name__}"

    def execute(self, name: str, raw_args: Union[Dict[str, Any], str, None]) -> ToolResult:
        """统一执行入口：名称校验 -> Pydantic 参数校验与别名归一 -> 执行 -> 输出截断"""
        tname = (name or "").strip()
        spec = self._specs.get(tname)
        if spec is None:
            avail = ", ".join(self._specs.keys())
            return ToolResult(
                output=f"[ERROR] 未知工具名 `{tname}`（可用工具: {avail}）",
                is_error=True,
            )

        args_dict, parse_err = self._coerce_raw_args(raw_args)
        if parse_err is not None or args_dict is None:
            return ToolResult(
                output=f"[ERROR] 工具 `{tname}` {parse_err}",
                is_error=True,
            )

        try:
            validated = spec.args_model.model_validate(args_dict)
        except ValidationError as ve:
            short_err = "; ".join(
                f"{'.'.join(str(x) for x in e.get('loc', ())) or 'args'}: {e.get('msg')}"
                for e in ve.errors()[:4]
            )
            return ToolResult(
                output=f"[ERROR] 工具 `{tname}` 参数校验失败: {short_err}",
                is_error=True,
            )

        norm_args = validated.model_dump()
        try:
            raw_res = spec.handler(validated)
        except Exception as exc:
            return ToolResult(
                output=f"[ERROR] 工具 `{tname}` 执行异常: {exc}",
                is_error=True,
                normalized_args=norm_args,
            )

        if isinstance(raw_res, ToolResult):
            res = raw_res
            if not res.normalized_args:
                res.normalized_args = norm_args
        else:
            res = ToolResult(output=str(raw_res), normalized_args=norm_args)

        if spec.max_output_chars and len(res.output) > spec.max_output_chars:
            res.output = res.output[:spec.max_output_chars] + "\n... (工具输出过长已截断)"
        return res
