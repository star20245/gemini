"""Minimal 5-command CLI: scan | build | all | export | audit."""
from __future__ import annotations

import argparse
import logging
import os
import sys
from typing import Optional, Sequence

from .audit import AuditRunner, compare_audit_reports, run_golden_suite
from .budget import BUDGET_PRESETS, ModelBudgetProfile
from .config import PipelineConfig, ProgressivePolicy, load_project_config
from .llm import UniversalOpenAICompatibleProvider
from .manifest import has_manifest_v3, resolve_v3_client_root, resolve_v3_project_root
from .pipeline import PipelineOrchestrator
from .scheduler import TaskEngine

DEFAULT_PROJECT = os.environ.get("CODEGRAPH_PROJECT", ".")


def _default_llm_config():
    return (
        os.environ.get("CODEGRAPH_LLM_BASE_URL") or os.environ.get("OPENAI_BASE_URL", "http://127.0.0.1:8000/v1"),
        os.environ.get("CODEGRAPH_LLM_MODEL") or os.environ.get("OPENAI_MODEL", ""),
        os.environ.get("CODEGRAPH_LLM_API_KEY") or os.environ.get("OPENAI_API_KEY", ""),
    )


def _configure_logging(verbose: bool = False, quiet: bool = False) -> None:
    pkg_logger = logging.getLogger("case_builder")
    pkg_logger.propagate = False
    level = logging.DEBUG if verbose else (logging.WARNING if quiet else logging.INFO)
    pkg_logger.setLevel(level)
    for h in list(pkg_logger.handlers):
        pkg_logger.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass
    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] [%(threadName)s] %(message)s", "%H:%M:%S"))
    pkg_logger.addHandler(handler)


def _make_common_parser(with_defaults: bool) -> argparse.ArgumentParser:
    d_proj = DEFAULT_PROJECT if with_defaults else argparse.SUPPRESS
    d_none = None if with_defaults else argparse.SUPPRESS
    d_false = False if with_defaults else argparse.SUPPRESS
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--project", default=d_proj, help="目标全栈工程根目录")
    p.add_argument("--client-dir", default=d_none, help="前端子目录 (默认自动定位 .casebuilder 清单所在目录)")
    p.add_argument("--profile", default=d_none, help="项目配置 .casebuilder.yml 路径")
    p.add_argument("--output", default=d_none, help="产物输出目录或体检报告路径")
    p.add_argument("--dict-file", default=d_none, help="外部字典快照 JSON 路径")
    p.add_argument("--context-file", default=d_none, help="外部先验上下文包 JSON 路径")
    p.add_argument("--budget-preset", choices=sorted(BUDGET_PRESETS.keys()), default=d_none, help="Token 预算档位 (compact-16k | standard-32k | extended-64k)")
    p.add_argument("-v", "--verbose", action="store_true", default=d_false, help="输出 DEBUG 日志")
    p.add_argument("-q", "--quiet", action="store_true", default=d_false, help="静默模式")
    return p


def _make_filter_parser(include_changed_since: bool = True) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--include", default=None, help="仅保留路径或标题命中关键字的入口 (逗号分隔)")
    p.add_argument("--exclude", default=None, help="排除命中关键字的入口 (逗号分隔)")
    p.add_argument("--only-menu", action="store_true", default=False, help="仅保留命中已加载菜单树的入口")
    if include_changed_since:
        p.add_argument("--changed-since", default=None, help="仅处理相对指定 Git ref 有变更影响的入口")
    return p


