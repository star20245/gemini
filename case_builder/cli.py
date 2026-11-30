import argparse
import logging
import os
import sys
from typing import Optional, Sequence

from .orchestrator import PipelineOrchestrator
from .model.provider import UniversalOpenAICompatibleProvider
from .audit import AuditRunner, compare_audit_reports, run_golden_suite
from .profile import ProjectProfiler
from .agent.healer import OfflineHealer
from .agent.patch_verifier import PatchVerifier, render_audit_repair_brief

DEFAULT_PROJECT = os.environ.get("CODEGRAPH_PROJECT", ".")


def _default_llm_config():
    base_url = (
        os.environ.get("CODEGRAPH_LLM_BASE_URL")
        or os.environ.get("OPENAI_BASE_URL", "http://127.0.0.1:8000/v1")
    )
    model = (
        os.environ.get("CODEGRAPH_LLM_MODEL")
        or os.environ.get("OPENAI_MODEL", "Qoder-dsf4.1")
    )
    api_key = (
        os.environ.get("CODEGRAPH_LLM_API_KEY")
        or os.environ.get("OPENAI_API_KEY", "")
    )
    return base_url, model, api_key


def _configure_logging(verbose: bool = False, quiet: bool = False) -> logging.Logger:
    """仅配置 case_builder 命名空间日志至 stderr，避免污染根 logger 或重复注册 handler"""
    pkg_logger = logging.getLogger("case_builder")
    pkg_logger.propagate = False
    level = logging.DEBUG if verbose else (logging.WARNING if quiet else logging.INFO)
    pkg_logger.setLevel(level)

    for old_h in list(pkg_logger.handlers):
        pkg_logger.removeHandler(old_h)
        try:
            old_h.close()
        except Exception:
            pass

    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] [%(threadName)s] %(message)s",
        datefmt="%H:%M:%S",
    ))
    pkg_logger.addHandler(handler)
    return pkg_logger


def _make_project_parser(
    with_defaults: bool,
    include_frontend_opts: bool = True,
    include_output: bool = True,
) -> argparse.ArgumentParser:
    d_proj = DEFAULT_PROJECT if with_defaults else argparse.SUPPRESS
    d_none = None if with_defaults else argparse.SUPPRESS
    d_false = False if with_defaults else argparse.SUPPRESS

    p = argparse.ArgumentParser(add_help=False)
    g = p.add_argument_group("工程与路径选项")
    g.add_argument("--project", default=d_proj, help="待分析的目标工程根目录 (默认当前目录，可用 CODEGRAPH_PROJECT 覆盖)")
    if include_frontend_opts:
        g.add_argument("--client-dir", default=d_none, help="前端客户端子目录相对路径 (默认自动探测)")
        g.add_argument("--framework", default=d_none, help="客户端技术栈 (vue / generic 等，默认 vue)")
        g.add_argument("--profile", default=d_none, help="项目方言配置文件 .casebuilder.yml 路径 (默认自动探测项目根目录)")
    if include_output:
        g.add_argument("--output", default=d_none, help="产物输出目录或文件路径 (默认在项目根目录 output_cases)")
    g.add_argument("-v", "--verbose", action="store_true", default=d_false, help="输出 DEBUG 级详细运行日志")
    g.add_argument("-q", "--quiet", action="store_true", default=d_false, help="静默模式：仅输出告警与最终结果汇总")
    return p


def _make_knowledge_parser(with_defaults: bool) -> argparse.ArgumentParser:
    d_none = None if with_defaults else argparse.SUPPRESS

    p = argparse.ArgumentParser(add_help=False)
    g = p.add_argument_group("先验数据选项")
    g.add_argument("--dict-file", default=d_none, help="外部系统字典快照 JSON 文件路径 (可选)")
    g.add_argument("--context-file", default=d_none, help="外部先验上下文包 JSON 文件路径，含字典/菜单/角色/流程/运行开关 (可选)")
    return p


