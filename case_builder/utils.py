import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple, TypeVar, Union, get_args, get_origin

from pydantic import BaseModel, model_validator

TModel = TypeVar("TModel", bound=BaseModel)

DEFAULT_IGNORE_DIRS = frozenset({
    "node_modules",
    ".git",
    ".codegraph",
    "target",
    "build",
    "dist",
    "__pycache__",
    ".venv",
    "venv",
    ".idea",
    ".vscode",
    "output_cases",
    "heal_reports",
})


def _unwrap_optional_type(annotation: Any) -> Any:
    origin = get_origin(annotation)
    if origin is Union:
        args = [a for a in get_args(annotation) if a is not type(None)]
        if len(args) == 1:
            return args[0]
    return annotation


def _clean_list_nones(val: list) -> list:
    out = []
    for item in val:
        if item is None:
            continue
        if isinstance(item, list):
            out.append(_clean_list_nones(item))
        else:
            out.append(item)
    return out


class LLMBaseModel(BaseModel):
    """
    面向 LLM 结构化输出的公共 Pydantic 基类：
    - 显式 None 的可选字段自动回落至声明的 default / default_factory；
    - 显式 None 的必填 str 字段归一化为空串 ""；
    - 列表字段自动剔除其中的 None 元素。
    """

    @model_validator(mode="before")
    @classmethod
    def _coerce_llm_nulls(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out: Dict[str, Any] = {}
        fields = cls.model_fields
        for k, v in data.items():
            finfo = fields.get(k)
            if v is None:
                if finfo is not None and finfo.is_required():
                    if _unwrap_optional_type(finfo.annotation) is str:
                        out[k] = ""
                # 非必填字段或无明确规则时直接跳过，让 Pydantic 回退到 default / default_factory
                elif finfo is None:
                    out[k] = None
                continue
            if isinstance(v, list) and finfo is not None:
                out[k] = _clean_list_nones(v)
            else:
                out[k] = v
        return out


def atomic_write_text(path: str, content: str, encoding: str = "utf-8", newline: Optional[str] = None) -> str:
    """线程与进程安全的原子写盘（写入同目录临时文件后 os.replace）"""
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{abs_path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp_path, "w", encoding=encoding, newline=newline) as f:
            f.write(content)
        os.replace(tmp_path, abs_path)
    except Exception:
        try:
            if os.path.isfile(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise
    return abs_path


def atomic_write_json(path: str, data: Any, indent: int = 2) -> str:
    """原子写入 JSON 文件"""
    payload = json.dumps(data, ensure_ascii=False, indent=indent)
    return atomic_write_text(path, payload)


def is_path_within(base_dir: str, target_path: str) -> bool:
    """基于 Path.resolve() + is_relative_to() 的跨平台沙箱边界判定"""
    try:
        base_res = Path(base_dir).resolve()
        targ_res = Path(target_path).resolve()
        return targ_res.is_relative_to(base_res)
    except Exception:
        return False


def safe_resolve_within(
    bases: Sequence[str],
    raw_path: str,
    require_file: bool = True,
) -> Optional[Tuple[str, str, str]]:
    """
    在允许的根目录列表中安全解析路径，防 `..` 与绝对路径越界。
    返回 `(命中的 base_dir, 规范化相对路径, 绝对路径)`，失败返回 None。
    """
    raw = (raw_path or "").strip()
    if not raw:
        return None
    norm = raw.replace("\\", "/")
    if os.path.isabs(raw):
        cand = Path(raw).resolve()
        if require_file and not cand.is_file():
            return None
        for base in bases:
            if not base:
                continue
            base_res = Path(base).resolve()
            if cand.is_relative_to(base_res):
                rel = cand.relative_to(base_res).as_posix()
                return str(base_res), rel, str(cand)
        return None

    clean = norm.lstrip("./")
    if not clean or ".." in clean.split("/"):
        return None
    for base in bases:
        if not base:
            continue
        base_res = Path(base).resolve()
        cand = (base_res / clean).resolve()
        if not cand.is_relative_to(base_res):
            continue
        if require_file and not cand.is_file():
            continue
        return str(base_res), cand.relative_to(base_res).as_posix(), str(cand)
    return None


def merge_pydantic_models(base: TModel, extra: TModel) -> TModel:
    """泛型递归合并两个同类型 Pydantic 模型（list 保序去重，标量取非空优先 base，dict 递归合并）"""
    def _merge_val(a: Any, b: Any) -> Any:
        if isinstance(a, dict) and isinstance(b, dict):
            merged: Dict[str, Any] = {}
            for k in a.keys():
                merged[k] = _merge_val(a[k], b.get(k))
            for k in b.keys():
                if k not in a:
                    merged[k] = b[k]
            return merged
        if isinstance(a, list) and isinstance(b, list):
            seen = set()
            out = []
            for x in a + b:
                if x and x not in seen:
                    seen.add(x)
                    out.append(x)
            return out
        return a if a not in (None, "") else b

    merged_dict = _merge_val(base.model_dump(), extra.model_dump())
    return type(base).model_validate(merged_dict)
