from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from .gate import validate_ledger
from .schema import EndpointIndex, FactIndex, GateReport, MethodNodeSummary, PageRuleLedger

LLMCallable = Callable[[str, str], str]
LineReader = Callable[[str], Optional[List[str]]]


class RetrievalBudget(BaseModel):
    max_hops_per_action: int = 3
    max_total_chars: int = 24_000
    max_snippet_chars: int = 3_200
    max_strategy_deep_reads: int = 3
    max_patch_rounds: int = 1


class EvidencePacket(BaseModel):
    endpoint: str
    is_write_op: bool
    symbol: str
    file_path: str
    start_line: int
    end_line: int
    depth: int
    reason: str
    probe_kinds: List[str] = Field(default_factory=list)
    code: str


class RetrievalTrace(BaseModel):
    total_chars_loaded: int = 0
    packets_loaded: int = 0
    skipped_dto_nodes: int = 0
    folded_thin_wrappers: int = 0
    strategy_capped_nodes: int = 0
    budget_exhausted: bool = False
    patch_rounds_used: int = 0


def _read_lines_default(repo_root: Path, rel_path: str) -> Optional[List[str]]:
    full = (repo_root / rel_path).resolve()
    try:
        full.relative_to(repo_root.resolve())
    except ValueError:
        return None
    if not full.is_file():
        return None
    return full.read_text(encoding="utf-8", errors="replace").splitlines()


def _render_numbered_snippet(
    lines: List[str],
    start_line: int,
    end_line: int,
    char_budget: int,
) -> Tuple[str, int]:
    s = max(1, start_line)
    e = min(len(lines), max(s, end_line))
    rendered: List[str] = []
    used = 0
    kept_end = s
    for ln in range(s, e + 1):
        row = f"{ln:4d} | {lines[ln - 1]}"
        if rendered and used + len(row) + 1 > char_budget:
            rendered.append("// ... (片段达单条预算上限，已按行边界截断)")
            break
        rendered.append(row)
        used += len(row) + 1
        kept_end = ln
    return "\n".join(rendered), kept_end


def rank_endpoints_for_retrieval(fact_index: FactIndex) -> List[EndpointIndex]:
    """Stable priority ordering: write ops first, then probe density and branch density."""
    indexed = list(enumerate(fact_index.endpoints))

    def sort_key(item: Tuple[int, EndpointIndex]) -> Tuple[int, int, int, int]:
        idx, ep = item
        probe_hits = sum(len(n.probes) for n in ep.call_chain if n.is_executable)
        branch_hits = sum(n.branch_count for n in ep.call_chain if n.is_executable)
        return (
            0 if ep.is_write_op else 1,
            -probe_hits,
            -branch_hits,
            idx,
        )

    return [ep for _, ep in sorted(indexed, key=sort_key)]


def _is_strategy_impl_candidate(node: MethodNodeSummary) -> bool:
    name = node.symbol.lower()
    return (
        any(p.kind == "strategy_dispatch" for p in node.probes)
        or name.endswith(("strategy", "handler", "processor", "resolver"))
    )


