"""Stage 5 (Stage 2 test cases): post-Reduce elastic TestCaseSynthesizer preserving U=1 KV-Cache fast-path."""
from __future__ import annotations

import contextvars
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

from ..context.formatter import is_write_slice
from ..context.models import PageFacts, UnitScope
from ..entities import FeatureAsset, Stage2TestCasesOutput, TestCaseEntity
from ..llm.provider import GatewayRequestError, IModelProvider, llm_call_stage
from ..llm.schema import format_validation_error
from .critic import CriticFinding, CriticReport
from .gate import VerificationGate
from .ledger import SourceLedger
from .loop import AgentLoop
from .models import ExecutionPlan, UnitSrsResult
from .prompts import render_stage2_prompt, serialize_srs_for_stage2

logger = logging.getLogger(__name__)
_STAGE2_SYSTEM_PROMPT = "你是资深 QA 测试架构师，请基于已核实的 SRS 需求规格与业务规则输出结构化测试用例 JSON。"


def compute_case_budget(
    asset: FeatureAsset,
    scope_actions: int = 0,
    write_endpoints: int = 0,
) -> Tuple[int, int]:
    """Unified elastic test-case quota scaled by sub-use-cases, UI buttons, business rules, and write endpoints."""
    uc_cnt = len(asset.sub_use_cases)
    btn_cnt = max(max(0, int(scope_actions)), sum(len(uc.buttons or ()) for uc in asset.sub_use_cases))
    rule_cnt = len(asset.business_rules)
    writes = max(0, int(write_endpoints))
    floor_min = max(3, min(16, max(uc_cnt, (btn_cnt + 1) // 2 + writes)))
    elastic_max = max(floor_min + 2, min(28, max(btn_cnt + writes + 2, (rule_cnt + 1) // 2 + uc_cnt + 2)))
    return floor_min, elastic_max


def _rule_dedup_key(code_anchor: str, description: str) -> Tuple[str, str]:
    return (
        re.sub(r"\s+", "", (code_anchor or "").strip().lower()),
        re.sub(r"\s+", "", (description or "").strip().lower()),
    )


class TestCaseSynthesizer:
    """Synthesizes Stage-2 end-to-end test cases AFTER full-page SRS passes Stage-4 Reduce."""

    __test__ = False
    PREFIX_CACHE_CHAR_LIMIT = 140_000

    def __init__(self, provider: IModelProvider, *, max_workers: int = 4) -> None:
        self.provider = provider
        self.max_workers = max(1, int(max_workers))

    def _generate_batch(
        self,
        validation_asset: FeatureAsset,
        scope: Union[UnitScope, PageFacts],
        ledger: SourceLedger,
        initial_msgs: List[Dict[str, Any]],
        gate: VerificationGate,
    ) -> Tuple[List[TestCaseEntity], List[CriticFinding]]:
        s2_msgs = list(initial_msgs)
        cases: List[TestCaseEntity] = []
        final_issues: List[CriticFinding] = []
        last_err = ""
        effort: Optional[str] = None

        for attempt in range(2):
            turn = None
            try:
                with llm_call_stage("STAGE2"):
                    turn = self.provider.chat_turn(
                        s2_msgs, temperature=0.2, reasoning_effort=effort, response_schema=Stage2TestCasesOutput,
                    )
                if turn.truncated:
                    effort = "none"
                    raise ValueError("Stage2 输出截断")
                if not isinstance(turn.parsed_dict, dict):
                    raise ValueError("Stage2 输出非合法 JSON")
                parsed_cases = list(Stage2TestCasesOutput.model_validate(turn.parsed_dict).test_cases)
                candidate = validation_asset.model_copy(update={"test_cases": parsed_cases})
                s2_issues = gate.evaluate_cases(candidate, scope, ledger)
                if not s2_issues:
                    return parsed_cases, []
                cases = parsed_cases
                last_err = "; ".join(f.message for f in s2_issues)
                if attempt == 0:
                    s2_msgs.extend([
                        turn.raw_assistant_msg or {"role": "assistant", "content": turn.content},
                        {
                            "role": "user",
                            "content": "用例门禁未通过，请修正以下问题并重新输出 JSON：\n" + "\n".join(f"- {f.message}" for f in s2_issues),
                        },
                    ])
                else:
                    final_issues = s2_issues
            except GatewayRequestError:
                raise
            except Exception as exc:
                err = format_validation_error(
                    exc, raw_data=getattr(turn, "parsed_dict", None), root_model=Stage2TestCasesOutput, max_groups=4, max_chars=500,
                )
                last_err = err
                if attempt == 0:
                    if turn is not None and not turn.truncated:
                        s2_msgs.append(AgentLoop._compact_assistant_msg(turn.content))
                    s2_msgs.append({
                        "role": "user",
                        "content": f"Stage2 JSON Schema 校验失败，请严格按上述字段名修正后重新输出合法 JSON：\n{err}",
                    })

        if not cases:
            final_issues.append(CriticFinding(
                code="STAGE2_EMPTY_CASES",
                stage="STAGE2_CASES",
                message=f"Stage2 未能产出合法测试用例: {last_err or '空列表'}",
            ))
        return cases, final_issues

    @staticmethod
    def _build_unit_global_srs_view(
        srs_asset: FeatureAsset,
        ur: UnitSrsResult,
        global_br_by_key: Dict[Tuple[str, str], str],
    ) -> FeatureAsset:
        """Build a unit-scoped SRS view carrying globally renumbered BR_xxx IDs from verified `srs_asset`."""
        local_to_global: Dict[str, str] = {}
        unit_rules = []
        seen_gids: Set[str] = set()
        for r in ur.asset.business_rules:
            gid = global_br_by_key.get(_rule_dedup_key(r.code_anchor, r.description)) or r.rule_id
            if (lid := (r.rule_id or "").strip().upper()):
                local_to_global[lid] = gid
            if gid and gid not in seen_gids:
                seen_gids.add(gid)
                unit_rules.append(r.model_copy(update={"rule_id": gid}))

        unit_uc_names = {(u.use_case_name or "").strip() for u in ur.asset.sub_use_cases if (u.use_case_name or "").strip()}
        matched_ucs = [u for u in srs_asset.sub_use_cases if (u.use_case_name or "").strip() in unit_uc_names] or list(ur.asset.sub_use_cases)
        return FeatureAsset(
            feature_name=f"{srs_asset.feature_name} — {ur.unit_plan.unit_name}",
            menu_path=srs_asset.menu_path,
            api_endpoint=ur.asset.api_endpoint or srs_asset.api_endpoint,
            summary=ur.asset.summary or srs_asset.summary,
            sub_use_cases=matched_ucs,
            api_contracts=list(ur.asset.api_contracts),
            business_rules=unit_rules,
        )

    def run(
        self,
        srs_asset: FeatureAsset,
        facts: PageFacts,
        plan: ExecutionPlan,
        unit_results: Sequence[UnitSrsResult],
        gate: VerificationGate,
        *,
        critic: Optional[CriticReport] = None,
        shared_messages: Optional[List[Dict[str, Any]]] = None,
    ) -> CriticReport:
        """Generate Stage-2 test cases onto `srs_asset` and merge any Stage-2 gate issues into `critic`."""
        eff_critic = critic if critic is not None else CriticReport(passed=True)
        if not eff_critic.passed or srs_asset.test_cases:
            return eff_critic

        if not plan.is_progressive or len(unit_results) <= 1:
            r0 = unit_results[0] if unit_results else None
            scope: Union[UnitScope, PageFacts] = r0.scope if (r0 and r0.scope is not None) else facts
            ledger = r0.ledger if (r0 and r0.ledger is not None) else SourceLedger()
            scope_actions = len(scope.assigned_action_specs) if isinstance(scope, UnitScope) else len(facts.action_index)
            write_cnt = sum(1 for s in facts.backend_slices if is_write_slice(s))
            min_c, max_c = compute_case_budget(srs_asset, scope_actions, write_cnt)
            s2_prompt = render_stage2_prompt(min_c, max_c)

            if shared_messages and sum(len(str(m.get("content") or "")) for m in shared_messages) <= self.PREFIX_CACHE_CHAR_LIMIT:
                s2_msgs = list(shared_messages) + [{"role": "user", "content": s2_prompt}]
            else:
                s2_msgs = [
                    {"role": "system", "content": _STAGE2_SYSTEM_PROMPT},
                    {"role": "user", "content": f"### [已核实 SRS 规格]\n{serialize_srs_for_stage2(srs_asset)}\n\n{s2_prompt}"},
                ]
            cases, issues = self._generate_batch(srs_asset, scope, ledger, s2_msgs, gate)
            srs_asset.test_cases = [tc.model_copy(update={"case_id": f"TC_{i:03d}"}) for i, tc in enumerate(cases, 1)]
            if issues:
                eff_critic.merge(issues)
        else:
            global_br_by_key = {
                _rule_dedup_key(r.code_anchor, r.description): r.rule_id
                for r in srs_asset.business_rules
            }
            valid_global_ids = {r.rule_id.upper() for r in srs_asset.business_rules if r.rule_id}

            def _run_unit_s2(ur: UnitSrsResult) -> Tuple[List[TestCaseEntity], List[CriticFinding]]:
                u_view = self._build_unit_global_srs_view(srs_asset, ur, global_br_by_key)
                u_scope: Union[UnitScope, PageFacts] = ur.scope if ur.scope is not None else facts
                u_ledger = ur.ledger if ur.ledger is not None else SourceLedger()
                u_actions = len(ur.unit_plan.action_ids)
                u_writes = sum(1 for s in u_scope.backend_slices if is_write_slice(s))
                min_c, max_c = compute_case_budget(u_view, u_actions, u_writes)
                s2_prompt = render_stage2_prompt(min_c, max_c, unit_scope=ur.unit_plan.unit_name)
                s2_msgs = [
                    {"role": "system", "content": _STAGE2_SYSTEM_PROMPT},
                    {"role": "user", "content": f"### [已核实 SRS 规格]\n{serialize_srs_for_stage2(u_view)}\n\n{s2_prompt}"},
                ]
                return self._generate_batch(srs_asset, u_scope, u_ledger, s2_msgs, gate)

            with ThreadPoolExecutor(max_workers=min(self.max_workers, len(unit_results))) as pool:
                futs = [pool.submit(contextvars.copy_context().run, _run_unit_s2, ur) for ur in unit_results]
                batch_outputs = [fut.result() for fut in futs]

            merged_tcs: List[TestCaseEntity] = []
            seen_keys: Set[Tuple[str, Tuple[str, ...], str]] = set()
            for ur, (u_cases, u_issues) in zip(unit_results, batch_outputs):
                if u_issues:
                    eff_critic.merge([
                        CriticFinding(code=f.code, severity=f.severity, stage=f.stage, message=f"[{ur.unit_plan.unit_id}:{ur.unit_plan.unit_name}] {f.message}")
                        for f in u_issues
                    ])
                for tc in u_cases:
                    refs = list(dict.fromkeys(r.strip().upper() for r in (tc.related_rules or []) if r and r.strip().upper() in valid_global_ids))
                    title_l = (tc.title or "").strip().lower()
                    tkey = (title_l, tuple(sorted(refs)), "") if refs else (title_l, (), re.sub(r"\s+", "", (tc.input_and_steps or "").strip().lower())[:120])
                    if tkey in seen_keys:
                        continue
                    seen_keys.add(tkey)
                    merged_tcs.append(tc.model_copy(update={"case_id": f"TC_{len(merged_tcs) + 1:03d}", "related_rules": refs}))
            srs_asset.test_cases = merged_tcs

        # Sync Stage-2 coverage & critic verdict onto agent_metadata
        valid_ids = {r.rule_id.upper() for r in srs_asset.business_rules if r.rule_id}
        covered = {str(r).strip().upper() for tc in srs_asset.test_cases for r in (tc.related_rules or [])} & valid_ids
        srs_asset.agent_metadata["test_case_rule_coverage"] = round(len(covered) / len(valid_ids), 4) if valid_ids else None
        srs_asset.agent_metadata["critic_passed"] = eff_critic.passed
        srs_asset.agent_metadata["critic_issues"] = list(eff_critic.issues)
        srs_asset.agent_metadata["critic_warnings"] = list(eff_critic.warnings)
        return eff_critic
