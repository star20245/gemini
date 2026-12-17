from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from case_builder.llm.provider import UniversalOpenAICompatibleProvider
from case_builder.workspace.graph_store import GraphStore
from case_builder.workspace.repo_index import RepoIndex

from .bridge import export_fact_index_from_case_builder
from .decomposer import (
    DecomposeDiagnostics,
    FrontendPrefixBundle,
    build_decompose_prompts,
    build_fallback_behavior_plan,
    build_frontend_prefix,
    decompose_behaviors_with_diagnostics,
    extract_frontend_rules_with_shared_prefix,
    reflow_frontend_rules_for_action,
)
from .gate import validate_ledger
from .projector import (
    export_contract_schemas,
    plan_s4_module_chunks,
    project_ledger_with_llm,
    render_srs_markdown,
    render_tests_markdown,
)
from .retriever import (
    ActionPullBudget,
    DemandDrivenActionRetriever,
    assemble_ledger,
    merge_frontend_and_backend_results,
    merge_reflow_result,
)
from .schema import (
    ActionEvidenceResult,
    BehaviorPlan,
    BehaviorUnit,
    FactIndex,
    GateFinding,
    GateReport,
    PageRuleLedger,
    RuleAtom,
    UiSurfacePullResult,
)
from .ui_retriever import (
    DemandDrivenUiRetriever,
    UiPullBudget,
    load_matching_ui_surfaces,
    merge_ui_reflow_result,
)


def deduplicate_backend_pull_groups(
    behaviors: List[BehaviorUnit],
) -> Tuple[List[BehaviorUnit], Dict[str, List[BehaviorUnit]]]:
    """Group behaviors with identical non-empty api_endpoints sets so S2 explores each unique
    backend endpoint set only once and reuses verified backend evidence for duplicate followers."""
    primary_list: List[BehaviorUnit] = []
    followers_by_primary: Dict[str, List[BehaviorUnit]] = {}
    ep_sig_to_primary_id: Dict[Tuple[str, ...], str] = {}

    for b in behaviors:
        sig = tuple(sorted(ep.strip() for ep in b.api_endpoints if ep.strip()))
        if not sig:
            primary_list.append(b)
            continue
        if sig in ep_sig_to_primary_id:
            primary_id = ep_sig_to_primary_id[sig]
            followers_by_primary.setdefault(primary_id, []).append(b)
        else:
            ep_sig_to_primary_id[sig] = b.action_id
            primary_list.append(b)

    return primary_list, followers_by_primary


def clone_reused_backend_result(
    primary_res: ActionEvidenceResult,
    follower: BehaviorUnit,
) -> ActionEvidenceResult:
    """Clone a primary action's backend evidence result for a follower sharing identical api_endpoints."""
    reused_rules = [
        r.model_copy(update={"action_ids": [follower.action_id]})
        for r in primary_res.rules
    ]
    reused_trace = primary_res.trace.model_copy(
        update={
            "action_id": follower.action_id,
            "api_endpoints": list(follower.api_endpoints),
            "tool_turns": 0,
            "total_llm_turns": 0,
            "format_retries": 0,
            "chars_read": 0,
            "elapsed_ms": 0,
            "tool_calls": [],
            "stop_reason": f"reused_from:{primary_res.action_id}",
        }
    )
    return ActionEvidenceResult(
        action_id=follower.action_id,
        rules=reused_rules,
        updated_inputs=list(primary_res.updated_inputs),
        updated_outputs=list(primary_res.updated_outputs),
        affected_tables=list(primary_res.affected_tables),
        new_shared_contexts=list(primary_res.new_shared_contexts),
        trace=reused_trace,
    )


def load_matching_traces(
    traces_dir: Path, plan: BehaviorPlan
) -> Tuple[Dict[str, ActionEvidenceResult], List[str]]:
    """Load only on-disk action traces whose action_id and api_endpoints match the current BehaviorPlan."""
    plan_ep_map = {
        b.action_id: sorted(ep.strip() for ep in b.api_endpoints if ep.strip())
        for b in plan.behaviors
    }
    matched: Dict[str, ActionEvidenceResult] = {}
    skipped: List[str] = []
    if not traces_dir.is_dir():
        return matched, skipped

    for trace_file in sorted(traces_dir.glob("*.json")):
        res = ActionEvidenceResult.model_validate_json(
            trace_file.read_text(encoding="utf-8")
        )
        expected_eps = plan_ep_map.get(res.action_id)
        if expected_eps is None:
            skipped.append(
                f"{trace_file.name}: action_id '{res.action_id}' not in current BehaviorPlan"
            )
            continue
        actual_eps = sorted(
            ep.strip() for ep in res.trace.api_endpoints if ep.strip()
        )
        if expected_eps and not actual_eps:
            skipped.append(
                f"{trace_file.name}: legacy trace missing api_endpoints signature (expected {expected_eps})"
            )
            continue
        if actual_eps != expected_eps:
            skipped.append(
                f"{trace_file.name}: stale trace endpoints mismatch ({actual_eps} != {expected_eps})"
            )
            continue
        matched[res.action_id] = res
    return matched, skipped


def is_entry_completed(entry_dir: Path, *, use_s4_llm: bool = True) -> bool:
    """Return True if an entry_dir already has passed S3 + S4 artifacts for --resume skipping."""
    required = [
        entry_dir / "06_ledger_final.json",
        entry_dir / "07_srs_view.md",
        entry_dir / "08_tests_view.md",
    ]
    if not all(p.is_file() and p.stat().st_size > 0 for p in required):
        return False

    gate_file = entry_dir / "05_gate_report_r2.json"
    if not gate_file.is_file():
        gate_file = entry_dir / "05_gate_report_r1.json"
    if not gate_file.is_file():
        return False
    try:
        gr = json.loads(gate_file.read_text(encoding="utf-8"))
        if not gr.get("passed"):
            return False
    except Exception:
        return False

    if use_s4_llm:
        s4_rep_file = entry_dir / "09_s4_projection_report.json"
        if not s4_rep_file.is_file():
            return False
        try:
            s4r = json.loads(s4_rep_file.read_text(encoding="utf-8"))
            if not s4r.get("passed"):
                return False
        except Exception:
            return False
    return True


def _load_existing_entry_record(entry_dir: Path) -> Dict[str, Any]:
    """Reconstruct a lightweight summary record for a resumed (skipped) entry."""
    fi = FactIndex.model_validate_json((entry_dir / "01_fact_index.json").read_text(encoding="utf-8"))
    ledger = PageRuleLedger.model_validate_json(
        (entry_dir / "06_ledger_final.json").read_text(encoding="utf-8")
    )
    r1_file = entry_dir / "05_gate_report_r1.json"
    r2_file = entry_dir / "05_gate_report_r2.json"
    r1 = json.loads(r1_file.read_text(encoding="utf-8")) if r1_file.is_file() else {}
    r2 = json.loads(r2_file.read_text(encoding="utf-8")) if r2_file.is_file() else None
    final_g = r2 if r2 is not None else r1

    s4_file = entry_dir / "09_s4_projection_report.json"
    s4 = json.loads(s4_file.read_text(encoding="utf-8")) if s4_file.is_file() else {}
    s4_metrics = s4.get("metrics") or {}

    return {
        "entry_id": fi.entry_id,
        "page_title": fi.page_title,
        "status": "skipped_resume",
        "elapsed_ms": 0,
        "endpoints": len(fi.endpoints),
        "with_callsites": sum(1 for e in fi.endpoints if e.frontend_call_sites),
        "behaviors": len(ledger.behaviors),
        "rules": len(ledger.rules),
        "s3_r1_passed": bool(r1.get("passed")),
        "s3_final_passed": bool(final_g.get("passed")),
        "s3_reflow_used": r2 is not None,
        "s3_warnings": len([f for f in final_g.get("findings") or [] if f.get("severity") != "ERROR"]),
        "valid_anchor_ratio": float((final_g.get("metrics") or {}).get("valid_anchor_ratio", 1.0)),
        "s4_passed": bool(s4.get("passed", True)),
        "projected_srs_rules": int(s4_metrics.get("projected_srs_rule_count", 0)),
        "projected_test_cases": int(s4_metrics.get("projected_test_case_count", 0)),
        "srs_accountability": float(s4_metrics.get("srs_rule_accountability", 1.0)),
        "test_accountability": float(s4_metrics.get("test_rule_accountability", 1.0)),
        "test_action_coverage": float(s4_metrics.get("test_action_coverage", 1.0)),
        "usage": {},
        "error": None,
    }