def build_retrieval_plan(
    fact_index: FactIndex,
    repo_root: Path,
    budget: Optional[RetrievalBudget] = None,
    line_reader: Optional[LineReader] = None,
) -> Tuple[List[EvidencePacket], RetrievalTrace]:
    """Select high-signal evidence snippets under hard char/hop/strategy stop-loss caps."""
    cfg = budget or RetrievalBudget()
    trace = RetrievalTrace()
    packets: List[EvidencePacket] = []
    seen_keys = set()
    file_cache: Dict[str, Optional[List[str]]] = {}

    def get_lines(fp: str) -> Optional[List[str]]:
        if fp not in file_cache:
            file_cache[fp] = (
                line_reader(fp) if line_reader else _read_lines_default(repo_root, fp)
            )
        return file_cache[fp]

    ordered_endpoints = rank_endpoints_for_retrieval(fact_index)

    for ep in ordered_endpoints:
        ep_key = f"{ep.method} {ep.path}"
        max_depth = cfg.max_hops_per_action if ep.is_write_op else min(1, cfg.max_hops_per_action)
        strategy_reads = 0

        # Prioritize executable nodes with probes & branches, deeper domain logic ahead of boilerplate.
        candidates = sorted(
            ep.call_chain,
            key=lambda n: (
                0 if n.is_executable else 1,
                0 if n.probes else 1,
                -n.branch_count,
                n.depth,
            ),
        )

        for node in candidates:
            if not node.is_executable:
                trace.skipped_dto_nodes += 1
                continue
            if node.is_thin_wrapper:
                trace.folded_thin_wrappers += 1
                continue
            if node.depth > max_depth:
                continue

            if _is_strategy_impl_candidate(node):
                if strategy_reads >= cfg.max_strategy_deep_reads:
                    trace.strategy_capped_nodes += 1
                    continue
                strategy_reads += 1

            dedup_key = (node.file_path, node.start_line, node.end_line)
            if dedup_key in seen_keys:
                continue

            if trace.total_chars_loaded >= cfg.max_total_chars:
                trace.budget_exhausted = True
                break

            lines = get_lines(node.file_path)
            if not lines:
                continue

            remaining = cfg.max_total_chars - trace.total_chars_loaded
            snippet_cap = min(cfg.max_snippet_chars, remaining)
            if snippet_cap < 120:
                trace.budget_exhausted = True
                break

            code, kept_end = _render_numbered_snippet(
                lines, node.start_line, node.end_line, snippet_cap
            )
            seen_keys.add(dedup_key)
            probe_kinds = sorted({p.kind for p in node.probes})
            reason = (
                f"write_op+probes({','.join(probe_kinds)})"
                if (ep.is_write_op and probe_kinds)
                else ("write_op_domain" if ep.is_write_op else "read_op_shallow")
            )
            packets.append(
                EvidencePacket(
                    endpoint=ep_key,
                    is_write_op=ep.is_write_op,
                    symbol=node.symbol,
                    file_path=node.file_path,
                    start_line=node.start_line,
                    end_line=kept_end,
                    depth=node.depth,
                    reason=reason,
                    probe_kinds=probe_kinds,
                    code=code,
                )
            )
            trace.total_chars_loaded += len(code)
            trace.packets_loaded += 1

        if trace.budget_exhausted:
            break

    return packets, trace


def build_extraction_prompts(
    fact_index: FactIndex,
    packets: List[EvidencePacket],
) -> Tuple[str, str]:
    """Build system/user prompts to populate PageRuleLedger JSON from indexed evidence."""
    system_prompt = (
        "你是代码逆向需求分析专家。请严格基于提供的事实索引与带行号源码片段，输出合法的 "
        "PageRuleLedger JSON。\n"
        "硬性要求：\n"
        "1. 每个前端交互动作和已匹配后端接口必须归属到 BehaviorUnit，不得遗漏。\n"
        "2. 每个写操作（is_write_op=true）必须至少产出 1 条 RuleAtom，优先提取校验拦截、状态流转、异步任务与策略差异。\n"
        "3. 每条 RuleAtom 必须具备非空的 condition / constraint_or_logic / outcome，并附至少 1 个真实存在的 file_path + start_line..end_line 锚点。\n"
        "4. 禁止编造未在源码片段中出现的行号、字段名或错误提示语；跨动作共享逻辑请提炼到 shared_contexts 或多 action_ids 的共享 RuleAtom。\n"
        "仅输出 JSON，不要包含额外解释。"
    )

    evidence_blocks = []
    for i, pkt in enumerate(packets, start=1):
        evidence_blocks.append(
            f"### 证据 {i}: {pkt.symbol} ({pkt.file_path}:{pkt.start_line}-{pkt.end_line}) "
            f"[endpoint={pkt.endpoint} | depth={pkt.depth} | reason={pkt.reason}]\n"
            f"```\n{pkt.code}\n```"
        )

    user_prompt = (
        f"## 页面信息\n"
        f"- entry_id: {fact_index.entry_id}\n"
        f"- page_title: {fact_index.page_title}\n\n"
        f"## 前端交互动作索引\n"
        f"{json.dumps(fact_index.frontend_actions, ensure_ascii=False, indent=2)}\n\n"
        f"## 后端接口与调用链摘要\n"
        f"{json.dumps([ep.model_dump() for ep in fact_index.endpoints], ensure_ascii=False, indent=2)}\n\n"
        f"## 按需拉取的高信噪比源码证据\n"
        + ("\n\n".join(evidence_blocks) if evidence_blocks else "（无可用后端正文片段，请仅基于索引保守输出）")
    )
    return system_prompt, user_prompt