def _make_filter_parser(
    include_only_menu: bool = True,
    include_changed_since: bool = False,
) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(add_help=False)
    g = p.add_argument_group("入口筛选选项")
    g.add_argument("--include-standalone", action="store_true", default=False, help="扫描并包含未被路由引用的独立顶层视图")
    g.add_argument("--include", default=None, help="仅保留路径或标题命中指定关键字的入口 (多个用逗号分隔，如 /EntKnowledgeBase/,/chat/)")
    g.add_argument("--exclude", default=None, help="排除路径或标题命中指定关键字的入口 (多个用逗号分隔，如 /Common/,/demo)")
    if include_only_menu:
        g.add_argument("--only-menu", action="store_true", default=False, help="仅保留能匹配到已解析系统菜单树的入口")
    if include_changed_since:
        g.add_argument("--changed-since", default=None, help="增量变更筛选：仅扫描/重跑相对指定 Git 引用 (如 HEAD~1 / origin/main) 有代码变更影响的入口")
    return p


def _make_llm_parser() -> argparse.ArgumentParser:
    d_url, d_model, d_key = _default_llm_config()
    d_tool_mode = os.environ.get("CODEGRAPH_LLM_TOOL_MODE", "auto").strip().lower() or "auto"
    if d_tool_mode not in ("auto", "native", "json"):
        d_tool_mode = "auto"

    p = argparse.ArgumentParser(add_help=False)
    g = p.add_argument_group("大模型网关选项")
    g.add_argument("--base-url", default=d_url, help="大模型网关基础 URL (默认读 CODEGRAPH_LLM_BASE_URL / OPENAI_BASE_URL)")
    g.add_argument("--model", default=d_model, help="大模型模型名称 (默认读 CODEGRAPH_LLM_MODEL / OPENAI_MODEL)")
    g.add_argument("--api-key", default=d_key, help="大模型 API Key (默认读 CODEGRAPH_LLM_API_KEY / OPENAI_API_KEY)")
    g.add_argument(
        "--tool-mode",
        choices=["auto", "native", "json"],
        default=d_tool_mode,
        help="智能体工具调用协议模式: auto (默认，原生 tools 优先遇 400 自动降级 json) | native | json",
    )
    return p


def _make_pipeline_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(add_help=False)
    g = p.add_argument_group("运行与记忆选项")
    g.add_argument("--mode", choices=["full", "srs"], default="full", help="生成模式: full (需求规格+测试用例，默认) | srs (仅沉淀需求规格资产)")
    g.add_argument("--no-auto-index", action="store_true", default=False, help="禁用未索引时自动执行 codegraph init")
    g.add_argument("--max-steps", type=int, default=5, help="内循环 I 最大总步数（默认 5，即最多 4 轮探索；设为 1 即单轮快速直出）")
    g.add_argument("--max-critic-retries", type=int, default=1, help="Critic 裁判独立修正配额（默认 1，与探索轮次解耦）")
    g.add_argument("--no-memory", action="store_true", default=False, help="禁用项目实证记忆（.codegraph/project_memory.json）")
    g.add_argument("--clear-memory", action="store_true", default=False, help="清空已有自动记忆后重新构建（保留 human_feedback.md）")
    g.add_argument("--memory-file", default=None, help="自定义项目记忆 JSON 文件路径 (默认 .codegraph/project_memory.json)")
    g.add_argument("--resume", action="store_true", default=False, help="断点续跑：跳过已成功生成的模块")
    g.add_argument("--workers", type=int, default=3, help="批量扫描并发线程数 (默认 3)")
    return p


