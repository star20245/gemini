"""Agent-as-Investigator engine with adaptive explore, schema-enforced patching, and speculative parallel Stage 2."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import contextvars
import json
import logging
import threading
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from pydantic import BaseModel, Field, AliasChoices

from ..client.base import ClientEntry, NetworkCall
from ..config import EntryEvidenceBundle
from ..graph.graph_slicer import BackendSlice
from ..model.entities import FeatureAsset, FeaturePatchOutput, Stage1SrsOutput, Stage2TestCasesOutput, UnifiedFeatureOutput, apply_feature_patch
from ..model.prompts import STAGE2_FOLLOWUP_PROMPT_TEMPLATE, TESTCASE_SYSTEM_PROMPT, TESTCASE_USER_PROMPT_TEMPLATE
from ..model.provider import IModelProvider
from ..model.schema_prompt import render_pydantic_prompt_template
from ..utils import LLMBaseModel
from .anomaly_detector import AnomalySignal
from .critic import CriticFinding, CriticReport, CriticValidator, EvidenceContext
from .loop import AgentLoop, GateResult, LoopConfig, LoopResult, LoopState
from .semantic_verifier import RuleSemanticVerdict, SemanticEvidenceVerifier, SemanticVerificationResult
from .tool_registry import ToolRegistry, ToolSpec
from .toolkit import IInvestigationToolkit, _truncate_tool_output

logger = logging.getLogger(__name__)
InvestigatorStage1Output = Stage1SrsOutput

_CODE_DISCOVERY_CODES = frozenset({
    "UNOBSERVED_ANCHOR",
    "ANCHOR_LINE_UNOBSERVED",
    "ANCHOR_LINE_OUT_OF_RANGE",
    "MISSING_SOURCE_ANCHOR",
    "ANCHOR_SYMBOL_NOT_FOUND",
    "HIGH_ANOMALY_ALL_INFERRED",
    "EMPTY_RULES",
})


class CodeGraphExploreArgs(BaseModel):
    query: str = Field(default="", description="符号名或路径关键字", validation_alias=AliasChoices("query", "keyword", "symbol"))


class SearchCodeArgs(BaseModel):
    keyword: str = Field(default="", description="源码检索关键字或正则", validation_alias=AliasChoices("keyword", "query", "pattern"))
    scope: str = Field(default="all", description="检索范围: all|client|backend")
    path_glob: str = Field(default="", description="可选路径过滤片段")


class ReadCodeLinesArgs(BaseModel):
    file_path: str = Field(default="", description="相对或绝对文件路径", validation_alias=AliasChoices("file_path", "path", "file"))
    start: int = Field(default=1, ge=1, description="起始行号(1-based)", validation_alias=AliasChoices("start", "start_line"))
    end: int = Field(default=120, ge=1, description="结束行号(1-based)", validation_alias=AliasChoices("end", "end_line"))


class OutlineFileArgs(BaseModel):
    file_path: str = Field(default="", description="相对或绝对文件路径", validation_alias=AliasChoices("file_path", "path", "file"))


class ReadyToDraftArgs(BaseModel):
    summary: str = Field(default="", description="已完成调查的关键源码发现摘要")


def _investigator_tool_specs(
    toolkit: IInvestigationToolkit,
    observed_corpus_parts: List[str],
    tool_queried_files: set,
    max_chars: int,
    lock: threading.Lock,
) -> List[ToolSpec]:
    def _wrap(tool_name: str, raw_file_hint: str, fn) -> str:
        raw = fn()
        with lock:
            if raw_file_hint:
                tool_queried_files.add(raw_file_hint)
            observed_corpus_parts.append(raw)
        return _truncate_tool_output(raw, max_chars=max_chars, tool_name=tool_name)

    return [
        ToolSpec(
            name="codegraph_explore",
            description="查询代码图谱符号调用链、引用关系与后端切片（无索引时自动回退文本检索）。",
            args_model=CodeGraphExploreArgs,
            handler=lambda a: _wrap("codegraph_explore", a.query, lambda: toolkit.codegraph_explore(a.query)),
            max_output_chars=max_chars,
            is_readonly=True,
        ),
        ToolSpec(
            name="search_code",
            description="在客户端或后端源码中按关键字/正则检索定义、接口路径、权限码或配置项。",
            args_model=SearchCodeArgs,
            handler=lambda a: _wrap("search_code", a.path_glob or a.keyword, lambda: toolkit.search_code(a.keyword, scope=a.scope, path_glob=a.path_glob)),
            max_output_chars=max_chars,
            is_readonly=True,
        ),
        ToolSpec(
            name="read_code_lines",
            description="按行号范围读取指定源码文件片段（单次最多读取 200 行）。",
            args_model=ReadCodeLinesArgs,
            handler=lambda a: _wrap("read_code_lines", a.file_path, lambda: toolkit.read_code_lines(a.file_path, start=a.start, end=a.end)),
            max_output_chars=max_chars,
            is_readonly=True,
        ),
        ToolSpec(
            name="outline_file",
            description="查看指定源码文件的符号结构与起止行号大纲，用于定位需精读的方法或代码块。",
            args_model=OutlineFileArgs,
            handler=lambda a: _wrap("outline_file", a.file_path, lambda: toolkit.outline_file(a.file_path)),
            max_output_chars=max_chars,
            is_readonly=True,
        ),
    ]


_SHARED_FIELD_EXAMPLES = {
    "business_rules[].rule_id": "BR_001",
    "business_rules[].code_anchor": (
        "真实相对路径:起始行-结束行；同文件多段用逗号如 a.vue:44-53,100-113；"
        "跨文件用分号如 a.vue:44-53; Svc.java:63-72；无本地源码的外部接口写【契约推演】"
    ),
    "business_rules[].description": (
        "只描述一个可被锚点源码直接证实的原子行为，所含数值/默认值/提示文案须出现在锚点行中"
    ),
}
_STAGE1_SCHEMA_TEMPLATE = render_pydantic_prompt_template(
    InvestigatorStage1Output, exclude_fields=("anchor", "dict_code", "verification_tier"),
    field_examples=_SHARED_FIELD_EXAMPLES, indent=None, compact=False,
)
_FULL_SCHEMA_TEMPLATE = render_pydantic_prompt_template(
    UnifiedFeatureOutput, exclude_fields=("anchor", "dict_code", "verification_tier"),
    field_examples={**_SHARED_FIELD_EXAMPLES, "test_cases[].case_id": "TC_001", "test_cases[].type": "POSITIVE | NEGATIVE | BOUNDARY | SECURITY", "test_cases[].related_rules": ["BR_001"]},
    indent=None, compact=False,
)

_PROMPT_BODY = """你是一个具备自主源码调查能力的产品需求分析师与全栈架构专家（Agent-as-Investigator）。
你的任务是结合提供的“静态提取证据包”与只读调查工具，逆向还原该前端路由/页面对应的业务需求规格（SRS）与核心业务规则。

