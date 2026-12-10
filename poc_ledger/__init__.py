"""Isolated PoC package for Rule Ledger + Demand-Driven Progressive Retrieval."""

from .bridge import (
    convert_to_fact_index,
    convert_to_spec_dict,
    default_is_write_endpoint,
    export_entries_from_case_builder,
)
from .gate import validate_ledger
from .indexer import is_thin_wrapper_method, scan_method_node
from .projector import (
    build_test_scenarios,
    compute_test_target_bounds,
    render_srs_markdown,
    render_tests_markdown,
)
from .retriever import (
    EvidencePacket,
    ProgressiveRetriever,
    RetrievalBudget,
    RetrievalTrace,
    build_extraction_prompts,
    build_patch_prompts,
    build_retrieval_plan,
    rank_endpoints_for_retrieval,
)
from .schema import (
    BehaviorUnit,
    EndpointIndex,
    EvidenceAnchor,
    FactIndex,
    GateFinding,
    GateReport,
    MethodNodeSummary,
    PageRuleLedger,
    ProbeHit,
    RuleAtom,
    SharedContextAtom,
)

__all__ = [
    "BehaviorUnit",
    "EndpointIndex",
    "EvidenceAnchor",
    "EvidencePacket",
    "FactIndex",
    "GateFinding",
    "GateReport",
    "MethodNodeSummary",
    "PageRuleLedger",
    "ProbeHit",
    "ProgressiveRetriever",
    "RetrievalBudget",
    "RetrievalTrace",
    "RuleAtom",
    "SharedContextAtom",
    "build_extraction_prompts",
    "build_patch_prompts",
    "build_retrieval_plan",
    "build_test_scenarios",
    "compute_test_target_bounds",
    "convert_to_fact_index",
    "convert_to_spec_dict",
    "default_is_write_endpoint",
    "export_entries_from_case_builder",
    "is_thin_wrapper_method",
    "rank_endpoints_for_retrieval",
    "render_srs_markdown",
    "render_tests_markdown",
    "scan_method_node",
    "validate_ledger",
]
