from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from pydantic import BaseModel

from .navigator import CodeNavigator, merge_ranges
from .schema import (
    ActionEvidenceResult,
    ActionPullTrace,
    BehaviorPlan,
    BehaviorUnit,
    EndpointEntry,
    FactIndex,
    GateFinding,
    PageRuleLedger,
    RuleAtom,
    SharedContextAtom,
    ToolCallRecord,
)

ChatCallable = Callable[[List[Dict[str, str]]], str]


class ActionPullBudget(BaseModel):
    write_max_steps: int = 6
    read_max_steps: int = 3
    max_chars_per_action: int = 12_000
    max_lines_per_read: int = 120
    entry_preview_lines: int = 60
    max_reflow_rounds: int = 1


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


def _build_action_system_prompt(max_steps: int, is_write_op: bool) -> str:
    depth_guidance = (
        "当前动作是【写操作/状态变更】：请务必顺着真实字段类型与调用链向下追到真正的业务校验、状态拦截、落库或异步任务实现，不要停留在薄层 Controller 转发壳；优先挖出异常/拦截分支（is_negative_branch=true）。"
        if is_write_op
        else "当前动作是【只读查询】：重点确认筛选条件、排序分页、权限过滤与返回口径即可，取证充分后尽早止损，无需深挖底层框架。"
    )
    return (
        "你是代码取证与规则提炼专家，正在执行【阶段 S2：围绕单个 BehaviorUnit 的按需渐进取证】。\n"
        f"{depth_guidance}\n"
        f"你最多可执行 {max_steps} 轮工具调用。每轮必须且只能输出一个合法 JSON 对象，格式为以下二者之一：\n"
        "1) 调用只读工具继续取证：\n"
        '   {"tool": "read_code_lines", "args": {"file_path": "...", "start_line": 1, "end_line": 80}, "why": "..."}\n'
        '   {"tool": "find_symbol", "args": {"symbol": "RegenerateSlice", "file_hint": "action"}, "why": "..."}\n'
        '   {"tool": "search_code", "args": {"query": "regenerateSliceService", "path_prefix": "..."}, "why": "..."}\n'
        "2) 取证充分后立即止损提交结果：\n"
        "   {\n"
        '     "done": true,\n'
        '     "updated_inputs": ["字段1(必填)"],\n'
        '     "updated_outputs": ["返回/反馈"],\n'
        '     "affected_tables": ["table_name"],\n'
        '     "new_shared_contexts": [],\n'
        '     "rules": [\n'
        "       {\n"
        '         "rule_id": "R1",\n'
        '         "action_ids": ["ACT_01"],\n'
        '         "category": "validation|permission_guard|state_transition|calculation|ui_interaction",\n'
        '         "condition": "触发或判定条件",\n'
        '         "constraint_or_logic": "业务约束或处理逻辑",\n'
        '         "outcome": "执行结果或错误提示",\n'
        '         "is_negative_branch": true,\n'
        '         "shared_context_refs": [],\n'
        '         "anchors": [{"file_path": "...", "start_line": 10, "end_line": 20, "symbol": "...", "tier": "backend_domain"}]\n'
        "       }\n"
        "     ]\n"
        "   }\n"
        "硬性防幻觉纪律：\n"
        "- 当你看到类似 `fooService.execute(...)` 这种通用方法名时，先用 read_code_lines 查看当前类字段/导入声明以确定真实类名，再用 find_symbol 精确定位目标类，切勿猜测。\n"
        "- 每条 RuleAtom 的 anchors 必须严格落在你已通过 read_code_lines 实际读到过的真实文件与行号范围内。\n"
        "- 跳过纯 getter/setter/DTO 结构体与无关 XML 样板，只取证支撑业务规则的核心代码。"
    )


