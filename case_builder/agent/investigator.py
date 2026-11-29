import logging
from typing import Any, Callable, Dict, List, Optional, Tuple

from pydantic import AliasChoices, BaseModel, Field

from ..client.base import ClientEntry, NetworkCall
from ..graph.graph_slicer import BackendSlice
from ..model.entities import FeatureAsset, FieldDictionaryEntity, TestCaseEntity
from ..model.prompts import TESTCASE_SYSTEM_PROMPT, TESTCASE_USER_PROMPT_TEMPLATE
from ..model.provider import IModelProvider
from .anomaly_detector import AnomalySignal
from .critic import CriticReport, CriticValidator
from .loop import AgentLoop, GateResult, LoopConfig, LoopState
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


class InvestigatorStage1Output(FeatureAsset):
    """Stage 1 产出契约：在 FeatureAsset 基础上附带可选零成本记忆发现副产物"""
    memory_discoveries: Optional[Dict[str, Any]] = Field(default=None)


def _investigator_tool_specs(
    toolkit: Optional[IInvestigationToolkit],
    observed_corpus_parts: Optional[List[str]] = None,
    tool_queried_files: Optional[set] = None,
    max_output_chars: int = 8000,
) -> List[ToolSpec]:
    """构建调查员工具注册表（同时作为 Prompt 工具文档与运行期分发的单一数据源）"""

    def _record_and_wrap(tool_name: str, raw_file_hint: str, fn) -> str:
        assert toolkit is not None
        before_obs = toolkit.get_observed_files()
        res_text = fn()
        after_obs = toolkit.get_observed_files()
        if tool_queried_files is not None:
            if tool_name == "read_code_lines":
                fp = raw_file_hint.strip().replace("\\", "/")
                if fp and not res_text.startswith("[read_code_lines]"):
                    tool_queried_files.add(fp)
            else:
                for nf in (after_obs - before_obs):
                    if "/" in nf or "." in nf:
                        tool_queried_files.add(nf.replace("\\", "/"))
        clipped = (
            res_text[:max_output_chars] + "\n... (工具输出过长已截断)"
            if len(res_text) > max_output_chars
            else res_text
        )
        if observed_corpus_parts is not None:
            observed_corpus_parts.append(clipped)
        return clipped

    return [
        ToolSpec(
            name="codegraph_explore",
            description="在 CodeGraph 知识图谱中按符号名或路径关键字检索节点、调用边与源码片段",
            args_model=CodeGraphExploreArgs,
            handler=lambda a: _record_and_wrap("codegraph_explore", "", lambda: toolkit.codegraph_explore(a.query)),
            max_output_chars=max_output_chars,
            example_args={"query": "符号名或路径关键字"},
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
            example_args={"file_path": "相对路径", "start": 1, "end": 120},
        ),
        ToolSpec(
            name="search_code",
            description="在工程源码中按关键字检索匹配行（补查 Store、权限码、字典、XML SQL 等）",
            args_model=SearchCodeArgs,
            handler=lambda a: _record_and_wrap(
                "search_code",
                "",
                lambda: toolkit.search_code(keyword=a.keyword, scope=a.scope),
            ),
            max_output_chars=max_output_chars,
            example_args={"keyword": "关键字", "scope": "all"},
        ),
    ]


_INVESTIGATOR_TOOL_DOCS = ToolRegistry(_investigator_tool_specs(None)).render_prompt_docs()

