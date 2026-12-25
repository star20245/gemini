"""Unified prompt renderer and serialization helpers for Stage-1 SRS, S1 planning, and Stage-2 test cases."""
from __future__ import annotations

import json

from ..context.models import UnitScope
from ..entities import (
    FeatureAsset,
    PageBehaviorPlan,
    SrsDraftOutput,
    SrsDraftWithFlowchartOutput,
    Stage2TestCasesOutput,
)
from ..llm.schema import render_pydantic_prompt_template

USER_PROMPT_TEMPLATE = """请对以下业务功能进行端到端分析，输出标准功能需求规格说明书（SRS）与技术溯源资产：

### 1. 业务功能入口信息
- **功能名称**: {feature_title}
- **前端路由**: `{menu_path}`
- **关联视图组件**: `{component_path}`
- **触发的网络接口**: {network_calls_summary}

### 2. 关联证据文件地图 (按需调工具精读)
{evidence_manifest_text}

### 3. 前端界面规则与关键源码切片
{client_snippets_text}

### 4. 后端 CodeGraph 拓扑调用链路切片
{backend_slice_text}
"""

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

_SRS_TPL_NO_FLOWCHART = render_pydantic_prompt_template(
    SrsDraftOutput,
    exclude_fields=("dict_code",),
    field_examples=_SHARED_EXAMPLES,
    indent=None,
)
_SRS_TPL_WITH_FLOWCHART = render_pydantic_prompt_template(
    SrsDraftWithFlowchartOutput,
    exclude_fields=("dict_code",),
    field_examples=_SHARED_EXAMPLES,
    indent=None,
)
_SRS_TPL = _SRS_TPL_NO_FLOWCHART
_STAGE2_TPL = render_pydantic_prompt_template(
    Stage2TestCasesOutput,
    field_examples={
        "test_cases[].case_id": "TC_001",
        "test_cases[].type": "POSITIVE | NEGATIVE | BOUNDARY | SECURITY",
        "test_cases[].related_rules": ["BR_001"],
    },
    indent=None,
)

_SRS_SYSTEM_PROMPT_BODY = """你是一个具备自主源码调查能力的产品需求分析师与全栈架构专家。
你的产出物是给产品经理与测试工程师阅读的【功能需求规格说明书（SRS）】与可追溯溯源资产。

【自主取证与输出规范】
1. 当上下文存在盲区、源码被截断或存在间接调用时，按需调用只读工具（`codegraph_explore` 首选、`outline_file` 定位、`read_code_lines` 精读、`search_code` 检索）；证据充足时直接输出完整 JSON。
2. 子用例拆分：列表+弹窗拆为 `LIST` 与 `FORM`；纯列表用 `LIST`；纯表单用 `FORM`；仪表盘/自定义页用 `CUSTOM_PAGE`；后台任务用 `BACKGROUND`。
3. 严格实证与防盲猜保底：`code_anchor` 中文件路径与行号必须真实存在于本轮已展示或工具读取过的文件中，**严禁猜测未展示的行号**；若某子断言依赖未展示的常量定义、模板绑定或后端实现且当前无工具可查，必须删去该子断言或收窄至已见源码可证实的范围；无本地源码外部接口写 `【契约推演】`。
4. 原子规则、多段锚点与防以偏概全：
   - 一条 `business_rules` 只描述一个可被锚点源码直接证实的原子行为（数值/默认值/边界/状态值/提示文案必须与源码逐字一致），**建议提炼 6~15 条**，保持凝练且避免在不同字段间重复拷贝；
   - 规则涉及同文件常量定义或前端模板绑定+脚本逻辑时，用逗号合并多段行号（`path/ViewFile:44-53,100-113`），跨文件用分号（`FrontendFile:10-20; BackendFile:30-45`）；
   - **禁止以偏概全**：未逐项核实全部字段/分支/接口前，严禁写“所有/全部/统一/均……”，须准确限定作用域或列明例外分支。
5. 确定性主键与交互真源复用：已锁定的 `api_contracts` 与 `table_schemas` 主键原样复用；若提供了【前端真实交互按钮清单】，所有可见操作按钮须按源码原样文案归入对应子用例的 `buttons` 表（含列表查询/重置、弹窗触发、跳转与关闭按钮），**严禁**将已注释按钮或仅在脚本定义但未在模板挂载的孤儿方法列入 `buttons` 表（仅可在规则或接口备注说明未挂载）。

最终输出 JSON 结构（严格遵守字段名）：
"""


