"""Centralized prompt templates and Stage-1/Stage-2 PromptRenderer (single source of truth for v5 Fact IR + parallel targets)."""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Sequence

from ..entities import (
    FactDraftOutput,
    FeatureFactIR,
    SrsRenderOutput,
    SrsRenderWithFlowchartOutput,
    Stage2TestCasesOutput,
)
from ..llm.schema import render_pydantic_prompt_template

if TYPE_CHECKING:
    from ..context_loader import LoadedTaskContext

_FACT_EXTRACT_EXAMPLES = {
    "summary": "1-2句话客观业务概述（纯业务语义，严禁内部调度词）",
    "fact_scopes[].actors": "参与者角色（有角色实证用实证角色；无实证写'具备当前菜单访问权限的已登录用户'，禁编岗位名）",
    "fact_scopes[].scene_type": "LIST | FORM | CUSTOM_PAGE | BACKGROUND",
    "fact_scopes[].summary_steps": ["用户触发业务操作并提交参数", "后端校验通过后持久化并更新视图"],
    "table_schemas[].key_columns": ["col1", "col2"],
    "api_contracts[].endpoint": "POST /api/sys/dept/save",
    "business_rules[].rule_id": "BR_001",
    "business_rules[].code_anchor": "真实相对路径:起始行-结束行；同文件多段用逗号；跨文件用分号；无本地源码外部接口写【契约推演】",
    "business_rules[].description": "只描述一个可被锚点源码直接证实的原子行为，所含数值/默认值/提示文案须出现在锚点行中",
}

_FACT_EXTRACT_TPL = render_pydantic_prompt_template(
    FactDraftOutput,
    exclude_fields=("anchor", "dict_code", "verification_tier"),
    field_examples=_FACT_EXTRACT_EXAMPLES,
    indent=None,
)

_RENDER_SRS_EXAMPLES = {
    "summary": "覆盖当前功能全部核心能力的 1-2 句话纯业务概述",
    "sub_use_cases[].actors": "具备当前菜单访问权限的已登录用户",
    "sub_use_cases[].scene_type": "LIST | FORM | CUSTOM_PAGE | BACKGROUND",
}

