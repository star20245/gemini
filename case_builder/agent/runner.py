"""Minimal ReAct AgentLoop and FeatureInvestigator (Explore -> Draft -> Gate + Patch -> Stage2)."""
from __future__ import annotations

import contextvars
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Literal, Optional, Sequence, Set, Tuple, Type

from pydantic import BaseModel

from ..config import ProgressivePolicy
from ..context.builder import EntryContext
from ..context.rules import format_rules_prompt, load_rules, match_rules
from ..llm.entities import (
    AccessControlSpec,
    ApiContractEntity,
    BehaviorUnitPlan,
    BusinessRuleEntity,
    FeatureAsset,
    FeaturePatchOutput,
    PageBehaviorPlan,
    SrsDraftOutput,
    Stage2TestCasesOutput,
    SubUseCaseSpec,
    TableSchemaEntity,
    TestCaseEntity,
    apply_feature_patch,
)
from ..llm.provider import GatewayRequestError, IModelProvider, ToolCall, llm_call_stage
from ..llm.schema import format_validation_error, render_pydantic_prompt_template
from ..utils import clamp_budget
from ..workspace.normalizer import PathNormalizer
from .critic import CriticReport, verify_asset
from .ledger import SourceLedger
from .tools import LocalCodeGraphToolkit, ToolRegistry
from .verifier import SemanticEvidenceVerifier, SemanticVerificationResult

logger = logging.getLogger(__name__)

ProgressivePlanCallback = Callable[[str, PageBehaviorPlan], None]

_CODE_DISCOVERY_CODES = frozenset({
    "UNOBSERVED_ANCHOR", "ANCHOR_LINE_UNOBSERVED", "ANCHOR_LINE_OUT_OF_RANGE",
    "MISSING_SOURCE_ANCHOR", "HIGH_ANOMALY_ALL_INFERRED", "EMPTY_RULES",
})

_SHARED_EXAMPLES = {
    "summary": "1-2句话业务功能概述（去代码变量名）",
    "sub_use_cases[].actors": "参与者角色（有角色实证用实证角色；无实证写'具备当前菜单访问权限的已登录用户'，禁编岗位名）",
    "sub_use_cases[].scene_type": "LIST | FORM | CUSTOM_PAGE | BACKGROUND",
    "table_schemas[].key_columns": ["col1", "col2"],
    "api_contracts[].endpoint": "POST /api/orders/create",
    "business_rules[].rule_id": "BR_001",
    "business_rules[].code_anchor": "真实相对路径:起始行-结束行；同文件多段用逗号；跨文件用分号；无本地源码外部接口写【契约推演】",
    "business_rules[].description": "只描述一个可被锚点源码直接证实的原子行为，所含数值/默认值/提示文案须出现在锚点行中",
}

_SRS_TPL = render_pydantic_prompt_template(
    SrsDraftOutput, exclude_fields=("anchor", "dict_code", "verification_tier"),
    field_examples=_SHARED_EXAMPLES, indent=None,
)
_STAGE2_TPL = render_pydantic_prompt_template(
    Stage2TestCasesOutput,
    field_examples={
        "test_cases[].case_id": "TC_001",
        "test_cases[].type": "POSITIVE | NEGATIVE | BOUNDARY | SECURITY",
        "test_cases[].related_rules": ["BR_001"],
    },
    indent=None,
)

SRS_SYSTEM_PROMPT = f"""你是一个具备自主源码调查能力的产品需求分析师与全栈架构专家。
你的产出物是给产品经理与测试工程师阅读的【功能需求规格说明书（SRS）】与可追溯溯源资产。

【自主取证与输出规范】
1. 当上下文存在盲区、源码被截断或存在间接调用时，按需调用只读工具（`codegraph_explore` 首选、`outline_file` 定位、`read_code_lines` 精读、`search_code` 检索）；证据充足时直接输出完整 JSON。
2. 子用例拆分：列表+弹窗拆为 `LIST` 与 `FORM`；纯列表用 `LIST`；纯表单用 `FORM`；仪表盘/自定义页用 `CUSTOM_PAGE`；后台任务用 `BACKGROUND`。
3. 严格实证与防盲猜保底：`code_anchor` 中文件路径与行号必须真实存在于本轮已展示或工具读取过的文件中，**严禁猜测未展示的行号**；若某子断言依赖未展示的常量定义、模板绑定或后端实现且当前无工具可查，必须删去该子断言或收窄至已见源码可证实的范围；无本地源码外部接口写 `【契约推演】`。
4. 原子规则、多段锚点与防以偏概全：
   - 一条 `business_rules` 只描述一个可被锚点源码直接证实的原子行为（数值/默认值/边界/状态值/提示文案必须与源码逐字一致），**建议提炼 6~15 条**，保持凝练且避免在不同字段间重复拷贝；
   - 规则涉及同文件常量定义或前端模板绑定+脚本逻辑时，用逗号合并多段行号（`path/ViewFile:44-53,100-113`），跨文件用分号（`FrontendFile:10-20; BackendFile:30-45`）；
   - **禁止以偏概全**：未逐项核实全部字段/分支/接口前，严禁写“所有/全部/统一/均……”，须准确限定作用域或列明例外分支。
5. 确定性主键复用：已锁定的 `api_contracts` 与 `table_schemas` 主键原样复用，聚焦核心业务接口语义，无需机械铺陈样板字段。

最终输出 JSON 结构（严格遵守字段名）：
{_SRS_TPL}"""

_BR_ID_RE = re.compile(r"\bBR_\d+\b", re.IGNORECASE)


def _build_stage2_prompt(min_cases: int, max_cases: int, unit_scope: str = "") -> str:
    scope_line = f"（仅覆盖本动作单元：{unit_scope}）" if unit_scope else ""
    return f"""请基于上述已核实的 SRS 需求规格与 `business_rules`，生成 **{min_cases}~{max_cases} 条** 覆盖 `POSITIVE | NEGATIVE | BOUNDARY | SECURITY` 适用维度的端到端测试用例{scope_line}。
要求：
1. 独立操作全覆盖：每个子用例、每个独立操作按钮（`buttons`）与核心写操作均应有至少 1 条核心正向用例覆盖，不得遗漏独立按钮；
2. 组合压缩、拒绝注水：将强相关规则（如同一表单的多项必填校验、同一弹窗的联动规则）组合进同一条端到端用例；仅在存在真实校验、状态分支或明确权限标识时补写异常/边界/安全用例，严禁为每个按钮机械凑四类或微变体重复凑数；
3. 有对应业务规则时通过 `related_rules` 精准关联真实 `BR_xxx`（若某操作无直接对应规则则留空 `[]`，严禁硬凑无关编号）；严禁把内部 UI/loading 状态变量当作用户输入，保持描述精炼；
4. 严格按以下 JSON 字段名输出（禁止更改或遗漏任何字段名）：
{_STAGE2_TPL}"""


STAGE2_FOLLOWUP_PROMPT = _build_stage2_prompt(6, 12)

_S1_PLAN_TPL = render_pydantic_prompt_template(PageBehaviorPlan, indent=None)

