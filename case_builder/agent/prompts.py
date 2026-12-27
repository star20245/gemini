"""Centralized prompt templates and Stage-1/Stage-2 PromptRenderer (single source of truth for v5 Task-First prompts)."""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

from ..entities import (
    FeatureAsset,
    SrsDraftOutput,
    SrsDraftWithFlowchartOutput,
    Stage2TestCasesOutput,
)
from ..llm.schema import render_pydantic_prompt_template

if TYPE_CHECKING:
    from ..context_loader import LoadedTaskContext

_SHARED_EXAMPLES = {
    "summary": "1-2句话业务功能概述（去代码变量名）",
    "sub_use_cases[].actors": "参与者角色（有角色实证用实证角色；无实证写'具备当前菜单访问权限的已登录用户'，禁编岗位名）",
    "sub_use_cases[].scene_type": "LIST | FORM | CUSTOM_PAGE | BACKGROUND",
    "table_schemas[].key_columns": ["col1", "col2"],
    "api_contracts[].endpoint": "POST /api/sys/dept/save",
    "business_rules[].rule_id": "BR_001",
    "business_rules[].code_anchor": "真实相对路径:起始行-结束行；同文件多段用逗号；跨文件用分号；无本地源码外部接口写【契约推演】",
    "business_rules[].description": "只描述一个可被锚点源码直接证实的原子行为，所含数值/默认值/提示文案须出现在锚点行中",
}