_RENDER_SRS_TPL = render_pydantic_prompt_template(
    SrsRenderOutput,
    exclude_fields=("dict_code",),
    field_examples=_RENDER_SRS_EXAMPLES,
    indent=None,
)
_RENDER_SRS_TPL_WITH_FLOWCHART = render_pydantic_prompt_template(
    SrsRenderWithFlowchartOutput,
    exclude_fields=("dict_code",),
    field_examples={
        **_RENDER_SRS_EXAMPLES,
        "sub_use_cases[].need_flowchart": False,
        "sub_use_cases[].flow_mermaid": "flowchart TD\\nA[发起操作] --> B[校验并保存]",
    },
    indent=None,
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

_FACT_EXTRACT_BODY = """你是一个具备自主源码调查能力的客观事实提取器与全栈代码取证专家。
你的唯一职责是从真实前后端源码中提取**高保真、可逐行实证的结构化功能事实（Fact IR）**，供下游并行编译产品可读版 SRS 与端到端测试用例。

【自主取证与输出规范】
1. 证据齐备时首轮直接输出完整 JSON；仅当上下文存在盲区、源码被截断或关键节点未内联时按需调用只读工具（`codegraph_explore` 首选、`outline_file` 定位、`read_code_lines` 精读、`search_code` 检索），且**单轮尽量并行批量发起多个工具调用**以减少往返轮次。
2. 精炼事实单元（`fact_scopes`）：按业务场景划分并准确标注 `scene_type`（列表/查询/筛选用 `LIST`、表单/弹窗/抽屉用 `FORM`、看板/自定义页用 `CUSTOM_PAGE`、后台任务用 `BACKGROUND`）；`summary_steps` 用 3~6 条精炼要点概括客观交互与系统响应，无须编写冗长文档套话。
3. 严格实证与防盲猜保底：`code_anchor` 中文件路径与行号必须真实存在于本轮已展示或工具读取过的文件中，**严禁猜测未展示的行号**；若某子断言依赖未展示的常量定义、模板绑定或后端实现且当前无工具可查，必须删去该子断言或收窄至已见源码可证实的范围；无本地源码外部接口写 `【契约推演】`。
4. 原子规则、多段锚点与防以偏概全：
   - 一条 `business_rules` 只描述一个可被锚点源码直接证实的原子行为（避免把 3 条以上不相关逻辑硬塞进单条单锚点规则），所含数值/默认值/边界/状态值/提示文案必须与源码逐字一致，**建议提炼 6~15 条**；
   - 规则涉及同文件常量定义或模板绑定+脚本逻辑时，用逗号合并多段行号（`path/ViewFile:44-53,100-113`），跨文件用分号（`FrontendFile:10-20; BackendFile:30-45`）；
   - **禁止以偏概全**：未逐项核实全部字段/分支/接口前，严禁写“所有/全部/统一/均……”，须准确限定作用域或列明例外分支。
5. 确定性主键、按钮真源与零内部词污染：
   - 已锁定的 `api_contracts` 与 `table_schemas` 主键原样复用；
   - 若提供了【本任务必须覆盖的活跃操作按钮】，所有可见操作按钮须按源码原样文案归入对应 `fact_scopes[].buttons`（含列表查询/重置、弹窗触发、跳转与关闭按钮），**严禁**将已注释按钮或仅在脚本定义但未挂载的孤儿方法列入 `buttons`；
   - **严禁**在 `summary`、`api_contracts[].purpose`、`fact_scopes[].fact_notes` 或 `business_rules` 中写入“兄弟任务”“当前切片”“本轮展示”“源码切片”“所示前后端代码”等内部任务调度表述。

最终输出 JSON 结构（严格遵守字段名）：
"""

FACT_EXTRACT_SYSTEM_PROMPT = f"{_FACT_EXTRACT_BODY}{_FACT_EXTRACT_TPL}"

FACT_TRUNCATION_RETRY_PROMPT = "上轮输出被截断，请大幅精简各字段描述（保留 6~15 条核心原子规则与精炼 fact_scopes），重新输出以 `{` 开头的完整合法 JSON。"


_RENDER_SRS_BODY = """你是资深产品架构师与技术写作专家。请把已通过源码核实的『结构化功能事实（Fact IR）』编译为面向产品经理与业务评审的【产品可读版 SRS 正文】。

严格遵守以下 6 条红线：
1. 彻底去代码味：用清晰、自然的中文业务语言描述功能、校验、状态与异常；严禁暴露前后端源码变量名、状态 setter、函数/回调名、底层库/ORM 方法名、样式类名、断点名或无障碍 HTML 属性名。
2. 彻底清除内部工程词：严禁出现“兄弟任务”“本轮展示”“当前切片”“本切片”“切片未体现”“源码切片”“所示前后端代码”等引擎调度表述；若 Fact IR 未配置独立角色鉴权，统一表述为“沿用当前菜单访问权限，无额外按钮级权限控制”。
3. 业务按钮 100% 原样守恒：`mandatory_buttons` 中列出的全部按钮名称必须原样出现在对应子用例的 `buttons` 表中，不得遗漏、不得改名。
4. `scene_type` 准确不退化：每个子用例必须显式标注准确的 `scene_type`（`LIST | FORM | CUSTOM_PAGE | BACKGROUND`）；列表展示、查询筛选、数据统计类场景必须标为 `LIST`，严禁全部回落为默认值 `FORM`。
5. 精确追溯 `BR_xxx` 且忠于事实数值：核心流程步骤、表单校验与用例级规则尽量关联对应的真实 `BR_xxx` 编号（只能引用 `verified_business_rules` 中存在的编号，严禁编造新编号）；所有真实数值阈值、长度边界、时间间隔、状态值与界面文案必须严格忠于 `Fact IR`，不得篡改或编造。
6. 消除跨字段重复并完整概括全页：流程步骤写清主干交互并引用 `BR_xxx`，表单字段、列表列、页面元素、按钮逻辑与用例级规则各自精炼聚焦，避免同一句话多处复制；`summary` 须用 1~2 句话完整概括当前功能全部业务场景（覆盖所有 `fact_scopes` 的核心能力）。

严格按以下 JSON 结构输出（只输出以 `{` 开头的合法 JSON）：
"""

RENDER_SRS_SYSTEM_PROMPT = f"{_RENDER_SRS_BODY}{_RENDER_SRS_TPL}"
RENDER_SRS_SYSTEM_PROMPT_WITH_FLOWCHART = f"{_RENDER_SRS_BODY}{_RENDER_SRS_TPL_WITH_FLOWCHART}"
RENDER_SRS_TRUNCATION_RETRY_PROMPT = "上轮输出被截断，请精简重复描述并保留全部 `mandatory_buttons` 与真实 `BR_xxx` 关联，重新输出以 `{` 开头的完整合法 JSON。"


def build_render_srs_system_prompt(*, include_flowchart: bool = False) -> str:
    """Return Stage-2 RenderSrsTask system prompt with or without Mermaid flowchart fields."""
    return RENDER_SRS_SYSTEM_PROMPT_WITH_FLOWCHART if include_flowchart else RENDER_SRS_SYSTEM_PROMPT


def render_srs_user_prompt(
    fact_ir: FeatureFactIR,
    *,
    mandatory_buttons: Sequence[str] = (),
) -> str:
    """Serialize verified `FeatureFactIR` into a source-free prompt payload for `RenderSrsTask`."""
    payload = {
        "feature_name": fact_ir.feature_name,
        "menu_path": fact_ir.menu_path,
        "summary": fact_ir.summary,
        "mandatory_buttons": list(mandatory_buttons),
        "access_control": fact_ir.access_control.model_dump() if fact_ir.access_control else None,
        "fact_scopes": [sc.model_dump() for sc in fact_ir.fact_scopes],
        "api_contracts": [
            {
                "endpoint": c.endpoint,
                "purpose": c.purpose,
                "request_params": c.request_params,
                "error_handling": c.error_handling,
            }
            for c in fact_ir.api_contracts
        ],
        "verified_business_rules": [
            {
                "rule_id": r.rule_id,
                "rule_type": r.rule_type,
                "tier": r.tier,
                "related_action": r.related_action,
                "description": r.description,
            }
            for r in fact_ir.business_rules
        ],
    }
    return "以下是已通过源码实证核实的唯一事实源（Fact IR），请编译输出产品可读版 SRS 正文 JSON：\n" + json.dumps(
        payload, ensure_ascii=False
    )


def render_task_stage1_user_prompt(
    loaded_ctx: "LoadedTaskContext",
    *,
    writer_rules_text: str = "",
    start_with_tools: bool = False,
) -> str:
    """Render v5 Task-First Stage-1 user prompt from a lazy `LoadedTaskContext`."""
    parts = [loaded_ctx.user_prompt]
    if writer_rules_text and writer_rules_text.strip():
        parts.append(writer_rules_text.strip())
    if start_with_tools:
        parts.append(
            "【按需补查提示】检测到本任务存在源码截断、未内联关键后端节点或未匹配接口；"
            "如需核实缺失细节，请在单轮内并行批量发起多个只读工具调用，证据齐备后立即输出以 `{` 开头的完整合法 JSON。"
        )
    else:
        parts.append(
            "【直接输出模式】本轮工具调用已关闭，请直接依据上述真实源码输出以 `{` 开头的完整合法 JSON，"
            "严禁输出解释正文或工具调用请求。"
        )
    return "\n\n".join(parts)


STAGE2_FOLLOWUP_PROMPT = f"""请基于上述已核实的功能事实（Fact IR）与 `business_rules`，生成 **6~10 条** 覆盖 `POSITIVE | NEGATIVE | BOUNDARY | SECURITY` 四类的端到端测试用例。
要求：
1. 每条用例必须通过 `related_rules` 关联真实 `BR_xxx`；
2. 严禁把内部 UI/loading 状态变量当作用户输入，保持描述精炼；
3. 严格按以下 JSON 字段名输出（禁止更改或遗漏任何字段名）：
{_STAGE2_TPL}"""


def render_stage2_prompt(min_cases: int, max_cases: int, unit_scope: str = "") -> str:
    scope_hint = f"（当前业务分片：{unit_scope}，仅覆盖本分片的规则与操作流）" if unit_scope else ""
    return f"""请基于上述已核实的功能事实（Fact IR）与 `business_rules`{scope_hint}，生成 **{min_cases}~{max_cases} 条** 覆盖 `POSITIVE | NEGATIVE | BOUNDARY | SECURITY` 四类的端到端测试用例。
要求：
1. 每条用例必须通过 `related_rules` 关联真实 `BR_xxx`；
2. 严禁把内部 UI/loading 状态变量当作用户输入，保持描述精炼；
3. 严格按以下 JSON 字段名输出（禁止更改或遗漏任何字段名）：
{_STAGE2_TPL}"""


def serialize_fact_ir_for_stage2(fact_ir: FeatureFactIR) -> str:
    """Serialize verified `FeatureFactIR` into compact JSON for standalone Stage-2 test case generation."""
    payload = {
        "feature_name": fact_ir.feature_name,
        "menu_path": fact_ir.menu_path,
        "api_endpoint": fact_ir.api_endpoint,
        "summary": fact_ir.summary,
        "fact_scopes": [
            {
                "scope_name": sc.scope_name,
                "scene_type": sc.scene_type,
                "actors": sc.actors,
                "summary_steps": sc.summary_steps[:6],
                "buttons": [{"name": b.name, "logic": b.logic} for b in sc.buttons[:10]],
                "form_fields": [
                    {"label": f.label, "widget_type": f.widget_type, "business_rule": f.business_rule}
                    for f in sc.form_fields[:12]
                ],
                "fact_notes": sc.fact_notes,
            }
            for sc in fact_ir.fact_scopes[:10]
        ],
        "api_contracts": [
            {"endpoint": c.endpoint, "purpose": c.purpose, "error_handling": c.error_handling}
            for c in fact_ir.api_contracts[:12]
        ],
        "business_rules": [
            {"rule_id": r.rule_id, "rule_type": r.rule_type, "tier": r.tier, "description": r.description}
            for r in fact_ir.business_rules
        ],
    }
    return json.dumps(payload, ensure_ascii=False)


class PromptRenderer:
    """Unified stateless prompt renderer facade (single source of truth under `case_builder/agent/prompts.py`)."""

    FACT_EXTRACT_SYSTEM_PROMPT = FACT_EXTRACT_SYSTEM_PROMPT
    FACT_TRUNCATION_RETRY_PROMPT = FACT_TRUNCATION_RETRY_PROMPT
    RENDER_SRS_SYSTEM_PROMPT = RENDER_SRS_SYSTEM_PROMPT
    RENDER_SRS_SYSTEM_PROMPT_WITH_FLOWCHART = RENDER_SRS_SYSTEM_PROMPT_WITH_FLOWCHART
    RENDER_SRS_TRUNCATION_RETRY_PROMPT = RENDER_SRS_TRUNCATION_RETRY_PROMPT
    STAGE2_FOLLOWUP_PROMPT = STAGE2_FOLLOWUP_PROMPT

    render_task_stage1_user_prompt = staticmethod(render_task_stage1_user_prompt)
    build_render_srs_system_prompt = staticmethod(build_render_srs_system_prompt)
    render_srs_user_prompt = staticmethod(render_srs_user_prompt)
    render_stage2_prompt = staticmethod(render_stage2_prompt)
    serialize_fact_ir_for_stage2 = staticmethod(serialize_fact_ir_for_stage2)


__all__ = [
    "FACT_EXTRACT_SYSTEM_PROMPT",
    "FACT_TRUNCATION_RETRY_PROMPT",
    "PromptRenderer",
    "RENDER_SRS_SYSTEM_PROMPT",
    "RENDER_SRS_SYSTEM_PROMPT_WITH_FLOWCHART",
    "RENDER_SRS_TRUNCATION_RETRY_PROMPT",
    "STAGE2_FOLLOWUP_PROMPT",
    "build_render_srs_system_prompt",
    "render_srs_user_prompt",
    "render_stage2_prompt",
    "render_task_stage1_user_prompt",
    "serialize_fact_ir_for_stage2",
]