def _make_build_parser() -> argparse.ArgumentParser:
    d_url, d_model, d_key = _default_llm_config()
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--base-url", default=d_url, help="OpenAI 兼容网关 URL")
    p.add_argument("--model", default=d_model, help="大模型名称")
    p.add_argument("--api-key", default=d_key, help="大模型 API Key")
    p.add_argument("--mode", choices=["full", "srs"], default="full", help="full (SRS+用例) | srs (仅需求规格)")
    p.add_argument("--no-auto-index", action="store_true", default=False, help="禁用自动 codegraph init")
    p.add_argument("--explore-turns", type=int, default=None, help="v5 有缺口 Task 最大只读探索轮数 (默认按预算档位 2)")
    p.add_argument("--repair-turns", type=int, default=None, help="v5 门禁驳回最大自愈轮数 (默认按预算档位 1)")
    p.add_argument("--format-retries", type=int, default=None, help="v5 JSON/Schema 格式容错重试次数 (默认 1)")
    p.add_argument("--max-steps", type=int, default=5, help="兼容旧版参数 (v5 请改用 --explore-turns/--repair-turns)")
    p.add_argument("--max-critic-retries", type=int, default=1, help="兼容旧版参数 (v5 请改用 --repair-turns)")
    p.add_argument("--semantic-critic", choices=["strict", "warn", "off"], default="strict", help="Tier-2 语义盲审模式")
    p.add_argument("--resume", action="store_true", default=False, help="断点续跑")
    p.add_argument("--workers", type=int, default=3, help="全局单层调度并发线程数")
    p.add_argument("--max-unit-workers", type=int, default=None, help="兼容旧版参数")
    p.add_argument("--no-user-rules", action="store_true", default=False, help="隔离 ~/.casebuilder/rules/*.yml")
    p.add_argument("--include-flowchart", action="store_true", default=False, help="在 SRS 子用例中生成 Mermaid 流程图 (默认关闭)")
    return p


def build_parser() -> argparse.ArgumentParser:
    root_common = _make_common_parser(with_defaults=True)
    sub_common = _make_common_parser(with_defaults=False)
    flt_full = _make_filter_parser(include_changed_since=True)
    flt_audit = _make_filter_parser(include_changed_since=False)
    bld_opts = _make_build_parser()

    parser = argparse.ArgumentParser(description="Code2Req: CodeGraph 驱动的需求规格与测试用例构建系统", parents=[root_common])
    sub = parser.add_subparsers(dest="command", help="子命令: scan | build | all | export | audit")

    sub.add_parser("scan", parents=[sub_common, flt_full], help="纯本地扫描前端业务入口")

    p_build = sub.add_parser("build", parents=[sub_common, flt_full, bld_opts], help="构建单个业务入口")
    p_build.add_argument("--entry", required=True, help="入口标题、feature_id 或路由关键字")

    p_all = sub.add_parser("all", parents=[sub_common, flt_full, bld_opts], help="批量构建全部或前 N 个入口")
    p_all.add_argument("--limit", type=int, default=None, help="限制最大处理入口数")

    sub.add_parser("export", parents=[sub_common], help="纯离线重新导出 Markdown/JSON/CSV 交付包")

    p_audit = sub.add_parser("audit", parents=[sub_common, flt_audit], help="离线全仓体检、Token 预估与黄金基准门禁")
    p_audit.add_argument("--baseline", default=None, help="历史基线 audit_report.json")
    p_audit.add_argument("--golden-dir", default=None, help="脱敏黄金基准目录")
    p_audit.add_argument("--fail-on-regression", action="store_true", default=False, help="发生退化或 HIGH 告警时以退出码 1 失败")
    return parser


def _split_csv(val: Optional[str]):
    return [s.strip() for s in val.split(",") if s.strip()] if val else None


