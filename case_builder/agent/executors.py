"""Unified v5 Task-First execution kernel: stateless `run_analyze`, `run_reduce`, `run_render_srs`, and `run_testcase`."""
from __future__ import annotations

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
    AccessControlSpec,
    ApiContractEntity,
    BusinessRuleEntity,
    ButtonLogicSpec,
    FactDraftOutput,
    FactScopeSpec,
    FeatureAsset,
    FeatureFactIR,
    FeaturePatchOutput,
    SrsRenderOutput,
    SrsRenderWithFlowchartOutput,
    Stage2TestCasesOutput,
    SubUseCaseSpec,
    TableSchemaEntity,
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
from ..tasks import AnalyzePayload, FeatureDagPlan, ReducePayload, TaskAction, TaskResult, TaskSpec
from ..workspace import GraphStore, PathNormalizer, RepoIndex
from .critic import (
    CriticFinding,
    CriticReport,
    check_missing_ui_buttons,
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
from .tools import LocalCodeGraphToolkit

logger = logging.getLogger(__name__)

_BR_ID_RE = re.compile(r"\bBR_\d+\b", re.IGNORECASE)
_GENERIC_TABLE_PREFIXES = frozenset({"t", "tb", "tbl", "sys"})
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


# ---------------------------------------------------------------------------
# Deterministic 0-LLM reduction primitives
# ---------------------------------------------------------------------------

def rewrite_br_refs(text: str, id_map: Dict[str, str]) -> str:
    if not text:
        return text
    cleaned = _BR_ID_RE.sub("", text) if not id_map else _BR_ID_RE.sub(lambda m: id_map.get(m.group(0).upper(), ""), text)
    if cleaned == text:
        return text
    cleaned = re.sub(r"[（(]\s*[)）]", "", cleaned)
    cleaned = re.sub(r"(?:[,，、;；]\s*){2,}", ", ", cleaned)
    return re.sub(r"^\s*[,，、;；]+\s*|\s*[,，、;；]+\s*$", "", cleaned).strip()


def rewrite_br_refs_recursive(value: Any, id_map: Dict[str, str]) -> Any:
    if isinstance(value, str):
        return rewrite_br_refs(value, id_map) if _BR_ID_RE.search(value) else value
    if isinstance(value, list):
        return [rewrite_br_refs_recursive(item, id_map) for item in value]
    if isinstance(value, dict):
        return {k: rewrite_br_refs_recursive(v, id_map) for k, v in value.items()}
    return value


def _table_stem_info(ts: TableSchemaEntity) -> Tuple[str, bool, str]:
    raw_tn = re.split(r"[（(\s]", (ts.table_name or "").strip(), 1)[0].strip().lower()
    is_ascii = bool(re.match(r"^[a-z][a-z0-9_]*$", raw_tn))
    ent_head = re.split(r"[（(/\s,，]", (ts.entity_name or "").strip(), 1)[0].strip().lower()
    return raw_tn, is_ascii, ent_head


def _anchor_weight(anchor: str) -> int:
    a = (anchor or "").strip().replace("\\", "/").lower()
    if not a:
        return 0
    path_only = a.split(":", 1)[0]
    if path_only.endswith((".sql", ".prisma", ".xml")) or "/migrations/" in f"/{path_only}" or "/alembic/" in f"/{path_only}" or path_only.rsplit("/", 1)[-1].startswith("schema."):
        return 3
    if any(tok in f"/{path_only}" for tok in ("entity", "model", "schema", "domain", "repository", "repo", "mapper", "dao", "table", "orm")):
        return 2
    return 1


def _table_rank(ts: TableSchemaEntity, *, static_names: Optional[Set[str]] = None) -> Tuple[int, int, int, int, int, str]:
    raw_tn, is_ascii, _ = _table_stem_info(ts)
    return (
        1 if (static_names and raw_tn in static_names) else 0,
        1 if is_ascii else 0,
        1 if (is_ascii and "_" in raw_tn) else 0,
        _anchor_weight(ts.source_anchor or ""),
        len(raw_tn),
        raw_tn,
    )


def _tables_equivalent(a: TableSchemaEntity, b: TableSchemaEntity, *, anchor_a: Optional[str] = None, anchor_b: Optional[str] = None) -> bool:
    tn_a, ascii_a, ent_a = _table_stem_info(a)
    tn_b, ascii_b, ent_b = _table_stem_info(b)
    if not tn_a or not tn_b:
        return False
    if tn_a == tn_b or (anchor_a and anchor_b and anchor_a == anchor_b):
        return True
    if ascii_a and ascii_b:
        if tn_a.replace("_", "") == tn_b.replace("_", ""):
            return True
        matched_pfx: Optional[str] = None
        if "_" in tn_a and (tn_a.split("_", 1)[1] == tn_b or tn_a.split("_", 1)[1].replace("_", "") == tn_b.replace("_", "")):
            matched_pfx = tn_a.split("_", 1)[0]
        elif "_" in tn_b and (tn_b.split("_", 1)[1] == tn_a or tn_b.split("_", 1)[1].replace("_", "") == tn_a.replace("_", "")):
            matched_pfx = tn_b.split("_", 1)[0]
        if matched_pfx is not None:
            return matched_pfx in _GENERIC_TABLE_PREFIXES or bool(ent_a and ent_b and len(ent_a) >= 3 and ent_a == ent_b)
        return False
    return bool(ent_a and len(ent_a) >= 4 and ent_a == ent_b)


def _merge_table_pair(cur_t: TableSchemaEntity, ts: TableSchemaEntity, *, static_names: Optional[Set[str]] = None) -> TableSchemaEntity:
    winner, loser = (ts, cur_t) if _table_rank(ts, static_names=static_names) > _table_rank(cur_t, static_names=static_names) else (cur_t, ts)
    ent = (winner.entity_name or "").strip() or (loser.entity_name or "").strip()
    pk = (winner.primary_key or "").strip() or (loser.primary_key or "").strip()
    anchor = max((cur_t.source_anchor or "", ts.source_anchor or ""), key=lambda s: (_anchor_weight(s), len(s.strip()), s.strip()))
    constraints = max((cur_t.constraints or "", ts.constraints or ""), key=lambda s: (len(s.strip()), s.strip()))
    col_by_norm: Dict[str, str] = {}
    for c in [*(cur_t.key_columns or []), *(ts.key_columns or [])]:
        if cs := (c or "").strip():
            ck = cs.lower()
            if ck not in col_by_norm or (len(cs), cs) > (len(col_by_norm[ck]), col_by_norm[ck]):
                col_by_norm[ck] = cs
    pk_l = pk.strip().lower()
    merged_cols = sorted(col_by_norm.values(), key=lambda c: (0 if pk_l and c.lower() == pk_l else 1, c.lower()))
    return winner.model_copy(update={
        "table_name": winner.table_name, "entity_name": ent, "primary_key": pk,
        "key_columns": merged_cols, "constraints": constraints, "source_anchor": anchor,
    })


def deduplicate_tables(tables: Sequence[TableSchemaEntity], *, static_tables: Sequence[TableSchemaEntity] = ()) -> List[TableSchemaEntity]:
    """Static-anchored commutative Union-Find deduplication for `TableSchemaEntity`."""
    valid = [ts for ts in tables if _table_stem_info(ts)[0]]
    n = len(valid)
    if n <= 1:
        return [ts.model_copy(deep=True) for ts in valid]

    static_names: Set[str] = set()
    by_compact: Dict[str, str] = {}
    by_entity: Dict[str, str] = {}
    suffix_cands: Dict[str, Set[str]] = {}
    for st in static_tables:
        tn, is_ascii, ent = _table_stem_info(st)
        if not tn or not is_ascii:
            continue
        static_names.add(tn)
        by_compact.setdefault(tn.replace("_", ""), tn)
        if ent and len(ent) >= 3:
            by_entity.setdefault(ent, tn)
        if "_" in tn and len(suf := tn.split("_", 1)[1]) >= 3:
            suffix_cands.setdefault(suf, set()).add(tn)
    by_suffix = {s: next(iter(cs)) for s, cs in suffix_cands.items() if len(cs) == 1 and s not in static_names}

    def _resolve_anchor(ts: TableSchemaEntity) -> Optional[str]:
        tn, is_ascii, ent = _table_stem_info(ts)
        if not tn:
            return None
        if tn in static_names:
            return tn
        if is_ascii:
            if (cp := tn.replace("_", "")) in by_compact:
                return by_compact[cp]
            if tn in by_suffix:
                return by_suffix[tn]
        return by_entity.get(ent) if (ent and len(ent) >= 3) else None

    anchors = [_resolve_anchor(ts) for ts in valid]
    parent = list(range(n))

    def _find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(n):
        for j in range(i + 1, n):
            if _tables_equivalent(valid[i], valid[j], anchor_a=anchors[i], anchor_b=anchors[j]):
                ri, rj = _find(i), _find(j)
                if ri != rj:
                    parent[rj] = ri

    comps: Dict[int, List[int]] = {}
    for idx in range(n):
        comps.setdefault(_find(idx), []).append(idx)

    def _member_key(ts: TableSchemaEntity) -> Tuple[Any, ...]:
        return (
            _table_rank(ts, static_names=static_names),
            (ts.entity_name or "").strip(), (ts.primary_key or "").strip(),
            (ts.source_anchor or "").strip(), (ts.constraints or "").strip(),
            tuple(sorted(c.strip().lower() for c in (ts.key_columns or []) if c and c.strip())),
        )

    out: List[TableSchemaEntity] = []
    for idxs in sorted(comps.values(), key=lambda ids: min(ids)):
        ordered = sorted((valid[i] for i in idxs), key=_member_key, reverse=True)
        acc = ordered[0].model_copy(deep=True)
        for item in ordered[1:]:
            acc = _merge_table_pair(acc, item, static_names=static_names)
        out.append(acc)
    return out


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


def _hydrate_reduce_appendix(fact_ir: FeatureFactIR, payload: ReducePayload, static_tables: Sequence[TableSchemaEntity]) -> None:
    if payload.permissions:
        if fact_ir.access_control is None:
            fact_ir.access_control = AccessControlSpec(roles_or_permissions=list(payload.permissions))
        else:
            existing = set(fact_ir.access_control.roles_or_permissions)
            fact_ir.access_control.roles_or_permissions.extend(p for p in payload.permissions if p not in existing)
    if payload.all_targets:
        by_ep = {" ".join((c.endpoint or "").split()).upper(): c for c in fact_ir.api_contracts if (c.endpoint or "").strip()}
        for tgt in payload.all_targets:
            ep = tgt.display_endpoint
            ek = " ".join(ep.split()).upper()
            if not ek:
                continue
            gtype = "源码实证" if tgt.matched else "契约推演"
            if ek in by_ep:
                if tgt.matched or not by_ep[ek].grounding_type.strip():
                    by_ep[ek].grounding_type = gtype
            else:
                ac = ApiContractEntity(
                    endpoint=ep,
                    purpose=(f"前端调用 {tgt.source_symbol}" if tgt.source_symbol else "关联业务接口"),
                    grounding_type=gtype,
                )
                by_ep[ek] = ac
                fact_ir.api_contracts.append(ac)
    if static_tables:
        fact_ir.table_schemas = deduplicate_tables(
            [*fact_ir.table_schemas, *static_tables],
            static_tables=static_tables,
        )


def _dedup_raw_buttons(raw_btns: Sequence[Any]) -> List[Dict[str, Any]]:
    dedup_btns: List[Dict[str, Any]] = []
    btn_idx: Dict[str, int] = {}
    for b in raw_btns:
        if not isinstance(b, dict) or not (bname := (b.get("name") or "").strip()):
            continue
        blogic = (b.get("logic") or "").strip()
        bk = re.sub(r"\s+", "", bname).lower()
        if bk not in btn_idx:
            btn_idx[bk] = len(dedup_btns)
            dedup_btns.append({"name": bname, "logic": blogic})
        elif blogic and blogic not in (ex := dedup_btns[btn_idx[bk]]["logic"]):
            dedup_btns[btn_idx[bk]]["logic"] = f"{ex}；{blogic}" if ex else blogic
    return dedup_btns


def _merge_fact_scope_pair(base: FactScopeSpec, extra: FactScopeSpec) -> FactScopeSpec:
    """Merge two FactScopeSpecs sharing the same normalized `scope_name` without losing any fact items."""
    steps = list(base.summary_steps)
    seen_steps = {s.strip() for s in steps if s and s.strip()}
    for st in extra.summary_steps:
        if st and st.strip() and st.strip() not in seen_steps:
            seen_steps.add(st.strip())
            steps.append(st.strip())

    def _merge_by_key(left: Sequence[Any], right: Sequence[Any], key_fn: Callable[[Any], str]) -> List[Any]:
        out = list(left)
        seen = {key_fn(x) for x in out if key_fn(x)}
        for item in right:
            k = key_fn(item)
            if k and k not in seen:
                seen.add(k)
                out.append(item)
        return out

    merged_btns = [
        {"name": b.name, "logic": b.logic}
        for b in (*base.buttons, *extra.buttons)
    ]
    notes_parts = [n.strip() for n in (base.fact_notes, extra.fact_notes) if n and n.strip()]
    merged_notes = notes_parts[0] if len(notes_parts) == 1 else (
        notes_parts[0] if (len(notes_parts) == 2 and notes_parts[1] in notes_parts[0]) else "；".join(notes_parts)
    )
    return base.model_copy(update={
        "scene_type": base.scene_type if (base.scene_type or "").strip().upper() != "FORM" else (extra.scene_type or base.scene_type),
        "actors": base.actors or extra.actors,
        "summary_steps": steps,
        "form_fields": _merge_by_key(base.form_fields, extra.form_fields, lambda x: (x.label or "").strip().lower()),
        "list_columns": _merge_by_key(base.list_columns, extra.list_columns, lambda x: (x.label or "").strip().lower()),
        "filters": _merge_by_key(base.filters, extra.filters, lambda x: (x.label or "").strip().lower()),
        "page_elements": _merge_by_key(base.page_elements, extra.page_elements, lambda x: (x.element or "").strip().lower()),
        "buttons": [ButtonLogicSpec.model_validate(b) for b in _dedup_raw_buttons(merged_btns)],
        "fact_notes": merged_notes,
    })


def run_reduce(task: TaskSpec, dep_results: Dict[str, TaskResult]) -> TaskResult:
    """Execute one 0-LLM `ReduceTask`: materialize verified `FeatureFactIR`, global BR renumber, table dedup, and button conservation."""
    if task.kind != "reduce" or task.reduce is None:
        raise ValueError(f"run_reduce 仅接受 kind='reduce' 任务，收到 {task.kind!r}")
    payload = task.reduce
    ordered_deps = [dep_results[tid] for tid in payload.analyze_task_ids if tid in dep_results]
    if len(ordered_deps) != len(payload.analyze_task_ids) or not ordered_deps:
        return TaskResult(task_id=task.task_id, feature_id=task.feature_id, kind="reduce", input_hash=task.input_hash, passed=False, status="failed", error="缺少前置 AnalyzeTask 产物")
    if any(not d.passed for d in ordered_deps):
        failed_ids = [d.task_id for d in ordered_deps if not d.passed]
        return TaskResult(task_id=task.task_id, feature_id=task.feature_id, kind="reduce", input_hash=task.input_hash, passed=False, status="failed", error=f"前置 AnalyzeTask 未通过: {', '.join(failed_ids)}")

    unit_irs: List[Tuple[TaskResult, FeatureFactIR, CriticReport]] = []
    static_tables: List[TableSchemaEntity] = []
    for dep in ordered_deps:
        art = dep.artifact or {}
        unit_irs.append((
            dep,
            FeatureFactIR.model_validate(art.get("fact_ir") or {}),
            CriticReport.model_validate(art.get("critic") or {"passed": dep.passed, "grounding_score": 1.0}),
        ))
        static_tables.extend(TableSchemaEntity.model_validate(raw_ts) for raw_ts in (art.get("static_table_schemas") or ()))

    merged_rules: List[BusinessRuleEntity] = []
    rule_dedup: Dict[Tuple[str, str], str] = {}
    unit_br_maps: Dict[str, Dict[str, str]] = {}
    all_verdicts: List[Dict[str, Any]] = []

    for dep, u_ir, _ in unit_irs:
        u_map: Dict[str, str] = {}
        old_verdicts = {
            str(v.get("rule_id", "")).strip().upper(): v
            for v in ((u_ir.agent_metadata or {}).get("semantic_verdicts") or ())
            if isinstance(v, dict)
        }
        for r in u_ir.business_rules:
            local_id = (r.rule_id or "").strip().upper()
            dkey = (re.sub(r"\s+", "", (r.code_anchor or "").strip().lower()), re.sub(r"\s+", "", (r.description or "").strip().lower()))
            if dkey[1] and dkey in rule_dedup:
                gid = rule_dedup[dkey]
            else:
                gid = f"BR_{len(merged_rules) + 1:03d}"
                if dkey[1]:
                    rule_dedup[dkey] = gid
                merged_rules.append(r.model_copy(update={"rule_id": gid}))
                if local_id in old_verdicts:
                    vcopy = dict(old_verdicts[local_id])
                    vcopy["rule_id"] = gid
                    all_verdicts.append(vcopy)
            if local_id:
                u_map[local_id] = gid
        unit_br_maps[dep.task_id] = u_map

    merged_scopes: List[FactScopeSpec] = []
    scope_idx_map: Dict[str, int] = {}
    merged_apis: List[ApiContractEntity] = []
    api_idx: Dict[str, int] = {}
    raw_tables: List[TableSchemaEntity] = []
    perms: List[str] = []
    data_scopes: List[str] = []
    shard_views: Dict[str, Dict[str, Any]] = {}

    for dep, u_ir, _ in unit_irs:
        u_map = unit_br_maps[dep.task_id]
        shard_scopes: List[FactScopeSpec] = []
        for sc in u_ir.fact_scopes:
            sc_data = rewrite_br_refs_recursive(sc.model_dump(), u_map)
            raw_btns = sc_data.get("buttons") or []
            if len(raw_btns) >= 2:
                sc_data["buttons"] = _dedup_raw_buttons(raw_btns)
            sc_obj = FactScopeSpec.model_validate(sc_data)
            shard_scopes.append(sc_obj)
            skey = re.sub(r"\s+", "", (sc_obj.scope_name or "").strip()).lower()
            if skey and skey in scope_idx_map:
                merged_scopes[scope_idx_map[skey]] = _merge_fact_scope_pair(merged_scopes[scope_idx_map[skey]], sc_obj)
            else:
                if skey:
                    scope_idx_map[skey] = len(merged_scopes)
                merged_scopes.append(sc_obj)

        for ac in u_ir.api_contracts:
            ek = " ".join((ac.endpoint or "").split()).upper()
            if not ek:
                continue
            if ek in api_idx:
                cur = merged_apis[api_idx[ek]]
                merged_apis[api_idx[ek]] = cur.model_copy(update={
                    "purpose": cur.purpose if len(cur.purpose) >= len(ac.purpose) else ac.purpose,
                    "request_params": cur.request_params if len(cur.request_params) >= len(ac.request_params) else ac.request_params,
                    "response_schema": cur.response_schema if len(cur.response_schema) >= len(ac.response_schema) else ac.response_schema,
                    "error_handling": cur.error_handling if len(cur.error_handling) >= len(ac.error_handling) else ac.error_handling,
                    "grounding_type": "源码实证" if ("源码实证" in (cur.grounding_type, ac.grounding_type)) else (cur.grounding_type or ac.grounding_type),
                })
            else:
                api_idx[ek] = len(merged_apis)
                merged_apis.append(ac.model_copy(deep=True))

        raw_tables.extend(u_ir.table_schemas)
        if u_ir.access_control:
            perms.extend(p for p in u_ir.access_control.roles_or_permissions if p and p not in perms)
            if u_ir.access_control.data_scope and u_ir.access_control.data_scope not in data_scopes:
                data_scopes.append(u_ir.access_control.data_scope)

        gid_set = set(u_map.values())
        art = dep.artifact or {}
        shard_views[dep.task_id] = {
            "fact_ir": FeatureFactIR(
                feature_id=payload.feature_id,
                feature_name=f"{payload.feature_title} — {'/'.join(art.get('scope_titles') or art.get('scope_ids') or [dep.task_id])}",
                menu_path=payload.entry_ref or u_ir.menu_path,
                api_endpoint=u_ir.api_endpoint,
                summary=u_ir.summary,
                fact_scopes=shard_scopes,
                api_contracts=list(u_ir.api_contracts),
                business_rules=[r for r in merged_rules if r.rule_id in gid_set],
            ).model_dump(mode="json"),
            "write_target_count": int(art.get("write_target_count") or 0),
            "mandatory_action_count": int(art.get("mandatory_action_count") or 0),
            "observed_files": list(art.get("observed_files") or ()),
        }

    first_ir = unit_irs[0][1]
    merged_ir = FeatureFactIR(
        feature_id=payload.feature_id,
        feature_name=payload.feature_title or first_ir.feature_name,
        menu_path=payload.entry_ref or first_ir.menu_path,
        api_endpoint=("; ".join(t.display_endpoint for t in payload.all_targets) or first_ir.api_endpoint),
        summary=first_ir.summary,
        fact_scopes=merged_scopes,
        access_control=AccessControlSpec(roles_or_permissions=perms, data_scope="；".join(data_scopes)) if (perms or data_scopes) else None,
        table_schemas=deduplicate_tables(raw_tables, static_tables=static_tables),
        api_contracts=merged_apis,
        business_rules=merged_rules,
    )

    merged_critic = CriticReport(passed=True, grounding_score=1.0)
    total_w = steps_total = explore_total = critic_retries_total = patch_retries_total = llm_calls_total = tokens_total = 0
    weighted_g = 0.0
    sem_ratios: List[Tuple[float, int]] = []
    observed_all: Set[str] = set()
    queried_all: Set[str] = set()
    tools_all: List[str] = []
    applied_all: List[str] = []
    critic_history_all: List[Dict[str, Any]] = []
    lint_by_code: Dict[str, List[str]] = {}
    first_pass_all = True

    for dep, u_ir, u_rep in unit_irs:
        u_map = unit_br_maps[dep.task_id]
        u_meta = u_ir.agent_metadata or {}
        w = max(1, len(u_ir.business_rules))
        total_w += w
        weighted_g += u_rep.grounding_score * w
        if u_meta.get("semantic_verified_ratio") is not None:
            sem_ratios.append((float(u_meta["semantic_verified_ratio"]), w))
        merged_critic.merge([CriticFinding(code=f.code, severity=f.severity, stage=f.stage, message=f"[{dep.task_id}] {f.message}") for f in u_rep.findings])
        for rec in u_meta.get("critic_history") or ():
            if isinstance(rec, dict):
                critic_history_all.append({**rec, "task_id": dep.task_id})
        raw_lint = u_meta.get("rule_lint") or u_rep.rule_lint_summary or {}
        for code, info in (raw_lint.get("by_code") or {}).items() if isinstance(raw_lint, dict) else ():
            if isinstance(info, dict):
                bucket = lint_by_code.setdefault(code, [])
                for raw_rid in info.get("rule_ids") or ():
                    gid = u_map.get(str(raw_rid).strip().upper(), str(raw_rid).strip().upper())
                    if gid and gid not in bucket:
                        bucket.append(gid)
        observed_all.update(u_meta.get("observed_files") or ())
        queried_all.update(u_meta.get("tool_queried_files") or ())
        tools_all.extend(f"[{dep.task_id}] {tc}" for tc in (u_meta.get("tool_calls") or ()))
        applied_all.extend(ar for ar in (u_meta.get("applied_rules") or ()) if ar not in applied_all)
        steps_total += int(u_meta.get("steps_taken") or 0)
        explore_total += int(u_meta.get("explore_steps") or 0)
        critic_retries_total += int(u_meta.get("critic_retries") or 0)
        patch_retries_total += int(u_meta.get("patch_retries") or 0)
        llm_calls_total += int(u_meta.get("llm_calls") or 0)
        tokens_total += int(u_meta.get("total_tokens") or 0)
        first_pass_all = first_pass_all and bool(u_meta.get("critic_first_pass"))

    merged_rule_lint = {
        "total_warnings": sum(len(v) for v in lint_by_code.values()),
        "by_code": {k: {"count": len(v), "rule_ids": v} for k, v in lint_by_code.items()},
    }
    merged_critic.rule_lint_summary = merged_rule_lint
    merged_critic.grounding_score = round(weighted_g / total_w, 4) if total_w else 1.0

    # O(1) whole-feature mandatory UI button conservation assertion directly over v5 TaskAction[]
    if payload.all_mandatory_actions:
        merged_critic.merge(check_missing_ui_buttons(merged_ir, payload.all_mandatory_actions))

    if merged_critic.passed:
        _hydrate_reduce_appendix(merged_ir, payload, static_tables)

    sem_ratio = round(sum(r * w for r, w in sem_ratios) / sum(w for _, w in sem_ratios), 4) if sem_ratios else None
    merged_ir.agent_metadata = {
        "feature_id": payload.feature_id, "analyze_tasks": len(unit_irs), "analyze_task_ids": list(payload.analyze_task_ids),
        "steps_taken": steps_total, "explore_steps": explore_total, "critic_retries": critic_retries_total,
        "patch_retries": patch_retries_total, "llm_calls": llm_calls_total, "total_tokens": tokens_total,
        "tool_calls": tools_all, "tool_calls_count": len(tools_all), "tool_queried_files": sorted(queried_all),
        "observed_files": sorted(observed_all), "critic_passed": merged_critic.passed,
        "critic_gate_version": merged_critic.gate_version, "critic_first_pass": first_pass_all,
        "critic_history": critic_history_all, "grounding_score": merged_critic.grounding_score,
        "semantic_critic_mode": first_ir.agent_metadata.get("semantic_critic_mode", "strict"),
        "semantic_verified_ratio": sem_ratio, "semantic_verdicts": all_verdicts,
        "critic_issues": list(merged_critic.issues), "critic_warnings": list(merged_critic.warnings),
        "rule_lint": merged_rule_lint, "applied_rules": applied_all,
    }
    warm_br_aligned = bool(
        len(ordered_deps) == 1
        and all(k == v for k, v in unit_br_maps[ordered_deps[0].task_id].items())
    )
    warm_msgs = ordered_deps[0].warm_messages if (merged_critic.passed and len(ordered_deps) == 1 and warm_br_aligned) else None
    return TaskResult(
        task_id=task.task_id, feature_id=task.feature_id, kind="reduce", input_hash=task.input_hash,
        passed=bool(merged_critic.passed), status="passed" if merged_critic.passed else "failed",
        error=("; ".join(merged_critic.issues[:3]) if not merged_critic.passed else ""),
        artifact={
            "fact_ir": merged_ir.model_dump(mode="json"),
            "critic": merged_critic.model_dump(mode="json"),
            "unit_br_maps": unit_br_maps,
            "shard_views": shard_views,
            "mandatory_actions": [a.model_dump(mode="json") for a in payload.all_mandatory_actions],
            "warm_br_aligned": warm_br_aligned,
        },
        metrics={
            "analyze_tasks": len(unit_irs), "rules_total": len(merged_rules),
            "fact_scopes_total": len(merged_scopes), "tables_total": len(merged_ir.table_schemas),
            "grounding_score": merged_critic.grounding_score,
        },
        warm_messages=warm_msgs,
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


def assemble_final_feature_asset(
    plan: FeatureDagPlan,
    results: Dict[str, TaskResult],
) -> Tuple[FeatureAsset, Optional[FeatureFactIR], CriticReport]:
    """0-LLM final assembly: `RenderSrsTask` body + `ReduceTask` FeatureFactIR appendices + `TestCaseTask[]`."""
    reduce_res = results.get(plan.reduce_task.task_id)
    if reduce_res is None or not (reduce_res.artifact or {}).get("fact_ir"):
        failed_msgs = [
            f"{t.task_id}: {results[t.task_id].error or results[t.task_id].status}"
            for t in plan.all_tasks()
            if t.task_id in results and not results[t.task_id].passed
        ]
        err = "; ".join(failed_msgs) or f"Feature `{plan.feature_id}` 未完成 ReduceTask"
        empty = FeatureAsset(feature_name=plan.title)
        rep = CriticReport(passed=False, issues=[err], findings=[CriticFinding(code="TASK_DAG_FAILED", message=err)], grounding_score=0.0)
        empty.agent_metadata = {"feature_id": plan.feature_id, "critic_passed": False, "critic_issues": [err]}
        return empty, None, rep

    fact_ir = FeatureFactIR.model_validate(reduce_res.artifact["fact_ir"])
    critic = CriticReport.model_validate(reduce_res.artifact.get("critic") or {"passed": reduce_res.passed, "grounding_score": 1.0})

    # Physically isolate verified Fact IR appendices (A/B) from downstream target renderers
    asset = FeatureAsset(
        feature_name=fact_ir.feature_name,
        menu_path=fact_ir.menu_path,
        api_endpoint=fact_ir.api_endpoint,
        summary=fact_ir.summary,
        access_control=fact_ir.access_control.model_copy(deep=True) if fact_ir.access_control else None,
        table_schemas=[ts.model_copy(deep=True) for ts in fact_ir.table_schemas],
        api_contracts=[ac.model_copy(deep=True) for ac in fact_ir.api_contracts],
        business_rules=[br.model_copy(deep=True) for br in fact_ir.business_rules],
        agent_metadata=dict(fact_ir.agent_metadata or {}),
    )

    render_res = results.get(plan.render_srs_task.task_id)
    if render_res is None:
        critic.merge([CriticFinding(code="RENDER_SRS_MISSING", stage="STAGE2_RENDER_SRS", message=f"缺少 SRS 编译任务 `{plan.render_srs_task.task_id}` 结果")])
    else:
        r_art = render_res.artifact or {}
        for raw_f in r_art.get("findings") or ():
            critic.merge([CriticFinding.model_validate(raw_f)])
        if not render_res.passed and not (r_art.get("findings") or ()):
            critic.merge([CriticFinding(code="RENDER_SRS_FAILED", stage="STAGE2_RENDER_SRS", message=render_res.error or f"SRS 编译任务 `{plan.render_srs_task.task_id}` 失败")])
        if (r_sum := (r_art.get("summary") or "").strip()):
            asset.summary = r_sum
        asset.sub_use_cases = [SubUseCaseSpec.model_validate(u) for u in (r_art.get("sub_use_cases") or ())]
        r_metrics = render_res.metrics or {}
        asset.agent_metadata["render_srs_llm_calls"] = int(r_metrics.get("llm_calls") or 0)
        asset.agent_metadata["render_srs_tokens"] = int(r_metrics.get("total_tokens") or 0)

    valid_global_ids = {r.rule_id.upper() for r in asset.business_rules if r.rule_id}
    merged_tcs: List[TestCaseEntity] = []
    seen_keys: Set[Tuple[str, Tuple[str, ...], str]] = set()
    shared_prefix_any = False

    for tc_task in plan.testcase_tasks:
        tc_res = results.get(tc_task.task_id)
        if tc_res is None:
            critic.merge([CriticFinding(code="STAGE2_MISSING", stage="STAGE2_CASES", message=f"缺少用例任务 `{tc_task.task_id}` 结果")])
            continue
        art = tc_res.artifact or {}
        shared_prefix_any = shared_prefix_any or bool(art.get("shared_prefix"))
        for raw_f in art.get("findings") or ():
            critic.merge([CriticFinding.model_validate(raw_f)])
        if not tc_res.passed and not (art.get("findings") or ()):
            critic.merge([CriticFinding(code="STAGE2_FAILED", stage="STAGE2_CASES", message=tc_res.error or f"用例任务 `{tc_task.task_id}` 失败")])
        for raw_tc in art.get("test_cases") or ():
            tc = TestCaseEntity.model_validate(raw_tc)
            refs = list(dict.fromkeys(r.strip().upper() for r in (tc.related_rules or []) if r and r.strip().upper() in valid_global_ids))
            title_l = (tc.title or "").strip().lower()
            tkey = (title_l, tuple(sorted(refs)), "") if refs else (title_l, (), re.sub(r"\s+", "", (tc.input_and_steps or "").strip().lower())[:120])
            if tkey in seen_keys:
                continue
            seen_keys.add(tkey)
            merged_tcs.append(tc.model_copy(update={"case_id": f"TC_{len(merged_tcs) + 1:03d}", "related_rules": refs}))

    if plan.testcase_tasks:
        asset.test_cases = merged_tcs
        covered = {str(r).strip().upper() for tc in merged_tcs for r in (tc.related_rules or [])} & valid_global_ids
        asset.agent_metadata["test_case_rule_coverage"] = round(len(covered) / len(valid_global_ids), 4) if valid_global_ids else None
        asset.agent_metadata["stage2_shared_prefix"] = shared_prefix_any

    asset.agent_metadata["critic_passed"] = critic.passed
    asset.agent_metadata["critic_issues"] = list(critic.issues)
    asset.agent_metadata["critic_warnings"] = list(critic.warnings)
    return asset, (fact_ir if reduce_res.passed else None), critic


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
    "assemble_final_feature_asset",
    "build_task_executor",
    "compute_case_budget",
    "deduplicate_tables",
    "rewrite_br_refs",
    "rewrite_br_refs_recursive",
    "run_analyze",
    "run_reduce",
    "run_render_srs",
    "run_testcase",
]
