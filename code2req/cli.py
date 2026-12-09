"""Minimal 4-subcommand CLI for Code2Req v2: scan | run | export | doctor."""
from __future__ import annotations

import argparse
import datetime
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .deliver.store import AssetStore
from .doctor.doctor import (
    format_console_health_line,
    run_golden_suite,
    run_learn,
    run_post_analyze,
    run_pre_audit,
    summarize_semantic_health,
    write_post_reports,
)
from .runtime.engine import Engine, EngineConfig, EntryOutcome
from .runtime.llm import (
    IModelProvider,
    OpenAICompatibleProvider,
    RunTelemetry,
    bind_run_telemetry,
    summarize_llm_timings,
    telemetry_entry_scope,
)
from .substrate.discovery import ClientDiscoverer, ClientEntry
from .substrate.workspace import atomic_write_json, load_project_config
from .verify.critic import ensure_critic_report

logger = logging.getLogger(__name__)


def _default_llm_env() -> Tuple[str, str, str]:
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


def _entry_wave_key(e: ClientEntry) -> Tuple[int, str]:
    rp = (e.route_path or "").strip("/")
    segs = [s for s in rp.split("/") if s]
    has_param = any(
        seg.startswith(":") or (seg.startswith("{") and seg.endswith("}")) or (seg.startswith("[") and seg.endswith("]"))
        for seg in segs
    )
    return (1 if has_param else 0, rp.lower())


def _filter_entries(
    entries: Sequence[ClientEntry],
    *,
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
) -> List[ClientEntry]:
    inc = [p.strip().lower() for p in include if p and p.strip()]
    exc = [p.strip().lower() for p in exclude if p and p.strip()]
    out: List[ClientEntry] = []
    for e in entries:
        hay = f"{e.entry_id} {e.entry_title} {e.route_path} {e.component_path}".lower()
        if inc and not any(tok in hay for tok in inc):
            continue
        if exc and any(tok in hay for tok in exc):
            continue
        out.append(e)
    return out


