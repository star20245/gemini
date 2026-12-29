"""LLM-driven v5 Task-First executors: `run_analyze`, `run_render_srs`, `run_testcase`, and `build_task_executor`."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from ..budget import ModelBudgetProfile, est_messages_tokens, est_tokens
from ..context.rules import format_rules_prompt, load_rules, match_rules
from ..context_loader import TaskContextLoader
from ..entities import (
    ApiContractEntity,
    BusinessRuleEntity,
    FactDraftOutput,
    FactScopeSpec,
    FeatureAsset,
    FeatureFactIR,
    FeaturePatchOutput,
    SrsRenderOutput,
    SrsRenderWithFlowchartOutput,
    Stage2TestCasesOutput,
    SubUseCaseSpec,
    TestCaseEntity,
    apply_fact_patch,
)
from ..llm.provider import (
    GatewayRequestError,
    IModelProvider,
    TurnResponse,
    llm_call_stage,
    telemetry_entry_scope,
)
from ..llm.schema import format_validation_error
from ..tasks import AnalyzePayload, TaskAction, TaskResult, TaskSpec
from ..workspace import GraphStore, PathNormalizer, RepoIndex
from .critic import (
    CriticFinding,
    CriticReport,
    collect_required_render_buttons,
    run_rule_lint,
)
from .gate import VerificationGate, apply_verification_tiers
from .ledger import SourceLedger
from .loop import AgentLoop, GateResult, extract_turn_tokens
from .prompts import (
    FACT_EXTRACT_SYSTEM_PROMPT,
    FACT_TRUNCATION_RETRY_PROMPT,
    RENDER_SRS_TRUNCATION_RETRY_PROMPT,
    build_render_srs_system_prompt,
    render_srs_user_prompt,
    render_stage2_prompt,
    render_task_stage1_user_prompt,
    serialize_fact_ir_for_stage2,
)
from .reducer import _merge_fact_scope_pair, deduplicate_tables, run_reduce
from .tools import LocalCodeGraphToolkit

logger = logging.getLogger(__name__)

_STAGE2_SYSTEM_PROMPT = "你是资深 QA 测试架构师，请基于已核实的功能事实（Fact IR）与业务规则输出结构化测试用例 JSON。"


# ---------------------------------------------------------------------------
# Thread-safe per-Task token tracker (accounts for Explore + Draft/Patch + Verifier)
# ---------------------------------------------------------------------------

class _TaskTokenTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tokens = 0
        self._calls = 0

    def record(self, tokens: int) -> None:
        with self._lock:
            self._calls += 1
            self._tokens += max(0, int(tokens))

    def total_tokens(self) -> int:
        with self._lock:
            return self._tokens

    def total_calls(self) -> int:
        with self._lock:
            return self._calls


class _TrackedProvider(IModelProvider):
    """Per-Task provider proxy recording real or estimated tokens across main loop and Tier-2 verifier."""

    def __init__(self, inner: IModelProvider, tracker: _TaskTokenTracker) -> None:
        self._inner = inner
        self._tracker = tracker

    def downgrade_json_schema(self, reason: str = "") -> None:
        self._inner.downgrade_json_schema(reason)

    def chat_turn(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 16384,
        reasoning_effort: Optional[str] = None,
        *,
        response_schema: Optional[Any] = None,
    ) -> TurnResponse:
        turn = self._inner.chat_turn(
            messages=messages, tools=tools, tool_choice=tool_choice,
            temperature=temperature, max_tokens=max_tokens,
            reasoning_effort=reasoning_effort, response_schema=response_schema,
        )
        toks = extract_turn_tokens(turn)
        if toks <= 0:
            toks = est_messages_tokens(messages) + est_tokens(turn.content or "")
        self._tracker.record(toks)
        return turn


def compute_case_budget(fact_ir: FeatureFactIR, scope_actions: int = 0, write_endpoints: int = 0) -> Tuple[int, int]:
    """Unified elastic test-case quota scaled by fact scopes, UI buttons, business rules, and write targets."""
    sc_cnt = len(fact_ir.fact_scopes)
    btn_cnt = max(max(0, int(scope_actions)), sum(len(sc.buttons or ()) for sc in fact_ir.fact_scopes))
    rule_cnt = len(fact_ir.business_rules)
    writes = max(0, int(write_endpoints))
    floor_min = max(3, min(16, max(sc_cnt, (btn_cnt + 1) // 2 + writes)))
    elastic_max = max(floor_min + 2, min(28, max(btn_cnt + writes + 2, (rule_cnt + 1) // 2 + sc_cnt + 2)))
    return floor_min, elastic_max


def _hydrate_entry_defaults(fact_ir: FeatureFactIR, payload: AnalyzePayload) -> FeatureFactIR:
    if not (fact_ir.feature_id or "").strip():
        fact_ir.feature_id = payload.feature_id
    if not (fact_ir.feature_name or "").strip():
        fact_ir.feature_name = payload.feature_title or payload.feature_id
    if not (fact_ir.menu_path or "").strip():
        fact_ir.menu_path = payload.entry_ref or payload.feature_title
    if not (fact_ir.api_endpoint or "").strip():
        fact_ir.api_endpoint = (
            fact_ir.api_contracts[0].endpoint if fact_ir.api_contracts
            else ("; ".join(t.display_endpoint for t in payload.targets[:6]) if payload.targets else (payload.entry_ref or ""))
        )
    return fact_ir


# ---------------------------------------------------------------------------
# Runtime services & 3 stateless Task executors
# ---------------------------------------------------------------------------

@dataclass
class TaskExecutionRuntime:
    """Shared read-only runtime services injected into stateless v5 Task executors."""

    project_root: str
    client_root: str
    provider: IModelProvider
    graph_store: GraphStore
    context_loader: TaskContextLoader
    verifier_provider: Optional[IModelProvider] = None
    repo_index: Optional[RepoIndex] = None
    client_index: Optional[RepoIndex] = None
    normalizer: Optional[PathNormalizer] = None
    budget_profile: ModelBudgetProfile = field(default_factory=ModelBudgetProfile)
    semantic_critic: str = "strict"
    include_flowchart: bool = False
    include_user_rules: Optional[bool] = None
    explore_turns: Optional[int] = None
    repair_turns: Optional[int] = None
    format_retries: Optional[int] = None
    dict_catalog: Optional[Any] = None

    def effective_repo_index(self) -> RepoIndex:
        return self.repo_index or self.graph_store.repo_index

    def effective_client_index(self) -> RepoIndex:
        return self.client_index or self.context_loader.client_index


def run_analyze(task: TaskSpec, runtime: TaskExecutionRuntime) -> TaskResult:
    """Execute one cache-miss `AnalyzeTask` lazily with orthogonal turns, read-only dual gate, and circuit breakers."""
    if task.kind != "analyze" or task.analyze is None:
        raise ValueError(f"run_analyze 仅接受 kind='analyze' 任务，收到 {task.kind!r}")
    payload = task.analyze

    with telemetry_entry_scope(task.task_id):
        loaded_ctx = runtime.context_loader.load_analyze_context(task)
        ledger = SourceLedger(
            runtime.project_root, runtime.client_root,
            repo_index=runtime.effective_repo_index(), graph_store=runtime.graph_store,
        )
        for rel_path, spans in sorted(loaded_ctx.observed_ranges.items()):
            for s_ln, e_ln in spans:
                ledger.register(rel_path, start_line=s_ln, end_line=e_ln, origin="initial")
        corpus = f"{loaded_ctx.frontend_text}\n\n{loaded_ctx.backend_text}"
        ledger.record_corpus(corpus)

        focus_file = payload.primary_file or (payload.files[0].path if payload.files else "")
        toolkit = LocalCodeGraphToolkit(
            project_root=runtime.project_root, client_root=runtime.client_root,
            repo_index=runtime.effective_repo_index(), client_index=runtime.effective_client_index(),
            graph_store=runtime.graph_store, ledger=ledger, focus_dir=os.path.dirname(focus_file),
        )

        loaded_rules = load_rules(runtime.project_root, include_user_rules=runtime.include_user_rules)
        writer_rules = match_rules(
            loaded_rules, role="writer", files=list(ledger.get_observed_files()),
            source_corpus=corpus, route_path=payload.entry_ref, component_path=focus_file,
        )
        writer_block = format_rules_prompt(writer_rules, role="writer")

        eff_explore = (
            max(0, int(runtime.explore_turns))
            if runtime.explore_turns is not None
            else (runtime.budget_profile.explore_turns if loaded_ctx.has_gaps else 0)
        )
        eff_repair = max(0, int(runtime.budget_profile.repair_turns if runtime.repair_turns is None else runtime.repair_turns))
        eff_format = max(0, int(runtime.budget_profile.format_retries if runtime.format_retries is None else runtime.format_retries))
        start_with_tools = eff_explore > 0

        init_prompt = render_task_stage1_user_prompt(loaded_ctx, writer_rules_text=writer_block, start_with_tools=start_with_tools)
        system_prompt = FACT_EXTRACT_SYSTEM_PROMPT
        draft_schema = FactDraftOutput
        patch_schema = FeaturePatchOutput

        tracker = _TaskTokenTracker()
        tracked_main = _TrackedProvider(runtime.provider, tracker)
        tracked_ver = _TrackedProvider(runtime.verifier_provider or runtime.provider, tracker)

        gate = VerificationGate(
            tracked_ver, semantic_critic=runtime.semantic_critic,
            include_user_rules=runtime.include_user_rules, loaded_rules=loaded_rules,
            budget_profile=runtime.budget_profile,
        )
        unresolved_dicts = [
            dc for dc in payload.dict_codes
            if runtime.dict_catalog is None or not (runtime.dict_catalog.get(dc) and runtime.dict_catalog.get(dc).items)
        ]
        known_roles = (
            runtime.dict_catalog.resolve_roles_for_entry(payload.entry_ref, menu_name=payload.feature_title)
            if (runtime.dict_catalog is not None and hasattr(runtime.dict_catalog, "resolve_roles_for_entry"))
            else []
        )
        state: Dict[str, Any] = {
            "fact_ir": None, "sem": None, "changed_rules": None, "body_changed": True,
            "from_patch": False, "patch_retries": 0,
        }

        def patch_merger(prev_draft: FactDraftOutput, patch_obj: FeaturePatchOutput) -> FactDraftOutput:
            base_ir: FeatureFactIR = state["fact_ir"] or _hydrate_entry_defaults(
                prev_draft.to_fact_ir(feature_id=payload.feature_id), payload
            )
            merged, changed_rules, body_changed = apply_fact_patch(base_ir, patch_obj)
            has_unconsumed = bool(state["from_patch"] and state["changed_rules"] is not None)
            state["fact_ir"] = merged
            state["changed_rules"] = (state["changed_rules"] | changed_rules) if has_unconsumed else set(changed_rules)
            state["body_changed"] = bool((state["body_changed"] if has_unconsumed else False) or body_changed)
            state["from_patch"] = True
            state["patch_retries"] += 1
            return draft_schema.model_validate(merged.model_dump())

        def loop_gate(draft_obj: FactDraftOutput, turn_no: int) -> GateResult:
            from_patch = bool(state["from_patch"])
            state["from_patch"] = False
            if from_patch and state["fact_ir"] is not None:
                fact_ir = state["fact_ir"]
            else:
                fact_ir = _hydrate_entry_defaults(draft_obj.to_fact_ir(feature_id=payload.feature_id), payload)
                state["fact_ir"] = fact_ir
                state["sem"] = None
                state["changed_rules"] = None
                state["body_changed"] = True
            gate_res, active_sem = gate.evaluate_fact_ir(
                fact_ir, payload, ledger, turn_no=turn_no,
                slices=loaded_ctx.slices, unresolved_dict_codes=unresolved_dicts,
                known_roles=known_roles, source_corpus=corpus,
                previous_sem=state["sem"], changed_rule_ids=state["changed_rules"],
                recheck_body=bool(state["body_changed"]), loaded_rules=loaded_rules,
            )
            state["sem"] = active_sem
            return gate_res

        loop = AgentLoop(
            tracked_main, toolkit.build_registry(), draft_schema, loop_gate,
            explore_turns=eff_explore, repair_turns=eff_repair, format_retries=eff_format,
            budget_profile=runtime.budget_profile,
            start_with_tools=start_with_tools, patch_schema=patch_schema, patch_merger=patch_merger,
            can_use_patch=lambda _out: bool(state["fact_ir"] and state["fact_ir"].business_rules),
            is_empty_output=lambda out: not getattr(out, "fact_scopes", None) and not getattr(out, "business_rules", None),
            truncation_retry_prompt=FACT_TRUNCATION_RETRY_PROMPT,
        )
        loop_res = loop.run(system_prompt, init_prompt)

        if state["fact_ir"] is not None:
            fact_ir = state["fact_ir"]
        elif loop_res.output is not None:
            fact_ir = _hydrate_entry_defaults(loop_res.output.to_fact_ir(feature_id=payload.feature_id), payload)  # type: ignore[union-attr]
        else:
            fact_ir = _hydrate_entry_defaults(FeatureFactIR(feature_id=payload.feature_id), payload)

        critic: CriticReport = (
            loop_res.gate_result.payload
            if (loop_res.gate_result and isinstance(loop_res.gate_result.payload, CriticReport))
            else CriticReport(passed=False, issues=[loop_res.error_message or "未产出通过门禁的事实草稿"])
        )
        if loop_res.aborted_reason:
            critic.merge([CriticFinding(code=loop_res.aborted_reason, message=loop_res.error_message or loop_res.aborted_reason)])

        apply_verification_tiers(fact_ir, state["sem"])
        _, lint_summary = run_rule_lint(fact_ir, ledger)
        critic.rule_lint_summary = lint_summary
        sem = state["sem"]
        observed_files = sorted(ledger.get_observed_files())

        fact_ir.agent_metadata = {
            "task_id": task.task_id, "scope_ids": list(payload.scope_ids), "scope_titles": list(payload.scope_titles),
            "steps_taken": loop_res.steps_taken, "explore_steps": loop_res.tool_turns,
            "critic_retries": loop_res.gate_retries, "patch_retries": state["patch_retries"],
            "llm_calls": loop_res.llm_calls, "total_tokens": tracker.total_tokens(),
            "aborted_reason": loop_res.aborted_reason, "tool_calls": list(loop_res.tool_history),
            "tool_calls_count": len(loop_res.tool_history), "tool_queried_files": sorted(ledger.get_tool_queried_files()),
            "observed_files": observed_files, "critic_passed": critic.passed, "critic_gate_version": critic.gate_version,
            "critic_first_pass": bool(loop_res.gate_history and loop_res.gate_history[0].get("passed")),
            "critic_history": list(loop_res.gate_history), "grounding_score": critic.grounding_score,
            "semantic_critic_mode": gate.semantic_critic, "semantic_verified_ratio": sem.verified_ratio if sem else None,
            "semantic_verdicts": [v.model_dump() for v in sem.verdicts] if sem else [],
            "critic_issues": list(critic.issues), "critic_warnings": list(critic.warnings),
            "rule_lint": lint_summary, "applied_rules": [r.id for r in writer_rules],
        }
        static_tables = deduplicate_tables([ts for bs in loaded_ctx.slices for ts in (bs.table_schemas or ())])

        return TaskResult(
            task_id=task.task_id, feature_id=task.feature_id, kind="analyze", input_hash=task.input_hash,
            passed=bool(critic.passed), status="passed" if critic.passed else "failed",
            error=("; ".join(critic.issues[:3]) if not critic.passed else ""),
            artifact={
                "fact_ir": fact_ir.model_dump(mode="json"), "critic": critic.model_dump(mode="json"),
                "static_table_schemas": [ts.model_dump(mode="json") for ts in static_tables],
                "observed_files": observed_files, "scope_ids": list(payload.scope_ids),
                "scope_titles": list(payload.scope_titles),
                "write_target_count": sum(1 for t in payload.targets if t.is_write),
                "mandatory_action_count": len(payload.mandatory_actions),
            },
            metrics={
                "llm_calls": loop_res.llm_calls, "total_tokens": tracker.total_tokens(),
                "explore_steps": loop_res.tool_turns, "repair_retries": loop_res.gate_retries,
                "patch_retries": state["patch_retries"], "aborted_reason": loop_res.aborted_reason,
                "grounding_score": critic.grounding_score, "est_prompt_tokens": loaded_ctx.est_prompt_tokens,
            },
            warm_messages=(loop_res.messages if critic.passed else None),
        )


def _merge_fact_ir_for_batch(irs: Sequence[FeatureFactIR], *, base_ir: FeatureFactIR) -> FeatureFactIR:
    """Deterministically merge a group of `shard_views` Fact IRs into one render batch."""
    merged_scopes: List[FactScopeSpec] = []
    scope_idx: Dict[str, int] = {}
    merged_apis: List[ApiContractEntity] = []
    api_idx: Dict[str, int] = {}
    merged_rules: List[BusinessRuleEntity] = []
    seen_rids: Set[str] = set()

    for sub in irs:
        for sc in sub.fact_scopes:
            skey = re.sub(r"\s+", "", (sc.scope_name or "").strip()).lower()
            if skey and skey in scope_idx:
                merged_scopes[scope_idx[skey]] = _merge_fact_scope_pair(merged_scopes[scope_idx[skey]], sc)
            else:
                if skey:
                    scope_idx[skey] = len(merged_scopes)
                merged_scopes.append(sc.model_copy(deep=True))
        for ac in sub.api_contracts:
            ek = " ".join((ac.endpoint or "").split()).upper()
            if ek and ek not in api_idx:
                api_idx[ek] = len(merged_apis)
                merged_apis.append(ac.model_copy(deep=True))
        for r in sub.business_rules:
            rid = (r.rule_id or "").strip().upper()
            if rid and rid not in seen_rids:
                seen_rids.add(rid)
                merged_rules.append(r.model_copy(deep=True))

    return FeatureFactIR(
        feature_id=base_ir.feature_id,
        feature_name=base_ir.feature_name,
        menu_path=base_ir.menu_path,
        api_endpoint=base_ir.api_endpoint,
        summary=base_ir.summary,
        fact_scopes=merged_scopes,
        access_control=base_ir.access_control,
        table_schemas=base_ir.table_schemas,
        api_contracts=merged_apis,
        business_rules=merged_rules,
    )


def _build_render_srs_batches(
    fact_ir: FeatureFactIR,
    shard_views: Dict[str, Any],
    mandatory_actions: Sequence[TaskAction],
    *,
    batch_token_cap: int,
    max_scopes_per_batch: int = 7,
) -> List[Tuple[FeatureFactIR, List[TaskAction]]]:
    """Pack `shard_views` (or `fact_scopes` fallback) into safe input-token batches while conserving every required button."""
    unit_irs: List[FeatureFactIR] = []
    if len(shard_views) >= 2:
        for raw_info in shard_views.values():
            if isinstance(raw_info, dict) and raw_info.get("fact_ir"):
                unit_irs.append(FeatureFactIR.model_validate(raw_info["fact_ir"]))

    groups: List[FeatureFactIR] = []
    if len(unit_irs) >= 2:
        cur_group: List[FeatureFactIR] = []
        cur_tok = 0
        cur_scopes = 0
        for u_ir in unit_irs:
            u_tok = est_tokens(render_srs_user_prompt(u_ir))
            u_sc = max(1, len(u_ir.fact_scopes))
            if cur_group and (cur_tok + u_tok > batch_token_cap or cur_scopes + u_sc > max_scopes_per_batch):
                groups.append(_merge_fact_ir_for_batch(cur_group, base_ir=fact_ir))
                cur_group, cur_tok, cur_scopes = [], 0, 0
            cur_group.append(u_ir)
            cur_tok += u_tok
            cur_scopes += u_sc
        if cur_group:
            groups.append(_merge_fact_ir_for_batch(cur_group, base_ir=fact_ir))
    else:
        cur_sc: List[FactScopeSpec] = []
        cur_tok = 0
        for sc in fact_ir.fact_scopes:
            s_tok = est_tokens(json.dumps(sc.model_dump(), ensure_ascii=False))
            if cur_sc and (cur_tok + s_tok > batch_token_cap or len(cur_sc) >= max_scopes_per_batch):
                groups.append(fact_ir.model_copy(update={"fact_scopes": list(cur_sc)}))
                cur_sc, cur_tok = [], 0
            cur_sc.append(sc)
            cur_tok += s_tok
        if cur_sc:
            groups.append(fact_ir.model_copy(update={"fact_scopes": list(cur_sc)}))

    if len(groups) <= 1:
        return [(fact_ir, list(mandatory_actions))]

    # Ensure every unconditional active button is assigned to at least one batch
    def _norm_b(s: str) -> str:
        return re.sub(r"[\s\-_/]+", "", (s or "").strip().lower())

    batch_actions: List[List[TaskAction]] = [[] for _ in groups]
    batch_btn_norms: List[Set[str]] = [
        {_norm_b(b.name) for sc in g.fact_scopes for b in (sc.buttons or ()) if (b.name or "").strip()}
        for g in groups
    ]
    batch_weights = [len(g.fact_scopes) for g in groups]
    for act in mandatory_actions:
        if (act.status or "active").strip().lower() != "active":
            continue
        nk = _norm_b(act.name)
        if not nk:
            continue
        hit_idx = next((i for i, norms in enumerate(batch_btn_norms) if nk in norms), None)
        if hit_idx is None:
            hit_idx = min(range(len(groups)), key=lambda i: (batch_weights[i], i))
            batch_btn_norms[hit_idx].add(nk)
            batch_weights[hit_idx] += 1
        batch_actions[hit_idx].append(act)
    return list(zip(groups, batch_actions))


def _render_srs_single_call(
    batch_ir: FeatureFactIR,
    batch_mandatory_actions: Sequence[TaskAction],
    *,
    render_schema: type[SrsRenderOutput],
    sys_prompt: str,
    tracked_prov: _TrackedProvider,
    runtime: TaskExecutionRuntime,
    max_attempts: int,
) -> Tuple[Optional[SrsRenderOutput], List[CriticFinding], str]:
    mandatory_buttons = collect_required_render_buttons(batch_ir, batch_mandatory_actions)
    user_prompt = render_srs_user_prompt(batch_ir, mandatory_buttons=mandatory_buttons)
    rs_msgs: List[Dict[str, Any]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_prompt},
    ]
    rendered: Optional[SrsRenderOutput] = None
    final_issues: List[CriticFinding] = []
    last_err = ""
    effort: Optional[str] = None

    for attempt in range(max_attempts):
        turn: Optional[TurnResponse] = None
        try:
            with llm_call_stage("RENDER_SRS"):
                turn = tracked_prov.chat_turn(
                    rs_msgs,
                    temperature=0.2,
                    max_tokens=runtime.budget_profile.api_max_tokens,
                    reasoning_effort=effort,
                    response_schema=render_schema,
                )
            if turn.truncated:
                effort = "none"
                last_err = "RenderSRS 输出截断"
                if attempt + 1 < max_attempts:
                    rs_msgs.extend([
                        {"role": "assistant", "content": "(上轮输出截断)"},
                        {"role": "user", "content": RENDER_SRS_TRUNCATION_RETRY_PROMPT},
                    ])
                    continue
                raise ValueError(last_err)
            if not isinstance(turn.parsed_dict, dict):
                raise ValueError("RenderSRS 输出非合法 JSON")
            parsed = render_schema.model_validate(turn.parsed_dict)
            rs_issues = VerificationGate.evaluate_rendered_srs(parsed, batch_ir, mandatory_actions=batch_mandatory_actions)
            if not rs_issues:
                rendered, final_issues = parsed, []
                break
            rendered, last_err = parsed, "; ".join(f.message for f in rs_issues)
            if attempt + 1 < max_attempts:
                rs_msgs.extend([
                    turn.raw_assistant_msg or {"role": "assistant", "content": turn.content},
                    {
                        "role": "user",
                        "content": "产品可读版 SRS 守恒门禁未通过，请严格修正以下问题并重新输出完整 JSON：\n"
                        + "\n".join(f"- {f.message}" for f in rs_issues),
                    },
                ])
            else:
                final_issues = rs_issues
        except GatewayRequestError:
            raise
        except Exception as exc:
            err = format_validation_error(
                exc,
                raw_data=getattr(turn, "parsed_dict", None),
                root_model=render_schema,
                max_groups=4,
                max_chars=500,
            )
            last_err = err
            if attempt + 1 < max_attempts:
                if turn is not None and not turn.truncated:
                    rs_msgs.append(AgentLoop._compact_assistant_msg(turn.content))
                else:
                    rs_msgs.append({"role": "assistant", "content": "(上轮输出格式异常)"})
                rs_msgs.append({
                    "role": "user",
                    "content": f"RenderSRS JSON Schema 校验失败，请严格按上述字段名修正后重新输出合法 JSON：\n{err}",
                })

    if rendered is None and not final_issues:
        final_issues.append(CriticFinding(
            code="RENDER_SRS_EMPTY",
            stage="STAGE2_RENDER_SRS",
            message=f"RenderSrsTask 未能产出合法 SRS 正文: {last_err or '空响应'}",
        ))
    return rendered, final_issues, last_err


def run_render_srs(task: TaskSpec, dep_results: Dict[str, TaskResult], runtime: TaskExecutionRuntime) -> TaskResult:
    """Execute one post-Reduce `RenderSrsTask` (0 source reads, adaptive shard batching, 5-rule 0-LLM conservation gate)."""
    if task.kind != "render_srs" or task.render_srs is None:
        raise ValueError(f"run_render_srs 仅接受 kind='render_srs' 任务，收到 {task.kind!r}")
    payload = task.render_srs
    reduce_res = dep_results.get(payload.reduce_task_id)
    if reduce_res is None or not reduce_res.passed:
        return TaskResult(
            task_id=task.task_id, feature_id=task.feature_id, kind="render_srs", input_hash=task.input_hash,
            passed=False, status="failed", error="前置 ReduceTask 未通过或缺失",
        )

    art = reduce_res.artifact or {}
    fact_ir = FeatureFactIR.model_validate(art.get("fact_ir") or {})
    shard_views = art.get("shard_views") or {}
    mandatory_actions = [TaskAction.model_validate(raw_a) for raw_a in (art.get("mandatory_actions") or ())]
    full_mandatory_buttons = collect_required_render_buttons(fact_ir, mandatory_actions)

    render_schema = SrsRenderWithFlowchartOutput if payload.include_flowchart else SrsRenderOutput
    sys_prompt = build_render_srs_system_prompt(include_flowchart=payload.include_flowchart)
    full_prompt_tok = est_tokens(render_srs_user_prompt(fact_ir, mandatory_buttons=full_mandatory_buttons))

    api_max = int(runtime.budget_profile.api_max_tokens)
    split_trigger = max(12_000, int(api_max * 0.85))
    if full_prompt_tok > split_trigger and len(fact_ir.fact_scopes) > 6:
        batch_cap = max(5_000, int(api_max * 0.45))
        batches = _build_render_srs_batches(
            fact_ir, shard_views, mandatory_actions, batch_token_cap=batch_cap, max_scopes_per_batch=7,
        )
    else:
        batches = [(fact_ir, mandatory_actions)]

    tracker = _TaskTokenTracker()
    tracked_prov = _TrackedProvider(runtime.provider, tracker)
    eff_repair = max(0, int(runtime.budget_profile.repair_turns if runtime.repair_turns is None else runtime.repair_turns))
    max_attempts = 1 + eff_repair
    rendered_parts: List[SrsRenderOutput] = []
    final_issues: List[CriticFinding] = []

    with telemetry_entry_scope(task.task_id):
        for b_idx, (b_ir, b_acts) in enumerate(batches, 1):
            part, issues, _ = _render_srs_single_call(
                b_ir, b_acts,
                render_schema=render_schema, sys_prompt=sys_prompt,
                tracked_prov=tracked_prov, runtime=runtime, max_attempts=max_attempts,
            )
            if part is None or issues:
                prefix = f"[批次 {b_idx}/{len(batches)}] " if len(batches) > 1 else ""
                final_issues.extend(
                    CriticFinding(code=f.code, severity=f.severity, stage=f.stage, message=f"{prefix}{f.message}")
                    for f in (issues or [CriticFinding(code="RENDER_SRS_EMPTY", stage="STAGE2_RENDER_SRS", message="空响应")])
                )
                rendered_parts = []
                break
            rendered_parts.append(part)

    rendered: Optional[SrsRenderOutput] = None
    if rendered_parts:
        if len(rendered_parts) == 1:
            rendered = rendered_parts[0]
        else:
            summaries: List[str] = []
            for p in rendered_parts:
                s = (p.summary or "").strip()
                if s and s not in summaries:
                    summaries.append(s)
            merged_ucs = [uc for p in rendered_parts for uc in p.sub_use_cases]
            rendered = render_schema(summary=" ".join(summaries[:3]) or fact_ir.summary, sub_use_cases=merged_ucs)
            final_issues = VerificationGate.evaluate_rendered_srs(rendered, fact_ir, mandatory_actions=mandatory_actions)

    passed = bool(rendered is not None and not final_issues)
    out_ucs = [
        SubUseCaseSpec.model_validate(u.model_dump()).model_dump(mode="json")
        for u in (rendered.sub_use_cases if rendered is not None else ())
    ]
    return TaskResult(
        task_id=task.task_id, feature_id=task.feature_id, kind="render_srs", input_hash=task.input_hash,
        passed=passed, status="passed" if passed else "failed",
        error=("; ".join(f.message for f in final_issues[:3]) if not passed else ""),
        artifact={
            "summary": (rendered.summary if rendered is not None else ""),
            "sub_use_cases": out_ucs,
            "findings": [f.model_dump(mode="json") for f in final_issues],
        },
        metrics={
            "llm_calls": tracker.total_calls(),
            "total_tokens": tracker.total_tokens(),
            "sub_use_cases_count": len(out_ucs),
            "render_batches": len(batches),
        },
    )


def run_testcase(task: TaskSpec, dep_results: Dict[str, TaskResult], runtime: TaskExecutionRuntime) -> TaskResult:
    """Execute one post-Reduce `TestCaseTask` shard (`1 + testcase_repair_turns`, 0 tools, optional K=1 warm KV-Cache)."""
    if task.kind != "testcase" or task.testcase is None:
        raise ValueError(f"run_testcase 仅接受 kind='testcase' 任务，收到 {task.kind!r}")
    payload = task.testcase
    reduce_res = dep_results.get(payload.reduce_task_id)
    if reduce_res is None or not reduce_res.passed:
        return TaskResult(task_id=task.task_id, feature_id=task.feature_id, kind="testcase", input_hash=task.input_hash, passed=False, status="failed", error="前置 ReduceTask 未通过或缺失")

    art = reduce_res.artifact or {}
    full_ir = FeatureFactIR.model_validate(art.get("fact_ir") or {})
    shard_info = (art.get("shard_views") or {}).get(payload.analyze_task_id) or {}
    view_ir = FeatureFactIR.model_validate(shard_info["fact_ir"]) if (payload.total_shards > 1 and shard_info.get("fact_ir")) else full_ir
    min_c, max_c = compute_case_budget(view_ir, scope_actions=int(shard_info.get("mandatory_action_count") or 0), write_endpoints=int(shard_info.get("write_target_count") or 0))
    scope_label = " / ".join(payload.scope_titles or payload.scope_ids) if payload.total_shards > 1 else ""
    s2_prompt = render_stage2_prompt(min_c, max_c, unit_scope=scope_label)

    warm = reduce_res.warm_messages
    warm_br_aligned = bool(art.get("warm_br_aligned", True))
    used_warm = bool(
        payload.total_shards == 1
        and warm_br_aligned
        and warm
        and est_messages_tokens(warm) <= runtime.budget_profile.stage2_prefix_cache_tokens
    )
    s2_msgs: List[Dict[str, Any]] = (
        [*warm, {"role": "user", "content": s2_prompt}]
        if (used_warm and warm is not None)
        else [
            {"role": "system", "content": _STAGE2_SYSTEM_PROMPT},
            {"role": "user", "content": f"### [已核实功能事实 Fact IR]\n{serialize_fact_ir_for_stage2(view_ir)}\n\n{s2_prompt}"},
        ]
    )

    tracker = _TaskTokenTracker()
    tracked_prov = _TrackedProvider(runtime.provider, tracker)
    cases: List[TestCaseEntity] = []
    final_issues: List[CriticFinding] = []
    last_err = ""
    effort: Optional[str] = None
    max_attempts = 1 + max(0, int(runtime.budget_profile.testcase_repair_turns))

    with telemetry_entry_scope(task.task_id):
        for attempt in range(max_attempts):
            turn: Optional[TurnResponse] = None
            try:
                with llm_call_stage("STAGE2"):
                    turn = tracked_prov.chat_turn(
                        s2_msgs,
                        temperature=0.2,
                        max_tokens=runtime.budget_profile.api_max_tokens,
                        reasoning_effort=effort,
                        response_schema=Stage2TestCasesOutput,
                    )
                if turn.truncated:
                    effort = "none"
                    raise ValueError("Stage2 输出截断")
                if not isinstance(turn.parsed_dict, dict):
                    raise ValueError("Stage2 输出非合法 JSON")
                parsed_cases = list(Stage2TestCasesOutput.model_validate(turn.parsed_dict).test_cases)
                s2_issues = VerificationGate.evaluate_cases(
                    FeatureAsset(business_rules=full_ir.business_rules, test_cases=parsed_cases)
                )
                if not s2_issues:
                    cases, final_issues = parsed_cases, []
                    break
                cases, last_err = parsed_cases, "; ".join(f.message for f in s2_issues)
                if attempt + 1 < max_attempts:
                    s2_msgs.extend([
                        turn.raw_assistant_msg or {"role": "assistant", "content": turn.content},
                        {"role": "user", "content": "用例门禁未通过，请修正以下问题并重新输出 JSON：\n" + "\n".join(f"- {f.message}" for f in s2_issues)},
                    ])
                else:
                    final_issues = s2_issues
            except GatewayRequestError:
                raise
            except Exception as exc:
                err = format_validation_error(exc, raw_data=getattr(turn, "parsed_dict", None), root_model=Stage2TestCasesOutput, max_groups=4, max_chars=500)
                last_err = err
                if attempt + 1 < max_attempts:
                    if turn is not None and not turn.truncated:
                        s2_msgs.append(AgentLoop._compact_assistant_msg(turn.content))
                    else:
                        s2_msgs.append({"role": "assistant", "content": "(上轮输出格式异常)"})
                    s2_msgs.append({"role": "user", "content": f"Stage2 JSON Schema 校验失败，请严格按上述字段名修正后重新输出合法 JSON：\n{err}"})

    if not cases:
        final_issues.append(CriticFinding(code="STAGE2_EMPTY_CASES", stage="STAGE2_CASES", message=f"Stage2 未能产出合法测试用例: {last_err or '空列表'}"))

    passed = bool(cases and not final_issues)
    return TaskResult(
        task_id=task.task_id, feature_id=task.feature_id, kind="testcase", input_hash=task.input_hash,
        passed=passed, status="passed" if passed else "failed",
        error=("; ".join(f.message for f in final_issues[:3]) if not passed else ""),
        artifact={"test_cases": [tc.model_dump(mode="json") for tc in cases], "shard_index": payload.shard_index, "total_shards": payload.total_shards, "shared_prefix": used_warm, "findings": [f.model_dump(mode="json") for f in final_issues]},
        metrics={"llm_calls": tracker.total_calls(), "total_tokens": tracker.total_tokens(), "case_count": len(cases), "shared_prefix": used_warm},
    )


def build_task_executor(runtime: TaskExecutionRuntime) -> Callable[[TaskSpec, Dict[str, TaskResult]], TaskResult]:
    """Create the single stateless `TaskExecutorFn` callback consumed by `TaskScheduler.run()`."""

    def _execute(task: TaskSpec, dep_results: Dict[str, TaskResult]) -> TaskResult:
        if task.kind == "analyze":
            return run_analyze(task, runtime)
        if task.kind == "reduce":
            return run_reduce(task, dep_results)
        if task.kind == "render_srs":
            return run_render_srs(task, dep_results, runtime)
        if task.kind == "testcase":
            return run_testcase(task, dep_results, runtime)
        raise ValueError(f"未知的 Task kind: {task.kind!r}")

    return _execute


__all__ = [
    "TaskExecutionRuntime",
    "build_task_executor",
    "compute_case_budget",
    "run_analyze",
    "run_render_srs",
    "run_testcase",
]
