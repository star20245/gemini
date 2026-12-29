"""Canonical domain asset models for SRS specifications, business rules, and test cases."""
from __future__ import annotations

import copy
import posixpath
import re
from typing import Any, Dict, List, Literal, Optional
from pydantic import Field, model_validator

from .languages import CODE_FILE_PATTERN
from .utils import LLMBaseModel

CRITIC_GATE_VERSION = "6"

_STR_ANCHOR_RE = re.compile(
    CODE_FILE_PATTERN + r"(?::(-?\d+)(?:\s*[-~]\s*(-?\d+))?)?(?:\s*\(([\w$][\w$.#]*)\))?"
)
_COMMA_ANCHOR_RANGE_RE = re.compile(
    r"\s*[,，]\s*(-?\d+)(?:\s*[-~]\s*(-?\d+))?(?![\w./\\~-])"
    r"(?:\s*\(([\w$][\w$.#]*)\))?"
)


class AccessControlSpec(LLMBaseModel):
    roles_or_permissions: List[str] = Field(default_factory=list, description="菜单/按钮/接口权限标识")
    data_scope: str = Field(default="", description="数据权限范围 (如全量/按机构部门隔离)")


class TableSchemaEntity(LLMBaseModel):
    table_name: str = Field(description="数据库表名")
    entity_name: str = Field(default="", description="关联实体/DTO/Mapper")
    primary_key: str = Field(default="", description="主键或业务唯一键")
    key_columns: List[str] = Field(default_factory=list, description="核心业务列")
    constraints: str = Field(default="", description="唯一约束、逻辑删除或审计字段说明")
    source_anchor: str = Field(default="", description="源码锚点 (XML/Entity 文件)")


class ApiContractEntity(LLMBaseModel):
    endpoint: str = Field(description="HTTP 方法与路径 (如 POST /api/orders/save)")
    purpose: str = Field(default="", description="接口用途说明")
    request_params: str = Field(default="", description="关键请求参数 (Query/Body)")
    response_schema: str = Field(default="", description="响应结构说明")
    error_handling: str = Field(default="", description="异常码、校验失败或事务边界")
    grounding_type: str = Field(default="源码实证", description="源码实证 | 契约推演")


class CodeAnchor(LLMBaseModel):
    """Structured source-code grounding anchor compatible with string `code_anchor`."""

    file: str = Field(default="", description="源码相对路径或文件名")
    line_start: Optional[int] = Field(default=None, description="起始行号 (1-based)")
    line_end: Optional[int] = Field(default=None, description="结束行号 (1-based)")
    symbol: str = Field(default="", description="方法/类/符号名 (可选)")
    grounding: str = Field(default="source", description="source | inferred")

    def format_str(self) -> str:
        if self.grounding == "inferred":
            base = self.file or self.symbol or ""
            if not base:
                return "【契约推演】"
            return base if "契约推演" in base else f"【契约推演】{base}"
        if not self.file:
            return self.symbol
        loc = self.file
        if self.line_start is not None:
            if self.line_end is not None and self.line_end > self.line_start:
                loc += f":{self.line_start}-{self.line_end}"
            else:
                loc += f":{self.line_start}"
        if self.symbol:
            loc += f" ({self.symbol})"
        return loc

    @classmethod
    def references(cls, text: str) -> List["CodeAnchor"]:
        anchors: List[CodeAnchor] = []
        for seg in re.split(r"[;；\n]+", text or ""):
            seg_grounding: Literal["source", "inferred"] = "inferred" if "契约推演" in seg else "source"
            for m in _STR_ANCHOR_RE.finditer(seg):
                lstart = int(m.group(2)) if m.group(2) else None
                lend = int(m.group(3)) if m.group(3) else lstart
                raw_file = m.group(1).replace("\\", "/")
                norm_file = posixpath.normpath(raw_file) if ".." in raw_file.split("/") else raw_file
                anchor = cls(
                    file=norm_file if not norm_file.startswith("..") else raw_file,
                    line_start=lstart,
                    line_end=lend,
                    symbol=m.group(4) or "",
                    grounding=seg_grounding,
                )
                anchors.append(anchor)
                if lstart is None:
                    continue
                position = m.end()
                while continuation := _COMMA_ANCHOR_RANGE_RE.match(seg, position):
                    first, last, symbol = continuation.groups()
                    anchors.append(cls(
                        file=anchor.file,
                        line_start=int(first),
                        line_end=int(last or first),
                        symbol=symbol or "",
                        grounding=anchor.grounding,
                    ))
                    position = continuation.end()
        return anchors

    @classmethod
    def parse_from_str(cls, raw: str) -> Optional["CodeAnchor"]:
        text = (raw or "").strip()
        refs = cls.references(text)
        if refs:
            return refs[0]
        if "契约推演" in text:
            return cls(file="", symbol=text, grounding="inferred")
        return None