def build_patch_prompts(
    ledger: PageRuleLedger,
    gate_report: GateReport,
    extra_snippets: Optional[List[EvidencePacket]] = None,
) -> Tuple[str, str]:
    """Build a minimal single-round patch prompt targeting only ERROR findings."""
    system_prompt = (
        "你是规则账本修复专家。请仅针对门禁报告中列出的 ERROR 缺口修复 PageRuleLedger，"
        "保持已通过校验的 BehaviorUnit 与 RuleAtom 不被破坏，返回修复后的完整 PageRuleLedger JSON。"
    )
    errors = [f.model_dump() for f in gate_report.findings if f.severity == "ERROR"]
    snippet_text = ""
    if extra_snippets:
        blocks = [
            f"### 补读证据: {p.symbol} ({p.file_path}:{p.start_line}-{p.end_line})\n```\n{p.code}\n```"
            for p in extra_snippets
        ]
        snippet_text = "\n\n## 定向补读源码\n" + "\n\n".join(blocks)

    user_prompt = (
        f"## 待修复门禁错误（仅 1 轮补读）\n"
        f"{json.dumps(errors, ensure_ascii=False, indent=2)}\n\n"
        f"## 补读目标清单\n"
        f"{json.dumps(gate_report.patch_targets, ensure_ascii=False, indent=2)}"
        f"{snippet_text}\n\n"
        f"## 当前 PageRuleLedger\n"
        f"{ledger.model_dump_json(indent=2)}"
    )
    return system_prompt, user_prompt


def _extract_json_payload(raw: str) -> str:
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    if fence:
        return fence.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        return text[start : end + 1]
    return text


class ProgressiveRetriever:
    """Demand-driven retrieval + 1-round gated patch controller."""

    def __init__(
        self,
        repo_root: Path,
        budget: Optional[RetrievalBudget] = None,
        line_reader: Optional[LineReader] = None,
    ) -> None:
        self.repo_root = repo_root
        self.budget = budget or RetrievalBudget()
        self.line_reader = line_reader

    def retrieve_and_extract(
        self,
        fact_index: FactIndex,
        llm_fn: LLMCallable,
    ) -> Tuple[PageRuleLedger, List[EvidencePacket], RetrievalTrace]:
        packets, trace = build_retrieval_plan(
            fact_index,
            self.repo_root,
            budget=self.budget,
            line_reader=self.line_reader,
        )
        sys_p, usr_p = build_extraction_prompts(fact_index, packets)
        raw = llm_fn(sys_p, usr_p)
        ledger = PageRuleLedger.model_validate_json(_extract_json_payload(raw))
        return ledger, packets, trace

    def run_gated_single_patch(
        self,
        ledger: PageRuleLedger,
        fact_index: FactIndex,
        llm_fn: LLMCallable,
        extra_snippets: Optional[List[EvidencePacket]] = None,
    ) -> Tuple[PageRuleLedger, GateReport, Optional[GateReport]]:
        """Run G1-G5 gate; if failed and budget allows, execute at most 1 patch round."""
        r1 = validate_ledger(
            ledger, fact_index, self.repo_root, line_reader=self.line_reader
        )
        if r1.passed or self.budget.max_patch_rounds < 1:
            return ledger, r1, None

        sys_p, usr_p = build_patch_prompts(ledger, r1, extra_snippets=extra_snippets)
        patched_raw = llm_fn(sys_p, usr_p)
        patched_ledger = PageRuleLedger.model_validate_json(
            _extract_json_payload(patched_raw)
        )
        r2 = validate_ledger(
            patched_ledger, fact_index, self.repo_root, line_reader=self.line_reader
        )
        return patched_ledger, r1, r2
