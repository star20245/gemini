"""Pydantic prompt-template renderer, compact validation error formatter, and resilient list parser."""
from __future__ import annotations

import json
import types
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, FrozenSet, Generic, Iterable, List, Literal, Optional, Sequence, Set, Tuple, Type, TypeVar, Union, get_args, get_origin

from pydantic import BaseModel, ValidationError
from pydantic_core import PydanticUndefined

T = TypeVar("T", bound=BaseModel)


def _unwrap_optional(annotation: Any) -> Any:
    if get_origin(annotation) in (Union, types.UnionType):
        args = [a for a in get_args(annotation) if a is not type(None)]
        if len(args) == 1:
            return args[0]
    return annotation


def _build_field_example(
    annotation: Any,
    field_info: Any,
    field_path: str,
    exclude_paths: Set[str],
    field_examples: Dict[str, Any],
    empty_collections: bool,
    seen_models: FrozenSet[Type[BaseModel]] = frozenset(),
) -> Any:
    if field_path in field_examples:
        return field_examples[field_path]

    unwrapped = _unwrap_optional(annotation)
    origin = get_origin(unwrapped)

    if origin is Literal:
        largs = get_args(unwrapped)
        return largs[0] if largs else "string"

    if isinstance(unwrapped, type) and issubclass(unwrapped, Enum):
        members = list(unwrapped)
        return members[0].value if members else "string"

    if isinstance(unwrapped, type) and issubclass(unwrapped, BaseModel):
        if unwrapped in seen_models:
            return {}
        return _model_to_example_dict(unwrapped, f"{field_path}.", exclude_paths, field_examples, empty_collections, seen_models)

    if origin in (list, set, tuple):
        if empty_collections:
            return []
        args = get_args(unwrapped)
        elem = _unwrap_optional(args[0]) if args else str
        elem_origin = get_origin(elem)
        if isinstance(elem, type) and issubclass(elem, BaseModel):
            if elem in seen_models:
                return []
            return [_model_to_example_dict(elem, f"{field_path}[].", exclude_paths, field_examples, empty_collections, seen_models)]
        if elem_origin is dict:
            return [{}]
        if elem_origin in (list, set, tuple):
            return [[]]
        if elem_origin is Literal:
            largs = get_args(elem)
            return [largs[0]] if largs else ["string"]
        if isinstance(elem, type) and issubclass(elem, Enum):
            members = list(elem)
            return [members[0].value] if members else ["string"]
        if elem is int:
            return [1]
        if elem is float:
            return [0.0]
        if elem is bool:
            return [True]
        return [(getattr(field_info, "description", None) or "").strip() or "string"]

    if origin is dict:
        return {}

    default_val = getattr(field_info, "default", PydanticUndefined)
    if unwrapped is bool:
        return bool(default_val) if default_val not in (PydanticUndefined, None) else False
    if unwrapped is int:
        return default_val if isinstance(default_val, int) else (None if annotation != unwrapped else 1)
    if unwrapped is float:
        return float(default_val) if isinstance(default_val, (int, float)) else (None if annotation != unwrapped else 0.0)
    if unwrapped is str:
        desc = (getattr(field_info, "description", None) or "").strip()
        if annotation != unwrapped and default_val is None and not desc:
            return None
        return desc or (default_val if isinstance(default_val, str) and default_val else "string")
    return None


def _model_to_example_dict(
    model_cls: Type[BaseModel],
    prefix: str,
    exclude_paths: Set[str],
    field_examples: Dict[str, Any],
    empty_collections: bool,
    seen_models: FrozenSet[Type[BaseModel]] = frozenset(),
) -> Dict[str, Any]:
    next_seen = seen_models | {model_cls}
    out: Dict[str, Any] = {}
    for fname, finfo in model_cls.model_fields.items():
        fpath = f"{prefix}{fname}"
        if fname in exclude_paths or fpath in exclude_paths:
            continue
        out[fname] = _build_field_example(finfo.annotation, finfo, fpath, exclude_paths, field_examples, empty_collections, next_seen)
    return out


def render_pydantic_prompt_template(
    model_cls: Type[BaseModel],
    *,
    exclude_fields: Iterable[str] = (),
    field_examples: Optional[Dict[str, Any]] = None,
    empty_collections: bool = False,
    indent: Optional[int] = 2,
) -> str:
    example = _model_to_example_dict(model_cls, "", set(exclude_fields), field_examples or {}, empty_collections)
    if indent is None:
        return json.dumps(example, ensure_ascii=False, separators=(",", ":"))
    return json.dumps(example, ensure_ascii=False, indent=indent)


