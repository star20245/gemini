"""Context layer: portable project rules, lightweight prior catalog, static PageFacts/UnitScope, and UnitProjector."""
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
    PageFacts,
    UnitScope,
)
from .progressive import UnitProjector, action_identity_key, build_action_index, normalize_action_id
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
    "IMPLICIT_DIALOG_BUTTONS",
    "MAX_ACTIVE_UI_BUTTONS",
    "MenuNode",
    "PageFacts",
    "ProjectRule",
    "RoleBinding",
    "RuleCondition",
    "SliceFormatter",
    "UnitProjector",
    "UnitScope",
    "WRITE_ENDPOINT_STEMS",
    "action_identity_key",
    "build_action_index",
    "detect_anomalies",
    "format_rules_prompt",
    "is_executable_kind",
    "is_write_slice",
    "is_xml_snippet",
    "load_catalog",
    "load_rules",
    "match_rules",
    "normalize_action_id",
    "should_include_user_rules",
]
