from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import List

from .bridge import export_entries_from_case_builder
from .gate import validate_ledger
from .indexer import scan_method_node
from .projector import render_srs_markdown, render_tests_markdown
from .retriever import (
    RetrievalBudget,
    build_extraction_prompts,
    build_retrieval_plan,
)
from .schema import EndpointIndex, FactIndex, PageRuleLedger


def _cmd_bridge(args: argparse.Namespace) -> None:
    """Bridge live case_builder ContextBuilder outputs into poc_ledger working dirs."""
    queries = [q.strip() for q in (args.entry or "").split(",") if q.strip()]
    export_entries_from_case_builder(
        project_root=Path(args.repo_root),
        out_dir=Path(args.out),
        client_root=Path(args.client_root) if args.client_root else None,
        entry_queries=queries,
        include_unmatched=args.include_unmatched,
        list_only=args.list_entries,
    )


def _cmd_index(args: argparse.Namespace) -> None:
    """E1: Build 01_fact_index_and_behaviors.json from raw endpoint/action spec JSON."""
    raw = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    repo_root = Path(args.repo_root).resolve()
    endpoints: List[EndpointIndex] = []

    for ep in raw.get("endpoints", []):
        nodes = []
        for n in ep.get("call_chain", []):
            fp = n["file_path"]
            full = (repo_root / fp).resolve()
            if full.is_file():
                all_lines = full.read_text(encoding="utf-8", errors="replace").splitlines()
                s = max(1, int(n.get("start_line", 1)))
                e = min(len(all_lines), int(n.get("end_line", len(all_lines))))
                snippet = all_lines[s - 1 : e]
            else:
                s = int(n.get("start_line", 1))
                snippet = n.get("code_lines", [])
            nodes.append(
                scan_method_node(
                    symbol=n["symbol"],
                    file_path=fp,
                    start_line=s,
                    code_lines=snippet,
                    depth=int(n.get("depth", 0)),
                    node_kind=n.get("node_kind", "method"),
                )
            )
        endpoints.append(
            EndpointIndex(
                method=ep["method"],
                path=ep["path"],
                is_write_op=bool(ep.get("is_write_op", False)),
                frontend_call_sites=ep.get("frontend_call_sites", []),
                call_chain=nodes,
            )
        )

    fact_index = FactIndex(
        entry_id=raw["entry_id"],
        page_title=raw["page_title"],
        frontend_actions=raw.get("frontend_actions", []),
        endpoints=endpoints,
    )
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "01_fact_index_and_behaviors.json"
    out_file.write_text(fact_index.model_dump_json(indent=2), encoding="utf-8")
    print(f"[E1] Wrote {out_file} ({len(endpoints)} endpoints)")