def build_srs_system_prompt(*, include_flowchart: bool = False) -> str:
    """Build Stage-1 SRS system prompt with or without Mermaid flowchart fields in the JSON template."""
    tpl = _SRS_TPL_WITH_FLOWCHART if include_flowchart else _SRS_TPL_NO_FLOWCHART
    return f"{_SRS_SYSTEM_PROMPT_BODY}{tpl}"


SRS_SYSTEM_PROMPT = build_srs_system_prompt(include_flowchart=False)

SRS_TRUNCATION_RETRY_PROMPT = "上轮输出被截断，请大幅精简各字段描述（保留 6~15 条核心原子规则），重新输出以 `{` 开头的完整合法 JSON。"

_S1_PLAN_TPL = render_pydantic_prompt_template(
    PageBehaviorPlan,
    exclude_fields=("route_paths",),
    field_examples={"units[].route_ids": ["R01", "R02"], "units[].action_ids": ["A01", "A02"]},
    indent=None,
)


def render_stage1_user_prompt(
    scope: UnitScope,
    *,
    writer_rules_text: str = "",
    start_with_tools: bool = True,
) -> str:
    """Render Stage-1 user prompt from a pure `UnitScope` (unified for full-page and progressive unit scopes)."""
    prefix = ""
    if scope.is_unit_scoped:
        banner = [
            f"【渐进式披露 · 业务动作单元 {scope.unit_id}：{scope.unit_name}】",
            f"- 你只负责本单元归属的功能与接口：{scope.net_summary or '无显式网络调用'}",
            "- **严禁**为其他单元归属的接口或功能编写子用例、业务规则或测试用例；仅针对本单元输出完整、精确、无幻觉的局部 SRS、规则与契约。",
            "- **子用例与规则凝练要求**：本单元仅产出 **1~3 个**高内聚子用例（同弹窗/同流程的查询、详情、提交或同组行操作请合理合并，禁止把单个简单按钮铺成独立长章节）；`business_rules` 按本单元各接口及深层业务逻辑的真实校验、状态流转、写库与异常分支如实提炼（不设条数压缩上限，严禁跳过任何写接口的深层业务实现），**严禁**编造仅描述“入口层接收参数并透传委派给下游模块，不含额外校验”的低价值规则，遇到委派层请直读下游核心实现。",
        ]
        if scope.frontend_focus:
            banner.append(
                f"- 前端聚焦区域：{scope.frontend_focus}（若本单元聚焦的前端代码段被截断，请优先调 `read_code_lines` 精读该区域，确保列表列/表单字段/弹窗文案 100% 源自源码）"
            )
        if scope.assigned_action_specs:
            lbls = [
                f"「{a.name.strip()}」({a.container.strip()})" if (a.container or "").strip() else f"「{a.name.strip()}」"
                for a in scope.assigned_action_specs
            ]
            banner.append(
                f"- **本单元必须覆盖的确定性操作按钮**（须全部列入本单元子用例 `buttons` 表，严格沿用原名）：{'、'.join(lbls)}"
            )
        if scope.shared_context:
            banner.append(f"- 页面级共享状态与上下文：\n{scope.shared_context}")
        if scope.sibling_units_summary:
            banner.append(f"- 其他单元已负责范围（勿重复覆盖）：{scope.sibling_units_summary}")
        prefix = "\n".join(banner) + "\n\n"

    feature_title = (
        f"{scope.entry.entry_title} — {scope.unit_name}"
        if (scope.is_unit_scoped and scope.unit_name)
        else scope.entry.entry_title
    )
    prompt = prefix + USER_PROMPT_TEMPLATE.format(
        feature_title=feature_title,
        menu_path=scope.entry.route_path,
        component_path=scope.entry.component_path,
        network_calls_summary=scope.net_summary or "无显式网络调用",
        evidence_manifest_text=scope.evidence_manifest_text,
        client_snippets_text=scope.client_snippets_text or "无额外脚本片段",
        backend_slice_text=scope.backend_slice_text,
    )
    if scope.locked_skeleton_text:
        hdr = "本单元已锁定的确定性主键骨架" if scope.is_unit_scoped else "已锁定的确定性主键骨架"
        prompt += f"\n\n【{hdr} (禁止改名，仅补齐语义字段)】\n{scope.locked_skeleton_text}"
    if scope.ui_action_skeleton_text:
        hdr = (
            "本单元涉及的前端真实交互按钮清单 (仅输出归属本单元职责的按钮，严禁塞入兄弟单元按钮或虚构未挂载按钮)"
            if scope.is_unit_scoped
            else "前端真实交互按钮清单 (源自完整未截断模板/标记，严禁遗漏或虚构)"
        )
        prompt += f"\n\n【{hdr}】\n{scope.ui_action_skeleton_text}"
    if not scope.is_unit_scoped and scope.ui_rules.child_entry_refs:
        nav = "\n".join(
            f"- `{r.get('entry_title', '')}` (`{r.get('route_path', '')}`) -> `{r.get('component_path', '')}`"
            for r in scope.ui_rules.child_entry_refs[:15]
        )
        prompt += f"\n\n【嵌套独立子页面导航 (已独立建档，勿重复展开其内部细节)】\n{nav}"
    if scope.menu_breadcrumb:
        prompt += f"\n\n【菜单归属层级】\n- 完整菜单路径: `{scope.menu_breadcrumb}`"
    if scope.roles_text:
        prompt += f"\n\n【参与者角色实证约束】\n{scope.roles_text}"
    if scope.dict_context_text:
        prompt += f"\n\n【业务字典上下文 (已解析枚举与来源标注)】\n{scope.dict_context_text}"
    if writer_rules_text:
        prompt += f"\n\n{writer_rules_text}"
    if scope.anomalies:
        an_lines = "\n".join(f"- [{a.code}] ({a.severity}) {a.message}" for a in scope.anomalies)
        hint = "请先调只读工具补查缺失/截断源码再输出 JSON。" if start_with_tools else "已提供核心切片，请直接输出完整结构化 JSON。"
        prompt += f"\n\n### [静态异常探测提示]\n{an_lines}\n{hint}"
    if not start_with_tools:
        prompt += (
            "\n\n【直接输出模式】本轮工具调用已关闭，请直接依据上述真实源码输出以 `{` 开头的完整合法 JSON，"
            "严禁输出解释正文或工具调用请求。"
        )
    return prompt


