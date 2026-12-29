"""Deterministic 0-LLM reduction and final asset assembly for v5 Task-First DAGs."""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from ..entities import (
    AccessControlSpec,
    ApiContractEntity,
    BusinessRuleEntity,
    ButtonLogicSpec,
    FactScopeSpec,
    FeatureAsset,
    FeatureFactIR,
    SubUseCaseSpec,
    TableSchemaEntity,
    TestCaseEntity,
)
from ..tasks import FeatureDagPlan, ReducePayload, TaskResult, TaskSpec
from .critic import CriticFinding, CriticReport, check_missing_ui_buttons

_BR_ID_RE = re.compile(r"(?<![A-Za-z0-9_])BR_\d+(?![A-Za-z0-9_])", re.IGNORECASE)
_GENERIC_TABLE_PREFIXES = frozenset({"t", "tb", "tbl", "sys"})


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
            return None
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
    unit_gids: Dict[str, Set[str]] = {}
    all_verdicts: List[Dict[str, Any]] = []

    for dep, u_ir, _ in unit_irs:
        u_map: Dict[str, str] = {}
        u_gids: Set[str] = set()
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
            u_gids.add(gid)
            if local_id:
                u_map[local_id] = gid
        unit_br_maps[dep.task_id] = u_map
        unit_gids[dep.task_id] = u_gids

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

        gid_set = unit_gids[dep.task_id]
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


__all__ = [
    "assemble_final_feature_asset",
    "deduplicate_tables",
    "rewrite_br_refs",
    "rewrite_br_refs_recursive",
    "run_reduce",
]
