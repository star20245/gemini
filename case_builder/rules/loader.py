"""Two-level flat rule loading, env/CLI isolation, and zero-noise AND matching."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import re
from typing import Dict, List, Literal, Optional, Sequence

import yaml

from .schema import ProjectRule

logger = logging.getLogger(__name__)

ENV_NO_USER_RULES = "CASEBUILDER_NO_USER_RULES"
DEFAULT_MAX_RULES_PER_ROLE = 10
DEFAULT_WRITER_MAX_CHARS = 1000
DEFAULT_JUDGE_MAX_CHARS = 800


def should_include_user_rules(include_user_rules: Optional[bool] = None) -> bool:
    """Resolve whether ~/.casebuilder/rules/*.yml should be loaded."""
    if include_user_rules is not None:
        return bool(include_user_rules)
    env_val = (os.environ.get(ENV_NO_USER_RULES) or "").strip().lower()
    return env_val not in ("1", "true", "yes", "on")


def _parse_rule_file(path: Path, *, is_shared: bool) -> List[ProjectRule]:
    if not path.is_file():
        return []
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("忽略无法解析的规则文件 %s: %s", path, exc)
        return []
    if raw is None:
        return []
    if isinstance(raw, dict) and "rules" in raw:
        raw = raw["rules"]
    if not isinstance(raw, list):
        logger.warning("规则文件格式应为 YAML 列表: %s", path)
        return []

    parsed: List[ProjectRule] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        try:
            rule = ProjectRule.model_validate(item)
        except Exception as exc:
            logger.warning("规则文件 %s 第 %d 条校验失败: %s", path, idx + 1, exc)
            continue
        rule_id = (rule.id or "").strip()
        if not rule_id:
            continue
        if is_shared and rule.when.is_empty_for_shared():
            logger.warning("共享规则 %s (%s) 缺少 ext 或 regex 条件，已跳过以防跨栈污染", rule_id, path)
            continue
        parsed.append(rule.model_copy(update={"id": rule_id, "text": (rule.text or "").strip()}))
    return parsed


def load_rules(
    project_root: Optional[str] = None,
    *,
    include_user_rules: Optional[bool] = None,
    user_rules_dir: Optional[Path] = None,
    builtin_rules_dir: Optional[Path] = None,
) -> List[ProjectRule]:
    """Load built-in, optional user-shared, and project-private rules with id override."""
    merged: Dict[str, ProjectRule] = {}

    b_dir = builtin_rules_dir if builtin_rules_dir is not None else Path(__file__).resolve().parent
    if b_dir.is_dir():
        for yml_path in sorted(b_dir.glob("*.yml")):
            for r in _parse_rule_file(yml_path, is_shared=True):
                merged[r.id] = r

    if should_include_user_rules(include_user_rules):
        u_dir = user_rules_dir if user_rules_dir is not None else (Path.home() / ".casebuilder" / "rules")
        if u_dir.is_dir():
            for yml_path in sorted(u_dir.glob("*.yml")):
                for r in _parse_rule_file(yml_path, is_shared=True):
                    merged[r.id] = r

    if project_root:
        p_file = Path(project_root) / ".casebuilder" / "rules.yml"
        for r in _parse_rule_file(p_file, is_shared=False):
            merged[r.id] = r

    return [r for r in merged.values() if r.text]


def _norm_path(p: str) -> str:
    return (p or "").replace("\\", "/").strip().lower()


def _scope_matches(scope: str, route_path: str, component_path: str, files: Sequence[str]) -> bool:
    sc = _norm_path(scope)
    if not sc or sc == "*":
        return True
    candidates = [_norm_path(route_path), _norm_path(component_path), *(_norm_path(f) for f in files if f)]
    candidates = [c for c in candidates if c]
    if not candidates:
        return False

    if sc.startswith("/"):
        sc_no_lead = sc.lstrip("/")
        for cand in candidates:
            if cand == sc or cand.startswith(sc.rstrip("/") + "/") or cand == sc_no_lead or cand.startswith(sc_no_lead.rstrip("/") + "/"):
                return True
        return False

    sc_clean = sc.strip("/")
    seg_pat = re.compile(rf"(?:^|/){re.escape(sc_clean)}(?:/|$)")
    return any(bool(seg_pat.search(cand)) for cand in candidates)


def match_rules(
    rules: Sequence[ProjectRule],
    *,
    role: Literal["writer", "judge"],
    files: Sequence[str] = (),
    source_corpus: str = "",
    route_path: str = "",
    component_path: str = "",
    max_rules: int = DEFAULT_MAX_RULES_PER_ROLE,
    max_chars: Optional[int] = None,
) -> List[ProjectRule]:
    """Filter rules for a given role using strict AND semantics and budget caps."""
    budget = max_chars if max_chars is not None else (
        DEFAULT_WRITER_MAX_CHARS if role == "writer" else DEFAULT_JUDGE_MAX_CHARS
    )
    all_files = [f for f in ([component_path] if component_path else []) + list(files) if f]
    norm_files = [_norm_path(f) for f in all_files]

    matched: List[ProjectRule] = []
    for rule in sorted((r for r in rules if r.role == role and r.text), key=lambda r: r.id):
        when = rule.when
        if when.ext:
            exts = [
                ("." + e.strip().lstrip(".")).lower()
                for e in when.ext
                if e and e.strip()
            ]
            if exts and not any(nf.endswith(ext) for nf in norm_files for ext in exts):
                continue

        if when.regex:
            try:
                if not re.search(when.regex, source_corpus or ""):
                    continue
            except re.error:
                logger.warning("规则 %s 的正则无效: %r", rule.id, when.regex)
                continue

        if not _scope_matches(when.scope, route_path, component_path, all_files):
            continue

        matched.append(rule)

    selected: List[ProjectRule] = []
    used_chars = 0
    for rule in matched[:max_rules]:
        line_len = len(rule.id) + len(rule.text) + 6
        if selected and used_chars + line_len > budget:
            break
        selected.append(rule)
        used_chars += line_len
    return selected


def format_rules_prompt(rules: Sequence[ProjectRule], *, role: Literal["writer", "judge"]) -> str:
    """Format matched rules into a concise prompt block, or return '' when empty."""
    if not rules:
        return ""
    header = (
        "【项目语义与业务规范（Writer 规则）】"
        if role == "writer"
        else "【项目裁判补充标尺（Judge 规则）】"
    )
    lines = [header]
    for r in rules:
        lines.append(f"- [{r.id}] {r.text}")
    return "\n".join(lines)