def build_batch_run_summary(
    per_entry: List[Dict[str, Any]],
    *,
    repo_root: str,
    framework: Optional[str] = None,
    model: Optional[str] = None,
    total_elapsed_ms: int = 0,
) -> Dict[str, Any]:
    """Aggregate per-entry batch metrics into a run_summary.json payload comparable to v3 benchmarks."""
    usage_keys = (
        "calls",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "retries",
        "length_truncations",
        "json_repairs",
    )
    agg_usage = {k: 0 for k in usage_keys}
    for rec in per_entry:
        u = rec.get("usage") or {}
        for k in usage_keys:
            agg_usage[k] += int(u.get(k, 0) or 0)

    succeeded = [r for r in per_entry if r.get("status") == "succeeded"]
    skipped = [r for r in per_entry if r.get("status") == "skipped_resume"]
    failed = [r for r in per_entry if r.get("status") == "failed"]
    evaluated = [r for r in per_entry if r.get("status") in ("succeeded", "skipped_resume")]

    def _avg(key: str) -> float:
        vals = [float(r[key]) for r in evaluated if r.get(key) is not None]
        return round(sum(vals) / len(vals), 4) if vals else 0.0

    top_slow = sorted(
        [
            {
                "entry_id": r["entry_id"],
                "page_title": r["page_title"],
                "elapsed_ms": int(r.get("elapsed_ms", 0)),
                "endpoints": int(r.get("endpoints", 0)),
                "rules": int(r.get("rules", 0)),
                "s3_final_passed": bool(r.get("s3_final_passed")),
                "total_tokens": int((r.get("usage") or {}).get("total_tokens", 0)),
            }
            for r in per_entry
            if r.get("status") != "skipped_resume"
        ],
        key=lambda x: x["elapsed_ms"],
        reverse=True,
    )[:5]

    return {
        "meta": {
            "engine": "poc_ledger_s0_s4",
            "repo_root": repo_root,
            "framework": framework or "auto",
            "model": model or "",
            "total_elapsed_ms": total_elapsed_ms,
        },
        "entries": {
            "total": len(per_entry),
            "skipped_resume": len(skipped),
            "succeeded": len(succeeded),
            "failed": len(failed),
            "s3_r1_passed": sum(1 for r in evaluated if r.get("s3_r1_passed")),
            "s3_final_passed": sum(1 for r in evaluated if r.get("s3_final_passed")),
            "s3_reflow_used": sum(1 for r in evaluated if r.get("s3_reflow_used")),
            "s4_passed": sum(1 for r in evaluated if r.get("s4_passed")),
        },
        "quality": {
            "total_endpoints": sum(int(r.get("endpoints", 0)) for r in evaluated),
            "total_with_callsites": sum(int(r.get("with_callsites", 0)) for r in evaluated),
            "total_behaviors": sum(int(r.get("behaviors", 0)) for r in evaluated),
            "total_rules": sum(int(r.get("rules", 0)) for r in evaluated),
            "total_projected_srs_rules": sum(int(r.get("projected_srs_rules", 0)) for r in evaluated),
            "total_projected_test_cases": sum(int(r.get("projected_test_cases", 0)) for r in evaluated),
            "total_s3_warnings": sum(int(r.get("s3_warnings", 0)) for r in evaluated),
            "avg_valid_anchor_ratio": _avg("valid_anchor_ratio"),
            "avg_srs_accountability": _avg("srs_accountability"),
            "avg_test_accountability": _avg("test_accountability"),
            "avg_test_action_coverage": _avg("test_action_coverage"),
        },
        "usage": agg_usage,
        "top_slow_entries": top_slow,
        "per_entry": per_entry,
    }


def _configure_logging(*, verbose: bool = False, quiet: bool = False) -> None:
    """Attach INFO/DEBUG stderr logging for case_builder & poc_ledger so live LLM calls are visible."""
    level = logging.DEBUG if verbose else (logging.WARNING if quiet else logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] [%(threadName)s] %(message)s", "%H:%M:%S")
    for pkg_name in ("case_builder", "poc_ledger"):
        pkg_logger = logging.getLogger(pkg_name)
        pkg_logger.setLevel(level)
        pkg_logger.propagate = False
        if not any(isinstance(h, logging.StreamHandler) for h in pkg_logger.handlers):
            handler = logging.StreamHandler(sys.stderr)
            handler.setFormatter(fmt)
            pkg_logger.addHandler(handler)
        for h in pkg_logger.handlers:
            h.setLevel(level)


def _build_provider(args: argparse.Namespace) -> UniversalOpenAICompatibleProvider:
    base_url = (
        getattr(args, "base_url", None)
        or os.environ.get("CODEGRAPH_LLM_BASE_URL")
        or os.environ.get("OPENAI_BASE_URL")
        or ""
    ).strip()
    model = (
        getattr(args, "model", None)
        or os.environ.get("CODEGRAPH_LLM_MODEL")
        or os.environ.get("OPENAI_MODEL")
        or ""
    ).strip()
    api_key = (
        getattr(args, "api_key", None)
        or os.environ.get("CODEGRAPH_LLM_API_KEY")
        or os.environ.get("OPENAI_API_KEY", "")
    )
    if not base_url:
        raise ValueError(
            "未配置 LLM Base URL：请传入 --base-url 或设置环境变量 CODEGRAPH_LLM_BASE_URL / OPENAI_BASE_URL。"
        )
    if not model:
        raise ValueError(
            "未配置 LLM 模型名：请传入 --model 或设置环境变量 CODEGRAPH_LLM_MODEL / OPENAI_MODEL。"
        )
    return UniversalOpenAICompatibleProvider(
        base_url=base_url,
        api_key=api_key,
        model_name=model,
    )


def _resolve_client_dir(args: argparse.Namespace) -> Optional[Path]:
    raw = getattr(args, "client_dir", None) or getattr(args, "client_root", None)
    return Path(raw) if raw else None


def _cmd_s0_index(args: argparse.Namespace) -> None:
    """S0: Export lightweight 01_fact_index.json (entry coordinates only, zero call_tree)."""
    queries = [q.strip() for q in (args.entry or "").split(",") if q.strip()]
    export_fact_index_from_case_builder(
        project_root=Path(args.repo_root),
        out_dir=Path(args.out),
        client_dir=_resolve_client_dir(args),
        framework=getattr(args, "framework", None),
        entry_queries=queries,
        include_unmatched=args.include_unmatched,
        include_standalone=getattr(args, "include_standalone", False),
        auto_index=not getattr(args, "no_auto_index", False),
        list_only=args.list_entries,
        limit=getattr(args, "limit", None),
    )


