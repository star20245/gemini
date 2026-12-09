"""Compact Pydantic ValidationError formatter for LLM feedback and resilient list parsing."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Generic, List, Optional, Sequence, Tuple, Type, TypeVar, get_args, get_origin

from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)


def _resolve_submodel(root_model: Optional[Type[BaseModel]], loc: Tuple[Any, ...]) -> Optional[Type[BaseModel]]:
    """Walk Pydantic model fields along error `loc` to locate the leaf BaseModel class."""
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
            origin = get_origin(ann)
            if origin in (list, tuple, set, Sequence):
                args = get_args(ann)
                ann = args[0] if args else None
            elif origin is not None:
                # Optional[SubModel] / Union[SubModel, None]
                non_none = [a for a in get_args(ann) if a is not type(None)]
                ann = non_none[0] if len(non_none) == 1 else None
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
    if not loc:
        return "root"
    out = ""
    for part in loc:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out = f"{out}.{part}" if out else str(part)
    return out


def format_validation_error(
    exc: Exception,
    *,
    raw_data: Any = None,
    root_model: Optional[Type[BaseModel]] = None,
    max_groups: int = 6,
    max_chars: int = 800,
) -> str:
    """Compress Pydantic ValidationError into concise, LLM-actionable field diagnostics."""
    if not isinstance(exc, ValidationError):
        return str(exc).strip()[:max_chars]

    missing_by_parent: Dict[Tuple[Any, ...], List[str]] = {}
    other_errors: List[str] = []

    for err in exc.errors():
        loc = tuple(err.get("loc") or ())
        etype = str(err.get("type") or "")
        msg = str(err.get("msg") or "invalid value")
        if etype == "missing" and loc:
            parent_loc = loc[:-1]
            missing_by_parent.setdefault(parent_loc, []).append(str(loc[-1]))
        else:
            other_errors.append(f"- {_format_loc(loc)}: {msg}")

    lines: List[str] = []
    for parent_loc, missing_fields in list(missing_by_parent.items())[:max_groups]:
        parent_str = _format_loc(parent_loc)
        uniq_missing = list(dict.fromkeys(missing_fields))
        hint = f"- {parent_str}: 缺少必填字段 [{', '.join(uniq_missing)}]"
        sub_cls = _resolve_submodel(root_model, parent_loc)
        raw_node = _resolve_raw_node(raw_data, parent_loc)
        if sub_cls is not None and isinstance(raw_node, dict):
            expected = set(sub_cls.model_fields.keys())
            unknown = sorted(set(raw_node.keys()) - expected)[:4]
            if unknown:
                hint += f"（检测到未定义字段: {', '.join(unknown)}，请改用上述 Schema 字段名）"
        lines.append(hint)

    rem_slots = max(1, max_groups - len(lines))
    for item in other_errors[:rem_slots]:
        lines.append(item)

    total_errs = len(exc.errors())
    omitted = max(0, (len(missing_by_parent) - max_groups)) + max(0, len(other_errors) - rem_slots)
    if omitted > 0:
        lines.append(f"- ...（其余 {omitted} 处同类校验错误已省略，共 {total_errs} 项）")

    text = "\n".join(lines) if lines else str(exc).splitlines()[0]
    return text[:max_chars]


@dataclass
class PartialListParseResult(Generic[T]):
    valid_items: List[T] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    invalid_count: int = 0

    @property
    def has_errors(self) -> bool:
        return self.invalid_count > 0


def parse_model_list_resilient(
    raw_items: Sequence[Any],
    model_cls: Type[T],
    *,
    field_name: str,
    max_errors: int = 5,
) -> PartialListParseResult[T]:
    """Validate each item in a sequence independently and collect compact diagnostics."""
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
                detail = format_validation_error(
                    exc, raw_data=item, root_model=model_cls, max_groups=2, max_chars=220
                ).replace("\n", "; ")
                res.errors.append(f"{field_name}[{idx}]: {detail}")
    return res
