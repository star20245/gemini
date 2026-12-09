"""离线冻结的 Tier-2 语义盲审回归单测（零 LLM 调用）。"""
import tempfile
import unittest
from pathlib import Path

from case_builder.agent.critic import EvidenceContext, ObservedSourceIndex
from case_builder.agent.semantic_verifier import SemanticEvidenceVerifier
from case_builder.model.entities import FeatureAsset
from case_builder.tests.semantic_fixtures.eval_semantic_suite import (
    DEFAULT_CASES_PATH,
    OracleSemanticProvider,
    StaticVerdictProvider,
    evaluate_semantic_suite,
    load_frozen_cases,
)

EXPECTED_CASE_IDS = {
    "java_boundary_gt_flip",
    "java_boundary_exact_supported",
    "ts_logic_negation_flip",
    "java_srs_body_contradiction",
    "rust_unverifiable_missing_span",
    "go_multi_rule_mixed",
}


def _write_case_sources(case, workdir):
    root = Path(workdir)
    for rel_path, source_text in case["source_files"].items():
        target = root / str(rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(source_text), encoding="utf-8")


class TestSemanticFrozenSuite(unittest.TestCase):
    def test_frozen_cases_schema_excerpts_and_unobserved_spans(self):
        self.assertTrue(DEFAULT_CASES_PATH.is_file())
        cases = load_frozen_cases()
        self.assertEqual(len(cases), 6)
        self.assertEqual({case["case_id"] for case in cases}, EXPECTED_CASE_IDS)
        self.assertEqual(len({case["category"] for case in cases}), 6)

        saw_unobserved_case = False
        for case in cases:
            with self.subTest(case_id=case["case_id"]):
                asset = FeatureAsset.model_validate(case["asset"])
                self.assertTrue(asset.business_rules)

                expected_rules = case["expected"]["rule_verdicts"]
                self.assertEqual(
                    {str(rule.rule_id) for rule in asset.business_rules},
                    set(expected_rules),
                )
                for verdict in expected_rules.values():
                    self.assertIn(verdict, {"SUPPORTED", "CONTRADICTED", "UNVERIFIABLE"})

                with tempfile.TemporaryDirectory(prefix="semantic_fixture_") as tmp:
                    _write_case_sources(case, tmp)
                    ctx = EvidenceContext(
                        observed_files=set(case["observed_files"]),
                        require_test_cases=False,
                        project_root=tmp,
                    )
                    items = SemanticEvidenceVerifier.extract_items(asset, ctx)
                    items_by_rule = {item.rule_id: item for item in items}

                    for rule_id in expected_rules:
                        self.assertIn(rule_id, items_by_rule)
                        excerpt = items_by_rule[rule_id].code_excerpt
                        self.assertTrue(excerpt.strip(), f"{rule_id} 未抽出源码片段")
                        # 片段必须包含真实带行号的源码行（而非空壳锚点）。
                        self.assertRegex(excerpt, r"(?m)^\s*\d+:\s")

                    if case["expected"]["expect_unobserved_spans"]:
                        saw_unobserved_case = True
                        sources = ObservedSourceIndex(ctx)
                        spans = SemanticEvidenceVerifier._compute_task_unobserved_spans(sources, items)
                        self.assertTrue(spans, f"{case['case_id']} 未产出 unobserved_spans")
                        self.assertTrue(
                            any("unobserved:" in span and "(none)" not in span for span in spans),
                            f"{case['case_id']} 未包含真实未观察区间: {spans}",
                        )

        self.assertTrue(saw_unobserved_case, "冻结集必须覆盖 unobserved_spans 用例")

    def test_eval_suite_passes_with_oracle_and_catches_fn_and_fp(self):
        cases = load_frozen_cases()

        verdict_by_description = {}
        body_markers = []
        for case in cases:
            expected_rules = case["expected"]["rule_verdicts"]
            for rule in case["asset"]["business_rules"]:
                rule_id = str(rule.get("rule_id", ""))
                if rule_id in expected_rules:
                    verdict_by_description[rule["description"]] = expected_rules[rule_id]
            if case["expected"]["expect_srs_body_contradiction"]:
                for use_case in case["asset"].get("sub_use_cases", []):
                    marker = use_case.get("case_business_rules", "")
                    if marker:
                        body_markers.append(marker)

        oracle = OracleSemanticProvider(verdict_by_description, body_markers)
        report = evaluate_semantic_suite(oracle, repeats=2)
        self.assertTrue(report["passed"], report["failures"])
        self.assertEqual(report["contradiction_recall"], 1.0)
        self.assertEqual(report["false_positives"], 0)
        self.assertEqual(report["strict_block_mismatches"], 0)
        self.assertGreater(report["expected_contradictions"], 0)
        self.assertEqual(len(report["per_repeat_elapsed_ms"]), 2)
        self.assertEqual(report["repeats"], 2)

        # (b) 全返 SUPPORTED：门禁必须拦住“假阴性漏拦”以及“UNVERIFIABLE -> SUPPORTED 幻觉放行”。
        false_negative_report = evaluate_semantic_suite(StaticVerdictProvider("SUPPORTED"), repeats=1)
        self.assertFalse(false_negative_report["passed"])
        self.assertEqual(false_negative_report["contradiction_recall"], 0.0)
        self.assertGreater(false_negative_report["hallucinated_supported"], 0)

        # (c) 全返 CONTRADICTED：门禁必须拦住“误杀”。
        false_positive_report = evaluate_semantic_suite(
            StaticVerdictProvider("CONTRADICTED", emit_body_verdict=True),
            repeats=1,
        )
        self.assertFalse(false_positive_report["passed"])
        self.assertGreater(false_positive_report["false_positives"], 0)

        # (d) 第 1 轮通过、第 2 轮失败时，per_case 优先展示第 2 轮失败明细。
        exact_supported_case = [c for c in cases if c["case_id"] == "java_boundary_exact_supported"]

        class FlakySecondRoundOracle(OracleSemanticProvider):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._calls = 0

            def chat_turn(self, messages, *args, **kwargs):
                self._calls += 1
                if self._calls > 1:
                    return StaticVerdictProvider("CONTRADICTED").chat_turn(messages, *args, **kwargs)
                return super().chat_turn(messages, *args, **kwargs)

        flaky_report = evaluate_semantic_suite(
            FlakySecondRoundOracle(verdict_by_description, body_markers),
            repeats=2,
            cases=exact_supported_case,
        )
        self.assertFalse(flaky_report["passed"])
        self.assertEqual(flaky_report["per_case_repeat"], 2)


if __name__ == "__main__":
    unittest.main()