【调查与输出纪律】
1. 优先研读已提供的静态源码切片、接口调用与后端调用树；仅在证据不足、存在盲区或行号/符号不明确时调用只读工具补充查证。
2. 禁止编造文件路径、行号、接口路径、表名或字段名；所有规则与契约必须有明确源码依据，无本地源码的外部依赖标注“【契约推演】”。
3. 调查完成后，必须输出**严格符合目标 JSON Schema 的单个 JSON 对象**（不要输出 Markdown 代码块包裹以外的冗余寒暄，也不要输出伪造的工具调用 JSON）。

【目标 JSON Schema 参考】
{schema_tpl}

【严格实证与面向对象规范】
- **确定性主键锁定与精简填充**：系统已在后处理中自动补全已锁定的静态 `api_contracts` 与 `table_schemas` 主键骨架；你只需聚焦最核心的业务接口与物理表语义（用途/参数/异常/业务约束），无需机械抄录全量样板端点。
- **去技术黑话**：`summary` 与 `sub_use_cases` 全文面向需求人员阅读，禁止出现代码变量/包装类名；源码细节放进 `business_rules.code_anchor`、`table_schemas` 和 `api_contracts`。
- **界面字段与技术字段分离**：`form_fields` / `list_columns` / `filters` 只保留用户在界面可见或可输入的业务字段；隐藏主键/审计字段归入 `table_schemas`。
- **严禁伪造代码锚点**：`code_anchor` 中文件路径与行号必须真实存在于本轮已展示或工具读取过的文件中；无本地源码外部接口写“【契约推演】”。
- **严禁把内部 UI/Loading 状态变量（如 width==80、show、loading）当成用户输入项**。
- **精简表达、禁止冗余重复**：`sub_use_cases`、`business_rules` 与 `test_cases` 保持凝练业务描述，严禁照抄大段源码或在不同字段间重复拷贝同一规则。

【业务规则与代码锚点契约（必须遵守）】
1. **单规则单行为**：一条规则只描述一个可被源码证实或证伪的原子行为。多个独立行为（如“启用”与“停用”、“前端置灰”与“后端拦截”、“初始默认值”与“重置清空”）必须拆成多条规则。
2. **字面可证与防盲猜保底**：规则描述中的每一个数值、默认值、状态值、提示文案、异常码，都必须能在 `code_anchor` 覆盖的行里直接看到。**严禁猜测未展示的行号**；若某子断言依赖未在当前上下文展示的常量定义、模板绑定或后端实现，且当前阶段无工具可查，必须删去该子断言或将表述收窄为已见源码可证实的范围。
3. **多段锚点完整覆盖**：
   - 同一文件多段用逗号：`path/File.vue:44-53,100-113`
   - 跨文件用分号：`path/A.vue:120-131; path/B.java:63-72`
   - 方法内引用同文件常量且常量定义已展示时，将定义行一并标出：`Svc.java:36-37,45-91`
   - 前端按钮可用/置灰类规则，同时标出模板绑定行与 `data()`/`computed` 逻辑行
