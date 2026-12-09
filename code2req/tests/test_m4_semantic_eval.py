"""Zero-LLM unit tests verifying the v2 frozen semantic evaluation gate (eval_v2_semantic.py)."""
from __future__ import annotations

from code2req.tests.eval_v2_semantic import (
    DEFAULT_CASES_PATH,
    OracleSemanticProvider,
    StaticVerdictProvider,
    evaluate_v2_semantic_suite,
    load_frozen_cases,
)


def test_v2_eval_suite_passes_with_oracle_for_both_cascade_and_direct():
    assert DEFAULT_CASES_PATH.is_file()
    cases = load_frozen_cases()
    assert len(cases) == 6

    oracle = OracleSemanticProvider.from_cases(cases)
    for cascade in (True, False):
        report = evaluate_v2_semantic_suite(oracle, repeats=2, cascade=cascade)
        assert report["passed"] is True, report["failures"]
        assert report["contradiction_recall"] == 1.0
        assert report["false_positives"] == 0
        assert report["hallucinated_supported"] == 0
        assert report["missing_verdicts_count"] == 0
        assert report["unobserved_spans_mismatches"] == 0
        assert report["strict_block_mismatches"] == 0
        assert len(report["per_repeat_elapsed_ms"]) == 2


def test_v2_eval_suite_catches_fn_hallucinated_supported_fp_and_flaky_second_round():
    cases = load_frozen_cases()

    # 1. All-SUPPORTED must fail both contradiction recall and UNVERIFIABLE -> SUPPORTED hallucination gate
    fn_report = evaluate_v2_semantic_suite(StaticVerdictProvider("SUPPORTED"), repeats=1)
    assert fn_report["passed"] is False
    assert fn_report["contradiction_recall"] == 0.0
    assert fn_report["hallucinated_supported"] > 0

    # 2. All-CONTRADICTED must fail false_positives gate
    fp_report = evaluate_v2_semantic_suite(
        StaticVerdictProvider("CONTRADICTED", emit_body_verdict=True), repeats=1
    )
    assert fp_report["passed"] is False
    assert fp_report["false_positives"] > 0

    # 3. Round 1 PASS + Round 2 FAIL -> top-level FAIL and per_case_repeat == 2
    exact_case = [c for c in cases if c["case_id"] == "java_boundary_exact_supported"]
    base_oracle = OracleSemanticProvider.from_cases(exact_case)

    class _FlakySecondRoundProvider(OracleSemanticProvider):
        def __init__(self) -> None:
            super().__init__(base_oracle.verdict_by_description, base_oracle.body_markers)
            self._calls = 0

        def chat_turn(self, messages, *args, **kwargs):
            self._calls += 1
            if self._calls > 1:
                return StaticVerdictProvider("CONTRADICTED").chat_turn(messages, *args, **kwargs)
            return super().chat_turn(messages, *args, **kwargs)

    flaky_report = evaluate_v2_semantic_suite(
        _FlakySecondRoundProvider(), repeats=2, cases=exact_case, cascade=False
    )
    assert flaky_report["passed"] is False
    assert flaky_report["per_case_repeat"] == 2
