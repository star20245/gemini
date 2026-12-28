"""Tier-1 deterministic Critic gate for Fact IR + 0-LLM conservation gate for RenderSrsTask + Stage-2 test case gate."""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from pydantic import BaseModel, Field

from ..entities import CRITIC_GATE_VERSION, CodeAnchor, FeatureAsset, FeatureFactIR, SrsRenderOutput
from ..languages import BACKEND_LINE_REF_PATTERN
from ..tasks import AnalyzePayload, TaskAction
from ..workspace import BackendSlice
from .ledger import SourceLedger

IMPLICIT_DIALOG_BUTTONS: frozenset[str] = frozenset({"确定", "确认", "取消", "关闭", "知道了", "我知道了"})
VALID_SCENE_TYPES: frozenset[str] = frozenset({"LIST", "FORM", "CUSTOM_PAGE", "BACKGROUND"})
MAX_ACTIVE_UI_BUTTONS: int = 80
WRITE_ENDPOINT_STEMS: frozenset[str] = frozenset({
    "save", "create", "add", "update", "edit", "delete", "remove", "submit",
    "publish", "approve", "reject", "export", "import", "upload", "login",
})

PSEUDO_INPUT_RE = re.compile(
    r"(?:将|把|设置|输入)\s*(?:变量|字段|属性)?\s*(?:width|height|show|loading|isLoading|spinning|visible|dialogVisible|modalVisible|drawerVisible|collapsed|activeTab|isEdit)\s*(?:设置为|设为|改为|=|为)\s*(?:\d+|true|false|null|空)",
    re.I,
)
HALLUCINATED_ENUM_RE = re.compile(r"(?:如|例如|包括|可选值|枚举值|选项)\s*[：:]\s*[^，。；\n]{2,}")
INTERNAL_JARGON_RE = re.compile(
    r"(?:兄弟任务|本轮展示|源码切片|当前切片|本切片|该切片|切片未体现|切片未包含|切片边界|"
    r"切片中未体现|切片中未包含|所示前后端代码|所示代码中|AnalyzeTask|ReduceTask|RenderSrsTask|TestCaseTask)"
)
GENERIC_ACTOR_HINTS = (
    "已登录用户", "登录用户", "匿名", "免登录", "访客", "所有用户", "普通用户",
    "权限管理动态配置", "访问权限", "系统", "定时任务", "后台任务", "调用方", "外部应用", "第三方",
)

_GLOBAL_QUANT_RE = re.compile(r"(所有|全部|任何|统一)")
_GLOBAL_DOMAIN_RE = re.compile(r"(接口|API|请求|页面|模块|操作|用户|角色)", re.I)
_CLAUSE_SPLIT_RE = re.compile(r"[。；;]|(?<!\d)\.(?!\d)(?=[A-Za-z\u4e00-\u9fff\s])")
_NUMBER_RE = re.compile(r"\b\d+\b")
_CONST_NAME_RE = re.compile(r"\b[A-Z][A-Z0-9_]{2,}\b")
_CONST_BLACKLIST = frozenset({
    "GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS", "UTF_8", "UTF8",
    "TRUE", "FALSE", "NULL", "NONE", "SELECT", "INSERT", "UPDATE", "FROM", "WHERE",
    "AND", "OR", "NOT", "HTTP", "HTTPS", "JSON", "XML", "SQL", "DTO", "VO", "DAO", "API",
})
_PAREN_SUFFIX_RE = re.compile(r"[（(][^（）()]*[）)]$")
_PLACEHOLDERS = frozenset({"-", "--", "---", "—", "n/a", "na", "null", "none", "暂无", "待补充"})
_BR_REF_RE = re.compile(r"\bBR_[A-Za-z0-9_]+\b", re.IGNORECASE)


class CriticFinding(BaseModel):
    code: str
    severity: str = "ISSUE"  # ISSUE | WARNING
    stage: str = "STAGE1_FACT"  # STAGE1_FACT | STAGE2_RENDER_SRS | STAGE2_CASES
    message: str