def _cmd_retrieve(args: argparse.Namespace) -> None:
    """E2: Build deterministic retrieval plan & prompt package (dry-run ready)."""
    work_dir = Path(args.dir)
    fact_index = FactIndex.model_validate_json(
        (work_dir / "01_fact_index_and_behaviors.json").read_text(encoding="utf-8")
    )
    budget = RetrievalBudget(
        max_hops_per_action=args.max_hops,
        max_total_chars=args.char_budget,
        max_strategy_deep_reads=args.max_strategy_reads,
    )
    packets, trace = build_retrieval_plan(
        fact_index, Path(args.repo_root).resolve(), budget=budget
    )
    sys_p, usr_p = build_extraction_prompts(fact_index, packets)
    plan_payload = {
        "trace": trace.model_dump(),
        "packets": [p.model_dump() for p in packets],
        "system_prompt": sys_p,
        "user_prompt_chars": len(usr_p),
    }
    plan_file = work_dir / "02_retrieval_plan.json"
    plan_file.write_text(
        json.dumps(plan_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        f"[E2] Wrote {plan_file} | packets={trace.packets_loaded} "
        f"chars={trace.total_chars_loaded} skipped_dto={trace.skipped_dto_nodes} "
        f"folded_wrappers={trace.folded_thin_wrappers}"
    )


def _cmd_gate(args: argparse.Namespace) -> None:
    """E3: Run deterministic G1-G5 gate against 02_ledger_raw.json."""
    work_dir = Path(args.dir)
    fact_index = FactIndex.model_validate_json(
        (work_dir / "01_fact_index_and_behaviors.json").read_text(encoding="utf-8")
    )
    ledger_path = work_dir / args.ledger_file
    ledger = PageRuleLedger.model_validate_json(ledger_path.read_text(encoding="utf-8"))
    report = validate_ledger(ledger, fact_index, Path(args.repo_root).resolve())
    out_file = work_dir / "03_gate_report_r1.json"
    out_file.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    if report.passed:
        (work_dir / "04_ledger_final.json").write_text(
            ledger.model_dump_json(indent=2), encoding="utf-8"
        )
    print(
        f"[E3] Gate passed={report.passed} | findings={len(report.findings)} "
        f"| patch_targets={len(report.patch_targets)} | metrics={report.metrics}"
    )


def _cmd_project(args: argparse.Namespace) -> None:
    """E4: Project 04_ledger_final.json into 05_srs_view.md and 06_tests_view.md."""
    work_dir = Path(args.dir)
    ledger_path = work_dir / args.ledger_file
    ledger = PageRuleLedger.model_validate_json(ledger_path.read_text(encoding="utf-8"))
    srs_md = render_srs_markdown(ledger)
    tests_md = render_tests_markdown(ledger)
    (work_dir / "05_srs_view.md").write_text(srs_md, encoding="utf-8")
    (work_dir / "06_tests_view.md").write_text(tests_md, encoding="utf-8")
    print(f"[E4] Wrote 05_srs_view.md and 06_tests_view.md in {work_dir}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Rule Ledger + Progressive Retrieval PoC CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_br = sub.add_parser(
        "bridge",
        help="Bridge live case_builder ContextBuilder slices into poc_ledger specs & FactIndex",
    )
    p_br.add_argument("--repo-root", required=True, help="Target project root")
    p_br.add_argument("--client-root", default=None, help="Optional frontend root")
    p_br.add_argument(
        "--entry",
        default="",
        help="Comma-separated page title/route filters (e.g. '知识文件库,标准问答列表,巡检配置')",
    )
    p_br.add_argument("--out", default="poc_out", help="Output base directory")
    p_br.add_argument("--include-unmatched", action="store_true", help="Include unmatched external slices")
    p_br.add_argument("--list-entries", action="store_true", help="List discovered entries and exit")
    p_br.set_defaults(func=_cmd_bridge)

    p_idx = sub.add_parser("index", help="E1: Build fact index with indirect probes")
    p_idx.add_argument("--spec", required=True, help="Input raw page/endpoint spec JSON")
    p_idx.add_argument("--repo-root", default=".", help="Target codebase root")
    p_idx.add_argument("--out", required=True, help="Output directory")
    p_idx.set_defaults(func=_cmd_index)

    p_ret = sub.add_parser("retrieve", help="E2: Build budgeted retrieval plan & prompts")
    p_ret.add_argument("--dir", required=True, help="Working directory with 01_fact_index_and_behaviors.json")
    p_ret.add_argument("--repo-root", default=".", help="Target codebase root")
    p_ret.add_argument("--max-hops", type=int, default=3)
    p_ret.add_argument("--char-budget", type=int, default=24_000)
    p_ret.add_argument("--max-strategy-reads", type=int, default=3)
    p_ret.set_defaults(func=_cmd_retrieve)

    p_gate = sub.add_parser("gate", help="E3: Run deterministic G1-G5 gate")
    p_gate.add_argument("--dir", required=True)
    p_gate.add_argument("--repo-root", default=".")
    p_gate.add_argument("--ledger-file", default="02_ledger_raw.json")
    p_gate.set_defaults(func=_cmd_gate)

    p_proj = sub.add_parser("project", help="E4: Render SRS and Test Markdown views")
    p_proj.add_argument("--dir", required=True)
    p_proj.add_argument("--ledger-file", default="04_ledger_final.json")
    p_proj.set_defaults(func=_cmd_project)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
