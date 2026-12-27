"""Strictly read-only empirical verification gate combining Tier-1 Critic and Tier-2 SemanticEvidenceVerifier (pure v5)."""
from __future__ import annotations

import re
from typing import Dict, List, Literal, Optional, Sequence, Set, Tuple

from ..budget import ModelBudgetProfile, truncate_to_token_budget
from ..context.rules import ProjectRule
from ..entities import FeatureAsset
from ..llm.provider import IModelProvider
from ..tasks import AnalyzePayload, TaskAction
from ..workspace import BackendSlice
from .critic import CriticFinding, find_missing_ui_actions, verify_asset, verify_test_cases
from .ledger import SourceLedger
from .loop import GateResult
from .verifier import SemanticEvidenceVerifier, SemanticVerificationResult

CODE_DISCOVERY_CODES = frozenset({
    "UNOBSERVED_ANCHOR",
    "ANCHOR_LINE_UNOBSERVED",
    "ANCHOR_LINE_OUT_OF_RANGE",
    "MISSING_SOURCE_ANCHOR",
    "EMPTY_RULES",
})

_SIG_TOKEN_RE = re.compile(r"`([^`]+)`|「([^」]+)」|\b(BR_\d+)\b")


def extract_issue_signatures(findings: Sequence[CriticFinding]) -> Tuple[str, ...]:
    """Derive deterministic normalized `(code, anchor_or_button)` signatures for No-Progress Early Stop."""
    sigs: Set[str] = set()
    for f in findings:
        if f.severity != "ISSUE":
            continue
        msg = (f.message or "").strip()
        tokens = [next((g for g in m.groups() if g), "").strip() for m in _SIG_TOKEN_RE.finditer(msg)]
        target = "|".join(dict.fromkeys(t for t in tokens if t))[:96] if tokens else re.sub(r"\s+", " ", msg)[:64]
        sigs.add(f"{f.code}:{target}")
    return tuple(sorted(sigs))


def compute_verification_tiers(
    asset: FeatureAsset,
    sem: Optional[SemanticVerificationResult],
) -> Dict[str, Literal["ANCHOR", "SEMANTIC", "INFERRED"]]:
    """Purely compute per-rule verification tiers without mutating `asset`."""
    verdict_map = {(v.rule_id or "").strip().upper(): v.verdict for v in (sem.verdicts if sem else ())}
    tiers: Dict[str, Literal["ANCHOR", "SEMANTIC", "INFERRED"]] = {}
    for idx, rule in enumerate(asset.business_rules, 1):
        rid = (rule.rule_id or f"BR_{idx:03d}").strip().upper()
        if (rule.anchor and rule.anchor.grounding == "inferred") or "契约推演" in (rule.code_anchor or ""):
            tiers[rid] = "INFERRED"
        elif verdict_map.get(rid) == "SUPPORTED":
            tiers[rid] = "SEMANTIC"
        else:
            tiers[rid] = "ANCHOR"
    return tiers


def apply_verification_tiers(asset: FeatureAsset, sem: Optional[SemanticVerificationResult]) -> None:
    """Apply computed verification tiers onto `asset.business_rules` in place."""
    tiers = compute_verification_tiers(asset, sem)
    for idx, rule in enumerate(asset.business_rules, 1):
        rid = (rule.rule_id or f"BR_{idx:03d}").strip().upper()
        rule.verification_tier = tiers.get(rid, "ANCHOR")


def _has_unread_missing_button_source(
    asset: FeatureAsset,
    actions: Sequence[TaskAction],
    ledger: SourceLedger,
) -> bool:
    """Return True when any missing local UI button points to a `(file, line)` not yet observed in `ledger`."""
    for act in find_missing_ui_actions(asset, actions):
        if act.origin != "local" or not act.file or act.line <= 0:
            continue
        matched = ledger.match(act.file)
        if matched is None:
            return True
        obs_ok, _ = ledger.is_range_observed(matched, act.line, act.line)
        if not obs_ok:
            return True
    return False