class CriticReport(BaseModel):
    gate_version: str = CRITIC_GATE_VERSION
    passed: bool = True
    issues: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    findings: List[CriticFinding] = Field(default_factory=list)
    grounding_score: float = 1.0
    rule_lint_summary: Dict[str, Any] = Field(default_factory=dict)

    def merge(self, extra: Sequence[CriticFinding]) -> None:
        existing_keys = {(f.code, f.severity, f.stage, f.message) for f in self.findings}
        added_issues = 0
        for f in extra:
            key = (f.code, f.severity, f.stage, f.message)
            if key in existing_keys:
                continue
            existing_keys.add(key)
            self.findings.append(f)
            if f.severity == "ISSUE":
                if f.message not in self.issues:
                    self.issues.append(f.message)
                self.passed = False
                added_issues += 1
            elif f.message not in self.warnings:
                self.warnings.append(f.message)
        if added_issues > 0:
            self.grounding_score = round(max(0.0, self.grounding_score - 0.15 * added_issues), 4)


def run_rule_lint(fact_ir: FeatureFactIR, ledger: SourceLedger) -> Tuple[List[CriticFinding], Dict[str, Any]]:
    """Three language-agnostic alignment lint checks (always WARNING, never hard block)."""
    findings: List[CriticFinding] = []
    by_code: Dict[str, List[str]] = {}

    def _warn(code: str, rid: str, msg: str) -> None:
        by_code.setdefault(code, []).append(rid)
        findings.append(CriticFinding(code=code, severity="WARNING", stage="STAGE1_FACT", message=msg))

    for idx, rule in enumerate(fact_ir.business_rules, 1):
        rid = (rule.rule_id or f"BR_{idx:03d}").strip()
        desc = (rule.description or "").strip()
        if not desc:
            continue
        refs = [r for r in CodeAnchor.references(rule.code_anchor or "") if r.file and r.grounding != "inferred"]
        if not refs and rule.anchor and rule.anchor.file and rule.anchor.grounding != "inferred":
            refs = [rule.anchor]

        if "【契约推演】" not in desc and len(refs) <= 1 and _GLOBAL_QUANT_RE.search(desc) and _GLOBAL_DOMAIN_RE.search(desc):
            _warn("RULE_LINT_GLOBAL_CLAIM", rid, f"[RULE_LINT_GLOBAL_CLAIM] 规则 {rid} 含全量泛化断言但仅关联 {len(refs)} 个锚点，请核实作用域。")

        clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(desc) if c and c.strip()]
        if len(clauses) >= 3 and len(refs) <= 1:
            _warn("RULE_LINT_COMPOUND_SINGLE_ANCHOR", rid, f"[RULE_LINT_COMPOUND_SINGLE_ANCHOR] 规则 {rid} 含 {len(clauses)} 个子句但仅 1 个锚点，建议拆分或补齐多段锚点。")

        if _NUMBER_RE.search(desc) and refs and ledger.on_disk:
            for ref in refs[:2]:
                ex = ledger.extract_excerpt(ref, radius=4, max_lines=30, expand_enclosing=False) or ""
                consts = [c for c in _CONST_NAME_RE.findall(ex) if c not in _CONST_BLACKLIST]
                if not consts:
                    continue
                f_path = ledger.match(ref.file)
                lines = ledger.read_lines(f_path) if f_path else None
                if not lines:
                    continue
                s_ln, e_ln = ref.line_start or 1, ref.line_end or (ref.line_start or 1)
                for cname in consts[:3]:
                    pat = re.compile(rf"\b(?:final\s+|const\s+|let\s+|var\s+)?{re.escape(cname)}\s*=")
                    hit_ln = next((i for i, ln in enumerate(lines, 1) if pat.search(ln)), None)
                    if hit_ln is not None and not (s_ln - 2 <= hit_ln <= e_ln + 2):
                        _warn("RULE_LINT_MISSING_CONST_DEF", rid, f"[RULE_LINT_MISSING_CONST_DEF] 规则 {rid} 引用常量 {cname}（定义于 {ref.file}:{hit_ln}），当前锚点未覆盖其定义行。")
                        break

    return findings, {"total_warnings": len(findings), "by_code": {k: {"count": len(v), "rule_ids": v} for k, v in by_code.items()}}