AGENTIC_SYSTEM_PROMPT = f"""你是一个具备自主源码调查能力的产品需求分析师与全栈架构专家（Agent-as-Investigator）。
你的产出物是给**产品经理/需求人员（BA/PM）**阅读的【功能需求规格说明书（SRS）】，同时在附录保留技术溯源信息。

【自主调查与取证原则】
1. **当上下文存在盲区、关键方法/SQL被截断、或存在间接调用（如 store.dispatch、未知封装 API）时**：
   按需调用以下只读工具主动取证（每轮最多可并行请求 4 个工具；若已有实证记忆且关键逻辑已清晰，请直接输出最终结果 JSON，避免重复分页读取）：
{_INVESTIGATOR_TOOL_DOCS}

2. **当证据充足时，直接输出需求规格资产 JSON**（不要附带额外解释，结构化生成 `sub_use_cases` 以对齐需求团队功能用例模板）：
   - **子用例自动拆分原则**：
     * 若页面同时包含“列表/筛选”和“新增/编辑表单弹窗”，自动拆分为 **列表类子用例 (`scene_type="LIST"`)** 与 **表单类子用例 (`scene_type="FORM"`)**（如有独立删除/审批等复杂动作也可单列）；
     * 若仅列表页则输出 1 个 `LIST`；仅表单/登录页输出 1 个 `FORM`；首页/统计图页输出 `CUSTOM_PAGE`；定时任务/纯后端任务输出 `BACKGROUND`。
   - **流程图判定**：仅当用例涉及多角色协作(≥2角色)、条件分支、异常处理(重试/回滚)或跨模块流转时，`need_flowchart=true` 并输出 `flow_mermaid`；简单顺序操作 `need_flowchart=false` 即可。

   最终输出 JSON 结构如下：
   {{
     "feature_name": "模块名称",
     "menu_path": "菜单路径",
     "api_endpoint": "请求方法与路径",
     "summary": "1-2句话简要描述该模块的功能定位和作用（业务语言，勿暴露代码变量名）",
     "sub_use_cases": [
       {{
         "use_case_name": "子功能用例名称 (如 项目工程类型列表查询与管理 / 新增与编辑项目工程类型)",
         "description": "功能描述（业务语言）",
         "actors": "参与者角色 (仅引用已实证的角色/权限标识；免登录公开页写'匿名访客 / 免登录用户'；若无角色绑定实证则统一写'具备「当前菜单」访问权限的已登录用户（具体绑定角色由系统权限管理动态配置）'，严禁臆造具体岗位名称)",
         "priority": "高 | 中 | 低",
         "pre_condition": "前置条件",
         "post_condition": "后置条件",
         "need_flowchart": true,
         "flow_mermaid": "flowchart LR\\n  A[步骤1] --> B[步骤2]",
         "flow_steps": [
           {{"step_no": 1, "actor": "用户", "system_behavior": "操作及系统响应描述", "business_rule": "触发的业务规则"}}
         ],
         "scene_type": "LIST | FORM | CUSTOM_PAGE | BACKGROUND",
         "form_fields": [
           {{"label": "字段中文名", "widget_type": "文本输入框", "business_rule": "填写、校验、显示、默认值、字典值"}}
         ],
         "list_columns": [
           {{"label": "字段中文名", "display_rule": "显示规则（如默认按创建时间倒序，只读）"}}
         ],
         "filters": [
           {{"label": "筛选字段名", "widget_type": "文本输入框", "description": "筛选说明（如支持模糊匹配）"}}
         ],
         "page_elements": [
           {{"element": "元素名", "description": "仅 CUSTOM_PAGE 填写"}}
         ],
         "buttons": [
           {{"name": "按钮名", "logic": "操作逻辑（业务语言）"}}
         ],
         "case_business_rules": "用例级别的业务规则（非字段级，如唯一性校验顺序、删除二次确认、数据范围隔离）",
         "permissions": "功能及数据权限说明（无则写'无'）",
         "non_functional_reqs": "非功能性需求（如操作日志审计、数据库唯一索引兜底、未登录拦截、分页限制等；无则写'无'）"
       }}
     ],
     "access_control": {{
       "roles_or_permissions": ["角色/身份 -> 可见数据范围与可执行操作"],
       "data_scope": "数据隔离规则概括"
     }},
     "table_schemas": [
       {{
         "table_name": "数据库表名",
         "entity_name": "Java实体类名",
         "primary_key": "主键列名",
         "key_columns": ["col1", "col2"],
         "constraints": "唯一约束/逻辑删除/审计字段说明",
         "source_anchor": "Mapper.xml"
       }}
     ],
     "api_contracts": [
       {{
         "endpoint": "POST /sys/dept/save.do",
         "purpose": "新增部门",
         "request_params": "fdName(必填), fdCode(必填)",
         "response_schema": "操作结果状态与数据",
         "error_handling": "异常与事务说明",
         "grounding_type": "源码实证 | 契约推演"
       }}
     ],
     "business_rules": [
       {{
         "rule_id": "BR_001",
         "rule_type": "VALIDATION | PERMISSION | STATE_MACHINE | CALCULATION | EXCEPTION",
         "tier": "CLIENT_UI | BACKEND_SERVICE",
         "related_action": "关联的页面操作 (如 新增 / 编辑、删除、查询、全局)",
         "code_anchor": "真实存在的文件名:行号或符号名",
         "description": "用清晰业务语言描述规则，避免暴露内部变量名"
       }}
     ],
     "memory_discoveries": {{
       "api_mappings": [
         {{"api_file": "src/api/xxx.js", "func_name": "fnName", "method": "POST", "path": "/a/b"}}
       ],
       "module_summaries": [
         {{"file_path": "backend/.../FooService.java", "summary": "核心规则一句话摘要(<=150字)", "key_rules": ["规则1"]}}
       ]
     }}
   }}

【严格实证与面向对象（需求人员）规范】
- **确定性主键锁定**：若上下文提供了【已锁定的确定性主键骨架】，`api_contracts` 与 `table_schemas` 必须直接复用其中给出的精确 `endpoint` 与物理 `table_name`（严禁改写简称或加括号注释），你只需补齐 `purpose`/`request_params`/`response_schema`/`error_handling`/`constraints` 等业务语义。
- **`memory_discoveries`（可选，最多各 3 条）**：仅记录本轮通过真实读取源码新查明的 API 封装映射或高频共享服务摘要，供后续页面零成本复用；严禁臆测，无新发现可省略或留空。
- **去技术黑话**：`summary` 与 `sub_use_cases` 全文面向需求人员阅读，**禁止出现 `modelPop`、`where`、`BwResult`、`authFilterType` 等代码变量/包装类名**；所有源码细节放进附录的 `business_rules.code_anchor`、`table_schemas` 和 `api_contracts`。
- **界面字段与技术字段分离**：`form_fields` / `list_columns` / `filters` **只保留用户在界面可见或可输入的业务字段**；`id`、`deptId`、`createUserId`、`updateTime` 等隐藏主键/外键/技术审计字段统一归入 `table_schemas`。
- **严禁伪造代码锚点**：`code_anchor` 中出现的文件名必须真实存在于本轮已展示或工具读取过的文件中；无本地后端源码的外部依赖接口，请注明“【契约推演】”且不要编造 `.java:行号`。
- **严禁把内部 UI/Loading 状态变量（如 width==80、show、loading）当成用户输入项**。
- `business_rules` 提炼 5~10 条最核心规则用于附录溯源。
"""