def _execute_tool(nav: CodeNavigator, tool: str, args: Dict[str, Any]) -> Tuple[str, str]:
    if tool == "read_code_lines":
        fp = str(args.get("file_path") or "")
        s = int(args.get("start_line") or 1)
        e = int(args["end_line"]) if args.get("end_line") is not None else None
        out = nav.read_code_lines(fp, s, e)
        return out, f"read {fp}:{s}-{e or '?'}"
    if tool == "find_symbol":
        sym = str(args.get("symbol") or "")
        hint = args.get("file_hint")
        out = nav.find_symbol(sym, file_hint=str(hint) if hint else None)
        return out, f"find_symbol {sym}"
    if tool == "search_code":
        q = str(args.get("query") or "")
        prefix = args.get("path_prefix")
        out = nav.search_code(q, path_prefix=str(prefix) if prefix else None)
        return out, f"search_code {q}"
    return f"[ERROR] 不支持的工具名: {tool}，请使用 read_code_lines / find_symbol / search_code", f"invalid:{tool}"


class DemandDrivenActionRetriever:
    """S2: Per-BehaviorUnit bounded progressive retrieval loop (zero static 24k pre-packing)."""

    def __init__(
        self,
        navigator: CodeNavigator,
        budget: Optional[ActionPullBudget] = None,
    ) -> None:
        self.navigator = navigator
        self.budget = budget or ActionPullBudget()

    def pull_action(
        self,
        behavior: BehaviorUnit,
        endpoints_by_key: Dict[str, EndpointEntry],
        shared_contexts: List[SharedContextAtom],
        chat_fn: ChatCallable,
        *,
        reflow_findings: Optional[List[GateFinding]] = None,
        previous_rules: Optional[List[RuleAtom]] = None,
    ) -> ActionEvidenceResult:
        """Pull evidence strictly for ONE BehaviorUnit until sufficient or stop-loss hits."""
        action_nav = self.navigator.fork_for_action(
            max_read_chars=self.budget.max_chars_per_action,
            max_lines_per_call=self.budget.max_lines_per_read,
        )
        max_steps = (
            self.budget.write_max_steps
            if behavior.is_write_op
            else self.budget.read_max_steps
        )
        if reflow_findings:
            max_steps = min(max_steps, 4)

        # Load ONLY the entry method coordinate(s) for this single action (Step 0).
        entry_snippets: List[str] = []
        for ep_key in behavior.api_endpoints:
            ep = endpoints_by_key.get(ep_key)
            if ep is None or not ep.entry_file:
                continue
            end_ln = (
                ep.entry_end_line
                if ep.entry_end_line >= ep.entry_start_line
                else ep.entry_start_line + self.budget.entry_preview_lines - 1
            )
            end_ln = min(end_ln, ep.entry_start_line + self.budget.entry_preview_lines - 1)
            code = action_nav.read_code_lines(ep.entry_file, ep.entry_start_line, end_ln)
            entry_snippets.append(
                f"### 入口 `{ep_key}` ({ep.entry_symbol or 'entry'} @ {ep.entry_file}:{ep.entry_start_line})\n"
                f"```\n{code}\n```"
            )

        ctx_summary = [
            {"context_id": c.context_id, "name": c.name, "summary": c.summary}
            for c in shared_contexts
        ]
        user_sections = [
            f"## 目标业务动作（单动作聚焦）\n{behavior.model_dump_json(indent=2)}",
            f"## 已知页面共享上下文\n{json.dumps(ctx_summary, ensure_ascii=False, indent=2)}",
            "## 起始后端入口源码（未预展开调用树，请按需逐跳取证）\n"
            + ("\n\n".join(entry_snippets) if entry_snippets else "（该动作暂无定位到的后端入口，可用 search_code / find_symbol 查证）"),
        ]
        if reflow_findings:
            user_sections.append(
                "## S3 门禁回流修复要求（仅修复以下缺口，保留已有有效规则）\n"
                + json.dumps([f.model_dump() for f in reflow_findings], ensure_ascii=False, indent=2)
            )
        if previous_rules:
            user_sections.append(
                "## 上轮已提取的该动作规则\n"
                + json.dumps([r.model_dump() for r in previous_rules], ensure_ascii=False, indent=2)
            )

        messages: List[Dict[str, str]] = [
            {"role": "system", "content": _build_action_system_prompt(max_steps, behavior.is_write_op)},
            {"role": "user", "content": "\n\n".join(user_sections)},
        ]

        tool_calls: List[ToolCallRecord] = []
        stop_reason = "max_steps_reached"
        parsed_done: Optional[Dict[str, Any]] = None

        for step in range(1, max_steps + 2):
            raw = chat_fn(messages)
            messages.append({"role": "assistant", "content": raw})
            try:
                obj = json.loads(_extract_json_payload(raw))
            except Exception as exc:
                if step > max_steps:
                    stop_reason = f"parse_error:{exc}"
                    break
                messages.append(
                    {
                        "role": "user",
                        "content": f"[FORMAT_ERROR] 返回不是合法 JSON（{exc}）。请严格输出工具调用 JSON 或 done=true 结案 JSON。",
                    }
                )
                continue

            if obj.get("done") is True or "rules" in obj:
                parsed_done = obj
                stop_reason = "done"
                break

            tool_name = str(obj.get("tool") or "").strip()
            tool_args = obj.get("args") if isinstance(obj.get("args"), dict) else {}

            if step > max_steps or action_nav.remaining_chars < 80:
                stop_reason = (
                    "budget_exhausted" if action_nav.remaining_chars < 80 else "max_steps_reached"
                )
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"[STOP_LOSS:{stop_reason}] 已达当前动作取证上限，禁止继续调用工具。"
                            "请立刻基于已观察到的源码输出 `{\"done\": true, \"rules\": [...], ...}` 结案 JSON。"
                        ),
                    }
                )
                final_raw = chat_fn(messages)
                try:
                    parsed_done = json.loads(_extract_json_payload(final_raw))
                except Exception:
                    parsed_done = None
                break

            tool_out, summary = _execute_tool(action_nav, tool_name, tool_args)
            tool_calls.append(
                ToolCallRecord(
                    step=step,
                    tool=tool_name,
                    args=tool_args,
                    result_chars=len(tool_out),
                    summary=summary,
                )
            )
            remaining_steps = max_steps - step
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"[TOOL_RESULT step={step} | remaining_steps={remaining_steps} | "
                        f"remaining_chars={action_nav.remaining_chars}]\n{tool_out}"
                    ),
                }
            )

        rules: List[RuleAtom] = []
        new_ctxs: List[SharedContextAtom] = []
        updated_inputs: List[str] = []
        updated_outputs: List[str] = []
        affected_tables: List[str] = []

        if isinstance(parsed_done, dict):
            updated_inputs = [str(x) for x in parsed_done.get("updated_inputs") or [] if str(x).strip()]
            updated_outputs = [str(x) for x in parsed_done.get("updated_outputs") or [] if str(x).strip()]
            affected_tables = [str(x) for x in parsed_done.get("affected_tables") or [] if str(x).strip()]
            for raw_ctx in parsed_done.get("new_shared_contexts") or []:
                try:
                    new_ctxs.append(SharedContextAtom.model_validate(raw_ctx))
                except Exception:
                    continue
            for idx, raw_r in enumerate(parsed_done.get("rules") or [], start=1):
                if not isinstance(raw_r, dict):
                    continue
                fixed = dict(raw_r)
                fixed.setdefault("rule_id", f"{behavior.action_id}_R{idx}")
                if not fixed.get("action_ids"):
                    fixed["action_ids"] = [behavior.action_id]
                elif behavior.action_id not in fixed["action_ids"]:
                    fixed["action_ids"] = [behavior.action_id, *fixed["action_ids"]]
                try:
                    rules.append(RuleAtom.model_validate(fixed))
                except Exception:
                    continue

        trace = ActionPullTrace(
            action_id=behavior.action_id,
            steps_taken=len(tool_calls),
            chars_read=action_nav.chars_read,
            observed_ranges=action_nav.observed_ranges,
            tool_calls=tool_calls,
            stop_reason=stop_reason,
        )
        return ActionEvidenceResult(
            action_id=behavior.action_id,
            rules=rules,
            updated_inputs=updated_inputs,
            updated_outputs=updated_outputs,
            affected_tables=affected_tables,
            new_shared_contexts=new_ctxs,
            trace=trace,
        )


