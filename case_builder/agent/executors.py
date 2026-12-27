"""Unified v5 Task-First execution kernel: stateless `run_analyze`, `run_reduce`, and `run_testcase`."""
from __future__ import annotations

import logging
import os
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from ..budget import ModelBudgetProfile, est_messages_tokens, est_tokens
from ..context.rules import format_rules_prompt, load_rules, match_rules
from ..context_loader import LoadedTaskContext, TaskContextLoader
from ..entities import (
    AccessControlSpec,
    ApiContractEntity,
    BusinessRuleEntity,
    FeatureAsset,
    FeaturePatchOutput,
    FeaturePatchWithFlowchartOutput,
    SrsDraftOutput,
    SrsDraftWithFlowchartOutput,
    Stage2TestCasesOutput,
    SubUseCaseSpec,
    TableSchemaEntity,
    TestCaseEntity,
    apply_feature_patch,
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
from ..workspace import BackendSlice, GraphStore, PathNormalizer, RepoIndex
from .critic import CriticFinding, CriticReport, check_missing_ui_buttons, run_rule_lint
from .gate import VerificationGate, apply_verification_tiers
from .ledger import SourceLedger
from .loop import AgentLoop, GateResult, extract_turn_tokens
from .prompts import (
    SRS_TRUNCATION_RETRY_PROMPT,
    build_srs_system_prompt,
    render_stage2_prompt,
    render_task_stage1_user_prompt,
    serialize_srs_for_stage2,
)
from .tools import LocalCodeGraphToolkit

logger = logging.getLogger(__name__)

_BR_ID_RE = re.compile(r"\bBR_\d+\b", re.IGNORECASE)
_GENERIC_TABLE_PREFIXES = frozenset({"t", "tb", "tbl", "sys"})
_STAGE2_SYSTEM_PROMPT = "你是资深 QA 测试架构师，请基于已核实的 SRS 需求规格与业务规则输出结构化测试用例 JSON。"


# ---------------------------------------------------------------------------
# Duck-typed verification views (zero dependency on legacy context/frontend models)
# ---------------------------------------------------------------------------

@dataclass
class _EntryView:
    entry_title: str
    route_path: str
    component_path: str
    meta: Dict[str, Any] = field(default_factory=dict)


@dataclass
class _ActionView:
    name: str
    status: str = "active"
    origin: str = "local"
    trigger_condition: str = ""
    api_ref: str = ""
    source_file: str = ""
    source_line: int = 0
    container: str = ""
    widget_tag: str = ""
    permission: str = ""
    handler: str = ""


@dataclass
class _NetworkView:
    method: str
    path: str
    callee_name: str = ""
    api_file: str = ""
    source_line: int = 0


@dataclass
class _UIRulesView:
    actions: List[_ActionView] = field(default_factory=list)
    permissions: List[str] = field(default_factory=list)


@dataclass
class _TaskGateView:
    entry: _EntryView
    ui_rules: _UIRulesView
    assigned_action_specs: List[_ActionView] = field(default_factory=list)
    network_calls: List[_NetworkView] = field(default_factory=list)
    backend_slices: List[BackendSlice] = field(default_factory=list)
    anomalies: List[Any] = field(default_factory=list)
    unresolved_dict_codes: List[str] = field(default_factory=list)
    known_roles: List[str] = field(default_factory=list)
    source_corpus: str = ""
    supplemental_context: str = ""
    route_normalizer: Optional[PathNormalizer] = None


def _to_action_view(act: TaskAction) -> _ActionView:
    return _ActionView(
        name=act.name, status=act.status, origin=act.origin, trigger_condition=act.trigger_condition,
        api_ref=act.api_ref, source_file=act.file, source_line=act.line,
        container=act.position, widget_tag=act.widget_tag, permission=act.permission, handler=act.handler,
    )


def _build_analyze_gate_view(
    payload: AnalyzePayload,
    loaded_ctx: LoadedTaskContext,
    *,
    normalizer: PathNormalizer,
    dict_catalog: Optional[Any] = None,
) -> _TaskGateView:
    mandatory_views = [_to_action_view(a) for a in payload.mandatory_actions]
    commented_views = [_to_action_view(a) for a in payload.commented_actions]
    unresolved_dicts = [
        dc for dc in payload.dict_codes
        if dict_catalog is None or not (dict_catalog.get(dc) and dict_catalog.get(dc).items)
    ]
    net_views = [
        _NetworkView(method=t.method, path=t.path, callee_name=t.source_symbol, api_file=t.source_file, source_line=t.source_line)
        for t in payload.targets
    ]
    return _TaskGateView(
        entry=_EntryView(
            entry_title=payload.feature_title,
            route_path=payload.entry_ref,
            component_path=payload.primary_file or (payload.files[0].path if payload.files else ""),
        ),
        ui_rules=_UIRulesView(actions=[*mandatory_views, *commented_views], permissions=list(payload.permissions)),
        assigned_action_specs=mandatory_views,
        network_calls=net_views,
        backend_slices=list(loaded_ctx.slices),
        unresolved_dict_codes=unresolved_dicts,
        source_corpus=f"{loaded_ctx.frontend_text}\n\n{loaded_ctx.backend_text}",
        route_normalizer=normalizer,
    )


def _build_reduce_gate_view(payload: ReducePayload, *, normalizer: Optional[PathNormalizer] = None) -> _TaskGateView:
    act_views = [_to_action_view(a) for a in payload.all_mandatory_actions]
    return _TaskGateView(
        entry=_EntryView(entry_title=payload.feature_title, route_path=payload.entry_ref, component_path=payload.primary_file),
        ui_rules=_UIRulesView(actions=act_views, permissions=list(payload.permissions)),
        assigned_action_specs=act_views,
        route_normalizer=normalizer or PathNormalizer(),
    )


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


def compute_case_budget(asset: FeatureAsset, scope_actions: int = 0, write_endpoints: int = 0) -> Tuple[int, int]:
    """Unified elastic test-case quota scaled by sub-use-cases, UI buttons, business rules, and write targets."""
    uc_cnt = len(asset.sub_use_cases)
    btn_cnt = max(max(0, int(scope_actions)), sum(len(uc.buttons or ()) for uc in asset.sub_use_cases))
    rule_cnt = len(asset.business_rules)
    writes = max(0, int(write_endpoints))
    floor_min = max(3, min(16, max(uc_cnt, (btn_cnt + 1) // 2 + writes)))
    elastic_max = max(floor_min + 2, min(28, max(btn_cnt + writes + 2, (rule_cnt + 1) // 2 + uc_cnt + 2)))
    return floor_min, elastic_max


def _hydrate_entry_defaults(asset: FeatureAsset, payload: AnalyzePayload) -> FeatureAsset:
    if not (asset.feature_name or "").strip():
        asset.feature_name = payload.feature_title or payload.feature_id
    if not (asset.menu_path or "").strip():
        asset.menu_path = payload.entry_ref or payload.feature_title
    if not (asset.api_endpoint or "").strip():
        asset.api_endpoint = (
            asset.api_contracts[0].endpoint if asset.api_contracts
            else ("; ".join(t.display_endpoint for t in payload.targets[:6]) if payload.targets else (payload.entry_ref or ""))
        )
    return asset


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

    def effective_normalizer(self) -> PathNormalizer:
        return self.normalizer or PathNormalizer()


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

        loaded_rules = load_rules(runtime.project_root, include_user=runtime.include_user_rules)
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
        system_prompt = build_srs_system_prompt(include_flowchart=runtime.include_flowchart)
        draft_schema = SrsDraftWithFlowchartOutput if runtime.include_flowchart else SrsDraftOutput
        patch_schema = FeaturePatchWithFlowchartOutput if runtime.include_flowchart else FeaturePatchOutput

        tracker = _TaskTokenTracker()
        tracked_main = _TrackedProvider(runtime.provider, tracker)
        tracked_ver = _TrackedProvider(runtime.verifier_provider or runtime.provider, tracker)

        gate = VerificationGate(
            tracked_ver, semantic_critic=runtime.semantic_critic,
            include_user_rules=runtime.include_user_rules, loaded_rules=loaded_rules,
            budget_profile=runtime.budget_profile,
        )
        gate_view = _build_analyze_gate_view(
            payload, loaded_ctx, normalizer=runtime.effective_normalizer(), dict_catalog=runtime.dict_catalog,
        )
        state: Dict[str, Any] = {
            "asset": None, "sem": None, "changed_rules": None, "body_changed": True,
            "from_patch": False, "patch_retries": 0,
        }

        def patch_merger(prev_draft: SrsDraftOutput, patch_obj: FeaturePatchOutput) -> SrsDraftOutput:
            base_asset: FeatureAsset = state["asset"] or _hydrate_entry_defaults(prev_draft.to_feature_asset(), payload)
            merged, changed_rules, body_changed = apply_feature_patch(base_asset, patch_obj)
            has_unconsumed = bool(state["from_patch"] and state["changed_rules"] is not None)
            state["asset"] = merged
            state["changed_rules"] = (state["changed_rules"] | changed_rules) if has_unconsumed else set(changed_rules)
            state["body_changed"] = bool((state["body_changed"] if has_unconsumed else False) or body_changed)
            state["from_patch"] = True
            state["patch_retries"] += 1
            return draft_schema.model_validate(merged.model_dump())

        def loop_gate(draft_obj: SrsDraftOutput, turn_no: int) -> GateResult:
            from_patch = bool(state["from_patch"])
            state["from_patch"] = False
            if from_patch and state["asset"] is not None:
                asset = state["asset"]
            else:
                asset = _hydrate_entry_defaults(draft_obj.to_feature_asset(), payload)
                state["asset"] = asset
                state["sem"] = None
                state["changed_rules"] = None
                state["body_changed"] = True
            gate_res, active_sem = gate.evaluate_srs(
                asset, gate_view, ledger, turn_no=turn_no,
                previous_sem=state["sem"], changed_rule_ids=state["changed_rules"],
                recheck_body=bool(state["body_changed"]), is_unit_scope=True, loaded_rules=loaded_rules,
            )
            state["sem"] = active_sem
            return gate_res

        loop = AgentLoop(
            tracked_main, toolkit.build_registry(), draft_schema, loop_gate,
            explore_turns=eff_explore, repair_turns=eff_repair, format_retries=eff_format,
            budget_profile=runtime.budget_profile, token_usage_fn=tracker.total_tokens,
            start_with_tools=start_with_tools, patch_schema=patch_schema, patch_merger=patch_merger,
            can_use_patch=lambda _out: bool(state["asset"] and state["asset"].business_rules),
            is_empty_output=lambda out: not getattr(out, "sub_use_cases", None) and not getattr(out, "business_rules", None),
            truncation_retry_prompt=SRS_TRUNCATION_RETRY_PROMPT,
        )
        loop_res = loop.run(system_prompt, init_prompt)

        if state["asset"] is not None:
            asset = state["asset"]
        elif loop_res.output is not None:
            asset = _hydrate_entry_defaults(loop_res.output.to_feature_asset(), payload)  # type: ignore[union-attr]
        else:
            asset = _hydrate_entry_defaults(FeatureAsset(), payload)

        critic: CriticReport = (
            loop_res.gate_result.payload
            if (loop_res.gate_result and isinstance(loop_res.gate_result.payload, CriticReport))
            else CriticReport(passed=False, issues=[loop_res.error_message or "未产出通过门禁的草稿"])
        )
        if loop_res.aborted_reason:
            critic.merge([CriticFinding(code=loop_res.aborted_reason, message=loop_res.error_message or loop_res.aborted_reason)])

        apply_verification_tiers(asset, state["sem"])
        lint_summary = run_rule_lint(asset, ledger)
        critic.rule_lint_summary = lint_summary
        sem = state["sem"]
        observed_files = sorted(ledger.get_observed_files())

        asset.agent_metadata = {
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
                "asset": asset.model_dump(mode="json"), "critic": critic.model_dump(mode="json"),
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


def _hydrate_reduce_appendix(asset: FeatureAsset, payload: ReducePayload, static_tables: Sequence[TableSchemaEntity]) -> None:
    if payload.permissions:
        if asset.access_control is None:
            asset.access_control = AccessControlSpec(roles_or_permissions=list(payload.permissions))
        else:
            existing = set(asset.access_control.roles_or_permissions)
            asset.access_control.roles_or_permissions.extend(p for p in payload.permissions if p not in existing)
    if payload.all_targets:
        by_ep = {" ".join((c.endpoint or "").split()).upper(): c for c in asset.api_contracts if (c.endpoint or "").strip()}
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
                asset.api_contracts.append(ac)
    if static_tables:
        by_tbl = {_table_stem_info(t)[0]: t for t in asset.table_schemas if _table_stem_info(t)[0]}
        for st in static_tables:
            tk = _table_stem_info(st)[0]
            if not tk:
                continue
            if tk in by_tbl:
                cur = by_tbl[tk]
                cur.entity_name = cur.entity_name or st.entity_name
                cur.primary_key = cur.primary_key or st.primary_key
                cur.key_columns = cur.key_columns or list(st.key_columns)
                cur.source_anchor = cur.source_anchor or st.source_anchor
            else:
                copy_st = st.model_copy(deep=True)
                by_tbl[tk] = copy_st
                asset.table_schemas.append(copy_st)


def run_reduce(task: TaskSpec, dep_results: Dict[str, TaskResult]) -> TaskResult:
    """Execute one 0-LLM `ReduceTask`: global BR renumber, static-anchored table dedup, hydration, and O(1) button conservation."""
    if task.kind != "reduce" or task.reduce is None:
        raise ValueError(f"run_reduce 仅接受 kind='reduce' 任务，收到 {task.kind!r}")
    payload = task.reduce
    ordered_deps = [dep_results[tid] for tid in payload.analyze_task_ids if tid in dep_results]
    if len(ordered_deps) != len(payload.analyze_task_ids) or not ordered_deps:
        return TaskResult(task_id=task.task_id, feature_id=task.feature_id, kind="reduce", input_hash=task.input_hash, passed=False, status="failed", error="缺少前置 AnalyzeTask 产物")
    if any(not d.passed for d in ordered_deps):
        failed_ids = [d.task_id for d in ordered_deps if not d.passed]
        return TaskResult(task_id=task.task_id, feature_id=task.feature_id, kind="reduce", input_hash=task.input_hash, passed=False, status="failed", error=f"前置 AnalyzeTask 未通过: {', '.join(failed_ids)}")

    unit_assets: List[Tuple[TaskResult, FeatureAsset, CriticReport]] = []
    static_tables: List[TableSchemaEntity] = []
    for dep in ordered_deps:
        art = dep.artifact or {}
        unit_assets.append((dep, FeatureAsset.model_validate(art.get("asset") or {}), CriticReport.model_validate(art.get("critic") or {"passed": dep.passed, "grounding_score": 1.0})))
        static_tables.extend(TableSchemaEntity.model_validate(raw_ts) for raw_ts in (art.get("static_table_schemas") or ()))

    merged_rules: List[BusinessRuleEntity] = []
    rule_dedup: Dict[Tuple[str, str], str] = {}
    unit_br_maps: Dict[str, Dict[str, str]] = {}
    all_verdicts: List[Dict[str, Any]] = []

    for dep, u_asset, _ in unit_assets:
        u_map: Dict[str, str] = {}
        old_verdicts = {
            str(v.get("rule_id", "")).strip().upper(): v
            for v in ((u_asset.agent_metadata or {}).get("semantic_verdicts") or ())
            if isinstance(v, dict)
        }
        for r in u_asset.business_rules:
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

    merged_ucs: List[SubUseCaseSpec] = []
    merged_apis: List[ApiContractEntity] = []
    api_idx: Dict[str, int] = {}
    raw_tables: List[TableSchemaEntity] = []
    perms: List[str] = []
    data_scopes: List[str] = []
    shard_views: Dict[str, Dict[str, Any]] = {}

    for dep, u_asset, _ in unit_assets:
        u_map = unit_br_maps[dep.task_id]
        shard_ucs: List[SubUseCaseSpec] = []
        for uc in u_asset.sub_use_cases:
            uc_data = rewrite_br_refs_recursive(uc.model_dump(), u_map)
            raw_btns = uc_data.get("buttons") or []
            if len(raw_btns) >= 2:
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
                uc_data["buttons"] = dedup_btns
            uc_obj = SubUseCaseSpec.model_validate(uc_data)
            merged_ucs.append(uc_obj)
            shard_ucs.append(uc_obj)

        for ac in u_asset.api_contracts:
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

        raw_tables.extend(u_asset.table_schemas)
        if u_asset.access_control:
            perms.extend(p for p in u_asset.access_control.roles_or_permissions if p and p not in perms)
            if u_asset.access_control.data_scope and u_asset.access_control.data_scope not in data_scopes:
                data_scopes.append(u_asset.access_control.data_scope)

        gid_set = set(u_map.values())
        art = dep.artifact or {}
        shard_views[dep.task_id] = {
            "asset": FeatureAsset(
                feature_name=f"{payload.feature_title} — {'/'.join(art.get('scope_titles') or art.get('scope_ids') or [dep.task_id])}",
                menu_path=payload.entry_ref or u_asset.menu_path,
                api_endpoint=u_asset.api_endpoint,
                summary=u_asset.summary,
                sub_use_cases=shard_ucs,
                api_contracts=list(u_asset.api_contracts),
                business_rules=[r for r in merged_rules if r.rule_id in gid_set],
            ).model_dump(mode="json"),
            "write_target_count": int(art.get("write_target_count") or 0),
            "mandatory_action_count": int(art.get("mandatory_action_count") or 0),
            "observed_files": list(art.get("observed_files") or ()),
        }

    first_asset = unit_assets[0][1]
    merged_asset = FeatureAsset(
        feature_name=payload.feature_title or first_asset.feature_name,
        menu_path=payload.entry_ref or first_asset.menu_path,
        api_endpoint=("; ".join(t.display_endpoint for t in payload.all_targets) or first_asset.api_endpoint),
        summary=first_asset.summary,
        sub_use_cases=merged_ucs,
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

    for dep, u_asset, u_rep in unit_assets:
        u_map = unit_br_maps[dep.task_id]
        u_meta = u_asset.agent_metadata or {}
        w = max(1, len(u_asset.business_rules))
        total_w += w
        weighted_g += u_rep.grounding_score * w
        if u_meta.get("semantic_verified_ratio") is not None:
            sem_ratios.append((float(u_meta["semantic_verified_ratio"]), w))
        merged_critic.merge([CriticFinding(code=f.code, severity=f.severity, stage=f.stage, message=f"[{dep.task_id}] {f.message}") for f in u_rep.findings])
        for rec in u_meta.get("critic_history") or ():
            if isinstance(rec, dict):
                critic_history_all.append({**rec, "task_id": dep.task_id})
        for code, info in ((u_meta.get("rule_lint") or u_rep.rule_lint_summary or {}).get("by_code") or {}).items():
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

    # O(1) whole-feature mandatory UI button conservation assertion
    if payload.all_mandatory_actions:
        merged_critic.merge(check_missing_ui_buttons(merged_asset, _build_reduce_gate_view(payload)))

    if merged_critic.passed:
        _hydrate_reduce_appendix(merged_asset, payload, static_tables)

    sem_ratio = round(sum(r * w for r, w in sem_ratios) / sum(w for _, w in sem_ratios), 4) if sem_ratios else None
    merged_asset.agent_metadata = {
        "feature_id": payload.feature_id, "analyze_tasks": len(unit_assets), "analyze_task_ids": list(payload.analyze_task_ids),
        "steps_taken": steps_total, "explore_steps": explore_total, "critic_retries": critic_retries_total,
        "patch_retries": patch_retries_total, "llm_calls": llm_calls_total, "total_tokens": tokens_total,
        "tool_calls": tools_all, "tool_calls_count": len(tools_all), "tool_queried_files": sorted(queried_all),
        "observed_files": sorted(observed_all), "critic_passed": merged_critic.passed,
        "critic_gate_version": merged_critic.gate_version, "critic_first_pass": first_pass_all,
        "critic_history": critic_history_all, "grounding_score": merged_critic.grounding_score,
        "semantic_critic_mode": first_asset.agent_metadata.get("semantic_critic_mode", "strict"),
        "semantic_verified_ratio": sem_ratio, "semantic_verdicts": all_verdicts,
        "critic_issues": list(merged_critic.issues), "critic_warnings": list(merged_critic.warnings),
        "rule_lint": merged_rule_lint, "applied_rules": applied_all,
    }
    warm_msgs = ordered_deps[0].warm_messages if (merged_critic.passed and len(ordered_deps) == 1) else None
    return TaskResult(
        task_id=task.task_id, feature_id=task.feature_id, kind="reduce", input_hash=task.input_hash,
        passed=bool(merged_critic.passed), status="passed" if merged_critic.passed else "failed",
        error=("; ".join(merged_critic.issues[:3]) if not merged_critic.passed else ""),
        artifact={"asset": merged_asset.model_dump(mode="json"), "critic": merged_critic.model_dump(mode="json"), "unit_br_maps": unit_br_maps, "shard_views": shard_views},
        metrics={"analyze_tasks": len(unit_assets), "rules_total": len(merged_rules), "sub_use_cases_total": len(merged_ucs), "tables_total": len(merged_asset.table_schemas), "grounding_score": merged_critic.grounding_score},
        warm_messages=warm_msgs,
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
    full_srs = FeatureAsset.model_validate(art.get("asset") or {})
    shard_info = (art.get("shard_views") or {}).get(payload.analyze_task_id) or {}
    view_asset = FeatureAsset.model_validate(shard_info["asset"]) if (payload.total_shards > 1 and shard_info.get("asset")) else full_srs
    min_c, max_c = compute_case_budget(view_asset, scope_actions=int(shard_info.get("mandatory_action_count") or 0), write_endpoints=int(shard_info.get("write_target_count") or 0))
    scope_label = " / ".join(payload.scope_titles or payload.scope_ids) if payload.total_shards > 1 else ""
    s2_prompt = render_stage2_prompt(min_c, max_c, unit_scope=scope_label)

    warm = reduce_res.warm_messages
    used_warm = bool(payload.total_shards == 1 and warm and est_messages_tokens(warm) <= runtime.budget_profile.stage2_prefix_cache_tokens)
    s2_msgs: List[Dict[str, Any]] = (
        [*warm, {"role": "user", "content": s2_prompt}]
        if (used_warm and warm is not None)
        else [
            {"role": "system", "content": _STAGE2_SYSTEM_PROMPT},
            {"role": "user", "content": f"### [已核实 SRS 规格]\n{serialize_srs_for_stage2(view_asset)}\n\n{s2_prompt}"},
        ]
    )

    ledger = SourceLedger(runtime.project_root, runtime.client_root, repo_index=runtime.effective_repo_index(), graph_store=runtime.graph_store)
    for obs_f in shard_info.get("observed_files") or (full_srs.agent_metadata or {}).get("observed_files") or ():
        ledger.register(obs_f, origin="initial")
    tc_gate_view = _TaskGateView(
        entry=_EntryView(entry_title=full_srs.feature_name, route_path=full_srs.menu_path, component_path=""),
        ui_rules=_UIRulesView(),
        route_normalizer=runtime.effective_normalizer(),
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
                    turn = tracked_prov.chat_turn(s2_msgs, temperature=0.2, reasoning_effort=effort, response_schema=Stage2TestCasesOutput)
                if turn.truncated:
                    effort = "none"
                    raise ValueError("Stage2 输出截断")
                if not isinstance(turn.parsed_dict, dict):
                    raise ValueError("Stage2 输出非合法 JSON")
                parsed_cases = list(Stage2TestCasesOutput.model_validate(turn.parsed_dict).test_cases)
                s2_issues = VerificationGate.evaluate_cases(full_srs.model_copy(update={"test_cases": parsed_cases}), tc_gate_view, ledger)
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


def assemble_final_feature_asset(plan: FeatureDagPlan, results: Dict[str, TaskResult]) -> Tuple[FeatureAsset, CriticReport]:
    """0-LLM final assembly combining `ReduceTask` SRS and all `TestCaseTask` shards with global `TC_001..TC_nnn`."""
    reduce_res = results.get(plan.reduce_task.task_id)
    if reduce_res is None or not (reduce_res.artifact or {}).get("asset"):
        failed_msgs = [
            f"{t.task_id}: {results[t.task_id].error or results[t.task_id].status}"
            for t in plan.all_tasks()
            if t.task_id in results and not results[t.task_id].passed
        ]
        err = "; ".join(failed_msgs) or f"Feature `{plan.feature_id}` 未完成 ReduceTask"
        empty = FeatureAsset(feature_name=plan.title)
        rep = CriticReport(passed=False, issues=[err], findings=[CriticFinding(code="TASK_DAG_FAILED", message=err)], grounding_score=0.0)
        empty.agent_metadata = {"feature_id": plan.feature_id, "critic_passed": False, "critic_issues": [err]}
        return empty, rep

    asset = FeatureAsset.model_validate(reduce_res.artifact["asset"])
    critic = CriticReport.model_validate(reduce_res.artifact.get("critic") or {"passed": reduce_res.passed, "grounding_score": 1.0})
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
    return asset, critic


def build_task_executor(runtime: TaskExecutionRuntime) -> Callable[[TaskSpec, Dict[str, TaskResult]], TaskResult]:
    """Create the single stateless `TaskExecutorFn` callback consumed by `TaskScheduler.run()`."""

    def _execute(task: TaskSpec, dep_results: Dict[str, TaskResult]) -> TaskResult:
        if task.kind == "analyze":
            return run_analyze(task, runtime)
        if task.kind == "reduce":
            return run_reduce(task, dep_results)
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
    "run_testcase",
]
