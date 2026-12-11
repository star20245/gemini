from __future__ import annotations

import argparse
import json
import os
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional

from .bridge import export_fact_index_from_case_builder
from .decomposer import (
    build_decompose_prompts,
    build_fallback_behavior_plan,
    decompose_behaviors,
)
from .gate import validate_ledger
from .navigator import CodeNavigator
from .projector import render_srs_markdown, render_tests_markdown
from .retriever import (
    ActionPullBudget,
    ChatCallable,
    DemandDrivenActionRetriever,
    assemble_ledger,
)
from .schema import ActionEvidenceResult, BehaviorPlan, FactIndex, PageRuleLedger


def make_openai_chat_fn(
    *,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    timeout: int = 120,
) -> ChatCallable:
    """Zero-dependency OpenAI-compatible chat completion caller for PoC runs."""
    url_root = (
        base_url
        or os.getenv("CODEGRAPH_LLM_BASE_URL")
        or os.getenv("OPENAI_BASE_URL")
        or ""
    ).rstrip("/")
    key = api_key or os.getenv("CODEGRAPH_LLM_API_KEY") or os.getenv("OPENAI_API_KEY") or ""
    mdl = model or os.getenv("CODEGRAPH_LLM_MODEL") or os.getenv("OPENAI_MODEL") or ""
    if not url_root or not mdl:
        raise ValueError(
            "未配置 LLM 参数：请传入 --base-url / --model（或设置 CODEGRAPH_LLM_BASE_URL / CODEGRAPH_LLM_MODEL / OPENAI_* 环境变量）。"
        )
    endpoint = url_root if url_root.endswith("/chat/completions") else f"{url_root}/chat/completions"

    def _call(messages: List[Dict[str, str]]) -> str:
        payload = json.dumps(
            {
                "model": mdl,
                "messages": messages,
                "temperature": 0.0,
            }
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        req = urllib.request.Request(endpoint, data=payload, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return str(data["choices"][0]["message"]["content"] or "")

    return _call


def _cmd_s0_index(args: argparse.Namespace) -> None:
    """S0: Export lightweight 01_fact_index.json (entry coordinates only, zero call_tree)."""
    queries = [q.strip() for q in (args.entry or "").split(",") if q.strip()]
    export_fact_index_from_case_builder(
        project_root=Path(args.repo_root),
        out_dir=Path(args.out),
        client_root=Path(args.client_root) if args.client_root else None,
        entry_queries=queries,
        include_unmatched=args.include_unmatched,
        list_only=args.list_entries,
    )


def _cmd_s1_decompose(args: argparse.Namespace) -> None:
    """S1: Decompose frontend + endpoint table into 02_behavior_plan.json."""
    work_dir = Path(args.dir)
    fact_index = FactIndex.model_validate_json(
        (work_dir / "01_fact_index.json").read_text(encoding="utf-8")
    )
    nav = CodeNavigator(
        Path(args.repo_root),
        client_root=Path(args.client_root) if args.client_root else None,
    )

    if args.dry_run:
        sys_p, usr_p = build_decompose_prompts(
            fact_index, nav, frontend_char_budget=args.frontend_budget
        )
        out = work_dir / "02_s1_prompt_preview.json"
        out.write_text(
            json.dumps(
                {
                    "system_prompt_chars": len(sys_p),
                    "user_prompt_chars": len(usr_p),
                    "endpoints": len(fact_index.endpoints),
                    "frontend_files": len(fact_index.frontend_files),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"[S1 dry-run] user_prompt_chars={len(usr_p)} -> {out}")
        return

    if args.fallback_by_endpoint:
        plan = build_fallback_behavior_plan(fact_index)
    else:
        chat_fn = make_openai_chat_fn(
            base_url=args.base_url, api_key=args.api_key, model=args.model
        )
        plan = decompose_behaviors(
            fact_index, nav, chat_fn, frontend_char_budget=args.frontend_budget
        )

    out_file = work_dir / "02_behavior_plan.json"
    out_file.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
    print(
        f"[S1] Wrote {out_file} | behaviors={len(plan.behaviors)} "
        f"shared_contexts={len(plan.shared_contexts)}"
    )


def _cmd_s2_pull(args: argparse.Namespace) -> None:
    """S2: Run demand-driven progressive retrieval per BehaviorUnit."""
    work_dir = Path(args.dir)
    fact_index = FactIndex.model_validate_json(
        (work_dir / "01_fact_index.json").read_text(encoding="utf-8")
    )
    plan = BehaviorPlan.model_validate_json(
        (work_dir / "02_behavior_plan.json").read_text(encoding="utf-8")
    )
    nav = CodeNavigator(
        Path(args.repo_root),
        client_root=Path(args.client_root) if args.client_root else None,
    )
    budget = ActionPullBudget(
        write_max_steps=args.write_max_steps,
        read_max_steps=args.read_max_steps,
        max_chars_per_action=args.action_char_budget,
    )
    retriever = DemandDrivenActionRetriever(nav, budget=budget)
    chat_fn = make_openai_chat_fn(
        base_url=args.base_url, api_key=args.api_key, model=args.model
    )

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

    traces_dir = work_dir / "03_action_traces"
    traces_dir.mkdir(parents=True, exist_ok=True)
    results: List[ActionEvidenceResult] = []

    for b in target_behaviors:
        res = retriever.pull_action(b, ep_map, plan.shared_contexts, chat_fn)
        results.append(res)
        (traces_dir / f"{b.action_id}.json").write_text(
            res.model_dump_json(indent=2), encoding="utf-8"
        )
        print(
            f"[S2] {b.action_id} ({b.name}) | rules={len(res.rules)} "
            f"steps={res.trace.steps_taken} chars={res.trace.chars_read} "
            f"stop={res.trace.stop_reason}"
        )

    # Assemble using all existing traces in 03_action_traces so partial/single-action runs work cleanly
    all_results: List[ActionEvidenceResult] = []
    for trace_file in sorted(traces_dir.glob("*.json")):
        all_results.append(
            ActionEvidenceResult.model_validate_json(trace_file.read_text(encoding="utf-8"))
        )
    ledger = assemble_ledger(plan, all_results)
    out_ledger = work_dir / "04_ledger_raw.json"
    out_ledger.write_text(ledger.model_dump_json(indent=2), encoding="utf-8")
    print(
        f"[S2->S3] Assembled {out_ledger} | rules={len(ledger.rules)} "
        f"observed_files={len(ledger.observed_ranges)}"
    )


def _cmd_s3_gate(args: argparse.Namespace) -> None:
    """S3: Run deterministic G1-G5 gate and optional single-action S3->S2 reflow."""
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
    client_root = Path(args.client_root) if args.client_root else None

    r1 = validate_ledger(ledger, fact_index, repo_root, client_root=client_root)
    (work_dir / "05_gate_report_r1.json").write_text(
        r1.model_dump_json(indent=2), encoding="utf-8"
    )
    print(
        f"[S3 R1] passed={r1.passed} | findings={len(r1.findings)} "
        f"| reflow_actions={r1.reflow_action_ids} | metrics={r1.metrics}"
    )

    final_ledger = ledger
    if not r1.passed and args.reflow and r1.reflow_action_ids:
        nav = CodeNavigator(repo_root, client_root=client_root)
        retriever = DemandDrivenActionRetriever(nav)
        chat_fn = make_openai_chat_fn(
            base_url=args.base_url, api_key=args.api_key, model=args.model
        )
        ep_map = {f"{ep.method} {ep.path}": ep for ep in fact_index.endpoints}
        traces_dir = work_dir / "03_action_traces"
        existing: Dict[str, ActionEvidenceResult] = {
            f.stem: ActionEvidenceResult.model_validate_json(f.read_text(encoding="utf-8"))
            for f in sorted(traces_dir.glob("*.json"))
        }

        for aid in r1.reflow_action_ids:
            behavior = next((b for b in plan.behaviors if b.action_id == aid), None)
            if behavior is None:
                continue
            prev_rules = [r for r in ledger.rules if aid in r.action_ids]
            related_rule_ids = {r.rule_id for r in prev_rules}
            action_findings = [
                f
                for f in r1.findings
                if f.severity == "ERROR"
                and (f.target_id == aid or f.target_id in related_rule_ids)
            ]
            reflow_res = retriever.pull_action(
                behavior,
                ep_map,
                plan.shared_contexts,
                chat_fn,
                reflow_findings=action_findings,
                previous_rules=prev_rules,
            )
            existing[aid] = reflow_res
            (traces_dir / f"{aid}.json").write_text(
                reflow_res.model_dump_json(indent=2), encoding="utf-8"
            )
            print(
                f"[S3->S2 Reflow] {aid} | rules={len(reflow_res.rules)} "
                f"steps={reflow_res.trace.steps_taken}"
            )

        final_ledger = assemble_ledger(plan, list(existing.values()))
        r2 = validate_ledger(
            final_ledger, fact_index, repo_root, client_root=client_root
        )
        (work_dir / "05_gate_report_r2.json").write_text(
            r2.model_dump_json(indent=2), encoding="utf-8"
        )
        print(
            f"[S3 R2] passed={r2.passed} | findings={len(r2.findings)} "
            f"| reflow_actions={r2.reflow_action_ids} | metrics={r2.metrics}"
        )

    (work_dir / "06_ledger_final.json").write_text(
        final_ledger.model_dump_json(indent=2), encoding="utf-8"
    )
    print(f"[S3] Wrote {work_dir / '06_ledger_final.json'}")


def _cmd_s4_project(args: argparse.Namespace) -> None:
    """S4: Project 06_ledger_final.json into 07_srs_view.md and 08_tests_view.md."""
    work_dir = Path(args.dir)
    ledger = PageRuleLedger.model_validate_json(
        (work_dir / args.ledger_file).read_text(encoding="utf-8")
    )
    (work_dir / "07_srs_view.md").write_text(
        render_srs_markdown(ledger), encoding="utf-8"
    )
    (work_dir / "08_tests_view.md").write_text(
        render_tests_markdown(ledger), encoding="utf-8"
    )
    print(f"[S4] Wrote 07_srs_view.md and 08_tests_view.md in {work_dir}")


def _add_llm_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--base-url", default=None, help="OpenAI-compatible base URL")
    p.add_argument("--api-key", default=None, help="API key")
    p.add_argument("--model", default=None, help="Model name")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="5-Stage Rule Ledger + Demand-Driven Progressive Retrieval PoC CLI"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_s0 = sub.add_parser("s0-index", help="S0: Export lightweight 01_fact_index.json (no call_tree)")
    p_s0.add_argument("--repo-root", required=True)
    p_s0.add_argument("--client-root", default=None)
    p_s0.add_argument("--entry", default="", help="Comma-separated page filters")
    p_s0.add_argument("--out", default="poc_out")
    p_s0.add_argument("--include-unmatched", action="store_true")
    p_s0.add_argument("--list-entries", action="store_true")
    p_s0.set_defaults(func=_cmd_s0_index)

    p_s1 = sub.add_parser("s1-decompose", help="S1: Decompose into 02_behavior_plan.json")
    p_s1.add_argument("--dir", required=True)
    p_s1.add_argument("--repo-root", required=True)
    p_s1.add_argument("--client-root", default=None)
    p_s1.add_argument("--frontend-budget", type=int, default=28_000)
    p_s1.add_argument("--fallback-by-endpoint", action="store_true", help="0-LLM 1-endpoint-per-action plan")
    p_s1.add_argument("--dry-run", action="store_true", help="Only measure S1 prompt size")
    _add_llm_args(p_s1)
    p_s1.set_defaults(func=_cmd_s1_decompose)

    p_s2 = sub.add_parser("s2-pull", help="S2: Demand-driven progressive pull per BehaviorUnit")
    p_s2.add_argument("--dir", required=True)
    p_s2.add_argument("--repo-root", required=True)
    p_s2.add_argument("--client-root", default=None)
    p_s2.add_argument("--action", default=None, help="Comma-separated action_id filter (e.g. ACT_01)")
    p_s2.add_argument("--filter", default=None, help="Substring filter on action name/endpoint (e.g. regenerateSlice)")
    p_s2.add_argument("--write-max-steps", type=int, default=6)
    p_s2.add_argument("--read-max-steps", type=int, default=3)
    p_s2.add_argument("--action-char-budget", type=int, default=12_000)
    _add_llm_args(p_s2)
    p_s2.set_defaults(func=_cmd_s2_pull)

    p_s3 = sub.add_parser("s3-gate", help="S3: G1-G5 gate + optional single-action S3->S2 reflow")
    p_s3.add_argument("--dir", required=True)
    p_s3.add_argument("--repo-root", required=True)
    p_s3.add_argument("--client-root", default=None)
    p_s3.add_argument("--reflow", action="store_true", help="Execute max 1 S3->S2 reflow on failing action_ids")
    _add_llm_args(p_s3)
    p_s3.set_defaults(func=_cmd_s3_gate)

    p_s4 = sub.add_parser("s4-project", help="S4: Project 06_ledger_final.json into SRS & Test Markdown")
    p_s4.add_argument("--dir", required=True)
    p_s4.add_argument("--ledger-file", default="06_ledger_final.json")
    p_s4.set_defaults(func=_cmd_s4_project)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