def build_parser() -> argparse.ArgumentParser:
    # 根解析器仅承载跨子命令的公共工程与先验数据参数，兼容“参数写在子命令前/后”两种习惯
    root_project = _make_project_parser(with_defaults=True, include_frontend_opts=True, include_output=True)
    root_knowledge = _make_knowledge_parser(with_defaults=True)

    sub_project_full = _make_project_parser(with_defaults=False, include_frontend_opts=True, include_output=True)
    sub_project_no_out = _make_project_parser(with_defaults=False, include_frontend_opts=True, include_output=False)
    sub_project_min = _make_project_parser(with_defaults=False, include_frontend_opts=False, include_output=True)
    sub_knowledge = _make_knowledge_parser(with_defaults=False)

    filter_scan_build = _make_filter_parser(include_only_menu=True, include_changed_since=True)
    filter_audit = _make_filter_parser(include_only_menu=True, include_changed_since=False)
    filter_profile = _make_filter_parser(include_only_menu=False, include_changed_since=False)
    llm_opts = _make_llm_parser()
    pipeline_opts = _make_pipeline_parser()

    parser = argparse.ArgumentParser(
        description="CodeGraph 代码拓扑驱动的端到端业务规则与功能测试用例自动构建系统",
        parents=[root_project, root_knowledge],
    )

    subparsers = parser.add_subparsers(dest="command", help="子命令: scan / build / all / export / audit / profile / heal / verify-patch")

    subparsers.add_parser(
        "scan",
        parents=[sub_project_no_out, sub_knowledge, filter_scan_build],
        help="纯本地扫描前端业务菜单与功能入口列表",
    )

    build_parser_sub = subparsers.add_parser(
        "build",
        parents=[sub_project_full, sub_knowledge, filter_scan_build, llm_opts, pipeline_opts],
        help="构建指定功能入口的需求规格与测试用例",
    )
    build_parser_sub.add_argument("--entry", required=True, help="功能入口标题或路径匹配关键字")

    all_parser = subparsers.add_parser(
        "all",
        parents=[sub_project_full, sub_knowledge, filter_scan_build, llm_opts, pipeline_opts],
        help="批量构建全部或前 N 个功能",
    )
    all_parser.add_argument("--limit", type=int, default=None, help="限制处理的最大入口数量")

    subparsers.add_parser(
        "export",
        parents=[sub_project_full, sub_knowledge],
        help="纯离线重新导出：不调大模型，按最新菜单树/字典/模板刷新全部文档与统一导航",
    )

    audit_parser = subparsers.add_parser(
        "audit",
        parents=[sub_project_full, sub_knowledge, filter_audit],
        help="纯离线全仓体检：计算 6 类守恒不变量、根因聚类并支持基线回归门禁",
    )
    audit_parser.add_argument("--assets", default=None, help="可选：已生成的 all_test_cases.json 路径，用于叠加 INV-06 产后遥测分析")
    audit_parser.add_argument("--baseline", default=None, help="可选：历史基线 audit_report.json 路径，执行零退化对比")
    audit_parser.add_argument("--fail-on-regression", action="store_true", default=False, help="若相对基线发生指标退化（或无基线时存在 HIGH 级根因），以退出码 1 失败")
    audit_parser.add_argument("--golden-dir", default=None, help="可选：批量执行指定脱敏黄金基准集目录的离线回归体检")
    audit_parser.add_argument("--emit-brief", nargs="?", const="-", default=None, help="可选：输出面向外部编码智能体 (Claude Code/Codex/Cursor) 的修复任务单；不带路径则打印到终端，带路径则写入文件")
    audit_parser.add_argument("--brief-top", type=int, default=3, help="配合 --emit-brief 输出的 Top-K ENGINE_HEAL 集群数 (默认 3)")

    profile_parser = subparsers.add_parser(
        "profile",
        parents=[sub_project_full, filter_profile, llm_opts],
        help="Phase 0 项目方言探测：自动生成 .casebuilder.yml 并执行 audit 零退化自验",
    )
    profile_parser.add_argument("--write", action="store_true", default=False, help="自验通过后将 .casebuilder.yml 写入目标工程根目录（或 --output 指定路径）")
    profile_parser.add_argument("--offline", action="store_true", default=False, help="纯本地启发式探测模式（不调用大模型）")

    heal_parser = subparsers.add_parser(
        "heal",
        parents=[sub_project_min, llm_opts],
        help="Phase C 离线沙箱自愈：基于 audit_report.json 在隔离 git worktree 内多轮调试并过三层硬门禁导出 PR 审阅包",
    )
    heal_parser.add_argument("--audit", required=True, help="输入的 audit_report.json 路径")
    heal_parser.add_argument("--top", type=int, default=3, help="最多尝试修复的 Top-K 高影响 ENGINE_HEAL 根因集群 (默认 3)")
    heal_parser.add_argument("--cluster", default=None, help="可选：指定要修复的 cluster_id（逗号分隔）")
    heal_parser.add_argument("--max-heal-steps", type=int, default=10, help="单个根因集群的最大调试步数 (默认 10)")
    heal_parser.add_argument("--golden-dir", default=None, help="可选：自定义黄金基准集目录 (默认 case_builder/tests/golden_fixtures)")

    verify_parser = subparsers.add_parser(
        "verify-patch",
        parents=[sub_project_min],
        help="独立确定性验收裁判：在隔离 worktree 中对工作区改动或 .patch 执行裁判锁 + Red->Green 反演 + 全量单测 + 目标改善与黄金仓零退化校验",
    )
    verify_parser.add_argument("--audit", required=True, help="输入的基线 audit_report.json 路径")
    verify_parser.add_argument("--cluster", default=None, help="可选：指定验收的目标 cluster_id (默认取首个 ENGINE_HEAL 集群)")
    verify_parser.add_argument("--patch", default=None, help="可选：外部 unified diff .patch 文件路径 (留空则直接验收当前引擎仓库工作区改动)")
    verify_parser.add_argument("--base-ref", default="HEAD", help="Git 基线引用 (默认 HEAD)")
    verify_parser.add_argument("--golden-dir", default=None, help="可选：自定义黄金基准集目录 (默认 case_builder/tests/golden_fixtures)")
    verify_parser.add_argument("--export-bundle", action="store_true", default=False, help="验收通过后导出 fix.patch + audit_diff.json + REPORT.md 审阅包")
    verify_parser.add_argument("--summary", default="", help="可选：写入 PR 审阅包的根因修复总结")
    verify_parser.add_argument("--allow-no-improvement", action="store_true", default=False, help="允许纯重构/零退化补丁在无指标提升时通过 Gate 3")
    verify_parser.add_argument("--json", action="store_true", default=False, help="以结构化 JSON 输出验收报告")

    return parser


