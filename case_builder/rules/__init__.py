"""Minimal 4-field flat rules package."""
from .loader import (
    DEFAULT_JUDGE_MAX_CHARS,
    DEFAULT_MAX_RULES_PER_ROLE,
    DEFAULT_WRITER_MAX_CHARS,
    ENV_NO_USER_RULES,
    format_rules_prompt,
    load_rules,
    match_rules,
    should_include_user_rules,
)
from .schema import ProjectRule, RuleCondition

__all__ = [
    "DEFAULT_JUDGE_MAX_CHARS",
    "DEFAULT_MAX_RULES_PER_ROLE",
    "DEFAULT_WRITER_MAX_CHARS",
    "ENV_NO_USER_RULES",
    "ProjectRule",
    "RuleCondition",
    "format_rules_prompt",
    "load_rules",
    "match_rules",
    "should_include_user_rules",
]