def _norm_btn(txt: str) -> str:
    return re.sub(r"\s+", "", (txt or "").strip()).lower()


def _btn_matches(expected: str, actual_norms: Sequence[str]) -> bool:
    en = _norm_btn(expected)
    if not en:
        return True
    en_stem = _PAREN_SUFFIX_RE.sub("", en).strip()
    parts = [p for p in en.split("/") if p]
    for an in actual_norms:
        if en == an or en in an:
            return True
        an_stem = _PAREN_SUFFIX_RE.sub("", an).strip()
        if en_stem and an_stem and (en_stem == an_stem or en_stem in an_stem):
            return True
        if len(parts) >= 2 and (all(p in an for p in parts) or any(an == p for p in parts)):
            return True
    return False


def _filter_unconditional_active_actions(actions: Sequence[TaskAction]) -> List[TaskAction]:
    required: List[TaskAction] = []
    seen: Set[str] = set()
    for a in actions:
        if a.status != "active" or not a.name or "{{" in a.name or "}}" in a.name or a.trigger_condition:
            continue
        rn = _norm_btn(a.name)
        if not rn or rn in IMPLICIT_DIALOG_BUTTONS or rn in seen:
            continue
        seen.add(rn)
        required.append(a)
    return required if (0 < len(required) <= MAX_ACTIVE_UI_BUTTONS) else []


def find_missing_ui_actions(fact_ir: FeatureFactIR, actions: Sequence[TaskAction]) -> List[TaskAction]:
    """Return statically confirmed unconditional active `TaskAction` items missing from `fact_ir.fact_scopes`."""
    required = _filter_unconditional_active_actions(actions)
    if not required:
        return []
    output_norms = [_norm_btn(b.name) for sc in fact_ir.fact_scopes for b in (sc.buttons or []) if (b.name or "").strip()]
    return [a for a in required if not _btn_matches(a.name, output_norms)]


def check_missing_ui_buttons(fact_ir: FeatureFactIR, actions: Sequence[TaskAction]) -> List[CriticFinding]:
    """Enforce coverage of statically confirmed unconditional active `TaskAction` items on `FeatureFactIR`."""
    missing = find_missing_ui_actions(fact_ir, actions)
    if not missing:
        return []

    def _fmt(a: TaskAction) -> str:
        loc = f"{a.file}:{a.line}" if (a.file and a.line) else ""
        ctx_parts = [p for p in (a.position, loc) if p]
        return f"「{a.name}」({' | '.join(ctx_parts)})" if ctx_parts else f"「{a.name}」"

    desc = "、".join(_fmt(a) for a in missing[:8])
    return [CriticFinding(
        code="MISSING_UI_BUTTON",
        message=f"源码可见操作按钮遗漏，未出现在任何 `fact_scopes` 的 `buttons` 表中: {desc}。请按源码文案补齐至对应 `fact_scopes[].buttons`。",
    )]


def collect_required_render_buttons(
    fact_ir: FeatureFactIR,
    mandatory_actions: Sequence[TaskAction] = (),
) -> List[str]:
    """Build deterministic deduplicated button list that `RenderSrsTask` must conserve verbatim."""
    ordered: List[str] = []
    seen: Set[str] = set()
    for sc in fact_ir.fact_scopes:
        for b in sc.buttons or ():
            name = (b.name or "").strip()
            nk = _norm_btn(name)
            if name and nk and nk not in seen:
                seen.add(nk)
                ordered.append(name)
    for act in _filter_unconditional_active_actions(mandatory_actions):
        nk = _norm_btn(act.name)
        if nk not in seen:
            seen.add(nk)
            ordered.append(act.name.strip())
    return ordered


