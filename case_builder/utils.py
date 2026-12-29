import json
import os
import posixpath
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union, get_args, get_origin

from pydantic import BaseModel, model_validator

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


def norm_rel_path(raw_path: str) -> str:
    """Normalize a relative path to forward slashes, collapsing `//`, `.`, and internal `..` without touching dotfiles."""
    s = (raw_path or "").strip().replace("\\", "/")
    if not s:
        return ""
    while s.startswith("./"):
        s = s[2:]
    if not s:
        return ""
    norm = posixpath.normpath(s)
    return "" if norm == "." else norm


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

    clean = norm_rel_path(norm).lstrip("/")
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


def render_numbered_lines(
    lines: Sequence[str],
    *,
    start_line: int = 1,
    end_line: Optional[int] = None,
    display_start_line: Optional[int] = None,
    char_budget: Optional[int] = None,
    truncation_hint: str = "... (源码已截断，可按文件补查)",
) -> Tuple[str, int, bool]:
    """
    将源码行序列渲染为 `N: <line>` 文本并按原始字符预算整行截断。
    - 字符预算按原始行文本长度 (`len(raw) + 1`) 计量，避免行号前缀提前挤占内容预算；
    - 支持通过 `display_start_line` 将子块相对行号映射为原文件绝对行号；
    - 若首行自身即超出预算，至少输出截断后的首行并标记 truncated=True。
    返回 `(rendered_text, actual_end_line, was_truncated)`。
    """
    total = len(lines)
    if total == 0:
        base_disp = display_start_line if display_start_line is not None else start_line
        return "", max(1, base_disp), False

    s = max(1, int(start_line))
    base_disp = max(1, int(display_start_line)) if display_start_line is not None else s
    if s > total:
        return "", base_disp, False
    e = min(total, max(s, int(end_line))) if end_line is not None else total

    out_lines: List[str] = []
    used_raw_chars = 0
    actual_idx = s - 1
    truncated = False

    for idx in range(s, e + 1):
        raw_line = lines[idx - 1].rstrip("\r\n")
        line_cost = len(raw_line) + (1 if out_lines else 0)
        disp_ln = base_disp + (idx - s)
        if char_budget is not None and char_budget > 0 and (used_raw_chars + line_cost) > char_budget:
            if not out_lines:
                out_lines.append(f"{disp_ln}: {raw_line[:char_budget]}")
                actual_idx = idx
            truncated = True
            break
        out_lines.append(f"{disp_ln}: {raw_line}")
        used_raw_chars += line_cost
        actual_idx = idx

    text = "\n".join(out_lines)
    if truncated and truncation_hint:
        text += f"\n{truncation_hint}"
    actual_end_disp = base_disp + (max(s, actual_idx) - s)
    return text, actual_end_disp, truncated


def clamp_budget(
    desired: int,
    *,
    hard_cap: int,
    policy_cap: Optional[int] = None,
    floor: int = 0,
) -> int:
    """Clamp a desired integer budget inside immutable outer hard/policy caps."""
    effective_cap = min(int(hard_cap), int(policy_cap)) if policy_cap is not None else int(hard_cap)
    if effective_cap <= 0:
        return 0
    return min(effective_cap, max(max(0, int(floor)), int(desired)))


def allocate_fair_budget(needs: Dict[str, int], total_cap: int) -> Dict[str, int]:
    """Max-min fair (water-filling) integer budget allocation: guarantees sum(alloc) <= total_cap."""
    if not needs:
        return {}
    cap = max(0, int(total_cap))
    if cap == 0:
        return {k: 0 for k in needs}
    ordered = sorted(
        enumerate(needs.items()),
        key=lambda item: (max(0, int(item[1][1])), item[0]),
    )
    rem = cap
    raw_alloc: Dict[str, int] = {}
    total_items = len(ordered)
    for pos, (_, (key, raw_need)) in enumerate(ordered):
        need = max(0, int(raw_need))
        share = rem // (total_items - pos)
        alloc = min(need, share)
        raw_alloc[key] = alloc
        rem -= alloc
    return {k: raw_alloc[k] for k in needs}
