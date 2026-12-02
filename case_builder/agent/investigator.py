import json
import logging
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

from pydantic import AliasChoices, BaseModel, Field

from ..client.base import ClientEntry, NetworkCall
from ..config import EntryEvidenceBundle
from ..graph.graph_slicer import BackendSlice
from ..model.entities import (
    FeatureAsset,
    FieldDictionaryEntity,
    Stage2TestCasesOutput,
)
from ..model.prompts import (
    STAGE2_FOLLOWUP_PROMPT_TEMPLATE,
    TESTCASE_SYSTEM_PROMPT,
    TESTCASE_USER_PROMPT_TEMPLATE,
)
from ..model.provider import IModelProvider
from ..model.schema_prompt import render_pydantic_prompt_template
from .anomaly_detector import AnomalySignal
from .critic import CriticReport, CriticValidator, EvidenceContext, ObservedSourceIndex
from .loop import AgentLoop, GateResult, LoopConfig, LoopState
from .semantic_verifier import SemanticEvidenceVerifier, SemanticVerificationResult
from .tool_registry import ToolRegistry, ToolSpec
from .toolkit import IInvestigationToolkit

logger = logging.getLogger(__name__)


class CodeGraphExploreArgs(BaseModel):
    query: str = Field(
        default="",
        description="符号名或路径关键字",
        validation_alias=AliasChoices("query", "keyword", "symbol"),
    )


class ReadCodeLinesArgs(BaseModel):
    file_path: str = Field(
        default="",
        description="工程内源码相对路径",
        validation_alias=AliasChoices("file_path", "file", "rel_path", "path"),
    )
    start: int = Field(
        default=1,
        description="起始行号 (1-based)",
        validation_alias=AliasChoices("start", "start_line"),
    )
    end: int = Field(
        default=120,
        description="结束行号 (单次最多 200 行)",
        validation_alias=AliasChoices("end", "end_line"),
    )


class SearchCodeArgs(BaseModel):
    keyword: str = Field(
        default="",
        description="待搜索的关键字",
        validation_alias=AliasChoices("keyword", "query"),
    )
    scope: str = Field(
        default="all",
        description="搜索范围: all | client | backend",
    )
    path_glob: str = Field(
        default="",
        description="可选文件路径通配符过滤，如 '*.java' 或 'src/api/*'",
    )


InvestigatorStage1Output = FeatureAsset


def _investigator_tool_specs(
    toolkit: Optional[IInvestigationToolkit],
    observed_corpus_parts: Optional[List[str]] = None,
    tool_queried_files: Optional[set] = None,
    max_output_chars: int = 8000,
    state_lock: Optional[threading.Lock] = None,
) -> List[ToolSpec]:
    """构建调查员工具注册表（用于原生工具声明与运行期分发）"""
    lock = state_lock or threading.Lock()

    def _record_and_wrap(tool_name: str, raw_file_hint: str, fn) -> str:
        assert toolkit is not None
        before_obs = toolkit.get_observed_files()
        res_text = fn()
        after_obs = toolkit.get_observed_files()
        clipped = (
            res_text[:max_output_chars] + "\n... (工具输出过长已截断)"
            if len(res_text) > max_output_chars
            else res_text
        )
        with lock:
            if tool_queried_files is not None:
                if tool_name == "read_code_lines":
                    fp = raw_file_hint.strip().replace("\\", "/")
                    if fp and not res_text.startswith("[read_code_lines]"):
                        tool_queried_files.add(fp)
                else:
                    for nf in (after_obs - before_obs):
                        if "/" in nf or "." in nf:
                            tool_queried_files.add(nf.replace("\\", "/"))
            if observed_corpus_parts is not None:
                observed_corpus_parts.append(clipped)
        return clipped

    return [
        ToolSpec(
            name="codegraph_explore",
            description="【首选】在 CodeGraph 图谱中按函数/接口/命令名检索定义体及上下游 2 跳调用链（追踪后端逻辑与跨文件调用时优先使用，避免整段翻读大文件）",
            args_model=CodeGraphExploreArgs,
            handler=lambda a: _record_and_wrap("codegraph_explore", "", lambda: toolkit.codegraph_explore(a.query)),
            max_output_chars=max_output_chars,
            parallel_safe=True,
        ),
        ToolSpec(
            name="read_code_lines",
            description="按行号范围只读查看工程内指定源码文件内容（补读被截断的方法/SQL/配置文件）",
            args_model=ReadCodeLinesArgs,
            handler=lambda a: _record_and_wrap(
                "read_code_lines",
                a.file_path,
                lambda: toolkit.read_code_lines(file_path=a.file_path, start=a.start, end=a.end),
            ),
            max_output_chars=max_output_chars,
            parallel_safe=True,
        ),
        ToolSpec(
            name="search_code",
            description="在工程源码中按关键字检索匹配行（补查 Store、权限码、字典、XML SQL 等）",
            args_model=SearchCodeArgs,
            handler=lambda a: _record_and_wrap(
                "search_code",
                "",
                lambda: toolkit.search_code(keyword=a.keyword, scope=a.scope, path_glob=a.path_glob),
            ),
            max_output_chars=max_output_chars,
            parallel_safe=True,
        ),
    ]