def _resolve_budget_override(args: argparse.Namespace) -> Optional[ModelBudgetProfile]:
    preset = getattr(args, "budget_preset", None)
    return ModelBudgetProfile.from_preset(preset) if preset else None


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return

    _configure_logging(verbose=bool(args.verbose), quiet=bool(args.quiet))
    budget_override = _resolve_budget_override(args)

    if args.command == "audit":
        if args.golden_dir:
            passed, details = run_golden_suite(args.golden_dir)
            print(f"\n[Audit Golden Suite] 目录: {args.golden_dir} | 结果: {'PASS' if passed else 'FAIL'}")
            for fname, info in details.items():
                print(f"  - {fname}: {'PASS' if info.get('passed') else 'FAIL'} | {info.get('summary', '')}")
            if not passed and args.fail_on_regression:
                sys.exit(1)
            return

        report = AuditRunner.run(
            project_root=args.project, client_dir=args.client_dir,
            include_patterns=_split_csv(args.include),
            exclude_patterns=_split_csv(args.exclude), only_menu=args.only_menu,
            dict_file=args.dict_file, context_file=args.context_file, profile_path=args.profile,
            budget_profile=budget_override,
        )
        diff = compare_audit_reports(AuditRunner.load_report(args.baseline), report) if args.baseline else None
        print(AuditRunner.format_console_summary(report, diff=diff))
        if args.output:
            out_p = args.output
            if os.path.isdir(out_p) or not out_p.lower().endswith(".json"):
                out_p = os.path.join(out_p, "audit_report.json")
            AuditRunner.save_report(report, out_p)
        if args.fail_on_regression:
            if (diff is not None and not diff.passed) or (diff is None and any(c.severity == "HIGH" for c in report.clusters)):
                sys.exit(1)
        return

    is_build = args.command in ("build", "all")
    provider = (
        UniversalOpenAICompatibleProvider(base_url=args.base_url, api_key=args.api_key, model_name=args.model)
        if is_build else None
    )
    prog_kwargs = {}
    raw_unit_workers = getattr(args, "max_unit_workers", None)
    if raw_unit_workers is not None:
        prog_kwargs["max_unit_workers"] = max(1, int(raw_unit_workers))
    progressive = ProgressivePolicy(**prog_kwargs)
    cfg = PipelineConfig(
        project_root=args.project, client_dir=args.client_dir,
        output_dir=args.output, profile_path=args.profile,
        auto_index=(is_build and not getattr(args, "no_auto_index", False)),
        mode=getattr(args, "mode", "full"),
        max_steps=getattr(args, "max_steps", 5),
        max_critic_retries=getattr(args, "max_critic_retries", 1),
        semantic_critic=getattr(args, "semantic_critic", "strict"),
        include_patterns=_split_csv(getattr(args, "include", None)),
        exclude_patterns=_split_csv(getattr(args, "exclude", None)),
        only_menu=getattr(args, "only_menu", False),
        changed_since=getattr(args, "changed_since", None),
        dict_file=args.dict_file, context_file=args.context_file,
        include_user_rules=False if getattr(args, "no_user_rules", False) else None,
        include_flowchart=bool(getattr(args, "include_flowchart", False)),
        progressive=progressive,
    )

    proj_v3 = resolve_v3_project_root(args.project)
    proj_cfg_v3, _ = load_project_config(proj_v3, explicit_path=args.profile)
    cli_v3 = resolve_v3_client_root(proj_v3, args.client_dir or proj_cfg_v3.project.client_dir, manifest_path=proj_cfg_v3.project.manifest_path)

    if has_manifest_v3(cli_v3, manifest_path=proj_cfg_v3.project.manifest_path):
        engine = TaskEngine(
            cfg,
            model_provider=provider,
            budget_profile=budget_override,
            explore_turns=getattr(args, "explore_turns", None),
            repair_turns=getattr(args, "repair_turns", None),
            format_retries=getattr(args, "format_retries", None),
        )
        if args.command == "scan":
            features = engine.scan_features()
            print(f"\n[Scan v5] {engine.project_root} (前端: {engine.client_root}) 共发现 {len(features)} 个功能:")
            print("-" * 100)
            for i, f in enumerate(features, 1):
                print(f"{i:<4} | {f.feature_id:<24} | {f.title:<24} | scopes={len(f.scopes):<3} | {f.entry_ref}")
            print("-" * 100)
        elif args.command == "build":
            engine.run_pipeline(target_entry_id=args.entry, resume=args.resume, workers=args.workers)
        elif args.command == "all":
            engine.run_pipeline(max_entries=args.limit, resume=args.resume, workers=args.workers)
        elif args.command == "export":
            engine.reexport_assets()
        if is_build and engine.last_failed_entries:
            sys.exit(1)
        return

    orch = PipelineOrchestrator(cfg, model_provider=provider)
    if args.command == "scan":
        entries = orch.scan_entries()
        print(f"\n[Scan] {orch.project_root} (前端: {orch.client_root}) 共发现 {len(entries)} 个入口:")
        print("-" * 100)
        for i, e in enumerate(entries, 1):
            print(f"{i:<4} | {e.entry_title:<28} | {e.route_path:<30} | {e.component_path}")
        print("-" * 100)
    elif args.command == "build":
        orch.run_pipeline(target_entry_id=args.entry, resume=args.resume, workers=args.workers)
    elif args.command == "all":
        orch.run_pipeline(max_entries=args.limit, resume=args.resume, workers=args.workers)
    elif args.command == "export":
        orch.reexport_assets()

    if is_build and orch.last_failed_entries:
        sys.exit(1)


if __name__ == "__main__":
    main()