def verify_rendered_srs(
    rendered: SrsRenderOutput,
    fact_ir: FeatureFactIR,
    *,
    mandatory_actions: Sequence[TaskAction] = (),
) -> List[CriticFinding]:
    """0-LLM 5-rule conservation gate for `RenderSrsTask` (buttons, BR_xxx, scene_type, jargon, structural hygiene)."""
    findings: List[CriticFinding] = []
    stage = "STAGE2_RENDER_SRS"

    if not rendered.sub_use_cases and (fact_ir.fact_scopes or fact_ir.business_rules):
        findings.append(CriticFinding(code="RENDER_EMPTY_USE_CASES", stage=stage, message="渲染后的 sub_use_cases 为空，必须输出完整的功能用例。"))
        return findings

    # 1. Structural hygiene & scene_type validity
    rendered_scene_types: Set[str] = set()
    for uc in rendered.sub_use_cases:
        st = (uc.scene_type or "").strip().upper()
        if st not in VALID_SCENE_TYPES:
            findings.append(CriticFinding(
                code="RENDER_INVALID_SCENE_TYPE",
                stage=stage,
                message=f"子用例 `{uc.use_case_name}` 的 `scene_type={uc.scene_type!r}` 非法，仅允许 LIST | FORM | CUSTOM_PAGE | BACKGROUND。",
            ))
        else:
            rendered_scene_types.add(st)

        for fname, fval in (("description(描述)", uc.description), ("post_condition(后置条件)", uc.post_condition), ("actors(参与者)", uc.actors)):
            if (fval or "").strip().lower() in _PLACEHOLDERS:
                findings.append(CriticFinding(
                    code="RENDER_EMPTY_FIELD",
                    stage=stage,
                    message=f"子用例 `{uc.use_case_name}` 的 `{fname}` 为无效占位符 `{fval!r}`，请补全真实业务语义。",
                ))

        if (
            uc.flow_steps
            and st != "BACKGROUND"
            and not (uc.buttons or uc.form_fields or uc.list_columns or uc.page_elements or (uc.case_business_rules or "").strip())
        ):
            findings.append(CriticFinding(
                code="RENDER_EMPTY_STRUCTURE",
                stage=stage,
                message=f"子用例 `{uc.use_case_name}` 缺失结构化详情（`buttons` / `case_business_rules` / `page_elements` / `form_fields` / `list_columns` 全为空）。",
            ))

    # 2. scene_type non-degradation (e.g., LIST must never silently degrade to FORM)
    ir_scene_types = {
        (sc.scene_type or "").strip().upper()
        for sc in fact_ir.fact_scopes
        if (sc.scene_type or "").strip().upper() in VALID_SCENE_TYPES
    }
    for protected_st in ("LIST", "BACKGROUND", "CUSTOM_PAGE"):
        if protected_st in ir_scene_types and protected_st not in rendered_scene_types:
            findings.append(CriticFinding(
                code="RENDER_SCENE_TYPE_DEGRADED",
                stage=stage,
                message=f"Fact IR 包含 `{protected_st}` 场景，但渲染结果缺少 `{protected_st}` 类型子用例（禁止退化为默认 `FORM`）。",
            ))

    # 3. 100% UI button conservation
    required_buttons = collect_required_render_buttons(fact_ir, mandatory_actions)
    if required_buttons:
        out_norms = [_norm_btn(b.name) for uc in rendered.sub_use_cases for b in (uc.buttons or []) if (b.name or "").strip()]
        missing = [btn for btn in required_buttons if not _btn_matches(btn, out_norms)]
        if missing:
            findings.append(CriticFinding(
                code="RENDER_MISSING_BUTTON",
                stage=stage,
                message=f"渲染正文遗漏或改写了 Fact IR 中的业务按钮: {'、'.join(f'「{b}」' for b in missing[:8])}。请按原样名称补回对应子用例的 `buttons` 表。",
            ))

    # 4. Zero hallucinated BR_xxx citations
    body_blob = "\n".join([rendered.summary or "", json.dumps([u.model_dump() for u in rendered.sub_use_cases], ensure_ascii=False)])
    valid_br_ids = {(r.rule_id or "").strip().upper() for r in fact_ir.business_rules if (r.rule_id or "").strip()}
    cited_brs = list(dict.fromkeys(m.upper() for m in _BR_REF_RE.findall(body_blob)))
    invalid_brs = [rid for rid in cited_brs if rid not in valid_br_ids]
    if invalid_brs:
        findings.append(CriticFinding(
            code="RENDER_INVALID_BR_REF",
            stage=stage,
            message=f"渲染正文引用了 Fact IR 中不存在的规则编号: {', '.join(invalid_brs[:8])}。",
        ))

    # 5. Zero internal scheduling jargon
    jargon_hits = list(dict.fromkeys(INTERNAL_JARGON_RE.findall(body_blob)))
    if jargon_hits:
        findings.append(CriticFinding(
            code="RENDER_INTERNAL_JARGON",
            stage=stage,
            message=f"渲染正文包含内部任务调度词: {', '.join(jargon_hits[:6])}。请改写为面向产品与业务的自然表述。",
        ))

    return findings


