"""v2 Tier-2 SemanticJudge frozen regression suite evaluator (reuses case_builder frozen cases.json).

Library usage (for zero-LLM unit tests)::

    from code2req.tests.eval_v2_semantic import (
        DEFAULT_CASES_PATH,
        OracleSemanticProvider,
        StaticVerdictProvider,
        evaluate_v2_semantic_suite,
        load_frozen_cases,
    )

CLI usage (reads CODE2REQ_LLM_* / CODEGRAPH_LLM_* / OPENAI_* env vars by default)::

    python code2req/tests/eval_v2_semantic.py --repeats 3
    python code2req/tests/eval_v2_semantic.py \\
        --base-url http://127.0.0.1:8000/v1 --model my-model --api-key sk-xxx \\
        --mode strict --json-out v2_semantic_eval.json

Hard gate criteria (necessary and sufficient for ``report["passed"] == True``):
1. ``contradiction_recall == 1.0`` (rule-level + SRS_BODY contradictions);
2. ``false_positives == 0`` (expected SUPPORTED / UNVERIFIABLE not judged CONTRADICTED);
3. ``hallucinated_supported == 0`` (expected UNVERIFIABLE not hallucinated as SUPPORTED);
4. ``missing_verdicts_count == 0`` (every expected rule_id has a verdict);
5. ``unobserved_spans_mismatches == 0`` and ``strict_block_mismatches == 0``.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

if __package__ in (None, ""):
    _REPO_ROOT = Path(__file__).resolve().parents[2]
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))

from code2req.deliver.schema import FeatureAsset  # noqa: E402
from code2req.runtime.llm import (  # noqa: E402
    IModelProvider,
    OpenAICompatibleProvider,
    TurnResponse,
    record_llm_timings,
    summarize_llm_timings,
)
from code2req.verify.critic import EvidenceContext, ObservedSourceIndex  # noqa: E402
from code2req.verify.judge import SemanticJudge  # noqa: E402

DEFAULT_CASES_PATH = (
    Path(__file__).resolve().parents[2]
    / "case_builder"
    / "tests"
    / "semantic_fixtures"
    / "cases.json"
)
DEFAULT_REPEATS = 3
VALID_VERDICTS = frozenset({"SUPPORTED", "CONTRADICTED", "UNVERIFIABLE"})
_REQUIRED_CASE_KEYS = ("case_id", "category", "source_files", "observed_files", "asset", "expected")


# ---------------------------------------------------------------------------
# Frozen Case Loader
# ---------------------------------------------------------------------------

def load_frozen_cases(path: Optional[Any] = None) -> List[Dict[str, Any]]:
    """Load and minimally validate the frozen multi-language semantic test cases."""
    cases_path = Path(path) if path is not None else DEFAULT_CASES_PATH
    if not cases_path.is_file():
        raise FileNotFoundError(f"冻结用例文件不存在: {cases_path}")
    raw = json.loads(cases_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"冻结用例必须是非空 JSON 列表: {cases_path}")

    seen_ids: set[str] = set()
    cases: List[Dict[str, Any]] = []
    for idx, case in enumerate(raw):
        if not isinstance(case, dict):
            raise ValueError(f"冻结用例[{idx}] 必须是 JSON 对象")
        missing = [k for k in _REQUIRED_CASE_KEYS if k not in case]
        if missing:
            raise ValueError(f"冻结用例[{idx}] 缺少字段: {', '.join(missing)}")
        cid = str(case["case_id"]).strip()
        if not cid or cid in seen_ids:
            raise ValueError(f"冻结用例 case_id 非法或重复: {cid!r}")
        seen_ids.add(cid)
        expected = case["expected"]
        if not isinstance(expected, dict) or not isinstance(expected.get("rule_verdicts"), dict) or not expected["rule_verdicts"]:
            raise ValueError(f"{cid}: expected.rule_verdicts 必须是非空对象")
        for rid, verdict in expected["rule_verdicts"].items():
            if verdict not in VALID_VERDICTS:
                raise ValueError(f"{cid}: 规则 {rid} 预期裁决非法: {verdict}")
        cases.append(case)
    return cases


# ---------------------------------------------------------------------------
# Deterministic Providers (for Offline Zero-LLM Gate Verification)
# ---------------------------------------------------------------------------

def _last_user_payload(messages: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    for msg in reversed(list(messages or [])):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, dict):
            return dict(content)
        try:
            payload = json.loads(content or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict):
            return payload
    return {}


def _first_numbered_line(excerpt: str) -> str:
    for ln in (excerpt or "").splitlines():
        m = re.match(r"^\s*\d+:\s?(.*)$", ln)
        if m and m.group(1).strip():
            return m.group(1).strip()
    return ""


class OracleSemanticProvider(IModelProvider):
    """Zero-LLM deterministic Oracle mapping rule descriptions to frozen expected verdicts."""

    def __init__(
        self,
        verdict_by_description: Dict[str, str],
        body_markers: Optional[Sequence[str]] = None,
    ) -> None:
        self.verdict_by_description = {
            str(desc).strip(): verdict
            for desc, verdict in (verdict_by_description or {}).items()
            if str(desc).strip()
        }
        for verdict in self.verdict_by_description.values():
            if verdict not in VALID_VERDICTS:
                raise ValueError(f"Oracle 预期裁决非法: {verdict}")
        self.body_markers = [str(m).strip() for m in (body_markers or ()) if str(m).strip()]

    @classmethod
    def from_cases(cls, cases: Sequence[Dict[str, Any]]) -> "OracleSemanticProvider":
        verdict_map: Dict[str, str] = {}
        markers: List[str] = []
        for case in cases:
            exp_rules = case["expected"]["rule_verdicts"]
            for rule in case["asset"].get("business_rules") or []:
                rid = str(rule.get("rule_id") or "")
                if rid in exp_rules:
                    verdict_map[str(rule.get("description") or "")] = str(exp_rules[rid])
            if case["expected"].get("expect_srs_body_contradiction"):
                for uc in case["asset"].get("sub_use_cases") or []:
                    marker = str(uc.get("case_business_rules") or "").strip()
                    if marker:
                        markers.append(marker)
        return cls(verdict_map, markers)

    def _lookup(self, description: str) -> str:
        desc = (description or "").strip()
        if desc in self.verdict_by_description:
            return self.verdict_by_description[desc]
        for key, verdict in self.verdict_by_description.items():
            if key in desc or desc in key:
                return verdict
        return "UNVERIFIABLE"

    def chat_turn(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[str] = None,
        temperature: float = 0.0,
        max_tokens: int = 16384,
        reasoning_effort: Optional[str] = None,
        *,
        response_schema: Optional[Any] = None,
    ) -> TurnResponse:
        payload = _last_user_payload(messages)
        verdicts: List[Dict[str, Any]] = []
        for rule in payload.get("rules") or []:
            if not isinstance(rule, dict):
                continue
            rid = str(rule.get("rule_id") or "")
            vd = self._lookup(str(rule.get("description") or ""))
            item: Dict[str, Any] = {
                "rule_id": rid,
                "verdict": vd,
                "reason": f"Oracle 冻结预期: {vd}",
                "evidence_quote": _first_numbered_line(str(rule.get("code_excerpt") or "")) if vd == "CONTRADICTED" else "",
                "unsupported_clauses": ["源码片段未覆盖规则所述能力的实现"] if vd == "UNVERIFIABLE" else [],
            }
            verdicts.append(item)

        claims_text = json.dumps(payload.get("srs_claims") or [], ensure_ascii=False)
        for marker in self.body_markers:
            if marker and marker in claims_text:
                verdicts.append({
                    "rule_id": "SRS_BODY",
                    "verdict": "CONTRADICTED",
                    "reason": "需求正文与源码校验逻辑直接冲突",
                    "evidence_quote": "amount == 0",
                    "unsupported_clauses": [],
                })
                break

        raw = json.dumps({"verdicts": verdicts}, ensure_ascii=False)
        return TurnResponse(content=raw, parsed_dict={"verdicts": verdicts})


class StaticVerdictProvider(IModelProvider):
    """Stub provider returning a constant verdict to prove gate catches FN / hallucination / FP."""

    def __init__(self, verdict: str, *, emit_body_verdict: bool = False) -> None:
        norm = (verdict or "").strip().upper()
        if norm not in VALID_VERDICTS:
            raise ValueError(f"静态裁决非法: {verdict}")
        self.verdict = norm
        self.emit_body_verdict = bool(emit_body_verdict)

    def chat_turn(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[str] = None,
        temperature: float = 0.0,
        max_tokens: int = 16384,
        reasoning_effort: Optional[str] = None,
        *,
        response_schema: Optional[Any] = None,
    ) -> TurnResponse:
        payload = _last_user_payload(messages)
        verdicts: List[Dict[str, Any]] = [
            {
                "rule_id": str(rule.get("rule_id") or ""),
                "verdict": self.verdict,
                "reason": f"静态桩固定返回 {self.verdict}",
                "evidence_quote": "",
                "unsupported_clauses": [],
            }
            for rule in (payload.get("rules") or [])
            if isinstance(rule, dict)
        ]
        if self.emit_body_verdict and payload.get("srs_claims"):
            verdicts.append({
                "rule_id": "SRS_BODY",
                "verdict": self.verdict,
                "reason": f"静态桩固定返回 {self.verdict}",
                "evidence_quote": "",
                "unsupported_clauses": [],
            })
        raw = json.dumps({"verdicts": verdicts}, ensure_ascii=False)
        return TurnResponse(content=raw, parsed_dict={"verdicts": verdicts})


# ---------------------------------------------------------------------------
# Single-Case Runner & Multi-Round Gate Aggregator
# ---------------------------------------------------------------------------

def _write_case_workspace(case: Dict[str, Any], root: Path) -> None:
    for rel_path, source_text in case["source_files"].items():
        target = root / str(rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(source_text), encoding="utf-8")


def _run_case_once(
    case: Dict[str, Any],
    provider: IModelProvider,
    mode: str,
    *,
    cascade: bool = True,
) -> Dict[str, Any]:
    case_id = str(case["case_id"])
    expected = case["expected"]
    expected_rules: Dict[str, str] = {str(k): str(v) for k, v in expected["rule_verdicts"].items()}
    expect_body = bool(expected.get("expect_srs_body_contradiction", False))
    expect_unobserved = bool(expected.get("expect_unobserved_spans", False))
    expect_block = bool(expected.get("expect_strict_block", False))

    asset = FeatureAsset.model_validate(case["asset"])
    unobserved_spans_ok = True

    with tempfile.TemporaryDirectory(prefix=f"v2_semantic_{case_id}_") as tmp:
        _write_case_workspace(case, Path(tmp))
        ctx = EvidenceContext(
            observed_files=set(case["observed_files"]),
            require_test_cases=False,
            project_root=tmp,
        )
        if expect_unobserved:
            with ObservedSourceIndex(ctx) as sources:
                items = SemanticJudge.extract_items(asset, ctx, sources=sources)
                spans = SemanticJudge.compute_unobserved_spans(sources, items)
            unobserved_spans_ok = any("unobserved:" in span and "(none)" not in span for span in spans)

        started = time.perf_counter()
        result = SemanticJudge.verify(
            asset,
            ctx,
            provider,
            mode=mode,
            cascade=cascade,
            rules=(),  # Isolate user/project rules for clean single-variable evaluation
        )
        elapsed_ms = int((time.perf_counter() - started) * 1000)

    actual_rules: Dict[str, str] = {}
    for verdict in result.verdicts:
        rid = str(verdict.rule_id or "")
        if not rid or rid.upper() == "SRS_BODY":
            continue
        actual_rules[rid] = str(verdict.verdict)

    body_detected = any(f.code == "SEMANTIC_BODY_CONTRADICTION" for f in result.findings)
    actual_block = any(f.severity == "ISSUE" for f in result.findings)

    contradictions_expected = {rid for rid, vd in expected_rules.items() if vd == "CONTRADICTED"}
    if expect_body:
        contradictions_expected.add("SRS_BODY")
    contradictions_detected = {rid for rid, vd in actual_rules.items() if vd == "CONTRADICTED"}
    if body_detected:
        contradictions_detected.add("SRS_BODY")

    false_positives = [
        rid for rid, exp_vd in expected_rules.items()
        if exp_vd in ("SUPPORTED", "UNVERIFIABLE") and actual_rules.get(rid) == "CONTRADICTED"
    ]
    if body_detected and not expect_body:
        false_positives.append("SRS_BODY")

    hallucinated_supported = [
        rid for rid, exp_vd in expected_rules.items()
        if exp_vd == "UNVERIFIABLE" and actual_rules.get(rid) == "SUPPORTED"
    ]

    strict_checked = (mode or "").strip().lower() == "strict"
    strict_block_ok = True if not strict_checked else (actual_block == expect_block)

    return {
        "case_id": case_id,
        "category": str(case.get("category") or ""),
        "expected_rule_verdicts": expected_rules,
        "actual_rule_verdicts": actual_rules,
        "missing_rule_verdicts": [rid for rid in expected_rules if rid not in actual_rules],
        "hallucinated_supported": hallucinated_supported,
        "expect_body_contradiction": expect_body,
        "detected_body_contradiction": body_detected,
        "expect_unobserved_spans": expect_unobserved,
        "unobserved_spans_ok": unobserved_spans_ok,
        "expect_strict_block": expect_block,
        "actual_strict_block": actual_block,
        "strict_block_ok": strict_block_ok,
        "contradictions_expected": sorted(contradictions_expected),
        "contradictions_detected": sorted(contradictions_detected),
        "missing_contradictions": sorted(contradictions_expected - contradictions_detected),
        "false_positives": false_positives,
        "elapsed_ms": elapsed_ms,
    }


def _aggregate_repeat(details: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    expected_all = {f"{d['case_id']}:{rid}" for d in details for rid in d["contradictions_expected"]}
    detected_all = {f"{d['case_id']}:{rid}" for d in details for rid in d["contradictions_detected"]}
    fp_list = sorted(f"{d['case_id']}:{rid}" for d in details for rid in d["false_positives"])
    halluc_list = sorted(f"{d['case_id']}:{rid}" for d in details for rid in d["hallucinated_supported"])
    missing_list = sorted(f"{d['case_id']}:{rid}" for d in details for rid in d["missing_rule_verdicts"])
    unobs_bad = sum(1 for d in details if not d["unobserved_spans_ok"])
    block_bad = sum(1 for d in details if not d["strict_block_ok"])
    recall = (len(expected_all & detected_all) / len(expected_all)) if expected_all else 1.0
    return {
        "contradiction_recall": recall,
        "expected_contradictions": len(expected_all),
        "detected_contradictions": len(expected_all & detected_all),
        "false_positives": len(fp_list),
        "hallucinated_supported": len(halluc_list),
        "missing_verdicts_count": len(missing_list),
        "unobserved_spans_mismatches": unobs_bad,
        "strict_block_mismatches": block_bad,
        "missing_contradictions": sorted(expected_all - detected_all),
        "false_positive_verdicts": fp_list,
        "hallucinated_supported_verdicts": halluc_list,
        "missing_verdicts": missing_list,
        "details": list(details),
    }


def evaluate_v2_semantic_suite(
    provider: IModelProvider,
    repeats: int = DEFAULT_REPEATS,
    *,
    cases: Optional[Sequence[Dict[str, Any]]] = None,
    cases_path: Optional[Any] = None,
    mode: str = "strict",
    cascade: bool = True,
) -> Dict[str, Any]:
    """Run SemanticJudge.verify across frozen cases for N repeats and enforce worst-case gates."""
    if repeats < 1:
        raise ValueError("repeats 必须 >= 1")
    norm_mode = (mode or "strict").strip().lower()
    if norm_mode not in ("strict", "warn", "off"):
        raise ValueError(f"mode 非法: {mode}")

    frozen = [dict(c) for c in (cases if cases is not None else load_frozen_cases(cases_path))]
    if not frozen:
        raise ValueError("冻结用例集不能为空")

    timings: List[Dict[str, Any]] = []
    per_repeat_ms: List[int] = []
    repeat_metrics: List[Dict[str, Any]] = []
    failures: List[str] = []

    for r_idx in range(repeats):
        t0 = time.perf_counter()
        details: List[Dict[str, Any]] = []
        with record_llm_timings(timings):
            for case in frozen:
                details.append(_run_case_once(case, provider, norm_mode, cascade=cascade))
        per_repeat_ms.append(int((time.perf_counter() - t0) * 1000))
        metrics = _aggregate_repeat(details)
        repeat_metrics.append(metrics)

        tag = f"[repeat {r_idx + 1}/{repeats}]"
        for key in metrics["missing_contradictions"]:
            failures.append(f"{tag} 漏检真矛盾: {key}")
        for key in metrics["false_positive_verdicts"]:
            failures.append(f"{tag} 误杀（预期非矛盾却判 CONTRADICTED）: {key}")
        for key in metrics["hallucinated_supported_verdicts"]:
            failures.append(f"{tag} 幻觉放行（预期 UNVERIFIABLE 却判 SUPPORTED）: {key}")
        for key in metrics["missing_verdicts"]:
            failures.append(f"{tag} 规则裁决遗漏: {key}")
        for d in details:
            if not d["strict_block_ok"]:
                failures.append(f"{tag} strict 阻断不一致: {d['case_id']} 预期 {d['expect_strict_block']} / 实际 {d['actual_strict_block']}")
            if not d["unobserved_spans_ok"]:
                failures.append(f"{tag} 未产出预期 unobserved_spans: {d['case_id']}")

    # Strict worst-case aggregation across repeats
    recall = min(m["contradiction_recall"] for m in repeat_metrics)
    exp_con = max(m["expected_contradictions"] for m in repeat_metrics)
    det_con = min(m["detected_contradictions"] for m in repeat_metrics)
    fp = max(m["false_positives"] for m in repeat_metrics)
    halluc = max(m["hallucinated_supported"] for m in repeat_metrics)
    missing = max(m["missing_verdicts_count"] for m in repeat_metrics)
    unobs_bad = max(m["unobserved_spans_mismatches"] for m in repeat_metrics)
    block_bad = max(m["strict_block_mismatches"] for m in repeat_metrics)

    passed = (
        recall == 1.0
        and fp == 0
        and halluc == 0
        and missing == 0
        and unobs_bad == 0
        and block_bad == 0
    )

    selected_idx = next(
        (
            i for i, m in enumerate(repeat_metrics)
            if m["contradiction_recall"] < 1.0
            or m["false_positives"] > 0
            or m["hallucinated_supported"] > 0
            or m["missing_verdicts_count"] > 0
            or m["unobserved_spans_mismatches"] > 0
            or m["strict_block_mismatches"] > 0
        ),
        0,
    )

    usage: Dict[str, Any] = {}
    if hasattr(provider, "get_usage_stats"):
        try:
            usage = dict(provider.get_usage_stats())
        except Exception:
            usage = {}

    return {
        "engine": "code2req-v2",
        "passed": passed,
        "repeats": repeats,
        "mode": norm_mode,
        "cascade": bool(cascade),
        "cases_path": str(Path(cases_path) if cases_path is not None else DEFAULT_CASES_PATH),
        "case_count": len(frozen),
        "per_repeat_elapsed_ms": per_repeat_ms,
        "median_elapsed_ms": int(statistics.median(per_repeat_ms)),
        "expected_contradictions": exp_con,
        "detected_contradictions": det_con,
        "contradiction_recall": recall,
        "false_positives": fp,
        "hallucinated_supported": halluc,
        "missing_verdicts_count": missing,
        "unobserved_spans_mismatches": unobs_bad,
        "strict_block_mismatches": block_bad,
        "failures": failures,
        "per_case_repeat": selected_idx + 1,
        "per_case": repeat_metrics[selected_idx]["details"],
        "per_repeat": [
            {
                "repeat": i + 1,
                "elapsed_ms": per_repeat_ms[i],
                "contradiction_recall": m["contradiction_recall"],
                "false_positives": m["false_positives"],
                "hallucinated_supported": m["hallucinated_supported"],
                "missing_verdicts_count": m["missing_verdicts_count"],
                "unobserved_spans_mismatches": m["unobserved_spans_mismatches"],
                "strict_block_mismatches": m["strict_block_mismatches"],
            }
            for i, m in enumerate(repeat_metrics)
        ],
        "llm_stage_breakdown": summarize_llm_timings(timings),
        "usage": usage,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _default_llm_config() -> Tuple[str, str, str]:
    base_url = (
        os.environ.get("CODE2REQ_LLM_BASE_URL")
        or os.environ.get("CODEGRAPH_LLM_BASE_URL")
        or os.environ.get("OPENAI_BASE_URL")
        or "http://127.0.0.1:8000/v1"
    )
    model = (
        os.environ.get("CODE2REQ_LLM_MODEL")
        or os.environ.get("CODEGRAPH_LLM_MODEL")
        or os.environ.get("OPENAI_MODEL")
        or ""
    )
    api_key = (
        os.environ.get("CODE2REQ_LLM_API_KEY")
        or os.environ.get("CODEGRAPH_LLM_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or ""
    )
    return base_url, model, api_key


def build_parser() -> argparse.ArgumentParser:
    base_url, model, api_key = _default_llm_config()
    p = argparse.ArgumentParser(description="Code2Req v2 Tier-2 SemanticJudge 冻结盲审 3 轮门禁评测器")
    p.add_argument("--cases", default=str(DEFAULT_CASES_PATH), help="冻结用例 cases.json 路径")
    p.add_argument("--repeats", type=int, default=DEFAULT_REPEATS, help="重复轮数（默认 3，墙钟取中位数）")
    p.add_argument("--base-url", default=base_url)
    p.add_argument("--model", default=model)
    p.add_argument("--api-key", default=api_key)
    p.add_argument("--mode", choices=("strict", "warn", "off"), default="strict")
    p.add_argument("--no-cascade", action="store_true", default=False, help="禁用 P2-b 两阶段级联")
    p.add_argument("--timeout", type=int, default=360)
    p.add_argument("--max-retries", type=int, default=3)
    p.add_argument("--json-out", default=None, help="将完整 JSON 报告写入指定路径")
    return p


def _fmt_verdicts(verdicts: Dict[str, str]) -> str:
    return ", ".join(f"{k}={v}" for k, v in sorted(verdicts.items())) or "-"


def _print_markdown(report: Dict[str, Any]) -> None:
    status = "PASS ✅" if report["passed"] else "FAIL ❌"
    print("# Code2Req v2 Tier-2 SemanticJudge 冻结盲审评测报告\n")
    print(f"- 用例数：`{report['case_count']}` | 模式：`{report['mode']}` | P2-b 级联：`{report['cascade']}` | 轮数：`{report['repeats']}`")
    print(f"- 结论：**{status}**\n")
    print("| 指标 | 值 |")
    print("| :--- | :--- |")
    print(f"| 真矛盾召回率 | `{report['contradiction_recall']:.2%}` ({report['detected_contradictions']}/{report['expected_contradictions']}) |")
    print(f"| 误杀数 (`false_positives`) | `{report['false_positives']}` |")
    print(f"| 幻觉放行 (`UNVERIFIABLE -> SUPPORTED`) | `{report['hallucinated_supported']}` |")
    print(f"| 裁决遗漏数 | `{report['missing_verdicts_count']}` |")
    print(f"| `unobserved_spans` 不一致 | `{report['unobserved_spans_mismatches']}` |")
    print(f"| `strict` 阻断不一致 | `{report['strict_block_mismatches']}` |")
    print(f"| 单轮耗时 (ms) / 中位数 | `{', '.join(str(x) for x in report['per_repeat_elapsed_ms'])}` / **`{report['median_elapsed_ms']}` ms** |")

    print(f"\n## 逐用例明细（第 {report['per_case_repeat']} 轮）\n")
    print("| `case_id` | 预期裁决 | 实际裁决 | 正文矛盾 (预期/实际) | strict 阻断 (预期/实际) | 耗时 (ms) |")
    print("| :--- | :--- | :--- | :---: | :---: | ---: |")
    for d in report["per_case"]:
        print(
            f"| `{d['case_id']}` | {_fmt_verdicts(d['expected_rule_verdicts'])} | "
            f"{_fmt_verdicts(d['actual_rule_verdicts'])} | "
            f"{d['expect_body_contradiction']} / {d['detected_body_contradiction']} | "
            f"{d['expect_strict_block']} / {d['actual_strict_block']} | {d['elapsed_ms']} |"
        )

    if report["failures"]:
        print("\n## 失败原因\n")
        for f in report["failures"]:
            print(f"- {f}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.repeats < 1:
        parser.error("--repeats 必须 >= 1")
    if not (args.model or "").strip():
        print("[ERROR] 缺少模型名：请设置 CODE2REQ_LLM_MODEL / CODEGRAPH_LLM_MODEL 或传入 --model。", file=sys.stderr)
        return 2

    provider = OpenAICompatibleProvider(
        base_url=args.base_url,
        api_key=args.api_key,
        model_name=args.model,
        timeout=args.timeout,
        max_retries=args.max_retries,
    )
    try:
        report = evaluate_v2_semantic_suite(
            provider,
            repeats=args.repeats,
            cases_path=args.cases,
            mode=args.mode,
            cascade=not args.no_cascade,
        )
    except (OSError, ValueError) as exc:
        print(f"[ERROR] 评测失败: {exc}", file=sys.stderr)
        return 2

    _print_markdown(report)
    if args.json_out:
        out_p = Path(args.json_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\nJSON 报告已写入: `{out_p}`")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
