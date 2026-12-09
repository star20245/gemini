"""Context layer: portable project rules, lightweight prior catalog, and static entry context builder."""
from .builder import AnomalySignal, ContextBuilder, EntryContext, detect_anomalies
from .catalog import (
    DictCatalog,
    DictDefinition,
    DictItem,
    MenuNode,
    RoleBinding,
    RuntimeConfigSpec,
    load_catalog,
)
from .rules import (
    ENV_NO_USER_RULES,
    ProjectRule,
    RuleCondition,
    format_rules_prompt,
    load_rules,
    match_rules,
    should_include_user_rules,
)

__all__ = [
    "AnomalySignal",
    "ContextBuilder",
    "DictCatalog",
    "DictDefinition",
    "DictItem",
    "ENV_NO_USER_RULES",
    "EntryContext",
    "MenuNode",
    "ProjectRule",
    "RoleBinding",
    "RuleCondition",
    "RuntimeConfigSpec",
    "detect_anomalies",
    "format_rules_prompt",
    "load_catalog",
    "load_rules",
    "match_rules",
    "should_include_user_rules",
]