def render_stage2_prompt(min_cases: int, max_cases: int, unit_scope: str = "") -> str:
    scope_line = f"（仅覆盖本动作单元：{unit_scope}）" if unit_scope else ""
    return f"""请基于上述已核实的 SRS 需求规格与 `business_rules`，生成 **{min_cases}~{max_cases} 条** 覆盖 `POSITIVE | NEGATIVE | BOUNDARY | SECURITY` 适用维度的端到端测试用例{scope_line}。
要求：
1. 独立操作全覆盖：每个子用例、每个独立操作按钮（`buttons`）与核心写操作均应有至少 1 条核心正向用例覆盖，不得遗漏独立按钮；
2. 组合压缩、拒绝注水：将强相关规则（如同一表单的多项必填校验、同一弹窗的联动规则）组合进同一条端到端用例；仅在存在真实校验、状态分支或明确权限标识时补写异常/边界/安全用例，严禁为每个按钮机械凑四类或微变体重复凑数；
3. 有对应业务规则时通过 `related_rules` 精准关联真实 `BR_xxx`（若某操作无直接对应规则则留空 `[]`，严禁硬凑无关编号）；严禁把内部 UI/loading 状态变量当作用户输入，保持描述精炼；
4. 严格按以下 JSON 字段名输出（禁止更改或遗漏任何字段名）：
{_STAGE2_TPL}"""


