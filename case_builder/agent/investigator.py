import json
import logging
from typing import List, Dict, Any, Tuple, Optional

from ..model.provider import IModelProvider
from ..model.entities import FeatureAsset, TestCaseEntity, FieldDictionaryEntity
from ..model.prompts import TESTCASE_SYSTEM_PROMPT, TESTCASE_USER_PROMPT_TEMPLATE
from ..client.base import ClientEntry, NetworkCall
from ..graph.graph_slicer import BackendSlice
from .toolkit import IInvestigationToolkit
from .anomaly_detector import AnomalySignal
from .critic import CriticValidator, CriticReport

logger = logging.getLogger(__name__)


AGENTIC_SYSTEM_PROMPT = """你是一个具备自主源码调查能力的产品需求分析师与全栈架构专家（Agent-as-Investigator）。
你的产出物是给**产品经理/需求人员（BA/PM）**阅读的【功能需求规格说明书（SRS）】，同时在附录保留技术溯源信息。

【Allow-Ask 自主调查协议】
你可以按需采取两种输出状态之一（必须严格输出合法 JSON，不要附带额外解释）：

1. **当上下文存在盲区、关键方法/SQL被截断、或存在间接调用（如 store.dispatch、未知封装 API）时**：
   输出 `NEED_CONTEXT`，通过只读工具主动取证（每轮最多可并行请求 4 个工具；若已有实证记忆且关键逻辑已清晰，请直接输出 `READY`，避免重复分页读取）：
   {
     "status": "NEED_CONTEXT",
     "reasoning": "简要说明缺什么上下文以及为什么要查",
     "requests": [
       {"tool": "codegraph_explore", "query": "符号名或路径关键字"},
       {"tool": "read_code_lines", "file_path": "相对路径", "start": 1, "end": 120},
       {"tool": "search_code", "keyword": "关键字", "scope": "all | client | backend"}
     ]
   }

2. **当证据充足时，输出需求规格资产 `READY`**（结构化生成 `sub_use_cases` 以对齐需求团队功能用例模板）：
   - **子用例自动拆分原则**：
     * 若页面同时包含“列表/筛选”和“新增/编辑表单弹窗”，自动拆分为 **列表类子用例 (`scene_type="LIST"`)** 与 **表单类子用例 (`scene_type="FORM"`)**（如有独立删除/审批等复杂动作也可单列）；
     * 若仅列表页则输出 1 个 `LIST`；仅表单/登录页输出 1 个 `FORM`；首页/统计图页输出 `CUSTOM_PAGE`；定时任务/纯后端任务输出 `BACKGROUND`。
   - **流程图判定**：仅当用例涉及多角色协作(≥2角色)、条件分支、异常处理(重试/回滚)或跨模块流转时，`need_flowchart=true` 并输出 `flow_mermaid`；简单顺序操作 `need_flowchart=false` 即可。

   JSON 结构如下：
   {
     "status": "READY",
     "feature_name": "模块名称",
     "menu_path": "菜单路径",
     "api_endpoint": "请求方法与路径",
     "summary": "1-2句话简要描述该模块的功能定位和作用（业务语言，勿暴露代码变量名）",
     "sub_use_cases": [
       {
         "use_case_name": "子功能用例名称 (如 项目工程类型列表查询与管理 / 新增与编辑项目工程类型)",
         "description": "功能描述（业务语言）",
         "actors": "参与者角色 (仅引用已实证的角色/权限标识；免登录公开页写'匿名访客 / 免登录用户'；若无角色绑定实证则统一写'具备「当前菜单」访问权限的已登录用户（具体绑定角色由系统权限管理动态配置）'，严禁臆造具体岗位名称)",
         "priority": "高 | 中 | 低",
         "pre_condition": "前置条件",
         "post_condition": "后置条件",
         "need_flowchart": true,
         "flow_mermaid": "flowchart LR\\n  A[步骤1] --> B[步骤2]",
         "flow_steps": [
           {"step_no": 1, "actor": "用户", "system_behavior": "操作及系统响应描述", "business_rule": "触发的业务规则"}
         ],
         "scene_type": "LIST | FORM | CUSTOM_PAGE | BACKGROUND",
         "form_fields": [
           {"label": "字段中文名", "widget_type": "文本输入框", "business_rule": "填写、校验、显示、默认值、字典值"}
         ],
         "list_columns": [
           {"label": "字段中文名", "display_rule": "显示规则（如默认按创建时间倒序，只读）"}
         ],
         "filters": [
           {"label": "筛选字段名", "widget_type": "文本输入框", "description": "筛选说明（如支持模糊匹配）"}
         ],
         "page_elements": [
           {"element": "元素名", "description": "仅 CUSTOM_PAGE 填写"}
         ],
         "buttons": [
           {"name": "按钮名", "logic": "操作逻辑（业务语言）"}
         ],
         "case_business_rules": "用例级别的业务规则（非字段级，如唯一性校验顺序、删除二次确认、数据范围隔离）",
         "permissions": "功能及数据权限说明（无则写'无'）",
         "non_functional_reqs": "非功能性需求（如操作日志审计、数据库唯一索引兜底、未登录拦截、分页限制等；无则写'无'）"
       }
     ],
     "access_control": {
       "roles_or_permissions": ["角色/身份 -> 可见数据范围与可执行操作"],
       "data_scope": "数据隔离规则概括"
     },
     "table_schemas": [
       {
         "table_name": "数据库表名",
         "entity_name": "Java实体类名",
         "primary_key": "主键列名",
         "key_columns": ["col1", "col2"],
         "constraints": "唯一约束/逻辑删除/审计字段说明",
         "source_anchor": "Mapper.xml"
       }
     ],
     "api_contracts": [
       {
         "endpoint": "POST /sys/dept/save.do",
         "purpose": "新增部门",
         "request_params": "fdName(必填), fdCode(必填)",
         "response_schema": "操作结果状态与数据",
         "error_handling": "异常与事务说明",
         "grounding_type": "源码实证 | 契约推演"
       }
     ],
     "business_rules": [
       {
         "rule_id": "BR_001",
         "rule_type": "VALIDATION | PERMISSION | STATE_MACHINE | CALCULATION | EXCEPTION",
         "tier": "CLIENT_UI | BACKEND_SERVICE",
         "related_action": "关联的页面操作 (如 新增 / 编辑、删除、查询、全局)",
         "code_anchor": "真实存在的文件名:行号或符号名",
         "description": "用清晰业务语言描述规则，避免暴露内部变量名"
       }
     ],
     "memory_discoveries": {
       "api_mappings": [
         {"api_file": "src/api/xxx.js", "func_name": "fnName", "method": "POST", "path": "/a/b"}
       ],
       "module_summaries": [
         {"file_path": "backend/.../FooService.java", "summary": "核心规则一句话摘要(<=150字)", "key_rules": ["规则1"]}
       ]
     }
   }

【严格实证与面向对象（需求人员）规范】
- **`memory_discoveries`（可选，最多各 3 条）**：仅记录本轮通过真实读取源码新查明的 API 封装映射或高频共享服务摘要，供后续页面零成本复用；严禁臆测，无新发现可省略或留空。
- **去技术黑话**：`summary` 与 `sub_use_cases` 全文面向需求人员阅读，**禁止出现 `modelPop`、`where`、`BwResult`、`authFilterType` 等代码变量/包装类名**；所有源码细节放进附录的 `business_rules.code_anchor`、`table_schemas` 和 `api_contracts`。
- **界面字段与技术字段分离**：`form_fields` / `list_columns` / `filters` **只保留用户在界面可见或可输入的业务字段**；`id`、`deptId`、`createUserId`、`updateTime` 等隐藏主键/外键/技术审计字段统一归入 `table_schemas`。
- **严禁伪造代码锚点**：`code_anchor` 中出现的文件名必须真实存在于本轮已展示或工具读取过的文件中；无本地后端源码的外部依赖接口，请注明“【契约推演】”且不要编造 `.java:行号`。
- **严禁把内部 UI/Loading 状态变量（如 width==80、show、loading）当成用户输入项**。
- `business_rules` 提炼 5~10 条最核心规则用于附录溯源。
"""