_STAGE1_SCHEMA_TEMPLATE = render_pydantic_prompt_template(
    InvestigatorStage1Output,
    exclude_fields=(
        "menu_breadcrumb",
        "section_no",
        "data_dictionary",
        "test_cases",
        "agent_metadata",
        "anchor",
        "dict_code",
    ),
    field_examples={
        "summary": "1-2句话简要描述该模块的功能定位和作用（业务语言，勿暴露代码变量名）",
        "sub_use_cases[].actors": "参与者角色 (仅引用已实证的角色/权限标识；免登录公开页写'匿名访客 / 免登录用户'；若无角色绑定实证则统一写'具备「当前菜单」访问权限的已登录用户（具体绑定角色由系统权限管理动态配置）'，严禁臆造具体岗位名称)",
        "sub_use_cases[].need_flowchart": True,
        "sub_use_cases[].flow_mermaid": "flowchart LR\n  A[步骤1] --> B[步骤2]",
        "sub_use_cases[].scene_type": "LIST | FORM | CUSTOM_PAGE | BACKGROUND",
        "table_schemas[].key_columns": ["col1", "col2"],
        "api_contracts[].endpoint": "POST /sys/dept/save.do",
        "business_rules[].rule_id": "BR_001",
        "business_rules[].code_anchor": "真实相对路径:起始行-结束行 或 {file, line_start, line_end, symbol}；外部接口写【契约推演】",
    },
)