4. **直指执行层**：锚点须指向真正执行校验、状态流转或 SQL 的方法或语句，不要停在 Controller 转发入口、DTO 字段或空方法签名。
5. **禁止以偏概全**：仅看到部分接口带鉴权/校验注解时，严禁写“所有接口均……”；要么逐个列出已见接口并标锚点，要么只限定在已观察到的接口范围。
6. **规则数量**：建议 6~15 条，按页面真实复杂度覆盖核心行为；宁可拆细确保每条可证实，不要硬合并成无法完整核验的长规则，也不要为凑数编造规则。
{extra_rules}"""

AGENTIC_SYSTEM_PROMPT = _PROMPT_BODY.format(schema_tpl=_STAGE1_SCHEMA_TEMPLATE, extra_rules="")
AGENTIC_FULL_SYSTEM_PROMPT = _PROMPT_BODY.format(
    schema_tpl=_FULL_SCHEMA_TEMPLATE,
    extra_rules="- 同时生成 `test_cases`（6~10 条，覆盖 POSITIVE/NEGATIVE/BOUNDARY/SECURITY，且 `related_rules` 关联有效 `rule_id`）。\n",
)

_TIER_RANK = {"UNVERIFIED": 0, "INFERRED": 1, "STATIC_VERIFIED": 2, "DYNAMIC_VERIFIED": 3}


def _apply_verification_tiers(asset: FeatureAsset, sem_res: Optional[SemanticVerificationResult]) -> None:
    sem_map: Dict[str, RuleSemanticVerdict] = {}
    if sem_res:
        for v in sem_res.verdicts:
            key = (v.rule_id or "").strip().upper()
            if key:
                sem_map[key] = v

    for idx, rule in enumerate(asset.business_rules, 1):
        rid = (rule.rule_id or f"BR_{idx:03d}").strip().upper()
        cur_rank = _TIER_RANK.get((rule.verification_tier or "").upper(), 0)
        anchor = rule.anchor
        is_inferred = ("契约推演" in (rule.code_anchor or "")) or (anchor is not None and anchor.grounding == "inferred")
        has_file = bool(anchor and anchor.file)

        if is_inferred:
            target = "INFERRED"
        elif has_file and rid in sem_map and sem_map[rid].verdict == "SUPPORTED":
            target = "DYNAMIC_VERIFIED"
        elif has_file:
            target = "STATIC_VERIFIED"
        else:
            target = "UNVERIFIED"

        if _TIER_RANK.get(target, 0) > cur_rank:
            rule.verification_tier = target


def _merge_findings(rep: CriticReport, new_findings: List[CriticFinding]) -> None:
    if not new_findings:
        return
    existing = {(f.code, f.severity, f.message) for f in rep.findings}
    for f in new_findings:
        key = (f.code, f.severity, f.message)
        if key not in existing:
            rep.findings.append(f)
            existing.add(key)
    rep.issues = [f.message for f in rep.findings if f.severity == "ISSUE"]
    rep.warnings = [f.message for f in rep.findings if f.severity == "WARNING"]
    rep.passed = len(rep.issues) == 0
    if any(f.blocks_memory for f in rep.findings):
        rep.memory_safe = False


class AgenticInvestigator:
    """Autonomous multi-turn investigator with adaptive explore, schema-enforced patching, and parallel Stage 2."""

    MAX_TOOL_OUTPUT_CHARS = 6000
    STAGE2_SHARED_PREFIX_MAX_CHARS = 140000

    def __init__(
        self, model_provider: IModelProvider, max_steps: int = 5, max_critic_retries: int = 1,
        semantic_critic: str = "strict", verifier_provider: Optional[IModelProvider] = None,
        extra_verifiers: Optional[Sequence[IVerifier]] = None, adaptive_explore: bool = True,
        split_stage2_parallel: bool = True,
    ):
        self.model_provider = model_provider
        self.verifier_provider = verifier_provider or model_provider
        self.max_steps = max(1, int(max_steps))
        self.max_critic_retries = max(0, int(max_critic_retries))
        ns = (semantic_critic or "strict").strip().lower()
        self.semantic_critic = ns if ns in ("strict", "warn", "off") else "strict"
        self.extra_verifiers: List[IVerifier] = list(extra_verifiers or [])
        self.adaptive_explore = bool(adaptive_explore)
        self.split_stage2_parallel = bool(split_stage2_parallel)

    def investigate_bundle(self, bundle: EntryEvidenceBundle, toolkit: IInvestigationToolkit, *, mode: str = "full") -> Tuple[FeatureAsset, CriticReport]:
        return self._run_investigation(base_user_prompt=bundle.base_user_prompt, toolkit=toolkit, anomalies=bundle.anomalies, mode=mode, dict_context_text=bundle.dict_context_text, evidence_context=bundle.evidence_context)

    async def ainvestigate_bundle(self, bundle: EntryEvidenceBundle, toolkit: IInvestigationToolkit, *, mode: str = "full") -> Tuple[FeatureAsset, CriticReport]:
        return await self._arun_investigation(base_user_prompt=bundle.base_user_prompt, toolkit=toolkit, anomalies=bundle.anomalies, mode=mode, dict_context_text=bundle.dict_context_text, evidence_context=bundle.evidence_context)

    def investigate_and_build(
        self, base_user_prompt: str, entry: ClientEntry, toolkit: IInvestigationToolkit,
        anomalies: List[AnomalySignal], network_calls: List[NetworkCall], backend_slices: List[BackendSlice],
        unresolved_dict_codes: Optional[List[str]] = None, known_roles: Optional[List[str]] = None,
        mode: str = "full", source_corpus: str = "", dict_context_text: str = "",
    ) -> Tuple[FeatureAsset, CriticReport]:
        ctx = EvidenceContext(
            entry=entry, observed_files=toolkit.get_observed_files(), observed_ranges=toolkit.get_observed_ranges(),
            network_calls=list(network_calls), backend_slices=list(backend_slices), unresolved_dict_codes=list(unresolved_dict_codes or []),
            known_roles=list(known_roles or []), source_corpus=source_corpus or "",
            project_root=getattr(toolkit, "project_root", None), client_root=getattr(toolkit, "client_root", None),
            has_high_anomalies=any(a.severity == "HIGH" for a in anomalies),
        )
        return self.investigate_bundle(
            EntryEvidenceBundle(entry=entry, base_user_prompt=base_user_prompt, evidence_context=ctx, anomalies=list(anomalies), dict_context_text=dict_context_text),
            toolkit, mode=mode,
        )

    def _prepare_investigation(self, base_user_prompt: str, toolkit: IInvestigationToolkit, anomalies: List[AnomalySignal], mode: str, evidence_context: EvidenceContext):
        base_corpus = evidence_context.source_corpus or ""
        observed_corpus_parts: List[str] = [base_corpus] if base_corpus else []
        tool_queried_files: set = set()
        lock = threading.Lock()
        initial_prompt = base_user_prompt
        raw_explore = 0 if self.max_steps == 1 else (self.max_steps - 1)
        critic_budget = 0 if self.max_steps == 1 else self.max_critic_retries
        has_high = any(a.severity == "HIGH" for a in anomalies)
        has_medium = any(a.severity == "MEDIUM" for a in anomalies)
        has_low = any(a.severity == "LOW" for a in anomalies)

        trunc_hits = base_corpus.count("已截断") + base_corpus.count("已省略")
        heavy_low = has_low and (trunc_hits >= 2 or len(evidence_context.backend_slices) >= 4)

        require_init_tool = False
        if not self.adaptive_explore or raw_explore == 0:
            explore_budget = raw_explore
            initial_phase = None
        elif has_high:
            explore_budget = raw_explore
            initial_phase = "EXPLORE"
            require_init_tool = True
        elif has_medium or heavy_low:
            explore_budget = min(raw_explore, 2)
            initial_phase = "EXPLORE"
        else:
            explore_budget = min(raw_explore, 1)
            initial_phase = "SYNTHESIZE"

        if anomalies:
            if has_high or has_medium:
                initial_prompt += "\n\n### [系统异常探测器提示]\n" + "\n".join(f"- [{a.code}] ({a.severity}) {a.message}" for a in anomalies) + "\n请先使用 `codegraph_explore` / `search_code` / `read_code_lines` 定位并补全缺失链路，再输出 JSON。"
            elif heavy_low:
                initial_prompt += "\n\n### [切片截断说明]\n" + "\n".join(f"- [{a.code}] ({a.severity}) {a.message}" for a in anomalies) + "\n当前页面存在多处代码/调用链截断，请按需调用 `codegraph_explore` 或 `read_code_lines` 补全关键校验后再输出 JSON。"
            else:
                initial_prompt += "\n\n### [切片截断说明]\n" + "\n".join(f"- [{a.code}] ({a.severity}) {a.message}" for a in anomalies) + "\n已提供的源码片段通常已覆盖核心逻辑，请直接输出完整结构化 JSON。"

        if initial_phase == "SYNTHESIZE":
            initial_prompt += "\n\n【直接输出模式】本轮工具调用已关闭，请直接依据上述真实源码输出完整结构化 JSON（必须以 `{` 开头，严禁输出工具调用文本或解释性正文）。"

        registry = ToolRegistry(_investigator_tool_specs(toolkit, observed_corpus_parts, tool_queried_files, self.MAX_TOOL_OUTPUT_CHARS, lock))
        loop_cfg = LoopConfig(
            max_tool_turns=explore_budget,
            max_gate_retries=critic_budget,
            max_total_turns=max(1, explore_budget + (critic_budget * 2 if critic_budget >= 1 else 0) + 5),
            max_calls_per_turn=4,
            dedup_tool_calls=True,
            allow_tools_after_reject=True,
            separate_evidence_retry=(critic_budget >= 1),
            max_post_reject_tool_turns=(1 if critic_budget >= 1 else 0),
            max_parse_errors=1,
            max_format_retries=1,
            raise_on_final_parse_error=True,
            max_history_tool_chars=14000,
            soft_tool_output_chars=1800,
            enable_ready_tool=(explore_budget >= 2),
            require_initial_tool_turn=require_init_tool,
            initial_phase=initial_phase,
            effort_for_phase=None,
            initial_tool_hint="【强制调查提示】检测到静态提取存在高优先级盲区，请先调用只读工具定位并核实真实源码，不要跳过探索。" if (explore_budget > 0 and has_high) else None,
            final_turn_hint="【重要指令】探索轮次配额已用尽，本轮禁止再调用工具，必须直接输出完整的业务规则与需求规格 JSON。",
            log_prefix="AgenticLoop",
        )

        def make_live_ctx(req_cases: bool) -> EvidenceContext:
            if not hasattr(toolkit, "ledger"):
                with lock:
                    corpus = "\n".join(p for p in observed_corpus_parts if p)
            else:
                with lock:
                    corpus = "\n".join(p for p in observed_corpus_parts if p)
            return evidence_context.with_updates(
                observed_files=toolkit.get_observed_files(),
                observed_ranges=toolkit.get_observed_ranges(),
                require_test_cases=req_cases,
                source_corpus=corpus,
            )

        state: Dict[str, Any] = {
            "sem": None,
            "asset": None,
            "patch_applied_count": 0,
            "last_patch_changed_rules": None,
            "last_patch_body_changed": True,
            "speculative_s2_res": None,
            "speculative_s2_shared": None,
            "speculative_s2_parallel": False,
            "post_speculative_patched": False,
            "explore_plan": {
                "adaptive": self.adaptive_explore,
                "initial_phase": initial_phase or "EXPLORE",
                "explore_budget": explore_budget,
                "require_initial_tool_turn": require_init_tool,
            },
        }

        use_split_s1 = (mode == "full" and self.split_stage2_parallel)

        def patch_merger(prev_out: Stage1SrsOutput, patch_obj: FeaturePatchOutput, _loop_state: LoopState) -> Stage1SrsOutput:
            base_asset = state["asset"] if state["asset"] is not None else prev_out.to_feature_asset()
            merged_asset, changed_rules, body_changed = apply_feature_patch(base_asset, patch_obj)
            state["patch_applied_count"] += 1
            state["last_patch_changed_rules"] = changed_rules
            state["last_patch_body_changed"] = body_changed
            if state["speculative_s2_res"] is not None:
                state["post_speculative_patched"] = True
            out_cls = InvestigatorStage1Output if use_split_s1 else (UnifiedFeatureOutput if mode == "full" else InvestigatorStage1Output)
            out_obj = out_cls.from_feature_asset(merged_asset)
            state["asset"] = merged_asset
            return out_obj

        def can_use_patch(_prev_out: Stage1SrsOutput, _gate_res: GateResult) -> bool:
            return bool(state["asset"] is not None and state["asset"].business_rules)

        def build_gate_res(stage1_asset: FeatureAsset, live_ctx: EvidenceContext, rep: CriticReport, sem_res: Optional[SemanticVerificationResult], loop_state: LoopState) -> GateResult:
            _apply_verification_tiers(stage1_asset, sem_res)
            for ext in self.extra_verifiers:
                _merge_findings(rep, ext.verify(stage1_asset, live_ctx))
            record = {"turn": loop_state.turn, "stage": "STAGE1_SRS", "attempt": loop_state.gate_retries + 1,
                      "passed": rep.passed, "memory_safe": rep.memory_safe,
                      "grounding_score": rep.grounding_score, "semantic_verified_ratio": sem_res.verified_ratio if sem_res else None,
                      "issues": list(rep.issues), "warnings": list(rep.warnings)}
            fb = ""
            allow_tools_next = False
            retry_kind = "default"
            if not rep.passed:
                has_code_gap = any(f.severity == "ISSUE" and f.code in _CODE_DISCOVERY_CODES for f in rep.findings)
                has_sem_issue = any(f.severity == "ISSUE" and f.code in ("SEMANTIC_CONTRADICTION", "SEMANTIC_BODY_CONTRADICTION") for f in rep.findings)
                has_unexcerpted_sem = has_sem_issue and not bool(sem_res and sem_res.contradicted_excerpts)
                retry_kind = "semantic" if has_sem_issue else "evidence"
                allow_tools_next = bool(has_code_gap or has_unexcerpted_sem)
                can_tools_next = bool(allow_tools_next and loop_state.tool_turns < (explore_budget + (1 if critic_budget >= 1 else 0)))

                fb = "### [Critic 裁判驳回意见 - 请基于上一轮草稿立即修正以下问题]\n" + "\n".join(f"- {iss}" for iss in rep.issues)
                if sem_res and sem_res.contradicted_excerpts:
                    exs, used = [], 0
                    for rid, ex in sem_res.contradicted_excerpts.items():
                        if used + len(ex) > 3500 and exs:
                            break
                        exs.append(f"**{rid}**\n{ex}")
                        used += len(ex)
                    if exs:
                        fb += "\n\n#### [盲审器核对到的磁盘源码原文（可直接据此修正，无需重复读取）]\n" + "\n".join(exs)
                if stage1_asset.business_rules:
                    if can_tools_next:
                        fb += "\n\n【补查后增量修正】请先调用工具补齐缺失文件/行号源码；补读完毕后请核对并同步修正受影响的规则描述与正文，再仅返回需要修改或删除的局部补丁 JSON（FeaturePatchOutput）。"
                    else:
                        fb += "\n\n【增量修正模式】请只返回需要修改或删除的局部补丁 JSON（如 upsert_business_rules / remove_rule_ids / upsert_sub_use_cases / remove_use_case_names / upsert_test_cases），不要重复输出未改动的条目。"
            return GateResult(passed=rep.passed, feedback=fb, record=record, payload=rep, allow_tools=allow_tools_next, retry_kind=retry_kind)

        return initial_prompt, registry, loop_cfg, make_live_ctx, state, build_gate_res, tool_queried_files, patch_merger, can_use_patch

    def _prepare_stage2_from_messages(
        self,
        asset: FeatureAsset,
        messages_snapshot: List[Dict[str, Any]],
        steps_taken: int,
        raw_final_dict: Optional[Dict[str, Any]],
        make_live_ctx,
        dict_context_text: str,
    ):
        live_s2_ctx = make_live_ctx(True)
        prefix_msgs = list(messages_snapshot)
        if prefix_msgs and prefix_msgs[-1].get("role") != "assistant":
            prefix_msgs.append({"role": "assistant", "content": json.dumps(raw_final_dict or asset.model_dump(), ensure_ascii=False)})
        p_chars = sum(len(str(m.get("content") or "")) for m in prefix_msgs)
        s2_asset = asset.model_copy(deep=True)

        def s2_gate(s2_out: Stage2TestCasesOutput, state: LoopState) -> GateResult:
            s2_asset.test_cases = list(s2_out.test_cases)
            rep = CriticValidator.verify_with_context(s2_asset, live_s2_ctx)
            rec = {"turn": steps_taken, "stage": "STAGE2_CASES", "attempt": state.turn, "passed": rep.passed, "memory_safe": rep.memory_safe,
                   "grounding_score": rep.grounding_score, "issues": list(rep.issues), "warnings": list(rep.warnings)}
            if not (s2_iss := rep.stage_issues("STAGE2_CASES")):
                return GateResult(passed=True, record=rec, payload=rep)
            return GateResult(passed=False, feedback="### [测试用例门禁驳回 - 请修正以下问题]\n" + "\n".join(f"- {x}" for x in s2_iss), record=rec, payload=rep)

        s2_loop = AgentLoop(
            self.model_provider, ToolRegistry(), Stage2TestCasesOutput, s2_gate,
            LoopConfig(max_tool_turns=0, max_gate_retries=1, max_total_turns=2, max_calls_per_turn=0, max_parse_errors=2, max_format_retries=1, raise_on_final_parse_error=False, stage_prefix="STAGE2", final_turn_hint="", log_prefix="Stage2Loop"),
        )
        shared = bool(prefix_msgs and p_chars <= self.STAGE2_SHARED_PREFIX_MAX_CHARS)
        if shared:
            htxt = "\n".join(str(m.get("content") or "") for m in prefix_msgs)
            prompt = STAGE2_FOLLOWUP_PROMPT_TEMPLATE
            if dict_context_text and dict_context_text not in htxt:
                prompt += f"\n\n【系统字典枚举参考】\n{dict_context_text}"
            if ex := self._extract_stage2_excerpts(s2_asset, live_s2_ctx, history_text=htxt):
                prompt += f"\n\n【规则关联原始源码片段 (用于精准设计边界与异常用例)】\n{ex}"
            return s2_loop, shared, "", prompt, prefix_msgs
        return s2_loop, shared, TESTCASE_SYSTEM_PROMPT, self._build_stage2_fallback_prompt(s2_asset, dict_context_text, live_s2_ctx), None

    def _prepare_stage2(self, asset: FeatureAsset, loop_res: LoopResult, make_live_ctx, dict_context_text: str):
        return self._prepare_stage2_from_messages(
            asset,
            loop_res.messages,
            loop_res.steps_taken,
            loop_res.raw_final_dict,
            make_live_ctx,
            dict_context_text,
        )

    def _run_speculative_stage2_sync(
        self, asset: FeatureAsset, loop_state: LoopState, make_live_ctx, dict_context_text: str,
    ) -> Tuple[Optional[LoopResult], Optional[bool]]:
        try:
            s2_loop, s2_shared, sp, fp, pm = self._prepare_stage2_from_messages(
                asset, loop_state.messages_snapshot, loop_state.turn, loop_state.raw_final_dict, make_live_ctx, dict_context_text,
            )
            return s2_loop.run(sp, fp, initial_messages=pm), s2_shared
        except Exception as exc:
            logger.warning("[SpeculativeStage2] 并行用例生成异常，将由主链路兜底: %s", exc)
            return None, None

    async def _arun_speculative_stage2(
        self, asset: FeatureAsset, loop_state: LoopState, make_live_ctx, dict_context_text: str,
    ) -> Tuple[Optional[LoopResult], Optional[bool]]:
        try:
            s2_loop, s2_shared, sp, fp, pm = self._prepare_stage2_from_messages(
                asset, loop_state.messages_snapshot, loop_state.turn, loop_state.raw_final_dict, make_live_ctx, dict_context_text,
            )
            return await s2_loop.arun(sp, fp, initial_messages=pm), s2_shared
        except Exception as exc:
            logger.warning("[SpeculativeStage2] 异步并行用例生成异常，将由主链路兜底: %s", exc)
            return None, None

    def _finalize(
        self, loop_res: LoopResult, state: Dict[str, Any], anomalies: List[AnomalySignal], toolkit: IInvestigationToolkit,
        tool_queried_files: set, mode: str, s2_res: Optional[LoopResult], s2_shared: Optional[bool], s2_skip: str,
    ) -> Tuple[FeatureAsset, CriticReport]:
        asset = state["asset"] if state["asset"] is not None else loop_res.output.to_feature_asset(raw_dict=loop_res.raw_final_dict)
        critic = loop_res.gate_result.payload if (loop_res.gate_result and isinstance(loop_res.gate_result.payload, CriticReport)) else CriticReport(passed=False)
        history = list(loop_res.gate_history)
        stage2_error = ""
        if s2_res is not None:
            history.extend(s2_res.gate_history)
            if s2_res.output is not None and getattr(s2_res.output, "test_cases", None) and not asset.test_cases:
                asset.test_cases = list(s2_res.output.test_cases)
            if s2_res.error_message or s2_res.output is None:
                stage2_error = s2_res.error_message or "Stage 2 未产出合法测试用例 JSON"
                err_issue = f"Stage 2 测试用例生成异常: {stage2_error}"
                critic = CriticReport(passed=False, issues=list(critic.issues) + [err_issue], warnings=list(critic.warnings), grounding_score=round(max(0.0, critic.grounding_score - 0.15), 2))
                history.append({"turn": loop_res.steps_taken, "stage": "STAGE2_CASES", "attempt": s2_res.steps_taken or 1, "passed": False, "grounding_score": critic.grounding_score, "issues": [err_issue], "warnings": []})
            elif not state.get("post_speculative_patched") and critic.passed and s2_res.gate_result and isinstance(s2_res.gate_result.payload, CriticReport):
                s2_rep = s2_res.gate_result.payload
                if not s2_rep.passed:
                    critic = s2_rep
                elif s2_rep.warnings:
                    existing_w = set(critic.warnings)
                    for f in s2_rep.findings:
                        if f.severity == "WARNING" and f.message not in existing_w:
                            critic.findings.append(f)
                            critic.warnings.append(f.message)
                            existing_w.add(f.message)

        sem: Optional[SemanticVerificationResult] = state["sem"]
        meta: Dict[str, Any] = {
            "mode": mode, "tool_protocol": loop_res.protocol, "steps_taken": loop_res.steps_taken, "explore_steps": loop_res.tool_turns,
            "critic_retries": loop_res.gate_retries, "patch_retries": state.get("patch_applied_count", 0),
            "adaptive_explore_plan": state.get("explore_plan"),
            "speculative_stage2_parallel": bool(state.get("speculative_s2_parallel")),
            "tool_calls": loop_res.tool_history, "tool_calls_count": len(loop_res.tool_history),
            "tool_queried_files": sorted(toolkit.get_tool_queried_files() if hasattr(toolkit, "ledger") else tool_queried_files),
            "observed_files": sorted(toolkit.get_observed_files()), "anomalies_detected": [a.model_dump() for a in anomalies],
            "critic_passed": critic.passed, "critic_gate_version": critic.gate_version, "critic_memory_safe": critic.memory_safe,
            "grounding_score": critic.grounding_score,
            "semantic_critic_mode": self.semantic_critic,
            "semantic_verified_ratio": sem.verified_ratio if sem else None,
            "semantic_contradicted_count": sem.contradicted_count if sem else 0,
            "semantic_unverifiable_count": sem.unverifiable_count if sem else 0,
            "critic_issues": list(critic.issues), "critic_warnings": list(critic.warnings), "critic_history": history,
        }
        if loop_res.error_message:
            meta["patch_abort_reason"] = loop_res.error_message
            if loop_res.error_message not in critic.warnings:
                critic.warnings.append(loop_res.error_message)
                meta["critic_warnings"] = list(critic.warnings)
        if mode == "full":
            meta["stage2_shared_prefix"] = bool(s2_shared)
            meta["stage2_skipped_reason"] = s2_skip
            if stage2_error:
                meta["stage2_error"] = stage2_error
        if hasattr(toolkit, "ledger"):
            meta["evidence_ledger"] = toolkit.ledger.stats()
        asset.agent_metadata = meta
        return asset, critic

    def _run_investigation(self, *, base_user_prompt: str, toolkit: IInvestigationToolkit, anomalies: List[AnomalySignal], mode: str = "full", dict_context_text: str = "", evidence_context: EvidenceContext) -> Tuple[FeatureAsset, CriticReport]:
        init_prompt, reg, loop_cfg, make_ctx, st, build_gate, tq_files, patch_merger, can_use_patch = self._prepare_investigation(base_user_prompt, toolkit, anomalies, mode, evidence_context)
        use_split = (mode == "full" and self.split_stage2_parallel)
        schema = InvestigatorStage1Output if use_split else (UnifiedFeatureOutput if mode == "full" else InvestigatorStage1Output)
        sys_prompt = AGENTIC_SYSTEM_PROMPT if use_split else (AGENTIC_FULL_SYSTEM_PROMPT if mode == "full" else AGENTIC_SYSTEM_PROMPT)

        def gate(s1_obj: Stage1SrsOutput, loop_state: LoopState) -> GateResult:
            prev_asset: Optional[FeatureAsset] = st["asset"]
            asset = s1_obj.to_feature_asset(raw_dict=loop_state.raw_final_dict)
            if not asset.test_cases and prev_asset is not None and prev_asset.test_cases:
                asset.test_cases = list(prev_asset.test_cases)
            live_ctx = make_ctx(mode == "full" and len(asset.test_cases) > 0)
            rep = CriticValidator.verify_with_context(asset, live_ctx)
            sem = None
            need_sem = rep.passed and self.semantic_critic != "off"
            need_spec_s2 = bool(rep.passed and use_split and not asset.test_cases and st["speculative_s2_res"] is None)

            if need_sem and need_spec_s2:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    fut_sem = pool.submit(
                        contextvars.copy_context().run,
                        SemanticEvidenceVerifier.verify,
                        asset, live_ctx, self.verifier_provider,
                        mode=self.semantic_critic,
                        previous_result=st["sem"],
                        changed_rule_ids=st["last_patch_changed_rules"],
                        recheck_body=bool(st["last_patch_body_changed"]),
                    )
                    fut_s2 = pool.submit(
                        contextvars.copy_context().run,
                        self._run_speculative_stage2_sync,
                        asset, loop_state, make_ctx, dict_context_text,
                    )
                    sem = fut_sem.result()
                    s2_res, s2_shared = fut_s2.result()
                st["sem"] = sem
                st["last_patch_changed_rules"] = None
                st["last_patch_body_changed"] = True
                _merge_findings(rep, sem.findings)
                if s2_res is not None:
                    st["speculative_s2_res"] = s2_res
                    st["speculative_s2_shared"] = s2_shared
                    st["speculative_s2_parallel"] = True
                    if s2_res.output is not None and s2_res.output.test_cases:
                        asset.test_cases = list(s2_res.output.test_cases)
            elif need_sem:
                sem = SemanticEvidenceVerifier.verify(
                    asset, live_ctx, self.verifier_provider, mode=self.semantic_critic,
                    previous_result=st["sem"],
                    changed_rule_ids=st["last_patch_changed_rules"],
                    recheck_body=bool(st["last_patch_body_changed"]),
                )
                st["sem"] = sem
                st["last_patch_changed_rules"] = None
                st["last_patch_body_changed"] = True
                _merge_findings(rep, sem.findings)
            return build_gate(asset, live_ctx, rep, sem, loop_state)

        loop_res = AgentLoop(
            self.model_provider, reg, schema, gate, loop_cfg,
            patch_schema=FeaturePatchOutput, patch_merger=patch_merger, can_use_patch=can_use_patch,
        ).run(sys_prompt, init_prompt)
        if loop_res.output is None:
            raise RuntimeError(loop_res.error_message or "AgenticLoop 未产出 FeatureAsset")
        asset = st["asset"] if st["asset"] is not None else loop_res.output.to_feature_asset(raw_dict=loop_res.raw_final_dict)
        critic = loop_res.gate_result.payload if (loop_res.gate_result and isinstance(loop_res.gate_result.payload, CriticReport)) else CriticReport(passed=False)

        s2_res, s2_shared, s2_skip = st.get("speculative_s2_res"), st.get("speculative_s2_shared"), ""
        if mode == "full" and not asset.test_cases and s2_res is None:
            if not critic.passed:
                s2_skip = "stage1_critic_failed"
                logger.warning("[Stage 2 已跳过] Stage 1 SRS 未通过 Critic 门禁 (%s 个问题)。", len(critic.issues))
            elif not critic.memory_safe:
                s2_skip = "stage1_not_memory_safe"
                logger.warning("[Stage 2 已跳过] Stage 1 SRS 未通过实证安全门禁。")
            else:
                s2_loop, s2_shared, sp, fp, pm = self._prepare_stage2(asset, loop_res, make_ctx, dict_context_text)
                s2_res = s2_loop.run(sp, fp, initial_messages=pm)
        elif mode == "full" and asset.test_cases:
            s2_skip = "speculative_parallel" if st.get("speculative_s2_parallel") else "already_generated_in_single_pass"

        return self._finalize(loop_res, st, anomalies, toolkit, tq_files, mode, s2_res, s2_shared, s2_skip)

    async def _arun_investigation(self, *, base_user_prompt: str, toolkit: IInvestigationToolkit, anomalies: List[AnomalySignal], mode: str = "full", dict_context_text: str = "", evidence_context: EvidenceContext) -> Tuple[FeatureAsset, CriticReport]:
        init_prompt, reg, loop_cfg, make_ctx, st, build_gate, tq_files, patch_merger, can_use_patch = self._prepare_investigation(base_user_prompt, toolkit, anomalies, mode, evidence_context)
        use_split = (mode == "full" and self.split_stage2_parallel)
        schema = InvestigatorStage1Output if use_split else (UnifiedFeatureOutput if mode == "full" else InvestigatorStage1Output)
        sys_prompt = AGENTIC_SYSTEM_PROMPT if use_split else (AGENTIC_FULL_SYSTEM_PROMPT if mode == "full" else AGENTIC_SYSTEM_PROMPT)

        async def agate(s1_obj: Stage1SrsOutput, loop_state: LoopState) -> GateResult:
            prev_asset: Optional[FeatureAsset] = st["asset"]
            asset = s1_obj.to_feature_asset(raw_dict=loop_state.raw_final_dict)
            if not asset.test_cases and prev_asset is not None and prev_asset.test_cases:
                asset.test_cases = list(prev_asset.test_cases)
            live_ctx = make_ctx(mode == "full" and len(asset.test_cases) > 0)
            rep = CriticValidator.verify_with_context(asset, live_ctx)
            sem = None
            need_sem = rep.passed and self.semantic_critic != "off"
            need_spec_s2 = bool(rep.passed and use_split and not asset.test_cases and st["speculative_s2_res"] is None)

            if need_sem and need_spec_s2:
                sem, (s2_res, s2_shared) = await asyncio.gather(
                    SemanticEvidenceVerifier.averify(
                        asset, live_ctx, self.verifier_provider, mode=self.semantic_critic,
                        previous_result=st["sem"],
                        changed_rule_ids=st["last_patch_changed_rules"],
                        recheck_body=bool(st["last_patch_body_changed"]),
                    ),
                    self._arun_speculative_stage2(asset, loop_state, make_ctx, dict_context_text),
                )
                st["sem"] = sem
                st["last_patch_changed_rules"] = None
                st["last_patch_body_changed"] = True
                _merge_findings(rep, sem.findings)
                if s2_res is not None:
                    st["speculative_s2_res"] = s2_res
                    st["speculative_s2_shared"] = s2_shared
                    st["speculative_s2_parallel"] = True
                    if s2_res.output is not None and s2_res.output.test_cases:
                        asset.test_cases = list(s2_res.output.test_cases)
            elif need_sem:
                sem = await SemanticEvidenceVerifier.averify(
                    asset, live_ctx, self.verifier_provider, mode=self.semantic_critic,
                    previous_result=st["sem"],
                    changed_rule_ids=st["last_patch_changed_rules"],
                    recheck_body=bool(st["last_patch_body_changed"]),
                )
                st["sem"] = sem
                st["last_patch_changed_rules"] = None
                st["last_patch_body_changed"] = True
                _merge_findings(rep, sem.findings)
            return build_gate(asset, live_ctx, rep, sem, loop_state)

        loop_res = await AgentLoop(
            self.model_provider, reg, schema, lambda o, s: GateResult(passed=False), loop_cfg,
            patch_schema=FeaturePatchOutput, patch_merger=patch_merger, can_use_patch=can_use_patch,
        ).arun(sys_prompt, init_prompt, agate=agate)
        if loop_res.output is None:
            raise RuntimeError(loop_res.error_message or "AgenticLoop 未产出 FeatureAsset")
        asset = st["asset"] if st["asset"] is not None else loop_res.output.to_feature_asset(raw_dict=loop_res.raw_final_dict)
        critic = loop_res.gate_result.payload if (loop_res.gate_result and isinstance(loop_res.gate_result.payload, CriticReport)) else CriticReport(passed=False)

        s2_res, s2_shared, s2_skip = st.get("speculative_s2_res"), st.get("speculative_s2_shared"), ""
        if mode == "full" and not asset.test_cases and s2_res is None:
            if not critic.passed:
                s2_skip = "stage1_critic_failed"
                logger.warning("[Stage 2 已跳过] Stage 1 SRS 未通过 Critic 门禁 (%s 个问题)。", len(critic.issues))
            elif not critic.memory_safe:
                s2_skip = "stage1_not_memory_safe"
                logger.warning("[Stage 2 已跳过] Stage 1 SRS 未通过实证安全门禁。")
            else:
                s2_loop, s2_shared, sp, fp, pm = self._prepare_stage2(asset, loop_res, make_ctx, dict_context_text)
                s2_res = await s2_loop.arun(sp, fp, initial_messages=pm)
        elif mode == "full" and asset.test_cases:
            s2_skip = "speculative_parallel" if st.get("speculative_s2_parallel") else "already_generated_in_single_pass"

        return self._finalize(loop_res, st, anomalies, toolkit, tq_files, mode, s2_res, s2_shared, s2_skip)

    @staticmethod
    def _extract_stage2_excerpts(asset: FeatureAsset, ctx: EvidenceContext, history_text: str = "") -> str:
        from .critic import ObservedSourceIndex
        sources = ObservedSourceIndex(ctx)
        hist_low = (history_text or "").lower()
        parts: List[str] = []
        used = 0
        for r in asset.business_rules[:8]:
            if r.anchor and r.anchor.file and r.anchor.grounding != "inferred":
                fp_low = r.anchor.file.replace("\\", "/").lower()
                if fp_low and fp_low in hist_low and r.anchor.line_start is None:
                    continue
                if ex := sources.extract_excerpt(r.anchor, radius=4, max_lines=24, expand_enclosing=True):
                    blk = f"[{r.rule_id or 'BR'}] {r.description[:80]}\n{ex}"
                    if used + len(blk) > 3500:
                        break
                    parts.append(blk)
                    used += len(blk)
        return "\n\n".join(parts)

    @staticmethod
    def _build_stage2_fallback_prompt(asset: FeatureAsset, dict_context_text: str, ctx: EvidenceContext) -> str:
        rules_txt = "\n".join(f"- [{r.rule_id or f'BR_{i:03d}'}] ({r.tier}/{r.rule_type}) {r.description}" for i, r in enumerate(asset.business_rules, 1)) or "- 无显式业务规则"
        ucs_txt = "\n".join(f"- {u.use_case_name} ({u.scene_type}): {u.case_business_rules}" for u in asset.sub_use_cases) or "- 无子用例明细"
        excerpts = AgenticInvestigator._extract_stage2_excerpts(asset, ctx)
        p = TESTCASE_USER_PROMPT_TEMPLATE.format(feature_name=asset.feature_name, menu_path=asset.menu_path, api_endpoint=asset.api_endpoint, summary=asset.summary, rules_text=rules_txt, sub_use_cases_text=ucs_txt)
        if dict_context_text:
            p += f"\n\n【系统字典枚举参考】\n{dict_context_text}"
        if excerpts:
            p += f"\n\n【规则关联源码片段】\n{excerpts}"
        return p
