"""Agent-as-Investigator engine with single-pass full synthesis and sync/async execution."""
from __future__ import annotations

import json
import logging
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple

from pydantic import AliasChoices, BaseModel, Field

from ..client.base import ClientEntry, NetworkCall
from ..config import EntryEvidenceBundle
from ..graph.graph_slicer import BackendSlice
from ..model.entities import FeatureAsset, Stage1SrsOutput, Stage2TestCasesOutput, UnifiedFeatureOutput
from ..model.prompts import STAGE2_FOLLOWUP_PROMPT_TEMPLATE, TESTCASE_SYSTEM_PROMPT, TESTCASE_USER_PROMPT_TEMPLATE
from ..model.provider import IModelProvider
from ..model.schema_prompt import render_pydantic_prompt_template
from .anomaly_detector import AnomalySignal
from .critic import CriticFinding, CriticReport, CriticValidator, EvidenceContext, IVerifier, ObservedSourceIndex
from .loop import AgentLoop, GateResult, LoopConfig, LoopResult, LoopState
from .semantic_verifier import SemanticEvidenceVerifier, SemanticVerificationResult
from .tool_registry import ToolRegistry, ToolSpec
from .toolkit import IInvestigationToolkit

logger = logging.getLogger(__name__)
InvestigatorStage1Output = Stage1SrsOutput


class CodeGraphExploreArgs(BaseModel):
    query: str = Field(default="", description="符号名或路径关键字", validation_alias=AliasChoices("query", "keyword", "symbol"))


class ReadCodeLinesArgs(BaseModel):
    file_path: str = Field(default="", description="工程内源码相对路径", validation_alias=AliasChoices("file_path", "file", "rel_path", "path"))
    start: int = Field(default=1, description="起始行号 (1-based)", validation_alias=AliasChoices("start", "start_line"))
    end: int = Field(default=120, description="结束行号 (单次最多 200 行)", validation_alias=AliasChoices("end", "end_line"))


class SearchCodeArgs(BaseModel):
    keyword: str = Field(default="", description="待搜索的关键字或正则表达式", validation_alias=AliasChoices("keyword", "query"))
    scope: str = Field(default="all", description="搜索范围: all | client | backend")
    path_glob: str = Field(default="", description="可选文件路径通配符过滤，如 '*.java' 或 'src/api/*'")
    regex: bool = Field(default=False, description="是否将 keyword 作为正则表达式匹配")
    context_lines: int = Field(default=0, description="命中行前后附带的上下文行数 (0~5，需要看调用上下文时传 2)")


class OutlineFileArgs(BaseModel):
    file_path: str = Field(default="", description="工程内源码相对路径", validation_alias=AliasChoices("file_path", "file", "rel_path", "path"))


def _investigator_tool_specs(
    toolkit: Optional[IInvestigationToolkit], observed_corpus_parts: Optional[List[str]] = None,
    tool_queried_files: Optional[set] = None, max_output_chars: int = 8000, state_lock: Optional[threading.Lock] = None,
) -> List[ToolSpec]:
    lock = state_lock or threading.Lock()

    def _wrap(tool_name: str, raw_file_hint: str, fn) -> str:
        assert toolkit is not None
        before = toolkit.get_observed_files()
        res_text = fn()
        after = toolkit.get_observed_files()
        with lock:
            if not hasattr(toolkit, "ledger"):
                if tool_queried_files is not None:
                    if tool_name == "read_code_lines":
                        if (fp := raw_file_hint.strip().replace("\\", "/")) and not res_text.startswith("[read_code_lines]"):
                            tool_queried_files.add(fp)
                    elif tool_name != "outline_file":
                        tool_queried_files.update(nf.replace("\\", "/") for nf in (after - before) if "/" in nf or "." in nf)
                if observed_corpus_parts is not None and tool_name != "outline_file":
                    observed_corpus_parts.append(res_text[:max_output_chars])
        return res_text

    return [
        ToolSpec("codegraph_explore", "【首选】在 CodeGraph 图谱中按函数/接口/命令名检索定义体及上下游 2 跳调用链（追踪后端逻辑与跨文件调用时优先使用，避免整段翻读大文件）",
                 CodeGraphExploreArgs, lambda a: _wrap("codegraph_explore", "", lambda: toolkit.codegraph_explore(a.query)), max_output_chars, True),
        ToolSpec("read_code_lines", "按行号范围只读查看工程内指定源码文件内容（补读被截断的方法/SQL/配置文件）",
                 ReadCodeLinesArgs, lambda a: _wrap("read_code_lines", a.file_path, lambda: toolkit.read_code_lines(file_path=a.file_path, start=a.start, end=a.end)), max_output_chars, True),
        ToolSpec("search_code", "在工程源码中按关键字/正则检索匹配行（支持 context_lines=2 查看上下文；用于补查 Store、权限码、字典、XML SQL 等）",
                 SearchCodeArgs, lambda a: _wrap("search_code", "", lambda: toolkit.search_code(keyword=a.keyword, scope=a.scope, path_glob=a.path_glob, regex=a.regex, context_lines=a.context_lines)), max_output_chars, True),
        ToolSpec("outline_file", "查看指定文件的符号与行号大纲（定位大文件中函数/组件起止行后再精准调用 read_code_lines）",
                 OutlineFileArgs, lambda a: _wrap("outline_file", a.file_path, lambda: toolkit.outline_file(a.file_path)), max_output_chars, True),
    ]