class AgenticInvestigator:
    """
    内循环 I 引擎（基于统一 AgentLoop + ToolRegistry）：
    - 自动适配原生 OpenAI tools 与文本 JSON 降级协议，全程使用标准 messages 历史命中前缀缓存；
    - 解耦“探索步数 (explore_budget)”与“Critic 修正步数 (critic_retry_budget)”，支持首轮早停与精准局部修正；
    - 顺带收集经源码实证的新发现 (memory_discoveries) 回流至 ProjectMemoryStore。
    """

    MAX_TOOL_OUTPUT_CHARS = 8000

    def __init__(self, model_provider: IModelProvider, max_steps: int = 5, max_critic_retries: int = 1):
        self.model_provider = model_provider
        self.max_steps = max(1, int(max_steps))
        self.max_critic_retries = max(0, int(max_critic_retries))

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
        deterministic_merger: Optional[Callable[[FeatureAsset], None]] = None,
    ) -> Tuple[FeatureAsset, CriticReport]:
        # 仅收录真实源码切片与工具查证返回，排除系统提示/反面示例/Critic反馈，防止污染角色反向核查
        observed_corpus_parts: List[str] = [source_corpus] if source_corpus is not None else []
        tool_queried_files: set = set()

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

        registry = ToolRegistry(
            _investigator_tool_specs(
                toolkit=toolkit,
                observed_corpus_parts=observed_corpus_parts,
                tool_queried_files=tool_queried_files,
                max_output_chars=self.MAX_TOOL_OUTPUT_CHARS,
            )
        )

        def _stage1_gate(stage1_obj: InvestigatorStage1Output, state: LoopState) -> GateResult:
            # 将确定性静态骨架合并前置到 Critic 之前，确保裁判校验的就是最终资产形态（且 Stage 2 可直接消费合并后的字段/契约/库表）
            if deterministic_merger is not None:
                deterministic_merger(stage1_obj)
            stage1_require_cases = (mode == "full" and len(stage1_obj.test_cases) > 0)
            clean_corpus = "\n".join(p for p in observed_corpus_parts if p)
            rep = CriticValidator.verify(
                asset=stage1_obj,
                observed_files=toolkit.get_observed_files(),
                network_calls=network_calls,
                backend_slices=backend_slices,
                require_test_cases=stage1_require_cases,
                unresolved_dict_codes=unresolved_dict_codes,
                field_label_to_dict=field_label_to_dict,
                expected_field_labels=expected_field_labels,
                expected_action_names=expected_action_names,
                known_roles=known_roles,
                source_corpus=clean_corpus,
            )
            record = {
                "turn": state.turn,
                "stage": "STAGE1_SRS",
                "passed": rep.passed,
                "grounding_score": rep.grounding_score,
                "issues": list(rep.issues),
                "warnings": list(rep.warnings),
            }
            feedback = ""
            if not rep.passed:
                feedback = (
                    "### [Critic 裁判驳回意见 - 请基于上一轮草稿立即修正以下问题]\n"
                    + "\n".join(f"- {iss}" for iss in rep.issues)
                )
            return GateResult(passed=rep.passed, feedback=feedback, record=record, payload=rep)

        loop_cfg = LoopConfig(
            max_tool_turns=explore_budget,
            max_gate_retries=critic_retry_budget,
            max_total_turns=max(1, explore_budget + critic_retry_budget + 2),
            max_calls_per_turn=4,
            dedup_tool_calls=True,
            allow_tools_after_reject=False,
            allow_abort=False,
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
        stage1_out: InvestigatorStage1Output = loop_res.output
        raw_discoveries = stage1_out.memory_discoveries if isinstance(stage1_out.memory_discoveries, dict) else {}
        last_asset = FeatureAsset.model_validate(stage1_out.model_dump(exclude={"memory_discoveries"}))
        last_critic: CriticReport = (
            loop_res.gate_result.payload
            if (loop_res.gate_result and isinstance(loop_res.gate_result.payload, CriticReport))
            else CriticReport(passed=False, issues=["未执行校验"])
        )
        critic_history: List[Dict[str, Any]] = list(loop_res.gate_history)

        stage2_skipped_reason = ""
        stage2_error = ""
        # Stage 2: 若为 full 模式且 Stage 1 通过 Critic 且尚未产出 test_cases，生成可追溯测试用例并纳入 Critic 纠错闭环
        if mode == "full" and not last_asset.test_cases:
            if not last_critic.passed:
                stage2_skipped_reason = "stage1_critic_failed"
                logger.warning(
                    "[Stage 2 已跳过] Stage 1 SRS 未通过 Critic 门禁 (%s 个问题)，避免基于未实证规则继续生成测试用例。",
                    len(last_critic.issues),
                )
            else:
                clean_corpus = "\n".join(p for p in observed_corpus_parts if p)
                stage2_feedback = ""
                for s2_attempt in range(1, 3):
                    s2_err = self._generate_stage2_test_cases(
                        last_asset,
                        prefused_data_dictionary=prefused_data_dictionary,
                        dict_context_text=dict_context_text,
                        critic_feedback=stage2_feedback,
                    )
                    if s2_err:
                        stage2_error = s2_err
                        err_issue = f"Stage 2 测试用例生成异常: {s2_err}"
                        last_critic = CriticReport(
                            passed=False,
                            issues=list(last_critic.issues) + [err_issue],
                            warnings=list(last_critic.warnings),
                            grounding_score=round(max(0.0, last_critic.grounding_score - 0.15), 2),
                        )
                        critic_history.append({
                            "turn": loop_res.steps_taken,
                            "stage": "STAGE2_CASES",
                            "attempt": s2_attempt,
                            "passed": False,
                            "grounding_score": last_critic.grounding_score,
                            "issues": [err_issue],
                            "warnings": [],
                        })
                        if s2_attempt >= 2:
                            break
                        stage2_feedback = f"- 上次生成测试用例时返回格式/模型异常，请严格输出合法的 {{\"test_cases\": [...]}} JSON：{s2_err[:300]}"
                        continue

                    stage2_error = ""
                    last_critic = CriticValidator.verify(
                        asset=last_asset,
                        observed_files=toolkit.get_observed_files(),
                        network_calls=network_calls,
                        backend_slices=backend_slices,
                        require_test_cases=True,
                        unresolved_dict_codes=unresolved_dict_codes,
                        field_label_to_dict=field_label_to_dict,
                        expected_field_labels=expected_field_labels,
                        expected_action_names=expected_action_names,
                        known_roles=known_roles,
                        source_corpus=clean_corpus,
                    )
                    critic_history.append({
                        "turn": loop_res.steps_taken,
                        "stage": "STAGE2_CASES",
                        "attempt": s2_attempt,
                        "passed": last_critic.passed,
                        "grounding_score": last_critic.grounding_score,
                        "issues": list(last_critic.issues),
                        "warnings": list(last_critic.warnings),
                    })
                    s2_issues = [
                        iss for iss in last_critic.issues
                        if "test_cases" in iss or "测试用例" in iss
                    ]
                    if not s2_issues or s2_attempt >= 2:
                        break
                    logger.warning("[Stage 2 Critic 驳回 第 %s/2 次] 发现 %s 个用例问题，自动重写...", s2_attempt, len(s2_issues))
                    stage2_feedback = "\n".join(f"- {iss}" for iss in s2_issues)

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
            "critic_first_pass": bool(critic_history and critic_history[0]["passed"]),
            "critic_history": critic_history,
            "grounding_score": last_critic.grounding_score,
            "critic_issues": last_critic.issues,
            "critic_warnings": last_critic.warnings,
        }
        if stage2_skipped_reason:
            meta_dict["stage2_skipped_reason"] = stage2_skipped_reason
        if stage2_error:
            meta_dict["stage2_error"] = stage2_error
        if raw_discoveries:
            meta_dict["memory_discoveries"] = raw_discoveries
        last_asset.agent_metadata = meta_dict
        return last_asset, last_critic

    @staticmethod
    def _summarize_sub_use_cases(asset: FeatureAsset) -> str:
        """浓缩 Stage 1 的 sub_use_cases 供 Stage 2 构造高保真、可执行级测试用例"""
        if not asset.sub_use_cases:
            return "无细分功能子用例"
        blocks: List[str] = []
        for idx, uc in enumerate(asset.sub_use_cases, 1):
            lines = [f"{idx}. [{uc.scene_type}] {uc.use_case_name} (参与者: {uc.actors or '-'})"]
            if uc.pre_condition:
                lines.append(f"   - 前置: {uc.pre_condition}")
            if uc.form_fields:
                ff_str = "；".join(
                    f"{ff.label}({ff.widget_type or '-'}): {ff.business_rule}"
                    for ff in uc.form_fields[:15]
                )
                lines.append(f"   - 表单字段: {ff_str}")
            if uc.list_columns:
                lines.append("   - 列表列: " + "、".join(c.label for c in uc.list_columns[:15]))
            if uc.filters:
                flt_str = "；".join(f"{fl.label}({fl.widget_type or '-'}): {fl.description}" for fl in uc.filters[:10])
                lines.append(f"   - 筛选条件: {flt_str}")
            if uc.buttons:
                btn_str = "；".join(f"{b.name}->{b.logic}" for b in uc.buttons[:12])
                lines.append(f"   - 按钮操作: {btn_str}")
            if uc.case_business_rules:
                lines.append(f"   - 用例规则: {uc.case_business_rules}")
            if uc.permissions and uc.permissions != "无":
                lines.append(f"   - 权限约束: {uc.permissions}")
            blocks.append("\n".join(lines))
        text = "\n".join(blocks)
        return text[:4500] + ("\n... (子用例摘要已截断)" if len(text) > 4500 else "")

    def _generate_stage2_test_cases(
        self,
        asset: FeatureAsset,
        prefused_data_dictionary: Optional[List[FieldDictionaryEntity]] = None,
        dict_context_text: str = "",
        critic_feedback: str = ""
    ) -> Optional[str]:
        """Stage 2: 基于已实证的 SRS 子用例、预融合字段字典与业务规则，生成可追溯测试用例；失败返回错误说明"""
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
        data_dict_block = "\n".join(dict_lines) or "无结构化字段字典（请参考上方功能子用例中的表单/列表字段）"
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
            sub_use_cases_text=self._summarize_sub_use_cases(asset),
            data_dictionary_text=data_dict_block,
            api_contracts_text="\n".join(contract_lines) or asset.api_endpoint,
            business_rules_text="\n".join(rule_lines) or "无",
        )
        if critic_feedback:
            tc_prompt += f"\n\n【上次用例生成被 Critic 驳回，请逐项修正】\n{critic_feedback}"
        try:
            tc_resp = self.model_provider.complete_json(TESTCASE_SYSTEM_PROMPT, tc_prompt)
            raw_cases = tc_resp.get("test_cases") or []
            asset.test_cases = [TestCaseEntity.model_validate(item) for item in raw_cases]
            return None
        except Exception as e:
            logger.warning("[Stage 2 测试用例生成警告] %s", e)
            return str(e)
