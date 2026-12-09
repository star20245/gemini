"""Doctor layer: unified zero-LLM pre-audit, golden suite, post-run health, and A/B/C learner."""
from __future__ import annotations

from .doctor import (
    LearnCluster,
    LearnReport,
    analyze_run_log,
    compare_post_reports,
    format_console_health_line,
    format_post_markdown,
    run_golden_suite,
    run_learn,
    run_post_analyze,
    run_pre_audit,
    summarize_semantic_health,
    write_post_reports,
)

__all__ = [
    "LearnCluster",
    "LearnReport",
    "analyze_run_log",
    "compare_post_reports",
    "format_console_health_line",
    "format_post_markdown",
    "run_golden_suite",
    "run_learn",
    "run_post_analyze",
    "run_pre_audit",
    "summarize_semantic_health",
    "write_post_reports",
]
