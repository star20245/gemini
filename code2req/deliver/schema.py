"""Single canonical domain schema, patch merger, verification contracts, and validation guard."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Generic, Iterable, List, Literal, Optional, Sequence, Set, Tuple, Type, TypeVar, get_args, get_origin

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic_core import PydanticUndefined

from ..substrate.workspace import CODE_FILE_PATTERN

T = TypeVar("T", bound=BaseModel)

GATE_VERSION = "2.0"

_STR_ANCHOR_RE = re.compile(
    CODE_FILE_PATTERN + r"(?::(-?\d+)(?:\s*[-~]\s*(-?\d+))?)?(?:\s*\(([\w$][\w$.#]*)\))?"
)
_COMMA_RANGE_RE = re.compile(
    r"\s*[,，]\s*(-?\d+)(?:\s*[-~]\s*(-?\d+))?(?![\w./\\~-])(?:\s*\(([\w$][\w$.#]*)\))?"
)


# ---------------------------------------------------------------------------
# LLM-Resilient Base Model
# ---------------------------------------------------------------------------

class LLMBaseModel(BaseModel):
    """Base Pydantic contract tolerant of explicit null values for defaulted fields."""

    model_config = ConfigDict(extra="ignore")

    @model_validator(mode="before")
    @classmethod
    def _coerce_nulls_to_defaults(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        for fname, finfo in cls.model_fields.items():
            if fname in out and out[fname] is None:
                ann = finfo.annotation
                origin = get_origin(ann)
                allows_none = origin is not None and type(None) in get_args(ann)
                if not allows_none:
                    if finfo.default_factory is not None:
                        out[fname] = finfo.default_factory()
                    elif finfo.default is not PydanticUndefined:
                        out[fname] = finfo.default
        return out


# ---------------------------------------------------------------------------
# Canonical Domain Entities (Single Source of Truth)
# ---------------------------------------------------------------------------

class CodeAnchor(LLMBaseModel):
    file: str = ""
    line_start: Optional[int] = None
    line_end: Optional[int] = None
    symbol: str = ""
    grounding: Literal["source", "inferred"] = "source"

    def format_str(self) -> str:
        if self.grounding == "inferred" and not self.file:
            return "【契约推演】"
        loc = self.file
        if self.line_start is not None:
            loc += f":{self.line_start}" if (self.line_end is None or self.line_end == self.line_start) else f":{self.line_start}-{self.line_end}"
        if self.symbol:
            loc += f" ({self.symbol})"
        return loc

    @classmethod
    def parse_all(cls, text: str) -> List["CodeAnchor"]:
        raw = (text or "").strip()
        if not raw:
            return []
        inferred = "契约推演" in raw
        anchors: List[CodeAnchor] = []
        for m in _STR_ANCHOR_RE.finditer(raw):
            lstart = int(m.group(2)) if m.group(2) else None
            lend = int(m.group(3)) if m.group(3) else lstart
            first = cls(
                file=m.group(1).replace("\\", "/"),
                line_start=lstart,
                line_end=lend,
                symbol=m.group(4) or "",
                grounding="inferred" if inferred else "source",
            )
            anchors.append(first)
            if lstart is None:
                continue
            pos = m.end()
            while cont := _COMMA_RANGE_RE.match(raw, pos):
                cs, ce, sym = cont.groups()
                anchors.append(cls(
                    file=first.file,
                    line_start=int(cs),
                    line_end=int(ce or cs),
                    symbol=sym or "",
                    grounding=first.grounding,
                ))
                pos = cont.end()
        return anchors


class FormField(LLMBaseModel):
    label: str = Field(description="界面字段名称")
    prop: str = Field(default="", description="字段标识")
    widget_type: str = Field(default="input", description="控件类型")
    required: bool = Field(default=False, description="是否必填")
    business_rule: str = Field(default="", description="校验、默认值与联动规则")


class ListColumn(LLMBaseModel):
    label: str = Field(description="列表列名")
    prop: str = Field(default="", description="字段标识")
    display_rule: str = Field(default="", description="格式化、脱敏或排序规则")


class SubUseCase(LLMBaseModel):
    use_case_name: str = Field(description="功能子用例名称")
    scene_type: Literal["LIST", "FORM", "CUSTOM_PAGE", "BACKGROUND"] = Field(default="FORM")
    actors: str = Field(default="", description="参与者角色（仅引用已实证角色或通用登录态描述）")
    pre_condition: str = Field(default="", description="前置条件")
    description: str = Field(default="", description="业务流程与核心说明")
    case_business_rules: str = Field(default="", description="子用例级业务约束与异常处理")
    form_fields: List[FormField] = Field(default_factory=list)
    list_columns: List[ListColumn] = Field(default_factory=list)
    need_flowchart: bool = Field(default=False)
    flow_mermaid: str = Field(default="")


class ApiContract(LLMBaseModel):
    endpoint: str = Field(description="METHOD /path 或 IPC/RPC 通道")
    purpose: str = Field(default="", description="接口业务用途")
    request_params: str = Field(default="", description="关键请求参数与约束")
    error_handling: str = Field(default="", description="异常码与失败处理")
    grounding_type: Literal["源码实证", "契约推演"] = Field(default="源码实证")


class TableSchema(LLMBaseModel):
    table_name: str = Field(description="物理表名")
    entity_name: str = Field(default="", description="对应实体/模型名")
    primary_key: str = Field(default="", description="主键列")
    key_columns: List[str] = Field(default_factory=list)
    source_anchor: str = Field(default="")


class BusinessRule(LLMBaseModel):
    rule_id: str = Field(description="唯一规则编号如 BR_001")
    rule_type: Literal["VALIDATION", "PERMISSION", "STATE_MACHINE", "CALCULATION", "EXCEPTION"] = Field(default="VALIDATION")
    tier: Literal["CLIENT_UI", "BACKEND_SERVICE"] = Field(default="BACKEND_SERVICE")
    related_action: str = Field(default="", description="关联动作或场景")
    code_anchor: str = Field(description="真实相对路径:起止行，多段逗号/分号分隔；外部接口写【契约推演】")
    description: str = Field(description="单一可证伪的原子业务规则描述")
    anchor: Optional[CodeAnchor] = Field(default=None, exclude=False)
    verification_tier: Literal["ANCHOR", "SEMANTIC", "EXECUTED", "INFERRED"] = Field(default="ANCHOR")

    @model_validator(mode="after")
    def _sync_primary_anchor(self) -> "BusinessRule":
        if self.anchor is None and self.code_anchor:
            refs = CodeAnchor.parse_all(self.code_anchor)
            if refs:
                self.anchor = refs[0]
            elif "契约推演" in self.code_anchor:
                self.anchor = CodeAnchor(grounding="inferred")
        return self


class TestCase(LLMBaseModel):
    __test__ = False

    case_id: str = Field(description="用例编号如 TC_001")
    type: Literal["POSITIVE", "NEGATIVE", "BOUNDARY", "SECURITY"] = Field(default="POSITIVE")
    title: str = Field(description="测试场景标题")
    pre_condition: str = Field(description="前置条件")
    input_and_steps: str = Field(description="用户操作步骤与输入数据")
    expected_ui: str = Field(description="预期界面/接口响应")
    expected_db: str = Field(description="预期数据持久态或副作用")
    related_rules: List[str] = Field(default_factory=list, description="关联 rule_id 列表")


class TestCaseBatch(LLMBaseModel):
    """Canonical Stage-2 output contract."""
    __test__ = False

    test_cases: List[TestCase] = Field(default_factory=list, description="覆盖四类的端到端测试用例列表")


class FeatureAsset(LLMBaseModel):
    """Single canonical feature specification + test-case asset."""

    feature_name: str = Field(description="功能名称")
    menu_path: str = Field(description="路由或菜单路径")
    api_endpoint: str = Field(default="无", description="主接口端点摘要")
    summary: str = Field(default="", description="1-2 句面向需求人员的业务概述")
    permissions: List[str] = Field(default_factory=list)
    sub_use_cases: List[SubUseCase] = Field(default_factory=list)
    api_contracts: List[ApiContract] = Field(default_factory=list)
    table_schemas: List[TableSchema] = Field(default_factory=list)
    business_rules: List[BusinessRule] = Field(default_factory=list)
    test_cases: List[TestCase] = Field(default_factory=list)
    metadata: Dict[str, Any] = Field(default_factory=dict)


class AssetPatch(LLMBaseModel):
    """Incremental patch contract returned on Critic or Judge rejection."""

    summary: Optional[str] = None
    upsert_business_rules: List[BusinessRule] = Field(default_factory=list)
    remove_rule_ids: List[str] = Field(default_factory=list)
    upsert_sub_use_cases: List[SubUseCase] = Field(default_factory=list)
    remove_use_case_names: List[str] = Field(default_factory=list)
    upsert_api_contracts: List[ApiContract] = Field(default_factory=list)
    upsert_table_schemas: List[TableSchema] = Field(default_factory=list)
    upsert_test_cases: List[TestCase] = Field(default_factory=list)
    remove_case_ids: List[str] = Field(default_factory=list)


def apply_patch(base: FeatureAsset, patch: AssetPatch) -> Tuple[FeatureAsset, Set[str], bool]:
    """Apply an incremental AssetPatch, returning (merged_asset, changed_rule_ids, body_changed)."""
    merged = base.model_copy(deep=True)
    if patch.summary and patch.summary.strip():
        merged.summary = patch.summary.strip()

    changed_rules: Set[str] = set()
    rm_rules = {r.strip().upper() for r in patch.remove_rule_ids if r and r.strip()}
    if rm_rules:
        merged.business_rules = [r for r in merged.business_rules if r.rule_id.strip().upper() not in rm_rules]
        changed_rules.update(rm_rules)

    if patch.upsert_business_rules:
        idx_map = {r.rule_id.strip().upper(): i for i, r in enumerate(merged.business_rules) if r.rule_id.strip()}
        for nr in patch.upsert_business_rules:
            r_copy = nr.model_copy(deep=True)
            key = r_copy.rule_id.strip().upper()
            if key:
                changed_rules.add(key)
            if key and key in idx_map:
                merged.business_rules[idx_map[key]] = r_copy
            else:
                if key:
                    idx_map[key] = len(merged.business_rules)
                merged.business_rules.append(r_copy)

    rm_ucs = {u.strip() for u in patch.remove_use_case_names if u and u.strip()}
    if rm_ucs:
        merged.sub_use_cases = [u for u in merged.sub_use_cases if u.use_case_name.strip() not in rm_ucs]

    if patch.upsert_sub_use_cases:
        uc_idx = {u.use_case_name.strip(): i for i, u in enumerate(merged.sub_use_cases) if u.use_case_name.strip()}
        for uc in patch.upsert_sub_use_cases:
            uc_copy = uc.model_copy(deep=True)
            ukey = uc_copy.use_case_name.strip()
            if ukey and ukey in uc_idx:
                merged.sub_use_cases[uc_idx[ukey]] = uc_copy
            else:
                if ukey:
                    uc_idx[ukey] = len(merged.sub_use_cases)
                merged.sub_use_cases.append(uc_copy)

    if patch.upsert_api_contracts:
        ep_idx = {" ".join(c.endpoint.split()).upper(): i for i, c in enumerate(merged.api_contracts) if c.endpoint.strip()}
        for ac in patch.upsert_api_contracts:
            ac_copy = ac.model_copy(deep=True)
            ek = " ".join(ac_copy.endpoint.split()).upper()
            if ek and ek in ep_idx:
                merged.api_contracts[ep_idx[ek]] = ac_copy
            else:
                if ek:
                    ep_idx[ek] = len(merged.api_contracts)
                merged.api_contracts.append(ac_copy)

    if patch.upsert_table_schemas:
        t_idx = {t.table_name.strip().lower(): i for i, t in enumerate(merged.table_schemas) if t.table_name.strip()}
        for ts in patch.upsert_table_schemas:
            ts_copy = ts.model_copy(deep=True)
            tk = ts_copy.table_name.strip().lower()
            if tk and tk in t_idx:
                merged.table_schemas[t_idx[tk]] = ts_copy
            else:
                if tk:
                    t_idx[tk] = len(merged.table_schemas)
                merged.table_schemas.append(ts_copy)

    rm_cases = {c.strip().upper() for c in patch.remove_case_ids if c and c.strip()}
    if rm_cases:
        merged.test_cases = [tc for tc in merged.test_cases if tc.case_id.strip().upper() not in rm_cases]

    if patch.upsert_test_cases:
        tc_idx = {tc.case_id.strip().upper(): i for i, tc in enumerate(merged.test_cases) if tc.case_id.strip()}
        for tc in patch.upsert_test_cases:
            tc_copy = tc.model_copy(deep=True)
            ck = tc_copy.case_id.strip().upper()
            if ck and ck in tc_idx:
                merged.test_cases[tc_idx[ck]] = tc_copy
            else:
                if ck:
                    tc_idx[ck] = len(merged.test_cases)
                merged.test_cases.append(tc_copy)

    body_changed = bool(
        patch.upsert_sub_use_cases
        or patch.remove_use_case_names
        or (patch.summary and patch.summary.strip())
    )
    return merged, changed_rules, body_changed


# ---------------------------------------------------------------------------
# Verification Contracts (System-Owned Flags Isolated From LLM Schema)
# ---------------------------------------------------------------------------

class CriticFinding(BaseModel):
    code: str
    severity: Literal["ISSUE", "WARNING"] = "ISSUE"
    stage: Literal["STAGE1_SRS", "STAGE2_CASES", "SCHEMA_VALIDATE", "LENGTH_TRUNCATED"] = "STAGE1_SRS"
    message: str
    blocks_memory: bool = False


class CriticReport(BaseModel):
    gate_version: str = GATE_VERSION
    passed: bool = True
    memory_safe: bool = True
    grounding_score: float = 1.0
    issues: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    findings: List[CriticFinding] = Field(default_factory=list)
    rule_lint_summary: Dict[str, Any] = Field(default_factory=dict)

    def stage_issues(self, stage: str) -> List[str]:
        return [f.message for f in self.findings if f.severity == "ISSUE" and f.stage == stage]


class _LlmVerdict(BaseModel):
    """LLM-facing semantic verdict schema (never exposes internal system flags)."""
    model_config = ConfigDict(extra="ignore")

    rule_id: str = Field(description="待核验 rule_id，或正文矛盾固定填 SRS_BODY")
    verdict: Literal["SUPPORTED", "CONTRADICTED", "UNVERIFIABLE"]
    reason: str = ""
    evidence_quote: str = ""
    unsupported_clauses: List[str] = Field(default_factory=list)


class SemanticVerdict(_LlmVerdict):
    """Internal verdict carrying system-owned degraded/omitted flags."""

    degraded: bool = False
    omitted: bool = False


class SemanticAuditOutput(LLMBaseModel):
    verdicts: List[_LlmVerdict] = Field(default_factory=list)


class SemanticReport(BaseModel):
    checked_count: int = 0
    supported_count: int = 0
    contradicted_count: int = 0
    unverifiable_count: int = 0
    omitted_count: int = 0
    omitted_rule_ids: List[str] = Field(default_factory=list)
    verified_ratio: Optional[float] = None
    verdicts: List[SemanticVerdict] = Field(default_factory=list)
    findings: List[CriticFinding] = Field(default_factory=list)
    contradicted_excerpts: Dict[str, str] = Field(default_factory=dict)
    unverifiable_clauses: Dict[str, List[str]] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Derived Stage-1 JSON Schema & Prompt Skeletons (Zero-Drift)
# ---------------------------------------------------------------------------

_STAGE1_EXCLUDED_PROPS = frozenset({"test_cases", "metadata", "anchor", "verification_tier"})


def _prune_schema(node: Any, exclude_props: Set[str]) -> Any:
    if isinstance(node, list):
        return [_prune_schema(x, exclude_props) for x in node]
    if not isinstance(node, dict):
        return node
    out: Dict[str, Any] = {}
    for k, v in node.items():
        if k == "title" and isinstance(v, str):
            continue
        if k == "properties" and isinstance(v, dict):
            out[k] = {pk: _prune_schema(pv, exclude_props) for pk, pv in v.items() if pk not in exclude_props}
        elif k == "required" and isinstance(v, list):
            out[k] = [r for r in v if r not in exclude_props]
        else:
            out[k] = _prune_schema(v, exclude_props)
    return out


def stage1_json_schema() -> Dict[str, Any]:
    """Derive clean Stage-1 JSON Schema directly from canonical FeatureAsset."""
    return _prune_schema(FeatureAsset.model_json_schema(), set(_STAGE1_EXCLUDED_PROPS))


def render_prompt_skeleton(
    model_cls: Type[BaseModel],
    *,
    exclude_fields: Iterable[str] = ("metadata", "anchor", "verification_tier"),
    indent: Optional[int] = None,
) -> str:
    excl = set(exclude_fields)

    def _sample(ann: Any, finfo: Any) -> Any:
        origin = get_origin(ann)
        args = get_args(ann)
        if origin is not None and type(None) in args:
            non_none = [a for a in args if a is not type(None)]
            ann = non_none[0] if len(non_none) == 1 else str
            origin, args = get_origin(ann), get_args(ann)
        if origin is Literal and args:
            return " | ".join(str(a) for a in args)
        if origin in (list, tuple, set, Sequence):
            elem = args[0] if args else str
            if isinstance(elem, type) and issubclass(elem, BaseModel):
                return [_model_dict(elem)]
            return [getattr(finfo, "description", "") or "string"]
        if isinstance(ann, type) and issubclass(ann, BaseModel):
            return _model_dict(ann)
        if ann is bool:
            return False
        if ann is int:
            return 0
        if ann is float:
            return 0.0
        return (getattr(finfo, "description", None) or "string").strip()

    def _model_dict(cls_: Type[BaseModel]) -> Dict[str, Any]:
        return {
            fname: _sample(finfo.annotation, finfo)
            for fname, finfo in cls_.model_fields.items()
            if fname not in excl
        }

    obj = _model_dict(model_cls)
    if indent is None:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return json.dumps(obj, ensure_ascii=False, indent=indent)


# ---------------------------------------------------------------------------
# Compact Schema Guard (ValidationError Compression & Resilient List Parsing)
# ---------------------------------------------------------------------------

def _resolve_submodel(root_model: Optional[Type[BaseModel]], loc: Tuple[Any, ...]) -> Optional[Type[BaseModel]]:
    """Walk Pydantic model fields along error `loc` (supports Optional[List[SubModel]])."""
    cur: Any = root_model
    for part in loc:
        if cur is None:
            return None
        if isinstance(part, int):
            continue
        if isinstance(cur, type) and issubclass(cur, BaseModel):
            finfo = cur.model_fields.get(str(part))
            if finfo is None:
                return None
            ann = finfo.annotation
            origin = get_origin(ann)
            # First unwrap Optional / Union[..., None]
            if origin is not None and type(None) in get_args(ann):
                non_none = [a for a in get_args(ann) if a is not type(None)]
                ann = non_none[0] if len(non_none) == 1 else None
                origin = get_origin(ann) if ann is not None else None
            # Then unwrap List / Tuple / Set / Sequence
            if origin in (list, tuple, set, Sequence):
                args = get_args(ann)
                ann = args[0] if args else None
            cur = ann if (isinstance(ann, type) and issubclass(ann, BaseModel)) else None
        else:
            return None
    return cur if (isinstance(cur, type) and issubclass(cur, BaseModel)) else None


def _resolve_raw_node(raw_data: Any, loc: Tuple[Any, ...]) -> Any:
    cur = raw_data
    for part in loc:
        if isinstance(part, int) and isinstance(cur, list) and 0 <= part < len(cur):
            cur = cur[part]
        elif isinstance(part, str) and isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _format_loc(loc: Tuple[Any, ...]) -> str:
    if not loc:
        return "root"
    out = ""
    for part in loc:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out = f"{out}.{part}" if out else str(part)
    return out


def format_validation_error(
    exc: Exception,
    *,
    raw_data: Any = None,
    root_model: Optional[Type[BaseModel]] = None,
    max_groups: int = 6,
    max_chars: int = 800,
) -> str:
    """Compress Pydantic ValidationError into concise, LLM-actionable diagnostics."""
    if not isinstance(exc, ValidationError):
        return str(exc).strip()[:max_chars]

    missing_by_parent: Dict[Tuple[Any, ...], List[str]] = {}
    other_errors: List[str] = []

    for err in exc.errors():
        loc = tuple(err.get("loc") or ())
        etype = str(err.get("type") or "")
        msg = str(err.get("msg") or "invalid value")
        if etype == "missing" and loc:
            missing_by_parent.setdefault(loc[:-1], []).append(str(loc[-1]))
        else:
            other_errors.append(f"- {_format_loc(loc)}: {msg}")

    lines: List[str] = []
    for parent_loc, missing_fields in list(missing_by_parent.items())[:max_groups]:
        parent_str = _format_loc(parent_loc)
        uniq_missing = list(dict.fromkeys(missing_fields))
        hint = f"- {parent_str}: 缺少必填字段 [{', '.join(uniq_missing)}]"
        sub_cls = _resolve_submodel(root_model, parent_loc)
        raw_node = _resolve_raw_node(raw_data, parent_loc)
        if sub_cls is not None and isinstance(raw_node, dict):
            expected = set(sub_cls.model_fields.keys())
            unknown = sorted(set(raw_node.keys()) - expected)[:4]
            if unknown:
                hint += f"（检测到未定义字段: {', '.join(unknown)}，请改用上述 Schema 字段名）"
        lines.append(hint)

    rem = max(1, max_groups - len(lines))
    lines.extend(other_errors[:rem])
    omitted = max(0, len(missing_by_parent) - max_groups) + max(0, len(other_errors) - rem)
    if omitted > 0:
        lines.append(f"- ...（其余 {omitted} 处同类校验错误已省略，共 {len(exc.errors())} 项）")

    text = "\n".join(lines) if lines else str(exc).splitlines()[0]
    return text[:max_chars]


@dataclass
class PartialListParseResult(Generic[T]):
    valid_items: List[T] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    invalid_count: int = 0

    @property
    def has_errors(self) -> bool:
        return self.invalid_count > 0


def parse_model_list_resilient(
    raw_items: Sequence[Any],
    model_cls: Type[T],
    *,
    field_name: str,
    max_errors: int = 5,
) -> PartialListParseResult[T]:
    res: PartialListParseResult[T] = PartialListParseResult()
    for idx, item in enumerate(raw_items):
        if isinstance(item, model_cls):
            res.valid_items.append(item)
            continue
        try:
            res.valid_items.append(model_cls.model_validate(item))
        except (ValidationError, TypeError, ValueError) as exc:
            res.invalid_count += 1
            if len(res.errors) < max_errors:
                detail = format_validation_error(
                    exc, raw_data=item, root_model=model_cls, max_groups=2, max_chars=220
                ).replace("\n", "; ")
                res.errors.append(f"{field_name}[{idx}]: {detail}")
    return res
