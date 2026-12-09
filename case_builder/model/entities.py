import logging
import re
from typing import Any, Dict, List, Literal, Optional, Set, Tuple
from pydantic import Field, model_validator

from .schema_guard import parse_model_list_resilient

from ..languages import CODE_FILE_PATTERN
from ..utils import LLMBaseModel

logger = logging.getLogger(__name__)


class AccessControlSpec(LLMBaseModel):
    """角色权限与数据范围"""
    roles_or_permissions: List[str] = Field(default_factory=list, description="菜单/按钮/接口权限标识")
    data_scope: str = Field(default="", description="数据权限范围 (如全量/按机构部门隔离)")


class FieldDictionaryEntity(LLMBaseModel):
    """前端表单/列表字段字典"""
    label: str = Field(description="字段中文名")
    prop: str = Field(default="", description="字段英文名/prop")
    widget_type: str = Field(default="", description="控件类型 (text/select/radio/tree/date等)")
    required: bool = Field(default=False, description="是否必填")
    dict_code: str = Field(default="", description="关联系统字典编码 (如 VERSION_TYPE)")
    constraints_or_dict: str = Field(default="", description="长度/格式/字典码/枚举选项说明")
    display_scope: str = Field(default="", description="展示范围 (表单/列表/查询)")


class TableSchemaEntity(LLMBaseModel):
    """后端库表与实体映射"""
    table_name: str = Field(description="数据库表名")
    entity_name: str = Field(default="", description="关联 Java 实体/DTO/Mapper")
    primary_key: str = Field(default="", description="主键或业务唯一键")
    key_columns: List[str] = Field(default_factory=list, description="核心业务列")
    constraints: str = Field(default="", description="唯一约束、逻辑删除或审计字段说明")
    source_anchor: str = Field(default="", description="源码锚点 (XML/Entity 文件)")

    def __getitem__(self, key: str) -> Any:
        if key in type(self).model_fields:
            return getattr(self, key)
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        if key in type(self).model_fields:
            return getattr(self, key)
        return default


class ApiContractEntity(LLMBaseModel):
    """接口契约明细"""
    endpoint: str = Field(description="HTTP 方法与路径 (如 POST /sys/dept/save.do)")
    purpose: str = Field(default="", description="接口用途说明")
    request_params: str = Field(default="", description="关键请求参数 (Query/Body)")
    response_schema: str = Field(default="", description="响应结构说明")
    error_handling: str = Field(default="", description="异常码、校验失败或事务边界")
    grounding_type: str = Field(default="源码实证", description="源码实证 | 契约推演")


_STR_ANCHOR_RE = re.compile(CODE_FILE_PATTERN + r"(?::(-?\d+)(?:\s*[-~]\s*(-?\d+))?)?(?:\s*\(([\w$][\w$.#]*)\))?")
_COMMA_ANCHOR_RANGE_RE = re.compile(
    r"\s*[,，]\s*(-?\d+)(?:\s*[-~]\s*(-?\d+))?(?![\w./\\~-])"
    r"(?:\s*\(([\w$][\w$.#]*)\))?"
)


class CodeAnchor(LLMBaseModel):
    """结构化源码实证锚点（与字符串 code_anchor 双向兼容）"""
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
        anchors = []
        for m in _STR_ANCHOR_RE.finditer(text):
            lstart = int(m.group(2)) if m.group(2) else None
            lend = int(m.group(3)) if m.group(3) else lstart
            anchor = cls(
                file=m.group(1).replace("\\", "/"),
                line_start=lstart,
                line_end=lend,
                symbol=m.group(4) or "",
                grounding="inferred" if "契约推演" in text else "source",
            )
            anchors.append(anchor)
            if lstart is None:
                continue

            position = m.end()
            while continuation := _COMMA_ANCHOR_RANGE_RE.match(text, position):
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


class _BaseBusinessRuleEntity(LLMBaseModel):
    """业务规则基础字段（Stage 1 输出与内部资产共用）"""
    rule_id: Optional[str] = Field(default="BR_001", description="规则编号")
    rule_type: str = Field(description="规则类型: VALIDATION | PERMISSION | STATE_MACHINE | CALCULATION | EXCEPTION")
    tier: str = Field(description="产生层级: CLIENT_UI | BACKEND_SERVICE")
    related_action: str = Field(default="", description="关联页面操作/场景 (如 新增/编辑、删除、查询)")
    code_anchor: str = Field(default="", description="代码锚点 (如 src/api/order.js:12-25 或 【契约推演】POST /x)")
    description: str = Field(description="业务规则详细描述")