def execute_run(
    project_root: str | Path,
    provider: IModelProvider,
    *,
    output_dir: Optional[str | Path] = None,
    client_dir: Optional[str] = None,
    framework: str = "auto",
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
    include_standalone: bool = False,
    mode: str = "full",
    workers: int = 3,
    resume: bool = False,
    max_explore: int = 3,
    max_critic_retries: int = 1,
    semantic_mode: str = "strict",
    cascade_semantic: bool = True,
    include_user_rules: Optional[bool] = None,
) -> Tuple[List[EntryOutcome], Dict[str, Any]]:
    """Run the full v2 pipeline with delivery isolation, content-addressed resume, run.log, and RunTelemetry."""
    proj = Path(project_root).resolve()
    out_dir = Path(output_dir).resolve() if output_dir else (proj / "output_cases")
    store = AssetStore(out_dir)
    proj_cfg = load_project_config(proj, include_user_rules=include_user_rules)

    discoverer = ClientDiscoverer(str(proj), client_root=client_dir, framework=framework, config=proj_cfg)
    engine = Engine(
        str(proj),
        provider,
        config=EngineConfig(
            mode="srs" if mode == "srs" else "full",
            max_explore_turns=max(0, int(max_explore)),
            max_critic_retries=max(0, int(max_critic_retries)),
            semantic_mode=semantic_mode if semantic_mode in ("strict", "warn", "off") else "strict",  # type: ignore[arg-type]
            cascade_semantic=bool(cascade_semantic),
            workers=max(1, int(workers)),
        ),
        project_config=proj_cfg,
        discoverer=discoverer,
    )

    all_entries = _filter_entries(
        discoverer.discover_entries(include_standalone=include_standalone),
        include=include,
        exclude=exclude,
    )
    routed_map = {e.component_path.replace("\\", "/"): (e.entry_title, e.route_path) for e in all_entries if not e.is_standalone}
    cumulative = store.load_passed_assets() if resume else {}

    pending: List[ClientEntry] = []
    skipped_resume = 0
    for entry in all_entries:
        if resume:
            ok, _ = store.can_resume_entry(entry, cumulative, repo_index=engine.repo_index, mode=engine.cfg.mode)
            if ok:
                skipped_resume += 1
                continue
        pending.append(entry)
    pending.sort(key=_entry_wave_key)

    telemetry = RunTelemetry()
    usage_before = provider.get_usage_stats()
    t0 = time.monotonic()
    outcomes: List[EntryOutcome] = []
    failed_records: List[Dict[str, Any]] = []
    state_lock = threading.Lock()
    done_count = 0
    total_pending = len(pending)

    with store.open_run_log(resume=resume), bind_run_telemetry(telemetry):
        logger.info(
            "[Run] 开始执行: 总入口=%s | 续跑跳过=%s | 待处理=%s | mode=%s | workers=%s | semantic=%s",
            len(all_entries), skipped_resume, total_pending, engine.cfg.mode, max(1, int(workers)), engine.cfg.semantic_mode,
        )

        def _process_one(idx: int, entry: ClientEntry) -> EntryOutcome:
            nonlocal done_count
            label = (entry.entry_title or entry.route_path or entry.entry_id)[:28]
            logger.info("[%s/%s] 开始: %s (%s)", idx, total_pending, entry.entry_title, entry.route_path)
            with bind_run_telemetry(telemetry), telemetry_entry_scope(entry.entry_id, label=label):
                try:
                    out = engine.run_entry(entry, routed_components=routed_map)
                    with state_lock:
                        done_count += 1
                        cur_done = done_count
                    if out.passed and out.asset is not None:
                        ev_hashes = store.compute_evidence_hashes(
                            out.asset.metadata.get("observed_files") or (),
                            engine.repo_index,
                        )
                        store.commit_feature(entry, out.asset, evidence_hashes=ev_hashes, cumulative=cumulative)
                        ratio = (out.asset.metadata or {}).get("semantic_verified_ratio")
                        ratio_s = f"{ratio * 100:.0f}%" if isinstance(ratio, (int, float)) else "-"
                        logger.info(
                            "✓ [%s/%s] [%s] 通过: %s 规则, %s 用例 | 实证=%s | 步数=%s | %.1fs",
                            cur_done, total_pending, label,
                            len(out.asset.business_rules), len(out.asset.test_cases),
                            ratio_s, (out.asset.metadata or {}).get("steps_taken", 0), out.duration_ms / 1000.0,
                        )
                    else:
                        dp = store.quarantine_draft(entry, out.asset, out.critic_report, reason=out.error, cumulative=cumulative)
                        with state_lock:
                            failed_records.append({"entry": entry.entry_title, "route": entry.route_path, "error": out.error, "draft_file": str(dp)})
                        logger.error(
                            "✗ [%s/%s] [%s] 门禁未通过 (%.1fs): %s",
                            cur_done, total_pending, label, out.duration_ms / 1000.0, out.error,
                        )
                    return out
                except Exception as exc:
                    rep = ensure_critic_report(None)
                    dp = store.quarantine_draft(entry, None, rep, reason=str(exc), cumulative=cumulative)
                    with state_lock:
                        done_count += 1
                        cur_done = done_count
                        failed_records.append({"entry": entry.entry_title, "route": entry.route_path, "error": str(exc), "draft_file": str(dp)})
                    logger.error("✗ [%s/%s] [%s] 处理异常: %s", cur_done, total_pending, label, exc)
                    return EntryOutcome(entry=entry, asset=None, critic_report=rep, semantic_report=None, passed=False, error=str(exc))

        eff_workers = max(1, int(workers))
        if eff_workers == 1 or len(pending) <= 1:
            for idx, e in enumerate(pending, 1):
                outcomes.append(_process_one(idx, e))
        else:
            with ThreadPoolExecutor(max_workers=min(eff_workers, len(pending))) as pool:
                fut_map = {pool.submit(_process_one, idx, e): idx - 1 for idx, e in enumerate(pending, 1)}
                ordered: Dict[int, EntryOutcome] = {}
                for fut in as_completed(fut_map):
                    ordered[fut_map[fut]] = fut.result()
                outcomes = [ordered[i] for i in range(len(pending))]

        store.export_bundle(list(cumulative.values()), project_name=proj.name)

    usage_after = provider.get_usage_stats()
    usage_delta = {k: int(usage_after.get(k, 0)) - int(usage_before.get(k, 0)) for k in usage_after}
    passed_now = [o for o in outcomes if o.passed and o.asset is not None]
    evaluated_now = [o for o in outcomes if o.asset is not None]
    first_pass_now = sum(1 for o in evaluated_now if o.asset and (o.asset.metadata or {}).get("critic_first_pass"))
    sem_health = summarize_semantic_health([a.model_dump() for a in cumulative.values()])

    summary: Dict[str, Any] = {
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "project_root": str(proj),
        "mode": engine.cfg.mode,
        "workers": max(1, int(workers)),
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "entries": {
            "total": len(all_entries),
            "skipped_resume": skipped_resume,
            "passed": len(passed_now),
            "failed": len(failed_records),
        },
        "usage": usage_delta,
        "quality": {
            "critic_evaluated": len(evaluated_now),
            "critic_rejected": len(evaluated_now) - len(passed_now),
            "critic_first_pass": first_pass_now,
            "semantic_checked_rules": sem_health["checked_rules"],
            "semantic_supported_rules": sem_health["supported_rules"],
            "semantic_verified_ratio": sem_health["rule_verified_ratio"],
            "semantic_incomplete_pages": sem_health["incomplete_passed_page_count"],
        },
        "failed_entries": failed_records,
        "llm_stage_breakdown": summarize_llm_timings(telemetry.all_timings()),
    }
    store.write_run_summary(summary)
    return outcomes, summary