def _resolve_submodel(root_model: Optional[Type[BaseModel]], loc: Tuple[Any, ...]) -> Optional[Type[BaseModel]]:
    cur: Any = root_model
    for part in loc:
        if cur is None:
            return None
        if isinstance(part, int):
            continue
        if isinstance(cur, type) and issubclass(cur, BaseModel):
            finfo = cur.model_fields.get(str(part))
            if finfo is None:
                return None
            ann = finfo.annotation
            for _ in range(4):
                ann = _unwrap_optional(ann)
                origin = get_origin(ann)
                if origin in (list, tuple, set, Sequence):
                    args = get_args(ann)
                    ann = args[0] if args else None
                elif origin is dict:
                    args = get_args(ann)
                    ann = args[1] if len(args) == 2 else None
                else:
                    break
            cur = ann if (isinstance(ann, type) and issubclass(ann, BaseModel)) else None
        else:
            return None
    return cur if (isinstance(cur, type) and issubclass(cur, BaseModel)) else None


def _resolve_raw_node(raw_data: Any, loc: Tuple[Any, ...]) -> Any:
    cur = raw_data
    for part in loc:
        if isinstance(part, int) and isinstance(cur, list) and 0 <= part < len(cur):
            cur = cur[part]
        elif isinstance(part, str) and isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _format_loc(loc: Tuple[Any, ...]) -> str:
    out = ""
    for part in loc:
        out = f"{out}[{part}]" if isinstance(part, int) else (f"{out}.{part}" if out else str(part))
    return out or "root"


def format_validation_error(
    exc: Exception,
    *,
    raw_data: Any = None,
    root_model: Optional[Type[BaseModel]] = None,
    max_groups: int = 6,
    max_chars: int = 800,
) -> str:
    if not isinstance(exc, ValidationError):
        return str(exc).strip()[:max_chars]

    missing_by_parent: Dict[Tuple[Any, ...], List[str]] = {}
    other_errors: List[str] = []
    for err in exc.errors():
        loc = tuple(err.get("loc") or ())
        if err.get("type") == "missing" and loc:
            missing_by_parent.setdefault(loc[:-1], []).append(str(loc[-1]))
        else:
            other_errors.append(f"- {_format_loc(loc)}: {err.get('msg') or 'invalid value'}")

    lines: List[str] = []
    for parent_loc, missing_fields in list(missing_by_parent.items())[:max_groups]:
        hint = f"- {_format_loc(parent_loc)}: 缺少必填字段 [{', '.join(dict.fromkeys(missing_fields))}]"
        sub_cls = _resolve_submodel(root_model, parent_loc)
        raw_node = _resolve_raw_node(raw_data, parent_loc)
        if sub_cls is not None and isinstance(raw_node, dict):
            unknown = sorted(set(raw_node.keys()) - set(sub_cls.model_fields.keys()))[:4]
            if unknown:
                hint += f"（检测到未定义字段: {', '.join(unknown)}，请改用标准 Schema 字段名）"
        lines.append(hint)

    rem = max(1, max_groups - len(lines))
    lines.extend(other_errors[:rem])
    omitted = max(0, len(missing_by_parent) - max_groups) + max(0, len(other_errors) - rem)
    if omitted:
        lines.append(f"- ...（其余 {omitted} 处校验错误已省略，共 {len(exc.errors())} 项）")
    return ("\n".join(lines) if lines else str(exc).splitlines()[0])[:max_chars]


@dataclass
class PartialListParseResult(Generic[T]):
    valid_items: List[T] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    invalid_count: int = 0


def parse_model_list_resilient(
    raw_items: Sequence[Any],
    model_cls: Type[T],
    *,
    field_name: str,
    max_errors: int = 5,
) -> PartialListParseResult[T]:
    res: PartialListParseResult[T] = PartialListParseResult()
    for idx, item in enumerate(raw_items):
        if isinstance(item, model_cls):
            res.valid_items.append(item)
            continue
        try:
            res.valid_items.append(model_cls.model_validate(item))
        except (ValidationError, TypeError, ValueError) as exc:
            res.invalid_count += 1
            if len(res.errors) < max_errors:
                detail = format_validation_error(exc, raw_data=item, root_model=model_cls, max_groups=2, max_chars=220).replace("\n", "; ")
                res.errors.append(f"{field_name}[{idx}]: {detail}")
    return res
