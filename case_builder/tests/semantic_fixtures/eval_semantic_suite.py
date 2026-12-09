"""Tier-2 语义盲审冻结回归集的离线评测器（零外部依赖可跑 Oracle）。

库用法（供 ``case_builder/tests/test_semantic_frozen_suite.py`` 使用）::

    from case_builder.tests.semantic_fixtures.eval_semantic_suite import (
        DEFAULT_CASES_PATH, OracleSemanticProvider, evaluate_semantic_suite,
        load_frozen_cases,
    )

命令行用法（默认读取 ``CODEGRAPH_LLM_*`` / ``OPENAI_*`` 环境变量）::

    python case_builder/tests/semantic_fixtures/eval_semantic_suite.py --repeats 3
    python case_builder/tests/semantic_fixtures/eval_semantic_suite.py \\
        --base-url http://127.0.0.1:8000/v1 --model my-model --api-key sk-xxx \\
        --mode strict --cases case_builder/tests/semantic_fixtures/cases.json \\
        --json-out report.json

门禁红线（``report["passed"]`` 的充要条件）：

1. ``contradiction_recall == 1.0``（真矛盾召回 100%，含规则级与 SRS_BODY 正文级）；
2. ``false_positives == 0``（预期 SUPPORTED / UNVERIFIABLE 未被误判 CONTRADICTED，
   且预期无正文矛盾时未产出 SEMANTIC_BODY_CONTRADICTION）；
3. ``hallucinated_supported == 0``（预期 UNVERIFIABLE 未被幻觉放行成 SUPPORTED）；
4. ``missing_verdicts_count == 0``（所有预期规则均产出裁决，无遗漏）；
5. ``strict_block_mismatches == 0`` 与 ``unobserved_spans_mismatches == 0``。
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

if __package__ in (None, ""):  # 允许 `python case_builder/tests/semantic_fixtures/eval_semantic_suite.py`
    _REPO_ROOT = Path(__file__).resolve().parents[3]
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))

from case_builder.agent.critic import EvidenceContext, ObservedSourceIndex  # noqa: E402
from case_builder.agent.semantic_verifier import SemanticEvidenceVerifier  # noqa: E402
from case_builder.model.entities import FeatureAsset  # noqa: E402
from case_builder.model.provider import (  # noqa: E402
    IModelProvider,
    TurnResponse,
    UniversalOpenAICompatibleProvider,
    record_llm_timings,
    summarize_llm_timings,
)

DEFAULT_CASES_PATH = Path(__file__).resolve().with_name("cases.json")
DEFAULT_REPEATS = 3
VALID_VERDICTS = frozenset({"SUPPORTED", "CONTRADICTED", "UNVERIFIABLE"})
_EXPECTED_CASE_KEYS = ("case_id", "category", "source_files", "observed_files", "asset", "expected")


# ---------------------------------------------------------------------------
# 冻结用例加载
# ---------------------------------------------------------------------------
def load_frozen_cases(path: Optional[Any] = None) -> List[Dict[str, Any]]:
    """读取并做最小 schema 校验的冻结用例列表。"""
    cases_path = Path(path) if path is not None else DEFAULT_CASES_PATH
    if not cases_path.is_file():
        raise FileNotFoundError(f"冻结用例文件不存在: {cases_path}")
    raw = json.loads(cases_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"冻结用例必须是 JSON 列表且非空: {cases_path}")

    seen_ids: set[str] = set()
    cases: List[Dict[str, Any]] = []
    for idx, case in enumerate(raw):
        if not isinstance(case, dict):
            raise ValueError(f"冻结用例[{idx}] 必须是 JSON 对象")
        missing = [key for key in _EXPECTED_CASE_KEYS if key not in case]
        if missing:
            raise ValueError(f"冻结用例[{idx}] 缺少字段: {', '.join(missing)}")
        case_id = str(case["case_id"]).strip()
        if not case_id:
            raise ValueError(f"冻结用例[{idx}] 的 case_id 不能为空")
        if case_id in seen_ids:
            raise ValueError(f"冻结用例 case_id 重复: {case_id}")
        seen_ids.add(case_id)
        if not isinstance(case["source_files"], dict) or not case["source_files"]:
            raise ValueError(f"{case_id}: source_files 必须是非空对象")
        if not isinstance(case["observed_files"], (list, tuple)) or not case["observed_files"]:
            raise ValueError(f"{case_id}: observed_files 必须是非空列表")
        expected = case["expected"]
        if not isinstance(expected, dict) or not isinstance(expected.get("rule_verdicts"), dict):
            raise ValueError(f"{case_id}: expected.rule_verdicts 必须是对象")
        if not expected["rule_verdicts"]:
            raise ValueError(f"{case_id}: expected.rule_verdicts 不能为空")
        for rule_id, verdict in expected["rule_verdicts"].items():
            if verdict not in VALID_VERDICTS:
                raise ValueError(f"{case_id}: 规则 {rule_id} 的预期裁决非法: {verdict}")
        cases.append(case)
    return cases


# ---------------------------------------------------------------------------
# 确定性 Provider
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
        return payload if isinstance(payload, dict) else {}
    return {}


def _first_numbered_source_line(excerpt: str) -> str:
    import re

    for line in (excerpt or "").splitlines():
        match = re.match(r"^\s*\d+:\s?(.*)$", line)
        if match and match.group(1).strip():
            return match.group(1).strip()
    return ""


class OracleSemanticProvider(IModelProvider):
    """零 LLM 的确定性 Oracle：按规则描述映射冻结预期，并复核正文矛盾标记。

    :param verdict_by_description: ``{rule.description: verdict}``，由冻结用例的预期裁决反推；
    :param body_markers: 需求正文中代表矛盾的关键句，命中即返回 ``SRS_BODY: CONTRADICTED``。
    """

    def __init__(
        self,
        verdict_by_description: Dict[str, str],
        body_markers: Optional[Sequence[str]] = None,
    ):
        self.verdict_by_description = {
            str(desc).strip(): verdict for desc, verdict in (verdict_by_description or {}).items() if str(desc).strip()
        }
        for verdict in self.verdict_by_description.values():
            if verdict not in VALID_VERDICTS:
                raise ValueError(f"Oracle 预期裁决非法: {verdict}")
        self.body_markers = [str(marker).strip() for marker in (body_markers or []) if str(marker).strip()]

    def _lookup(self, description: str) -> str:
        desc = (description or "").strip()
        if desc in self.verdict_by_description:
            return self.verdict_by_description[desc]
        for key, verdict in self.verdict_by_description.items():
            if key in desc or desc in key:
                return verdict
        # 未映射的描述一律判 UNVERIFIABLE，避免 Oracle 静默放行错误预期。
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
        response_schema: Optional[type] = None,
    ) -> TurnResponse:
        payload = _last_user_payload(messages)
        verdicts: List[Dict[str, Any]] = []
        for rule in payload.get("rules") or []:
            if not isinstance(rule, dict):
                continue
            rule_id = str(rule.get("rule_id") or "")
            verdict = self._lookup(str(rule.get("description") or ""))
            item: Dict[str, Any] = {
                "rule_id": rule_id,
                "reason": f"Oracle 冻结预期: {verdict}",
                "evidence_quote": "",
                "verdict": verdict,
                "unsupported_clauses": [],
            }
            if verdict == "CONTRADICTED":
                item["evidence_quote"] = _first_numbered_source_line(str(rule.get("code_excerpt") or ""))
            elif verdict == "UNVERIFIABLE":
                item["unsupported_clauses"] = ["源码片段未覆盖规则所述能力的实现"]
            verdicts.append(item)

        claims_text = json.dumps(payload.get("srs_claims") or [], ensure_ascii=False)
        for marker in self.body_markers:
            if marker and marker in claims_text:
                verdicts.append(
                    {
                        "rule_id": "SRS_BODY",
                        "reason": "需求正文与源码校验逻辑直接冲突",
                        "evidence_quote": "金额为 0 时抛出异常",
                        "verdict": "CONTRADICTED",
                        "unsupported_clauses": [],
                    }
                )
                break
        return TurnResponse(content=json.dumps({"verdicts": verdicts}, ensure_ascii=False), parsed_dict={"verdicts": verdicts})


class StaticVerdictProvider(IModelProvider):
    """桩 Provider：对所有规则返回同一裁决，用于证明门禁能拦住漏拦/误杀。

    :param emit_body_verdict: 为真且输入含 ``srs_claims`` 时，额外产出 ``SRS_BODY`` 裁决。
    """

    def __init__(self, verdict: str, *, emit_body_verdict: bool = False):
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
        response_schema: Optional[type] = None,
    ) -> TurnResponse:
        payload = _last_user_payload(messages)
        verdicts: List[Dict[str, Any]] = [
            {
                "rule_id": str(rule.get("rule_id") or ""),
                "reason": f"静态桩固定返回 {self.verdict}",
                "evidence_quote": "",
                "verdict": self.verdict,
                "unsupported_clauses": [],
            }
            for rule in (payload.get("rules") or [])
            if isinstance(rule, dict)
        ]
        if self.emit_body_verdict and payload.get("srs_claims"):
            verdicts.append(
                {
                    "rule_id": "SRS_BODY",
                    "reason": f"静态桩固定返回 {self.verdict}",
                    "evidence_quote": "",
                    "verdict": self.verdict,
                    "unsupported_clauses": [],
                }
            )
        return TurnResponse(content=json.dumps({"verdicts": verdicts}, ensure_ascii=False), parsed_dict={"verdicts": verdicts})


# ---------------------------------------------------------------------------
# 单用例执行与指标汇总
# ---------------------------------------------------------------------------
def _prepare_workspace(case: Dict[str, Any], root: Path) -> None:
    for rel_path, source_text in case["source_files"].items():
        target = root / str(rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(source_text), encoding="utf-8")


def _run_case_once(case: Dict[str, Any], provider: IModelProvider, mode: str) -> Dict[str, Any]:
    case_id = str(case["case_id"])
    expected = case["expected"]
    expected_rules: Dict[str, str] = {str(k): str(v) for k, v in expected["rule_verdicts"].items()}
    expect_body = bool(expected.get("expect_srs_body_contradiction", False))
    expect_unobserved = bool(expected.get("expect_unobserved_spans", False))
    expect_block = bool(expected.get("expect_strict_block", False))

    asset = FeatureAsset.model_validate(case["asset"])
    unobserved_spans_ok = True
    with tempfile.TemporaryDirectory(prefix=f"semantic_fixture_{case_id}_") as tmp:
        _prepare_workspace(case, Path(tmp))
        ctx = EvidenceContext(
            observed_files=set(case["observed_files"]),
            require_test_cases=False,
            project_root=tmp,
        )
        if expect_unobserved:
            with ObservedSourceIndex(ctx) as sources:
                items = SemanticEvidenceVerifier.extract_items(asset, ctx, sources=sources)
                spans = SemanticEvidenceVerifier._compute_task_unobserved_spans(sources, items)
            unobserved_spans_ok = any("unobserved:" in span and "(none)" not in span for span in spans)
        started = time.perf_counter()
        result = SemanticEvidenceVerifier.verify(
            asset,
            ctx,
            provider,
            mode=mode,
            rules=[],  # 隔离本机全局/项目规则，只用冻结源码做单变量对照
        )
        elapsed_ms = int((time.perf_counter() - started) * 1000)

    actual_rules: Dict[str, str] = {}
    for verdict in result.verdicts:
        rule_id = str(verdict.rule_id or "")
        if not rule_id or rule_id.upper() == "SRS_BODY":
            continue
        actual_rules[rule_id] = str(verdict.verdict)

    body_detected = any(f.code == "SEMANTIC_BODY_CONTRADICTION" for f in result.findings)
    actual_block = any(f.severity == "ISSUE" for f in result.findings)

    contradictions_expected = {rule_id for rule_id, verdict in expected_rules.items() if verdict == "CONTRADICTED"}
    if expect_body:
        contradictions_expected.add("SRS_BODY")
    contradictions_detected = {rule_id for rule_id, verdict in actual_rules.items() if verdict == "CONTRADICTED"}
    if body_detected:
        contradictions_detected.add("SRS_BODY")

    false_positive_rules = [
        rule_id
        for rule_id, expected_verdict in expected_rules.items()
        if expected_verdict in ("SUPPORTED", "UNVERIFIABLE") and actual_rules.get(rule_id) == "CONTRADICTED"
    ]
    if body_detected and not expect_body:
        false_positive_rules.append("SRS_BODY")

    hallucinated_supported = [
        rule_id
        for rule_id, expected_verdict in expected_rules.items()
        if expected_verdict == "UNVERIFIABLE" and actual_rules.get(rule_id) == "SUPPORTED"
    ]

    strict_block_checked = (mode or "").strip().lower() == "strict"
    strict_block_ok = True if not strict_block_checked else (actual_block == expect_block)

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
        "strict_block_checked": strict_block_checked,
        "strict_block_ok": strict_block_ok,
        "contradictions_expected": sorted(contradictions_expected),
        "contradictions_detected": sorted(contradictions_detected),
        "missing_contradictions": sorted(contradictions_expected - contradictions_detected),
        "false_positives": false_positive_rules,
        "findings": sorted({(f.code, f.severity) for f in result.findings}),
        "elapsed_ms": elapsed_ms,
    }


def _repeat_metrics(details: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    expected_all = {f"{d['case_id']}:{rid}" for d in details for rid in d["contradictions_expected"]}
    detected_all = {f"{d['case_id']}:{rid}" for d in details for rid in d["contradictions_detected"]}
    false_positive_total = sum(len(d["false_positives"]) for d in details)
    hallucinated_verdicts = sorted(
        f"{d['case_id']}:{rid}" for d in details for rid in d["hallucinated_supported"]
    )
    missing_verdicts = sorted(
        f"{d['case_id']}:{rid}" for d in details for rid in d["missing_rule_verdicts"]
    )
    unobserved_mismatches = sum(1 for d in details if not d["unobserved_spans_ok"])
    block_mismatches = sum(1 for d in details if not d["strict_block_ok"])
    recall = (len(expected_all & detected_all) / len(expected_all)) if expected_all else 1.0
    return {
        "contradiction_recall": recall,
        "expected_contradictions": len(expected_all),
        "detected_contradictions": len(expected_all & detected_all),
        "false_positives": false_positive_total,
        "hallucinated_supported": len(hallucinated_verdicts),
        "missing_verdicts_count": len(missing_verdicts),
        "unobserved_spans_mismatches": unobserved_mismatches,
        "strict_block_mismatches": block_mismatches,
        "missing_contradictions": sorted(expected_all - detected_all),
        "false_positive_verdicts": sorted(
            f"{d['case_id']}:{rid}" for d in details for rid in d["false_positives"]
        ),
        "hallucinated_supported_verdicts": hallucinated_verdicts,
        "missing_verdicts": missing_verdicts,
        "details": list(details),
    }


def evaluate_semantic_suite(
    provider: IModelProvider,
    repeats: int = DEFAULT_REPEATS,
    *,
    cases: Optional[Sequence[Dict[str, Any]]] = None,
    cases_path: Optional[Any] = None,
    mode: str = "strict",
) -> Dict[str, Any]:
    """对冻结集重复调用 ``SemanticEvidenceVerifier.verify`` 并汇总门禁指标。"""
    if repeats < 1:
        raise ValueError("repeats 必须 >= 1")
    norm_mode = (mode or "strict").strip().lower()
    if norm_mode not in ("strict", "warn", "off"):
        raise ValueError(f"mode 非法: {mode}")

    frozen = list(cases) if cases is not None else load_frozen_cases(cases_path)
    if not frozen:
        raise ValueError("冻结用例集不能为空")
    frozen = [dict(case) for case in frozen]

    timings: List[Dict[str, Any]] = []
    per_repeat_elapsed_ms: List[int] = []
    repeat_metrics: List[Dict[str, Any]] = []
    failures: List[str] = []

    for repeat_idx in range(repeats):
        started = time.perf_counter()
        details: List[Dict[str, Any]] = []
        with record_llm_timings(timings):
            for case in frozen:
                details.append(_run_case_once(case, provider, norm_mode))
        per_repeat_elapsed_ms.append(int((time.perf_counter() - started) * 1000))
        metrics = _repeat_metrics(details)
        repeat_metrics.append(metrics)

        tag = f"[repeat {repeat_idx + 1}/{repeats}]"
        for key in metrics["missing_contradictions"]:
            failures.append(f"{tag} 漏检真矛盾: {key}")
        for key in metrics["false_positive_verdicts"]:
            failures.append(f"{tag} 误杀（预期非矛盾却判 CONTRADICTED）: {key}")
        for key in metrics["hallucinated_supported_verdicts"]:
            failures.append(f"{tag} 幻觉放行（预期 UNVERIFIABLE 却判 SUPPORTED）: {key}")
        for key in metrics["missing_verdicts"]:
            failures.append(f"{tag} 规则裁决遗漏: {key}")
        for detail in details:
            if not detail["strict_block_ok"]:
                failures.append(
                    f"{tag} strict 阻断结论不一致: {detail['case_id']} "
                    f"预期 {detail['expect_strict_block']} / 实际 {detail['actual_strict_block']}"
                )
            if not detail["unobserved_spans_ok"]:
                failures.append(f"{tag} 未产出预期的 unobserved_spans: {detail['case_id']}")

    # 多轮取最坏值，禁止用单轮最优值申报收益。
    contradiction_recall = min(m["contradiction_recall"] for m in repeat_metrics)
    expected_contradictions = max(m["expected_contradictions"] for m in repeat_metrics)
    detected_contradictions = min(m["detected_contradictions"] for m in repeat_metrics)
    false_positives = max(m["false_positives"] for m in repeat_metrics)
    hallucinated_supported = max(m["hallucinated_supported"] for m in repeat_metrics)
    missing_verdicts_count = max(m["missing_verdicts_count"] for m in repeat_metrics)
    unobserved_spans_mismatches = max(m["unobserved_spans_mismatches"] for m in repeat_metrics)
    strict_block_mismatches = max(m["strict_block_mismatches"] for m in repeat_metrics)

    passed = (
        contradiction_recall == 1.0
        and false_positives == 0
        and hallucinated_supported == 0
        and missing_verdicts_count == 0
        and unobserved_spans_mismatches == 0
        and strict_block_mismatches == 0
    )

    # 失败时优先展示首个未通过轮次的逐用例明细，避免顶层 FAIL 与明细全绿自相矛盾。
    selected_repeat_idx = next(
        (
            idx
            for idx, m in enumerate(repeat_metrics)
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
            usage = dict(provider.get_usage_stats())  # type: ignore[attr-defined]
        except Exception:  # pragma: no cover - 统计失败不应影响门禁结论
            usage = {}

    report: Dict[str, Any] = {
        "passed": passed,
        "repeats": repeats,
        "mode": norm_mode,
        "cases_path": str(Path(cases_path) if cases_path is not None else DEFAULT_CASES_PATH),
        "case_count": len(frozen),
        "per_repeat_elapsed_ms": per_repeat_elapsed_ms,
        "median_elapsed_ms": int(statistics.median(per_repeat_elapsed_ms)),
        "expected_contradictions": expected_contradictions,
        "detected_contradictions": detected_contradictions,
        "contradiction_recall": contradiction_recall,
        "false_positives": false_positives,
        "hallucinated_supported": hallucinated_supported,
        "missing_verdicts_count": missing_verdicts_count,
        "unobserved_spans_mismatches": unobserved_spans_mismatches,
        "strict_block_mismatches": strict_block_mismatches,
        "failures": failures,
        "per_case_repeat": selected_repeat_idx + 1,
        "per_case": repeat_metrics[selected_repeat_idx]["details"],
        "per_repeat": [
            {
                "repeat": idx + 1,
                "elapsed_ms": per_repeat_elapsed_ms[idx],
                "contradiction_recall": metrics["contradiction_recall"],
                "expected_contradictions": metrics["expected_contradictions"],
                "detected_contradictions": metrics["detected_contradictions"],
                "false_positives": metrics["false_positives"],
                "hallucinated_supported": metrics["hallucinated_supported"],
                "missing_verdicts_count": metrics["missing_verdicts_count"],
                "unobserved_spans_mismatches": metrics["unobserved_spans_mismatches"],
                "strict_block_mismatches": metrics["strict_block_mismatches"],
            }
            for idx, metrics in enumerate(repeat_metrics)
        ],
        "llm_stage_breakdown": summarize_llm_timings(timings),
        "usage": usage,
    }
    return report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _default_llm_config() -> tuple[str, str, str]:
    base_url = (
        os.environ.get("CODEGRAPH_LLM_BASE_URL")
        or os.environ.get("OPENAI_BASE_URL")
        or "http://127.0.0.1:8000/v1"
    )
    model = os.environ.get("CODEGRAPH_LLM_MODEL") or os.environ.get("OPENAI_MODEL") or ""
    api_key = os.environ.get("CODEGRAPH_LLM_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
    return base_url, model, api_key


def build_parser() -> argparse.ArgumentParser:
    base_url, model, api_key = _default_llm_config()
    parser = argparse.ArgumentParser(
        description="Tier-2 语义盲审冻结回归集评测器（默认读取 CODEGRAPH_LLM_* / OPENAI_* 环境变量）",
    )
    parser.add_argument("--cases", default=str(DEFAULT_CASES_PATH), help=f"冻结用例 JSON 路径（默认 {DEFAULT_CASES_PATH.name}）")
    parser.add_argument("--repeats", type=int, default=DEFAULT_REPEATS, help=f"重复轮数（默认 {DEFAULT_REPEATS}，墙钟取中位数）")
    parser.add_argument("--base-url", default=base_url, help="大模型网关基础 URL（默认 CODEGRAPH_LLM_BASE_URL / OPENAI_BASE_URL）")
    parser.add_argument("--model", default=model, help="模型名称（默认 CODEGRAPH_LLM_MODEL / OPENAI_MODEL）")
    parser.add_argument("--api-key", default=api_key, help="API Key（默认 CODEGRAPH_LLM_API_KEY / OPENAI_API_KEY）")
    parser.add_argument("--mode", choices=("strict", "warn", "off"), default="strict", help="盲审模式（默认 strict）")
    parser.add_argument("--timeout", type=int, default=360, help="单次请求超时秒数（默认 360）")
    parser.add_argument("--max-retries", type=int, default=3, help="网关瞬态错误重试次数（默认 3）")
    parser.add_argument("--json-out", default=None, help="将完整报告写入指定 JSON 文件")
    return parser


def _format_verdicts(verdicts: Dict[str, str]) -> str:
    return ", ".join(f"{rule_id}={verdict}" for rule_id, verdict in sorted(verdicts.items())) or "-"


def _print_markdown(report: Dict[str, Any]) -> None:
    status = "PASS ✅" if report["passed"] else "FAIL ❌"
    print("# Tier-2 语义盲审冻结回归集评测报告\n")
    print(f"- 用例数：`{report['case_count']}`")
    print(f"- 模式：`{report['mode']}`")
    print(f"- 重复轮数：`{report['repeats']}`")
    print(f"- 结论：**{status}**\n")

    print("| 指标 | 值 |")
    print("| :--- | :--- |")
    print(f"| 真矛盾召回率 | `{report['contradiction_recall']:.2%}` |")
    print(f"| 预期矛盾数 / 命中数 | `{report['expected_contradictions']}` / `{report['detected_contradictions']}` |")
    print(f"| 误杀数 | `{report['false_positives']}` |")
    print(f"| 幻觉放行数 (`UNVERIFIABLE -> SUPPORTED`) | `{report.get('hallucinated_supported', 0)}` |")
    print(f"| 规则裁决遗漏数 | `{report.get('missing_verdicts_count', 0)}` |")
    print(f"| strict 阻断不一致数 | `{report['strict_block_mismatches']}` |")
    print(f"| unobserved_spans 不一致数 | `{report.get('unobserved_spans_mismatches', 0)}` |")
    print(f"| 单轮耗时 (ms) | `{', '.join(str(x) for x in report['per_repeat_elapsed_ms'])}` |")
    print(f"| 中位耗时 (ms) | `{report['median_elapsed_ms']}` |")

    repeat_tag = report.get("per_case_repeat", 1)
    print(f"\n## 逐用例明细（第 {repeat_tag} 轮）\n")
    print("| `case_id` | 预期裁决 | 实际裁决 | 正文矛盾 (预期/实际) | strict 阻断 (预期/实际) | 耗时 (ms) |")
    print("| :--- | :--- | :--- | :---: | :---: | ---: |")
    for detail in report["per_case"]:
        print(
            f"| `{detail['case_id']}` | {_format_verdicts(detail['expected_rule_verdicts'])} | "
            f"{_format_verdicts(detail['actual_rule_verdicts'])} | "
            f"{detail['expect_body_contradiction']} / {detail['detected_body_contradiction']} | "
            f"{detail['expect_strict_block']} / {detail['actual_strict_block']} | {detail['elapsed_ms']} |"
        )

    if report["failures"]:
        print("\n## 失败原因\n")
        for failure in report["failures"]:
            print(f"- {failure}")

    breakdown = report.get("llm_stage_breakdown") or {}
    if breakdown:
        print("\n## LLM 阶段耗时\n")
        print("| stage | calls | elapsed_ms | prompt_tokens | completion_tokens | reasoning_tokens |")
        print("| :--- | ---: | ---: | ---: | ---: | ---: |")
        for stage, bucket in sorted(breakdown.items()):
            print(
                f"| `{stage}` | {bucket['calls']} | {bucket['elapsed_ms']} | "
                f"{bucket['prompt_tokens']} | {bucket['completion_tokens']} | {bucket['reasoning_tokens']} |"
            )

    usage = report.get("usage") or {}
    if usage:
        print("\n## Token 用量\n")
        print("| 指标 | 值 |")
        print("| :--- | ---: |")
        for key in ("calls", "prompt_tokens", "completion_tokens", "total_tokens", "retries", "length_truncations", "json_repairs"):
            if key in usage:
                print(f"| `{key}` | `{usage[key]}` |")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.repeats < 1:
        parser.error("--repeats 必须 >= 1")
    if not (args.model or "").strip():
        print(
            "[ERROR] 缺少模型名：请设置 CODEGRAPH_LLM_MODEL / OPENAI_MODEL，或显式传入 --model。",
            file=sys.stderr,
        )
        return 1

    provider = UniversalOpenAICompatibleProvider(
        base_url=args.base_url,
        api_key=args.api_key,
        model_name=args.model,
        timeout=args.timeout,
        max_retries=args.max_retries,
    )
    try:
        report = evaluate_semantic_suite(
            provider,
            repeats=args.repeats,
            cases_path=args.cases,
            mode=args.mode,
        )
    except (OSError, ValueError) as exc:
        print(f"[ERROR] 评测失败: {exc}", file=sys.stderr)
        return 1

    _print_markdown(report)

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\nJSON 报告已写入: `{out_path}`")

    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