def assemble_ledger(
    plan: BehaviorPlan,
    action_results: List[ActionEvidenceResult],
) -> PageRuleLedger:
    """S3 Assembly: merge per-action evidence, deduplicate shared rules, and re-number BR_xxx."""
    results_by_id = {res.action_id: res for res in action_results}

    # 1. Enrich behaviors & collect shared contexts + observed_ranges
    merged_behaviors: List[BehaviorUnit] = []
    ctx_by_id: Dict[str, SharedContextAtom] = {
        c.context_id: c for c in plan.shared_contexts
    }
    observed_ranges: Dict[str, List[Tuple[int, int]]] = {}

    for b in plan.behaviors:
        res = results_by_id.get(b.action_id)
        if res is None:
            merged_behaviors.append(b)
            continue
        merged_behaviors.append(
            b.model_copy(
                update={
                    "inputs": list(dict.fromkeys([*b.inputs, *res.updated_inputs])),
                    "outputs": list(dict.fromkeys([*b.outputs, *res.updated_outputs])),
                    "affected_tables": list(
                        dict.fromkeys([*b.affected_tables, *res.affected_tables])
                    ),
                }
            )
        )
        for c in res.new_shared_contexts:
            ctx_by_id.setdefault(c.context_id, c)
        for fp, rlist in res.trace.observed_ranges.items():
            observed_ranges.setdefault(fp, []).extend(rlist)

    for fp in list(observed_ranges.keys()):
        observed_ranges[fp] = merge_ranges(observed_ranges[fp])

    # 2. Deduplicate cross-action shared rules by canonical anchor signature + category + branch
    dedup_rules: List[RuleAtom] = []
    sig_to_idx: Dict[Tuple[Any, ...], int] = {}

    for b in merged_behaviors:
        res = results_by_id.get(b.action_id)
        if res is None:
            continue
        for rule in res.rules:
            anchor_sig = tuple(
                sorted((a.file_path, a.start_line, a.end_line) for a in rule.anchors)
            )
            dedup_key = (
                anchor_sig,
                rule.category,
                rule.is_negative_branch,
                rule.condition.strip()[:30],
            )
            if anchor_sig and dedup_key in sig_to_idx:
                existing = dedup_rules[sig_to_idx[dedup_key]]
                merged_aids = list(dict.fromkeys([*existing.action_ids, *rule.action_ids]))
                merged_ctxs = list(
                    dict.fromkeys([*existing.shared_context_refs, *rule.shared_context_refs])
                )
                dedup_rules[sig_to_idx[dedup_key]] = existing.model_copy(
                    update={
                        "action_ids": merged_aids,
                        "shared_context_refs": merged_ctxs,
                    }
                )
            else:
                sig_to_idx[dedup_key] = len(dedup_rules)
                dedup_rules.append(rule)

    # 3. Assign clean sequential BR_001..BR_N IDs
    numbered_rules = [
        r.model_copy(update={"rule_id": f"BR_{idx:03d}"})
        for idx, r in enumerate(dedup_rules, start=1)
    ]

    return PageRuleLedger(
        entry_id=plan.entry_id,
        page_title=plan.page_title,
        shared_contexts=list(ctx_by_id.values()),
        behaviors=merged_behaviors,
        rules=numbered_rules,
        observed_ranges=observed_ranges,
    )