def _build_provider(args: argparse.Namespace) -> UniversalOpenAICompatibleProvider:
    d_url, d_model, d_key = _default_llm_config()
    return UniversalOpenAICompatibleProvider(
        base_url=getattr(args, "base_url", d_url),
        api_key=getattr(args, "api_key", d_key),
        model_name=getattr(args, "model", d_model),
        tool_mode=getattr(args, "tool_mode", os.environ.get("CODEGRAPH_LLM_TOOL_MODE", "auto")),
    )


def main(argv: Optional[Sequence[str]] = None):
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.command:
        parser.print_help()
        return

    _configure_logging(
        verbose=bool(getattr(args, "verbose", False)),
        quiet=bool(getattr(args, "quiet", False)),
    )

    def _split_csv_arg(val: Optional[str]):
        if not val:
            return None
        return [s.strip() for s in val.split(",") if s.strip()]

    if args.command == "audit":
        if getattr(args, "golden_dir", None):
            passed, details = run_golden_suite(args.golden_dir)
            print(f"\n[Audit Golden Suite] 目录: {args.golden_dir} | 结果: {'PASS' if passed else 'FAIL'}")
            for fname, info in details.items():
                print(f"  - {fname}: {'PASS' if info.get('passed') else 'FAIL'} | {info.get('summary', '')}")
            if not passed and args.fail_on_regression:
                sys.exit(1)
            return

        report = AuditRunner.run(
            project_root=args.project,
            client_dir=args.client_dir,
            framework=args.framework,
            include_standalone=args.include_standalone,
            include_patterns=_split_csv_arg(args.include),
            exclude_patterns=_split_csv_arg(args.exclude),
            only_menu=args.only_menu,
            dict_file=args.dict_file,
            context_file=args.context_file,
            assets_json_path=getattr(args, "assets", None),
            profile_path=getattr(args, "profile", None),
        )
        diff = None
        if getattr(args, "baseline", None):
            base_report = AuditRunner.load_report(args.baseline)
            diff = compare_audit_reports(base_report, report)

        print(AuditRunner.format_console_summary(report, diff=diff))
        audit_ref_path = "audit_report.json"
        if args.output:
            out_path = args.output
            if os.path.isdir(out_path) or not out_path.lower().endswith(".json"):
                out_path = os.path.join(out_path, "audit_report.json")
            AuditRunner.save_report(report, out_path)
            audit_ref_path = out_path
            print(f"[Audit] 结构化体检报告已保存至: {out_path}")

        emit_brief = getattr(args, "emit_brief", None)
        if emit_brief is not None:
            brief_text = render_audit_repair_brief(
                report=report,
                audit_json_path=audit_ref_path,
                top_k=getattr(args, "brief_top", 3),
            )
            if emit_brief == "-":
                print("\n" + brief_text)
            else:
                brief_dir = os.path.dirname(os.path.abspath(emit_brief))
                if brief_dir:
                    os.makedirs(brief_dir, exist_ok=True)
                with open(emit_brief, "w", encoding="utf-8") as bf:
                    bf.write(brief_text)
                print(f"[Audit] 编码智能体修复任务单已保存至: {emit_brief}")

        if args.fail_on_regression:
            if diff is not None and not diff.passed:
                sys.exit(1)
            if diff is None and any(cl.severity == "HIGH" for cl in report.clusters):
                sys.exit(1)
        return

    if args.command == "profile":
        write_target = None
        if getattr(args, "write", False):
            write_target = args.output or os.path.join(os.path.abspath(args.project), ".casebuilder.yml")
        use_provider = None if getattr(args, "offline", False) else _build_provider(args)
        res = ProjectProfiler.discover_and_verify(
            project_root=args.project,
            model_provider=use_provider,
            client_dir=args.client_dir,
            framework=args.framework,
            include_standalone=args.include_standalone,
            include_patterns=_split_csv_arg(args.include),
            exclude_patterns=_split_csv_arg(args.exclude),
            write_path=write_target,
        )
        print(f"\n[Profile] 自验结果: {'PASS' if res.accepted else 'REJECTED'} | {res.notes}")
        if res.written_path:
            print(f"[Profile] 已写入项目方言配置: {res.written_path}")
        print(AuditRunner.format_console_summary(res.after_report, diff=res.diff))
        return

    if args.command == "heal":
        audit_report = AuditRunner.load_report(args.audit)
        engine_repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        healer = OfflineHealer(
            engine_repo_root=engine_repo,
            model_provider=_build_provider(args),
            golden_dir=getattr(args, "golden_dir", None),
            max_steps_per_cluster=getattr(args, "max_heal_steps", 10),
            output_dir=args.output,
        )
        session = healer.heal_from_audit(
            audit_report=audit_report,
            top_k=getattr(args, "top", 3),
            cluster_ids=_split_csv_arg(getattr(args, "cluster", None)),
        )
        print(f"\n[Heal] 离线自愈完成: 尝试 {session.clusters_attempted} 个集群，通过三层硬门禁 {session.clusters_healed} 个。")
        for r in session.results:
            flag = "PASS" if r.success else "SKIP/FAIL"
            print(f"  - {r.cluster_id}: [{flag}] steps={r.steps_used} | {r.message}")
        if session.combined_patch_path:
            print(f"[Heal] 多集群无冲突合并补丁已导出至: {session.combined_patch_path}")
        return

    if args.command == "verify-patch":
        audit_report = AuditRunner.load_report(args.audit)
        engine_repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        vres = PatchVerifier.verify_external_changes(
            engine_repo_root=engine_repo,
            before_report=audit_report,
            cluster_id=getattr(args, "cluster", None),
            patch_file=getattr(args, "patch", None),
            base_ref=getattr(args, "base_ref", "HEAD"),
            golden_dir=getattr(args, "golden_dir", None),
            export_bundle=bool(getattr(args, "export_bundle", False)),
            output_dir=getattr(args, "output", None),
            root_cause_summary=getattr(args, "summary", "") or "",
            allow_no_improvement=bool(getattr(args, "allow_no_improvement", False)),
        )
        if getattr(args, "json", False):
            print(vres.model_dump_json(indent=2))
        else:
            print(
                f"\n[VerifyPatch] 结果: {'PASS' if vres.passed else 'FAIL'} | 来源={vres.source} "
                f"| 集群={vres.cluster_id or '-'} | 文件={len(vres.modified_files)} | 行数={vres.changed_lines}"
            )
            print(
                f"  - Gate 0 (合规/裁判锁): {'PASS' if vres.gate0_compliance_passed else 'FAIL'} | "
                f"Gate 1 (Red->Green): {'PASS' if vres.gate1_red_to_green else 'FAIL'} | "
                f"Gate 2 (全量单测): {'PASS' if vres.gate2_unittest_passed else 'FAIL'} | "
                f"Gate 3 (目标改善&黄金仓): {'PASS' if vres.gate3_golden_and_target_passed else 'FAIL'}"
            )
            if vres.repro_tests:
                print(f"  - 复现回归单测: {', '.join(vres.repro_tests)}")
            if vres.target_diff:
                print(f"  - 目标仓对比: {vres.target_diff.summary}")
            if vres.bundle_dir:
                print(f"  - PR 审阅包: {vres.bundle_dir}")
            for err in vres.errors:
                print(f"  - [ERROR] {err}")
        if not vres.passed:
            sys.exit(1)
        return

    is_build_cmd = args.command in ("build", "all")
    provider = _build_provider(args)

    # scan 与 export 为纯本地/离线子命令，绝不自动触发耗时 codegraph init，也不读写项目记忆
    should_auto_index = is_build_cmd and (not getattr(args, "no_auto_index", False))

    orchestrator = PipelineOrchestrator(
        project_root=args.project,
        model_provider=provider,
        client_dir=args.client_dir,
        framework=args.framework,
        output_dir=args.output,
        auto_index=should_auto_index,
        max_steps=getattr(args, "max_steps", 5),
        max_critic_retries=getattr(args, "max_critic_retries", 1),
        mode=getattr(args, "mode", "full"),
        include_standalone=getattr(args, "include_standalone", False),
        dict_file=args.dict_file,
        context_file=args.context_file,
        include_patterns=_split_csv_arg(getattr(args, "include", None)),
        exclude_patterns=_split_csv_arg(getattr(args, "exclude", None)),
        only_menu=getattr(args, "only_menu", False),
        changed_since=getattr(args, "changed_since", None),
        profile_path=getattr(args, "profile", None),
        use_memory=(is_build_cmd and not getattr(args, "no_memory", False)),
        clear_memory=(is_build_cmd and getattr(args, "clear_memory", False)),
        memory_path=getattr(args, "memory_file", None),
    )

    if args.command == "scan":
        entries = orchestrator.scan_entries()
        print(f"\n[Scan] 在工程 {orchestrator.project_root} (前端: {orchestrator.client_root}) 中扫描到 {len(entries)} 个业务入口:")
        print("-" * 100)
        print(f"{'序号':<4} | {'菜单/功能标题':<28} | {'路由路径':<30} | {'组件路径'}")
        print("-" * 100)
        for i, e in enumerate(entries, 1):
            print(f"{i:<4} | {e.entry_title:<28} | {e.route_path:<30} | {e.component_path}")
        print("-" * 100)

    elif args.command == "build":
        orchestrator.run_pipeline(
            target_entry_id=args.entry,
            resume=args.resume,
            workers=args.workers,
        )

    elif args.command == "all":
        orchestrator.run_pipeline(
            max_entries=args.limit,
            resume=args.resume,
            workers=args.workers,
        )

    elif args.command == "export":
        orchestrator.reexport_assets()


if __name__ == "__main__":
    main()