AGENTIC_SYSTEM_PROMPT = f"""你是一个具备自主源码调查能力的产品需求分析师与全栈架构专家（Agent-as-Investigator）。
你的产出物是给**产品经理/需求人员（BA/PM）**阅读的【功能需求规格说明书（SRS）】，同时在附录保留技术溯源信息。

【自主调查与取证原则】
1. **当上下文存在盲区、关键方法/SQL被截断、或存在间接调用（如 store.dispatch、API 封装、IPC/RPC 命令）时**：
   按需调用只读工具主动取证（每轮最多并发 4 个工具；若证据已清晰，直接输出 JSON，避免机械翻页）：
   - **追踪后端接口/命令/服务实现与调用链时，首选 `codegraph_explore`**（1 次调用即可返回目标符号定义体 + 上下游 2 跳调用链）；
   - **仅需补读证据地图已标出行号的特定小段区间时**，再用 `read_code_lines` 定向精读，不要从头到尾整文件分页读取；
   - **仅在图谱未命中或需全局搜字面量/SQL/配置时**，使用 `search_code`。

2. **当证据充足时，直接输出需求规格资产 JSON**（不要附带额外解释，结构化生成 `sub_use_cases` 以对齐需求团队功能用例模板）：
   - **子用例自动拆分原则**：
     * 若页面同时包含“列表/筛选”和“新增/编辑表单弹窗”，自动拆分为 **列表类子用例 (`scene_type="LIST"`)** 与 **表单类子用例 (`scene_type="FORM"`)**（如有独立删除/审批等复杂动作也可单列）；
     * 若仅列表页则输出 1 个 `LIST`；仅表单/登录页输出 1 个 `FORM`；首页/统计图页输出 `CUSTOM_PAGE`；定时任务/纯后端任务输出 `BACKGROUND`。
   - **流程图判定**：仅当用例涉及多角色协作(≥2角色)、条件分支、异常处理(重试/回滚)或跨模块流转时，`need_flowchart=true` 并输出 `flow_mermaid`；简单顺序操作 `need_flowchart=false` 即可。

   最终输出 JSON 结构（由 Pydantic 契约自动生成）：
{_STAGE1_SCHEMA_TEMPLATE}

【严格实证与面向对象（需求人员）规范】
- **确定性主键锁定**：若上下文提供了【已锁定的确定性主键骨架】，`api_contracts` 与 `table_schemas` 必须直接复用其中给出的精确 `endpoint` 与物理 `table_name`（严禁改写简称或加括号注释），你只需补齐 `purpose`/`request_params`/`response_schema`/`error_handling`/`constraints` 等业务语义。
- **去技术黑话**：`summary` 与 `sub_use_cases` 全文面向需求人员阅读，**禁止出现 `modelPop`、`where`、`BwResult`、`authFilterType` 等代码变量/包装类名**；所有源码细节放进附录的 `business_rules.code_anchor`、`table_schemas` 和 `api_contracts`。
- **界面字段与技术字段分离**：`form_fields` / `list_columns` / `filters` **只保留用户在界面可见或可输入的业务字段**；`id`、`deptId`、`createUserId`、`updateTime` 等隐藏主键/外键/技术审计字段统一归入 `table_schemas`。
- **严禁伪造代码锚点**：`code_anchor` 中出现的文件路径与行号必须真实存在于本轮已展示或工具读取过的文件中；无本地后端源码的外部依赖接口，请注明“【契约推演】”且不要编造 `.java:行号`。
- **严禁把内部 UI/Loading 状态变量（如 width==80、show、loading）当成用户输入项**。
- `business_rules` 提炼 5~10 条最核心规则用于附录溯源。
"""