class AgenticInvestigator:
    """
    内循环 I 引擎（自适应调查循环）：
    - 解耦“探索步数 (explore_budget)”与“Critic 修正步数 (critic_retry_budget)”，末轮探索耗尽后仍保留 Critic 驳回修正机会；
    - 支持简单页/命中记忆页首轮早停 READY，复杂页单轮最多并行 4 个工具调用；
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
        source_corpus: Optional[str] = None
    ) -> Tuple[FeatureAsset, CriticReport]:
        evidence_blocks: List[str] = []
        # 仅收录真实源码切片与工具查证返回，排除系统提示/反面示例/Critic反馈，防止污染角色反向核查
        observed_corpus_parts: List[str] = [source_corpus] if source_corpus is not None else []
        tool_history: List[str] = []
        tool_queried_files: set = set()
        raw_discoveries: Dict[str, Any] = {}
        seen_calls = set()

        if anomalies:
            anomaly_lines = [f"- [{a.code}] ({a.severity}) {a.message}" for a in anomalies]
            evidence_blocks.append(
                "### [系统异常探测器提示]\n"
                + "\n".join(anomaly_lines)
                + "\n建议优先使用 `codegraph_explore` / `search_code` / `read_code_lines` 补全缺失链路。"
            )

        last_asset: Optional[FeatureAsset] = None
        last_critic = CriticReport(passed=False, issues=["未执行校验"])

        explore_budget = 0 if self.max_steps == 1 else (self.max_steps - 1)
        critic_retry_budget = 0 if self.max_steps == 1 else self.max_critic_retries
        explore_steps = 0
        critic_retries = 0
        total_turns = 0
        max_total_turns = max(1, explore_budget + critic_retry_budget + 2)
        critic_history: List[Dict[str, Any]] = []

        def _build_metadata() -> Dict[str, Any]:
            meta_dict: Dict[str, Any] = {
                "mode": mode,
                "steps_taken": total_turns,
                "explore_steps": explore_steps,
                "critic_retries": critic_retries,
                "tool_calls": tool_history,
                "tool_calls_count": len(tool_history),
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
            if raw_discoveries:
                meta_dict["memory_discoveries"] = raw_discoveries
            return meta_dict

        while total_turns < max_total_turns:
            total_turns += 1
            can_explore = (explore_steps < explore_budget)
            is_hard_final_turn = (not can_explore and critic_retries >= critic_retry_budget)

            use_fast_mode = (
                total_turns == 1
                and can_explore
                and len(anomalies) > 0
                and any(a.severity == "HIGH" for a in anomalies)
            )
            effort = "none" if use_fast_mode else None

            turn_prompt = base_user_prompt
            if evidence_blocks:
                turn_prompt += "\n\n【四、智能体内循环调查补充证据与反馈】\n" + "\n\n".join(evidence_blocks)

            if not can_explore and self.max_steps > 1:
                turn_prompt += "\n\n【重要指令】探索轮次配额已用尽，本轮必须直接输出 `\"status\": \"READY\"` 的完整业务规则与测试用例 JSON，不得再请求 NEED_CONTEXT。"
            elif use_fast_mode:
                turn_prompt += "\n\n【快速调查提示】检测到静态提取存在高优先级盲区，请先用 `NEED_CONTEXT` 请求必要的工具查证以补全接口或规则。"

            resp_dict = self.model_provider.complete_json(
                AGENTIC_SYSTEM_PROMPT,
                turn_prompt,
                reasoning_effort=effort
            )

            status = str(resp_dict.get("status", "READY")).upper()

            if status == "NEED_CONTEXT" and can_explore:
                explore_steps += 1
                reqs = resp_dict.get("requests") or []
                reasoning = resp_dict.get("reasoning", "")
                logger.info("[AgenticLoop 探索第 %s/%s 轮] 主动请求补查: %s...", explore_steps, explore_budget, reasoning[:80])
                new_evidence = []
                for req in reqs[:4]:
                    if not isinstance(req, dict):
                        continue
                    tname = str(req.get("tool", "")).strip()
                    call_sig = json.dumps(req, sort_keys=True, ensure_ascii=False)
                    if call_sig in seen_calls:
                        new_evidence.append(f"[重复调用已跳过] {tname}")
                        continue
                    seen_calls.add(call_sig)
                    tool_history.append(f"Step{total_turns}:{tname}({req})")

                    before_obs = toolkit.get_observed_files()
                    res_text = self._execute_tool(toolkit, tname, req)
                    after_obs = toolkit.get_observed_files()
                    if tname == "read_code_lines":
                        fp = str(req.get("file_path") or req.get("file") or "").strip().replace("\\", "/")
                        if fp and not res_text.startswith("[read_code_lines]"):
                            tool_queried_files.add(fp)
                    else:
                        for nf in (after_obs - before_obs):
                            if "/" in nf or "." in nf:
                                tool_queried_files.add(nf.replace("\\", "/"))

                    if len(res_text) > self.MAX_TOOL_OUTPUT_CHARS:
                        res_text = res_text[:self.MAX_TOOL_OUTPUT_CHARS] + "\n... (工具输出过长已截断)"
                    observed_corpus_parts.append(res_text)
                    new_evidence.append(f"#### 工具返回: `{tname}`\n```\n{res_text}\n```")

                if not new_evidence:
                    evidence_blocks.append("工具调用为空或参数重复，请直接依据现有全部证据输出 `status='READY'`。")
                else:
                    evidence_blocks.extend(new_evidence)
                continue

            # 提取可选 memory_discoveries 副产物，不干扰 FeatureAsset 强校验
            disc_val = resp_dict.get("memory_discoveries")
            if isinstance(disc_val, dict):
                raw_discoveries = disc_val

            asset_payload = {k: v for k, v in resp_dict.items() if k not in ("status", "memory_discoveries")}
            try:
                last_asset = FeatureAsset.model_validate(asset_payload)
            except Exception as val_err:
                if is_hard_final_turn:
                    raise
                critic_retries += 1
                critic_history.append({
                    "turn": total_turns,
                    "stage": "SCHEMA_VALIDATE",
                    "passed": False,
                    "grounding_score": 0.0,
                    "issues": [str(val_err)[:300]],
                    "warnings": [],
                })
                logger.warning("[Schema 校验驳回 Turn %s] 字段契约不符合 Pydantic 定义，要求修正...", total_turns)
                evidence_blocks.append(
                    f"### [JSON Schema 校验失败 - 请修正字段类型与结构]\n{str(val_err)[:1000]}"
                )
                continue

            # Stage 1: 若处于 srs 模式，或尚未生成 test_cases（两阶段模式），先校验 SRS 与业务规则
            stage1_require_cases = (mode == "full" and len(last_asset.test_cases) > 0)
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
            clean_corpus = "\n".join(p for p in observed_corpus_parts if p)
            last_critic = CriticValidator.verify(
                asset=last_asset,
                observed_files=toolkit.get_observed_files(),
                network_calls=network_calls,
                backend_slices=backend_slices,
                require_test_cases=stage1_require_cases,
                unresolved_dict_codes=unresolved_dict_codes,
                field_label_to_dict=field_label_to_dict,
                expected_field_labels=expected_field_labels,
                expected_action_names=expected_action_names,
                known_roles=known_roles,
                source_corpus=clean_corpus
            )
            critic_history.append({
                "turn": total_turns,
                "stage": "STAGE1_SRS",
                "passed": last_critic.passed,
                "grounding_score": last_critic.grounding_score,
                "issues": list(last_critic.issues),
                "warnings": list(last_critic.warnings),
            })

            if last_critic.passed or critic_retries >= critic_retry_budget:
                # Stage 2: 若为 full 模式且 Stage 1 只产出了 SRS（未产出 test_cases），生成可追溯测试用例并纳入 Critic 纠错闭环
                if mode == "full" and not last_asset.test_cases:
                    stage2_feedback = ""
                    for s2_attempt in range(1, 3):
                        self._generate_stage2_test_cases(
                            last_asset,
                            prefused_data_dictionary=prefused_data_dictionary,
                            dict_context_text=dict_context_text,
                            critic_feedback=stage2_feedback
                        )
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
                            source_corpus=clean_corpus
                        )
                        critic_history.append({
                            "turn": total_turns,
                            "stage": "STAGE2_CASES",
                            "attempt": s2_attempt,
                            "passed": last_critic.passed,
                            "grounding_score": last_critic.grounding_score,
                            "issues": list(last_critic.issues),
                            "warnings": list(last_critic.warnings),
                        })
                        # 检查是否有仅由 Stage 2 导致的硬性问题（空用例或伪状态变量）
                        s2_issues = [
                            iss for iss in last_critic.issues
                            if "test_cases" in iss or "测试用例" in iss
                        ]
                        if not s2_issues or s2_attempt >= 2:
                            break
                        logger.warning("[Stage 2 Critic 驳回 第 %s/2 次] 发现 %s 个用例问题，自动重写...", s2_attempt, len(s2_issues))
                        stage2_feedback = "\n".join(f"- {iss}" for iss in s2_issues)

                last_asset.agent_metadata = _build_metadata()
                return last_asset, last_critic

            # Critic 驳回，独立消耗 Critic 修正配额，将具体问题喂回下一轮修正
            critic_retries += 1
            logger.warning("[Critic 驳回 修正 %s/%s] 发现 %s 个问题，正在要求修正...", critic_retries, critic_retry_budget, len(last_critic.issues))
            feedback = "### [Critic 裁判驳回意见 - 请立即修正以下问题]\n" + "\n".join(
                f"- {iss}" for iss in last_critic.issues
            )
            evidence_blocks.append(feedback)

        # 兜底返回
        assert last_asset is not None
        last_asset.agent_metadata = _build_metadata()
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
    ):
        """Stage 2: 基于已实证的 SRS 子用例、预融合字段字典与业务规则，生成可追溯测试用例"""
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
        except Exception as e:
            logger.warning("[Stage 2 测试用例生成警告] %s", e)

    @staticmethod
    def _execute_tool(toolkit: IInvestigationToolkit, tool_name: str, args: Dict[str, Any]) -> str:
        if tool_name == "codegraph_explore":
            return toolkit.codegraph_explore(str(args.get("query", "")))
        if tool_name == "read_code_lines":
            return toolkit.read_code_lines(
                file_path=str(args.get("file_path") or args.get("file", "")),
                start=int(args.get("start", 1)),
                end=int(args.get("end", 120))
            )
        if tool_name == "search_code":
            return toolkit.search_code(
                keyword=str(args.get("keyword", "")),
                scope=str(args.get("scope", "all"))
            )
        return f"[未知工具: {tool_name}]"