_SHARED_FIELD_EXAMPLES = {
    "summary": "1-2句话简要描述该模块的功能定位和作用（业务语言，勿暴露代码变量名）",
    "sub_use_cases[].actors": "参与者角色 (仅引用已实证的角色/权限标识；免登录公开页写'匿名访客 / 免登录用户'；若无角色绑定实证则统一写'具备「当前菜单」访问权限的已登录用户（具体绑定角色由系统权限管理动态配置）'，严禁臆造具体岗位名称)",
    "sub_use_cases[].need_flowchart": True,
    "sub_use_cases[].flow_mermaid": "flowchart LR\n  A[步骤1] --> B[步骤2]",
    "sub_use_cases[].scene_type": "LIST | FORM | CUSTOM_PAGE | BACKGROUND",
    "table_schemas[].key_columns": ["col1", "col2"],
    "api_contracts[].endpoint": "POST /sys/dept/save.do",
    "business_rules[].rule_id": "BR_001",
    "business_rules[].code_anchor": "真实相对路径:起始行-结束行；无本地源码的外部接口写【契约推演】",
}
_STAGE1_SCHEMA_TEMPLATE = render_pydantic_prompt_template(InvestigatorStage1Output, exclude_fields=("anchor", "dict_code", "verification_tier"), field_examples=_SHARED_FIELD_EXAMPLES)
_FULL_SCHEMA_TEMPLATE = render_pydantic_prompt_template(
    UnifiedFeatureOutput, exclude_fields=("anchor", "dict_code", "verification_tier"),
    field_examples={**_SHARED_FIELD_EXAMPLES, "test_cases[].case_id": "TC_001", "test_cases[].type": "POSITIVE | NEGATIVE | BOUNDARY | SECURITY", "test_cases[].related_rules": ["BR_001"]},
)

