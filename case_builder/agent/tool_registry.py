import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple, Type, Union

import json_repair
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
    同时驱动 OpenAI 原生 tools Schema 生成、文本 JSON 降级 Prompt 文档生成、
    Pydantic 参数校验（含别名归一）与受控执行。
    """
    name: str
    description: str
    args_model: Type[BaseModel]
    handler: Callable[[Any], Union[str, ToolResult]]
    max_output_chars: int = 8000
    example_args: Optional[Dict[str, Any]] = None
    parallel_safe: bool = False


def _clean_json_schema(schema: Dict[str, Any]) -> Dict[str, Any]:
    """去除 Pydantic 生成的冗余 title 字段，生成更紧凑、兼容性更高的 OpenAI parameters Schema"""
    out: Dict[str, Any] = {}
    for k, v in schema.items():
        if k == "title":
            continue
        if isinstance(v, dict):
            out[k] = _clean_json_schema(v)
        elif isinstance(v, list):
            out[k] = [_clean_json_schema(x) if isinstance(x, dict) else x for x in v]
        else:
            out[k] = v
    return out


class ToolRegistry:
    """统一工具注册表：供 AgenticInvestigator 与 OfflineHealer 共享"""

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
            raw_schema = spec.args_model.model_json_schema()
            params = _clean_json_schema(raw_schema)
            params.setdefault("type", "object")
            params.setdefault("properties", {})
            tools_payload.append({
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": params,
                },
            })
        return tools_payload

    def render_prompt_docs(self) -> str:
        """基于 Pydantic args_model 自动生成精确的 Prompt 工具说明，确保文档与分发逻辑零漂移"""
        lines: List[str] = []
        for idx, spec in enumerate(self._specs.values(), 1):
            schema = _clean_json_schema(spec.args_model.model_json_schema())
            props = schema.get("properties") or {}
            req_set = set(schema.get("required") or [])
            lines.append(f"{idx}. `{spec.name}`: {spec.description}")
            if spec.example_args is not None:
                ex_json = json.dumps(spec.example_args, ensure_ascii=False)
                lines.append(f"   - 示例入参: `{ex_json}`")
            elif props:
                param_desc: List[str] = []
                for pname, pinfo in props.items():
                    ptype = pinfo.get("type", "any")
                    req_tag = "必填" if pname in req_set else f"可选, 默认={pinfo.get('default')!r}"
                    pdesc = pinfo.get("description") or ""
                    part = f"`{pname}` ({ptype}, {req_tag})"
                    if pdesc:
                        part += f": {pdesc}"
                    param_desc.append(part)
                lines.append("   - 参数: " + "；".join(param_desc))
        return "\n".join(lines)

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
            except Exception:
                try:
                    parsed = json_repair.loads(text)
                except Exception as exc:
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
