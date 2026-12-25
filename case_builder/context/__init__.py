"""Context layer: portable project rules, lightweight prior catalog, and static entry context builder."""
from .builder import ContextBuilder, detect_anomalies
from .catalog import (
    DictCatalog,
    DictDefinition,
    DictItem,
    MenuNode,
    RoleBinding,
    load_catalog,
)
from .formatter import (
    SliceFormatter,
    is_executable_kind,
    is_write_slice,
    is_xml_snippet,
)
from .models import (
    IMPLICIT_DIALOG_BUTTONS,
    MAX_ACTIVE_UI_BUTTONS,
    WRITE_ENDPOINT_STEMS,
    AnomalySignal,
    EntryContext,
)
from .progressive import ProgressiveProjector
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
    "IMPLICIT_DIALOG_BUTTONS",
    "MAX_ACTIVE_UI_BUTTONS",
    "MenuNode",
    "ProgressiveProjector",
    "ProjectRule",
    "RoleBinding",
    "RuleCondition",
    "SliceFormatter",
    "WRITE_ENDPOINT_STEMS",
    "detect_anomalies",
    "format_rules_prompt",
    "is_executable_kind",
    "is_write_slice",
    "is_xml_snippet",
    "load_catalog",
    "load_rules",
    "match_rules",
    "should_include_user_rules",
]