class DraftBusinessRuleEntity(LLMBaseModel):
    """LLM-facing business rule contract."""

    rule_id: str = Field(default="BR_001", description="规则编号")
    rule_type: str = Field(description="VALIDATION | PERMISSION | STATE_MACHINE | CALCULATION | EXCEPTION")
    tier: str = Field(description="CLIENT_UI | BACKEND_SERVICE")
    related_action: str = Field(default="", description="关联页面操作/场景")
    code_anchor: str = Field(default="", description="代码锚点 (如 src/api/order.js:12-25 或 【契约推演】POST /x)")
    description: str = Field(description="业务规则详细描述")


class BusinessRuleEntity(DraftBusinessRuleEntity):
    anchor: Optional[CodeAnchor] = Field(default=None, description="系统解析的结构化锚点")
    verification_tier: Literal["ANCHOR", "SEMANTIC", "INFERRED"] = Field(
        default="ANCHOR", description="实证等级: ANCHOR | SEMANTIC | INFERRED"
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_anchor(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        raw_ca = out.get("code_anchor")
        raw_anchor = out.get("anchor")
        if isinstance(raw_ca, dict):
            parsed = CodeAnchor.model_validate(raw_ca)
            out["anchor"] = parsed
            out["code_anchor"] = parsed.format_str()
        elif isinstance(raw_anchor, dict):
            parsed = CodeAnchor.model_validate(raw_anchor)
            out["anchor"] = parsed
            if not out.get("code_anchor"):
                out["code_anchor"] = parsed.format_str()
        elif isinstance(raw_anchor, CodeAnchor):
            if not out.get("code_anchor"):
                out["code_anchor"] = raw_anchor.format_str()
        elif isinstance(raw_ca, str) and raw_anchor is None:
            parsed = CodeAnchor.parse_from_str(raw_ca)
            if parsed is not None:
                out["anchor"] = parsed
        return out


class TestCaseEntity(LLMBaseModel):
    __test__ = False
    case_id: str = Field(description="用例编号 (如 TC_001)")
    type: str = Field(description="POSITIVE | NEGATIVE | BOUNDARY | SECURITY")
    title: str = Field(description="用例标题")
    pre_condition: str = Field(description="前置条件")
    input_and_steps: str = Field(description="测试输入与操作步骤")
    expected_ui: str = Field(description="前端界面预期表现")
    expected_db: str = Field(description="后端数据与状态预期表现")
    related_rules: List[str] = Field(default_factory=list, description="关联业务规则编号 (如 ['BR_001'])")


class Stage2TestCasesOutput(LLMBaseModel):
    test_cases: List[TestCaseEntity] = Field(default_factory=list, description="按当前范围操作规模精炼覆盖四类维度的端到端测试用例")


class UseCaseFlowStep(LLMBaseModel):
    step_no: int = Field(default=1, description="步骤序号")
    actor: str = Field(default="用户", description="参与者")
    system_behavior: str = Field(default="", description="操作或系统行为描述")
    business_rule: str = Field(default="", description="触发的业务规则")


class FormFieldSpec(LLMBaseModel):
    label: str = Field(description="字段名称")
    widget_type: str = Field(default="", description="控件类型")
    dict_code: str = Field(default="", description="关联系统字典编码")
    business_rule: str = Field(default="", description="填写、校验、显示、默认值规则及字典值")


class ListColumnSpec(LLMBaseModel):
    label: str = Field(description="字段名称")
    dict_code: str = Field(default="", description="关联系统字典编码")
    display_rule: str = Field(default="", description="显示规则")


class FilterConditionSpec(LLMBaseModel):
    label: str = Field(description="字段名称")
    widget_type: str = Field(default="", description="控件类型")
    dict_code: str = Field(default="", description="关联系统字典编码")
    description: str = Field(default="", description="筛选说明")


class PageElementSpec(LLMBaseModel):
    element: str = Field(description="元素名称")
    description: str = Field(default="", description="显示或操作规则")


class ButtonLogicSpec(LLMBaseModel):
    name: str = Field(description="操作按钮名")
    logic: str = Field(default="", description="操作逻辑")


class SubUseCaseCoreSpec(LLMBaseModel):
    use_case_name: str = Field(description="功能用例名称")
    description: str = Field(default="", description="用例描述")
    actors: str = Field(default="", description="参与者角色")
    priority: str = Field(default="中", description="优先级: 高 | 中 | 低")
    pre_condition: str = Field(default="用户已登录并具备对应功能权限", description="前置条件")
    post_condition: str = Field(default="", description="后置条件")
    flow_steps: List[UseCaseFlowStep] = Field(default_factory=list, description="操作流程步骤表")
    scene_type: str = Field(default="FORM", description="FORM | LIST | CUSTOM_PAGE | BACKGROUND")
    form_fields: List[FormFieldSpec] = Field(default_factory=list, description="表单字段说明")
    list_columns: List[ListColumnSpec] = Field(default_factory=list, description="列表字段说明")
    filters: List[FilterConditionSpec] = Field(default_factory=list, description="筛选条件")
    page_elements: List[PageElementSpec] = Field(default_factory=list, description="页面元素说明")
    buttons: List[ButtonLogicSpec] = Field(default_factory=list, description="操作按钮及逻辑")
    case_business_rules: str = Field(default="", description="用例级业务规则")
    permissions: str = Field(default="无", description="功能及数据权限说明")
    non_functional_reqs: str = Field(default="无", description="非功能性需求说明")


class SubUseCaseSpec(SubUseCaseCoreSpec):
    need_flowchart: bool = Field(default=False, description="是否需要流程图")
    flow_mermaid: str = Field(default="", description="Mermaid 流程图")


class FactScopeSpec(LLMBaseModel):
    """Compact Stage-1 empirical fact unit per business scene (zero SRS boilerplate)."""

    scope_name: str = Field(description="业务场景名称")
    scene_type: str = Field(default="FORM", description="LIST | FORM | CUSTOM_PAGE | BACKGROUND")
    actors: str = Field(default="", description="参与者角色")
    summary_steps: List[str] = Field(default_factory=list, description="3~6 条客观操作与系统响应要点")
    form_fields: List[FormFieldSpec] = Field(default_factory=list, description="表单字段说明")
    list_columns: List[ListColumnSpec] = Field(default_factory=list, description="列表字段说明")
    filters: List[FilterConditionSpec] = Field(default_factory=list, description="筛选条件")
    page_elements: List[PageElementSpec] = Field(default_factory=list, description="页面元素说明")
    buttons: List[ButtonLogicSpec] = Field(default_factory=list, description="操作按钮及逻辑")
    fact_notes: str = Field(default="", description="关键约束、权限与异常事实备注")


class FactDraftOutput(LLMBaseModel):
    """Stage-1 pure empirical fact extraction schema (replaces heavy SRS prose drafting)."""

    feature_name: str = Field(default="", description="功能名称")
    menu_path: str = Field(default="", description="菜单或访问路径")
    api_endpoint: str = Field(default="", description="绑定的 API 端点")
    summary: str = Field(default="", description="1-2句话业务功能概述")
    fact_scopes: List[FactScopeSpec] = Field(default_factory=list, description="按业务场景提取的结构化页面与交互事实")
    access_control: Optional[AccessControlSpec] = Field(default=None, description="角色权限与数据范围")
    table_schemas: List[TableSchemaEntity] = Field(default_factory=list, description="后端库表与实体映射")
    api_contracts: List[ApiContractEntity] = Field(default_factory=list, description="接口契约明细")
    business_rules: List[DraftBusinessRuleEntity] = Field(default_factory=list, description="业务规则矩阵")

    def to_fact_ir(self, *, feature_id: str = "") -> "FeatureFactIR":
        data = self.model_dump()
        if feature_id:
            data["feature_id"] = feature_id
        return FeatureFactIR.model_validate(data)


class FeatureFactIR(FactDraftOutput):
    """Formal persisted intermediate Fact IR (SSOT consumed by parallel SRS / TestCase / future target compilers)."""

    schema_version: str = Field(default="1.0", description="Fact IR 协议版本")
    feature_id: str = Field(default="", description="功能标识")
    business_rules: List[BusinessRuleEntity] = Field(default_factory=list, description="带实证锚点与等级的业务规则矩阵")
    agent_metadata: Dict[str, Any] = Field(default_factory=dict, description="实证门禁与执行元数据")


class FeaturePatchOutput(LLMBaseModel):
    """Incremental patch schema used on Stage-1 Critic/Semantic rejection retries."""

    summary: Optional[str] = Field(default=None, description="仅需修正功能概述时填写")
    upsert_business_rules: List[DraftBusinessRuleEntity] = Field(default_factory=list, description="按 rule_id 覆盖或新增的规则（未修改勿重复）")
    remove_rule_ids: List[str] = Field(default_factory=list, description="需删除的无效/臆造 rule_id")
    upsert_fact_scopes: List[FactScopeSpec] = Field(default_factory=list, description="按 scope_name 覆盖或新增的事实场景（仅事实矛盾或漏按钮时填写）")
    remove_scope_names: List[str] = Field(default_factory=list, description="需删除的旧事实场景名称")


class SrsRenderOutput(LLMBaseModel):
    """Stage-2 RenderSrsTask output schema compiling verified Fact IR into product-readable SRS body."""

    summary: str = Field(default="", description="覆盖整页全部核心能力的 1-2 句话纯业务功能概述")
    sub_use_cases: List[SubUseCaseCoreSpec] = Field(default_factory=list, description="面向产品经理与业务评审编译的功能用例")


class SrsRenderWithFlowchartOutput(SrsRenderOutput):
    """Opt-in RenderSrsTask output schema including Mermaid flowchart fields (`--include-flowchart`)."""

    sub_use_cases: List[SubUseCaseSpec] = Field(default_factory=list, description="面向产品经理与业务评审编译的功能用例（含可选流程图）")


_FACT_SCOPE_DEFAULT_STRS = {
    "scene_type": "FORM",
}


def apply_fact_patch(base: "FeatureFactIR", patch: FeaturePatchOutput):
    """Apply incremental patch onto base Fact IR; returns (merged_ir, changed_rule_ids, body_changed)."""
    merged = base.model_copy(deep=True)
    changed_rules: set[str] = set()
    if patch.summary and patch.summary.strip():
        merged.summary = patch.summary.strip()

    rm_r = {rid.strip().upper() for rid in (patch.remove_rule_ids or []) if rid and rid.strip()}
    if rm_r:
        merged.business_rules = [r for r in merged.business_rules if (r.rule_id or "").strip().upper() not in rm_r]
        changed_rules.update(rm_r)

    if patch.upsert_business_rules:
        idx_map = {(r.rule_id or "").strip().upper(): i for i, r in enumerate(merged.business_rules) if (r.rule_id or "").strip()}
        for nr in patch.upsert_business_rules:
            copy_r = BusinessRuleEntity.model_validate(nr.model_dump())
            rk = (copy_r.rule_id or "").strip().upper()
            if rk:
                changed_rules.add(rk)
            if rk and rk in idx_map:
                old_r = merged.business_rules[idx_map[rk]]
                if not (copy_r.related_action or "").strip() and (old_r.related_action or "").strip():
                    copy_r = copy_r.model_copy(update={"related_action": old_r.related_action})
                if not (copy_r.code_anchor or "").strip() and (old_r.code_anchor or "").strip():
                    copy_r = copy_r.model_copy(update={"code_anchor": old_r.code_anchor, "anchor": old_r.anchor})
                merged.business_rules[idx_map[rk]] = copy_r
            else:
                if rk:
                    idx_map[rk] = len(merged.business_rules)
                merged.business_rules.append(copy_r)

    rm_s = {n.strip() for n in (patch.remove_scope_names or []) if n and n.strip()}
    if rm_s:
        merged.fact_scopes = [sc for sc in merged.fact_scopes if (sc.scope_name or "").strip() not in rm_s]
    if patch.upsert_fact_scopes:
        s_map = {(sc.scope_name or "").strip(): i for i, sc in enumerate(merged.fact_scopes) if (sc.scope_name or "").strip()}
        for nsc in patch.upsert_fact_scopes:
            sk = (nsc.scope_name or "").strip()
            if sk and sk in s_map:
                existing = merged.fact_scopes[s_map[sk]]
                updates: Dict[str, Any] = {}
                for fname in nsc.model_fields_set:
                    if fname == "scope_name":
                        continue
                    nval = getattr(nsc, fname)
                    old_val = getattr(existing, fname)
                    if isinstance(nval, str):
                        ns = nval.strip()
                        es = (old_val or "").strip() if isinstance(old_val, str) else ""
                        if not ns and es:
                            continue
                        default_sentinel = _FACT_SCOPE_DEFAULT_STRS.get(fname)
                        if default_sentinel is not None and ns == default_sentinel and es and es != ns:
                            continue
                    elif isinstance(nval, list) and not nval and isinstance(old_val, list) and old_val:
                        continue
                    updates[fname] = copy.deepcopy(nval)
                if updates:
                    merged.fact_scopes[s_map[sk]] = existing.model_copy(update=updates)
            else:
                copy_sc = FactScopeSpec.model_validate(nsc.model_dump())
                if sk:
                    s_map[sk] = len(merged.fact_scopes)
                merged.fact_scopes.append(copy_sc)

    body_changed = bool(patch.upsert_fact_scopes or rm_s or (patch.summary and patch.summary.strip()))
    return merged, changed_rules, body_changed


class FeatureAsset(LLMBaseModel):
    """Persisted final feature deliverable assembled 0-LLM from FeatureFactIR + RenderSrsTask + TestCaseTask[]."""

    feature_name: str = Field(default="", description="功能名称")
    menu_path: str = Field(default="", description="菜单或访问路径")
    api_endpoint: str = Field(default="", description="绑定的 API 端点")
    summary: str = Field(default="", description="1-2句话业务功能概述")
    sub_use_cases: List[SubUseCaseSpec] = Field(default_factory=list, description="按场景拆分的标准功能用例")
    access_control: Optional[AccessControlSpec] = Field(default=None, description="角色权限与数据范围")
    table_schemas: List[TableSchemaEntity] = Field(default_factory=list, description="后端库表与实体映射")
    api_contracts: List[ApiContractEntity] = Field(default_factory=list, description="接口契约明细")
    business_rules: List[BusinessRuleEntity] = Field(default_factory=list, description="业务规则矩阵")
    test_cases: List[TestCaseEntity] = Field(default_factory=list, description="端到端测试用例")
    menu_breadcrumb: str = Field(default="", description="完整多级菜单路径")
    agent_metadata: Dict[str, Any] = Field(default_factory=dict, description="实证门禁与执行元数据")