_S1_DECOMPOSE_SYSTEM_PROMPT = f"""你是资深全栈系统架构师。请基于给定的页面轻量事实索引（前端文件大纲 + 按前端调用组件×后端模块预聚簇的路由地图），将该复杂页面按**独立功能闭环**拆分为若干个互不重叠的高内聚动作单元，并提炼页面级共享上下文。

【通用拆解原则】
1. `route_paths` 必须原样取自输入索引中的路由（**带方法前缀**，如 `POST /system/user`、`PUT /system/user`、`IPC get_channels`），**所有后端路由必须 100% 分配到各单元，禁止遗漏或跨单元重复**；
2. **严格遵守确定性边界，区分“组件/实现内聚”与“跨组件数据联动”**：
   - **独立子组件簇**：标注为「独立子组件簇」的路由必须单独成单元，**严禁与主入口视图的路由混装**；子组件与主视图之间的数据联动关系（如点击节点触发列表刷新）请写入 `shared_context`；
   - **独立模块原子簇**：标注为「独立模块原子簇」的路由应保持完整，仅可与存在明确前置/后续调用闭环的关联路由合并，**严禁与无关功能拼盘**；若整页仅为单个不可分割的原子闭环，可直接输出 1 个单元（系统将自动回退单轮）；
   - **大模块簇**：标注为「大模块簇」的路由请按前端弹窗、表单或读写交互闭环自然拆分为多个纯净单元（每单元尽量 1~6 条强关联路由）；
3. `shared_context` 提炼跨单元共享的全局参数、模式开关、跨组件联动关系、公共权限或字典；
4. `frontend_files` 仅列出本单元实际涉及的前端文件相对路径（独立子组件单元不要塞入主入口文件，主入口单元也不要塞入无关子组件），`frontend_focus` 说明该单元聚焦的界面区块、弹窗、函数或行号区间；
5. 严格按以下 JSON 字段名输出单个合法 JSON 对象：
{_S1_PLAN_TPL}"""


@dataclass
class GateResult:
    passed: bool
    feedback: str = ""
    allow_tools: bool = False
    retry_kind: Literal["evidence", "semantic", "default"] = "default"
    record: Dict[str, Any] = field(default_factory=dict)
    payload: Any = None


@dataclass
class LoopResult:
    output: Optional[BaseModel] = None
    gate_result: Optional[GateResult] = None
    gate_history: List[Dict[str, Any]] = field(default_factory=list)
    steps_taken: int = 0
    tool_turns: int = 0
    gate_retries: int = 0
    evidence_retries: int = 0
    semantic_retries: int = 0
    tool_history: List[str] = field(default_factory=list)
    messages: List[Dict[str, Any]] = field(default_factory=list)
    error_message: str = ""