_PROMPT_BODY = """你是一个具备自主源码调查能力的产品需求分析师与全栈架构专家（Agent-as-Investigator）。
你的产出物是给**产品经理/需求人员（BA/PM）**阅读的【功能需求规格说明书（SRS）】，同时在附录保留技术溯源信息。

【自主调查与取证原则】
1. **当上下文存在盲区、关键方法/SQL被截断、或存在间接调用（如 store.dispatch、API 封装、IPC/RPC 命令）时**：
   按需调用只读工具主动取证（每轮最多并发 4 个工具；若证据已清晰，直接输出 JSON，避免机械翻页）：
   - **追踪后端接口/命令/服务实现与调用链时，首选 `codegraph_explore`**（1 次调用即可返回目标符号定义体 + 上下游 2 跳调用链）；
   - **大文件需先定位函数行号时用 `outline_file`**，**仅需补读特定小段区间时**用 `read_code_lines` 定向精读，不要从头到尾整文件分页读取；
   - **仅在图谱未命中或需全局搜字面量/正则/SQL/配置时**，使用 `search_code`（可传 `context_lines=2`）；
   - **取证完毕后可调用 `ready_to_draft` 切换至终稿模式**，或当证据已清晰时直接输出 JSON。

2. **当证据充足时，直接输出完整结果 JSON**（结构化生成 `sub_use_cases` 以对齐需求团队功能用例模板）：
   - **子用例自动拆分原则**：若页面同时包含“列表/筛选”和“新增/编辑表单弹窗”，拆分为 `LIST` 与 `FORM`；仅列表页输出 `LIST`；仅表单/登录页输出 `FORM`；首页/统计图页输出 `CUSTOM_PAGE`；定时任务/纯后端任务输出 `BACKGROUND`。
   - **流程图判定**：仅当用例涉及多角色协作(≥2角色)、条件分支、异常处理(重试/回滚)或跨模块流转时，`need_flowchart=true` 并输出 `flow_mermaid`。

   最终输出 JSON 结构（由 Pydantic 契约自动生成）：
{schema_tpl}

【严格实证与面向对象规范】
- **确定性主键锁定**：若上下文提供了【已锁定的确定性主键骨架】，`api_contracts` 与 `table_schemas` 必须直接复用其中精确 `endpoint` 与物理 `table_name`。
- **去技术黑话**：`summary` 与 `sub_use_cases` 全文面向需求人员阅读，禁止出现代码变量/包装类名；源码细节放进 `business_rules.code_anchor`、`table_schemas` 和 `api_contracts`。
- **界面字段与技术字段分离**：`form_fields` / `list_columns` / `filters` 只保留用户在界面可见或可输入的业务字段；隐藏主键/审计字段归入 `table_schemas`。
- **严禁伪造代码锚点**：`code_anchor` 中文件路径与行号必须真实存在于本轮已展示或工具读取过的文件中；无本地源码外部接口写“【契约推演】”。
- **严禁把内部 UI/Loading 状态变量（如 width==80、show、loading）当成用户输入项**。
- `business_rules` 提炼 5~10 条最核心规则用于附录溯源。
{extra_rules}"""

AGENTIC_SYSTEM_PROMPT = _PROMPT_BODY.format(schema_tpl=_STAGE1_SCHEMA_TEMPLATE, extra_rules="")
AGENTIC_FULL_SYSTEM_PROMPT = _PROMPT_BODY.format(
    schema_tpl=_FULL_SCHEMA_TEMPLATE,
    extra_rules="- `test_cases`：同步产出 6~10 条端到端测试用例，覆盖 `POSITIVE | NEGATIVE | BOUNDARY | SECURITY` 四类，每条在 `related_rules` 关联对应 `BR_xxx`。",
)


def _apply_verification_tiers(asset: FeatureAsset, sem_res: Optional[SemanticVerificationResult]) -> None:
    supported = {v.rule_id for v in (sem_res.verdicts if sem_res else []) if v.verdict == "SUPPORTED"}
    for idx, rule in enumerate(asset.business_rules, 1):
        if rule.verification_tier == "EXECUTED":
            continue
        atxt = (rule.code_anchor or "").strip()
        if "契约推演" in atxt or (not atxt and rule.anchor is None):
            rule.verification_tier = "INFERRED"
        elif (rule.rule_id or f"BR_{idx}") in supported or (rule.rule_id and rule.rule_id in supported):
            rule.verification_tier = "SEMANTIC"
        else:
            rule.verification_tier = "ANCHOR"


def _merge_findings(rep: CriticReport, new_findings: List[CriticFinding]) -> None:
    if not new_findings:
        return
    ni = [f.message for f in new_findings if f.severity == "ISSUE"]
    nw = [f.message for f in new_findings if f.severity == "WARNING"]
    rep.findings.extend(new_findings)
    rep.issues.extend(ni)
    rep.warnings.extend(nw)
    rep.passed = len(rep.issues) == 0
    rep.memory_safe = rep.passed and not any(f.blocks_memory for f in rep.findings)
    if ni:
        rep.grounding_score = round(max(0.0, rep.grounding_score - 0.15 * len(ni)), 2)


