"""Unified zero-LLM offline diagnostics: pre-run audit, golden suite, post-run health, and A/B/C learner."""
from __future__ import annotations

import collections
import datetime
import json
import os
import re
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..runtime.llm import summarize_llm_timings
from ..substrate.codegraph import CodeGraphStore
from ..substrate.discovery import ClientDiscoverer, PathNormalizer
from ..substrate.workspace import RepoIndex, atomic_write_json, atomic_write_text, load_project_config

_SEMANTIC_SKIP_CODES = frozenset({
    "SEMANTIC_OMITTED",
    "SEMANTIC_BATCH_SKIPPED",
    "SEMANTIC_VERIFIER_SKIPPED",
    "SEMANTIC_BODY_CHECK_SKIPPED",
})

_BUCKET_A_CODES = frozenset({
    "SEMANTIC_UNVERIFIABLE",
    "SEMANTIC_BATCH_SKIPPED",
    "SEMANTIC_OMITTED",
    "SEMANTIC_VERIFIER_SKIPPED",
    "SEMANTIC_BODY_CHECK_SKIPPED",
    "UNOBSERVED_ANCHOR",
    "ANCHOR_LINE_UNOBSERVED",
    "ANCHOR_LINE_OUT_OF_RANGE",
    "ANCHOR_SYMBOL_NOT_FOUND",
    "MISSING_SOURCE_ANCHOR",
    "HIGH_ANOMALY_ALL_INFERRED",
    "RULE_LINT_MISSING_CONST_DEF",
})

_LOG_LINE_RE = re.compile(r"^\d{2}:\d{2}:\d{2}\s+\[(WARNING|ERROR|CRITICAL)\]\s+(?:\[[^\]]*\]\s+)?(.*)$")
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s'\"]+")
_UNIX_PATH_RE = re.compile(r"(?:/[\w.-]+){2,}")
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{12,}\b")
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_CTRL_FILE_RE = re.compile(r"controller\.(?:java|kt|cs|py|go|ts|js)$", re.I)


def _asset_meta(asset: Dict[str, Any]) -> Dict[str, Any]:
    meta = asset.get("metadata")
    if isinstance(meta, dict):
        return meta
    legacy = asset.get("agent_metadata")
    return legacy if isinstance(legacy, dict) else {}