_SRS_TPL = render_pydantic_prompt_template(
    SrsDraftOutput,
    exclude_fields=("anchor", "dict_code", "verification_tier"),
    field_examples=_SHARED_EXAMPLES,
    indent=None,
)
_SRS_TPL_WITH_FLOWCHART = render_pydantic_prompt_template(
    SrsDraftWithFlowchartOutput,
    exclude_fields=("anchor", "dict_code", "verification_tier"),
    field_examples={
        **_SHARED_EXAMPLES,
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

_SRS_SYSTEM_BODY = """你是一个具备自主源码调查能力的产品需求分析师与全栈架构专家。
你的产出物是给产品经理与测试工程师阅读的【功能需求规格说明书（SRS）】与可追溯溯源资产。

【自主取证与输出规范】
1. 证据齐备时首轮直接输出完整 JSON；仅当上下文存在盲区、源码被截断或关键节点未内联时按需调用只读工具（`codegraph_explore` 首选、`outline_file` 定位、`read_code_lines` 精读、`search_code` 检索），且**单轮尽量并行批量发起多个工具调用**以减少往返轮次。
2. 子用例拆分：列表+弹窗拆为 `LIST` 与 `FORM`；纯列表用 `LIST`；纯表单用 `FORM`；仪表盘/自定义页用 `CUSTOM_PAGE`；后台任务用 `BACKGROUND`。
3. 严格实证与防盲猜保底：`code_anchor` 中文件路径与行号必须真实存在于本轮已展示或工具读取过的文件中，**严禁猜测未展示的行号**；若某子断言依赖未展示的常量定义、模板绑定或后端实现且当前无工具可查，必须删去该子断言或收窄至已见源码可证实的范围；无本地源码外部接口写 `【契约推演】`。
4. 原子规则、多段锚点与防以偏概全：
   - 一条 `business_rules` 只描述一个可被锚点源码直接证实的原子行为（数值/默认值/边界/状态值/提示文案必须与源码逐字一致），**建议提炼 6~15 条**，保持凝练且避免在不同字段间重复拷贝；
   - 规则涉及同文件常量定义或前端模板绑定+脚本逻辑时，用逗号合并多段行号（`path/ViewFile:44-53,100-113`），跨文件用分号（`FrontendFile:10-20; BackendFile:30-45`）；
   - **禁止以偏概全**：未逐项核实全部字段/分支/接口前，严禁写“所有/全部/统一/均……”，须准确限定作用域或列明例外分支。
5. 确定性主键与交互真源复用：已锁定的 `api_contracts` 与 `table_schemas` 主键原样复用；若提供了【本任务必须覆盖的活跃操作按钮】，所有可见操作按钮须按源码原样文案归入对应子用例的 `buttons` 表（含列表查询/重置、弹窗触发、跳转与关闭按钮），**严禁**将已注释按钮或仅在脚本定义但未在模板挂载的孤儿方法列入 `buttons` 表（仅可在规则或接口备注说明未挂载）。

最终输出 JSON 结构（严格遵守字段名）：
"""

SRS_SYSTEM_PROMPT = f"{_SRS_SYSTEM_BODY}{_SRS_TPL}"
SRS_SYSTEM_PROMPT_WITH_FLOWCHART = f"{_SRS_SYSTEM_BODY}{_SRS_TPL_WITH_FLOWCHART}"


def build_srs_system_prompt(*, include_flowchart: bool = False) -> str:
    """Return the Stage-1 SRS system prompt with or without Mermaid flowchart fields."""
    return SRS_SYSTEM_PROMPT_WITH_FLOWCHART if include_flowchart else SRS_SYSTEM_PROMPT


SRS_TRUNCATION_RETRY_PROMPT = "上轮输出被截断，请大幅精简各字段描述（保留 6~15 条核心原子规则），重新输出以 `{` 开头的完整合法 JSON。"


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


STAGE2_FOLLOWUP_PROMPT = f"""请基于上述已核实的 SRS 需求规格与 `business_rules`，生成 **6~10 条** 覆盖 `POSITIVE | NEGATIVE | BOUNDARY | SECURITY` 四类的端到端测试用例。
要求：
1. 每条用例必须通过 `related_rules` 关联真实 `BR_xxx`；
2. 严禁把内部 UI/loading 状态变量当作用户输入，保持描述精炼；
3. 严格按以下 JSON 字段名输出（禁止更改或遗漏任何字段名）：
{_STAGE2_TPL}"""


def render_stage2_prompt(min_cases: int, max_cases: int, unit_scope: str = "") -> str:
    scope_hint = f"（当前业务分片：{unit_scope}，仅覆盖本分片的规则与操作流）" if unit_scope else ""
    return f"""请基于上述已核实的 SRS 需求规格与 `business_rules`{scope_hint}，生成 **{min_cases}~{max_cases} 条** 覆盖 `POSITIVE | NEGATIVE | BOUNDARY | SECURITY` 四类的端到端测试用例。
要求：
1. 每条用例必须通过 `related_rules` 关联真实 `BR_xxx`；
2. 严禁把内部 UI/loading 状态变量当作用户输入，保持描述精炼；
3. 严格按以下 JSON 字段名输出（禁止更改或遗漏任何字段名）：
{_STAGE2_TPL}"""


def serialize_srs_for_stage2(asset: FeatureAsset) -> str:
    """Serialize verified SRS asset into compact JSON for standalone Stage-2 generation."""
    payload = {
        "feature_name": asset.feature_name,
        "menu_path": asset.menu_path,
        "api_endpoint": asset.api_endpoint,
        "summary": asset.summary,
        "sub_use_cases": [
            {
                "use_case_name": u.use_case_name,
                "scene_type": u.scene_type,
                "actors": u.actors,
                "pre_condition": u.pre_condition,
                "post_condition": u.post_condition,
                "buttons": [{"name": b.name, "logic": b.logic} for b in u.buttons[:10]],
                "form_fields": [
                    {"label": f.label, "widget_type": f.widget_type, "business_rule": f.business_rule}
                    for f in u.form_fields[:12]
                ],
                "case_business_rules": u.case_business_rules,
            }
            for u in asset.sub_use_cases[:8]
        ],
        "api_contracts": [
            {"endpoint": c.endpoint, "purpose": c.purpose, "error_handling": c.error_handling}
            for c in asset.api_contracts[:12]
        ],
        "business_rules": [
            {"rule_id": r.rule_id, "rule_type": r.rule_type, "tier": r.tier, "description": r.description}
            for r in asset.business_rules
        ],
    }
    return json.dumps(payload, ensure_ascii=False)


class PromptRenderer:
    """Unified stateless prompt renderer facade (single source of truth under `case_builder/agent/prompts.py`)."""

    SRS_SYSTEM_PROMPT = SRS_SYSTEM_PROMPT
    SRS_SYSTEM_PROMPT_WITH_FLOWCHART = SRS_SYSTEM_PROMPT_WITH_FLOWCHART
    SRS_TRUNCATION_RETRY_PROMPT = SRS_TRUNCATION_RETRY_PROMPT
    STAGE2_FOLLOWUP_PROMPT = STAGE2_FOLLOWUP_PROMPT

    render_task_stage1_user_prompt = staticmethod(render_task_stage1_user_prompt)
    render_stage2_prompt = staticmethod(render_stage2_prompt)
    build_srs_system_prompt = staticmethod(build_srs_system_prompt)
    serialize_srs_for_stage2 = staticmethod(serialize_srs_for_stage2)


__all__ = [
    "PromptRenderer",
    "SRS_SYSTEM_PROMPT",
    "SRS_SYSTEM_PROMPT_WITH_FLOWCHART",
    "SRS_TRUNCATION_RETRY_PROMPT",
    "STAGE2_FOLLOWUP_PROMPT",
    "build_srs_system_prompt",
    "render_stage2_prompt",
    "render_task_stage1_user_prompt",
    "serialize_srs_for_stage2",
]