def verify_test_cases(asset: FeatureAsset) -> List[CriticFinding]:
    """Strictly read-only Stage-2 test case gate returning STAGE2_CASES ISSUE findings."""
    findings: List[CriticFinding] = []
    if not asset.test_cases:
        findings.append(CriticFinding(code="EMPTY_CASES", stage="STAGE2_CASES", message="test_cases 为空，full 模式下必须输出端到端测试用例。"))
        return findings
    rule_ids = {(r.rule_id or "").strip().upper() for r in asset.business_rules if (r.rule_id or "").strip()}
    for tc in asset.test_cases:
        if PSEUDO_INPUT_RE.search(tc.input_and_steps or ""):
            findings.append(CriticFinding(code="PSEUDO_UI_INPUT", stage="STAGE2_CASES", message=f"用例 {tc.case_id} 将内部 UI/Loading 状态变量当作用户输入项。"))
        unknown_refs = [r for r in (tc.related_rules or []) if r and r.strip().upper() not in rule_ids]
        if rule_ids and unknown_refs:
            findings.append(CriticFinding(code="INVALID_RULE_REF", stage="STAGE2_CASES", message=f"用例 {tc.case_id} 引用了不存在的规则编号: {', '.join(unknown_refs)}。"))
    return findings


def verify_fact_ir(
    fact_ir: FeatureFactIR,
    ledger: SourceLedger,
    *,
    payload: Optional[AnalyzePayload] = None,
    slices: Sequence[BackendSlice] = (),
    unresolved_dict_codes: Sequence[str] = (),
    known_roles: Sequence[str] = (),
    source_corpus: str = "",
) -> CriticReport:
    """Run deterministic Tier-1 grounding, contract, and anti-hallucination checks against pure v5 `FeatureFactIR`."""
    findings: List[CriticFinding] = []

    # 1. Core non-empty & structural checks
    if not fact_ir.fact_scopes and not fact_ir.business_rules:
        findings.append(CriticFinding(code="EMPTY_CORE", message="既未提取到 fact_scopes 也未提取到 business_rules。"))
    if not fact_ir.business_rules:
        findings.append(CriticFinding(code="EMPTY_RULES", message="business_rules 为空，必须提炼可实证的业务规则。"))

    for sc in fact_ir.fact_scopes:
        st = (sc.scene_type or "").strip().upper()
        if st not in VALID_SCENE_TYPES:
            findings.append(CriticFinding(
                code="INVALID_SCENE_TYPE",
                message=f"事实场景 `{sc.scope_name}` 的 `scene_type={sc.scene_type!r}` 非法，仅允许 LIST | FORM | CUSTOM_PAGE | BACKGROUND。",
            ))
        if (sc.actors or "").strip().lower() in _PLACEHOLDERS:
            findings.append(CriticFinding(
                code="EMPTY_FACT_SCOPE_FIELD",
                message=f"事实场景 `{sc.scope_name}` 的 `actors(参与者)` 为无效占位符 `{sc.actors!r}`，请补全真实语义。",
            ))
        if (
            sc.summary_steps
            and st != "BACKGROUND"
            and not (sc.buttons or sc.form_fields or sc.list_columns or sc.page_elements or (sc.fact_notes or "").strip())
        ):
            findings.append(CriticFinding(
                code="EMPTY_FACT_SCOPE_STRUCTURE",
                message=f"事实场景 `{sc.scope_name}` 缺失结构化详情（`buttons` / `fact_notes` / `page_elements` / `form_fields` / `list_columns` 全为空）。",
            ))

    # 1b. Zero internal scheduling jargon in Fact IR contracts/rules/notes (protects Appendices A/B)
    jargon_texts = [
        fact_ir.summary or "",
        *(c.purpose or "" for c in fact_ir.api_contracts),
        *(c.error_handling or "" for c in fact_ir.api_contracts),
        *(r.description or "" for r in fact_ir.business_rules),
        *(sc.fact_notes or "" for sc in fact_ir.fact_scopes),
    ]
    ir_jargon = list(dict.fromkeys(INTERNAL_JARGON_RE.findall("\n".join(jargon_texts))))
    if ir_jargon:
        findings.append(CriticFinding(
            code="INTERNAL_JARGON_LEAK",
            message=f"Fact IR（接口用途/规则/备注）包含内部任务调度词: {', '.join(ir_jargon[:6])}。请改写为纯业务客观事实。",
        ))

    # 2. Source anchor grounding & line-span verification
    total_rules = len(fact_ir.business_rules)
    grounded_count = 0
    for idx, rule in enumerate(fact_ir.business_rules, 1):
        rid = (rule.rule_id or f"BR_{idx:03d}").strip()
        raw_ca = (rule.code_anchor or "").strip()
        refs = CodeAnchor.references(raw_ca)
        is_inferred = ("契约推演" in raw_ca) or (rule.anchor is not None and rule.anchor.grounding == "inferred")
        if is_inferred and not refs:
            grounded_count += 1
            continue
        if not refs:
            findings.append(CriticFinding(code="MISSING_SOURCE_ANCHOR", message=f"规则 {rid} 缺少有效的代码锚点 (code_anchor={raw_ca!r})。"))
            continue

        all_ok = True
        for ref in refs:
            matched = ledger.match(ref.file)
            if matched is None:
                all_ok = False
                findings.append(CriticFinding(code="UNOBSERVED_ANCHOR", message=f"规则 {rid} 引用的文件 `{ref.file}` 不在本轮已观察源码中，严禁伪造锚点。"))
                continue
            lines = ledger.read_lines(matched) if ledger.on_disk else None
            if ref.line_start is not None:
                end_ln = ref.line_end if ref.line_end is not None else ref.line_start
                if ref.line_start < 1 or end_ln < ref.line_start:
                    all_ok = False
                    findings.append(CriticFinding(code="ANCHOR_LINE_OUT_OF_RANGE", message=f"规则 {rid} 锚点 `{ref.format_str()}` 行号区间非法（起始行 {ref.line_start}，结束行 {end_ln}）。"))
                    continue
                if lines is not None and end_ln > len(lines):
                    all_ok = False
                    findings.append(CriticFinding(code="ANCHOR_LINE_OUT_OF_RANGE", message=f"规则 {rid} 锚点 `{ref.format_str()}` 行号超出文件总行数 ({len(lines)})。"))
                    continue
                obs_ok, obs_spans = ledger.is_range_observed(matched, ref.line_start, end_ln)
                if not obs_ok:
                    all_ok = False
                    spans_txt = ", ".join(f"L{s}-{e}" for s, e in (obs_spans or [])) or "无"
                    findings.append(CriticFinding(code="ANCHOR_LINE_UNOBSERVED", message=f"规则 {rid} 锚点 `{ref.format_str()}` 未被本轮读取过（已读区间: {spans_txt}），请先调 `read_code_lines` 核实。"))
                    continue
            sym = (ref.symbol or "").strip()
            if sym and lines is not None:
                base_sym = sym.split(".")[-1].split("#")[-1].strip()
                if base_sym:
                    sym_pat = re.compile(rf"(?<![\w$]){re.escape(base_sym)}(?![\w$])")
                    if ref.line_start is not None:
                        end_ln = ref.line_end if ref.line_end is not None else ref.line_start
                        haystack = "\n".join(lines[max(0, ref.line_start - 4): min(len(lines), end_ln + 3)])
                    else:
                        haystack = "\n".join(lines)
                    if not sym_pat.search(haystack):
                        all_ok = False
                        findings.append(CriticFinding(code="ANCHOR_SYMBOL_NOT_FOUND", message=f"规则 {rid} 锚点符号 `{sym}` 未在 `{matched.name}` 对应源码区间中出现。"))
        if all_ok:
            grounded_count += 1

    # 3. External backend honesty (unmatched backend must not forge backend line anchors)
    if slices and not any(s.matched for s in slices):
        for rule in fact_ir.business_rules:
            if rule.tier == "BACKEND_SERVICE" and re.search(BACKEND_LINE_REF_PATTERN, rule.code_anchor or ""):
                if not any(ledger.match(r.file) is not None for r in CodeAnchor.references(rule.code_anchor or "")):
                    findings.append(CriticFinding(code="FORGED_EXTERNAL_BACKEND_ANCHOR", message=f"外部未命中后端接口的规则 {rule.rule_id} 伪造了后端行号锚点 `{rule.code_anchor}`。"))

    # 4. Unresolved dictionary hallucination guard (WARNING)
    if unresolved_dict_codes:
        warned_dict_keys: Set[Tuple[str, str]] = set()
        for sc in fact_ir.fact_scopes:
            for fld in sc.form_fields:
                fld_txt = f"{fld.dict_code} {fld.business_rule}".strip()
                for code in unresolved_dict_codes:
                    if (fld.dict_code == code or code in fld_txt) and HALLUCINATED_ENUM_RE.search(fld.business_rule or ""):
                        k = (code, f"field:{sc.scope_name}:{fld.label}")
                        if k not in warned_dict_keys:
                            warned_dict_keys.add(k)
                            findings.append(CriticFinding(code="UNRESOLVED_DICT_ENUM_HINT", severity="WARNING", message=f"表单字段 `{fld.label}` 引用的字典 `{code}` 未解析，请确认未臆造其枚举选项值。"))
        for idx, r in enumerate(fact_ir.business_rules, 1):
            rid = (r.rule_id or f"BR_{idx:03d}").strip()
            desc = r.description or ""
            for code in unresolved_dict_codes:
                if code in desc and HALLUCINATED_ENUM_RE.search(desc):
                    k = (code, f"rule:{rid}")
                    if k not in warned_dict_keys:
                        warned_dict_keys.add(k)
                        findings.append(CriticFinding(code="UNRESOLVED_DICT_ENUM_HINT", severity="WARNING", message=f"规则 {rid} 引用的字典 `{code}` 未解析，请确认未臆造其枚举选项值。"))

    # 5. Actor grounding (WARNING, zero-hardcoding reverse corpus check including tool-read corpus)
    corpus_lower = (ledger.get_source_corpus() or source_corpus or "").lower()
    known_roles_lower = [r.strip().lower() for r in known_roles if r and r.strip()]
    for sc in fact_ir.fact_scopes:
        act = (sc.actors or "").strip()
        if not act or act.lower() in _PLACEHOLDERS:
            continue
        cleaned = re.sub(r"[（(][^（）()]*[）)]", " ", act)
        for tok in (t.strip() for t in re.split(r"[,，、/|；;\s]+", cleaned) if t.strip()):
            if any(h in tok for h in GENERIC_ACTOR_HINTS):
                continue
            tl = tok.lower()
            if any(kr in tl or tl in kr for kr in known_roles_lower) or (tl and tl in corpus_lower):
                continue
            findings.append(CriticFinding(code="UNVERIFIED_ACTOR", severity="WARNING", message=f"事实场景 `{sc.scope_name}` 提及角色 `{tok}` 未在实证角色快照或本轮源码中出现。"))
            break

    # 6. Write targets coverage & deterministic UI button grounding directly from AnalyzePayload
    if payload is not None:
        if payload.targets and fact_ir.api_contracts:
            covered_eps = {" ".join(c.endpoint.split()).lower() for c in fact_ir.api_contracts}
            for tgt in payload.targets:
                stem = (tgt.path or "").strip("/").split("/")[-1].split(".")[0].lower()
                if (tgt.is_write or stem in WRITE_ENDPOINT_STEMS) and not any(tgt.path.lower() in ep for ep in covered_eps):
                    findings.append(CriticFinding(code="MISSING_WRITE_ENDPOINT", severity="WARNING", message=f"关键写操作接口 `{tgt.display_endpoint}` 未出现在 api_contracts 中。"))

        mandatory_actions = [a for a in payload.mandatory_actions if a.status == "active" and a.name]
        commented_actions = [a for a in payload.commented_actions if a.name]
        if mandatory_actions or commented_actions:
            output_btn_names = [(b.name or "").strip() for sc in fact_ir.fact_scopes for b in (sc.buttons or []) if (b.name or "").strip()]
            output_norms = [_norm_btn(n) for n in output_btn_names]
            active_norms = [_norm_btn(a.name) for a in mandatory_actions]

            for ca in commented_actions:
                cn = _norm_btn(ca.name)
                if not cn or any(cn == an or cn in an for an in active_norms):
                    continue
                hit = next((raw for raw, rn in zip(output_btn_names, output_norms) if rn == cn or (len(cn) >= 2 and cn in rn)), None)
                if hit:
                    findings.append(CriticFinding(
                        code="COMMENTED_BUTTON_LISTED",
                        message=f"操作按钮 `{hit}` 对应源码 `{ca.file}:{ca.line}` 中已被注释隐藏的按钮，请从 `buttons` 表中移除（如需说明可写入备注）。",
                    ))

            if mandatory_actions:
                findings.extend(check_missing_ui_buttons(fact_ir, mandatory_actions))

            if mandatory_actions and output_btn_names:
                unverified = [
                    raw for raw, rn in zip(output_btn_names, output_norms)
                    if rn not in IMPLICIT_DIALOG_BUTTONS and not any(_btn_matches(a.name, [rn]) for a in mandatory_actions)
                ]
                if unverified:
                    dedup_unv = list(dict.fromkeys(unverified))
                    findings.append(CriticFinding(
                        code="UNVERIFIED_UI_BUTTON",
                        severity="WARNING",
                        message=f"以下 `buttons` 条目未在静态提取的活跃模板按钮清单中命中，请确认非脚本残留孤儿方法或文案改写: {', '.join(dedup_unv[:6])}。",
                    ))

    # 7. Language-agnostic rule lint
    lint_findings, lint_summary = run_rule_lint(fact_ir, ledger)
    findings.extend(lint_findings)

    issues = [f.message for f in findings if f.severity == "ISSUE"]
    warnings = [f.message for f in findings if f.severity == "WARNING"]
    score = round(grounded_count / total_rules, 4) if total_rules > 0 else (1.0 if not issues else 0.0)
    return CriticReport(
        passed=len(issues) == 0,
        issues=issues,
        warnings=warnings,
        findings=findings,
        grounding_score=score,
        rule_lint_summary=lint_summary,
    )