def _load_json_optional(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _load_passed_and_drafts(output_dir: Path) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    raw_all = _load_json_optional(output_dir / "all_test_cases.json")
    if isinstance(raw_all, list):
        passed = [dict(x) for x in raw_all if isinstance(x, dict)]
    elif isinstance(raw_all, dict):
        passed = [dict(x) for x in (raw_all.get("features") or raw_all.get("items") or []) if isinstance(x, dict)]
    else:
        passed = []

    drafts: List[Dict[str, Any]] = []
    drafts_dir = output_dir / "drafts"
    if drafts_dir.is_dir():
        for dp in sorted(drafts_dir.glob("*.json")):
            obj = _load_json_optional(dp)
            if isinstance(obj, dict):
                drafts.append(dict(obj))
    return passed, drafts


# ---------------------------------------------------------------------------
# 1. Pre-Run Static Audit & Golden Fixtures Gate
# ---------------------------------------------------------------------------

def run_pre_audit(
    project_root: str | Path,
    *,
    client_dir: Optional[str] = None,
    framework: str = "auto",
    include_standalone: bool = False,
) -> Dict[str, Any]:
    """Zero-LLM static conservation audit for entries, routes, cross-tier edges, and unmatched prefixes."""
    proj = os.path.realpath(os.path.abspath(str(project_root)))
    cfg = load_project_config(proj)
    ridx = RepoIndex(proj)
    cg = CodeGraphStore(proj, repo_index=ridx)
    disc = ClientDiscoverer(proj, client_root=client_dir, framework=framework, config=cfg)
    norm = PathNormalizer.auto_detect(proj, disc.client_root, config=cfg, repo_index=ridx)

    entries = disc.discover_entries(include_standalone=include_standalone)
    routes = cg.list_routes()
    ctrl_files = sum(1 for f in ridx.all_files() if _CTRL_FILE_RE.search(f.name_lower))
    routed_map = {e.component_path.replace("\\", "/"): (e.entry_title, e.route_path) for e in entries if not e.is_standalone}

    zero_calls = matched_be_entries = unmatched_calls_total = cross_tier_total = 0
    matched_route_ids: set[str] = set()
    unmatched_pfx: collections.Counter[str] = collections.Counter()

    with cg:
        for entry in entries:
            ev = disc.extract_entry_evidence(entry, routed_components=routed_map)
            entry_matched = False
            if not ev.network_calls:
                zero_calls += 1
            for call in ev.network_calls:
                if norm.is_ignored(call.path):
                    continue
                hit = norm.match_route(call.method, call.path, routes)
                if hit is not None:
                    entry_matched = True
                    matched_route_ids.add(hit.node_id)
                else:
                    unmatched_calls_total += 1
                    segs = [s for s in call.path.strip("/").split("/") if s]
                    if segs:
                        unmatched_pfx[f"/{segs[0]}"] += 1

            client_rel_proj = []
            for cf in (entry.component_path, *ev.aggregated_components):
                abs_cf = os.path.join(disc.client_root, cf)
                if os.path.isfile(abs_cf):
                    client_rel_proj.append(os.path.relpath(abs_cf, proj).replace("\\", "/"))
            ct_targets = cg.discover_cross_tier_targets(client_rel_proj)
            if ct_targets:
                entry_matched = True
                cross_tier_total += len(ct_targets)
            if entry_matched:
                matched_be_entries += 1

    clusters: List[Dict[str, Any]] = []
    if ctrl_files >= 5 and len(routes) <= 2:
        clusters.append({
            "code": "STALE_CODEGRAPH_INDEX",
            "severity": "HIGH",
            "message": f"检测到 {ctrl_files} 个后端 Controller，但 CodeGraph 仅索引 {len(routes)} 条路由，请先运行 `codegraph init`。",
        })
    if len(entries) == 0 and len(routes) >= 3:
        clusters.append({
            "code": "ZERO_CLIENT_ENTRIES",
            "severity": "HIGH",
            "message": f"后端已索引 {len(routes)} 条路由但前端扫描为 0 入口，请检查 --client-dir 或 --framework。",
        })
    if len(routes) >= 5 and len(entries) > zero_calls and (matched_be_entries / max(1, len(entries) - zero_calls)) < 0.5:
        clusters.append({
            "code": "LOW_ROUTE_MATCH_RATE",
            "severity": "HIGH",
            "message": f"路由匹配率偏低 ({matched_be_entries}/{len(entries) - zero_calls})，高频未匹配前缀: {dict(unmatched_pfx.most_common(3))}",
        })

    suggested_yaml = ""
    if unmatched_pfx:
        top_pfxs = [p for p, _ in unmatched_pfx.most_common(3)]
        suggested_yaml = f"routing:\n  strip_prefixes: {json.dumps(top_pfxs, ensure_ascii=False)}\n"

    return {
        "project_root": proj,
        "client_root": disc.client_root,
        "framework": disc.framework,
        "metrics": {
            "total_entries": len(entries),
            "registered_routes": len(routes),
            "backend_controller_files": ctrl_files,
            "zero_call_entries": zero_calls,
            "matched_be_entries": matched_be_entries,
            "matched_unique_routes": len(matched_route_ids),
            "cross_tier_targets": cross_tier_total,
            "unmatched_calls_total": unmatched_calls_total,
            "unmatched_prefix_counts": dict(unmatched_pfx.most_common(10)),
        },
        "clusters": clusters,
        "suggested_config_yaml": suggested_yaml,
    }


def _materialize_fixture_graph(fixture_dir: Path) -> None:
    graph_json = fixture_dir / "fixture_graph.json"
    if not graph_json.is_file():
        return
    spec = json.loads(graph_json.read_text(encoding="utf-8"))
    cg_dir = fixture_dir / ".codegraph"
    cg_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(cg_dir / "codegraph.db")
    conn.execute(
        "CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT, name TEXT, qualified_name TEXT, "
        "file_path TEXT, language TEXT, start_line INT, end_line INT)"
    )
    conn.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, target TEXT, kind TEXT, metadata TEXT)")
    conn.executemany(
        "INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                n["id"], n["kind"], n["name"], n.get("qualified_name", n["name"]),
                n["file_path"], n.get("language", "java"), n.get("start_line", 1), n.get("end_line", 20),
            )
            for n in spec.get("nodes", [])
        ],
    )
    conn.executemany(
        "INSERT INTO edges (source, target, kind, metadata) VALUES (?, ?, ?, ?)",
        [
            (e["source"], e["target"], e["kind"], json.dumps(e["metadata"]) if isinstance(e.get("metadata"), dict) else e.get("metadata"))
            for e in spec.get("edges", [])
        ],
    )
    conn.commit()
    conn.close()