class VerificationGate:
    """Strictly read-only empirical gate coordinating Tier-1 Critic and Tier-2 SemanticEvidenceVerifier."""

    def __init__(
        self,
        verifier_provider: Optional[IModelProvider],
        *,
        semantic_critic: str = "strict",
        include_user_rules: Optional[bool] = None,
        loaded_rules: Optional[Sequence[ProjectRule]] = None,
        budget_profile: Optional[ModelBudgetProfile] = None,
    ) -> None:
        self.verifier_provider = verifier_provider
        norm_sem = (semantic_critic or "strict").strip().lower()
        self.semantic_critic = norm_sem if norm_sem in ("strict", "warn", "off") else "strict"
        self.include_user_rules = include_user_rules
        self.loaded_rules = list(loaded_rules) if loaded_rules is not None else None
        self.budget_profile = budget_profile

    def evaluate_srs(
        self,
        asset: FeatureAsset,
        payload: AnalyzePayload,
        ledger: SourceLedger,
        *,
        turn_no: int,
        slices: Sequence[BackendSlice] = (),
        unresolved_dict_codes: Sequence[str] = (),
        known_roles: Sequence[str] = (),
        source_corpus: str = "",
        previous_sem: Optional[SemanticVerificationResult] = None,
        changed_rule_ids: Optional[Set[str]] = None,
        recheck_body: bool = True,
        loaded_rules: Optional[Sequence[ProjectRule]] = None,
    ) -> Tuple[GateResult, Optional[SemanticVerificationResult]]:
        """Evaluate Stage-1 SRS draft against Tier-1 Critic and Tier-2 SemanticVerifier (never mutates `asset`)."""
        rep = verify_asset(
            asset,
            ledger,
            payload=payload,
            slices=slices,
            unresolved_dict_codes=unresolved_dict_codes,
            known_roles=known_roles,
            source_corpus=source_corpus,
            require_test_cases=False,
        )
        sem: Optional[SemanticVerificationResult] = None
        if rep.passed and self.semantic_critic != "off":
            eff_rules = loaded_rules if loaded_rules is not None else self.loaded_rules
            comp_path = payload.primary_file or (payload.files[0].path if payload.files else "")
            sem = SemanticEvidenceVerifier.verify(
                asset,
                ledger,
                self.verifier_provider,
                mode=self.semantic_critic,
                rules=eff_rules,
                route_path=payload.entry_ref,
                component_path=comp_path,
                include_user_rules=self.include_user_rules,
                previous_result=previous_sem,
                changed_rule_ids=changed_rule_ids,
                recheck_body=recheck_body,
                budget_profile=self.budget_profile,
            )
            rep.merge(sem.findings)

        active_sem = sem if sem is not None else previous_sem
        rec = {
            "turn": turn_no,
            "stage": "STAGE1_SRS",
            "passed": rep.passed,
            "grounding_score": rep.grounding_score,
            "semantic_verified_ratio": active_sem.verified_ratio if active_sem else None,
            "issues": list(rep.issues),
            "warnings": list(rep.warnings),
            "findings": [f.model_dump() for f in rep.findings],
        }
        if rep.passed:
            return GateResult(passed=True, record=rec, payload=rep), active_sem

        has_code_gap = any(f.severity == "ISSUE" and f.code in CODE_DISCOVERY_CODES for f in rep.findings)
        if not has_code_gap and any(f.severity == "ISSUE" and f.code == "MISSING_UI_BUTTON" for f in rep.findings):
            has_code_gap = _has_unread_missing_button_source(asset, payload.mandatory_actions, ledger)
        has_sem_issue = any(
            f.severity == "ISSUE" and f.code in ("SEMANTIC_CONTRADICTION", "SEMANTIC_BODY_CONTRADICTION")
            for f in rep.findings
        )
        retry_kind: Literal["evidence", "semantic", "default"] = "semantic" if has_sem_issue else "evidence"
        need_tools = bool(has_code_gap or (has_sem_issue and not (sem and sem.contradicted_excerpts)))

        fb = "### [Critic 门禁驳回 - 请修正以下问题]\n" + "\n".join(f"- {iss}" for iss in rep.issues)
        if sem and sem.contradicted_excerpts:
            fb += (
                "\n\n#### [盲审器核对到的磁盘源码原文（可直接据此修正，无需重复读取）]\n"
                + "\n".join(list(sem.contradicted_excerpts.values())[:3])
            )
        if sem and sem.unverifiable_clauses:
            fb += (
                "\n\n#### [未证实子句缺口]\n"
                + "\n".join(f"- {k}: {'; '.join(v)}" for k, v in list(sem.unverifiable_clauses.items())[:5])
            )
        if asset.business_rules:
            if need_tools:
                fb += (
                    "\n\n【补查后增量修正】请先调用工具补齐缺失文件/行号源码（尽量单轮并行批量调用），"
                    "然后仅返回需要修改或删除的局部补丁 JSON（upsert_business_rules / remove_rule_ids / upsert_sub_use_cases）。"
                )
            else:
                fb += (
                    "\n\n【增量修正模式】请只返回需要修改或删除的局部补丁 JSON"
                    "（upsert_business_rules / remove_rule_ids / upsert_sub_use_cases），严禁重复输出未改动的条目。"
                )

        if self.budget_profile is not None:
            fb, _ = truncate_to_token_budget(
                fb,
                self.budget_profile.repair_feedback_tokens,
                truncation_hint="\n... (门禁回灌已按 repair_feedback_tokens 预算裁剪)",
            )

        return (
            GateResult(
                passed=False,
                feedback=fb,
                allow_tools=need_tools,
                retry_kind=retry_kind,
                record=rec,
                payload=rep,
                issue_signatures=extract_issue_signatures(rep.findings),
            ),
            active_sem,
        )

    @staticmethod
    def evaluate_cases(asset: FeatureAsset) -> List[CriticFinding]:
        """Strictly read-only Stage-2 test case gate returning only STAGE2_CASES ISSUE findings."""
        return verify_test_cases(asset)
