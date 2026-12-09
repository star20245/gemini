"""Deterministic CriticReport merging, Stage-2 consolidation, and verification tier tagging."""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..model.entities import FeatureAsset
from .critic import CriticFinding, CriticReport
from .loop import LoopResult
from .semantic_verifier import SemanticVerificationResult


def ensure_critic_report(payload: Any) -> CriticReport:
    """Return a deep copy of payload if it is a CriticReport, else a structured CRITIC_NOT_RUN report."""
    if isinstance(payload, CriticReport):
        return payload.model_copy(deep=True)
    return CriticReport(
        passed=False,
        memory_safe=False,
        issues=["未执行校验"],
        findings=[
            CriticFinding(
                code="CRITIC_NOT_RUN",
                severity="ISSUE",
                stage="STAGE1_SRS",
                message="未执行校验",
                blocks_memory=True,
            )
        ],
    )


def merge_findings(rep: CriticReport, new_findings: Sequence[CriticFinding]) -> None:
    """Merge findings into rep in-place with (code, severity, stage, message) deduplication."""
    if not new_findings:
        return
    existing = {(f.code, f.severity, f.stage, f.message) for f in rep.findings}
    added_issues = 0
    for f in new_findings:
        key = (f.code, f.severity, f.stage, f.message)
        if key in existing:
            continue
        existing.add(key)
        rep.findings.append(f)
        if f.severity == "ISSUE":
            rep.issues.append(f.message)
            added_issues += 1
        elif f.severity == "WARNING":
            rep.warnings.append(f.message)
    rep.passed = len(rep.issues) == 0
    rep.memory_safe = rep.passed and not any(f.blocks_memory for f in rep.findings)
    if added_issues:
        rep.grounding_score = round(max(0.0, rep.grounding_score - 0.15 * added_issues), 2)


# 保留原注解类型签名，满足 test_p0_p1_architecture_fixes.py 的 typing.get_type_hints(_merge_findings)
def _merge_findings(rep: CriticReport, new_findings: List[CriticFinding]) -> None:
    merge_findings(rep, new_findings)


def apply_verification_tiers(
    asset: FeatureAsset,
    sem_res: Optional[SemanticVerificationResult],
) -> None:
    """Tag each business rule's verification_tier (EXECUTED / INFERRED / SEMANTIC / ANCHOR)."""
    supported = {
        (v.rule_id or "").strip().upper()
        for v in (sem_res.verdicts if sem_res else [])
        if v.verdict == "SUPPORTED"
    }
    for idx, rule in enumerate(asset.business_rules, 1):
        if rule.verification_tier == "EXECUTED":
            continue
        atxt = (rule.code_anchor or "").strip()
        rid_u = (rule.rule_id or f"BR_{idx:03d}").strip().upper()
        if "契约推演" in atxt or (not atxt and rule.anchor is None):
            rule.verification_tier = "INFERRED"
        elif rid_u in supported:
            rule.verification_tier = "SEMANTIC"
        else:
            rule.verification_tier = "ANCHOR"


def merge_stage2_outcome(
    critic: CriticReport,
    asset: FeatureAsset,
    history: List[Dict[str, Any]],
    s2_res: Optional[LoopResult],
    *,
    stage1_steps: int,
    post_speculative_patched: bool,
) -> Tuple[CriticReport, str]:
    """Consolidate Stage-2 test cases, errors, and Critic findings into Stage-1 report without clobbering Stage-1 metadata."""
    merged = critic.model_copy(deep=True)
    stage2_error = ""
    if s2_res is None:
        return merged, stage2_error

    history.extend(s2_res.gate_history)
    if s2_res.output is not None and getattr(s2_res.output, "test_cases", None) and not asset.test_cases:
        asset.test_cases = list(s2_res.output.test_cases)

    if s2_res.error_message or s2_res.output is None:
        stage2_error = s2_res.error_message or "Stage 2 未产出合法测试用例 JSON"
        err_issue = f"Stage 2 测试用例生成异常: {stage2_error}"
        err_finding = CriticFinding(
            code="STAGE2_GENERATION_ERROR",
            severity="ISSUE",
            stage="STAGE2_CASES",
            blocks_memory=True,
            message=err_issue,
        )
        merge_findings(merged, [err_finding])
        history.append(
            {
                "turn": stage1_steps,
                "stage": "STAGE2_CASES",
                "attempt": s2_res.steps_taken or 1,
                "passed": False,
                "grounding_score": merged.grounding_score,
                "issues": [err_issue],
                "warnings": [],
                "findings": [
                    {
                        "code": "STAGE2_GENERATION_ERROR",
                        "severity": "ISSUE",
                        "stage": "STAGE2_CASES",
                        "message": err_issue,
                    }
                ],
            }
        )
    elif not post_speculative_patched and merged.passed and s2_res.gate_result and isinstance(s2_res.gate_result.payload, CriticReport):
        s2_rep = s2_res.gate_result.payload
        if not s2_rep.passed:
            incoming = list(s2_rep.findings)
            if not incoming and s2_rep.issues:
                incoming = [
                    CriticFinding(
                        code="STAGE2_CASES_ISSUE",
                        severity="ISSUE",
                        stage="STAGE2_CASES",
                        message=iss,
                    )
                    for iss in s2_rep.issues
                ]
            merge_findings(merged, incoming)
        elif s2_rep.warnings:
            merge_findings(merged, [f for f in s2_rep.findings if f.severity == "WARNING"])

    return merged, stage2_error
