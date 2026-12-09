"""Zero-LLM post-run health, semantic-completeness, log-cluster, and baseline-diff analyzer."""
from __future__ import annotations

import collections
import datetime
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..model.provider import summarize_llm_timings
from ..utils import atomic_write_json, atomic_write_text

_SEMANTIC_SKIP_CODES = frozenset({
    "SEMANTIC_OMITTED",
    "SEMANTIC_BATCH_SKIPPED",
    "SEMANTIC_VERIFIER_SKIPPED",
    "SEMANTIC_BODY_CHECK_SKIPPED",
})

_LOG_LINE_RE = re.compile(r"^\d{2}:\d{2}:\d{2}\s+\[(WARNING|ERROR|CRITICAL)\]\s+(?:\[[^\]]*\]\s+)?(.*)$")
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{12,}\b")
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s'\"]+")
_UNIX_PATH_RE = re.compile(r"(?:/[\w.-]+){2,}")
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")


def _load_json_safe(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _is_verdict_degraded(verdict: Dict[str, Any]) -> bool:
    if verdict.get("degraded") is True:
        return True
    if "degraded" in verdict:
        return False
    return str(verdict.get("reason") or "").startswith("局部降级:")


def _is_verdict_omitted(verdict: Dict[str, Any]) -> bool:
    if verdict.get("omitted") is True:
        return True
    if "omitted" in verdict:
        return False
    return str(verdict.get("reason") or "").startswith("盲审器未返回")


def summarize_assets_semantic_health(assets: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute rule-level semantic verification metrics and detect incomplete passed pages."""
    total_rules = inferred_rules = anchor_only_unchecked = 0
    checked_rules = supported_rules = unverifiable_rules = contradicted_rules = 0
    degraded_rules = omitted_rules = 0
    page_ratios: List[float] = []
    incomplete_pages: List[Dict[str, Any]] = []
    lowest_pages: List[Dict[str, Any]] = []

    for asset in assets:
        meta = asset.get("agent_metadata") or {}
        if meta.get("critic_passed") is False:
            continue
        page_name = str(asset.get("feature_name") or asset.get("menu_path") or "unknown")
        route = str(asset.get("menu_path") or "")
        rules = [r for r in (asset.get("business_rules") or []) if isinstance(r, dict)]
        verdicts = [v for v in (meta.get("semantic_verdicts") or []) if isinstance(v, dict)]
        ratio = meta.get("semantic_verified_ratio")
        if isinstance(ratio, (int, float)):
            page_ratios.append(float(ratio))

        verdict_ids = {
            str(v.get("rule_id") or "").strip().upper()
            for v in verdicts
            if str(v.get("rule_id") or "").strip().upper() != "SRS_BODY"
        }

        non_inferred_count = 0
        for idx, r in enumerate(rules, 1):
            total_rules += 1
            anchor_txt = str(r.get("code_anchor") or "")
            is_inf = r.get("verification_tier") == "INFERRED" or "契约推演" in anchor_txt
            if is_inf:
                inferred_rules += 1
                continue
            non_inferred_count += 1
            rid_u = str(r.get("rule_id") or f"BR_{idx:03d}").strip().upper()
            if verdict_ids and rid_u not in verdict_ids:
                anchor_only_unchecked += 1

        page_omitted: List[str] = []
        page_degraded: List[str] = []
        page_checked = 0
        for v in verdicts:
            rid = str(v.get("rule_id") or "").strip()
            rid_u = rid.upper()
            if rid_u == "SRS_BODY":
                continue
            page_checked += 1
            checked_rules += 1
            vd = str(v.get("verdict") or "").upper()
            if vd == "SUPPORTED":
                supported_rules += 1
            elif vd == "CONTRADICTED":
                contradicted_rules += 1
            else:
                unverifiable_rules += 1
            if _is_verdict_degraded(v):
                degraded_rules += 1
                page_degraded.append(rid or rid_u)
            if _is_verdict_omitted(v):
                omitted_rules += 1
                page_omitted.append(rid or rid_u)

        # Inspect final STAGE1_SRS turn findings for semantic skip/omit codes
        last_s1_findings: List[Dict[str, Any]] = []
        for h in (meta.get("critic_history") or []):
            if isinstance(h, dict) and h.get("stage") == "STAGE1_SRS":
                last_s1_findings = [f for f in (h.get("findings") or []) if isinstance(f, dict)]
        skip_codes = sorted({
            str(f.get("code") or "")
            for f in last_s1_findings
            if str(f.get("code") or "") in _SEMANTIC_SKIP_CODES
        })

        missing_verdicts = non_inferred_count > 0 and (not verdict_ids or ratio is None)
        if skip_codes or page_omitted or page_degraded or missing_verdicts:
            incomplete_pages.append({
                "page": page_name,
                "route": route,
                "rules": len(rules),
                "checked": page_checked,
                "ratio": ratio,
                "skip_codes": skip_codes,
                "omitted_rules": page_omitted,
                "degraded_rules": page_degraded,
            })

        if isinstance(ratio, (int, float)) and float(ratio) < 1.0:
            lowest_pages.append({
                "page": page_name,
                "route": route,
                "ratio": round(float(ratio), 4),
                "rules": len(rules),
                "checked": page_checked,
            })

    lowest_pages.sort(key=lambda x: (x["ratio"], x["page"]))
    rule_verified_ratio = round(supported_rules / checked_rules, 4) if checked_rules > 0 else None
    page_avg_ratio = round(sum(page_ratios) / len(page_ratios), 4) if page_ratios else None

    return {
        "total_rules": total_rules,
        "inferred_rules": inferred_rules,
        "anchor_only_unchecked_rules": anchor_only_unchecked,
        "checked_rules": checked_rules,
        "supported_rules": supported_rules,
        "unverifiable_rules": unverifiable_rules,
        "contradicted_rules": contradicted_rules,
        "degraded_rules": degraded_rules,
        "omitted_rules": omitted_rules,
        "rule_verified_ratio": rule_verified_ratio,
        "page_avg_verified_ratio": page_avg_ratio,
        "incomplete_passed_page_count": len(incomplete_pages),
        "incomplete_passed_pages": incomplete_pages,
        "lowest_verified_pages": lowest_pages[:5],
    }


def _redact_paths_in_text(msg: str) -> str:
    s = (msg or "").strip()
    s = _WIN_PATH_RE.sub("<PATH>", s)
    s = _UNIX_PATH_RE.sub("<PATH>", s)
    return s


def _normalize_log_template(msg: str) -> str:
    s = _redact_paths_in_text(msg)
    s = _HEX_RE.sub("<HEX>", s)
    s = _NUM_RE.sub("<N>", s)
    return s[:140]


def analyze_run_log(log_path: Optional[Path], *, redact_paths: bool = False) -> Dict[str, Any]:
    """Parse run.log and cluster normalized WARNING / ERROR templates."""
    if log_path is None or not log_path.is_file():
        return {
            "present": False,
            "total_lines": 0,
            "warning_count": 0,
            "error_count": 0,
            "top_warnings": [],
            "top_errors": [],
        }

    total_lines = warning_count = error_count = 0
    warn_counts: collections.Counter[str] = collections.Counter()
    warn_samples: Dict[str, str] = {}
    err_counts: collections.Counter[str] = collections.Counter()
    err_samples: Dict[str, str] = {}

    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                total_lines += 1
                m = _LOG_LINE_RE.match(line.strip())
                if not m:
                    continue
                level, body = m.group(1), m.group(2).strip()
                tpl = _normalize_log_template(body)
                sample = _redact_paths_in_text(body)[:160] if redact_paths else body[:160]
                if level == "WARNING":
                    warning_count += 1
                    warn_counts[tpl] += 1
                    warn_samples.setdefault(tpl, sample)
                else:
                    error_count += 1
                    err_counts[tpl] += 1
                    err_samples.setdefault(tpl, sample)
    except OSError:
        return {
            "present": False,
            "total_lines": 0,
            "warning_count": 0,
            "error_count": 0,
            "top_warnings": [],
            "top_errors": [],
        }

    return {
        "present": True,
        "total_lines": total_lines,
        "warning_count": warning_count,
        "error_count": error_count,
        "top_warnings": [
            {"template": tpl, "count": cnt, "sample": warn_samples[tpl]}
            for tpl, cnt in warn_counts.most_common(8)
        ],
        "top_errors": [
            {"template": tpl, "count": cnt, "sample": err_samples[tpl]}
            for tpl, cnt in err_counts.most_common(8)
        ],
    }


def _extract_baseline_metrics(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Accept either an analyze report JSON or a legacy run_summary.json as baseline."""
    if "delivery" in raw and "semantic_health" in raw:
        deliv = raw.get("delivery") or {}
        sem = raw.get("semantic_health") or {}
        eff = raw.get("efficiency_and_billing") or {}
        usage = eff.get("usage") or {}
        meta = raw.get("meta") or {}
        return {
            "pass_rate": deliv.get("pass_rate"),
            "critic_first_pass_rate": deliv.get("critic_first_pass_rate"),
            "rule_verified_ratio": sem.get("rule_verified_ratio"),
            "incomplete_passed_page_count": sem.get("incomplete_passed_page_count"),
            "length_truncations": usage.get("length_truncations"),
            "retries": usage.get("retries"),
            "elapsed_seconds": meta.get("elapsed_seconds"),
            "calls": usage.get("calls"),
            "total_tokens": usage.get("total_tokens"),
        }
    # Legacy run_summary.json shape
    entries = raw.get("entries") or {}
    quality = raw.get("quality") or {}
    usage = raw.get("usage") or {}
    tot = int(entries.get("total") or 0)
    succ = int(entries.get("succeeded") or 0)
    skip = int(entries.get("skipped_resume") or 0)
    ev = int(quality.get("critic_evaluated") or 0)
    fp = int(quality.get("critic_first_pass") or 0)
    denom = tot if tot > 0 else (succ + int(entries.get("failed") or 0))
    return {
        "pass_rate": round((succ + skip) / denom, 4) if denom > 0 else None,
        "critic_first_pass_rate": round(fp / ev, 4) if ev > 0 else None,
        "rule_verified_ratio": quality.get("semantic_verified_ratio"),
        "incomplete_passed_page_count": quality.get("semantic_incomplete_pages"),
        "length_truncations": usage.get("length_truncations"),
        "retries": usage.get("retries"),
        "elapsed_seconds": raw.get("elapsed_seconds"),
        "calls": usage.get("calls"),
        "total_tokens": usage.get("total_tokens"),
    }


def compare_post_run_reports(baseline_raw: Dict[str, Any], current: Dict[str, Any]) -> Dict[str, Any]:
    """Compare current analyze report against a baseline analyze report or run_summary.json."""
    b = _extract_baseline_metrics(baseline_raw)
    c = _extract_baseline_metrics(current)
    regressions: List[str] = []
    improvements: List[str] = []
    deltas: Dict[str, Dict[str, Any]] = {}

    for key in (
        "pass_rate",
        "critic_first_pass_rate",
        "rule_verified_ratio",
        "incomplete_passed_page_count",
        "length_truncations",
        "retries",
        "elapsed_seconds",
        "calls",
        "total_tokens",
    ):
        bv, cv = b.get(key), c.get(key)
        delta = round(cv - bv, 4) if isinstance(bv, (int, float)) and isinstance(cv, (int, float)) else None
        deltas[key] = {"baseline": bv, "current": cv, "delta": delta}

    if (d := deltas["pass_rate"]["delta"]) is not None:
        if d < -0.001:
            regressions.append(f"pass_rate 下降: {b['pass_rate']} -> {c['pass_rate']} ({d:+.4f})")
        elif d > 0.001:
            improvements.append(f"pass_rate 提升: {b['pass_rate']} -> {c['pass_rate']} ({d:+.4f})")

    if (d := deltas["rule_verified_ratio"]["delta"]) is not None:
        if d < -0.01:
            regressions.append(f"rule_verified_ratio 下降: {b['rule_verified_ratio']} -> {c['rule_verified_ratio']} ({d:+.4f})")
        elif d > 0.01:
            improvements.append(f"rule_verified_ratio 提升: {b['rule_verified_ratio']} -> {c['rule_verified_ratio']} ({d:+.4f})")

    if (d := deltas["incomplete_passed_page_count"]["delta"]) is not None:
        if d > 0:
            regressions.append(f"盲审不完整通过页增加: {b['incomplete_passed_page_count']} -> {c['incomplete_passed_page_count']} (+{int(d)})")
        elif d < 0:
            improvements.append(f"盲审不完整通过页减少: {b['incomplete_passed_page_count']} -> {c['incomplete_passed_page_count']} ({int(d)})")

    if (d := deltas["length_truncations"]["delta"]) is not None:
        if d > 0:
            regressions.append(f"length_truncations 增加: {b['length_truncations']} -> {c['length_truncations']} (+{int(d)})")
        elif d < 0:
            improvements.append(f"length_truncations 减少: {b['length_truncations']} -> {c['length_truncations']} ({int(d)})")

    return {
        "passed": len(regressions) == 0,
        "regressions": regressions,
        "improvements": improvements,
        "deltas": deltas,
    }


def analyze_run_output(
    output_dir: str | Path,
    *,
    log_path: Optional[str | Path] = None,
    baseline_path: Optional[str | Path] = None,
    redact_paths: bool = False,
) -> Dict[str, Any]:
    """Analyze output_cases/ artifacts (all_test_cases.json, drafts/, run_summary.json, run.log)."""
    out_dir = Path(output_dir)
    raw_all = _load_json_safe(out_dir / "all_test_cases.json")
    if isinstance(raw_all, list):
        passed_assets = [x for x in raw_all if isinstance(x, dict)]
    elif isinstance(raw_all, dict):
        passed_assets = [x for x in (raw_all.get("features") or raw_all.get("items") or []) if isinstance(x, dict)]
    else:
        passed_assets = []

    draft_assets: List[Dict[str, Any]] = []
    drafts_dir = out_dir / "drafts"
    if drafts_dir.is_dir():
        for dp in sorted(drafts_dir.glob("*.json")):
            obj = _load_json_safe(dp)
            if isinstance(obj, dict):
                draft_assets.append(obj)

    summary = _load_json_safe(out_dir / "run_summary.json")
    summary = summary if isinstance(summary, dict) else {}

    eff_log_path = Path(log_path) if log_path else (out_dir / "run.log")
    log_stats = analyze_run_log(eff_log_path, redact_paths=redact_paths)

    sem_health = summarize_assets_semantic_health(passed_assets)

    # Quality signals across passed + draft pages
    first_fail_fixed = 0
    first_round_contradictions = 0
    stage2_invalidated = 0
    lint_totals: collections.Counter[str] = collections.Counter()
    applied_rules_pages = 0
    applied_rule_counts: collections.Counter[str] = collections.Counter()
    applied_rule_stats: Dict[str, Dict[str, Any]] = {}

    for asset in passed_assets:
        meta = asset.get("agent_metadata") or {}
        if any(not bool(h.get("passed", True)) for h in (meta.get("critic_history") or []) if isinstance(h, dict)):
            first_fail_fixed += 1

    for is_draft, asset in (
        *((False, a) for a in passed_assets),
        *((True, a) for a in draft_assets),
    ):
        meta = asset.get("agent_metadata") or {}
        contradicted_cnt = len(meta.get("rejected_samples") or [])
        first_round_contradictions += contradicted_cnt
        if meta.get("stage2_invalidated"):
            stage2_invalidated += 1
        by_code = ((meta.get("rule_lint") or {}).get("by_code") or {})
        if isinstance(by_code, dict):
            for code, info in by_code.items():
                if isinstance(info, dict) and info.get("count"):
                    lint_totals[str(code)] += int(info["count"])
        arules = [str(r) for r in (meta.get("applied_rules") or []) if r]
        if arules:
            applied_rules_pages += 1
            applied_rule_counts.update(arules)
            is_first_pass = bool(meta.get("critic_first_pass"))
            for rid in dict.fromkeys(arules):
                st = applied_rule_stats.setdefault(
                    rid,
                    {
                        "pages": 0,
                        "passed_pages": 0,
                        "first_pass_pages": 0,
                        "draft_pages": 0,
                        "contradicted_samples": 0,
                    },
                )
                st["pages"] += 1
                if is_draft:
                    st["draft_pages"] += 1
                else:
                    st["passed_pages"] += 1
                if is_first_pass:
                    st["first_pass_pages"] += 1
                st["contradicted_samples"] += contradicted_cnt

    # Delivery metrics
    s_entries = summary.get("entries") or {}
    s_quality = summary.get("quality") or {}
    skipped_resume = int(s_entries.get("skipped_resume") or 0)
    resumed_run = skipped_resume > 0
    passed_cnt = len(passed_assets)
    draft_cnt = len(draft_assets)
    failed_cnt = int(s_entries.get("failed")) if s_entries.get("failed") is not None else draft_cnt
    total_pages = int(s_entries.get("total")) if s_entries.get("total") else (passed_cnt + draft_cnt)
    pass_rate = round(passed_cnt / total_pages, 4) if total_pages > 0 else 0.0

    evaluated_cnt = int(s_quality.get("critic_evaluated") or (passed_cnt + draft_cnt))
    if s_quality.get("critic_first_pass") is not None:
        first_pass_cnt = int(s_quality["critic_first_pass"])
    else:
        first_pass_cnt = sum(
            1 for a in (*passed_assets, *draft_assets)
            if (a.get("agent_metadata") or {}).get("critic_first_pass")
        )
    first_pass_rate = round(first_pass_cnt / evaluated_cnt, 4) if evaluated_cnt > 0 else None

    if s_quality.get("avg_steps") is not None:
        avg_steps = float(s_quality["avg_steps"])
    else:
        all_eval = passed_assets + draft_assets
        avg_steps = round(
            sum(int((a.get("agent_metadata") or {}).get("steps_taken") or 1) for a in all_eval) / len(all_eval), 2
        ) if all_eval else 0.0

    # Efficiency & billing
    usage = dict(summary.get("usage") or {})
    stage_breakdown = dict(summary.get("llm_stage_breakdown") or {})
    if not stage_breakdown:
        raw_timings = [
            t for a in (*passed_assets, *draft_assets)
            for t in ((a.get("agent_metadata") or {}).get("llm_timings") or [])
            if isinstance(t, dict)
        ]
        if raw_timings:
            stage_breakdown = summarize_llm_timings(raw_timings)

    stage_calls_sum = sum(int(info.get("calls") or 0) for info in stage_breakdown.values() if isinstance(info, dict))
    usage_calls = int(usage.get("calls") or 0)
    billing_call_gap = (usage_calls - stage_calls_sum) if (usage_calls > 0 and stage_breakdown) else 0

    tot_pt = sum(int(info.get("prompt_tokens") or 0) for info in stage_breakdown.values() if isinstance(info, dict))
    tot_ct = sum(int(info.get("cached_tokens") or 0) for info in stage_breakdown.values() if isinstance(info, dict))
    tot_comp = sum(int(info.get("completion_tokens") or 0) for info in stage_breakdown.values() if isinstance(info, dict))
    tot_reas = sum(int(info.get("reasoning_tokens") or 0) for info in stage_breakdown.values() if isinstance(info, dict))

    top_slow = list(summary.get("top_slow_entries") or [])
    if not top_slow and (passed_assets or draft_assets):
        top_slow = [
            {
                "entry": a.get("feature_name", ""),
                "route": a.get("menu_path", ""),
                "duration_ms": int((a.get("agent_metadata") or {}).get("duration_ms") or 0),
                "steps": int((a.get("agent_metadata") or {}).get("steps_taken") or 1),
            }
            for a in sorted(
                (*passed_assets, *draft_assets),
                key=lambda x: int((x.get("agent_metadata") or {}).get("duration_ms") or 0),
                reverse=True,
            )[:5]
        ]

    # Automated alerts
    alerts: List[Dict[str, str]] = []
    if draft_cnt > 0 or failed_cnt > 0:
        alerts.append({
            "severity": "HIGH",
            "code": "DELIVERY_REJECTED_OR_FAILED",
            "message": f"存在 {draft_cnt} 个 drafts 隔离页 / {failed_cnt} 个失败入口未正式交付。",
        })
    if sem_health["contradicted_rules"] > 0:
        alerts.append({
            "severity": "HIGH",
            "code": "PASSED_WITH_CONTRADICTION",
            "message": f"已通过交付页中存在 {sem_health['contradicted_rules']} 条 CONTRADICTED 规则！",
        })
    truncs = int(usage.get("length_truncations") or 0)
    retries = int(usage.get("retries") or 0)
    if truncs >= 3:
        alerts.append({
            "severity": "HIGH",
            "code": "HIGH_TRUNCATIONS",
            "message": f"本次运行发生 {truncs} 次 max_tokens 长度截断（>= 3）。",
        })
    elif truncs > 0 or retries > 0:
        alerts.append({
            "severity": "MEDIUM",
            "code": "TRUNCATION_OR_RETRY_DETECTED",
            "message": f"本次运行存在截断 ({truncs}) 或网关重试 ({retries})。",
        })
    if sem_health["incomplete_passed_page_count"] > 0:
        alerts.append({
            "severity": "MEDIUM",
            "code": "SEMANTIC_INCOMPLETE_PASSED",
            "message": f"{sem_health['incomplete_passed_page_count']} 个已通过页存在盲审漏判/降级/正文跳过或缺失。",
        })
    if billing_call_gap != 0:
        alerts.append({
            "severity": "MEDIUM",
            "code": "BILLING_STAGE_GAP",
            "message": f"账单口径差异：usage.calls={usage_calls}，各阶段汇总={stage_calls_sum}（差值 {billing_call_gap:+d}）。",
        })
    if log_stats["error_count"] > 0:
        alerts.append({
            "severity": "MEDIUM",
            "code": "LOG_ERRORS_DETECTED",
            "message": f"run.log 捕获 {log_stats['error_count']} 条 ERROR 日志。",
        })
    if sem_health["anchor_only_unchecked_rules"] > 0:
        alerts.append({
            "severity": "LOW",
            "code": "ANCHOR_ONLY_UNCHECKED_RULES",
            "message": f"有 {sem_health['anchor_only_unchecked_rules']} 条非推演规则未进入盲审（通常因缺少行号/符号无法抽片段）。",
        })
    if stage2_invalidated > 0:
        alerts.append({
            "severity": "LOW",
            "code": "STAGE2_INVALIDATIONS",
            "message": f"{stage2_invalidated} 页在 Stage 1 PATCH 后触发了投机 Stage 2 失效重跑。",
        })

    proj_root_raw = str(summary.get("project_root") or "")
    report: Dict[str, Any] = {
        "meta": {
            "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "output_dir": "<redacted>" if redact_paths else out_dir.as_posix(),
            "project_root": "<redacted>" if (redact_paths and proj_root_raw) else proj_root_raw,
            "mode": str(summary.get("mode") or "unknown"),
            "workers": summary.get("workers"),
            "elapsed_seconds": summary.get("elapsed_seconds"),
            "resumed_run": resumed_run,
            "skipped_resume": skipped_resume,
        },
        "delivery": {
            "total_pages": total_pages,
            "passed_pages": passed_cnt,
            "draft_pages": draft_cnt,
            "failed_entries_count": failed_cnt,
            "pass_rate": pass_rate,
            "critic_evaluated": evaluated_cnt,
            "critic_first_pass": first_pass_cnt,
            "critic_first_pass_rate": first_pass_rate,
            "avg_steps": avg_steps,
        },
        "semantic_health": sem_health,
        "quality_signals": {
            "first_fail_then_fixed_pages": first_fail_fixed,
            "first_round_contradictions_caught": first_round_contradictions,
            "stage2_invalidated_pages": stage2_invalidated,
            "rule_lint_totals": dict(lint_totals),
            "applied_rules_pages": applied_rules_pages,
            "applied_rule_counts": dict(applied_rule_counts),
            "applied_rule_stats": {
                rid: {
                    **st,
                    "pass_rate": round(st["passed_pages"] / st["pages"], 4) if st["pages"] else 0.0,
                    "first_pass_rate": round(st["first_pass_pages"] / st["pages"], 4) if st["pages"] else 0.0,
                }
                for rid, st in sorted(applied_rule_stats.items(), key=lambda kv: (-kv[1]["pages"], kv[0]))
            },
        },
        "efficiency_and_billing": {
            "usage": usage,
            "stage_calls_sum": stage_calls_sum,
            "billing_call_gap": billing_call_gap,
            "prompt_cache_hit_rate": round(tot_ct / tot_pt, 4) if tot_pt > 0 else None,
            "reasoning_token_share": round(tot_reas / tot_comp, 4) if tot_comp > 0 else None,
            "llm_stage_breakdown": stage_breakdown,
            "top_slow_entries": top_slow,
        },
        "log_analysis": log_stats,
        "alerts": alerts,
    }

    if baseline_path is not None:
        bp = Path(baseline_path)
        if not bp.is_file():
            raise FileNotFoundError(f"Baseline file not found: {bp}")
        try:
            base_obj = json.loads(bp.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Invalid baseline JSON ({bp}): {exc}") from exc
        if not isinstance(base_obj, dict):
            raise ValueError(f"Baseline JSON must be an object: {bp}")
        comp = compare_post_run_reports(base_obj, report)
        comp["baseline_path"] = "<redacted>" if redact_paths else bp.as_posix()
        report["comparison"] = comp

    return report


def format_console_health_line(report: Dict[str, Any]) -> str:
    """Format a concise 1-line post-run health summary for CLI stdout."""
    meta = report.get("meta") or {}
    deliv = report.get("delivery") or {}
    sem = report.get("semantic_health") or {}
    eff = report.get("efficiency_and_billing") or {}
    usage = eff.get("usage") or {}
    log_st = report.get("log_analysis") or {}
    ratio_txt = f"{sem['rule_verified_ratio'] * 100:.1f}%" if isinstance(sem.get("rule_verified_ratio"), (int, float)) else "-"
    inc = int(sem.get("incomplete_passed_page_count") or 0)
    gap = int(eff.get("billing_call_gap") or 0)
    parts = [
        f"规则实证率={ratio_txt} ({sem.get('supported_rules', 0)}/{sem.get('checked_rules', 0)})",
        f"盲审不完整通过页={inc}/{deliv.get('passed_pages', 0)}",
        f"截断/重试={usage.get('length_truncations', 0)}/{usage.get('retries', 0)}",
    ]
    if meta.get("resumed_run"):
        parts.append(f"续跑切片(跳过{meta.get('skipped_resume', 0)}页)")
    if gap != 0:
        parts.append(f"账单差值={gap:+d}")
    if log_st.get("present"):
        parts.append(f"日志WARN/ERR={log_st.get('warning_count', 0)}/{log_st.get('error_count', 0)}")
    return " | ".join(parts)


def format_post_run_markdown(report: Dict[str, Any]) -> str:
    """Render a concise Markdown post-run health & log analysis report."""
    meta = report.get("meta") or {}
    deliv = report.get("delivery") or {}
    sem = report.get("semantic_health") or {}
    qual = report.get("quality_signals") or {}
    eff = report.get("efficiency_and_billing") or {}
    usage = eff.get("usage") or {}
    log_st = report.get("log_analysis") or {}
    alerts = report.get("alerts") or []

    def _pct(val: Any) -> str:
        return f"{val * 100:.1f}%" if isinstance(val, (int, float)) else "-"

    lines = [
        "# Code2Req 产后健康与日志分析报告 (`analyze_report.md`)",
        "",
        f"- **产物目录**: `{meta.get('output_dir', '')}` | **模式**: `{meta.get('mode', '-')}` | **并发**: `{meta.get('workers', '-')}` | **墙钟**: `{meta.get('elapsed_seconds', '-')}s`",
        "",
    ]
    if meta.get("resumed_run"):
        lines.extend([
            f"> **注意**：本次为 `--resume` 续跑（跳过 `{meta.get('skipped_resume', 0)}` 页），账单（calls/tokens/墙钟）与 Critic 首过率仅反映本次续跑切片，交付与盲审指标为全量汇总。",
            "",
        ])

    lines.extend([
        "## 一、核心指标总览",
        "",
        "| 维度 | 指标 | 数值 |",
        "| :--- | :--- | :--- |",
        f"| **交付** | 通过 / 总数 (`drafts` / 失败) | `{deliv.get('passed_pages', 0)} / {deliv.get('total_pages', 0)}` ({_pct(deliv.get('pass_rate'))}) · drafts `{deliv.get('draft_pages', 0)}` · 失败 `{deliv.get('failed_entries_count', 0)}` |",
        f"| **Critic** | 首过率 / 平均步数 | `{deliv.get('critic_first_pass', 0)} / {deliv.get('critic_evaluated', 0)}` ({_pct(deliv.get('critic_first_pass_rate'))}) · 均步 `{deliv.get('avg_steps', 0)}` |",
        f"| **盲审实证** | 规则汇总实证率 (`SUPPORTED`/`checked`) | `{sem.get('supported_rules', 0)} / {sem.get('checked_rules', 0)}` ({_pct(sem.get('rule_verified_ratio'))}) · 页均 `{sem.get('page_avg_verified_ratio', '-')}` |",
        f"| **盲审完整性** | 漏判/降级/跳过通过页 | **`{sem.get('incomplete_passed_page_count', 0)}` 页**（omitted `{sem.get('omitted_rules', 0)}`, degraded `{sem.get('degraded_rules', 0)}`, unchecked `{sem.get('anchor_only_unchecked_rules', 0)}`） |",
        f"| **纠错与作废** | 首败修通 / 首轮拦矛盾 / Stage2 作废 | `{qual.get('first_fail_then_fixed_pages', 0)}` 页 / `{qual.get('first_round_contradictions_caught', 0)}` 条 / `{qual.get('stage2_invalidated_pages', 0)}` 页 |",
        f"| **用量与账单** | 调用数 / 总 Token / 截断 / 重试 | `{usage.get('calls', 0)}` 次（账单差值 `{eff.get('billing_call_gap', 0):+d}`）· `{(usage.get('total_tokens') or 0) / 1e6:.2f}M` · 截断 `{usage.get('length_truncations', 0)}` · 重试 `{usage.get('retries', 0)}` |",
        f"| **缓存与推理** | Prompt 缓存命中率 / 推理 Token 占比 | `{_pct(eff.get('prompt_cache_hit_rate'))}` / `{_pct(eff.get('reasoning_token_share'))}` |",
        "",
    ])

    if alerts:
        lines.extend(["## 二、自动体检告警", ""])
        for al in alerts:
            lines.append(f"- **[{al['severity']}] `{al['code']}`**: {al['message']}")
        lines.append("")
    else:
        lines.extend(["## 二、自动体检告警", "", "> 未发现异常告警，本次运行健康。", ""])

    inc_pages = sem.get("incomplete_passed_pages") or []
    if inc_pages:
        lines.extend([
            "## 三、盲审不完整的已通过页面（0 门槛明细）",
            "",
            "| 页面 | 路由 | 规则/已审 | 实证率 | 跳过码 | 漏判/降级规则 |",
            "| :--- | :--- | :---: | :---: | :--- | :--- |",
        ])
        for p in inc_pages:
            skips = ", ".join(p.get("skip_codes") or []) or "-"
            bad_r = ", ".join([*(p.get("omitted_rules") or []), *(p.get("degraded_rules") or [])]) or "-"
            lines.append(f"| {p['page']} | `{p['route']}` | {p['rules']}/{p['checked']} | {p['ratio']} | `{skips}` | {bad_r} |")
        lines.append("")

    sb = eff.get("llm_stage_breakdown") or {}
    if sb:
        lines.extend([
            "## 四、LLM 分阶段成本与耗时拆解",
            "",
            "| 阶段 | 调用数 | 累计耗时 (s) | Prompt Tok | 缓存命中率 | Completion Tok | 推理占比 |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
        ])
        for st, info in sb.items():
            pt = int(info.get("prompt_tokens") or 0)
            ct = int(info.get("cached_tokens") or 0)
            cp = int(info.get("completion_tokens") or 0)
            rt = int(info.get("reasoning_tokens") or 0)
            lines.append(
                f"| `{st}` | {info.get('calls', 0)} | {(info.get('elapsed_ms') or 0) / 1000:.1f} | "
                f"{pt:,} | {(ct / pt * 100):.1f}% | {cp:,} | {(rt / cp * 100) if cp else 0.0:.1f}% |"
                if pt > 0 else
                f"| `{st}` | {info.get('calls', 0)} | {(info.get('elapsed_ms') or 0) / 1000:.1f} | 0 | - | {cp:,} | {(rt / cp * 100) if cp else 0.0:.1f}% |"
            )
        lines.append("")

    if log_st.get("present"):
        lines.extend([
            f"## 五、运行日志聚类（`run.log`: 共 {log_st['total_lines']} 行，WARNING={log_st['warning_count']}，ERROR={log_st['error_count']}）",
            "",
        ])
        for title, bucket in (("高频 ERROR", log_st.get("top_errors") or []), ("高频 WARNING", log_st.get("top_warnings") or [])):
            if bucket:
                lines.append(f"### {title}")
                for item in bucket:
                    lines.append(f"- `{item['count']}x` {item['template']}")
                lines.append("")

    comp = report.get("comparison")
    if isinstance(comp, dict):
        lines.extend([
            f"## 六、与基线对比（结论: **{'PASS' if comp.get('passed') else 'REGRESSION'}**）",
            "",
            "| 指标 | 基线 | 当前 | 变化 |",
            "| :--- | :---: | :---: | :---: |",
        ])
        for k, d in (comp.get("deltas") or {}).items():
            lines.append(f"| `{k}` | {d.get('baseline')} | {d.get('current')} | {d.get('delta')} |")
        if comp.get("regressions"):
            lines.append("")
            lines.append("**退化项**:")
            for r in comp["regressions"]:
                lines.append(f"- {r}")
        if comp.get("improvements"):
            lines.append("")
            lines.append("**改善项**:")
            for im in comp["improvements"]:
                lines.append(f"- {im}")
        lines.append("")

    rule_stats = qual.get("applied_rule_stats") or {}
    if rule_stats:
        lines.extend([
            "## 规则集效能统计（`applied_rules`）",
            "",
            "| 规则 ID | 命中页 | 通过率 | 首过率 | drafts | 首轮矛盾样本 |",
            "| :--- | :---: | :---: | :---: | :---: | :---: |",
        ])
        for rid, st in rule_stats.items():
            lines.append(
                f"| `{rid}` | {st.get('pages', 0)} | {_pct(st.get('pass_rate'))} | "
                f"{_pct(st.get('first_pass_rate'))} | {st.get('draft_pages', 0)} | {st.get('contradicted_samples', 0)} |"
            )
        lines.append("")

    return "\n".join(lines)


def write_post_run_reports(
    report: Dict[str, Any],
    *,
    md_path: Optional[str | Path] = None,
    json_path: Optional[str | Path] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Atomically write Markdown and/or JSON post-run analysis reports."""
    written_md = written_json = None
    if md_path is not None:
        mp = str(md_path)
        atomic_write_text(mp, format_post_run_markdown(report))
        written_md = mp
    if json_path is not None:
        jp = str(json_path)
        atomic_write_json(jp, report)
        written_json = jp
    return written_md, written_json