class AgentLoop:
    """Clean, single-track ReAct loop: EXPLORE (tools) -> DRAFT/PATCH (json_schema) -> GATE -> FIX."""

    def __init__(
        self,
        provider: IModelProvider,
        tools: ToolRegistry,
        output_schema: Type[BaseModel],
        gate: Callable[[Any, int], GateResult],
        *,
        max_tool_turns: int = 3,
        max_gate_retries: int = 1,
        require_initial_tool: bool = False,
        start_with_tools: bool = True,
        max_calls_per_turn: int = 4,
        max_history_tool_chars: int = 14000,
        soft_tool_output_chars: int = 1800,
        patch_schema: Optional[Type[BaseModel]] = None,
        patch_merger: Optional[Callable[[Any, Any], Any]] = None,
        can_use_patch: Optional[Callable[[Any], bool]] = None,
    ) -> None:
        self.provider = provider
        self.tools = tools
        self.output_schema = output_schema
        self.gate = gate
        self.max_tool_turns = max(0, int(max_tool_turns))
        self.max_gate_retries = max(0, int(max_gate_retries))
        self.require_initial_tool = require_initial_tool
        self.start_with_tools = start_with_tools
        self.max_calls_per_turn = max_calls_per_turn
        self.max_history_tool_chars = max(0, int(max_history_tool_chars))
        self.soft_tool_output_chars = max(200, int(soft_tool_output_chars))
        self.patch_schema = patch_schema
        self.patch_merger = patch_merger
        self.can_use_patch = can_use_patch

    @staticmethod
    def _compact_assistant_msg(content: str, limit: int = 2400) -> Dict[str, Any]:
        txt = (content or "").strip()
        if len(txt) > limit:
            txt = txt[:limit] + "\n... [内容过长已折叠]"
        return {"role": "assistant", "content": txt or "[空响应]"}

    @staticmethod
    def _call_sig(tc: ToolCall) -> str:
        return f"{tc.name}:{json.dumps(tc.arguments, sort_keys=True, ensure_ascii=False)}"

    @staticmethod
    def _is_full_draft_dict(parsed: Dict[str, Any]) -> bool:
        has_patch = any(k.startswith(("upsert_", "remove_")) for k in parsed)
        return ("feature_name" in parsed and "business_rules" in parsed) and not has_patch

    def run(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        initial_messages: Optional[List[Dict[str, Any]]] = None,
    ) -> LoopResult:
        if initial_messages:
            messages = list(initial_messages) + ([{"role": "user", "content": user_prompt}] if user_prompt else [])
        else:
            messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}]

        result = LoopResult(messages=messages)
        openai_tools = self.tools.to_openai_tools() if len(self.tools) > 0 else None
        eff_max_tool_turns = self.max_tool_turns
        phase: Literal["EXPLORE", "DRAFT"] = "EXPLORE" if (openai_tools and eff_max_tool_turns > 0 and self.start_with_tools) else "DRAFT"
        max_total_turns = max(3, eff_max_tool_turns + self.max_gate_retries * 4 + 4)
        seen_calls: Set[str] = set()
        cum_tool_chars = 0
        format_retries = 0
        patch_active = False
        disable_reasoning_next = False

        for turn_no in range(1, max_total_turns + 1):
            result.steps_taken = turn_no
            if result.tool_turns >= eff_max_tool_turns:
                phase = "DRAFT"
            can_tools = phase == "EXPLORE" and openai_tools is not None
            use_patch = (not can_tools) and patch_active and self.patch_schema is not None and result.output is not None
            active_schema = self.patch_schema if use_patch else self.output_schema
            stage = "EXPLORE" if can_tools else ("PATCH" if use_patch else "SYNTHESIZE")
            effort_override = "none" if disable_reasoning_next else None
            disable_reasoning_next = False

            try:
                with llm_call_stage(stage):
                    turn = self.provider.chat_turn(
                        messages=messages,
                        tools=openai_tools if can_tools else None,
                        tool_choice="auto" if can_tools else None,
                        reasoning_effort=effort_override,
                        response_schema=None if can_tools else active_schema,
                    )
            except GatewayRequestError:
                raise
            except Exception as exc:
                format_retries += 1
                if format_retries > 1 or turn_no >= max_total_turns:
                    result.error_message = f"第 {turn_no} 步调用/解析失败: {exc}"
                    raise
                messages.append({"role": "user", "content": f"上轮响应异常 ({str(exc)[:300]})，请严格输出单个以 `{{` 开头的合法 JSON 对象。"})
                phase = "DRAFT"
                continue

            if turn.tool_calls:
                messages.append({
                    "role": "assistant", "content": turn.content,
                    "tool_calls": [
                        {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": json.dumps(c.arguments, ensure_ascii=False) if isinstance(c.arguments, dict) else str(c.arguments)}}
                        for c in turn.tool_calls
                    ],
                })
                if not can_tools:
                    for tc in turn.tool_calls:
                        messages.append({"role": "tool", "tool_call_id": tc.id, "name": tc.name, "content": "[工具已禁用] 请直接输出以 `{` 开头的合法 JSON。"})
                    phase = "DRAFT"
                    continue

                result.tool_turns += 1
                batch = turn.tool_calls[:self.max_calls_per_turn]
                runnable: List[Tuple[int, ToolCall]] = []
                dup_idx: Set[int] = set()
                for idx, tc in enumerate(batch):
                    sig = self._call_sig(tc)
                    if sig in seen_calls:
                        dup_idx.add(idx)
                    else:
                        seen_calls.add(sig)
                        runnable.append((idx, tc))

                exec_map: Dict[int, Any] = {}
                if len(runnable) >= 2:
                    with ThreadPoolExecutor(max_workers=min(4, len(runnable))) as pool:
                        futs = {idx: pool.submit(self.tools.execute, tc.name, tc.arguments) for idx, tc in runnable}
                        exec_map = {idx: f.result() for idx, f in futs.items()}
                else:
                    for idx, tc in runnable:
                        exec_map[idx] = self.tools.execute(tc.name, tc.arguments)

                for idx, tc in enumerate(turn.tool_calls):
                    if idx >= self.max_calls_per_turn:
                        out = f"[已跳过] 超过单轮工具调用上限 ({self.max_calls_per_turn})"
                    elif idx in dup_idx:
                        out = f"[重复调用已跳过] {tc.name}"
                    else:
                        tres = exec_map[idx]
                        result.tool_history.append(f"Step{turn_no}:{tc.name}({tres.normalized_args or tc.arguments})")
                        out = tres.output
                    if self.max_history_tool_chars > 0 and cum_tool_chars >= self.max_history_tool_chars and len(out) > self.soft_tool_output_chars:
                        out = out[:self.soft_tool_output_chars] + "\n... (工具历史已达软预算，本条输出已截断)"
                    cum_tool_chars += len(out)
                    messages.append({"role": "tool", "tool_call_id": tc.id, "name": tc.name, "content": out})

                if result.tool_turns >= eff_max_tool_turns:
                    phase = "DRAFT"
                    messages.append({"role": "user", "content": "【直接输出模式】探索轮次已用尽，工具已关闭，请直接输出以 `{` 开头的完整合法 JSON。"})
                continue

            # Handle non-tool response
            if turn.truncated:
                format_retries += 1
                messages.append({"role": "assistant", "content": "[上轮输出因 max_tokens 被截断，已丢弃]"})
                if format_retries > 1 or turn_no >= max_total_turns:
                    if use_patch and result.output is not None:
                        return result
                    result.error_message = "输出因 max_tokens 截断"
                    raise ValueError(result.error_message)
                messages.append({"role": "user", "content": "上轮输出被截断，请大幅精简各字段描述（保留 6~15 条核心原子规则），重新输出以 `{` 开头的完整合法 JSON。"})
                disable_reasoning_next = True
                phase = "DRAFT"
                continue

            if turn.parsed_dict is None:
                if can_tools and self.require_initial_tool and result.tool_turns == 0 and turn_no < max_total_turns:
                    messages.append({"role": "assistant", "content": turn.content[:400]})
                    messages.append({"role": "user", "content": "存在高优先级源码盲区，请先调用只读工具核实源码。"})
                    continue
                if can_tools:
                    messages.append({"role": "assistant", "content": turn.content[:400]})
                    messages.append({"role": "user", "content": "【直接输出模式】探索已结束，工具已关闭，请直接输出以 `{` 开头的完整合法 JSON。"})
                    phase = "DRAFT"
                    continue
                format_retries += 1
                messages.append({"role": "assistant", "content": turn.content[:400]})
                if format_retries > 2 or turn_no >= max_total_turns:
                    if use_patch and result.output is not None:
                        return result
                    result.error_message = "响应正文不是合法 JSON 对象"
                    raise ValueError(result.error_message)
                messages.append({"role": "user", "content": "【格式纠偏】工具调用已关闭，请直接输出单个以 `{` 开头、`}` 结尾的合法 JSON 对象，严禁输出任何解释文本。"})
                continue

            is_patch_payload = bool(
                patch_active
                and self.patch_schema is not None
                and self.patch_merger is not None
                and result.output is not None
                and not self._is_full_draft_dict(turn.parsed_dict)
                and (use_patch or any(k.startswith(("upsert_", "remove_")) or k == "summary" for k in turn.parsed_dict))
            )
            try:
                if is_patch_payload:
                    patch_obj = self.patch_schema.model_validate(turn.parsed_dict)  # type: ignore[union-attr]
                    draft_obj = self.patch_merger(result.output, patch_obj)  # type: ignore[misc]
                else:
                    draft_obj = self.output_schema.model_validate(turn.parsed_dict)
            except Exception as exc:
                format_retries += 1
                err = format_validation_error(exc, raw_data=turn.parsed_dict, root_model=active_schema, max_groups=6, max_chars=800)
                logger.warning("[AgentLoop] Step %s %s Schema 校验失败 (retry=%s): %s", turn_no, stage, format_retries, err)
                if format_retries > 1 or turn_no >= max_total_turns:
                    if use_patch and result.output is not None:
                        return result
                    result.error_message = f"Schema 校验失败: {err}"
                    raise ValueError(result.error_message) from exc
                messages.append(self._compact_assistant_msg(turn.content))
                messages.append({"role": "user", "content": f"### [JSON Schema 校验失败 - 请仅修正以下字段后重新输出合法 JSON]\n{err}"})
                phase = "DRAFT"
                continue

            format_retries = 0
            messages.append(turn.raw_assistant_msg or {"role": "assistant", "content": turn.content})
            gate_res = self.gate(draft_obj, turn_no)
            if gate_res.record:
                result.gate_history.append(gate_res.record)
            result.output = draft_obj
            result.gate_result = gate_res
            if gate_res.passed or turn_no >= max_total_turns:
                return result

            # Separate retry budgets for evidence gaps vs semantic contradictions
            if gate_res.retry_kind == "evidence":
                if result.evidence_retries >= self.max_gate_retries:
                    return result
                result.evidence_retries += 1
            elif gate_res.retry_kind == "semantic":
                if result.semantic_retries >= self.max_gate_retries:
                    return result
                result.semantic_retries += 1
            elif result.gate_retries >= self.max_gate_retries:
                return result
            result.gate_retries += 1

            messages.append({"role": "user", "content": gate_res.feedback or "门禁未通过，请修正后重新输出。"})
            patch_active = bool(self.patch_schema is not None and self.patch_merger is not None and (self.can_use_patch is None or self.can_use_patch(result.output)))
            if gate_res.allow_tools and openai_tools is not None:
                if result.tool_turns >= eff_max_tool_turns:
                    eff_max_tool_turns += 1
                phase = "EXPLORE"
            else:
                phase = "DRAFT"

        if result.output is None:
            raise RuntimeError(result.error_message or f"达到最大步数 ({max_total_turns}) 仍未产出合法 JSON")
        return result


class FeatureInvestigator:
    """High-level entry investigator wiring SourceLedger, Tools, AgentLoop, Critic, SemanticVerifier, and Stage 2."""

    PROGRESSIVE_MIN_MATCHED_SLICES = 6
    PROGRESSIVE_LARGE_CLUSTER_MIN = 7
    PROGRESSIVE_MIN_NETWORK_CALLS = 12
    PROGRESSIVE_ALT_MIN_SLICES = 6
    PROGRESSIVE_ALT_MIN_D0_CHARS = 10_000
    PROGRESSIVE_MAX_UNITS = 8

    def __init__(
        self,
        provider: IModelProvider,
        *,
        max_steps: int = 5,
        max_critic_retries: int = 1,
        semantic_critic: str = "strict",
        verifier_provider: Optional[IModelProvider] = None,
        include_user_rules: Optional[bool] = None,
        max_unit_workers: Optional[int] = None,
        progressive_policy: Optional[ProgressivePolicy] = None,
    ) -> None:
        self.provider = provider
        self.verifier_provider = verifier_provider or provider
        self.max_steps = max(1, int(max_steps))
        self.max_critic_retries = max(0, int(max_critic_retries))
        ns = (semantic_critic or "strict").strip().lower()
        self.semantic_critic = ns if ns in ("strict", "warn", "off") else "strict"
        self.include_user_rules = include_user_rules
        base_policy = progressive_policy or ProgressivePolicy()
        if max_unit_workers is not None:
            base_policy = base_policy.model_copy(
                update={"max_unit_workers": max(1, int(max_unit_workers))}
            )
        self.progressive_policy = base_policy
        self.max_unit_workers = self.progressive_policy.max_unit_workers

    @staticmethod
    def _apply_verification_tiers(asset: FeatureAsset, sem: Optional[SemanticVerificationResult]) -> None:
        verdict_map = {(v.rule_id or "").strip().upper(): v.verdict for v in (sem.verdicts if sem else [])}
        for idx, r in enumerate(asset.business_rules, 1):
            rid = (r.rule_id or f"BR_{idx:03d}").strip().upper()
            if (r.anchor and r.anchor.grounding == "inferred") or "契约推演" in (r.code_anchor or ""):
                r.verification_tier = "INFERRED"
            elif verdict_map.get(rid) == "SUPPORTED":
                r.verification_tier = "SEMANTIC"
            else:
                r.verification_tier = "ANCHOR"

    @classmethod
    def _unit_capacity_bounds(
        cls,
        total_routes: int,
        policy: Optional[ProgressivePolicy] = None,
    ) -> Tuple[int, int]:
        max_units_cap = policy.max_units if policy is not None else cls.PROGRESSIVE_MAX_UNITS
        max_per_unit = policy.max_routes_per_unit if policy is not None else 6
        max_units = max(2, min(max_units_cap, max(2, (max(1, total_routes) + 1) // 2)))
        return max_units, max_per_unit

    def _should_decompose(self, ctx: EntryContext, context_builder: Optional[Any]) -> bool:
        policy = self.progressive_policy
        if not policy.enabled or context_builder is None or self.max_steps <= 1:
            return False
        matched = [s for s in ctx.backend_slices if s.matched]
        if len(ctx.network_calls) >= policy.min_network_calls:
            return True
        if len(matched) < policy.min_matched_slices:
            return False
        if hasattr(context_builder, "compute_fact_clusters"):
            clusters = context_builder.compute_fact_clusters(ctx)
            matched_clusters = [
                [s for s, _ in items if s.matched]
                for items in clusters.values()
            ]
            matched_clusters = [c for c in matched_clusters if c]
            max_cluster_size = max((len(c) for c in matched_clusters), default=0)
            if max_cluster_size >= policy.large_cluster_min:
                return True
            if len(matched_clusters) >= 2:
                return True
        elif len(matched) >= policy.large_cluster_min:
            return True
        if len(matched) >= policy.alt_min_slices:
            d0_chars = sum(
                len(it.code_snippet or "")
                for s in matched
                for it in s.call_tree
                if it.depth == 0 and it.code_snippet
            )
            return d0_chars >= policy.alt_min_d0_chars
        return False

    @staticmethod
    def _reconcile_behavior_plan(
        plan: PageBehaviorPlan,
        ctx: EntryContext,
        *,
        normalizer: Optional[PathNormalizer] = None,
        policy: Optional[ProgressivePolicy] = None,
    ) -> Optional[PageBehaviorPlan]:
        """Deterministically guarantee 100% non-overlapping (method, path) route assignment and balanced units."""
        eff_norm = normalizer or PathNormalizer()
        all_slices = list(ctx.backend_slices)
        canon_specs: List[Tuple[str, str, str, str]] = []
        seen_canon: Set[str] = set()
        for s in all_slices:
            rp = (s.route_path or s.route_name or "").strip()
            if not rp:
                continue
            rm = (s.route_method or "").strip().upper()
            canon = f"{rm} {rp}" if rm and not rp.upper().startswith(f"{rm} ") else rp
            ck = canon.lower()
            if ck in seen_canon:
                continue
            seen_canon.add(ck)
            canon_specs.append((canon, rm, rp.lower(), (s.controller_file or "").lower()))
        if not canon_specs:
            return None

        canon_by_exact = {canon.lower(): canon for canon, _, _, _ in canon_specs}
        ctrl_by_canon = {canon.lower(): ctrl for canon, _, _, ctrl in canon_specs}
        assigned_lower: Set[str] = set()
        clean_units: List[BehaviorUnitPlan] = []
        default_fe = [ctx.entry.component_path] if ctx.entry.component_path else []

        def _match_unassigned(raw_rp: str) -> Optional[str]:
            txt = (raw_rp or "").strip()
            if not txt:
                return None
            tl = txt.lower()
            if tl in canon_by_exact and tl not in assigned_lower:
                return canon_by_exact[tl]
            for canon, sm, sp_l, _ in canon_specs:
                if canon.lower() in assigned_lower:
                    continue
                if eff_norm.routes_match(txt, sp_l, method_b=sm) or eff_norm.routes_match(txt, canon):
                    return canon
            return None

        for idx, u in enumerate(plan.units, 1):
            kept_routes: List[str] = []
            for raw_rp in u.route_paths or []:
                matched_canon = _match_unassigned(raw_rp)
                if matched_canon and matched_canon.lower() not in assigned_lower:
                    assigned_lower.add(matched_canon.lower())
                    kept_routes.append(matched_canon)
            if not kept_routes:
                continue
            fe_files = [f.strip() for f in (u.frontend_files or []) if f and f.strip()] or list(default_fe)
            clean_units.append(BehaviorUnitPlan(
                unit_id=f"U{len(clean_units) + 1}",
                unit_name=(u.unit_name or f"动作单元{len(clean_units) + 1}").strip(),
                route_paths=kept_routes,
                frontend_files=fe_files,
                frontend_focus=(u.frontend_focus or "").strip(),
            ))

        if len(clean_units) < 2:
            return None

        # Assign any omitted routes to the best matching unit (same controller file or longest shared path prefix)
        for canon, _, sp_l, c_ctrl in canon_specs:
            cl = canon.lower()
            if cl in assigned_lower:
                continue
            best_u = clean_units[0]
            best_score = -1
            for u in clean_units:
                score = 0
                for ur in u.route_paths:
                    if c_ctrl and ctrl_by_canon.get(ur.lower(), "") == c_ctrl:
                        score += 10
                    _, ur_p = PathNormalizer.split_route_spec(ur)
                    segs_a = [seg for seg in sp_l.split("/") if seg]
                    segs_b = [seg for seg in ur_p.lower().split("/") if seg]
                    common = 0
                    for sa, sb in zip(segs_a, segs_b):
                        if sa == sb:
                            common += 1
                        else:
                            break
                    score = max(score, common)
                if score > best_score:
                    best_score = score
                    best_u = u
            best_u.route_paths.append(canon)
            assigned_lower.add(cl)

        max_units, max_per_unit = FeatureInvestigator._unit_capacity_bounds(len(canon_specs), policy=policy)

        # Cap at max_units by preferring same-controller adjacent pairs first, then smallest adjacent pair
        while len(clean_units) > max_units:
            def _merge_cost(i: int) -> Tuple[int, int]:
                c_a = {ctrl_by_canon.get(r.lower(), "") for r in clean_units[i].route_paths} - {""}
                c_b = {ctrl_by_canon.get(r.lower(), "") for r in clean_units[i + 1].route_paths} - {""}
                diff_ctrl_penalty = 0 if (c_a & c_b) else 1
                return (diff_ctrl_penalty, len(clean_units[i].route_paths) + len(clean_units[i + 1].route_paths))

            min_idx = min(range(len(clean_units) - 1), key=_merge_cost)
            a_u = clean_units[min_idx]
            b_u = clean_units.pop(min_idx + 1)
            a_u.unit_name = f"{a_u.unit_name}与{b_u.unit_name}"
            a_u.route_paths.extend(b_u.route_paths)
            a_u.frontend_files = list(dict.fromkeys([*a_u.frontend_files, *b_u.frontend_files]))
            a_u.frontend_focus = "；".join(filter(None, [a_u.frontend_focus, b_u.frontend_focus]))

        # Split any overloaded unit (> max_per_unit) along controller boundary first (never blindly halve across a sub-component)
        while len(clean_units) < max_units:
            heavy_idx = next(
                (i for i, u in enumerate(clean_units) if len(u.route_paths) > max_per_unit),
                None,
            )
            if heavy_idx is None:
                break
            hu = clean_units[heavy_idx]
            by_ctrl: Dict[str, List[str]] = {}
            for rp in hu.route_paths:
                ck = ctrl_by_canon.get(rp.lower(), "") or "default"
                by_ctrl.setdefault(ck, []).append(rp)
            if len(by_ctrl) >= 2:
                ordered_groups = sorted(by_ctrl.values(), key=len, reverse=True)
                left_routes: List[str] = list(ordered_groups[0])
                right_routes: List[str] = []
                for grp in ordered_groups[1:]:
                    if len(left_routes) + len(grp) <= max_per_unit and len(right_routes) > 0:
                        left_routes.extend(grp)
                    else:
                        right_routes.extend(grp)
            else:
                mid = len(hu.route_paths) // 2
                left_routes, right_routes = hu.route_paths[:mid], hu.route_paths[mid:]
            if not left_routes or not right_routes:
                break
            hu.route_paths = left_routes
            orig_name = hu.unit_name
            hu.unit_name = f"{orig_name}（A）"
            clean_units.insert(heavy_idx + 1, BehaviorUnitPlan(
                unit_id="",
                unit_name=f"{orig_name}（B）",
                route_paths=right_routes,
                frontend_files=list(hu.frontend_files),
                frontend_focus=hu.frontend_focus,
            ))

        for idx, u in enumerate(clean_units, 1):
            u.unit_id = f"U{idx}"

        return PageBehaviorPlan(
            page_summary=(plan.page_summary or "").strip(),
            shared_context=(plan.shared_context or "").strip(),
            units=clean_units,
        )

    def _decompose_behavior_units(self, ctx: EntryContext, context_builder: Any) -> Tuple[Optional[PageBehaviorPlan], str]:
        fact_index = context_builder.build_lightweight_fact_index(ctx)
        msgs = [
            {"role": "system", "content": _S1_DECOMPOSE_SYSTEM_PROMPT},
            {"role": "user", "content": fact_index},
        ]
        try:
            turn = None
            for attempt in range(2):
                with llm_call_stage("EXPLORE"):
                    turn = self.provider.chat_turn(
                        msgs, temperature=0.1, max_tokens=4096, reasoning_effort="none", response_schema=PageBehaviorPlan,
                    )
                if not turn.truncated and isinstance(turn.parsed_dict, dict):
                    break
                if attempt == 0:
                    msgs = list(msgs) + [
                        {"role": "assistant", "content": (turn.content or "")[:400]},
                        {"role": "user", "content": "上轮输出未解析为合法 JSON 对象，请仅输出单个以 `{` 开头、`}` 结尾且符合模板字段名的合法 JSON 对象，严禁输出任何解释文本或 Markdown 说明。"},
                    ]
            if turn is None or turn.truncated or not isinstance(turn.parsed_dict, dict):
                logger.warning("[S1-Decompose] 拆解输出截断或非 JSON (truncated=%s)，回退单单元模式", getattr(turn, "truncated", None))
                return None, fact_index
            raw_plan = PageBehaviorPlan.model_validate(turn.parsed_dict)
            return self._reconcile_behavior_plan(
                raw_plan,
                ctx,
                normalizer=getattr(context_builder, "normalizer", None),
                policy=self.progressive_policy,
            ), fact_index
        except GatewayRequestError:
            raise
        except Exception as exc:
            logger.warning("[S1-Decompose] 拆解失败，回退单单元模式: %s", exc)
            return None, fact_index

    @staticmethod
    def _serialize_srs_for_stage2(asset: FeatureAsset) -> str:
        payload = {
            "feature_name": asset.feature_name,
            "menu_path": asset.menu_path,
            "api_endpoint": asset.api_endpoint,
            "summary": asset.summary,
            "sub_use_cases": [
                {
                    "use_case_name": u.use_case_name,
                    "scene_type": u.scene_type,
                    "case_business_rules": u.case_business_rules,
                    "form_fields": [{"label": f.label, "widget_type": f.widget_type, "business_rule": f.business_rule} for f in u.form_fields],
                    "list_columns": [{"label": c.label, "display_rule": c.display_rule} for c in u.list_columns],
                    "filters": [{"label": fl.label, "widget_type": fl.widget_type, "description": fl.description} for fl in u.filters],
                    "buttons": [{"name": b.name, "logic": b.logic} for b in u.buttons],
                    "flow_steps": [{"step_no": s.step_no, "system_behavior": s.system_behavior, "business_rule": s.business_rule} for s in u.flow_steps],
                }
                for u in asset.sub_use_cases
            ],
            "api_contracts": [
                {"endpoint": ac.endpoint, "purpose": ac.purpose, "request_params": ac.request_params, "error_handling": ac.error_handling}
                for ac in asset.api_contracts
            ],
            "business_rules": [
                {"rule_id": r.rule_id, "rule_type": r.rule_type, "tier": r.tier, "related_action": r.related_action, "code_anchor": r.code_anchor, "description": r.description}
                for r in asset.business_rules
            ],
        }
        return json.dumps(payload, ensure_ascii=False)

    @staticmethod
    def _rewrite_br_refs(text: str, id_map: Dict[str, str]) -> str:
        if not text:
            return text
        if not id_map:
            cleaned = _BR_ID_RE.sub("", text)
        else:
            def _repl(m: re.Match[str]) -> str:
                tok = m.group(0).upper()
                return id_map.get(tok, "")
            cleaned = _BR_ID_RE.sub(_repl, text)
        if cleaned == text:
            return text
        cleaned = re.sub(r"[（(]\s*[)）]", "", cleaned)
        cleaned = re.sub(r"(?:[,，、;；]\s*){2,}", ", ", cleaned)
        cleaned = re.sub(r"^\s*[,，、;；]+\s*|\s*[,，、;；]+\s*$", "", cleaned)
        return cleaned.strip()

    @classmethod
    def _rewrite_br_refs_recursive(cls, value: Any, id_map: Dict[str, str]) -> Any:
        if isinstance(value, str):
            return cls._rewrite_br_refs(value, id_map) if _BR_ID_RE.search(value) else value
        if isinstance(value, list):
            return [cls._rewrite_br_refs_recursive(item, id_map) for item in value]
        if isinstance(value, dict):
            return {k: cls._rewrite_br_refs_recursive(v, id_map) for k, v in value.items()}
        return value

    _TABLE_PREFIX_WHITELIST = frozenset({
        "t", "tb", "tbl", "sys", "biz", "app", "core", "base", "cfg", "conf",
        "meta", "rel", "map", "log", "his", "tmp", "kb", "kl", "act", "wf",
    })
    _AUDIT_COLUMNS = frozenset({
        "id", "tenant_id", "org_id", "dept_id", "del_flag", "is_deleted", "deleted", "status", "version", "remark",
        "create_by", "created_by", "create_time", "created_at", "create_date",
        "update_by", "updated_by", "update_time", "updated_at", "update_date",
        "creator", "updater", "modifier", "modify_time", "gmt_create", "gmt_modified",
    })

    @staticmethod
    def _table_stem_info(ts: TableSchemaEntity) -> Tuple[str, bool, str, Set[str]]:
        raw_tn = re.split(r"[（(\s]", (ts.table_name or "").strip(), 1)[0].strip().lower()
        is_ascii = bool(re.match(r"^[a-z][a-z0-9_]*$", raw_tn))
        ent_head = re.split(r"[（(/\s,，]", (ts.entity_name or "").strip(), 1)[0].strip().lower()
        cols: Set[str] = set()
        for col in ts.key_columns or []:
            c = re.split(r"[（(\s]", (col or "").strip(), 1)[0].strip().lower()
            if c and c not in FeatureInvestigator._AUDIT_COLUMNS:
                cols.add(c)
        return raw_tn, is_ascii, ent_head, cols

    @staticmethod
    def _anchor_persistence_weight(anchor: str) -> int:
        a = (anchor or "").strip().replace("\\", "/").lower()
        if not a:
            return 0
        path_only = a.split(":", 1)[0]
        if (
            path_only.endswith((".sql", ".prisma", ".xml"))
            or "/migrations/" in f"/{path_only}"
            or "/alembic/" in f"/{path_only}"
            or path_only.rsplit("/", 1)[-1].startswith("schema.")
        ):
            return 3
        if any(
            tok in f"/{path_only}"
            for tok in ("entity", "model", "schema", "domain", "repository", "repo", "mapper", "dao", "table", "orm")
        ):
            return 2
        return 1

    @classmethod
    def _table_canonical_rank(cls, ts: TableSchemaEntity) -> Tuple[int, int, int, int, str]:
        raw_tn, is_ascii, _, _ = cls._table_stem_info(ts)
        is_snake = 1 if (is_ascii and "_" in raw_tn) else 0
        anchor_w = cls._anchor_persistence_weight(ts.source_anchor or "")
        return (1 if is_ascii else 0, is_snake, anchor_w, len(raw_tn), raw_tn)

    @classmethod
    def _tables_equivalent(
        cls,
        a: TableSchemaEntity,
        b: TableSchemaEntity,
        *,
        extra_prefixes: Sequence[str] = (),
    ) -> bool:
        tn_a, ascii_a, ent_a, cols_a = cls._table_stem_info(a)
        tn_b, ascii_b, ent_b, cols_b = cls._table_stem_info(b)
        if not tn_a or not tn_b:
            return False
        if tn_a == tn_b:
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
                if matched_prefix in cls._TABLE_PREFIX_WHITELIST or (extra_prefixes and matched_prefix in extra_prefixes):
                    return True
                if ent_a and ent_b and len(ent_a) >= 3 and ent_a == ent_b:
                    return True
                if cols_a and cols_b and len(cols_a & cols_b) * 2 >= max(len(cols_a), len(cols_b)):
                    return True
            return False
        return bool(ent_a and len(ent_a) >= 4 and ent_a == ent_b)

    @classmethod
    def _merge_table_pair(cls, cur_t: TableSchemaEntity, ts: TableSchemaEntity) -> TableSchemaEntity:
        """Strictly commutative merge of two equivalent TableSchemaEntity records."""
        winner, loser = (ts, cur_t) if cls._table_canonical_rank(ts) > cls._table_canonical_rank(cur_t) else (cur_t, ts)
        ent = (winner.entity_name or "").strip() or (loser.entity_name or "").strip()
        pk = (winner.primary_key or "").strip() or (loser.primary_key or "").strip()
        anchor = max(
            (cur_t.source_anchor or "", ts.source_anchor or ""),
            key=lambda s: (cls._anchor_persistence_weight(s), len(s.strip()), s.strip()),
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
    def merge_unit_assets(
        cls,
        ctx: EntryContext,
        unit_results: List[Tuple[BehaviorUnitPlan, FeatureAsset, CriticReport]],
        plan: PageBehaviorPlan,
        fact_index: str = "",
        *,
        policy: Optional[ProgressivePolicy] = None,
    ) -> Tuple[FeatureAsset, CriticReport]:
        """S4: Deterministic 0-LLM merge of Behavior Unit assets with collision-free BR & TC renumbering."""
        from .critic import CriticFinding

        _ = fact_index  # Kept for backward signature compatibility; progressive index is persisted via callback.
        extra_prefixes = policy.extra_table_prefixes if policy is not None else ()

        merged_rules: List[BusinessRuleEntity] = []
        rule_dedup: Dict[Tuple[str, str], str] = {}
        unit_id_maps: List[Dict[str, str]] = []
        all_verdicts: List[Dict[str, Any]] = []

        for unit_plan, u_asset, _ in unit_results:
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
        merged_tables: List[TableSchemaEntity] = []
        perms: List[str] = []
        data_scopes: List[str] = []

        for (_, u_asset, _), u_map in zip(unit_results, unit_id_maps):
            for uc in u_asset.sub_use_cases:
                uc_data = cls._rewrite_br_refs_recursive(uc.model_dump(), u_map)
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
                tc_data = cls._rewrite_br_refs_recursive(tc.model_dump(), u_map)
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

            for ts in u_asset.table_schemas:
                raw_tn, _, _, _ = cls._table_stem_info(ts)
                if not raw_tn:
                    continue
                target_idx = next(
                    (
                        idx_t
                        for idx_t, existing in enumerate(merged_tables)
                        if cls._tables_equivalent(existing, ts, extra_prefixes=extra_prefixes)
                    ),
                    None,
                )
                if target_idx is None:
                    merged_tables.append(ts.model_copy(deep=True))
                else:
                    merged_tables[target_idx] = cls._merge_table_pair(merged_tables[target_idx], ts)

            if u_asset.access_control:
                for p in u_asset.access_control.roles_or_permissions:
                    if p and p not in perms:
                        perms.append(p)
                if u_asset.access_control.data_scope and u_asset.access_control.data_scope not in data_scopes:
                    data_scopes.append(u_asset.access_control.data_scope)

        first_asset = unit_results[0][1]
        summary = plan.page_summary or first_asset.summary
        merged_asset = FeatureAsset(
            feature_name=ctx.entry.entry_title or first_asset.feature_name,
            menu_path=ctx.entry.route_path or first_asset.menu_path,
            menu_breadcrumb=ctx.menu_breadcrumb or first_asset.menu_breadcrumb,
            api_endpoint=ctx.net_summary or first_asset.api_endpoint,
            summary=summary,
            sub_use_cases=merged_ucs,
            access_control=AccessControlSpec(roles_or_permissions=perms, data_scope="；".join(data_scopes)) if (perms or data_scopes) else None,
            table_schemas=merged_tables,
            api_contracts=merged_apis,
            business_rules=merged_rules,
            test_cases=merged_tcs,
        )

        # Merge CriticReports weighted by unit rule count
        merged_critic = CriticReport(passed=True, grounding_score=1.0)
        total_w = 0
        weighted_g = 0.0
        sem_ratios: List[Tuple[float, int]] = []
        observed_all: Set[str] = set()
        queried_all: Set[str] = set()
        tools_all: List[str] = []
        applied_all: List[str] = []
        steps_total = explore_total = critic_retries_total = patch_retries_total = 0
        first_pass_all = True

        for u_plan, u_asset, u_rep in unit_results:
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

        merged_critic.grounding_score = round(weighted_g / total_w, 4) if total_w else 1.0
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
            "anomalies_detected": [a.model_dump() for a in ctx.anomalies],
            "critic_passed": merged_critic.passed,
            "critic_gate_version": merged_critic.gate_version,
            "critic_first_pass": first_pass_all,
            "grounding_score": merged_critic.grounding_score,
            "semantic_critic_mode": unit_results[0][1].agent_metadata.get("semantic_critic_mode", "strict"),
            "semantic_verified_ratio": sem_ratio,
            "semantic_verdicts": all_verdicts,
            "critic_issues": list(merged_critic.issues),
            "critic_warnings": list(merged_critic.warnings),
            "applied_rules": applied_all,
            "test_case_rule_coverage": tc_cov,
        }
        return merged_asset, merged_critic

    def _investigate_progressive(
        self,
        ctx: EntryContext,
        toolkit: LocalCodeGraphToolkit,
        context_builder: Any,
        *,
        mode: str = "full",
        on_progressive_plan: Optional[ProgressivePlanCallback] = None,
    ) -> Optional[Tuple[FeatureAsset, CriticReport]]:
        plan, fact_index = self._decompose_behavior_units(ctx, context_builder)
        if plan is None or len(plan.units) < 2:
            return None

        logger.info(
            "[Progressive] [%s] S1 拆解为 %d 个业务动作单元: %s",
            ctx.entry.entry_title,
            len(plan.units),
            " | ".join(f"{u.unit_id}:{u.unit_name}({len(u.route_paths)}路由)" for u in plan.units),
        )
        if on_progressive_plan is not None:
            try:
                on_progressive_plan(fact_index, plan)
            except Exception as exc:
                logger.warning(
                    "[Progressive] [%s] on_progressive_plan 回调异常，已忽略: %s",
                    ctx.entry.entry_title,
                    exc,
                )

        def _run_unit(u_idx: int) -> Tuple[BehaviorUnitPlan, FeatureAsset, CriticReport]:
            u = plan.units[u_idx]
            siblings = "; ".join(f"{s.unit_id}:{s.unit_name}" for j, s in enumerate(plan.units) if j != u_idx)
            u_ctx = context_builder.build_unit_context(
                ctx,
                unit_id=u.unit_id,
                unit_name=u.unit_name,
                route_paths=u.route_paths,
                frontend_files=u.frontend_files,
                frontend_focus=u.frontend_focus,
                shared_context=plan.shared_context,
                sibling_units_summary=siblings,
            )
            u_ledger = SourceLedger.from_entry_context(
                u_ctx,
                project_root=context_builder.project_root,
                client_root=context_builder.client_root,
                repo_index=context_builder.repo_index,
                graph_store=context_builder.graph_store,
            )
            u_toolkit = LocalCodeGraphToolkit(
                project_root=context_builder.project_root,
                client_root=context_builder.client_root,
                repo_index=context_builder.repo_index,
                graph_store=context_builder.graph_store,
                ledger=u_ledger,
                focus_dir=toolkit.focus_dir,
            )
            write_cnt = sum(1 for s in u_ctx.backend_slices if context_builder._is_write_slice(s))
            unit_max = max(4, min(12, write_cnt + 4))
            unit_min = max(3, min(unit_max - 2, (write_cnt + 1) // 2 + 2))
            u_asset, u_rep = self.investigate(
                u_ctx,
                u_toolkit,
                mode=mode,
                context_builder=None,
                _allow_decompose=False,
                _case_budget=(unit_min, unit_max),
                _unit_scope=u.unit_name,
            )
            return u, u_asset, u_rep

        with ThreadPoolExecutor(max_workers=min(self.max_unit_workers, len(plan.units))) as pool:
            futs = [
                pool.submit(contextvars.copy_context().run, _run_unit, idx)
                for idx in range(len(plan.units))
            ]
            unit_results = [fut.result() for fut in futs]

        for _, u_asset, _ in unit_results:
            for obs in (u_asset.agent_metadata or {}).get("observed_files") or []:
                toolkit.ledger.register(obs, origin="tool")

        return self.merge_unit_assets(
            ctx,
            unit_results,
            plan,
            fact_index=fact_index,
            policy=self.progressive_policy,
        )

    def investigate(
        self,
        ctx: EntryContext,
        toolkit: LocalCodeGraphToolkit,
        *,
        mode: str = "full",
        context_builder: Optional[Any] = None,
        on_progressive_plan: Optional[ProgressivePlanCallback] = None,
        _allow_decompose: bool = True,
        _case_budget: Optional[Tuple[int, int]] = None,
        _unit_scope: str = "",
    ) -> Tuple[FeatureAsset, CriticReport]:
        if _allow_decompose and self._should_decompose(ctx, context_builder):
            prog = self._investigate_progressive(
                ctx,
                toolkit,
                context_builder,
                mode=mode,
                on_progressive_plan=on_progressive_plan,
            )
            if prog is not None:
                return prog
        ledger: SourceLedger = toolkit.ledger
        loaded_rules = load_rules(ledger.project_root, include_user_rules=self.include_user_rules)
        writer_rules = match_rules(
            loaded_rules, role="writer", files=list(ledger.get_observed_files()),
            source_corpus=ctx.source_corpus, route_path=ctx.entry.route_path, component_path=ctx.entry.component_path,
        )
        init_prompt = ctx.user_prompt
        if w_blk := format_rules_prompt(writer_rules, role="writer"):
            init_prompt += "\n\n" + w_blk

        has_high = any(a.severity == "HIGH" for a in ctx.anomalies)
        has_med = any(a.severity == "MEDIUM" for a in ctx.anomalies)
        has_trunc = any(a.code == "ANOMALY_TRUNCATED_SOURCE" for a in ctx.anomalies)
        trunc_hits = (
            ctx.truncated_snippet_count
            if ctx.truncated_snippet_count > 0
            else (ctx.source_corpus.count("已截断") + ctx.source_corpus.count("已省略"))
        )
        unread_idx_hits = (
            ctx.unread_index_count
            if ctx.unread_index_count > 0
            else ctx.source_corpus.count("仅索引·未内联源码")
        )
        heavy_low = (has_trunc and (trunc_hits >= 1 or len(ctx.backend_slices) >= 3)) or unread_idx_hits >= 2

        raw_explore = 0 if self.max_steps == 1 else (self.max_steps - 1)
        if has_high:
            explore_budget = raw_explore
        elif unread_idx_hits >= 2 and raw_explore > 0:
            explore_budget = clamp_budget(1 + (unread_idx_hits + 2) // 3, hard_cap=raw_explore, policy_cap=4, floor=2)
        elif has_med or heavy_low:
            explore_budget = min(raw_explore, 2)
        else:
            explore_budget = min(raw_explore, 1)
        start_with_tools = bool(explore_budget > 0 and (has_high or has_med or heavy_low))
        critic_budget = 0 if self.max_steps == 1 else self.max_critic_retries

        if ctx.anomalies:
            an_lines = "\n".join(f"- [{a.code}] ({a.severity}) {a.message}" for a in ctx.anomalies)
            hint = "请先调只读工具补查缺失/截断源码再输出 JSON。" if start_with_tools else "已提供核心切片，请直接输出完整结构化 JSON。"
            init_prompt += f"\n\n### [静态异常探测提示]\n{an_lines}\n{hint}"
        if not start_with_tools:
            init_prompt += "\n\n【直接输出模式】本轮工具调用已关闭，请直接依据上述真实源码输出以 `{` 开头的完整合法 JSON，严禁输出解释正文或工具调用请求。"

        state: Dict[str, Any] = {
            "asset": None, "sem": None, "changed_rules": None,
            "body_changed": True, "from_patch": False, "patch_retries": 0,
        }

        def _hydrate_entry_defaults(asset: FeatureAsset) -> FeatureAsset:
            if not (asset.feature_name or "").strip():
                asset.feature_name = ctx.entry.entry_title or ctx.entry.route_path or "未命名功能"
            if not (asset.menu_path or "").strip():
                asset.menu_path = str(ctx.entry.meta.get("menu_breadcrumb") or ctx.entry.entry_title or ctx.entry.route_path or "")
            if not (asset.api_endpoint or "").strip():
                if asset.api_contracts:
                    asset.api_endpoint = asset.api_contracts[0].endpoint
                elif ctx.network_calls:
                    nc0 = ctx.network_calls[0]
                    asset.api_endpoint = f"{nc0.method} {nc0.path}".strip()
                else:
                    asset.api_endpoint = ctx.entry.route_path or ""
            return asset

        def patch_merger(prev_draft: SrsDraftOutput, patch_obj: FeaturePatchOutput) -> SrsDraftOutput:
            base_asset: FeatureAsset = state["asset"] or _hydrate_entry_defaults(prev_draft.to_feature_asset())
            merged, changed_rules, body_changed = apply_feature_patch(base_asset, patch_obj)
            has_unconsumed = state["changed_rules"] is not None
            prev_changed = set(state["changed_rules"] or ())
            state["asset"] = merged
            state["changed_rules"] = prev_changed | changed_rules
            state["body_changed"] = bool((state["body_changed"] if has_unconsumed else False) or body_changed)
            state["from_patch"] = True
            state["patch_retries"] += 1
            return SrsDraftOutput.model_validate(merged.model_dump())

        def gate(draft_obj: SrsDraftOutput, turn_no: int) -> GateResult:
            from_patch = bool(state["from_patch"])
            state["from_patch"] = False
            if from_patch and state["asset"] is not None:
                asset = state["asset"]
            else:
                asset = _hydrate_entry_defaults(draft_obj.to_feature_asset())
                state["sem"] = None
                state["changed_rules"] = None
                state["body_changed"] = True
            rep = verify_asset(asset, ctx, ledger, require_test_cases=False)
            sem: Optional[SemanticVerificationResult] = None
            if rep.passed and self.semantic_critic != "off":
                sem = SemanticEvidenceVerifier.verify(
                    asset, ledger, self.verifier_provider,
                    mode=self.semantic_critic, supplemental_context=ctx.supplemental_context,
                    rules=loaded_rules, route_path=ctx.entry.route_path, component_path=ctx.entry.component_path,
                    include_user_rules=self.include_user_rules,
                    previous_result=state["sem"],
                    changed_rule_ids=state["changed_rules"],
                    recheck_body=bool(state["body_changed"]),
                )
                rep.merge(sem.findings)
                state["sem"] = sem
                state["changed_rules"] = None
                state["body_changed"] = True
            self._apply_verification_tiers(asset, sem or state["sem"])
            state["asset"] = asset

            rec = {
                "turn": turn_no, "stage": "STAGE1_SRS", "passed": rep.passed, "grounding_score": rep.grounding_score,
                "semantic_verified_ratio": (sem or state["sem"]).verified_ratio if (sem or state["sem"]) else None,
                "issues": list(rep.issues), "warnings": list(rep.warnings),
                "findings": [f.model_dump() for f in rep.findings],
            }
            if rep.passed:
                return GateResult(passed=True, record=rec, payload=rep)

            has_code_gap = any(f.severity == "ISSUE" and f.code in _CODE_DISCOVERY_CODES for f in rep.findings)
            has_sem_issue = any(f.severity == "ISSUE" and f.code in ("SEMANTIC_CONTRADICTION", "SEMANTIC_BODY_CONTRADICTION") for f in rep.findings)
            retry_kind: Literal["evidence", "semantic", "default"] = "semantic" if has_sem_issue else "evidence"
            need_tools = bool(has_code_gap or (has_sem_issue and not (sem and sem.contradicted_excerpts)))

            fb = "### [Critic 门禁驳回 - 请修正以下问题]\n" + "\n".join(f"- {iss}" for iss in rep.issues)
            if sem and sem.contradicted_excerpts:
                fb += "\n\n#### [盲审器核对到的磁盘源码原文（可直接据此修正，无需重复读取）]\n" + "\n".join(list(sem.contradicted_excerpts.values())[:3])
            if sem and sem.unverifiable_clauses:
                fb += "\n\n#### [未证实子句缺口]\n" + "\n".join(f"- {k}: {'; '.join(v)}" for k, v in list(sem.unverifiable_clauses.items())[:5])
            if asset.business_rules:
                if need_tools:
                    fb += "\n\n【补查后增量修正】请先调用工具补齐缺失文件/行号源码，然后仅返回需要修改或删除的局部补丁 JSON（upsert_business_rules / remove_rule_ids / upsert_sub_use_cases）。"
                else:
                    fb += "\n\n【增量修正模式】请只返回需要修改或删除的局部补丁 JSON（upsert_business_rules / remove_rule_ids / upsert_sub_use_cases），严禁重复输出未改动的条目。"
            return GateResult(passed=False, feedback=fb, allow_tools=need_tools, retry_kind=retry_kind, record=rec, payload=rep)

        loop = AgentLoop(
            self.provider, toolkit.build_registry(), SrsDraftOutput, gate,
            max_tool_turns=explore_budget, max_gate_retries=critic_budget,
            require_initial_tool=has_high and explore_budget > 0,
            start_with_tools=start_with_tools,
            patch_schema=FeaturePatchOutput,
            patch_merger=patch_merger,
            can_use_patch=lambda out: bool(state["asset"] and state["asset"].business_rules),
        )
        loop_res = loop.run(SRS_SYSTEM_PROMPT, init_prompt)
        asset: FeatureAsset = state["asset"] or loop_res.output.to_feature_asset()  # type: ignore[union-attr]
        critic: CriticReport = loop_res.gate_result.payload if loop_res.gate_result else CriticReport(passed=False, issues=["缺少门禁报告"])

        # Clean sequential Stage 2 (KV-cache prefix reuse when <=140k chars; full SRS fallback preserving buttons otherwise)
        if mode == "full" and critic.passed and not asset.test_cases:
            s2_prompt = (
                _build_stage2_prompt(_case_budget[0], _case_budget[1], _unit_scope)
                if _case_budget is not None
                else STAGE2_FOLLOWUP_PROMPT
            )
            prefix_chars = sum(len(str(m.get("content") or "")) for m in loop_res.messages)
            if prefix_chars <= 140_000:
                s2_msgs = list(loop_res.messages) + [{"role": "user", "content": s2_prompt}]
            else:
                full_srs = self._serialize_srs_for_stage2(asset)
                s2_msgs = [
                    {"role": "system", "content": "你是资深 QA 测试架构师，请基于已核实的 SRS 需求规格与业务规则输出结构化测试用例 JSON。"},
                    {"role": "user", "content": f"### [已核实 SRS 规格]\n{full_srs}\n\n{s2_prompt}"},
                ]
            s2_last_err = ""
            s2_effort: Optional[str] = None
            for attempt in range(2):
                s2_turn = None
                try:
                    with llm_call_stage("STAGE2"):
                        s2_turn = self.provider.chat_turn(
                            s2_msgs, temperature=0.2, reasoning_effort=s2_effort, response_schema=Stage2TestCasesOutput,
                        )
                    if s2_turn.truncated:
                        s2_effort = "none"
                        raise ValueError("Stage2 输出截断")
                    if not isinstance(s2_turn.parsed_dict, dict):
                        raise ValueError("Stage2 输出非合法 JSON")
                    s2_out = Stage2TestCasesOutput.model_validate(s2_turn.parsed_dict)
                    asset.test_cases = list(s2_out.test_cases)
                    s2_rep = verify_asset(asset, ctx, ledger, require_test_cases=True)
                    s2_issues = [f for f in s2_rep.findings if f.stage == "STAGE2_CASES" and f.severity == "ISSUE"]
                    if not s2_issues:
                        s2_last_err = ""
                        break
                    s2_last_err = "; ".join(f.message for f in s2_issues)
                    if attempt == 0:
                        s2_msgs.append(s2_turn.raw_assistant_msg or {"role": "assistant", "content": s2_turn.content})
                        s2_msgs.append({"role": "user", "content": "用例门禁未通过，请修正以下问题并重新输出 JSON：\n" + "\n".join(f"- {f.message}" for f in s2_issues)})
                    else:
                        critic.merge(s2_issues)
                except GatewayRequestError:
                    raise
                except Exception as exc:
                    err = format_validation_error(exc, raw_data=getattr(s2_turn, "parsed_dict", None), root_model=Stage2TestCasesOutput, max_groups=4, max_chars=500)
                    s2_last_err = err
                    if attempt == 0:
                        if s2_turn is not None and not s2_turn.truncated:
                            s2_msgs.append(AgentLoop._compact_assistant_msg(s2_turn.content))
                        s2_msgs.append({"role": "user", "content": f"Stage2 JSON Schema 校验失败，请严格按上述字段名修正后重新输出合法 JSON：\n{err}"})
            if not asset.test_cases:
                from .critic import CriticFinding
                critic.merge([CriticFinding(code="STAGE2_EMPTY_CASES", stage="STAGE2_CASES", message=f"Stage2 未能产出合法测试用例: {s2_last_err or '空列表'}")])

        sem = state["sem"]
        applied_all = list(dict.fromkeys([r.id for r in writer_rules] + (sem.applied_judge_rules if sem else [])))
        asset.agent_metadata = {
            "mode": mode,
            "stage1_mode": "single",
            "steps_taken": loop_res.steps_taken,
            "explore_steps": loop_res.tool_turns,
            "critic_retries": loop_res.gate_retries,
            "patch_retries": state["patch_retries"],
            "tool_calls": loop_res.tool_history,
            "tool_calls_count": len(loop_res.tool_history),
            "tool_queried_files": sorted(ledger.get_tool_queried_files()),
            "observed_files": sorted(ledger.get_observed_files()),
            "anomalies_detected": [a.model_dump() for a in ctx.anomalies],
            "critic_passed": critic.passed,
            "critic_gate_version": critic.gate_version,
            "critic_first_pass": bool(loop_res.gate_history and loop_res.gate_history[0].get("passed")),
            "critic_history": loop_res.gate_history,
            "grounding_score": critic.grounding_score,
            "semantic_critic_mode": self.semantic_critic,
            "semantic_verified_ratio": sem.verified_ratio if sem else None,
            "semantic_verdicts": [v.model_dump() for v in sem.verdicts] if sem else [],
            "critic_issues": list(critic.issues),
            "critic_warnings": list(critic.warnings),
            "rule_lint": dict(critic.rule_lint_summary),
            "applied_rules": applied_all,
        }
        return asset, critic