def run_golden_suite(golden_root: str | Path) -> Tuple[bool, Dict[str, Dict[str, Any]]]:
    """Run zero-LLM pre-audit against golden fixture directories with min/max metric bounds."""
    groot = Path(golden_root)
    if not groot.is_dir():
        return False, {"_error": {"passed": False, "summary": f"黄金基准目录不存在: {groot}"}}

    all_passed = True
    details: Dict[str, Dict[str, Any]] = {}
    for entry in sorted(groot.iterdir()):
        exp_path = entry / "expected_baseline.json"
        if not entry.is_dir() or not exp_path.is_file():
            continue
        exp = json.loads(exp_path.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory(prefix=f"code2req_golden_{entry.name}_") as tmp:
            copy_dir = Path(tmp) / entry.name
            shutil.copytree(entry, copy_dir)
            _materialize_fixture_graph(copy_dir)
            rep = run_pre_audit(copy_dir, include_standalone=bool(exp.get("include_standalone", False)))

        metrics = rep["metrics"]
        failures: List[str] = []
        for k, min_val in (exp.get("min_metrics") or {}).items():
            if k in metrics and isinstance(metrics[k], (int, float)) and metrics[k] < min_val:
                failures.append(f"{k}: {metrics[k]} < min {min_val}")
        for k, max_val in (exp.get("max_metrics") or {}).items():
            if k in metrics and isinstance(metrics[k], (int, float)) and metrics[k] > max_val:
                failures.append(f"{k}: {metrics[k]} > max {max_val}")

        passed = len(failures) == 0
        all_passed = all_passed and passed
        details[entry.name] = {
            "passed": passed,
            "summary": "PASS" if passed else "; ".join(failures),
            "metrics": metrics,
            "failures": failures,
        }
    return all_passed, details


# ---------------------------------------------------------------------------
# 2. Post-Run Health, Billing, Log Clustering & Applied Rules Analyzer
# ---------------------------------------------------------------------------

def _redact_paths_in_text(msg: str) -> str:
    s = (msg or "").strip()
    s = _WIN_PATH_RE.sub("<PATH>", s)
    return _UNIX_PATH_RE.sub("<PATH>", s)


def _normalize_log_template(msg: str) -> str:
    s = _redact_paths_in_text(msg)
    s = _HEX_RE.sub("<HEX>", s)
    s = _NUM_RE.sub("<N>", s)
    return s[:140]


def analyze_run_log(log_path: Optional[Path], *, redact_paths: bool = False) -> Dict[str, Any]:
    if log_path is None or not log_path.is_file():
        return {"present": False, "total_lines": 0, "warning_count": 0, "error_count": 0, "top_warnings": [], "top_errors": []}
    total = warn_cnt = err_cnt = 0
    w_counts: collections.Counter[str] = collections.Counter()
    e_counts: collections.Counter[str] = collections.Counter()
    w_samples: Dict[str, str] = {}
    e_samples: Dict[str, str] = {}
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                total += 1
                m = _LOG_LINE_RE.match(line.strip())
                if not m:
                    continue
                level, body = m.group(1), m.group(2).strip()
                tpl = _normalize_log_template(body)
                sample = _redact_paths_in_text(body)[:160] if redact_paths else body[:160]
                if level == "WARNING":
                    warn_cnt += 1
                    w_counts[tpl] += 1
                    w_samples.setdefault(tpl, sample)
                else:
                    err_cnt += 1
                    e_counts[tpl] += 1
                    e_samples.setdefault(tpl, sample)
    except OSError:
        return {"present": False, "total_lines": 0, "warning_count": 0, "error_count": 0, "top_warnings": [], "top_errors": []}

    return {
        "present": True,
        "total_lines": total,
        "warning_count": warn_cnt,
        "error_count": err_cnt,
        "top_warnings": [{"template": t, "count": c, "sample": w_samples[t]} for t, c in w_counts.most_common(8)],
        "top_errors": [{"template": t, "count": c, "sample": e_samples[t]} for t, c in e_counts.most_common(8)],
    }


def _is_degraded(v: Dict[str, Any]) -> bool:
    if v.get("degraded") is True:
        return True
    if "degraded" in v:
        return False
    return str(v.get("reason") or "").startswith("局部降级:")


def _is_omitted(v: Dict[str, Any]) -> bool:
    if v.get("omitted") is True:
        return True
    if "omitted" in v:
        return False
    return str(v.get("reason") or "").startswith("盲审器未返回")


def summarize_semantic_health(passed_assets: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    total_rules = inferred_rules = anchor_only_unchecked = 0
    checked = supported = unverifiable = contradicted = degraded = omitted = 0
    page_ratios: List[float] = []
    incomplete_pages: List[Dict[str, Any]] = []
    lowest_pages: List[Dict[str, Any]] = []

    for asset in passed_assets:
        meta = _asset_meta(asset)
        if meta.get("critic_passed") is False:
            continue
        page = str(asset.get("feature_name") or asset.get("menu_path") or "unknown")
        route = str(asset.get("menu_path") or "")
        rules = [r for r in (asset.get("business_rules") or []) if isinstance(r, dict)]
        verdicts = [v for v in (meta.get("semantic_verdicts") or []) if isinstance(v, dict)]
        ratio = meta.get("semantic_verified_ratio")
        if isinstance(ratio, (int, float)):
            page_ratios.append(float(ratio))

        verdict_ids = {
            str(v.get("rule_id") or "").strip().upper()
            for v in verdicts
            if str(v.get("rule_id") or "").strip().upper() not in ("", "SRS_BODY")
        }

        non_inferred = 0
        for idx, r in enumerate(rules, 1):
            total_rules += 1
            anchor_txt = str(r.get("code_anchor") or "")
            if r.get("verification_tier") == "INFERRED" or "契约推演" in anchor_txt:
                inferred_rules += 1
                continue
            non_inferred += 1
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
            checked += 1
            vd = str(v.get("verdict") or "").upper()
            if vd == "SUPPORTED":
                supported += 1
            elif vd == "CONTRADICTED":
                contradicted += 1
            else:
                unverifiable += 1
            if _is_degraded(v):
                degraded += 1
                page_degraded.append(rid or rid_u)
            if _is_omitted(v):
                omitted += 1
                page_omitted.append(rid or rid_u)

        last_s1_findings: List[Dict[str, Any]] = []
        for h in (meta.get("critic_history") or []):
            if isinstance(h, dict) and h.get("stage") == "STAGE1_SRS":
                last_s1_findings = [f for f in (h.get("findings") or []) if isinstance(f, dict)]
        skip_codes = sorted({str(f.get("code") or "") for f in last_s1_findings if str(f.get("code") or "") in _SEMANTIC_SKIP_CODES})

        missing_verdicts = non_inferred > 0 and (not verdict_ids or ratio is None)
        if skip_codes or page_omitted or page_degraded or missing_verdicts:
            incomplete_pages.append({
                "page": page, "route": route, "rules": len(rules), "checked": page_checked,
                "ratio": ratio, "skip_codes": skip_codes, "omitted_rules": page_omitted, "degraded_rules": page_degraded,
            })
        if isinstance(ratio, (int, float)) and float(ratio) < 1.0:
            lowest_pages.append({"page": page, "route": route, "ratio": round(float(ratio), 4), "rules": len(rules), "checked": page_checked})

    lowest_pages.sort(key=lambda x: (x["ratio"], x["page"]))
    return {
        "total_rules": total_rules,
        "inferred_rules": inferred_rules,
        "anchor_only_unchecked_rules": anchor_only_unchecked,
        "checked_rules": checked,
        "supported_rules": supported,
        "unverifiable_rules": unverifiable,
        "contradicted_rules": contradicted,
        "degraded_rules": degraded,
        "omitted_rules": omitted,
        "rule_verified_ratio": round(supported / checked, 4) if checked > 0 else None,
        "page_avg_verified_ratio": round(sum(page_ratios) / len(page_ratios), 4) if page_ratios else None,
        "incomplete_passed_page_count": len(incomplete_pages),
        "incomplete_passed_pages": incomplete_pages,
        "lowest_verified_pages": lowest_pages[:5],
    }


def _extract_baseline_metrics(raw: Dict[str, Any]) -> Dict[str, Any]:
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
    entries = raw.get("entries") or {}
    quality = raw.get("quality") or {}
    usage = raw.get("usage") or {}
    tot = int(entries.get("total") or 0)
    succ = int(entries.get("passed") if entries.get("passed") is not None else (entries.get("succeeded") or 0))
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


def compare_post_reports(baseline_raw: Dict[str, Any], current: Dict[str, Any]) -> Dict[str, Any]:
    b, c = _extract_baseline_metrics(baseline_raw), _extract_baseline_metrics(current)
    regressions: List[str] = []
    improvements: List[str] = []
    deltas: Dict[str, Dict[str, Any]] = {}
    for k in (
        "pass_rate", "critic_first_pass_rate", "rule_verified_ratio",
        "incomplete_passed_page_count", "length_truncations", "retries",
        "elapsed_seconds", "calls", "total_tokens",
    ):
        bv, cv = b.get(k), c.get(k)
        delta = round(cv - bv, 4) if isinstance(bv, (int, float)) and isinstance(cv, (int, float)) else None
        deltas[k] = {"baseline": bv, "current": cv, "delta": delta}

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

    return {"passed": len(regressions) == 0, "regressions": regressions, "improvements": improvements, "deltas": deltas}


def run_post_analyze(
    output_dir: str | Path,
    *,
    log_path: Optional[str | Path] = None,
    baseline_path: Optional[str | Path] = None,
    redact_paths: bool = False,
) -> Dict[str, Any]:
    """Zero-LLM post-run health, semantic completeness, billing, log clustering, and rule effectiveness audit."""
    out_dir = Path(output_dir)
    passed_assets, draft_assets = _load_passed_and_drafts(out_dir)
    summary = _load_json_optional(out_dir / "run_summary.json")
    summary = summary if isinstance(summary, dict) else {}
    log_stats = analyze_run_log(Path(log_path) if log_path else (out_dir / "run.log"), redact_paths=redact_paths)
    sem_health = summarize_semantic_health(passed_assets)

    first_fail_fixed = first_round_contradictions = 0
    lint_totals: collections.Counter[str] = collections.Counter()
    applied_rules_pages = 0
    applied_rule_counts: collections.Counter[str] = collections.Counter()
    applied_rule_stats: Dict[str, Dict[str, Any]] = {}

    for asset in passed_assets:
        meta = _asset_meta(asset)
        if any(not bool(h.get("passed", True)) for h in (meta.get("critic_history") or []) if isinstance(h, dict)):
            first_fail_fixed += 1

    for is_draft, asset in (*((False, a) for a in passed_assets), *((True, a) for a in draft_assets)):
        meta = _asset_meta(asset)
        c_cnt = len(meta.get("rejected_samples") or [])
        first_round_contradictions += c_cnt
        by_code = (meta.get("rule_lint") or {}).get("by_code") or {}
        if isinstance(by_code, dict):
            for code, info in by_code.items():
                if isinstance(info, dict) and info.get("count"):
                    lint_totals[str(code)] += int(info["count"])
        arules = [str(r) for r in (meta.get("applied_rules") or []) if r]
        if arules:
            applied_rules_pages += 1
            applied_rule_counts.update(arules)
            is_fp = bool(meta.get("critic_first_pass"))
            for rid in dict.fromkeys(arules):
                st = applied_rule_stats.setdefault(rid, {
                    "pages": 0, "passed_pages": 0, "first_pass_pages": 0, "draft_pages": 0, "contradicted_samples": 0,
                })
                st["pages"] += 1
                st["draft_pages" if is_draft else "passed_pages"] += 1
                if is_fp:
                    st["first_pass_pages"] += 1
                st["contradicted_samples"] += c_cnt

    s_entries = summary.get("entries") or {}
    s_quality = summary.get("quality") or {}
    skipped_resume = int(s_entries.get("skipped_resume") or 0)
    resumed_run = skipped_resume > 0
    passed_cnt, draft_cnt = len(passed_assets), len(draft_assets)
    failed_cnt = int(s_entries.get("failed")) if s_entries.get("failed") is not None else draft_cnt
    total_pages = int(s_entries.get("total")) if s_entries.get("total") else (passed_cnt + draft_cnt)
    pass_rate = round(passed_cnt / total_pages, 4) if total_pages > 0 else 0.0

    evaluated_cnt = int(s_quality.get("critic_evaluated") or (passed_cnt + draft_cnt))
    first_pass_cnt = (
        int(s_quality["critic_first_pass"])
        if s_quality.get("critic_first_pass") is not None
        else sum(1 for a in (*passed_assets, *draft_assets) if _asset_meta(a).get("critic_first_pass"))
    )
    first_pass_rate = round(first_pass_cnt / evaluated_cnt, 4) if evaluated_cnt > 0 else None

    usage = dict(summary.get("usage") or {})
    stage_breakdown = dict(summary.get("llm_stage_breakdown") or {})
    if not stage_breakdown:
        raw_timings = [t for a in (*passed_assets, *draft_assets) for t in (_asset_meta(a).get("llm_timings") or []) if isinstance(t, dict)]
        if raw_timings:
            stage_breakdown = summarize_llm_timings(raw_timings)

    stage_calls_sum = sum(int(v.get("calls") or 0) for v in stage_breakdown.values() if isinstance(v, dict))
    usage_calls = int(usage.get("calls") or 0)
    billing_call_gap = (usage_calls - stage_calls_sum) if (usage_calls > 0 and stage_breakdown) else 0
    tot_pt = sum(int(v.get("prompt_tokens") or 0) for v in stage_breakdown.values() if isinstance(v, dict))
    tot_ct = sum(int(v.get("cached_tokens") or 0) for v in stage_breakdown.values() if isinstance(v, dict))
    tot_comp = sum(int(v.get("completion_tokens") or 0) for v in stage_breakdown.values() if isinstance(v, dict))
    tot_reas = sum(int(v.get("reasoning_tokens") or 0) for v in stage_breakdown.values() if isinstance(v, dict))

    alerts: List[Dict[str, str]] = []
    if draft_cnt > 0 or failed_cnt > 0:
        alerts.append({"severity": "HIGH", "code": "DELIVERY_REJECTED_OR_FAILED", "message": f"存在 {draft_cnt} 个 drafts 隔离页 / {failed_cnt} 个失败入口。"})
    if sem_health["contradicted_rules"] > 0:
        alerts.append({"severity": "HIGH", "code": "PASSED_WITH_CONTRADICTION", "message": f"已通过页残留 {sem_health['contradicted_rules']} 条 CONTRADICTED 规则！"})
    truncs, retries = int(usage.get("length_truncations") or 0), int(usage.get("retries") or 0)
    if truncs >= 3:
        alerts.append({"severity": "HIGH", "code": "HIGH_TRUNCATIONS", "message": f"发生 {truncs} 次 max_tokens 长度截断（>= 3）。"})
    elif truncs > 0 or retries > 0:
        alerts.append({"severity": "MEDIUM", "code": "TRUNCATION_OR_RETRY_DETECTED", "message": f"存在截断 ({truncs}) 或重试 ({retries})。"})
    if sem_health["incomplete_passed_page_count"] > 0:
        alerts.append({"severity": "MEDIUM", "code": "SEMANTIC_INCOMPLETE_PASSED", "message": f"{sem_health['incomplete_passed_page_count']} 个已通过页盲审不完整。"})
    if billing_call_gap != 0:
        alerts.append({"severity": "MEDIUM", "code": "BILLING_STAGE_GAP", "message": f"账单差值: usage.calls={usage_calls}, stage_sum={stage_calls_sum} ({billing_call_gap:+d})。"})
    if log_stats["error_count"] > 0:
        alerts.append({"severity": "MEDIUM", "code": "LOG_ERRORS_DETECTED", "message": f"run.log 捕获 {log_stats['error_count']} 条 ERROR 日志。"})
    if sem_health["anchor_only_unchecked_rules"] > 0:
        alerts.append({"severity": "LOW", "code": "ANCHOR_ONLY_UNCHECKED_RULES", "message": f"{sem_health['anchor_only_unchecked_rules']} 条非推演规则未进入盲审。"})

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
            "total_pages": total_pages, "passed_pages": passed_cnt, "draft_pages": draft_cnt,
            "failed_entries_count": failed_cnt, "pass_rate": pass_rate,
            "critic_evaluated": evaluated_cnt, "critic_first_pass": first_pass_cnt, "critic_first_pass_rate": first_pass_rate,
        },
        "semantic_health": sem_health,
        "quality_signals": {
            "first_fail_then_fixed_pages": first_fail_fixed,
            "first_round_contradictions_caught": first_round_contradictions,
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
        comp = compare_post_reports(base_obj, report)
        comp["baseline_path"] = "<redacted>" if redact_paths else bp.as_posix()
        report["comparison"] = comp

    return report


def format_console_health_line(report: Dict[str, Any]) -> str:
    meta = report.get("meta") or {}
    deliv = report.get("delivery") or {}
    sem = report.get("semantic_health") or {}
    eff = report.get("efficiency_and_billing") or {}
    usage = eff.get("usage") or {}
    log_st = report.get("log_analysis") or {}
    ratio_txt = f"{sem['rule_verified_ratio'] * 100:.1f}%" if isinstance(sem.get("rule_verified_ratio"), (int, float)) else "-"
    parts = [
        f"规则实证率={ratio_txt} ({sem.get('supported_rules', 0)}/{sem.get('checked_rules', 0)})",
        f"盲审不完整页={sem.get('incomplete_passed_page_count', 0)}/{deliv.get('passed_pages', 0)}",
        f"截断/重试={usage.get('length_truncations', 0)}/{usage.get('retries', 0)}",
    ]
    if meta.get("resumed_run"):
        parts.append(f"续跑切片(跳过{meta.get('skipped_resume', 0)}页)")
    if (gap := int(eff.get("billing_call_gap") or 0)) != 0:
        parts.append(f"账单差值={gap:+d}")
    if log_st.get("present"):
        parts.append(f"日志WARN/ERR={log_st.get('warning_count', 0)}/{log_st.get('error_count', 0)}")
    return " | ".join(parts)


def format_post_markdown(report: Dict[str, Any]) -> str:
    meta = report.get("meta") or {}
    deliv = report.get("delivery") or {}
    sem = report.get("semantic_health") or {}
    qual = report.get("quality_signals") or {}
    eff = report.get("efficiency_and_billing") or {}
    usage = eff.get("usage") or {}
    alerts = report.get("alerts") or []

    def _pct(val: Any) -> str:
        return f"{val * 100:.1f}%" if isinstance(val, (int, float)) else "-"

    lines = [
        "# Code2Req 产后健康与日志分析报告",
        "",
        f"- **产物目录**: `{meta.get('output_dir', '')}` | **模式**: `{meta.get('mode', '-')}` | **墙钟**: `{meta.get('elapsed_seconds', '-')}s`",
        "",
    ]
    if meta.get("resumed_run"):
        lines.extend([
            f"> **注意**：本次为 `--resume` 续跑（跳过 `{meta.get('skipped_resume', 0)}` 页），账单与 Critic 首过率仅反映本次续跑切片。",
            "",
        ])
    lines.extend([
        "## 核心指标",
        "",
        "| 维度 | 数值 |",
        "| :--- | :--- |",
        f"| 交付 | `{deliv.get('passed_pages', 0)} / {deliv.get('total_pages', 0)}` ({_pct(deliv.get('pass_rate'))}) · drafts `{deliv.get('draft_pages', 0)}` |",
        f"| 盲审实证 | `{sem.get('supported_rules', 0)} / {sem.get('checked_rules', 0)}` ({_pct(sem.get('rule_verified_ratio'))}) · 不完整 `{sem.get('incomplete_passed_page_count', 0)}` 页 |",
        f"| 用量与账单 | `{usage.get('calls', 0)}` 次 (差值 `{eff.get('billing_call_gap', 0):+d}`) · 截断 `{usage.get('length_truncations', 0)}` · 重试 `{usage.get('retries', 0)}` |",
        "",
    ])
    if alerts:
        lines.extend(["## 自动告警", ""])
        for al in alerts:
            lines.append(f"- **[{al['severity']}] `{al['code']}`**: {al['message']}")
        lines.append("")
    if rule_stats := (qual.get("applied_rule_stats") or {}):
        lines.extend([
            "## 规则集效能统计（`applied_rules`）",
            "",
            "| 规则 ID | 命中页 | 通过率 | 首过率 | drafts | 首轮矛盾样本 |",
            "| :--- | :---: | :---: | :---: | :---: | :---: |",
        ])
        for rid, st in rule_stats.items():
            lines.append(
                f"| `{rid}` | {st['pages']} | {_pct(st['pass_rate'])} | {_pct(st['first_pass_rate'])} | "
                f"{st['draft_pages']} | {st['contradicted_samples']} |"
            )
        lines.append("")
    if isinstance(comp := report.get("comparison"), dict):
        lines.extend([f"## 基线对比：**{'PASS' if comp.get('passed') else 'REGRESSION'}**", ""])
        for r in comp.get("regressions") or []:
            lines.append(f"- 退化: {r}")
        for im in comp.get("improvements") or []:
            lines.append(f"- 改善: {im}")
        lines.append("")
    return "\n".join(lines)


def write_post_reports(
    report: Dict[str, Any],
    *,
    md_path: Optional[str | Path] = None,
    json_path: Optional[str | Path] = None,
) -> Tuple[Optional[str], Optional[str]]:
    written_md = written_json = None
    if md_path is not None:
        atomic_write_text(md_path, format_post_markdown(report))
        written_md = str(md_path)
    if json_path is not None:
        atomic_write_json(json_path, report)
        written_json = str(json_path)
    return written_md, written_json


# ---------------------------------------------------------------------------
# 3. Read-Only Cross-Page A/B/C Offline Learner
# ---------------------------------------------------------------------------

@dataclass
class LearnCluster:
    bucket: str  # "A" | "B" | "C"
    cluster_key: str
    title: str
    pages: List[str] = field(default_factory=list)
    first_fail_then_fixed_pages: List[str] = field(default_factory=list)
    final_fail_pages: List[str] = field(default_factory=list)
    samples: List[Dict[str, str]] = field(default_factory=list)
    yaml_draft: str = ""


@dataclass
class LearnReport:
    total_pages: int
    draft_pages: int
    clusters: List[LearnCluster] = field(default_factory=list)
    markdown: str = ""


def _classify_code(code: str) -> Tuple[str, str, str]:
    cu = (code or "").strip().upper() or "GENERAL"
    if cu in _BUCKET_A_CODES:
        return "A", f"A_{cu}", f"上下文/锚点缺口 ({cu})"
    if cu in ("SEMANTIC_CONTRADICTION", "SEMANTIC_BODY_CONTRADICTION"):
        return "B", f"B_{cu}", f"语义裁判冲突待复核标尺 ({cu})"
    return "C", f"C_{cu}", f"模型编写与契约习惯 ({cu})"


def _build_rule_skeleton(bucket: str, code: str, exts: Sequence[str]) -> str:
    if bucket == "A":
        return ""
    role = "judge" if bucket == "B" else "writer"
    slug = re.sub(r"[^a-z0-9]+", "_", code.lower()).strip("_") or "custom"
    ext_list = json.dumps(sorted(set(exts))[:4], ensure_ascii=False) if exts else '[]'
    return (
        f"- id: {role}_{slug}\n"
        f"  role: {role}\n"
        f"  when: {{ ext: {ext_list} }}\n"
        f"  text: \"TODO: 请结合样本补充 1 句项目规范（<=80字）\""
    )


def run_learn(
    assets_or_dir: str | Path,
    *,
    min_pages: int = 3,
    output_path: Optional[str | Path] = None,
) -> LearnReport:
    """Zero-LLM read-only A/B/C error clustering from all_test_cases.json + drafts/."""
    target = Path(assets_or_dir)
    out_dir = target if target.is_dir() else target.parent
    passed_assets, draft_assets = _load_passed_and_drafts(out_dir)

    buckets: Dict[str, Dict[str, Any]] = {}

    def _record(code: str, page: str, *, is_draft: bool, fixed: bool, exts: Sequence[str], sample: Dict[str, str]) -> None:
        bucket, key, title = _classify_code(code)
        entry = buckets.setdefault(key, {
            "bucket": bucket, "code": code, "title": title, "pages": [], "fixed": [], "failed": [], "samples": [], "exts": set(),
        })
        if page not in entry["pages"]:
            entry["pages"].append(page)
        if fixed and page not in entry["fixed"]:
            entry["fixed"].append(page)
        if is_draft and page not in entry["failed"]:
            entry["failed"].append(page)
        entry["exts"].update(exts)
        if len(entry["samples"]) < 3:
            entry["samples"].append(sample)

    for is_draft, feat in (*((False, a) for a in passed_assets), *((True, a) for a in draft_assets)):
        page = str(feat.get("feature_name") or feat.get("menu_path") or "unknown")
        meta = _asset_meta(feat)
        hist = meta.get("critic_history") or []
        had_fail = any(isinstance(h, dict) and not bool(h.get("passed", True)) for h in hist)
        fixed = had_fail and not is_draft
        exts = sorted({
            os.path.splitext(str(r.get("code_anchor") or "").split(":", 1)[0])[1].lower()
            for r in (feat.get("business_rules") or [])
            if isinstance(r, dict) and "." in str(r.get("code_anchor") or "")
        } - {""})
        seen_for_page: set[str] = set()

        for rs in (meta.get("rejected_samples") or []):
            if isinstance(rs, dict) and "SEMANTIC_CONTRADICTION" not in seen_for_page:
                seen_for_page.add("SEMANTIC_CONTRADICTION")
                _record("SEMANTIC_CONTRADICTION", page, is_draft=is_draft, fixed=fixed, exts=exts, sample={
                    "page": page, "claim": str(rs.get("rule_claim") or ""), "reason": str(rs.get("reason") or ""),
                })

        for sv in (meta.get("semantic_verdicts") or []):
            if not isinstance(sv, dict):
                continue
            vd = str(sv.get("verdict") or "").upper()
            if vd in ("CONTRADICTED", "UNVERIFIABLE"):
                code = "SEMANTIC_CONTRADICTION" if vd == "CONTRADICTED" else "SEMANTIC_UNVERIFIABLE"
                if code not in seen_for_page:
                    seen_for_page.add(code)
                    _record(code, page, is_draft=is_draft, fixed=fixed, exts=exts, sample={
                        "page": page, "claim": str(sv.get("rule_id") or ""), "reason": str(sv.get("reason") or ""),
                    })

        for lcode, linfo in ((meta.get("rule_lint") or {}).get("by_code") or {}).items():
            if isinstance(linfo, dict) and linfo.get("count") and lcode not in seen_for_page:
                seen_for_page.add(str(lcode))
                _record(str(lcode), page, is_draft=is_draft, fixed=fixed, exts=exts, sample={
                    "page": page, "claim": str(lcode), "reason": f"rule_lint 命中 {linfo.get('count')} 处",
                })

        for h in hist:
            if not isinstance(h, dict) or h.get("passed", True):
                continue
            for f in (h.get("findings") or []):
                if not isinstance(f, dict) or str(f.get("severity") or "ISSUE").upper() != "ISSUE":
                    continue
                code = str(f.get("code") or "").strip()
                if code and code not in seen_for_page:
                    seen_for_page.add(code)
                    _record(code, page, is_draft=is_draft, fixed=fixed, exts=exts, sample={
                        "page": page, "claim": code, "reason": str(f.get("message") or ""),
                    })

    order = {"A": 0, "B": 1, "C": 2}
    clusters: List[LearnCluster] = []
    for key, info in buckets.items():
        if len(info["pages"]) < max(1, int(min_pages)):
            continue
        clusters.append(LearnCluster(
            bucket=info["bucket"],
            cluster_key=key,
            title=info["title"],
            pages=info["pages"],
            first_fail_then_fixed_pages=info["fixed"],
            final_fail_pages=info["failed"],
            samples=info["samples"],
            yaml_draft=_build_rule_skeleton(info["bucket"], info["code"], sorted(info["exts"])),
        ))
    clusters.sort(key=lambda c: (order.get(c.bucket, 9), -len(c.pages), c.cluster_key))

    total_pages = len(passed_assets) + len(draft_assets)
    lines = [
        "# Code2Req 离线诊断报告 (`learn_report.md`)",
        "",
        f"- 扫描页面: **{total_pages}**（含 `drafts/` **{len(draft_assets)}**） | 阈值: `>= {min_pages}` 页 | 命中聚类: **{len(clusters)}** 项",
        "- 优先级: **桶 A（修引擎/切片）> 桶 B（复核裁判标尺）> 桶 C（写 `code2req.yml` 规则）**（只读报告，不改配置）",
        "",
    ]
    for cl in clusters:
        lines.extend([
            f"## [桶 {cl.bucket}] {cl.title}（波及 {len(cl.pages)} 页）",
            "",
            f"- **页面**: {', '.join(cl.pages)}",
            f"- **首败→修通**: {len(cl.first_fail_then_fixed_pages)} 页 | **终败隔离**: {len(cl.final_fail_pages)} 页",
            "",
        ])
        if cl.yaml_draft:
            lines.extend(["```yaml", cl.yaml_draft, "```", ""])

    md = "\n".join(lines)
    if output_path is not None:
        atomic_write_text(output_path, md)
    return LearnReport(total_pages=total_pages, draft_pages=len(draft_assets), clusters=clusters, markdown=md)