class Stage1BusinessRuleEntity(_BaseBusinessRuleEntity):
    """Stage 1 模型输出业务规则契约（仅暴露 code_anchor，由后端确定性解析 anchor）"""
    pass


class BusinessRuleEntity(_BaseBusinessRuleEntity):
    """业务规则实体"""
    anchor: Optional[CodeAnchor] = Field(default=None, description="结构化源码锚点 {file, line_start, line_end, symbol}")
    verification_tier: Literal["ANCHOR", "SEMANTIC", "EXECUTED", "INFERRED"] = Field(
        default="ANCHOR",
        description="规则实证等级: ANCHOR(路径/行号锚定) | SEMANTIC(独立语义盲审通过) | EXECUTED(动态执行验证) | INFERRED(契约推演)",
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_anchor(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        raw_ca = out.get("code_anchor")
        raw_anchor = out.get("anchor")
        # 兼容模型直接将 code_anchor 输出为结构化对象 {file, line_start, line_end, symbol}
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
    """功能与测试用例实体"""
    __test__ = False
    case_id: str = Field(description="用例编号 (如 TC_001)")
    type: str = Field(description="用例类型: POSITIVE | NEGATIVE | BOUNDARY | SECURITY")
    title: str = Field(description="用例标题")
    pre_condition: str = Field(description="前置条件")
    input_and_steps: str = Field(description="测试输入与操作步骤")
    expected_ui: str = Field(description="前端界面预期表现 (提示、跳转、按钮状态等)")
    expected_db: str = Field(description="后端数据与状态预期表现 (接口响应、数据库变更等)")
    related_rules: List[str] = Field(default_factory=list, description="关联业务规则编号 (如 ['BR_001'])")


class Stage2TestCasesOutput(LLMBaseModel):
    """Stage 2 测试用例生成输出契约（作为 Prompt Schema 与校验的单一数据源）"""
    test_cases: List[TestCaseEntity] = Field(default_factory=list, description="6~10 条覆盖 POSITIVE/NEGATIVE/BOUNDARY/SECURITY 的测试用例列表")


class UseCaseFlowStep(LLMBaseModel):
    """子用例操作流程步骤"""
    step_no: int = Field(default=1, description="步骤序号")
    actor: str = Field(default="用户", description="参与者")
    system_behavior: str = Field(default="", description="操作或系统行为描述")
    business_rule: str = Field(default="", description="触发的业务规则")


class FormFieldSpec(LLMBaseModel):
    """场景一：表单/详情字段说明"""
    label: str = Field(description="字段名称")
    widget_type: str = Field(default="", description="控件类型")
    dict_code: str = Field(default="", description="关联系统字典编码 (如 VERSION_TYPE)")
    business_rule: str = Field(default="", description="填写、校验、显示、默认值规则及字典值")


class ListColumnSpec(LLMBaseModel):
    """场景二：列表字段说明"""
    label: str = Field(description="字段名称")
    dict_code: str = Field(default="", description="关联系统字典编码 (可选)")
    display_rule: str = Field(default="", description="显示规则")


class FilterConditionSpec(LLMBaseModel):
    """场景二：筛选条件"""
    label: str = Field(description="字段名称")
    widget_type: str = Field(default="", description="控件类型")
    dict_code: str = Field(default="", description="关联系统字典编码 (可选)")
    description: str = Field(default="", description="筛选说明")


class PageElementSpec(LLMBaseModel):
    """场景三：其它页面元素说明"""
    element: str = Field(description="元素名称")
    description: str = Field(default="", description="显示或操作规则")


class ButtonLogicSpec(LLMBaseModel):
    """操作按钮与逻辑"""
    name: str = Field(description="操作按钮名")
    logic: str = Field(default="", description="操作逻辑")


class SubUseCaseSpec(LLMBaseModel):
    """需求团队标准功能用例规格 (支持表单/列表/其它页面/无页面四类场景)"""
    use_case_name: str = Field(description="功能用例名称")
    description: str = Field(default="", description="用例描述")
    actors: str = Field(default="", description="参与者角色")
    priority: str = Field(default="中", description="优先级: 高 | 中 | 低")
    pre_condition: str = Field(default="用户已登录并具备对应功能权限", description="前置条件")
    post_condition: str = Field(default="", description="后置条件")

    # 1. 系统操作流程/审批流程
    need_flowchart: bool = Field(default=False, description="是否需要流程图 (仅复杂分支/多角色/异常/跨模块流转)")
    flow_mermaid: str = Field(default="", description="Mermaid 流程图 (need_flowchart=true 时提供)")
    flow_steps: List[UseCaseFlowStep] = Field(default_factory=list, description="操作流程步骤表")

    # 2. 规则与约束 (四选一场景)
    scene_type: str = Field(default="FORM", description="场景类型: FORM | LIST | CUSTOM_PAGE | BACKGROUND")
    form_fields: List[FormFieldSpec] = Field(default_factory=list, description="场景一：表单字段说明")
    list_columns: List[ListColumnSpec] = Field(default_factory=list, description="场景二：列表字段说明")
    filters: List[FilterConditionSpec] = Field(default_factory=list, description="场景二：筛选条件")
    page_elements: List[PageElementSpec] = Field(default_factory=list, description="场景三：页面元素说明")
    buttons: List[ButtonLogicSpec] = Field(default_factory=list, description="操作按钮及逻辑")
    case_business_rules: str = Field(default="", description="用例级别的业务规则（非字段级）")

    # 3. 功能及数据权限 & 4. 非功能性需求
    permissions: str = Field(default="无", description="功能及数据权限说明")
    non_functional_reqs: str = Field(default="无", description="非功能性需求说明")


# Persisted with the program's verdict. Bump when stricter rules require old pages to be rechecked.
CRITIC_GATE_VERSION = "4"


class Stage1SrsOutput(LLMBaseModel):
    """Stage 1 模型输出唯一契约（仅包含由模型推理产出的业务与技术字段）"""
    feature_name: str = Field(description="功能名称")
    menu_path: str = Field(description="菜单或访问路径")
    api_endpoint: str = Field(description="绑定的 API 端点")
    summary: Optional[str] = Field(default="", description="1-2句话业务功能概述（去代码变量名）")
    sub_use_cases: List[SubUseCaseSpec] = Field(default_factory=list, description="按场景拆分的标准功能用例列表")
    access_control: Optional[AccessControlSpec] = Field(default=None, description="角色权限与数据范围")
    table_schemas: List[TableSchemaEntity] = Field(default_factory=list, description="后端库表与实体映射")
    api_contracts: List[ApiContractEntity] = Field(default_factory=list, description="接口契约明细")
    business_rules: List[Stage1BusinessRuleEntity] = Field(default_factory=list, description="业务规则矩阵")

    def to_feature_asset(self, *, raw_dict: Optional[Dict[str, Any]] = None) -> "FeatureAsset":
        asset = FeatureAsset(**self.model_dump())
        if not asset.test_cases and isinstance(raw_dict, dict):
            raw_tcs = raw_dict.get("test_cases")
            if isinstance(raw_tcs, list) and raw_tcs:
                parsed = parse_model_list_resilient(raw_tcs, TestCaseEntity, field_name="test_cases", max_errors=2)
                if parsed.has_errors:
                    # Stage 1 Schema 未约束 test_cases 结构；若模型额外附带畸形用例，整批丢弃交由 Stage 2 正式生成。
                    logger.warning(
                        "[Stage1SrsOutput] 忽略未请求且不符合 TestCaseEntity 的 test_cases 附带字段 (%s/%s 条非法): %s",
                        parsed.invalid_count,
                        len(raw_tcs),
                        "; ".join(parsed.errors),
                    )
                    asset.test_cases = []
                else:
                    asset.test_cases = parsed.valid_items
        return asset


    @classmethod
    def from_feature_asset(cls, asset: "FeatureAsset") -> "Stage1SrsOutput":
        return cls.model_validate(asset.model_dump())


class UnifiedFeatureOutput(Stage1SrsOutput):
    """Single-pass model synthesis contract combining SRS entities and E2E test cases."""
    test_cases: List[TestCaseEntity] = Field(default_factory=list, description="覆盖 POSITIVE/NEGATIVE/BOUNDARY/SECURITY 四类的6~10条端到端测试用例")


class FeaturePatchOutput(LLMBaseModel):
    """Incremental patch contract returned on Critic or Tier-2 rejection."""
    summary: Optional[str] = Field(default=None, description="仅当需要修正功能概述时填写")
    access_control: Optional[AccessControlSpec] = Field(default=None, description="仅当需要修正鉴权/角色约束时填写")
    upsert_business_rules: List[Stage1BusinessRuleEntity] = Field(default_factory=list, description="按 rule_id 覆盖或新增的业务规则（未修改条目切勿重复输出）")
    remove_rule_ids: List[str] = Field(default_factory=list, description="需删除的无效/臆造规则 rule_id 列表")
    upsert_sub_use_cases: List[SubUseCaseSpec] = Field(default_factory=list, description="按 use_case_name 覆盖或新增的子用例（仅当正文存在矛盾时填写）")
    remove_use_case_names: List[str] = Field(default_factory=list, description="需删除或重命名替换的旧子用例名称列表")
    upsert_api_contracts: List[ApiContractEntity] = Field(default_factory=list, description="按 endpoint 覆盖或新增的接口契约")
    upsert_table_schemas: List[TableSchemaEntity] = Field(default_factory=list, description="按 table_name 覆盖或新增的表结构")
    upsert_test_cases: List[TestCaseEntity] = Field(default_factory=list, description="按 case_id 覆盖或新增的测试用例")
    remove_case_ids: List[str] = Field(default_factory=list, description="需删除的无效测试用例 case_id 列表")


def apply_feature_patch(base_asset: "FeatureAsset", patch: FeaturePatchOutput) -> Tuple["FeatureAsset", Set[str], bool]:
    """Merge an incremental FeaturePatchOutput onto base_asset, returning (merged_asset, changed_rule_ids, body_changed)."""
    merged = base_asset.model_copy(deep=True)
    if patch.summary and patch.summary.strip():
        merged.summary = patch.summary.strip()
    if patch.access_control is not None:
        merged.access_control = patch.access_control.model_copy(deep=True)

    changed_rule_ids: Set[str] = set()
    rm_rules = {rid.strip().upper() for rid in (patch.remove_rule_ids or []) if rid and rid.strip()}
    if rm_rules:
        merged.business_rules = [
            r for r in merged.business_rules
            if (r.rule_id or "").strip().upper() not in rm_rules
        ]
        changed_rule_ids.update(rm_rules)

    if patch.upsert_business_rules:
        rule_idx = {
            (r.rule_id or "").strip().upper(): i
            for i, r in enumerate(merged.business_rules)
            if (r.rule_id or "").strip()
        }
        for raw_r in patch.upsert_business_rules:
            new_r = BusinessRuleEntity.model_validate(raw_r.model_dump())
            rkey = (new_r.rule_id or "").strip().upper()
            if rkey:
                changed_rule_ids.add(rkey)
            if rkey and rkey in rule_idx:
                merged.business_rules[rule_idx[rkey]] = new_r
            else:
                if rkey:
                    rule_idx[rkey] = len(merged.business_rules)
                merged.business_rules.append(new_r)

    rm_ucs = {n.strip() for n in (patch.remove_use_case_names or []) if n and n.strip()}
    if rm_ucs:
        merged.sub_use_cases = [
            u for u in merged.sub_use_cases
            if (u.use_case_name or "").strip() not in rm_ucs
        ]

    body_changed = bool(
        patch.upsert_sub_use_cases
        or patch.remove_use_case_names
        or (patch.summary and patch.summary.strip())
        or patch.access_control is not None
    )
    if patch.upsert_sub_use_cases:
        uc_idx = {
            (u.use_case_name or "").strip(): i
            for i, u in enumerate(merged.sub_use_cases)
            if (u.use_case_name or "").strip()
        }
        for uc in patch.upsert_sub_use_cases:
            uc_copy = uc.model_copy(deep=True)
            ukey = (uc_copy.use_case_name or "").strip()
            if ukey and ukey in uc_idx:
                merged.sub_use_cases[uc_idx[ukey]] = uc_copy
            else:
                if ukey:
                    uc_idx[ukey] = len(merged.sub_use_cases)
                merged.sub_use_cases.append(uc_copy)

    if patch.upsert_api_contracts:
        def _ep_key(ep: str) -> str:
            return " ".join((ep or "").split()).upper()

        api_idx = {_ep_key(c.endpoint): i for i, c in enumerate(merged.api_contracts) if _ep_key(c.endpoint)}
        for ac in patch.upsert_api_contracts:
            ac_copy = ac.model_copy(deep=True)
            akey = _ep_key(ac_copy.endpoint)
            if akey and akey in api_idx:
                merged.api_contracts[api_idx[akey]] = ac_copy
            else:
                if akey:
                    api_idx[akey] = len(merged.api_contracts)
                merged.api_contracts.append(ac_copy)

    if patch.upsert_table_schemas:
        tbl_idx = {
            (t.table_name or "").strip().lower(): i
            for i, t in enumerate(merged.table_schemas)
            if (t.table_name or "").strip()
        }
        for ts in patch.upsert_table_schemas:
            ts_copy = ts.model_copy(deep=True)
            tkey = (ts_copy.table_name or "").strip().lower()
            if tkey and tkey in tbl_idx:
                merged.table_schemas[tbl_idx[tkey]] = ts_copy
            else:
                if tkey:
                    tbl_idx[tkey] = len(merged.table_schemas)
                merged.table_schemas.append(ts_copy)

    rm_cases = {cid.strip().upper() for cid in (patch.remove_case_ids or []) if cid and cid.strip()}
    if rm_cases:
        merged.test_cases = [
            tc for tc in merged.test_cases
            if (tc.case_id or "").strip().upper() not in rm_cases
        ]

    if patch.upsert_test_cases:
        tc_idx = {
            (tc.case_id or "").strip().upper(): i
            for i, tc in enumerate(merged.test_cases)
            if (tc.case_id or "").strip()
        }
        for tc in patch.upsert_test_cases:
            tc_copy = tc.model_copy(deep=True)
            ckey = (tc_copy.case_id or "").strip().upper()
            if ckey and ckey in tc_idx:
                merged.test_cases[tc_idx[ckey]] = tc_copy
            else:
                if ckey:
                    tc_idx[ckey] = len(merged.test_cases)
                merged.test_cases.append(tc_copy)

    return merged, changed_rule_ids, body_changed


class FeatureAsset(LLMBaseModel):
    """功能点聚合资产 (支持需求规格说明书 SRS + 测试用例库)"""
    feature_name: str = Field(description="功能名称")
    menu_path: str = Field(description="菜单或访问路径")
    menu_breadcrumb: str = Field(default="", description="完整多级菜单归属面包屑 (如 企业知识库 > 知识库 > 知识库列表)")
    section_no: str = Field(default="", description="按菜单树自动编排的文档章节号 (如 3.1.2，空则默认 3.1)")
    api_endpoint: str = Field(description="绑定的 API 端点")
    summary: Optional[str] = Field(default="", description="功能概述")

    # 需求资产核心要素 (统一功能用例模板 + 技术映射)
    sub_use_cases: List[SubUseCaseSpec] = Field(default_factory=list, description="按场景拆分的标准功能用例列表")
    access_control: Optional[AccessControlSpec] = Field(default=None, description="角色权限与数据范围")
    data_dictionary: List[FieldDictionaryEntity] = Field(default_factory=list, description="前端表单与列表字段字典")
    table_schemas: List[TableSchemaEntity] = Field(default_factory=list, description="后端库表与实体映射")
    api_contracts: List[ApiContractEntity] = Field(default_factory=list, description="接口契约明细")

    # 核心规则与测试用例
    business_rules: List[BusinessRuleEntity] = Field(default_factory=list, description="业务规则矩阵")
    test_cases: List[TestCaseEntity] = Field(default_factory=list, description="测试用例列表")
    agent_metadata: Dict[str, Any] = Field(default_factory=dict, description="智能体内循环与校验元数据 (轮次、补查轨迹、Critic结论)")