def build_parser() -> argparse.ArgumentParser:
    base_url, model, api_key = _default_llm_env()
    parser = argparse.ArgumentParser(prog="code2req", description="Code2Req v2 — 极简实证代码逆向需求引擎")
    parser.add_argument("-v", "--verbose", action="store_true", default=False, help="输出调试日志")
    sub = parser.add_subparsers(dest="command", required=True, help="子命令: scan | run | export | doctor")

    p_scan = sub.add_parser("scan", help="0-LLM 扫描入口、后端路由对齐与前缀建议")
    p_scan.add_argument("--project", default=".", help="目标工程根目录")
    p_scan.add_argument("--client-dir", default=None, help="前端目录（默认自动探测）")
    p_scan.add_argument("--framework", choices=("auto", "generic", "vue"), default="auto")
    p_scan.add_argument("--include-standalone", action="store_true", default=False)

    p_run = sub.add_parser("run", help="执行端到端需求与测试用例生成（支持单页过滤、并发与续跑）")
    p_run.add_argument("--project", default=".", help="目标工程根目录")
    p_run.add_argument("--client-dir", default=None)
    p_run.add_argument("--framework", choices=("auto", "generic", "vue"), default="auto")
    p_run.add_argument("--output", default=None, help="输出目录（默认 <project>/output_cases）")
    p_run.add_argument("--mode", choices=("full", "srs"), default="full")
    p_run.add_argument("--include", default="", help="逗号分隔入口过滤关键字")
    p_run.add_argument("--exclude", default="", help="逗号分隔排除关键字")
    p_run.add_argument("--include-standalone", action="store_true", default=False)
    p_run.add_argument("--workers", type=int, default=3)
    p_run.add_argument("--resume", action="store_true", default=False)
    p_run.add_argument("--max-explore", type=int, default=3)
    p_run.add_argument("--max-critic-retries", type=int, default=1)
    p_run.add_argument("--semantic-mode", choices=("strict", "warn", "off"), default="strict")
    p_run.add_argument("--no-cascade", action="store_true", default=False)
    p_run.add_argument("--no-user-rules", action="store_true", default=False)
    p_run.add_argument("--base-url", default=base_url)
    p_run.add_argument("--model", default=model)
    p_run.add_argument("--api-key", default=api_key)
    p_run.add_argument("--timeout", type=int, default=360)
    p_run.add_argument("--max-retries", type=int, default=3)

    p_exp = sub.add_parser("export", help="0-LLM 从 all_test_cases.json 重渲染全部 Markdown/CSV 交付件")
    p_exp.add_argument("--project", default=".")
    p_exp.add_argument("--output", default=None, help="产物目录（默认 <project>/output_cases）")

    p_doc = sub.add_parser("doctor", help="0-LLM 统一离线诊断（--pre 静态体检 | --post 产后审计 | --learn 错因分桶 | --golden 黄金基准）")
    p_doc.add_argument("--project", default=".")
    p_doc.add_argument("--client-dir", default=None)
    p_doc.add_argument("--framework", choices=("auto", "generic", "vue"), default="auto")
    p_doc.add_argument("--pre", action="store_true", default=False, help="执行产前静态守恒体检")
    p_doc.add_argument("--post", default=None, help="执行产后健康与日志审计（传入产物目录）")
    p_doc.add_argument("--learn", default=None, help="执行跨页 A/B/C 错因聚簇（传入产物目录或 all_test_cases.json）")
    p_doc.add_argument("--golden", default=None, help="执行脱敏黄金基准目录回归门禁")
    p_doc.add_argument("--log", default=None, help="自定义 run.log 路径")
    p_doc.add_argument("--baseline", default=None, help="历史基线 analyze_report.json 或 run_summary.json")
    p_doc.add_argument("--min-pages", type=int, default=3)
    p_doc.add_argument("--output", default=None, help="Markdown 报告输出路径")
    p_doc.add_argument("--json-out", default=None, help="JSON 报告输出路径")
    p_doc.add_argument("--redact-paths", action="store_true", default=False)
    p_doc.add_argument("--fail-on-regression", action="store_true", default=False)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )

    if args.command == "scan":
        rep = run_pre_audit(
            args.project,
            client_dir=args.client_dir,
            framework=args.framework,
            include_standalone=args.include_standalone,
        )
        m = rep["metrics"]
        print(
            f"[Scan] framework={rep['framework']} | entries={m['total_entries']} | "
            f"routes={m['registered_routes']} | matched_entries={m['matched_be_entries']} | "
            f"cross_tier={m['cross_tier_targets']}"
        )
        if rep["suggested_config_yaml"]:
            print("[Scan] 检测到未匹配前缀，建议写入 code2req.yml:\n" + rep["suggested_config_yaml"])
        return 0

    if args.command == "export":
        out_dir = Path(args.output) if args.output else (Path(args.project) / "output_cases")
        assets = AssetStore(out_dir).export_from_disk(project_name=Path(args.project).resolve().name)
        print(f"[Export] 已重导出 {len(assets)} 个功能资产 -> {out_dir}")
        return 0

    if args.command == "run":
        if not (args.model or "").strip():
            print("[Run] 错误: 缺少模型名，请设置 CODE2REQ_LLM_MODEL 或传入 --model。", file=sys.stderr)
            return 2
        provider = OpenAICompatibleProvider(
            base_url=args.base_url,
            api_key=args.api_key,
            model_name=args.model,
            timeout=args.timeout,
            max_retries=args.max_retries,
        )
        outcomes, summary = execute_run(
            args.project,
            provider,
            output_dir=args.output,
            client_dir=args.client_dir,
            framework=args.framework,
            include=[x for x in args.include.split(",") if x.strip()],
            exclude=[x for x in args.exclude.split(",") if x.strip()],
            include_standalone=args.include_standalone,
            mode=args.mode,
            workers=args.workers,
            resume=args.resume,
            max_explore=args.max_explore,
            max_critic_retries=args.max_critic_retries,
            semantic_mode=args.semantic_mode,
            cascade_semantic=not args.no_cascade,
            include_user_rules=False if args.no_user_rules else None,
        )
        ent = summary["entries"]
        print(
            f"[Run] 完成: passed={ent['passed']} | failed={ent['failed']} | "
            f"skipped_resume={ent['skipped_resume']} | elapsed={summary['elapsed_seconds']}s"
        )
        return 0 if ent["failed"] == 0 else 1

    if args.command == "doctor":
        if args.golden:
            ok, details = run_golden_suite(args.golden)
            for name, info in details.items():
                print(f"[Doctor/Golden] {name}: {'PASS' if info['passed'] else 'FAIL'} ({info['summary']})")
            return 0 if ok else 1

        if args.post:
            try:
                report = run_post_analyze(
                    args.post,
                    log_path=args.log,
                    baseline_path=args.baseline,
                    redact_paths=args.redact_paths,
                )
            except (FileNotFoundError, ValueError) as exc:
                print(f"[Doctor/Post] 参数错误: {exc}", file=sys.stderr)
                return 2
            md_out = Path(args.output) if args.output else (Path(args.post) / "analyze_report.md")
            write_post_reports(report, md_path=md_out, json_path=args.json_out)
            print(f"[Doctor/Post] {format_console_health_line(report)}")
            if args.fail_on_regression:
                comp = report.get("comparison")
                if comp is not None and not comp.get("passed"):
                    return 1
                if comp is None and any(a.get("severity") == "HIGH" for a in (report.get("alerts") or [])):
                    return 1
            return 0

        if args.learn:
            target = Path(args.learn)
            out_md = Path(args.output) if args.output else ((target if target.is_dir() else target.parent) / "learn_report.md")
            lrep = run_learn(target, min_pages=args.min_pages, output_path=out_md)
            print(f"[Doctor/Learn] 扫描 {lrep.total_pages} 页（含 drafts {lrep.draft_pages}），聚出 {len(lrep.clusters)} 项 -> {out_md}")
            return 0

        rep = run_pre_audit(args.project, client_dir=args.client_dir, framework=args.framework)
        if args.json_out:
            atomic_write_json(args.json_out, rep)
        print(f"[Doctor/Pre] entries={rep['metrics']['total_entries']} | routes={rep['metrics']['registered_routes']} | clusters={len(rep['clusters'])}")
        if args.fail_on_regression and any(c.get("severity") == "HIGH" for c in rep["clusters"]):
            return 1
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