def _cmd_s1_decompose(args: argparse.Namespace) -> None:
    """S1 (S1a + S1b): Decompose full frontend into 02_behavior_plan.json and extract frontend rules
    over the shared immutable frontend prefix into 03_fe_traces/."""
    work_dir = Path(args.dir)
    fact_index = FactIndex.model_validate_json(
        (work_dir / "01_fact_index.json").read_text(encoding="utf-8")
    )
    repo_root = Path(args.repo_root)
    client_dir = _resolve_client_dir(args)
    max_fe_chars = int(getattr(args, "max_frontend_chars", 200_000))

    prefix_bundle: FrontendPrefixBundle = build_frontend_prefix(
        fact_index,
        repo_root,
        client_root=client_dir,
        max_frontend_chars=max_fe_chars,
    )

    if args.dry_run:
        sys_p, usr_p = build_decompose_prompts(
            fact_index,
            repo_root,
            client_root=client_dir,
            max_frontend_chars=max_fe_chars,
            prefix_bundle=prefix_bundle,
        )
        out = work_dir / "02_s1_prompt_preview.json"
        out.write_text(
            json.dumps(
                {
                    "system_prompt_chars": len(sys_p),
                    "user_prompt_chars": len(usr_p),
                    "frontend_prefix_chars": prefix_bundle.total_chars,
                    "frontend_prefix_lines": prefix_bundle.total_lines,
                    "frontend_files": prefix_bundle.file_count,
                    "truncated_files": prefix_bundle.truncated_files,
                    "endpoints": len(fact_index.endpoints),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(
            f"[S1 dry-run] user_prompt_chars={len(usr_p)} fe_prefix_chars={prefix_bundle.total_chars} "
            f"lines={prefix_bundle.total_lines} -> {out}"
        )
        return

    provider = None
    diag_payload: Optional[Dict[str, object]] = None
    if args.fallback_by_endpoint:
        plan = build_fallback_behavior_plan(fact_index)
    else:
        provider = _build_provider(args)
        plan, diag = decompose_behaviors_with_diagnostics(
            fact_index,
            repo_root,
            provider,
            client_root=client_dir,
            max_frontend_chars=max_fe_chars,
            prefix_bundle=prefix_bundle,
        )
        diag_payload = diag.model_dump()

    fe_warns: List[str] = []
    ui_res: Optional[UiSurfacePullResult] = None
    if not args.skip_frontend_rules:
        if provider is None:
            provider = _build_provider(args)
        ui_budget = UiPullBudget(
            max_tool_turns=int(getattr(args, "ui_max_steps", 4)),
            entry_view_char_budget=int(getattr(args, "ui_char_budget", 36_000)),
        )
        ui_retriever = DemandDrivenUiRetriever(
            repo_root,
            client_root=client_dir,
            budget=ui_budget,
        )
        with ThreadPoolExecutor(max_workers=2) as s1_pool:
            fut_fe = s1_pool.submit(
                extract_frontend_rules_with_shared_prefix,
                plan,
                fact_index,
                repo_root,
                provider,
                client_root=client_dir,
                max_frontend_chars=max_fe_chars,
                max_actions_per_batch=int(getattr(args, "fe_batch_size", 8)),
                workers=int(getattr(args, "workers", 4)),
                prefix_bundle=prefix_bundle,
            )
            fut_ui = s1_pool.submit(
                ui_retriever.pull_ui_surfaces,
                fact_index,
                plan,
                provider,
            )
            plan, fe_results, fe_warns = fut_fe.result()
            ui_res = fut_ui.result()

        fe_dir = work_dir / "03_fe_traces"
        fe_dir.mkdir(parents=True, exist_ok=True)
        for res in fe_results:
            (fe_dir / f"{res.action_id}.json").write_text(
                res.model_dump_json(indent=2), encoding="utf-8"
            )
        ui_file = work_dir / "03_ui_surfaces.json"
        ui_file.write_text(ui_res.model_dump_json(indent=2), encoding="utf-8")
        fe_rule_total = sum(len(r.rules) for r in fe_results)
        ui_item_total = sum(len(s.items) for s in ui_res.ui_surfaces)
        print(f"[S1b FE] Extracted {fe_rule_total} frontend rules across {len(fe_results)} behaviors -> {fe_dir}")
        for w in fe_warns:
            print(f"  [S1b warn] {w}")
        print(
            f"[S1c UI] surfaces={len(ui_res.ui_surfaces)} items={ui_item_total} "
            f"tool_turns={ui_res.trace.tool_turns} llm_turns={ui_res.trace.total_llm_turns} "
            f"chars={ui_res.trace.chars_read} elapsed={ui_res.trace.elapsed_ms}ms "
            f"stop={ui_res.trace.stop_reason} -> {ui_file}"
        )

    out_file = work_dir / "02_behavior_plan.json"
    out_file.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
    diag_file = work_dir / "02_s1_diagnostics.json"
    diag_file.write_text(
        json.dumps(
            {
                **(
                    diag_payload
                    or {
                        "mode": "fallback_by_endpoint",
                        "behaviors_count": len(plan.behaviors),
                        "total_endpoints": len(fact_index.endpoints),
                    }
                ),
                "fe_prefix_chars": prefix_bundle.total_chars,
                "fe_prefix_lines": prefix_bundle.total_lines,
                "fe_warnings": fe_warns,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(
        f"[S1] Wrote {out_file} | behaviors={len(plan.behaviors)} "
        f"shared_contexts={len(plan.shared_contexts)}"
    )
    if diag_payload is not None:
        print(
            f"[S1a diag] llm_behaviors={diag_payload['llm_behaviors_count']} "
            f"llm_covered_apis={diag_payload['covered_endpoints_by_llm']}/{diag_payload['total_endpoints']} "
            f"auto_filled={diag_payload['auto_filled_count']} "
            f"retries={diag_payload['format_retries']} "
            f"cov_retries={diag_payload.get('coverage_retries', 0)} "
            f"fallback={diag_payload['used_schema_fallback']} -> {diag_file}"
        )
        for w in diag_payload.get("warnings") or []:
            print(f"  [S1a warn] {w}")
    for b in plan.behaviors:
        ui = f" [UI:{b.ui_label}]" if b.ui_label else ""
        print(
            f"  - {b.action_id} ({b.module_group}) {b.name}{ui} "
            f"write={b.is_write_op} apis={len(b.api_endpoints)}"
        )
    if provider is not None:
        print(f"[S1 usage] {provider.get_usage_stats()}")


def _cmd_s1_ui(args: argparse.Namespace) -> None:
    """S1c: Standalone bounded on-demand UI structure pull -> 03_ui_surfaces.json (+ optional 04_ledger_raw.json re-assembly)."""
    work_dir = Path(args.dir)
    fact_index = FactIndex.model_validate_json(
        (work_dir / "01_fact_index.json").read_text(encoding="utf-8")
    )
    plan = BehaviorPlan.model_validate_json(
        (work_dir / "02_behavior_plan.json").read_text(encoding="utf-8")
    )
    repo_root = Path(args.repo_root)
    client_dir = _resolve_client_dir(args)
    budget = UiPullBudget(
        max_tool_turns=int(getattr(args, "ui_max_steps", 4)),
        entry_view_char_budget=int(getattr(args, "ui_char_budget", 36_000)),
    )
    ui_retriever = DemandDrivenUiRetriever(
        repo_root,
        client_root=client_dir,
        budget=budget,
    )
    provider = _build_provider(args)
    try:
        ui_res = ui_retriever.pull_ui_surfaces(fact_index, plan, provider)
    finally:
        print(f"[S1c usage] {provider.get_usage_stats()}")

    ui_file = work_dir / "03_ui_surfaces.json"
    ui_file.write_text(ui_res.model_dump_json(indent=2), encoding="utf-8")
    ui_item_total = sum(len(s.items) for s in ui_res.ui_surfaces)
    print(
        f"[S1c UI] Wrote {ui_file} | surfaces={len(ui_res.ui_surfaces)} items={ui_item_total} "
        f"tool_turns={ui_res.trace.tool_turns} llm_turns={ui_res.trace.total_llm_turns} "
        f"chars={ui_res.trace.chars_read} elapsed={ui_res.trace.elapsed_ms}ms "
        f"stop={ui_res.trace.stop_reason}"
    )

    fe_dir = work_dir / "03_fe_traces"
    traces_dir = work_dir / "03_action_traces"
    if fe_dir.is_dir() or traces_dir.is_dir():
        matched_fe, _ = load_matching_traces(fe_dir, plan)
        matched_be, skipped_be = load_matching_traces(traces_dir, plan)
        for msg in skipped_be:
            print(f"[S1c->S3 stale trace skipped] {msg}")
        merged = merge_frontend_and_backend_results(
            list(matched_fe.values()), list(matched_be.values())
        )
        ledger = assemble_ledger(plan, merged, ui_result=ui_res)
        out_ledger = work_dir / "04_ledger_raw.json"
        out_ledger.write_text(ledger.model_dump_json(indent=2), encoding="utf-8")
        print(
            f"[S1c->S3] Re-assembled {out_ledger} | rules={len(ledger.rules)} "
            f"ui_surfaces={len(ledger.ui_surfaces)} ui_observed_files={len(ledger.ui_observed_ranges)}"
        )


def _cmd_s2_pull(args: argparse.Namespace) -> None:
    """S2: Run pure backend demand-driven progressive retrieval per unique endpoint-set BehaviorUnit,
    then combine with S1b frontend results (03_fe_traces/) to assemble 04_ledger_raw.json."""
    work_dir = Path(args.dir)
    fact_index = FactIndex.model_validate_json(
        (work_dir / "01_fact_index.json").read_text(encoding="utf-8")
    )
    plan = BehaviorPlan.model_validate_json(
        (work_dir / "02_behavior_plan.json").read_text(encoding="utf-8")
    )
    budget = ActionPullBudget(
        write_max_tool_turns=args.write_max_steps,
        read_max_tool_turns=args.read_max_steps,
        max_chars_per_action=args.action_char_budget,
    )
    retriever = DemandDrivenActionRetriever(
        Path(args.repo_root),
        client_root=_resolve_client_dir(args),
        budget=budget,
    )
    provider = _build_provider(args)

    ep_map = {f"{ep.method} {ep.path}": ep for ep in fact_index.endpoints}
    target_behaviors = list(plan.behaviors)
    if args.action:
        wanted = {a.strip() for a in args.action.split(",") if a.strip()}
        target_behaviors = [b for b in target_behaviors if b.action_id in wanted]
    if args.filter:
        needle = args.filter.strip().lower()
        target_behaviors = [
            b
            for b in target_behaviors
            if needle in b.name.lower()
            or needle in (b.ui_label or "").lower()
            or any(needle in ep.lower() for ep in b.api_endpoints)
        ]

    if not target_behaviors:
        raise ValueError("未匹配到任何目标 BehaviorUnit。")

    primary_behaviors, followers_by_primary = deduplicate_backend_pull_groups(target_behaviors)
    traces_dir = work_dir / "03_action_traces"
    traces_dir.mkdir(parents=True, exist_ok=True)
    workers = max(1, min(int(args.workers), len(primary_behaviors)))

    def _run_one(b: BehaviorUnit):
        res = retriever.pull_action(b, ep_map, plan.shared_contexts, provider)
        (traces_dir / f"{b.action_id}.json").write_text(
            res.model_dump_json(indent=2), encoding="utf-8"
        )
        print(
            f"[S2 BE] {b.action_id} ({b.name}) | cg={res.trace.codegraph_indexed} "
            f"rules={len(res.rules)} tool_turns={res.trace.tool_turns} "
            f"llm_turns={res.trace.total_llm_turns} chars={res.trace.chars_read} "
            f"elapsed={res.trace.elapsed_ms}ms stop={res.trace.stop_reason}"
        )
        for follower in followers_by_primary.get(b.action_id, []):
            reused = clone_reused_backend_result(res, follower)
            (traces_dir / f"{follower.action_id}.json").write_text(
                reused.model_dump_json(indent=2), encoding="utf-8"
            )
            print(
                f"[S2 BE reuse] {follower.action_id} ({follower.name}) <- {b.action_id} "
                f"| rules={len(reused.rules)} (identical endpoints, 0 LLM calls)"
            )
        return res

    if workers == 1:
        for b in primary_behaviors:
            _run_one(b)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_run_one, b) for b in primary_behaviors]
            for fut in as_completed(futs):
                fut.result()

    matched_be_traces, skipped_traces = load_matching_traces(traces_dir, plan)
    for msg in skipped_traces:
        print(f"[S2->S3 stale trace skipped] {msg}")

    fe_dir = work_dir / "03_fe_traces"
    matched_fe_traces, _ = load_matching_traces(fe_dir, plan)
    merged_results = merge_frontend_and_backend_results(
        list(matched_fe_traces.values()),
        list(matched_be_traces.values()),
    )

    ui_res, stale_ui = load_matching_ui_surfaces(work_dir / "03_ui_surfaces.json", plan)
    if stale_ui:
        print(f"[S2->S3 stale ui_surfaces skipped] {stale_ui}")

    ledger = assemble_ledger(plan, merged_results, ui_result=ui_res)
    out_ledger = work_dir / "04_ledger_raw.json"
    out_ledger.write_text(ledger.model_dump_json(indent=2), encoding="utf-8")
    print(
        f"[S2->S3] Assembled {out_ledger} | matched_be={len(matched_be_traces)}/{len(plan.behaviors)} "
        f"fe_traces={len(matched_fe_traces)} rules={len(ledger.rules)} "
        f"ui_surfaces={len(ledger.ui_surfaces)} "
        f"shared_contexts={len(ledger.shared_contexts)} observed_files={len(ledger.observed_ranges)}"
    )
    print(f"[S2 usage] {provider.get_usage_stats()}")


def _is_frontend_rule_atom(
    rule: RuleAtom,
    behavior: BehaviorUnit,
    fe_trace: Optional[ActionEvidenceResult],
) -> bool:
    """Deterministically classify whether an assembled ledger rule belongs to S1b (frontend) or S2 (backend)."""
    if rule.anchors:
        return all(a.tier == "frontend" for a in rule.anchors)
    if not behavior.api_endpoints:
        return True
    fe_sigs = {
        (r.category, r.condition.strip().lower(), r.outcome.strip().lower())
        for r in (fe_trace.rules if fe_trace else [])
    }
    return (rule.category, rule.condition.strip().lower(), rule.outcome.strip().lower()) in fe_sigs


def partition_reflow_findings_by_tier(
    behavior: BehaviorUnit,
    ledger_rules_for_action: List[RuleAtom],
    action_findings: List[GateFinding],
    fe_trace: Optional[ActionEvidenceResult],
) -> Tuple[List[GateFinding], List[GateFinding]]:
    """Split S3 ERROR findings for one action into (frontend_findings, backend_findings)."""
    rule_by_id = {r.rule_id: r for r in ledger_rules_for_action}
    fe_findings: List[GateFinding] = []
    be_findings: List[GateFinding] = []

    for f in action_findings:
        if f.target_id == behavior.action_id:
            if behavior.api_endpoints:
                be_findings.append(f)
            else:
                fe_findings.append(f)
            continue
        rule = rule_by_id.get(f.target_id)
        if rule is not None and _is_frontend_rule_atom(rule, behavior, fe_trace):
            fe_findings.append(f)
        elif not behavior.api_endpoints:
            fe_findings.append(f)
        else:
            be_findings.append(f)
    return fe_findings, be_findings


def execute_s3_reflow(
    *,
    plan: BehaviorPlan,
    fact_index: FactIndex,
    ledger: PageRuleLedger,
    r1_report: GateReport,
    fe_by_id: Dict[str, ActionEvidenceResult],
    be_by_id: Dict[str, ActionEvidenceResult],
    repo_root: Path,
    client_dir: Optional[Path],
    retriever: DemandDrivenActionRetriever,
    provider: Any,
    fe_dir: Optional[Path] = None,
    traces_dir: Optional[Path] = None,
    prefix_bundle: Optional[FrontendPrefixBundle] = None,
    max_frontend_chars: int = 200_000,
    ui_result: Optional[UiSurfacePullResult] = None,
    ui_retriever: Optional[DemandDrivenUiRetriever] = None,
    ui_file: Optional[Path] = None,
) -> Tuple[PageRuleLedger, GateReport]:
    """Execute bounded 1-round tier-routed S3 reflow: FE -> S1b, BE -> S2, UI -> S1c."""
    ep_map = {f"{ep.method} {ep.path}": ep for ep in fact_index.endpoints}
    plan_ctx_ids = {c.context_id for c in plan.shared_contexts}
    ledger_behavior_map = {b.action_id: b for b in ledger.behaviors}
    plan_with_ledger_ctxs = plan.model_copy(update={"shared_contexts": list(ledger.shared_contexts)})
    active_bundle = prefix_bundle

    if fe_dir is not None:
        fe_dir.mkdir(parents=True, exist_ok=True)
    if traces_dir is not None:
        traces_dir.mkdir(parents=True, exist_ok=True)

    for aid in r1_report.reflow_action_ids:
        behavior = next((b for b in plan.behaviors if b.action_id == aid), None)
        if behavior is None:
            continue
        ledger_action_rules = [r for r in ledger.rules if aid in r.action_ids]
        related_rule_ids = {r.rule_id for r in ledger_action_rules}
        action_findings = [
            f
            for f in r1_report.findings
            if f.severity == "ERROR"
            and (f.target_id == aid or f.target_id in related_rule_ids)
        ]
        if not action_findings:
            continue

        fe_trace = fe_by_id.get(aid)
        fe_findings, be_findings = partition_reflow_findings_by_tier(
            behavior, ledger_action_rules, action_findings, fe_trace
        )

        # Tier-isolated prior rules with action_ids strictly scoped to [aid]
        prev_fe_rules = [
            r.model_copy(update={"action_ids": [aid]})
            for r in ledger_action_rules
            if _is_frontend_rule_atom(r, behavior, fe_trace)
        ]
        prev_be_rules = [
            r.model_copy(update={"action_ids": [aid]})
            for r in ledger_action_rules
            if not _is_frontend_rule_atom(r, behavior, fe_trace)
        ]

        if fe_findings:
            if active_bundle is None:
                active_bundle = build_frontend_prefix(
                    fact_index,
                    repo_root,
                    client_root=client_dir,
                    max_frontend_chars=max_frontend_chars,
                )
            fe_reflow_res, _ = reflow_frontend_rules_for_action(
                plan_with_ledger_ctxs,
                fact_index,
                behavior,
                repo_root,
                provider,
                reflow_findings=fe_findings,
                previous_rules=prev_fe_rules,
                client_root=client_dir,
                max_frontend_chars=max_frontend_chars,
                prefix_bundle=active_bundle,
            )
            merged_fe = merge_reflow_result(
                fe_trace,
                fe_reflow_res,
                prev_observed=fe_trace.trace.observed_ranges if fe_trace else active_bundle.observed_ranges,
                prev_behavior=ledger_behavior_map.get(aid),
                fallback_shared_contexts=ledger.shared_contexts,
                plan_ctx_ids=plan_ctx_ids,
            )
            fe_by_id[aid] = merged_fe
            if fe_dir is not None:
                (fe_dir / f"{aid}.json").write_text(
                    merged_fe.model_dump_json(indent=2), encoding="utf-8"
                )
            print(
                f"[S3->S1b FE Reflow] {aid} | rules={len(merged_fe.rules)} "
                f"llm_turns={merged_fe.trace.total_llm_turns} elapsed={merged_fe.trace.elapsed_ms}ms"
            )

        if be_findings and behavior.api_endpoints:
            be_trace = be_by_id.get(aid)
            be_reflow_res = retriever.pull_action(
                behavior,
                ep_map,
                ledger.shared_contexts,
                provider,
                reflow_findings=be_findings,
                previous_rules=prev_be_rules,
            )
            merged_be = merge_reflow_result(
                be_trace,
                be_reflow_res,
                prev_observed=(
                    be_trace.trace.observed_ranges
                    if be_trace is not None
                    else ledger.observed_ranges_by_action.get(aid)
                ),
                prev_behavior=ledger_behavior_map.get(aid),
                fallback_shared_contexts=ledger.shared_contexts,
                plan_ctx_ids=plan_ctx_ids,
            )
            be_by_id[aid] = merged_be
            if traces_dir is not None:
                (traces_dir / f"{aid}.json").write_text(
                    merged_be.model_dump_json(indent=2), encoding="utf-8"
                )
            print(
                f"[S3->S2 BE Reflow] {aid} | rules={len(merged_be.rules)} "
                f"observed_files={len(merged_be.trace.observed_ranges)} "
                f"tool_turns={merged_be.trace.tool_turns} elapsed={merged_be.trace.elapsed_ms}ms"
            )

    updated_ui = ui_result
    if r1_report.reflow_ui and ui_retriever is not None:
        ui_findings = [
            f
            for f in r1_report.findings
            if f.severity == "ERROR" and f.target_id.startswith("UI_")
        ]
        if ui_findings:
            ui_reflow_res = ui_retriever.pull_ui_surfaces(
                fact_index,
                plan,
                provider,
                reflow_findings=ui_findings,
                previous_surfaces=ui_result.ui_surfaces if ui_result else None,
            )
            updated_ui = merge_ui_reflow_result(ui_result, ui_reflow_res)
            if ui_file is not None:
                ui_file.write_text(updated_ui.model_dump_json(indent=2), encoding="utf-8")
            print(
                f"[S3->S1c UI Reflow] surfaces={len(updated_ui.ui_surfaces)} "
                f"observed_files={len(updated_ui.trace.observed_ranges)} "
                f"tool_turns={ui_reflow_res.trace.tool_turns} elapsed={ui_reflow_res.trace.elapsed_ms}ms"
            )

    combined_for_s3 = merge_frontend_and_backend_results(
        list(fe_by_id.values()), list(be_by_id.values())
    )
    final_ledger = assemble_ledger(plan, combined_for_s3, ui_result=updated_ui)
    r2_report = validate_ledger(
        final_ledger, fact_index, repo_root, client_root=client_dir
    )
    return final_ledger, r2_report


def _cmd_s3_gate(args: argparse.Namespace) -> None:
    """S3: Run deterministic G1-G5 gate and optional tier-routed reflow (S1b / S2 / S1c)."""
    work_dir = Path(args.dir)
    fact_index = FactIndex.model_validate_json(
        (work_dir / "01_fact_index.json").read_text(encoding="utf-8")
    )
    plan = BehaviorPlan.model_validate_json(
        (work_dir / "02_behavior_plan.json").read_text(encoding="utf-8")
    )
    ledger = PageRuleLedger.model_validate_json(
        (work_dir / "04_ledger_raw.json").read_text(encoding="utf-8")
    )
    repo_root = Path(args.repo_root)
    client_dir = _resolve_client_dir(args)

    r1 = validate_ledger(ledger, fact_index, repo_root, client_root=client_dir)
    (work_dir / "05_gate_report_r1.json").write_text(
        r1.model_dump_json(indent=2), encoding="utf-8"
    )
    print(
        f"[S3 R1] passed={r1.passed} | findings={len(r1.findings)} "
        f"| reflow_actions={r1.reflow_action_ids} | reflow_ui={r1.reflow_ui} | metrics={r1.metrics}"
    )

    final_ledger = ledger
    if not r1.passed and args.reflow and (r1.reflow_action_ids or r1.reflow_ui):
        retriever = DemandDrivenActionRetriever(repo_root, client_root=client_dir)
        ui_retriever = DemandDrivenUiRetriever(repo_root, client_root=client_dir)
        provider = _build_provider(args)
        traces_dir = work_dir / "03_action_traces"
        existing, skipped_traces = load_matching_traces(traces_dir, plan)
        for msg in skipped_traces:
            print(f"[S3 stale trace skipped] {msg}")

        fe_dir = work_dir / "03_fe_traces"
        fe_traces, _ = load_matching_traces(fe_dir, plan)

        ui_file = work_dir / "03_ui_surfaces.json"
        ui_res, stale_ui = load_matching_ui_surfaces(ui_file, plan)
        if stale_ui:
            print(f"[S3 stale ui_surfaces skipped] {stale_ui}")

        final_ledger, r2 = execute_s3_reflow(
            plan=plan,
            fact_index=fact_index,
            ledger=ledger,
            r1_report=r1,
            fe_by_id=fe_traces,
            be_by_id=existing,
            repo_root=repo_root,
            client_dir=client_dir,
            retriever=retriever,
            provider=provider,
            fe_dir=fe_dir,
            traces_dir=traces_dir,
            ui_result=ui_res,
            ui_retriever=ui_retriever,
            ui_file=ui_file,
        )
        (work_dir / "05_gate_report_r2.json").write_text(
            r2.model_dump_json(indent=2), encoding="utf-8"
        )
        print(
            f"[S3 R2] passed={r2.passed} | findings={len(r2.findings)} "
            f"| reflow_actions={r2.reflow_action_ids} | reflow_ui={r2.reflow_ui} | metrics={r2.metrics}"
        )
        print(f"[S3 usage] {provider.get_usage_stats()}")

    (work_dir / "06_ledger_final.json").write_text(
        final_ledger.model_dump_json(indent=2), encoding="utf-8"
    )
    print(f"[S3] Wrote {work_dir / '06_ledger_final.json'}")


def load_matching_fact_index(
    work_dir: Path,
    expected_entry_id: str,
) -> Tuple[Optional[FactIndex], Optional[str]]:
    """Load 01_fact_index.json only when its entry_id matches the ledger's entry_id."""
    fact_file = work_dir / "01_fact_index.json"
    if not fact_file.is_file():
        return None, None
    fi = FactIndex.model_validate_json(fact_file.read_text(encoding="utf-8"))
    if expected_entry_id and fi.entry_id != expected_entry_id:
        return None, (
            f"01_fact_index.json entry_id mismatch ({fi.entry_id!r} != {expected_entry_id!r}); skipped"
        )
    return fi, None


def _cmd_export_schemas(args: argparse.Namespace) -> None:
    """Export canonical JSON Schema contract files (FactIndex, ProjectedSrsDocument, ProjectedTestSuite)."""
    out_dir = Path(args.out)
    written = export_contract_schemas(out_dir)
    for name, path in written.items():
        print(f"[SCHEMA] {name} -> {path}")


def _cmd_s4_project(args: argparse.Namespace) -> None:
    """S4: Project 06_ledger_final.json into self-contained JSON contracts and clean/verified Markdown."""
    work_dir = Path(args.dir)
    ledger = PageRuleLedger.model_validate_json(
        (work_dir / args.ledger_file).read_text(encoding="utf-8")
    )
    fact_index, fact_warn = load_matching_fact_index(work_dir, ledger.entry_id)
    if fact_warn:
        print(f"[S4 warn] {fact_warn}")

    audit_srs = render_srs_markdown(ledger, fact_index=fact_index)
    audit_tests = render_tests_markdown(ledger)

    if not args.llm:
        (work_dir / "07_srs_view.md").write_text(audit_srs, encoding="utf-8")
        (work_dir / "08_tests_view.md").write_text(audit_tests, encoding="utf-8")
        print(f"[S4 0-LLM] Wrote 07_srs_view.md and 08_tests_view.md in {work_dir}")
        return

    (work_dir / "07_ledger_audit_srs.md").write_text(audit_srs, encoding="utf-8")
    (work_dir / "08_ledger_audit_tests.md").write_text(audit_tests, encoding="utf-8")

    chunks = plan_s4_module_chunks(ledger, max_rules_per_chunk=args.max_rules_per_chunk)
    print(
        f"[S4 LLM] Partitioned {len(ledger.rules)} rules into {len(chunks)} module chunks "
        f"(cap={args.max_rules_per_chunk}, workers={1 if args.sequential else args.workers})"
    )

    provider = _build_provider(args)
    try:
        bundle = project_ledger_with_llm(
            ledger,
            provider,
            max_retries=args.max_retries,
            max_rules_per_chunk=args.max_rules_per_chunk,
            workers=args.workers,
            concurrent=not args.sequential,
            fact_index=fact_index,
        )
    finally:
        print(f"[S4 usage] {provider.get_usage_stats()}")

    (work_dir / "07_srs_projected.json").write_text(
        bundle.srs.model_dump_json(indent=2), encoding="utf-8"
    )
    (work_dir / "08_tests_projected.json").write_text(
        bundle.tests.model_dump_json(indent=2), encoding="utf-8"
    )
    (work_dir / "09_s4_projection_report.json").write_text(
        bundle.report.model_dump_json(indent=2), encoding="utf-8"
    )
    (work_dir / "07_srs_view.md").write_text(bundle.srs_markdown, encoding="utf-8")
    (work_dir / "07_srs_verified.md").write_text(bundle.srs_verified_markdown, encoding="utf-8")
    (work_dir / "08_tests_view.md").write_text(bundle.tests_markdown, encoding="utf-8")

    print(
        f"[S4 LLM] passed={bundle.report.passed} | metrics={bundle.report.metrics} "
        f"| outputs=07_srs_view.md,07_srs_verified.md,07_srs_projected.json"
    )
    for w in bundle.report.warnings:
        print(f"  [S4 warn] {w}")


def _run_entry_end_to_end(
    entry_dir: Path,
    *,
    repo_root: Path,
    client_dir: Optional[Path],
    repo_index: RepoIndex,
    graph_store: GraphStore,
    args: argparse.Namespace,
) -> Dict[str, Any]:
    """Run S1 (S1a+S1b) -> S2 -> S3 (R1 + optional R2 reflow) -> S4 for one page directory."""
    t0 = time.monotonic()
    fact_index = FactIndex.model_validate_json(
        (entry_dir / "01_fact_index.json").read_text(encoding="utf-8")
    )
    provider = _build_provider(args)
    max_fe_chars = int(args.max_frontend_chars)
    workers = max(1, int(args.workers))

    # --- S1 (S1a + S1b) ---
    prefix_bundle = build_frontend_prefix(
        fact_index,
        repo_root,
        client_root=client_dir,
        max_frontend_chars=max_fe_chars,
    )
    plan, diag = decompose_behaviors_with_diagnostics(
        fact_index,
        repo_root,
        provider,
        client_root=client_dir,
        max_frontend_chars=max_fe_chars,
        prefix_bundle=prefix_bundle,
    )
    print(
        f"[S1a] behaviors={len(plan.behaviors)} shared_contexts={len(plan.shared_contexts)} "
        f"covered_apis={diag.covered_endpoints_by_llm}/{diag.total_endpoints} "
        f"auto_filled={diag.auto_filled_count} cov_retries={diag.coverage_retries} "
        f"fmt_retries={diag.format_retries}",
        flush=True,
    )
    ui_budget = UiPullBudget(
        max_tool_turns=int(getattr(args, "ui_max_steps", 4)),
        entry_view_char_budget=int(getattr(args, "ui_char_budget", 36_000)),
    )
    ui_retriever = DemandDrivenUiRetriever(
        repo_root,
        client_root=client_dir,
        repo_index=repo_index,
        graph_store=graph_store,
        budget=ui_budget,
    )
    with ThreadPoolExecutor(max_workers=2) as s1_pool:
        fut_fe = s1_pool.submit(
            extract_frontend_rules_with_shared_prefix,
            plan,
            fact_index,
            repo_root,
            provider,
            client_root=client_dir,
            max_frontend_chars=max_fe_chars,
            max_actions_per_batch=int(args.fe_batch_size),
            workers=workers,
            prefix_bundle=prefix_bundle,
        )
        fut_ui = s1_pool.submit(
            ui_retriever.pull_ui_surfaces,
            fact_index,
            plan,
            provider,
        )
        plan, fe_results, fe_warns = fut_fe.result()
        ui_res = fut_ui.result()

    fe_rule_total = sum(len(r.rules) for r in fe_results)
    ui_item_total = sum(len(s.items) for s in ui_res.ui_surfaces)
    print(
        f"[S1b FE] rules={fe_rule_total} across {len(fe_results)} behaviors "
        f"(prefix_chars={prefix_bundle.total_chars}, warnings={len(fe_warns)})",
        flush=True,
    )
    print(
        f"[S1c UI] surfaces={len(ui_res.ui_surfaces)} items={ui_item_total} "
        f"tool_turns={ui_res.trace.tool_turns} llm_turns={ui_res.trace.total_llm_turns} "
        f"chars={ui_res.trace.chars_read} elapsed={ui_res.trace.elapsed_ms}ms "
        f"stop={ui_res.trace.stop_reason}",
        flush=True,
    )
    fe_dir = entry_dir / "03_fe_traces"
    fe_dir.mkdir(parents=True, exist_ok=True)
    for res in fe_results:
        (fe_dir / f"{res.action_id}.json").write_text(
            res.model_dump_json(indent=2), encoding="utf-8"
        )
    ui_file = entry_dir / "03_ui_surfaces.json"
    ui_file.write_text(ui_res.model_dump_json(indent=2), encoding="utf-8")
    (entry_dir / "02_behavior_plan.json").write_text(
        plan.model_dump_json(indent=2), encoding="utf-8"
    )
    (entry_dir / "02_s1_diagnostics.json").write_text(
        json.dumps(
            {
                **diag.model_dump(),
                "fe_prefix_chars": prefix_bundle.total_chars,
                "fe_prefix_lines": prefix_bundle.total_lines,
                "fe_warnings": fe_warns,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    # --- S2 (Pure Backend + endpoint-set dedup) ---
    budget = ActionPullBudget(
        write_max_tool_turns=args.write_max_steps,
        read_max_tool_turns=args.read_max_steps,
        max_chars_per_action=args.action_char_budget,
    )
    retriever = DemandDrivenActionRetriever(
        repo_root,
        client_root=client_dir,
        repo_index=repo_index,
        graph_store=graph_store,
        budget=budget,
    )
    ep_map = {f"{ep.method} {ep.path}": ep for ep in fact_index.endpoints}
    primary_behaviors, followers_by_primary = deduplicate_backend_pull_groups(plan.behaviors)
    traces_dir = entry_dir / "03_action_traces"
    traces_dir.mkdir(parents=True, exist_ok=True)
    be_results_by_id: Dict[str, ActionEvidenceResult] = {}

    def _pull_one(b: BehaviorUnit) -> None:
        res = retriever.pull_action(b, ep_map, plan.shared_contexts, provider)
        be_results_by_id[b.action_id] = res
        (traces_dir / f"{b.action_id}.json").write_text(
            res.model_dump_json(indent=2), encoding="utf-8"
        )
        print(
            f"[S2 BE] {b.action_id} ({b.name}) | rules={len(res.rules)} "
            f"tool_turns={res.trace.tool_turns} llm_turns={res.trace.total_llm_turns} "
            f"chars={res.trace.chars_read} elapsed={res.trace.elapsed_ms}ms stop={res.trace.stop_reason}",
            flush=True,
        )
        for follower in followers_by_primary.get(b.action_id, []):
            reused = clone_reused_backend_result(res, follower)
            be_results_by_id[follower.action_id] = reused
            (traces_dir / f"{follower.action_id}.json").write_text(
                reused.model_dump_json(indent=2), encoding="utf-8"
            )
            print(
                f"[S2 BE reuse] {follower.action_id} ({follower.name}) <- {b.action_id} "
                f"| rules={len(reused.rules)} (0 LLM calls)",
                flush=True,
            )

    eff_workers = max(1, min(workers, len(primary_behaviors))) if primary_behaviors else 1
    if eff_workers == 1:
        for b in primary_behaviors:
            _pull_one(b)
    else:
        with ThreadPoolExecutor(max_workers=eff_workers) as pool:
            futs = [pool.submit(_pull_one, b) for b in primary_behaviors]
            for fut in as_completed(futs):
                fut.result()

    merged_results = merge_frontend_and_backend_results(
        fe_results, list(be_results_by_id.values())
    )
    ledger = assemble_ledger(plan, merged_results, ui_result=ui_res)
    (entry_dir / "04_ledger_raw.json").write_text(
        ledger.model_dump_json(indent=2), encoding="utf-8"
    )

    # --- S3 (Deterministic G1-G5 Gate + optional 1-round reflow) ---
    r1 = validate_ledger(ledger, fact_index, repo_root, client_root=client_dir)
    (entry_dir / "05_gate_report_r1.json").write_text(
        r1.model_dump_json(indent=2), encoding="utf-8"
    )
    print(
        f"[S3 R1] passed={r1.passed} | rules={len(ledger.rules)} ui_surfaces={len(ledger.ui_surfaces)} "
        f"| findings={len(r1.findings)} | reflow_actions={r1.reflow_action_ids} | reflow_ui={r1.reflow_ui}",
        flush=True,
    )
    final_ledger = ledger
    final_report = r1
    reflow_used = False

    if not r1.passed and (not args.no_reflow) and (r1.reflow_action_ids or r1.reflow_ui):
        reflow_used = True
        fe_by_id = {r.action_id: r for r in fe_results}
        final_ledger, final_report = execute_s3_reflow(
            plan=plan,
            fact_index=fact_index,
            ledger=ledger,
            r1_report=r1,
            fe_by_id=fe_by_id,
            be_by_id=be_results_by_id,
            repo_root=repo_root,
            client_dir=client_dir,
            retriever=retriever,
            provider=provider,
            fe_dir=fe_dir,
            traces_dir=traces_dir,
            prefix_bundle=prefix_bundle,
            max_frontend_chars=max_fe_chars,
            ui_result=ui_res,
            ui_retriever=ui_retriever,
            ui_file=ui_file,
        )
        (entry_dir / "05_gate_report_r2.json").write_text(
            final_report.model_dump_json(indent=2), encoding="utf-8"
        )
        print(
            f"[S3 R2] passed={final_report.passed} | rules={len(final_ledger.rules)} "
            f"ui_surfaces={len(final_ledger.ui_surfaces)} | findings={len(final_report.findings)} "
            f"| reflow_actions={final_report.reflow_action_ids} | reflow_ui={final_report.reflow_ui}",
            flush=True,
        )

    (entry_dir / "06_ledger_final.json").write_text(
        final_ledger.model_dump_json(indent=2), encoding="utf-8"
    )

    # --- S4 (Dual-view Projection) ---
    audit_srs = render_srs_markdown(final_ledger, fact_index=fact_index)
    audit_tests = render_tests_markdown(final_ledger)
    s4_passed = True
    s4_metrics: Dict[str, float] = {}

    if args.no_s4_llm:
        (entry_dir / "07_srs_view.md").write_text(audit_srs, encoding="utf-8")
        (entry_dir / "08_tests_view.md").write_text(audit_tests, encoding="utf-8")
    else:
        (entry_dir / "07_ledger_audit_srs.md").write_text(audit_srs, encoding="utf-8")
        (entry_dir / "08_ledger_audit_tests.md").write_text(audit_tests, encoding="utf-8")
        s4_chunks = plan_s4_module_chunks(final_ledger, max_rules_per_chunk=args.max_rules_per_chunk)
        print(
            f"[S4 LLM] projecting {len(final_ledger.rules)} rules across {len(s4_chunks)} chunks (workers={workers})",
            flush=True,
        )
        bundle = project_ledger_with_llm(
            final_ledger,
            provider,
            max_retries=args.max_retries,
            max_rules_per_chunk=args.max_rules_per_chunk,
            workers=workers,
            concurrent=workers > 1,
            fact_index=fact_index,
        )
        (entry_dir / "07_srs_projected.json").write_text(
            bundle.srs.model_dump_json(indent=2), encoding="utf-8"
        )
        (entry_dir / "08_tests_projected.json").write_text(
            bundle.tests.model_dump_json(indent=2), encoding="utf-8"
        )
        (entry_dir / "09_s4_projection_report.json").write_text(
            bundle.report.model_dump_json(indent=2), encoding="utf-8"
        )
        (entry_dir / "07_srs_view.md").write_text(bundle.srs_markdown, encoding="utf-8")
        (entry_dir / "07_srs_verified.md").write_text(
            bundle.srs_verified_markdown, encoding="utf-8"
        )
        (entry_dir / "08_tests_view.md").write_text(bundle.tests_markdown, encoding="utf-8")
        s4_passed = bundle.report.passed
        s4_metrics = dict(bundle.report.metrics)
        print(
            f"[S4 LLM] passed={s4_passed} | sc={int(s4_metrics.get('projected_srs_scenario_count', 0))} "
            f"srs={int(s4_metrics.get('projected_srs_rule_count', 0))} "
            f"tc={int(s4_metrics.get('projected_test_case_count', 0))} "
            f"srs_acct={s4_metrics.get('srs_rule_accountability', 0.0):.3f} "
            f"test_acct={s4_metrics.get('test_rule_accountability', 0.0):.3f}",
            flush=True,
        )

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    usage = provider.get_usage_stats()
    return {
        "entry_id": fact_index.entry_id,
        "page_title": fact_index.page_title,
        "status": "succeeded" if (final_report.passed and s4_passed) else "failed",
        "elapsed_ms": elapsed_ms,
        "endpoints": len(fact_index.endpoints),
        "with_callsites": sum(1 for e in fact_index.endpoints if e.frontend_call_sites),
        "behaviors": len(final_ledger.behaviors),
        "auto_filled": diag.auto_filled_count,
        "rules": len(final_ledger.rules),
        "s3_r1_passed": r1.passed,
        "s3_final_passed": final_report.passed,
        "s3_reflow_used": reflow_used,
        "s3_warnings": sum(1 for f in final_report.findings if f.severity != "ERROR"),
        "valid_anchor_ratio": float(final_report.metrics.get("valid_anchor_ratio", 1.0)),
        "s4_passed": s4_passed,
        "projected_srs_rules": int(s4_metrics.get("projected_srs_rule_count", 0)),
        "projected_test_cases": int(s4_metrics.get("projected_test_case_count", 0)),
        "srs_accountability": float(s4_metrics.get("srs_rule_accountability", 1.0)),
        "test_accountability": float(s4_metrics.get("test_rule_accountability", 1.0)),
        "test_action_coverage": float(s4_metrics.get("test_action_coverage", 1.0)),
        "usage": usage,
        "error": None if (final_report.passed and s4_passed) else "gate_or_projection_failed",
    }


def _cmd_batch_run(args: argparse.Namespace) -> None:
    """Batch benchmark runner: S0 -> S1 -> S2 -> S3 -> S4 across multiple pages with --resume & run_summary.json."""
    t_all = time.monotonic()
    repo_root = Path(args.repo_root).resolve()
    client_dir = _resolve_client_dir(args)
    out_root = Path(args.out)
    out_root.mkdir(parents=True, exist_ok=True)
    queries = [q.strip() for q in (args.entry or "").split(",") if q.strip()]

    if args.skip_s0:
        entry_dirs = sorted(
            p.parent for p in out_root.glob("*/01_fact_index.json") if p.is_file()
        )
        if queries:
            needles = [q.lower() for q in queries]
            entry_dirs = [
                d for d in entry_dirs if any(n in d.name.lower() for n in needles)
            ]
        if args.limit and args.limit > 0:
            entry_dirs = entry_dirs[: args.limit]
    else:
        entry_dirs = export_fact_index_from_case_builder(
            project_root=repo_root,
            out_dir=out_root,
            client_dir=client_dir,
            framework=args.framework,
            entry_queries=queries,
            include_unmatched=args.include_unmatched,
            include_standalone=getattr(args, "include_standalone", False),
            auto_index=not getattr(args, "no_auto_index", False),
            list_only=False,
            limit=args.limit,
        )

    if not entry_dirs:
        raise ValueError("批量运行未找到任何可处理页面目录。")

    # Share RepoIndex & GraphStore across all pages in this batch
    repo_index = RepoIndex(str(repo_root))
    graph_store = GraphStore(str(repo_root), repo_index=repo_index)
    use_s4_llm = not args.no_s4_llm
    per_entry: List[Dict[str, Any]] = []
    summary_file = out_root / "run_summary.json"

    for idx, entry_dir in enumerate(entry_dirs, start=1):
        prefix = f"[{idx}/{len(entry_dirs)}]"
        if args.resume and is_entry_completed(entry_dir, use_s4_llm=use_s4_llm):
            rec = _load_existing_entry_record(entry_dir)
            per_entry.append(rec)
            print(
                f"{prefix} [RESUME SKIP] {rec['page_title']} ({rec['entry_id']}) "
                f"| rules={rec['rules']} cases={rec['projected_test_cases']}"
            )
        else:
            print(f"\n{prefix} === Running {entry_dir.name} ===")
            try:
                rec = _run_entry_end_to_end(
                    entry_dir,
                    repo_root=repo_root,
                    client_dir=client_dir,
                    repo_index=repo_index,
                    graph_store=graph_store,
                    args=args,
                )
                per_entry.append(rec)
                print(
                    f"{prefix} [{rec['status'].upper()}] {rec['page_title']} | "
                    f"ep={rec['endpoints']} beh={rec['behaviors']} rules={rec['rules']} "
                    f"s3={rec['s3_final_passed']}(r1={rec['s3_r1_passed']},warn={rec['s3_warnings']}) "
                    f"s4={rec['s4_passed']}(srs={rec['projected_srs_rules']},tc={rec['projected_test_cases']}) "
                    f"tokens={rec['usage'].get('total_tokens', 0)} elapsed={rec['elapsed_ms']}ms"
                )
            except Exception as exc:
                fi_path = entry_dir / "01_fact_index.json"
                eid, title = entry_dir.name, entry_dir.name
                if fi_path.is_file():
                    try:
                        fi_tmp = FactIndex.model_validate_json(fi_path.read_text(encoding="utf-8"))
                        eid, title = fi_tmp.entry_id, fi_tmp.page_title
                    except Exception:
                        pass
                rec = {
                    "entry_id": eid,
                    "page_title": title,
                    "status": "failed",
                    "elapsed_ms": 0,
                    "error": f"{type(exc).__name__}: {exc}",
                    "usage": {},
                }
                per_entry.append(rec)
                print(f"{prefix} [ERROR] {title} ({eid}): {rec['error']}")

        # Flush incremental summary after every page so interrupted batches remain inspectable
        summary = build_batch_run_summary(
            per_entry,
            repo_root=str(repo_root),
            framework=args.framework,
            model=args.model,
            total_elapsed_ms=int((time.monotonic() - t_all) * 1000),
        )
        summary_file.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    final_summary = build_batch_run_summary(
        per_entry,
        repo_root=str(repo_root),
        framework=args.framework,
        model=args.model,
        total_elapsed_ms=int((time.monotonic() - t_all) * 1000),
    )
    summary_file.write_text(
        json.dumps(final_summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n[BATCH DONE] Wrote {summary_file}")
    print(f"  entries: {final_summary['entries']}")
    print(f"  quality: {final_summary['quality']}")
    print(f"  usage:   {final_summary['usage']}")


def _add_client_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--client-dir", "--client-root", dest="client_dir", default=None, help="Frontend root directory")


def _add_llm_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--base-url", default=None, help="OpenAI-compatible base URL")
    p.add_argument("--api-key", default=None, help="API key")
    p.add_argument("--model", default=None, help="Model name")
    p.add_argument("-v", "--verbose", action="store_true", help="Enable DEBUG logging")
    p.add_argument("-q", "--quiet", action="store_true", help="Suppress INFO logs (warnings/errors only)")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="5-Stage CodeGraph-backed Rule Ledger + Demand-Driven PoC CLI"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_s0 = sub.add_parser("s0-index", help="S0: Export lightweight 01_fact_index.json (no call_tree)")
    p_s0.add_argument("--repo-root", required=True)
    _add_client_args(p_s0)
    p_s0.add_argument("--framework", default=None, help="Frontend adapter framework name (auto-detected when omitted)")
    p_s0.add_argument("--entry", default="", help="Comma-separated page filters")
    p_s0.add_argument("--out", default="poc_out")
    p_s0.add_argument("--limit", type=int, default=None, help="Optional max number of entries to export")
    p_s0.add_argument("--include-unmatched", action="store_true")
    p_s0.add_argument(
        "--include-standalone",
        action="store_true",
        help="Include standalone view components not wired in static router tables",
    )
    p_s0.add_argument("--no-auto-index", action="store_true", help="Do not auto-run codegraph init when .codegraph index is missing")
    p_s0.add_argument("--list-entries", action="store_true")
    p_s0.add_argument("-v", "--verbose", action="store_true", help="Enable DEBUG logging")
    p_s0.add_argument("-q", "--quiet", action="store_true", help="Suppress INFO logs")
    p_s0.set_defaults(func=_cmd_s0_index)

    p_s1 = sub.add_parser("s1-decompose", help="S1: Full-frontend S1a plan + concurrent S1b FE rules & S1c UI surfaces")
    p_s1.add_argument("--dir", required=True)
    p_s1.add_argument("--repo-root", required=True)
    _add_client_args(p_s1)
    p_s1.add_argument("--max-frontend-chars", type=int, default=200_000)
    p_s1.add_argument("--fe-batch-size", type=int, default=8, help="Max behaviors per S1b frontend extraction batch")
    p_s1.add_argument("--ui-max-steps", type=int, default=4, help="Max tool turns for S1c UI surface pull")
    p_s1.add_argument("--ui-char-budget", type=int, default=36_000, help="Turn 0 inline char budget for S1c UI surface pull")
    p_s1.add_argument("--workers", type=int, default=4, help="Concurrent workers for S1b frontend batches")
    p_s1.add_argument("--skip-frontend-rules", action="store_true", help="Only run S1a behavior decomposition")
    p_s1.add_argument("--fallback-by-endpoint", action="store_true", help="0-LLM 1-endpoint-per-action plan")
    p_s1.add_argument("--dry-run", action="store_true", help="Only measure S1 prompt size")
    _add_llm_args(p_s1)
    p_s1.set_defaults(func=_cmd_s1_decompose)

    p_s1_ui = sub.add_parser("s1-ui", help="S1c: Standalone on-demand UI structure pull -> 03_ui_surfaces.json")
    p_s1_ui.add_argument("--dir", required=True)
    p_s1_ui.add_argument("--repo-root", required=True)
    _add_client_args(p_s1_ui)
    p_s1_ui.add_argument("--ui-max-steps", type=int, default=4, help="Max tool turns for S1c UI surface pull")
    p_s1_ui.add_argument("--ui-char-budget", type=int, default=36_000, help="Turn 0 inline char budget for S1c UI surface pull")
    _add_llm_args(p_s1_ui)
    p_s1_ui.set_defaults(func=_cmd_s1_ui)

    p_s2 = sub.add_parser("s2-pull", help="S2: Pure backend progressive pull per BehaviorUnit + FE/BE ledger assembly")
    p_s2.add_argument("--dir", required=True)
    p_s2.add_argument("--repo-root", required=True)
    _add_client_args(p_s2)
    p_s2.add_argument("--action", default=None, help="Comma-separated action_id filter (e.g. ACT_01)")
    p_s2.add_argument("--filter", default=None, help="Substring filter on action name/endpoint (e.g. keyword)")
    p_s2.add_argument("--write-max-steps", type=int, default=8)
    p_s2.add_argument("--read-max-steps", type=int, default=4)
    p_s2.add_argument(
        "--action-char-budget",
        type=int,
        default=16_000,
        help="Soft char threshold for trimming subsequent oversized tool outputs (0 disables soft trim)",
    )
    p_s2.add_argument("--workers", type=int, default=1, help="Concurrent worker threads for multi-action runs")
    _add_llm_args(p_s2)
    p_s2.set_defaults(func=_cmd_s2_pull)

    p_s3 = sub.add_parser("s3-gate", help="S3: G1-G5 gate + optional single-action S3->S2 reflow")
    p_s3.add_argument("--dir", required=True)
    p_s3.add_argument("--repo-root", required=True)
    _add_client_args(p_s3)
    p_s3.add_argument("--reflow", action="store_true", help="Execute max 1 S3->S2 reflow on failing action_ids")
    _add_llm_args(p_s3)
    p_s3.set_defaults(func=_cmd_s3_gate)

    p_s4 = sub.add_parser("s4-project", help="S4: Project 06_ledger_final.json into 07_srs_view.md & 08_tests_view.md")
    p_s4.add_argument("--dir", required=True)
    p_s4.add_argument("--ledger-file", default="06_ledger_final.json")
    p_s4.add_argument(
        "--llm",
        action="store_true",
        help="Use bounded Map-Reduce tool-less LLM projection (saves 0-LLM audit views as 07/08_ledger_audit_*.md)",
    )
    p_s4.add_argument("--max-rules-per-chunk", type=int, default=35, help="Max rules per module projection chunk")
    p_s4.add_argument("--workers", type=int, default=4, help="Concurrent worker threads for S4 chunks")
    p_s4.add_argument("--max-retries", type=int, default=2, help="Max schema/provenance self-correction retries")
    p_s4.add_argument("--sequential", action="store_true", help="Run S4 chunks sequentially")
    _add_llm_args(p_s4)
    p_s4.set_defaults(func=_cmd_s4_project)

    p_schema = sub.add_parser(
        "export-schemas",
        help="Export canonical input/output JSON Schema files (fact_index, srs_output, tests_output)",
    )
    p_schema.add_argument("--out", default="poc_schemas", help="Target directory for .schema.json files")
    p_schema.set_defaults(func=_cmd_export_schemas)

    p_batch = sub.add_parser(
        "batch-run",
        help="Batch benchmark runner: S0 -> S1 -> S2 -> S3 -> S4 across pages with --resume and run_summary.json",
    )
    p_batch.add_argument("--repo-root", required=True)
    _add_client_args(p_batch)
    p_batch.add_argument("--framework", default=None, help="Frontend adapter framework name (auto-detected when omitted)")
    p_batch.add_argument("--entry", default="", help="Optional comma-separated page filters (empty = all pages)")
    p_batch.add_argument("--out", required=True, help="Output root directory for batch pages and run_summary.json")
    p_batch.add_argument("--limit", type=int, default=None, help="Optional max number of pages to run")
    p_batch.add_argument("--include-unmatched", action="store_true")
    p_batch.add_argument(
        "--include-standalone",
        action="store_true",
        help="Include standalone view components not wired in static router tables",
    )
    p_batch.add_argument("--no-auto-index", action="store_true", help="Do not auto-run codegraph init when .codegraph index is missing")
    p_batch.add_argument("--skip-s0", action="store_true", help="Reuse existing */01_fact_index.json under --out")
    p_batch.add_argument("--resume", action="store_true", help="Skip pages whose S3 + S4 reports already passed")
    p_batch.add_argument("--no-reflow", action="store_true", help="Disable 1-round S3->S1b/S2 reflow")
    p_batch.add_argument("--no-s4-llm", action="store_true", help="Use 0-LLM S4 audit views instead of LLM projection")
    p_batch.add_argument("--max-frontend-chars", type=int, default=200_000)
    p_batch.add_argument("--fe-batch-size", type=int, default=8)
    p_batch.add_argument("--ui-max-steps", type=int, default=4)
    p_batch.add_argument("--ui-char-budget", type=int, default=36_000)
    p_batch.add_argument("--write-max-steps", type=int, default=8)
    p_batch.add_argument("--read-max-steps", type=int, default=4)
    p_batch.add_argument("--action-char-budget", type=int, default=16_000)
    p_batch.add_argument("--max-rules-per-chunk", type=int, default=35)
    p_batch.add_argument("--max-retries", type=int, default=2)
    p_batch.add_argument("--workers", type=int, default=4, help="Per-page concurrency for S1b/S2/S4")
    _add_llm_args(p_batch)
    p_batch.set_defaults(func=_cmd_batch_run)

    args = parser.parse_args()
    _configure_logging(
        verbose=bool(getattr(args, "verbose", False)),
        quiet=bool(getattr(args, "quiet", False)),
    )
    args.func(args)


if __name__ == "__main__":
    main()