STAGE2_FOLLOWUP_PROMPT = render_stage2_prompt(6, 12)


def build_s1_decompose_prompt(max_routes_per_unit: int = 6) -> str:
    cap = max(1, int(max_routes_per_unit))
    return f"""你是资深全栈系统架构师。请基于给定的页面轻量事实索引（前端文件大纲 + 按前端调用组件×后端模块预聚簇的路由地图），将该复杂页面按**独立功能闭环**拆分为若干个互不重叠的高内聚动作单元，并提炼页面级共享上下文。

【通用拆解原则】
1. `route_ids` 必须严格引用输入索引中的 S0 路由编号（如 `["R01", "R02"]`），**所有后端路由编号必须 100% 分配到各单元，禁止编造、遗漏或跨单元重复**；
2. `action_ids` 必须引用输入索引中的 S0 活跃按钮编号（如 `["A01", "A02"]`），**所有可见业务操作按钮（含无直连后端路由的纯跳转与弹窗入口按钮）必须 100% 互斥分配到各单元，禁止跨单元重复或遗漏**；
3. **严格遵守确定性边界，区分“组件/实现内聚”与“跨组件数据联动”**：
   - **独立子组件簇**：标注为「独立子组件簇」的路由必须单独成单元，**严禁与主入口视图的路由混装**；子组件与主视图之间的数据联动关系（如点击节点触发列表刷新）请写入 `shared_context`；
   - **独立模块原子簇**：标注为「独立模块原子簇」的路由应保持完整，仅可与存在明确前置/后续调用闭环的关联路由合并，**严禁与无关功能拼盘**；若整页仅为单个不可分割的原子闭环，可直接输出 1 个单元（系统将自动回退单轮）；
   - **大模块簇**：标注为「大模块簇」的路由请按前端弹窗、表单或读写交互闭环自然拆分为多个纯净单元（每单元尽量 1~{cap} 条强关联路由）；
4. `shared_context` 提炼跨单元共享的全局参数、模式开关、跨组件联动关系、公共权限或字典；
5. `frontend_files` 仅列出本单元实际涉及的前端文件相对路径（独立子组件单元不要塞入主入口文件，主入口单元也不要塞入无关子组件），`frontend_focus` 说明该单元聚焦的界面区块、弹窗、函数或行号区间；
6. 严格按以下 JSON 字段名输出单个合法 JSON 对象：
{_S1_PLAN_TPL}"""


def serialize_srs_for_stage2(asset: FeatureAsset) -> str:
    """Serialize verified SRS asset into compact JSON for standalone Stage-2 fallback (>140k prefix)."""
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


class PromptRenderer:
    """Namespace facade unifying Stage-1, S1 planning, and Stage-2 prompt rendering."""

    SRS_SYSTEM_PROMPT = SRS_SYSTEM_PROMPT
    SRS_TRUNCATION_RETRY_PROMPT = SRS_TRUNCATION_RETRY_PROMPT
    STAGE2_FOLLOWUP_PROMPT = STAGE2_FOLLOWUP_PROMPT
    USER_PROMPT_TEMPLATE = USER_PROMPT_TEMPLATE

    render_stage1_user_prompt = staticmethod(render_stage1_user_prompt)
    render_stage2_prompt = staticmethod(render_stage2_prompt)
    build_srs_system_prompt = staticmethod(build_srs_system_prompt)
    build_s1_decompose_prompt = staticmethod(build_s1_decompose_prompt)
    serialize_srs_for_stage2 = staticmethod(serialize_srs_for_stage2)
