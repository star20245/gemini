from case_builder.agent.critic import CriticFinding, CriticReport
from case_builder.agent.investigation_session import InvestigationSession, asset_stage2_signature
from case_builder.agent.loop import LoopResult
from case_builder.agent.report_merger import ensure_critic_report, merge_findings
from case_builder.agent.semantic_verifier import RuleSemanticVerdict, SemanticVerificationResult
from case_builder.model.entities import (
    BusinessRuleEntity,
    FeatureAsset,
    FeaturePatchOutput,
    Stage1BusinessRuleEntity,
    Stage1SrsOutput,
    TestCaseEntity,
)


def _sample_asset() -> FeatureAsset:
    return FeatureAsset(
        feature_name="演示功能",
        menu_path="/demo",
        api_endpoint="POST /demo/save",
        business_rules=[
            BusinessRuleEntity(
                rule_id="BR_001",
                rule_type="VALIDATION",
                tier="BACKEND_SERVICE",
                code_anchor="Demo.java:10-20",
                description="名称不能为空",
            )
        ],
        test_cases=[
            TestCaseEntity(
                case_id="TC_001",
                type="POSITIVE",
                title="正常保存",
                pre_condition="已登录",
                input_and_steps="输入名称并保存",
                expected_ui="提示成功",
                expected_db="新增记录",
            )
        ],
    )


def test_ensure_critic_report_returns_structured_not_run_and_deep_copy():
    not_run = ensure_critic_report(None)
    assert not_run.passed is False
    assert not_run.memory_safe is False
    assert [f.code for f in not_run.findings] == ["CRITIC_NOT_RUN"]

    not_run_other = ensure_critic_report({"passed": True})
    assert [f.code for f in not_run_other.findings] == ["CRITIC_NOT_RUN"]

    orig = CriticReport(
        passed=True,
        memory_safe=True,
        grounding_score=0.9,
        warnings=["w1"],
        findings=[CriticFinding(code="W1", severity="WARNING", stage="STAGE1_SRS", message="w1")],
    )
    copied = ensure_critic_report(orig)
    assert copied == orig
    copied.warnings.append("w2")
    copied.findings.append(CriticFinding(code="W2", severity="WARNING", stage="STAGE1_SRS", message="w2"))
    assert orig.warnings == ["w1"]
    assert len(orig.findings) == 1


def test_merge_findings_deduplicates_and_recalculates_score_and_memory_safe():
    rep = CriticReport(passed=True, memory_safe=True, grounding_score=1.0)
    f_issue = CriticFinding(code="E1", severity="ISSUE", stage="STAGE1_SRS", message="bad rule", blocks_memory=True)
    f_warn = CriticFinding(code="W1", severity="WARNING", stage="STAGE1_SRS", message="minor warn")

    merge_findings(rep, [f_issue, f_issue, f_warn, f_warn])
    assert rep.issues == ["bad rule"]
    assert rep.warnings == ["minor warn"]
    assert len(rep.findings) == 2
    assert rep.passed is False
    assert rep.memory_safe is False
    assert rep.grounding_score == 0.85

    merge_findings(rep, [f_issue])
    assert rep.issues == ["bad rule"]
    assert rep.grounding_score == 0.85


def test_investigation_session_invalidates_stale_speculative_stage2():
    asset = _sample_asset()
    session = InvestigationSession(asset=asset)
    sig = asset_stage2_signature(asset)
    s2_res = LoopResult(output=None, steps_taken=1)
    session.record_speculative_stage2(s2_res, True, sig, asset)

    assert session.invalidate_speculative_stage2_if_stale(asset) is False
    assert session.speculative_s2_res is s2_res

    prev_out = Stage1SrsOutput.from_feature_asset(asset)
    patch = FeaturePatchOutput(
        upsert_business_rules=[
            Stage1BusinessRuleEntity(
                rule_id="BR_001",
                rule_type="VALIDATION",
                tier="BACKEND_SERVICE",
                code_anchor="Demo.java:10-25",
                description="名称不能为空且长度不超过50",
            )
        ]
    )
    session.apply_patch(prev_out, patch, Stage1SrsOutput)
    assert session.post_speculative_patched is True
    assert session.asset is not None
    assert session.invalidate_speculative_stage2_if_stale(session.asset) is True
    assert session.speculative_s2_res is None
    assert session.speculative_s2_shared is None
    assert session.stage2_invalidated is True
    assert session.stage2_invalidation_reason == "stage1_asset_changed_after_speculative_s2"
    assert session.asset.test_cases == []


def test_investigation_session_caps_rejected_samples_at_three():
    asset = _sample_asset()
    session = InvestigationSession(asset=asset)
    rep = CriticReport(
        passed=False,
        issues=["contradicted"],
        findings=[
            CriticFinding(
                code="SEMANTIC_CONTRADICTION",
                severity="ISSUE",
                stage="STAGE1_SRS",
                message="contradicted",
            )
        ],
    )
    sem_res = SemanticVerificationResult(
        verdicts=[
            RuleSemanticVerdict(rule_id="SRS_BODY", verdict="CONTRADICTED", evidence_quote="q0", reason="r0"),
            RuleSemanticVerdict(rule_id="BR_001", verdict="CONTRADICTED", evidence_quote="q1", reason="r1"),
            RuleSemanticVerdict(rule_id="BR_002", verdict="CONTRADICTED", evidence_quote="q2", reason="r2"),
            RuleSemanticVerdict(rule_id="BR_003", verdict="CONTRADICTED", evidence_quote="q3", reason="r3"),
        ]
    )
    session.record_gate_snapshot(asset, rep, sem_res, has_sem_issue=True)
    assert len(session.rejected_samples) == 3
    assert session.rejected_samples[0]["rule_claim"] == "[SRS_BODY]"
    assert session.rejected_samples[1]["rule_claim"] == "名称不能为空"
    assert session.rejected_samples[2]["rule_id"] == "BR_002"
