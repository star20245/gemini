"""v5 Task-First Agent runtime: SourceLedger, Toolkit, Critic, SemanticVerifier, VerificationGate, AgentLoop, and stateless Task executors."""
from .critic import (
    CriticFinding,
    CriticReport,
    collect_required_render_buttons,
    run_rule_lint,
    verify_fact_ir,
    verify_rendered_srs,
    verify_test_cases,
)
from .executors import (
    TaskExecutionRuntime,
    build_task_executor,
    compute_case_budget,
    run_analyze,
    run_render_srs,
    run_testcase,
)
from .reducer import (
    assemble_final_feature_asset,
    deduplicate_tables,
    rewrite_br_refs,
    rewrite_br_refs_recursive,
    run_reduce,
)
from .gate import VerificationGate, apply_verification_tiers, compute_verification_tiers, extract_issue_signatures
from .ledger import SourceLedger
from .loop import AgentLoop, GateResult, LoopResult, extract_turn_tokens
from .tools import LocalCodeGraphToolkit, ToolRegistry, ToolResult, ToolSpec
from .verifier import RuleEvidenceItem, RuleSemanticVerdict, SemanticEvidenceVerifier, SemanticVerificationResult

__all__ = [
    "AgentLoop",
    "CriticFinding",
    "CriticReport",
    "GateResult",
    "LocalCodeGraphToolkit",
    "LoopResult",
    "RuleEvidenceItem",
    "RuleSemanticVerdict",
    "SemanticEvidenceVerifier",
    "SemanticVerificationResult",
    "SourceLedger",
    "TaskExecutionRuntime",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "VerificationGate",
    "apply_verification_tiers",
    "assemble_final_feature_asset",
    "build_task_executor",
    "collect_required_render_buttons",
    "compute_case_budget",
    "compute_verification_tiers",
    "deduplicate_tables",
    "extract_issue_signatures",
    "extract_turn_tokens",
    "rewrite_br_refs",
    "rewrite_br_refs_recursive",
    "run_analyze",
    "run_reduce",
    "run_render_srs",
    "run_rule_lint",
    "run_testcase",
    "verify_fact_ir",
    "verify_rendered_srs",
    "verify_test_cases",
]
