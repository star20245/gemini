"""Lightweight prior metadata package: DictCatalog and 4-field portable ProjectRule loader."""
from .catalog import DictCatalog, DictDefinition, DictItem, MenuNode, RoleBinding, load_catalog
from .rules import ProjectRule, RuleCondition, format_rules_prompt, load_rules, match_rules

__all__ = [
    "DictCatalog",
    "DictDefinition",
    "DictItem",
    "MenuNode",
    "ProjectRule",
    "RoleBinding",
    "RuleCondition",
    "format_rules_prompt",
    "load_catalog",
    "load_rules",
    "match_rules",
]