class AgenticInvestigator:
    """Autonomous multi-turn investigator with single-pass full synthesis and sync/async paths."""

    MAX_TOOL_OUTPUT_CHARS = 8000
    STAGE2_SHARED_PREFIX_MAX_CHARS = 60000

    def __init__(
        self, model_provider: IModelProvider, max_steps: int = 5, max_critic_retries: int = 1,
        semantic_critic: str = "strict", verifier_provider: Optional[IModelProvider] = None,
        extra_verifiers: Optional[Sequence[IVerifier]] = None,
    ):
        self.model_provider = model_provider
        self.verifier_provider = verifier_provider or model_provider
        self.max_steps = max(1, int(max_steps))
        self.max_critic_retries = max(0, int(max_critic_retries))
        ns = (semantic_critic or "strict").strip().lower()
        self.semantic_critic = ns if ns in ("strict", "warn", "off") else "strict"
        self.extra_verifiers: List[IVerifier] = list(extra_verifiers or [])

    def investigate_bundle(self, bundle: EntryEvidenceBundle, toolkit: IInvestigationToolkit, *, mode: str = "full") -> Tuple[FeatureAsset, CriticReport]:
        return self._run_investigation(base_user_prompt=bundle.base_user_prompt, toolkit=toolkit, anomalies=bundle.anomalies,
                                       mode=mode, dict_context_text=bundle.dict_context_text, evidence_context=bundle.evidence_context)

    async def ainvestigate_bundle(self, bundle: EntryEvidenceBundle, toolkit: IInvestigationToolkit, *, mode: str = "full") -> Tuple[FeatureAsset, CriticReport]:
        return await self._arun_investigation(base_user_prompt=bundle.base_user_prompt, toolkit=toolkit, anomalies=bundle.anomalies,
                                              mode=mode, dict_context_text=bundle.dict_context_text, evidence_context=bundle.evidence_context)

    def investigate_and_build(
        self, base_user_prompt: str, entry: ClientEntry, toolkit: IInvestigationToolkit, anomalies: List[AnomalySignal],
        network_calls: List[NetworkCall], backend_slices: List[BackendSlice], mode: str = "full", dict_context_text: str = "",
        unresolved_dict_codes: Optional[List[str]] = None, known_roles: Optional[List[str]] = None,
        source_corpus: Optional[str] = None, evidence_context: Optional[EvidenceContext] = None,
    ) -> Tuple[FeatureAsset, CriticReport]:
        ctx = evidence_context if evidence_context is not None else EvidenceContext(
            observed_files=toolkit.get_observed_files(), observed_ranges=toolkit.get_observed_ranges(),
            network_calls=list(network_calls), backend_slices=list(backend_slices), unresolved_dict_codes=list(unresolved_dict_codes or []),
            known_roles=list(known_roles or []), source_corpus=source_corpus or "",
            project_root=getattr(toolkit, "project_root", None), client_root=getattr(toolkit, "client_root", None),
        )
        return self.investigate_bundle(
            EntryEvidenceBundle(entry=entry, base_user_prompt=base_user_prompt, evidence_context=ctx, anomalies=list(anomalies),
                                network_calls=list(network_calls), backend_slices=list(backend_slices), dict_context_text=dict_context_text),
            toolkit, mode=mode,
        )

    def _prepare_investigation(self, base_user_prompt: str, toolkit: IInvestigationToolkit, anomalies: List[AnomalySignal], mode: str, evidence_context: EvidenceContext):
        base_corpus = evidence_context.source_corpus or ""
        observed_corpus_parts: List[str] = [base_corpus] if base_corpus else []
        tool_queried_files: set = set()
        lock = threading.Lock()
        initial_prompt = base_user_prompt
        if anomalies:
            initial_prompt += "\n\n### [系统异常探测器提示]\n" + "\n".join(f"- [{a.code}] ({a.severity}) {a.message}" for a in anomalies) + "\n建议优先使用 `codegraph_explore` / `search_code` / `read_code_lines` 补全缺失链路。"

        explore_budget = 0 if self.max_steps == 1 else (self.max_steps - 1)
        critic_budget = 0 if self.max_steps == 1 else self.max_critic_retries
        has_high = any(a.severity == "HIGH" for a in anomalies)
        registry = ToolRegistry(_investigator_tool_specs(toolkit, observed_corpus_parts, tool_queried_files, self.MAX_TOOL_OUTPUT_CHARS, lock))
        loop_cfg = LoopConfig(
            max_tool_turns=explore_budget, max_gate_retries=critic_budget, max_total_turns=max(1, explore_budget + critic_budget + 3),
            max_calls_per_turn=4, dedup_tool_calls=True, allow_tools_after_reject=True, max_parse_errors=1, raise_on_final_parse_error=True,
            enable_ready_tool=True, effort_for_phase=lambda ph, t: "none" if (ph == "EXPLORE" and t == 1 and explore_budget > 0 and has_high) else None,
            initial_tool_hint="【快速调查提示】检测到静态提取存在高优先级盲区，请优先调用只读工具补全接口或规则。" if (explore_budget > 0 and has_high) else None,
            final_turn_hint="【重要指令】探索轮次配额已用尽，本轮禁止再调用工具，必须直接输出完整的业务规则与需求规格 JSON。", log_prefix="AgenticLoop",
        )

        def make_live_ctx(req_cases: bool) -> EvidenceContext:
            if hasattr(toolkit, "ledger"):
                corpus = toolkit.get_source_corpus() or base_corpus
            else:
                with lock:
                    corpus = "\n".join(p for p in observed_corpus_parts if p)
            return evidence_context.with_updates(observed_files=toolkit.get_observed_files(), observed_ranges=toolkit.get_observed_ranges(), require_test_cases=req_cases, source_corpus=corpus)

        state: Dict[str, Any] = {"sem": None, "asset": None}

        def build_gate_res(stage1_asset: FeatureAsset, live_ctx: EvidenceContext, rep: CriticReport, sem_res: Optional[SemanticVerificationResult], loop_state: LoopState) -> GateResult:
            _apply_verification_tiers(stage1_asset, sem_res)
            if rep.passed and self.extra_verifiers:
                for v in self.extra_verifiers:
                    _merge_findings(rep, v.verify(stage1_asset, live_ctx) or [])
            state["asset"] = stage1_asset
            record = {"turn": loop_state.turn, "stage": "STAGE1_SRS", "passed": rep.passed, "memory_safe": rep.memory_safe,
                      "grounding_score": rep.grounding_score, "semantic_verified_ratio": sem_res.verified_ratio if sem_res else None,
                      "issues": list(rep.issues), "warnings": list(rep.warnings)}
            fb = ""
            if not rep.passed:
                fb = "### [Critic 裁判驳回意见 - 请基于上一轮草稿立即修正以下问题]\n" + "\n".join(f"- {iss}" for iss in rep.issues)
                if sem_res and sem_res.contradicted_excerpts:
                    exs, used = [], 0
                    for ex in sem_res.contradicted_excerpts.values():
                        if used + len(ex) > 3000 and exs:
                            break
                        exs.append(ex)
                        used += len(ex)
                    if exs:
                        fb += "\n\n#### [盲审器核对到的磁盘源码原文（可直接据此修正，无需重复读取）]\n" + "\n".join(exs)
            return GateResult(passed=rep.passed, feedback=fb, record=record, payload=rep, allow_tools=not rep.passed and loop_state.tool_turns < explore_budget)

        return initial_prompt, registry, loop_cfg, make_live_ctx, state, build_gate_res, tool_queried_files

    def _prepare_stage2(self, asset: FeatureAsset, loop_res: LoopResult, make_live_ctx, dict_context_text: str):
        live_s2_ctx = make_live_ctx(True)
        prefix_msgs = list(loop_res.messages)
        if prefix_msgs and prefix_msgs[-1].get("role") != "assistant":
            prefix_msgs.append({"role": "assistant", "content": json.dumps(loop_res.raw_final_dict or asset.model_dump(), ensure_ascii=False)})
        p_chars = sum(len(str(m.get("content") or "")) for m in prefix_msgs)

        def s2_gate(s2_out: Stage2TestCasesOutput, state: LoopState) -> GateResult:
            asset.test_cases = list(s2_out.test_cases)
            rep = CriticValidator.verify_with_context(asset, live_s2_ctx)
            rec = {"turn": loop_res.steps_taken, "stage": "STAGE2_CASES", "attempt": state.turn, "passed": rep.passed, "memory_safe": rep.memory_safe,
                   "grounding_score": rep.grounding_score, "issues": list(rep.issues), "warnings": list(rep.warnings)}
            if not (s2_iss := rep.stage_issues("STAGE2_CASES")):
                return GateResult(passed=True, record=rec, payload=rep)
            logger.warning("[Stage 2 Critic 驳回 第 %s/2 次] 发现 %s 个用例问题，自动重写...", state.turn, len(s2_iss))
            return GateResult(passed=False, feedback="### [上次用例生成被 Critic 驳回 - 请逐项修正]\n" + "\n".join(f"- {iss}" for iss in s2_iss), record=rec, payload=rep)

        s2_loop = AgentLoop(
            self.model_provider, ToolRegistry(), Stage2TestCasesOutput, s2_gate,
            LoopConfig(max_tool_turns=0, max_gate_retries=1, max_total_turns=2, max_calls_per_turn=0, max_parse_errors=2, raise_on_final_parse_error=False, final_turn_hint="", log_prefix="Stage2Loop"),
        )
        shared = bool(prefix_msgs and p_chars <= self.STAGE2_SHARED_PREFIX_MAX_CHARS)
        if shared:
            htxt = "\n".join(str(m.get("content") or "") for m in prefix_msgs)
            prompt = STAGE2_FOLLOWUP_PROMPT_TEMPLATE
            if dict_context_text and dict_context_text not in htxt:
                prompt += f"\n\n【系统字典枚举参考】\n{dict_context_text}"
            if ex := self._extract_stage2_excerpts(asset, live_s2_ctx, history_text=htxt):
                prompt += f"\n\n【规则关联原始源码片段 (用于精准设计边界与异常用例)】\n{ex}"
            return s2_loop, shared, "", prompt, prefix_msgs
        return s2_loop, shared, TESTCASE_SYSTEM_PROMPT, self._build_stage2_fallback_prompt(asset, dict_context_text, live_s2_ctx), None

    def _finalize(
        self, loop_res: LoopResult, state: Dict[str, Any], anomalies: List[AnomalySignal], toolkit: IInvestigationToolkit,
        tool_queried_files: set, mode: str, s2_res: Optional[LoopResult], stage2_shared_prefix: Optional[bool], stage2_skipped_reason: str,
    ) -> Tuple[FeatureAsset, CriticReport]:
        asset: FeatureAsset = state["asset"] if state["asset"] is not None else loop_res.output.to_feature_asset(raw_dict=loop_res.raw_final_dict)
        critic: CriticReport = loop_res.gate_result.payload if (loop_res.gate_result and isinstance(loop_res.gate_result.payload, CriticReport)) else CriticReport(passed=False, issues=["未执行校验"])
        history = list(loop_res.gate_history)
        stage2_error = ""
        if s2_res is not None:
            history.extend(s2_res.gate_history)
            if s2_res.error_message or s2_res.output is None:
                stage2_error = s2_res.error_message or "Stage 2 未产出合法测试用例 JSON"
                err_issue = f"Stage 2 测试用例生成异常: {stage2_error}"
                critic = CriticReport(passed=False, issues=list(critic.issues) + [err_issue], warnings=list(critic.warnings), grounding_score=round(max(0.0, critic.grounding_score - 0.15), 2))
                history.append({"turn": loop_res.steps_taken, "stage": "STAGE2_CASES", "attempt": s2_res.steps_taken or 1, "passed": False, "grounding_score": critic.grounding_score, "issues": [err_issue], "warnings": []})
            elif s2_res.gate_result and isinstance(s2_res.gate_result.payload, CriticReport):
                critic = s2_res.gate_result.payload

        sem: Optional[SemanticVerificationResult] = state["sem"]
        meta: Dict[str, Any] = {
            "mode": mode, "tool_protocol": loop_res.protocol, "steps_taken": loop_res.steps_taken, "explore_steps": loop_res.tool_turns,
            "critic_retries": loop_res.gate_retries, "tool_calls": loop_res.tool_history, "tool_calls_count": len(loop_res.tool_history),
            "tool_queried_files": sorted(toolkit.get_tool_queried_files() if hasattr(toolkit, "ledger") else tool_queried_files),
            "observed_files": sorted(toolkit.get_observed_files()), "anomalies_detected": [a.model_dump() for a in anomalies],
            "critic_passed": critic.passed, "critic_gate_version": critic.gate_version, "critic_memory_safe": critic.memory_safe,
            "critic_first_pass": bool(history and history[0]["passed"]), "critic_history": history, "grounding_score": critic.grounding_score,
            "semantic_critic_mode": self.semantic_critic, "semantic_verified_ratio": sem.verified_ratio if sem else None,
            "semantic_verdicts": [v.model_dump() for v in sem.verdicts] if sem else [], "critic_issues": critic.issues, "critic_warnings": critic.warnings,
        }
        if stage2_shared_prefix is not None:
            meta["stage2_shared_prefix"] = stage2_shared_prefix
        if stage2_skipped_reason:
            meta["stage2_skipped_reason"] = stage2_skipped_reason
        if stage2_error:
            meta["stage2_error"] = stage2_error
        asset.agent_metadata = meta
        return asset, critic

    def _run_investigation(self, *, base_user_prompt: str, toolkit: IInvestigationToolkit, anomalies: List[AnomalySignal], mode: str = "full", dict_context_text: str = "", evidence_context: EvidenceContext) -> Tuple[FeatureAsset, CriticReport]:
        init_prompt, reg, loop_cfg, make_ctx, st, build_gate, tq_files = self._prepare_investigation(base_user_prompt, toolkit, anomalies, mode, evidence_context)
        schema = UnifiedFeatureOutput if mode == "full" else InvestigatorStage1Output
        sys_prompt = AGENTIC_FULL_SYSTEM_PROMPT if mode == "full" else AGENTIC_SYSTEM_PROMPT

        def gate(s1_obj: Stage1SrsOutput, loop_state: LoopState) -> GateResult:
            asset = s1_obj.to_feature_asset(raw_dict=loop_state.raw_final_dict)
            live_ctx = make_ctx(mode == "full" and len(asset.test_cases) > 0)
            rep = CriticValidator.verify_with_context(asset, live_ctx)
            sem = None
            if rep.passed and self.semantic_critic != "off":
                sem = SemanticEvidenceVerifier.verify(asset, live_ctx, self.verifier_provider, mode=self.semantic_critic)
                st["sem"] = sem
                _merge_findings(rep, sem.findings)
            return build_gate(asset, live_ctx, rep, sem, loop_state)

        loop_res = AgentLoop(self.model_provider, reg, schema, gate, loop_cfg).run(sys_prompt, init_prompt)
        if loop_res.output is None:
            raise RuntimeError(loop_res.error_message or "AgenticLoop 未产出 FeatureAsset")
        asset = st["asset"] if st["asset"] is not None else loop_res.output.to_feature_asset(raw_dict=loop_res.raw_final_dict)
        critic = loop_res.gate_result.payload if (loop_res.gate_result and isinstance(loop_res.gate_result.payload, CriticReport)) else CriticReport(passed=False)

        s2_res, s2_shared, s2_skip = None, None, ""
        if mode == "full" and not asset.test_cases:
            if not critic.passed:
                s2_skip = "stage1_critic_failed"
                logger.warning("[Stage 2 已跳过] Stage 1 SRS 未通过 Critic 门禁 (%s 个问题)。", len(critic.issues))
            else:
                s2_loop, s2_shared, sp, fp, pm = self._prepare_stage2(asset, loop_res, make_ctx, dict_context_text)
                s2_res = s2_loop.run(sp, fp, initial_messages=pm)
        return self._finalize(loop_res, st, anomalies, toolkit, tq_files, mode, s2_res, s2_shared, s2_skip)

    async def _arun_investigation(self, *, base_user_prompt: str, toolkit: IInvestigationToolkit, anomalies: List[AnomalySignal], mode: str = "full", dict_context_text: str = "", evidence_context: EvidenceContext) -> Tuple[FeatureAsset, CriticReport]:
        init_prompt, reg, loop_cfg, make_ctx, st, build_gate, tq_files = self._prepare_investigation(base_user_prompt, toolkit, anomalies, mode, evidence_context)
        schema = UnifiedFeatureOutput if mode == "full" else InvestigatorStage1Output
        sys_prompt = AGENTIC_FULL_SYSTEM_PROMPT if mode == "full" else AGENTIC_SYSTEM_PROMPT

        async def agate(s1_obj: Stage1SrsOutput, loop_state: LoopState) -> GateResult:
            asset = s1_obj.to_feature_asset(raw_dict=loop_state.raw_final_dict)
            live_ctx = make_ctx(mode == "full" and len(asset.test_cases) > 0)
            rep = CriticValidator.verify_with_context(asset, live_ctx)
            sem = None
            if rep.passed and self.semantic_critic != "off":
                sem = await SemanticEvidenceVerifier.averify(asset, live_ctx, self.verifier_provider, mode=self.semantic_critic)
                st["sem"] = sem
                _merge_findings(rep, sem.findings)
            return build_gate(asset, live_ctx, rep, sem, loop_state)

        loop_res = await AgentLoop(self.model_provider, reg, schema, lambda o, s: GateResult(passed=False), loop_cfg).arun(sys_prompt, init_prompt, agate=agate)
        if loop_res.output is None:
            raise RuntimeError(loop_res.error_message or "AgenticLoop 未产出 FeatureAsset")
        asset = st["asset"] if st["asset"] is not None else loop_res.output.to_feature_asset(raw_dict=loop_res.raw_final_dict)
        critic = loop_res.gate_result.payload if (loop_res.gate_result and isinstance(loop_res.gate_result.payload, CriticReport)) else CriticReport(passed=False)

        s2_res, s2_shared, s2_skip = None, None, ""
        if mode == "full" and not asset.test_cases:
            if not critic.passed:
                s2_skip = "stage1_critic_failed"
                logger.warning("[Stage 2 已跳过] Stage 1 SRS 未通过 Critic 门禁 (%s 个问题)。", len(critic.issues))
            else:
                s2_loop, s2_shared, sp, fp, pm = self._prepare_stage2(asset, loop_res, make_ctx, dict_context_text)
                s2_res = await s2_loop.arun(sp, fp, initial_messages=pm)
        return self._finalize(loop_res, st, anomalies, toolkit, tq_files, mode, s2_res, s2_shared, s2_skip)

    @staticmethod
    def _extract_stage2_excerpts(asset: FeatureAsset, evidence_context: Optional[EvidenceContext], *, history_text: str = "", max_chars: int = 3500) -> str:
        if evidence_context is None or not asset.business_rules:
            return ""
        sources = ObservedSourceIndex(evidence_context)
        if not sources.on_disk:
            return ""
        blocks, used = [], 0
        for idx, r in enumerate(asset.business_rules, 1):
            if r.anchor is None or r.anchor.grounding == "inferred":
                continue
            if not (ex := sources.extract_excerpt(r.anchor, radius=3, max_lines=16)):
                continue
            if history_text:
                core = [ln.split(": ", 1)[1].strip() for ln in ex.splitlines() if ": " in ln]
                if (samples := [cl for cl in core if len(cl) >= 8]) and all(cl in history_text for cl in samples[:3]):
                    continue
            rid = (r.rule_id or f"BR_{idx:03d}").strip()
            blk = f"### [{rid}] {r.code_anchor or r.anchor.format_str()}\n```\n{ex}\n```"
            if used + len(blk) > max_chars and blocks:
                break
            blocks.append(blk)
            used += len(blk)
        return "\n".join(blocks)

    def _build_stage2_fallback_prompt(self, asset: FeatureAsset, dict_context_text: str = "", evidence_context: Optional[EvidenceContext] = None) -> str:
        sub_txt = "\n".join(f"- [{u.scene_type}] {u.use_case_name} (参与者: {u.actors or '-'}): {u.case_business_rules or u.description}" for u in asset.sub_use_cases)[:4000] or "无细分功能子用例"
        dict_blk = "\n".join(f"- {f.label} ({f.prop}) | 控件={f.widget_type} | 必填={f.required} | 约束={f.constraints_or_dict}" for f in asset.data_dictionary) or "无结构化字段字典"
        if dict_context_text:
            dict_blk += f"\n\n【系统字典枚举参考】\n{dict_context_text}"
        contracts = "\n".join(f"- {c.endpoint} ({c.grounding_type}): {c.purpose} | 入参={c.request_params} | 异常={c.error_handling}" for c in asset.api_contracts)
        rules = "\n".join(f"- [{r.rule_id}] ({r.rule_type}/{r.tier}) {r.description}" for r in asset.business_rules)
        prompt = TESTCASE_USER_PROMPT_TEMPLATE.format(
            feature_name=asset.feature_name, menu_path=asset.menu_path, api_endpoint=asset.api_endpoint, summary=asset.summary or "",
            sub_use_cases_text=sub_txt, data_dictionary_text=dict_blk, api_contracts_text=contracts or asset.api_endpoint, business_rules_text=rules or "无",
        )
        if ex := self._extract_stage2_excerpts(asset, evidence_context):
            prompt += f"\n\n【规则关联原始源码片段 (用于精准设计边界与异常用例)】\n{ex}"
        return prompt
