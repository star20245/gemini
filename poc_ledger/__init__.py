"""Isolated 5-stage PoC package backed by case_builder's GraphStore, LocalCodeGraphToolkit, SourceLedger & UniversalOpenAICompatibleProvider."""

from .bridge import (
    convert_to_fact_index,
    default_is_write_endpoint,
    export_fact_index_from_case_builder,
)
from .decomposer import (
    build_decompose_prompts,
    build_fallback_behavior_plan,
    decompose_behaviors,
    ensure_behavior_coverage,
)
from .gate import is_range_covered, merge_ranges, validate_ledger
from .projector import (
    build_test_scenarios,
    compute_test_target_bounds,
    render_srs_markdown,
    render_tests_markdown,
)
from .retriever import (
    ActionPullBudget,
    DemandDrivenActionRetriever,
    assemble_ledger,
    export_observed_ranges,
)
from .schema import (
    ActionEvidenceResult,
    ActionExtractionOutput,
    ActionPullTrace,
    BehaviorPlan,
    BehaviorUnit,
    EndpointEntry,
    EvidenceAnchor,
    FactIndex,
    FrontendSourceRef,
    GateFinding,
    GateReport,
    PageRuleLedger,
    RuleAtom,
    SharedContextAtom,
    ToolCallRecord,
)

__all__ = [
    "ActionEvidenceResult",
    "ActionExtractionOutput",
    "ActionPullBudget",
    "ActionPullTrace",
    "BehaviorPlan",
    "BehaviorUnit",
    "DemandDrivenActionRetriever",
    "EndpointEntry",
    "EvidenceAnchor",
    "FactIndex",
    "FrontendSourceRef",
    "GateFinding",
    "GateReport",
    "PageRuleLedger",
    "RuleAtom",
    "SharedContextAtom",
    "ToolCallRecord",
    "assemble_ledger",
    "build_decompose_prompts",
    "build_fallback_behavior_plan",
    "build_test_scenarios",
    "compute_test_target_bounds",
    "convert_to_fact_index",
    "decompose_behaviors",
    "default_is_write_endpoint",
    "ensure_behavior_coverage",
    "export_fact_index_from_case_builder",
    "export_observed_ranges",
    "is_range_covered",
    "merge_ranges",
    "render_srs_markdown",
    "render_tests_markdown",
    "validate_ledger",
]