class AgenticInvestigator:
    """
    内循环 I 引擎（基于统一 AgentLoop + ToolRegistry）：
    - 使用原生 OpenAI tools，全程使用标准 messages 历史命中前缀缓存；
    - 解耦“探索步数 (explore_budget)”与“Critic 修正步数 (critic_retry_budget)”，支持首轮早停与精准局部修正；
    - 顺带收集经源码实证的新发现 (memory_discoveries) 回流至 ProjectMemoryStore。
    """

    MAX_TOOL_OUTPUT_CHARS = 8000
    STAGE2_SHARED_PREFIX_MAX_CHARS = 60000

    def __init__(
        self,
        model_provider: IModelProvider,
        max_steps: int = 5,
        max_critic_retries: int = 1,
        semantic_critic: str = "strict",
    ):
        self.model_provider = model_provider
        self.max_steps = max(1, int(max_steps))
        self.max_critic_retries = max(0, int(max_critic_retries))
        norm_sem = (semantic_critic or "strict").strip().lower()
        self.semantic_critic = norm_sem if norm_sem in ("strict", "warn", "off") else "strict"

    def investigate_bundle(
        self,
        bundle: EntryEvidenceBundle,
        toolkit: IInvestigationToolkit,
        *,
        mode: str = "full",
    ) -> Tuple[FeatureAsset, CriticReport]:
        """基于强类型 EntryEvidenceBundle 执行内循环调查与构建。"""
        return self.investigate_and_build(
            base_user_prompt=bundle.base_user_prompt,
            entry=bundle.entry,
            toolkit=toolkit,
            anomalies=bundle.anomalies,
            network_calls=bundle.network_calls,
            backend_slices=bundle.backend_slices,
            mode=mode,
            prefused_data_dictionary=bundle.prefused_data_dictionary,
            dict_context_text=bundle.dict_context_text,
            evidence_context=bundle.evidence_context,
        )

    def investigate_and_build(
        self,
        base_user_prompt: str,
        entry: ClientEntry,
        toolkit: IInvestigationToolkit,
        anomalies: List[AnomalySignal],
        network_calls: List[NetworkCall],
        backend_slices: List[BackendSlice],
        mode: str = "full",
        prefused_data_dictionary: Optional[List[FieldDictionaryEntity]] = None,
        dict_context_text: str = "",
        unresolved_dict_codes: Optional[List[str]] = None,
        expected_action_names: Optional[List[str]] = None,
        known_roles: Optional[List[str]] = None,
        source_corpus: Optional[str] = None,
        evidence_context: Optional[EvidenceContext] = None,
    ) -> Tuple[FeatureAsset, CriticReport]:
        # 仅收录真实源码切片与工具查证返回，排除系统提示/反面示例/Critic反馈，防止污染角色反向核查
        base_corpus = (
            evidence_context.source_corpus
            if (evidence_context is not None and source_corpus is None)
            else (source_corpus or "")
        )
        observed_corpus_parts: List[str] = [base_corpus] if base_corpus else []
        tool_queried_files: set = set()
        tool_state_lock = threading.Lock()

        initial_user_prompt = base_user_prompt
        if anomalies:
            anomaly_lines = [f"- [{a.code}] ({a.severity}) {a.message}" for a in anomalies]
            initial_user_prompt += (
                "\n\n### [系统异常探测器提示]\n"
                + "\n".join(anomaly_lines)
                + "\n建议优先使用 `codegraph_explore` / `search_code` / `read_code_lines` 补全缺失链路。"
            )

        explore_budget = 0 if self.max_steps == 1 else (self.max_steps - 1)
        critic_retry_budget = 0 if self.max_steps == 1 else self.max_critic_retries
        has_high_anomaly = any(a.severity == "HIGH" for a in anomalies)

        if evidence_context is not None:
            base_evidence_ctx = evidence_context
        else:
            field_label_to_dict = {
                f.label.strip().lower(): f.dict_code
                for f in (prefused_data_dictionary or [])
                if f.label and f.dict_code
            }
            expected_field_labels = [
                f.label.strip()
                for f in (prefused_data_dictionary or [])
                if f.label and (f.required or f.dict_code)
            ]
            base_evidence_ctx = EvidenceContext(
                observed_files=toolkit.get_observed_files(),
                network_calls=list(network_calls),
                backend_slices=list(backend_slices),
                unresolved_dict_codes=list(unresolved_dict_codes or []),
                field_label_to_dict=field_label_to_dict,
                expected_field_labels=expected_field_labels,
                expected_action_names=list(expected_action_names or []),
                known_roles=list(known_roles or []),
                source_corpus=base_corpus,
                project_root=getattr(toolkit, "project_root", None),
                client_root=getattr(toolkit, "client_root", None),
            )

        registry = ToolRegistry(
            _investigator_tool_specs(
                toolkit=toolkit,
                observed_corpus_parts=observed_corpus_parts,
                tool_queried_files=tool_queried_files,
                max_output_chars=self.MAX_TOOL_OUTPUT_CHARS,
                state_lock=tool_state_lock,
            )
        )

        def _make_live_ctx(require_cases: bool) -> EvidenceContext:
            with tool_state_lock:
                corpus_joined = "\n".join(p for p in observed_corpus_parts if p)
            return base_evidence_ctx.with_updates(
                observed_files=toolkit.get_observed_files(),
                observed_ranges=toolkit.get_observed_ranges(),
                require_test_cases=require_cases,
                source_corpus=corpus_joined,
            )

        last_semantic_res: Optional[SemanticVerificationResult] = None

        def _stage1_gate(stage1_obj: InvestigatorStage1Output, state: LoopState) -> GateResult:
            nonlocal last_semantic_res
            stage1_require_cases = (mode == "full" and len(stage1_obj.test_cases) > 0)
            live_ctx = _make_live_ctx(stage1_require_cases)
            rep = CriticValidator.verify_with_context(stage1_obj, live_ctx)

            sem_res: Optional[SemanticVerificationResult] = None
            if rep.passed and self.semantic_critic != "off":
                sem_res = SemanticEvidenceVerifier.verify(
                    stage1_obj,
                    live_ctx,
                    self.model_provider,
                    mode=self.semantic_critic,
                )
                last_semantic_res = sem_res
                if sem_res.findings:
                    new_issues = [f.message for f in sem_res.findings if f.severity == "ISSUE"]
                    new_warnings = [f.message for f in sem_res.findings if f.severity == "WARNING"]
                    rep.findings.extend(sem_res.findings)
                    rep.issues.extend(new_issues)
                    rep.warnings.extend(new_warnings)
                    rep.passed = len(rep.issues) == 0
                    rep.memory_safe = rep.passed and not any(f.blocks_memory for f in rep.findings)
                    if new_issues:
                        rep.grounding_score = round(max(0.0, rep.grounding_score - 0.15 * len(new_issues)), 2)

            record = {
                "turn": state.turn,
                "stage": "STAGE1_SRS",
                "passed": rep.passed,
                "memory_safe": rep.memory_safe,
                "grounding_score": rep.grounding_score,
                "semantic_verified_ratio": sem_res.verified_ratio if sem_res else None,
                "issues": list(rep.issues),
                "warnings": list(rep.warnings),
            }
            feedback = ""
            allow_tools_on_reject = False
            if not rep.passed:
                feedback = (
                    "### [Critic 裁判驳回意见 - 请基于上一轮草稿立即修正以下问题]\n"
                    + "\n".join(f"- {iss}" for iss in rep.issues)
                )
                if sem_res and sem_res.contradicted_excerpts:
                    excerpt_parts: List[str] = []
                    used_ex = 0
                    for _rid, ex_blk in sem_res.contradicted_excerpts.items():
                        if used_ex + len(ex_blk) > 3000 and excerpt_parts:
                            break
                        excerpt_parts.append(ex_blk)
                        used_ex += len(ex_blk)
                    if excerpt_parts:
                        feedback += (
                            "\n\n#### [盲审器核对到的磁盘源码原文（可直接据此修正，无需重复读取）]\n"
                            + "\n".join(excerpt_parts)
                        )
                # 只要探索预算未耗尽，驳回后统一允许继续调用只读工具补查源码
                allow_tools_on_reject = state.tool_turns < explore_budget
            return GateResult(
                passed=rep.passed,
                feedback=feedback,
                record=record,
                payload=rep,
                allow_tools=allow_tools_on_reject,
            )

        loop_cfg = LoopConfig(
            max_tool_turns=explore_budget,
            max_gate_retries=critic_retry_budget,
            max_total_turns=max(1, explore_budget + critic_retry_budget + 3),
            max_calls_per_turn=4,
            dedup_tool_calls=True,
            allow_tools_after_reject=True,
            max_parse_errors=1,
            raise_on_final_parse_error=True,
            effort_for_turn=lambda t: "none" if (t == 1 and explore_budget > 0 and has_high_anomaly) else None,
            initial_tool_hint=(
                "【快速调查提示】检测到静态提取存在高优先级盲区，请优先调用只读工具补全接口或规则。"
                if (explore_budget > 0 and has_high_anomaly)
                else None
            ),
            final_turn_hint=(
                "【重要指令】探索轮次配额已用尽，本轮禁止再调用工具，必须直接输出完整的业务规则与需求规格 JSON。"
            ),
            log_prefix="AgenticLoop",
        )

        loop = AgentLoop(
            model_provider=self.model_provider,
            tools=registry,
            final_schema=InvestigatorStage1Output,
            gate=_stage1_gate,
            config=loop_cfg,
        )
        loop_res = loop.run(AGENTIC_SYSTEM_PROMPT, initial_user_prompt)

        if loop_res.output is None:
            raise RuntimeError(loop_res.error_message or "AgenticLoop 未产出 FeatureAsset")
        last_asset: FeatureAsset = loop_res.output
        last_critic: CriticReport = (
            loop_res.gate_result.payload
            if (loop_res.gate_result and isinstance(loop_res.gate_result.payload, CriticReport))
            else CriticReport(passed=False, issues=["未执行校验"])
        )
        critic_history: List[Dict[str, Any]] = list(loop_res.gate_history)

        stage2_skipped_reason = ""
        stage2_error = ""
        stage2_shared_prefix: Optional[bool] = None
        # Stage 2: 若为 full 模式且 Stage 1 通过 Critic 且尚未产出 test_cases，优先复用 Stage 1 会话前缀（KV-Cache 命中）
        if mode == "full" and not last_asset.test_cases:
            if not last_critic.passed:
                stage2_skipped_reason = "stage1_critic_failed"
                logger.warning(
                    "[Stage 2 已跳过] Stage 1 SRS 未通过 Critic 门禁 (%s 个问题)，避免基于未实证规则继续生成测试用例。",
                    len(last_critic.issues),
                )
            else:
                live_s2_ctx = _make_live_ctx(True)
                prefix_msgs = list(loop_res.messages)
                if prefix_msgs and prefix_msgs[-1].get("role") != "assistant":
                    assistant_payload = loop_res.raw_final_dict or last_asset.model_dump()
                    prefix_msgs.append({
                        "role": "assistant",
                        "content": json.dumps(assistant_payload, ensure_ascii=False),
                    })
                prefix_chars = sum(len(str(m.get("content") or "")) for m in prefix_msgs)

                def _stage2_gate(s2_out: Stage2TestCasesOutput, state: LoopState) -> GateResult:
                    last_asset.test_cases = list(s2_out.test_cases)
                    rep = CriticValidator.verify_with_context(last_asset, live_s2_ctx)
                    record = {
                        "turn": loop_res.steps_taken,
                        "stage": "STAGE2_CASES",
                        "attempt": state.turn,
                        "passed": rep.passed,
                        "memory_safe": rep.memory_safe,
                        "grounding_score": rep.grounding_score,
                        "issues": list(rep.issues),
                        "warnings": list(rep.warnings),
                    }
                    s2_issues = rep.stage_issues("STAGE2_CASES")
                    if not s2_issues:
                        return GateResult(passed=True, record=record, payload=rep)
                    logger.warning(
                        "[Stage 2 Critic 驳回 第 %s/2 次] 发现 %s 个用例问题，自动重写...",
                        state.turn,
                        len(s2_issues),
                    )
                    fb = "### [上次用例生成被 Critic 驳回 - 请逐项修正]\n" + "\n".join(
                        f"- {iss}" for iss in s2_issues
                    )
                    return GateResult(passed=False, feedback=fb, record=record, payload=rep)

                s2_loop = AgentLoop(
                    model_provider=self.model_provider,
                    tools=ToolRegistry(),
                    final_schema=Stage2TestCasesOutput,
                    gate=_stage2_gate,
                    config=LoopConfig(
                        max_tool_turns=0,
                        max_gate_retries=1,
                        max_total_turns=2,
                        max_calls_per_turn=0,
                        max_parse_errors=2,
                        raise_on_final_parse_error=False,
                        final_turn_hint="",
                        log_prefix="Stage2Loop",
                    ),
                )
                if prefix_msgs and prefix_chars <= self.STAGE2_SHARED_PREFIX_MAX_CHARS:
                    stage2_shared_prefix = True
                    history_text = "\n".join(str(m.get("content") or "") for m in prefix_msgs)
                    followup_prompt = STAGE2_FOLLOWUP_PROMPT_TEMPLATE
                    if dict_context_text and dict_context_text not in history_text:
                        followup_prompt += f"\n\n【系统字典枚举参考】\n{dict_context_text}"
                    excerpt_block = self._extract_stage2_excerpts(last_asset, live_s2_ctx, history_text=history_text)
                    if excerpt_block:
                        followup_prompt += f"\n\n【规则关联原始源码片段 (用于精准设计边界与异常用例)】\n{excerpt_block}"
                    s2_res = s2_loop.run("", followup_prompt, initial_messages=prefix_msgs)
                else:
                    stage2_shared_prefix = False
                    tc_prompt = self._build_stage2_fallback_prompt(
                        last_asset,
                        prefused_data_dictionary=prefused_data_dictionary,
                        dict_context_text=dict_context_text,
                        evidence_context=live_s2_ctx,
                    )
                    s2_res = s2_loop.run(TESTCASE_SYSTEM_PROMPT, tc_prompt)

                critic_history.extend(s2_res.gate_history)
                if s2_res.error_message or s2_res.output is None:
                    stage2_error = s2_res.error_message or "Stage 2 未产出合法测试用例 JSON"
                    err_issue = f"Stage 2 测试用例生成异常: {stage2_error}"
                    last_critic = CriticReport(
                        passed=False,
                        issues=list(last_critic.issues) + [err_issue],
                        warnings=list(last_critic.warnings),
                        grounding_score=round(max(0.0, last_critic.grounding_score - 0.15), 2),
                    )
                    critic_history.append({
                        "turn": loop_res.steps_taken,
                        "stage": "STAGE2_CASES",
                        "attempt": s2_res.steps_taken or 1,
                        "passed": False,
                        "grounding_score": last_critic.grounding_score,
                        "issues": [err_issue],
                        "warnings": [],
                    })
                elif s2_res.gate_result and isinstance(s2_res.gate_result.payload, CriticReport):
                    last_critic = s2_res.gate_result.payload

        meta_dict: Dict[str, Any] = {
            "mode": mode,
            "tool_protocol": loop_res.protocol,
            "steps_taken": loop_res.steps_taken,
            "explore_steps": loop_res.tool_turns,
            "critic_retries": loop_res.gate_retries,
            "tool_calls": loop_res.tool_history,
            "tool_calls_count": len(loop_res.tool_history),
            "tool_queried_files": sorted(tool_queried_files),
            "observed_files": sorted(toolkit.get_observed_files()),
            "anomalies_detected": [a.model_dump() for a in anomalies],
            "critic_passed": last_critic.passed,
            "critic_gate_version": last_critic.gate_version,
            "critic_memory_safe": last_critic.memory_safe,
            "critic_first_pass": bool(critic_history and critic_history[0]["passed"]),
            "critic_history": critic_history,
            "grounding_score": last_critic.grounding_score,
            "semantic_critic_mode": self.semantic_critic,
            "semantic_verified_ratio": last_semantic_res.verified_ratio if last_semantic_res else None,
            "semantic_verdicts": [v.model_dump() for v in last_semantic_res.verdicts] if last_semantic_res else [],
            "critic_issues": last_critic.issues,
            "critic_warnings": last_critic.warnings,
        }
        if stage2_shared_prefix is not None:
            meta_dict["stage2_shared_prefix"] = stage2_shared_prefix
        if stage2_skipped_reason:
            meta_dict["stage2_skipped_reason"] = stage2_skipped_reason
        if stage2_error:
            meta_dict["stage2_error"] = stage2_error
        last_asset.agent_metadata = meta_dict
        return last_asset, last_critic

    @staticmethod
    def _extract_stage2_excerpts(
        asset: FeatureAsset,
        evidence_context: Optional[EvidenceContext],
        *,
        history_text: str = "",
        max_chars: int = 3500,
    ) -> str:
        """提取尚未出现在历史上下文中的规则关联源码片段，用于精准设计边界与异常用例"""
        if evidence_context is None or not asset.business_rules:
            return ""
        sources = ObservedSourceIndex(evidence_context)
        if not sources.on_disk:
            return ""
        excerpt_blocks: List[str] = []
        used_chars = 0
        for idx, r in enumerate(asset.business_rules, 1):
            if r.anchor is None or r.anchor.grounding == "inferred":
                continue
            excerpt = sources.extract_excerpt(r.anchor, radius=3, max_lines=16)
            if not excerpt:
                continue
            if history_text:
                core_lines = [ln.split(": ", 1)[1].strip() for ln in excerpt.splitlines() if ": " in ln]
                sample_lines = [cl for cl in core_lines if len(cl) >= 8]
                if sample_lines and all(cl in history_text for cl in sample_lines[:3]):
                    continue
            rid = (r.rule_id or f"BR_{idx:03d}").strip()
            block = f"### [{rid}] {r.code_anchor or r.anchor.format_str()}\n```\n{excerpt}\n```"
            if used_chars + len(block) > max_chars and excerpt_blocks:
                break
            excerpt_blocks.append(block)
            used_chars += len(block)
        return "\n".join(excerpt_blocks)

    def _build_stage2_fallback_prompt(
        self,
        asset: FeatureAsset,
        prefused_data_dictionary: Optional[List[FieldDictionaryEntity]] = None,
        dict_context_text: str = "",
        evidence_context: Optional[EvidenceContext] = None,
    ) -> str:
        """超长上下文降级回退：当 Stage 1 历史超过共享前缀阈值时独立构造 Stage 2 摘要提示"""
        uc_lines = [
            f"- [{uc.scene_type}] {uc.use_case_name} (参与者: {uc.actors or '-'}): {uc.case_business_rules or uc.description}"
            for uc in asset.sub_use_cases
        ]
        sub_use_cases_text = "\n".join(uc_lines)[:4000] or "无细分功能子用例"

        merged_fields: List[FieldDictionaryEntity] = list(asset.data_dictionary)
        if prefused_data_dictionary:
            existing_keys = {(f.prop or f.label).lower() for f in merged_fields}
            for pf in prefused_data_dictionary:
                key = (pf.prop or pf.label).lower()
                if key not in existing_keys:
                    existing_keys.add(key)
                    merged_fields.append(pf)

        dict_lines = [
            f"- {f.label} ({f.prop}) | 控件={f.widget_type} | 必填={f.required} | 约束={f.constraints_or_dict}"
            for f in merged_fields
        ]
        data_dict_block = "\n".join(dict_lines) or "无结构化字段字典"
        if dict_context_text:
            data_dict_block += f"\n\n【系统字典枚举参考】\n{dict_context_text}"

        contract_lines = [
            f"- {c.endpoint} ({c.grounding_type}): {c.purpose} | 入参={c.request_params} | 异常={c.error_handling}"
            for c in asset.api_contracts
        ]
        rule_lines = [
            f"- [{r.rule_id}] ({r.rule_type}/{r.tier}) {r.description}"
            for r in asset.business_rules
        ]
        tc_prompt = TESTCASE_USER_PROMPT_TEMPLATE.format(
            feature_name=asset.feature_name,
            menu_path=asset.menu_path,
            api_endpoint=asset.api_endpoint,
            summary=asset.summary or "",
            sub_use_cases_text=sub_use_cases_text,
            data_dictionary_text=data_dict_block,
            api_contracts_text="\n".join(contract_lines) or asset.api_endpoint,
            business_rules_text="\n".join(rule_lines) or "无",
        )
        excerpt_block = self._extract_stage2_excerpts(asset, evidence_context)
        if excerpt_block:
            tc_prompt += f"\n\n【规则关联原始源码片段 (用于精准设计边界与异常用例)】\n{excerpt_block}"
        return tc_prompt
