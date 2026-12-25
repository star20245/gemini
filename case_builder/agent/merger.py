"""Deterministic S4 asset merger: collision-free BR/TC renumbering, static-anchored table dedup, and critic aggregation."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ..context.formatter import SliceFormatter
from ..context.models import PageFacts
from ..context.progressive import action_identity_key, build_action_index
from ..entities import (
    AccessControlSpec,
    ApiContractEntity,
    BehaviorUnitPlan,
    ButtonLogicSpec,
    BusinessRuleEntity,
    FeatureAsset,
    PageBehaviorPlan,
    SubUseCaseSpec,
    TableSchemaEntity,
    TestCaseEntity,
)
from ..workspace import PathNormalizer
from .critic import CriticFinding, CriticReport, check_missing_ui_buttons

_BR_ID_RE = re.compile(r"\bBR_\d+\b", re.IGNORECASE)


class AssetMerger:
    """0-LLM deterministic merger for parallel Behavior Unit assets."""

    GENERIC_TABLE_PREFIXES = frozenset({"t", "tb", "tbl", "sys"})

    @staticmethod
    def rewrite_br_refs(text: str, id_map: Dict[str, str]) -> str:
        if not text:
            return text
        cleaned = _BR_ID_RE.sub("", text) if not id_map else _BR_ID_RE.sub(lambda m: id_map.get(m.group(0).upper(), ""), text)
        if cleaned == text:
            return text
        cleaned = re.sub(r"[（(]\s*[)）]", "", cleaned)
        cleaned = re.sub(r"(?:[,，、;；]\s*){2,}", ", ", cleaned)
        return re.sub(r"^\s*[,，、;；]+\s*|\s*[,，、;；]+\s*$", "", cleaned).strip()

    @classmethod
    def rewrite_br_refs_recursive(cls, value: Any, id_map: Dict[str, str]) -> Any:
        if isinstance(value, str):
            return cls.rewrite_br_refs(value, id_map) if _BR_ID_RE.search(value) else value
        if isinstance(value, list):
            return [cls.rewrite_br_refs_recursive(item, id_map) for item in value]
        if isinstance(value, dict):
            return {k: cls.rewrite_br_refs_recursive(v, id_map) for k, v in value.items()}
        return value

    @classmethod
    def table_stem_info(cls, ts: TableSchemaEntity) -> Tuple[str, bool, str]:
        raw_tn = re.split(r"[（(\s]", (ts.table_name or "").strip(), 1)[0].strip().lower()
        is_ascii = bool(re.match(r"^[a-z][a-z0-9_]*$", raw_tn))
        ent_head = re.split(r"[（(/\s,，]", (ts.entity_name or "").strip(), 1)[0].strip().lower()
        return raw_tn, is_ascii, ent_head

    @staticmethod
    def anchor_persistence_weight(anchor: str) -> int:
        a = (anchor or "").strip().replace("\\", "/").lower()
        if not a:
            return 0
        path_only = a.split(":", 1)[0]
        if path_only.endswith((".sql", ".prisma", ".xml")) or "/migrations/" in f"/{path_only}" or "/alembic/" in f"/{path_only}" or path_only.rsplit("/", 1)[-1].startswith("schema."):
            return 3
        if any(tok in f"/{path_only}" for tok in ("entity", "model", "schema", "domain", "repository", "repo", "mapper", "dao", "table", "orm")):
            return 2
        return 1

    @classmethod
    def table_canonical_rank(cls, ts: TableSchemaEntity, *, static_table_names: Optional[Set[str]] = None) -> Tuple[int, int, int, int, int, str]:
        raw_tn, is_ascii, _ = cls.table_stem_info(ts)
        return (
            1 if (static_table_names and raw_tn in static_table_names) else 0,
            1 if is_ascii else 0,
            1 if (is_ascii and "_" in raw_tn) else 0,
            cls.anchor_persistence_weight(ts.source_anchor or ""),
            len(raw_tn),
            raw_tn,
        )

    @classmethod
    def _build_static_anchor_maps(
        cls,
        static_tables: Sequence[TableSchemaEntity],
    ) -> Tuple[Set[str], Dict[str, str], Dict[str, str], Dict[str, str]]:
        """Build canonical lookup maps from static BackendSlice (table_name, entity_name) ground truth."""
        static_names: Set[str] = set()
        by_compact: Dict[str, str] = {}
        by_entity: Dict[str, str] = {}
        suffix_candidates: Dict[str, Set[str]] = {}

        for st in static_tables or ():
            tn, is_ascii, ent = cls.table_stem_info(st)
            if not tn or not is_ascii:
                continue
            static_names.add(tn)
            by_compact.setdefault(tn.replace("_", ""), tn)
            if ent and len(ent) >= 3:
                by_entity.setdefault(ent, tn)
            if "_" in tn:
                _, suf = tn.split("_", 1)
                if suf:
                    suffix_candidates.setdefault(suf, set()).add(tn)

        # Only map an unprefixed suffix to a static prefixed table when unambiguous and not itself a static table
        by_unambiguous_suffix: Dict[str, str] = {
            suf: next(iter(cands))
            for suf, cands in suffix_candidates.items()
            if len(cands) == 1 and suf not in static_names
        }
        return static_names, by_compact, by_entity, by_unambiguous_suffix

    @classmethod
    def _resolve_static_anchor(
        cls,
        ts: TableSchemaEntity,
        static_names: Set[str],
        by_compact: Dict[str, str],
        by_entity: Dict[str, str],
        by_suffix: Dict[str, str],
    ) -> Optional[str]:
        tn, is_ascii, ent = cls.table_stem_info(ts)
        if not tn:
            return None
        if tn in static_names:
            return tn
        if is_ascii:
            compact = tn.replace("_", "")
            if compact in by_compact:
                return by_compact[compact]
            if tn in by_suffix:
                return by_suffix[tn]
        if ent and len(ent) >= 3 and ent in by_entity:
            return by_entity[ent]
        return None

    @classmethod
    def tables_equivalent(
        cls,
        a: TableSchemaEntity,
        b: TableSchemaEntity,
        *,
        anchor_a: Optional[str] = None,
        anchor_b: Optional[str] = None,
    ) -> bool:
        tn_a, ascii_a, ent_a = cls.table_stem_info(a)
        tn_b, ascii_b, ent_b = cls.table_stem_info(b)
        if not tn_a or not tn_b:
            return False
        if tn_a == tn_b:
            return True
        if anchor_a and anchor_b and anchor_a == anchor_b:
            return True
        if ascii_a and ascii_b:
            if tn_a.replace("_", "") == tn_b.replace("_", ""):
                return True
            matched_prefix: Optional[str] = None
            if "_" in tn_a:
                pfx_a, suf_a = tn_a.split("_", 1)
                if suf_a == tn_b or suf_a.replace("_", "") == tn_b.replace("_", ""):
                    matched_prefix = pfx_a
            if matched_prefix is None and "_" in tn_b:
                pfx_b, suf_b = tn_b.split("_", 1)
                if suf_b == tn_a or suf_b.replace("_", "") == tn_a.replace("_", ""):
                    matched_prefix = pfx_b
            if matched_prefix is not None:
                if matched_prefix in cls.GENERIC_TABLE_PREFIXES:
                    return True
                if ent_a and ent_b and len(ent_a) >= 3 and ent_a == ent_b:
                    return True
            return False
        return bool(ent_a and len(ent_a) >= 4 and ent_a == ent_b)

    @classmethod
    def merge_table_pair(
        cls,
        cur_t: TableSchemaEntity,
        ts: TableSchemaEntity,
        *,
        static_table_names: Optional[Set[str]] = None,
    ) -> TableSchemaEntity:
        """Strictly commutative merge of two equivalent TableSchemaEntity records."""
        rank_ts = cls.table_canonical_rank(ts, static_table_names=static_table_names)
        rank_cur = cls.table_canonical_rank(cur_t, static_table_names=static_table_names)
        winner, loser = (ts, cur_t) if rank_ts > rank_cur else (cur_t, ts)
        ent = (winner.entity_name or "").strip() or (loser.entity_name or "").strip()
        pk = (winner.primary_key or "").strip() or (loser.primary_key or "").strip()
        anchor = max(
            (cur_t.source_anchor or "", ts.source_anchor or ""),
            key=lambda s: (cls.anchor_persistence_weight(s), len(s.strip()), s.strip()),
        )
        constraints = max(
            (cur_t.constraints or "", ts.constraints or ""),
            key=lambda s: (len(s.strip()), s.strip()),
        )
        col_by_norm: Dict[str, str] = {}
        for c in [*(cur_t.key_columns or []), *(ts.key_columns or [])]:
            cs = (c or "").strip()
            if not cs:
                continue
            ck = cs.lower()
            if ck not in col_by_norm or (len(cs), cs) > (len(col_by_norm[ck]), col_by_norm[ck]):
                col_by_norm[ck] = cs
        pk_l = pk.strip().lower()
        merged_cols = sorted(col_by_norm.values(), key=lambda c: (0 if pk_l and c.lower() == pk_l else 1, c.lower()))
        return winner.model_copy(update={
            "table_name": winner.table_name,
            "entity_name": ent,
            "primary_key": pk,
            "key_columns": merged_cols,
            "constraints": constraints,
            "source_anchor": anchor,
        })

    @classmethod
    def deduplicate_tables(
        cls,
        tables: Sequence[TableSchemaEntity],
        *,
        static_tables: Sequence[TableSchemaEntity] = (),
    ) -> List[TableSchemaEntity]:
        """Union-Find connected-component table deduplication anchored on static BackendSlice physical tables."""
        valid = [ts for ts in tables if cls.table_stem_info(ts)[0]]
        n = len(valid)
        if n <= 1:
            return [ts.model_copy(deep=True) for ts in valid]

        static_names, by_compact, by_entity, by_suffix = cls._build_static_anchor_maps(static_tables)
        anchors = [
            cls._resolve_static_anchor(ts, static_names, by_compact, by_entity, by_suffix)
            for ts in valid
        ]

        parent = list(range(n))

        def _find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        def _union(i: int, j: int) -> None:
            ri, rj = _find(i), _find(j)
            if ri != rj:
                parent[rj] = ri

        for i in range(n):
            for j in range(i + 1, n):
                if cls.tables_equivalent(
                    valid[i],
                    valid[j],
                    anchor_a=anchors[i],
                    anchor_b=anchors[j],
                ):
                    _union(i, j)

        components: Dict[int, List[int]] = {}
        for idx in range(n):
            components.setdefault(_find(idx), []).append(idx)

        def _member_sort_key(ts: TableSchemaEntity) -> Tuple[Any, ...]:
            return (
                cls.table_canonical_rank(ts, static_table_names=static_names),
                (ts.entity_name or "").strip(),
                (ts.primary_key or "").strip(),
                (ts.source_anchor or "").strip(),
                (ts.constraints or "").strip(),
                tuple(sorted(c.strip().lower() for c in (ts.key_columns or []) if c and c.strip())),
            )

        merged: List[TableSchemaEntity] = []
        for comp_indices in sorted(components.values(), key=lambda idxs: min(idxs)):
            ordered = sorted((valid[i] for i in comp_indices), key=_member_sort_key, reverse=True)
            acc = ordered[0].model_copy(deep=True)
            for item in ordered[1:]:
                acc = cls.merge_table_pair(acc, item, static_table_names=static_names)
            merged.append(acc)
        return merged

    @staticmethod
    def hydrate_appendix(asset: FeatureAsset, facts: PageFacts, formatter: SliceFormatter) -> None:
        """Deterministically hydrate permissions, API contract grounding, and static table schemas onto a verified asset."""
        if facts.ui_rules.permissions:
            if asset.access_control is None:
                asset.access_control = AccessControlSpec(roles_or_permissions=list(facts.ui_rules.permissions))
            else:
                existing = set(asset.access_control.roles_or_permissions)
                asset.access_control.roles_or_permissions.extend(p for p in facts.ui_rules.permissions if p not in existing)
        if facts.network_calls:
            by_ep = {" ".join((c.endpoint or "").split()).upper(): c for c in asset.api_contracts if (c.endpoint or "").strip()}
            for nc in facts.network_calls:
                ep = f"{(nc.method or 'POST').upper()} {nc.path}".strip()
                ek = " ".join(ep.split()).upper()
                if not ek:
                    continue
                is_m = formatter.is_call_matched_in_slices(nc.method, nc.path, facts.backend_slices)
                gtype = "源码实证" if is_m else "契约推演"
                if ek in by_ep:
                    if is_m or not by_ep[ek].grounding_type.strip():
                        by_ep[ek].grounding_type = gtype
                else:
                    ac = ApiContractEntity(endpoint=ep, purpose=f"前端调用 {nc.callee_name}" if nc.callee_name else "关联业务接口", grounding_type=gtype)
                    by_ep[ek] = ac
                    asset.api_contracts.append(ac)
        if facts.backend_slices:
            _tk = lambda name: re.split(r"[（(\s]", (name or "").strip(), 1)[0].strip().lower()
            by_tbl = {_tk(t.table_name): t for t in asset.table_schemas if _tk(t.table_name)}
            for bs in facts.backend_slices:
                for ts in bs.table_schemas:
                    if not (tk := _tk(ts.table_name)):
                        continue
                    if tk in by_tbl:
                        cur = by_tbl[tk]
                        cur.entity_name = cur.entity_name or ts.entity_name
                        cur.primary_key = cur.primary_key or ts.primary_key
                        cur.key_columns = cur.key_columns or list(ts.key_columns)
                        cur.source_anchor = cur.source_anchor or ts.source_anchor
                    else:
                        by_tbl[tk] = ts.model_copy(deep=True)
                        asset.table_schemas.append(by_tbl[tk])

    @classmethod
    def merge_unit_assets(
        cls,
        facts: PageFacts,
        unit_results: List[Tuple[BehaviorUnitPlan, FeatureAsset, CriticReport]],
        plan: PageBehaviorPlan,
    ) -> Tuple[FeatureAsset, CriticReport]:
        """S4: Deterministic 0-LLM merge of Behavior Unit assets with collision-free BR & TC renumbering."""
        static_tables = [ts for bs in (facts.backend_slices or []) for ts in (bs.table_schemas or [])]

        merged_rules: List[BusinessRuleEntity] = []
        rule_dedup: Dict[Tuple[str, str], str] = {}
        unit_id_maps: List[Dict[str, str]] = []
        all_verdicts: List[Dict[str, Any]] = []

        for _, u_asset, _ in unit_results:
            u_map: Dict[str, str] = {}
            old_verdicts = {
                str(v.get("rule_id", "")).strip().upper(): v
                for v in ((u_asset.agent_metadata or {}).get("semantic_verdicts") or [])
                if isinstance(v, dict)
            }
            for r in u_asset.business_rules:
                local_id = (r.rule_id or "").strip().upper()
                norm_anchor = re.sub(r"\s+", "", (r.code_anchor or "").strip().lower())
                norm_desc = re.sub(r"\s+", "", (r.description or "").strip().lower())
                dkey = (norm_anchor, norm_desc)
                if norm_desc and dkey in rule_dedup:
                    gid = rule_dedup[dkey]
                else:
                    gid = f"BR_{len(merged_rules) + 1:03d}"
                    if norm_desc:
                        rule_dedup[dkey] = gid
                    merged_rules.append(r.model_copy(update={"rule_id": gid}))
                    if local_id in old_verdicts:
                        vcopy = dict(old_verdicts[local_id])
                        vcopy["rule_id"] = gid
                        all_verdicts.append(vcopy)
                if local_id:
                    u_map[local_id] = gid
            unit_id_maps.append(u_map)

        merged_ucs: List[SubUseCaseSpec] = []
        merged_tcs: List[TestCaseEntity] = []
        seen_tc_keys: Set[Tuple[str, Tuple[str, ...], str]] = set()
        merged_apis: List[ApiContractEntity] = []
        api_idx: Dict[str, int] = {}
        raw_tables: List[TableSchemaEntity] = []
        perms: List[str] = []
        data_scopes: List[str] = []

        for (_, u_asset, _), u_map in zip(unit_results, unit_id_maps):
            for uc in u_asset.sub_use_cases:
                uc_data = cls.rewrite_br_refs_recursive(uc.model_dump(), u_map)
                raw_btns = uc_data.get("buttons") or []
                if len(raw_btns) >= 2:
                    dedup_btns: List[Dict[str, Any]] = []
                    btn_idx: Dict[str, int] = {}
                    for b in raw_btns:
                        if not isinstance(b, dict):
                            continue
                        bname = (b.get("name") or "").strip()
                        blogic = (b.get("logic") or "").strip()
                        if not bname:
                            continue
                        bk = re.sub(r"\s+", "", bname).lower()
                        if bk not in btn_idx:
                            btn_idx[bk] = len(dedup_btns)
                            dedup_btns.append({"name": bname, "logic": blogic})
                        elif blogic:
                            cur_l = dedup_btns[btn_idx[bk]]["logic"]
                            if not cur_l:
                                dedup_btns[btn_idx[bk]]["logic"] = blogic
                            elif blogic not in cur_l and cur_l not in blogic:
                                dedup_btns[btn_idx[bk]]["logic"] = f"{cur_l}；{blogic}"
                            elif len(blogic) > len(cur_l):
                                dedup_btns[btn_idx[bk]]["logic"] = blogic
                    uc_data["buttons"] = dedup_btns
                merged_ucs.append(SubUseCaseSpec.model_validate(uc_data))

            for tc in u_asset.test_cases:
                new_refs: List[str] = []
                for rid in tc.related_rules or []:
                    ru = str(rid).strip().upper()
                    mapped = u_map.get(ru, "")
                    if mapped and mapped not in new_refs:
                        new_refs.append(mapped)
                tkey = re.sub(r"\s+", "", (tc.title or "").strip().lower())
                if new_refs and tkey:
                    dkey = ((tc.type or "").strip().upper(), tuple(sorted(new_refs)), tkey)
                    if dkey in seen_tc_keys:
                        continue
                    seen_tc_keys.add(dkey)
                tc_data = cls.rewrite_br_refs_recursive(tc.model_dump(), u_map)
                tc_data["case_id"] = f"TC_{len(merged_tcs) + 1:03d}"
                tc_data["related_rules"] = new_refs
                merged_tcs.append(TestCaseEntity.model_validate(tc_data))

            for ac in u_asset.api_contracts:
                ek = " ".join((ac.endpoint or "").split()).upper()
                if not ek:
                    continue
                if ek not in api_idx:
                    api_idx[ek] = len(merged_apis)
                    merged_apis.append(ac.model_copy(deep=True))
                else:
                    cur = merged_apis[api_idx[ek]]
                    if ac.grounding_type == "源码实证" and cur.grounding_type != "源码实证":
                        cur.grounding_type = "源码实证"
                    if len(ac.purpose or "") > len(cur.purpose or ""):
                        cur.purpose = ac.purpose
                    if len(ac.request_params or "") > len(cur.request_params or ""):
                        cur.request_params = ac.request_params
                    if len(ac.error_handling or "") > len(cur.error_handling or ""):
                        cur.error_handling = ac.error_handling

            raw_tables.extend(u_asset.table_schemas)

            if u_asset.access_control:
                for p in u_asset.access_control.roles_or_permissions:
                    if p and p not in perms:
                        perms.append(p)
                if u_asset.access_control.data_scope and u_asset.access_control.data_scope not in data_scopes:
                    data_scopes.append(u_asset.access_control.data_scope)

        merged_tables = cls.deduplicate_tables(raw_tables, static_tables=static_tables)

        first_asset = unit_results[0][1]
        summary = plan.page_summary or first_asset.summary
        merged_asset = FeatureAsset(
            feature_name=facts.entry.entry_title or first_asset.feature_name,
            menu_path=facts.entry.route_path or first_asset.menu_path,
            menu_breadcrumb=facts.menu_breadcrumb or first_asset.menu_breadcrumb,
            api_endpoint=facts.net_summary or first_asset.api_endpoint,
            summary=summary,
            sub_use_cases=merged_ucs,
            access_control=AccessControlSpec(roles_or_permissions=perms, data_scope="；".join(data_scopes)) if (perms or data_scopes) else None,
            table_schemas=merged_tables,
            api_contracts=merged_apis,
            business_rules=merged_rules,
            test_cases=merged_tcs,
        )

        # Merge CriticReports weighted by unit rule count, plus symmetric critic_history & rule_lint
        merged_critic = CriticReport(passed=True, grounding_score=1.0)
        total_w = 0
        weighted_g = 0.0
        sem_ratios: List[Tuple[float, int]] = []
        observed_all: Set[str] = set()
        queried_all: Set[str] = set()
        tools_all: List[str] = []
        applied_all: List[str] = []
        critic_history_all: List[Dict[str, Any]] = []
        lint_by_code: Dict[str, List[str]] = {}
        steps_total = explore_total = critic_retries_total = patch_retries_total = 0
        first_pass_all = True

        for (u_plan, u_asset, u_rep), u_map in zip(unit_results, unit_id_maps):
            u_meta = u_asset.agent_metadata or {}
            w = max(1, len(u_asset.business_rules))
            total_w += w
            weighted_g += u_rep.grounding_score * w
            if u_meta.get("semantic_verified_ratio") is not None:
                sem_ratios.append((float(u_meta["semantic_verified_ratio"]), w))
            merged_critic.merge([
                CriticFinding(
                    code=f.code,
                    severity=f.severity,
                    stage=f.stage,
                    message=f"[{u_plan.unit_id}:{u_plan.unit_name}] {f.message}",
                )
                for f in u_rep.findings
            ])
            for rec in u_meta.get("critic_history") or []:
                if not isinstance(rec, dict):
                    continue
                rcopy = dict(rec)
                rcopy["unit_id"] = u_plan.unit_id
                rcopy["stage"] = f"[{u_plan.unit_id}] {rcopy.get('stage') or 'STAGE1_SRS'}"
                critic_history_all.append(rcopy)
            u_lint = u_meta.get("rule_lint") or u_rep.rule_lint_summary or {}
            for code, info in (u_lint.get("by_code") or {}).items():
                if not isinstance(info, dict):
                    continue
                bucket = lint_by_code.setdefault(code, [])
                for raw_rid in info.get("rule_ids") or []:
                    ru = str(raw_rid).strip().upper()
                    gid = u_map.get(ru, ru)
                    if gid and gid not in bucket:
                        bucket.append(gid)
            observed_all.update(u_meta.get("observed_files") or [])
            queried_all.update(u_meta.get("tool_queried_files") or [])
            tools_all.extend(f"[{u_plan.unit_id}] {tc}" for tc in (u_meta.get("tool_calls") or []))
            for ar in u_meta.get("applied_rules") or []:
                if ar not in applied_all:
                    applied_all.append(ar)
            steps_total += int(u_meta.get("steps_taken") or 0)
            explore_total += int(u_meta.get("explore_steps") or 0)
            critic_retries_total += int(u_meta.get("critic_retries") or 0)
            patch_retries_total += int(u_meta.get("patch_retries") or 0)
            first_pass_all = first_pass_all and bool(u_meta.get("critic_first_pass"))

        merged_rule_lint = {
            "total_warnings": sum(len(v) for v in lint_by_code.values()),
            "by_code": {k: {"count": len(v), "rule_ids": v} for k, v in lint_by_code.items()},
        }
        merged_critic.rule_lint_summary = merged_rule_lint
        merged_critic.grounding_score = round(weighted_g / total_w, 4) if total_w else 1.0
        if facts.ui_rules.actions:
            merged_critic.merge(check_missing_ui_buttons(merged_asset, facts))
        sem_ratio = round(sum(r * w for r, w in sem_ratios) / sum(w for _, w in sem_ratios), 4) if sem_ratios else None
        valid_global_ids = {r.rule_id.upper() for r in merged_rules}
        covered_ids = {str(r).strip().upper() for tc in merged_tcs for r in (tc.related_rules or [])} & valid_global_ids
        tc_cov = round(len(covered_ids) / len(valid_global_ids), 4) if valid_global_ids else None

        merged_asset.agent_metadata = {
            "mode": unit_results[0][1].agent_metadata.get("mode", "full"),
            "stage1_mode": "progressive_units",
            "behavior_units": len(unit_results),
            "behavior_unit_names": [f"{u.unit_id}:{u.unit_name}" for u, _, _ in unit_results],
            "steps_taken": steps_total,
            "explore_steps": explore_total,
            "critic_retries": critic_retries_total,
            "patch_retries": patch_retries_total,
            "tool_calls": tools_all,
            "tool_calls_count": len(tools_all),
            "tool_queried_files": sorted(queried_all),
            "observed_files": sorted(observed_all),
            "anomalies_detected": [a.model_dump() for a in facts.anomalies],
            "critic_passed": merged_critic.passed,
            "critic_gate_version": merged_critic.gate_version,
            "critic_first_pass": first_pass_all,
            "critic_history": critic_history_all,
            "grounding_score": merged_critic.grounding_score,
            "semantic_critic_mode": unit_results[0][1].agent_metadata.get("semantic_critic_mode", "strict"),
            "semantic_verified_ratio": sem_ratio,
            "semantic_verdicts": all_verdicts,
            "critic_issues": list(merged_critic.issues),
            "critic_warnings": list(merged_critic.warnings),
            "rule_lint": merged_rule_lint,
            "applied_rules": applied_all,
            "test_case_rule_coverage": tc_cov,
        }
        return merged_asset, merged_critic

    @staticmethod
    def map_missing_actions_to_units(
        missing_actions: Sequence[Any],
        plan: PageBehaviorPlan,
        facts: PageFacts,
    ) -> Dict[int, List[Any]]:
        """Deterministically route S4 missing UIActionSpec items back to owning Behavior Units."""
        if not missing_actions or not plan.units:
            return {}
        action_index = build_action_index(facts.ui_rules.actions)
        aid_by_key = {action_identity_key(act): aid for aid, act in action_index.items()}
        unit_by_aid: Dict[str, int] = {}
        for uidx, u in enumerate(plan.units):
            for aid in (u.action_ids or []):
                unit_by_aid.setdefault(aid.strip().upper(), uidx)
        route_norm = facts.route_normalizer or PathNormalizer()
        routed: Dict[int, List[Any]] = {}

        for act in missing_actions:
            aid = aid_by_key.get(action_identity_key(act))
            if aid and aid in unit_by_aid:
                routed.setdefault(unit_by_aid[aid], []).append(act)
                continue
            api_ref = (getattr(act, "api_ref", "") or "").strip()
            raw_name = (getattr(act, "name", "") or "").strip()
            norm_name = re.sub(r"\s+", "", raw_name).lower()
            c_full = re.sub(r"^插槽:", "", (getattr(act, "container", "") or "")).strip()
            c_tokens = re.findall(r"[\u4e00-\u9fff][\u4e00-\u9fffA-Za-z0-9_]+|[A-Za-z0-9_]{3,}", c_full)
            src_l = (getattr(act, "source_file", "") or "").replace("\\", "/").lower()

            def _score(pair: Tuple[int, BehaviorUnitPlan]) -> Tuple[int, int, int, int]:
                uidx, u = pair
                api_hit = int(bool(api_ref) and any(route_norm.routes_match(api_ref, rp) for rp in (u.route_paths or [])))
                utxt = f"{u.unit_name} {u.frontend_focus}".lower()
                ctx_hit = sum(1 for tok in c_tokens if tok.lower() in utxt)
                if raw_name and raw_name.lower() in utxt:
                    ctx_hit += 2
                file_hit = int(bool(src_l) and any(f.replace("\\", "/").lower() == src_l for f in (u.frontend_files or [])))
                return (api_hit, ctx_hit, file_hit, -uidx)

            best_idx, _ = max(enumerate(plan.units), key=_score)
            routed.setdefault(best_idx, []).append(act)
        return routed

    @staticmethod
    def merge_healed_sub_use_case_buttons(base_asset: FeatureAsset, patched_asset: FeatureAsset) -> FeatureAsset:
        """Preserve pre-existing buttons on patched SubUseCaseSpecs when an incremental heal patch only emits delta buttons."""
        base_by_name = {(u.use_case_name or "").strip(): u for u in base_asset.sub_use_cases if (u.use_case_name or "").strip()}
        if not base_by_name:
            return patched_asset
        out = patched_asset.model_copy(deep=True)
        for idx, uc in enumerate(out.sub_use_cases):
            orig_uc = base_by_name.get((uc.use_case_name or "").strip())
            if orig_uc is None or not orig_uc.buttons:
                continue
            merged_btns: List[ButtonLogicSpec] = [b.model_copy(deep=True) for b in orig_uc.buttons]
            btn_idx = {re.sub(r"\s+", "", b.name.strip()).lower(): i for i, b in enumerate(merged_btns) if b.name.strip()}
            for nb in uc.buttons or []:
                nm = (nb.name or "").strip()
                if not nm:
                    continue
                bk = re.sub(r"\s+", "", nm).lower()
                if bk not in btn_idx:
                    btn_idx[bk] = len(merged_btns)
                    merged_btns.append(nb.model_copy(deep=True))
                elif (nb.logic or "").strip() and len(nb.logic.strip()) > len((merged_btns[btn_idx[bk]].logic or "").strip()):
                    merged_btns[btn_idx[bk]] = nb.model_copy(deep=True)
            out.sub_use_cases[idx] = uc.model_copy(update={"buttons": merged_btns})
        return out
