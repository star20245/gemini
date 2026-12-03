import json
from typing import Any, Dict, Iterable, Optional, Set, Type, Union, get_args, get_origin

from pydantic import BaseModel
from pydantic_core import PydanticUndefined


def _unwrap_optional(annotation: Any) -> Any:
    origin = get_origin(annotation)
    if origin is Union:
        args = [a for a in get_args(annotation) if a is not type(None)]
        if len(args) == 1:
            return args[0]
    return annotation


def _compact_desc(desc: str, compact: bool, limit: int = 24) -> str:
    return desc


def _build_field_example(
    annotation: Any,
    field_info: Any,
    field_path: str,
    exclude_paths: Set[str],
    field_examples: Dict[str, Any],
    empty_collections: bool,
    compact: bool = False,
) -> Any:
    if field_path in field_examples:
        return field_examples[field_path]

    unwrapped = _unwrap_optional(annotation)
    origin = get_origin(unwrapped)

    # 嵌套 BaseModel
    if isinstance(unwrapped, type) and issubclass(unwrapped, BaseModel):
        return _model_to_example_dict(
            unwrapped,
            prefix=f"{field_path}.",
            exclude_paths=exclude_paths,
            field_examples=field_examples,
            empty_collections=empty_collections,
            compact=compact,
        )

    # List[T]
    if origin in (list, set, tuple):
        if empty_collections:
            return []
        args = get_args(unwrapped)
        elem_type = _unwrap_optional(args[0]) if args else str
        if isinstance(elem_type, type) and issubclass(elem_type, BaseModel):
            return [
                _model_to_example_dict(
                    elem_type,
                    prefix=f"{field_path}[].",
                    exclude_paths=exclude_paths,
                    field_examples=field_examples,
                    empty_collections=empty_collections,
                    compact=compact,
                )
            ]
        if elem_type is int:
            return [1]
        if elem_type is float:
            return [0.0]
        if elem_type is bool:
            return [True]
        desc = _compact_desc((getattr(field_info, "description", None) or "").strip(), compact)
        return [desc or "string"]

    # Dict[K, V]
    if origin is dict:
        return {}

    # 标量类型
    default_val = getattr(field_info, "default", PydanticUndefined)
    if unwrapped is bool:
        return bool(default_val) if default_val is not PydanticUndefined and default_val is not None else False
    if unwrapped is int:
        if default_val is not PydanticUndefined and isinstance(default_val, int):
            return default_val
        return None if annotation != unwrapped else 1
    if unwrapped is float:
        if default_val is not PydanticUndefined and isinstance(default_val, (int, float)):
            return float(default_val)
        return None if annotation != unwrapped else 0.0
    if unwrapped is str:
        desc = _compact_desc((getattr(field_info, "description", None) or "").strip(), compact)
        if annotation != unwrapped and default_val is None and not desc:
            return None
        return desc or (default_val if isinstance(default_val, str) and default_val else "string")
    return None


def _model_to_example_dict(
    model_cls: Type[BaseModel],
    prefix: str = "",
    exclude_paths: Optional[Set[str]] = None,
    field_examples: Optional[Dict[str, Any]] = None,
    empty_collections: bool = False,
    compact: bool = False,
) -> Dict[str, Any]:
    excl = exclude_paths or set()
    examples = field_examples or {}
    out: Dict[str, Any] = {}
    for fname, finfo in model_cls.model_fields.items():
        fpath = f"{prefix}{fname}"
        if fname in excl or fpath in excl:
            continue
        out[fname] = _build_field_example(
            annotation=finfo.annotation,
            field_info=finfo,
            field_path=fpath,
            exclude_paths=excl,
            field_examples=examples,
            empty_collections=empty_collections,
            compact=compact,
        )
    return out


def render_pydantic_prompt_template(
    model_cls: Type[BaseModel],
    *,
    exclude_fields: Iterable[str] = (),
    field_examples: Optional[Dict[str, Any]] = None,
    empty_collections: bool = False,
    indent: Optional[int] = 2,
    compact: bool = False,
) -> str:
    """
    基于 Pydantic 模型字段与 description 自动生成紧凑、合法的 JSON 示例模板，
    作为 Prompt 输出契约的单一数据源，杜绝手写 JSON 模板与 Pydantic 模型漂移。
    """
    example_dict = _model_to_example_dict(
        model_cls,
        exclude_paths=set(exclude_fields),
        field_examples=field_examples or {},
        empty_collections=empty_collections,
        compact=compact,
    )
    if indent is None:
        return json.dumps(example_dict, ensure_ascii=False, separators=(",", ":"))
    return json.dumps(example_dict, ensure_ascii=False, indent=indent)
