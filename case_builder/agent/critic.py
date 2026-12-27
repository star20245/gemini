"""Tier-1 deterministic Critic gate + 3 language-agnostic rule-alignment lint checks."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from pydantic import BaseModel, Field

from ..entities import CRITIC_GATE_VERSION, CodeAnchor, FeatureAsset
from ..languages import BACKEND_LINE_REF_PATTERN
from ..workspace import PathNormalizer
from .ledger import SourceLedger

# SSOT shared UI/endpoint constants (formerly in legacy context/models.py)
IMPLICIT_DIALOG_BUTTONS: frozenset[str] = frozenset({"确定", "确认", "取消", "关闭", "知道了", "我知道了"})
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
GENERIC_ACTOR_HINTS = ("已登录用户", "登录用户", "匿名", "免登录", "访客", "所有用户", "普通用户", "权限管理动态配置", "访问权限", "系统", "定时任务", "后台任务", "调用方", "外部应用", "第三方")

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


def action_identity_key(act: Any) -> Tuple[str, str, str, str, str, int]:
    """Canonical deduplication key for `TaskAction` / `ActionSpec` / duck-typed action views."""
    return (
        re.sub(r"\s+", "", (getattr(act, "name", "") or "").strip()).lower(),
        (getattr(act, "container", "") or getattr(act, "position", "") or "").strip().lower(),
        (getattr(act, "api_ref", "") or "").strip().lower(),
        (getattr(act, "widget_tag", "") or "").strip().lower(),
        (getattr(act, "source_file", "") or getattr(act, "file", "") or "").replace("\\", "/").strip().lower(),
        int(getattr(act, "source_line", 0) or getattr(act, "line", 0) or 0),
    )


class CriticFinding(BaseModel):
    code: str
    severity: str = "ISSUE"  # ISSUE | WARNING
    stage: str = "STAGE1_SRS"  # STAGE1_SRS | STAGE2_CASES
    message: str


class CriticReport(BaseModel):
    gate_version: str = CRITIC_GATE_VERSION
    passed: bool = True
    issues: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    findings: List[CriticFinding] = Field(default_factory=list)
    grounding_score: float = 1.0
    rule_lint_summary: Dict[str, Any] = Field(default_factory=dict)

    def merge(self, extra: List[CriticFinding]) -> None:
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
            else:
                if f.message not in self.warnings:
                    self.warnings.append(f.message)
        if added_issues > 0:
            self.grounding_score = round(max(0.0, self.grounding_score - 0.15 * added_issues), 4)


def run_rule_lint(asset: FeatureAsset, ledger: SourceLedger) -> Tuple[List[CriticFinding], Dict[str, Any]]:
    """Three language-agnostic alignment lint checks (always WARNING, never hard block)."""
    findings: List[CriticFinding] = []
    by_code: Dict[str, List[str]] = {}

    def _warn(code: str, rid: str, msg: str) -> None:
        by_code.setdefault(code, []).append(rid)
        findings.append(CriticFinding(code=code, severity="WARNING", stage="STAGE1_SRS", message=msg))

    for idx, rule in enumerate(asset.business_rules, 1):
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


_PAREN_SUFFIX_RE = re.compile(r"[（(][^（）()]*[）)]$")
_ROUTE_NORMALIZER = PathNormalizer()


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
        if len(parts) >= 2 and all(p in an for p in parts):
            return True
        if len(parts) >= 2 and any(an == p for p in parts):
            return True
    return False


def find_missing_ui_actions(
    asset: FeatureAsset,
    scope: Any,
    *,
    actions: Optional[Sequence[Any]] = None,
) -> List[Any]:
    """Return statically confirmed unconditional business action items missing from asset buttons."""
    ui_rules = getattr(scope, "ui_rules", None)
    src_actions = (getattr(ui_rules, "actions", None) or ()) if actions is None else actions
    active_actions = [a for a in (src_actions or []) if getattr(a, "status", "active") == "active" and (getattr(a, "name", "") or "").strip()]
    if not active_actions:
        return []
    required_btns: List[Any] = []
    seen_req: Set[str] = set()
    for a in active_actions:
        if "{{" in a.name or "}}" in a.name or getattr(a, "trigger_condition", ""):
            continue
        rn = _norm_btn(a.name)
        if not rn or rn in IMPLICIT_DIALOG_BUTTONS or rn in seen_req:
            continue
        seen_req.add(rn)
        required_btns.append(a)
    if not (0 < len(required_btns) <= MAX_ACTIVE_UI_BUTTONS):
        return []
    output_norms = [
        _norm_btn(b.name)
        for uc in asset.sub_use_cases
        for b in (uc.buttons or [])
        if (b.name or "").strip()
    ]
    return [a for a in required_btns if not _btn_matches(a.name, output_norms)]


def check_missing_ui_buttons(
    asset: FeatureAsset,
    scope: Any,
    *,
    actions: Optional[Sequence[Any]] = None,
) -> List[CriticFinding]:
    """Enforce coverage of statically confirmed unconditional business UI buttons."""
    missing_btns = find_missing_ui_actions(asset, scope, actions=actions)
    if not missing_btns:
        return []

    def _fmt_missing(act: Any) -> str:
        sf = (getattr(act, "source_file", "") or getattr(act, "file", "") or "").strip()
        sl = int(getattr(act, "source_line", 0) or getattr(act, "line", 0) or 0)
        loc = f"{sf}:{sl}" if (sf and sl) else ""
        ctx_label = (getattr(act, "container", "") or getattr(act, "position", "") or "").strip()
        ctx_parts = [p for p in (ctx_label, loc) if p]
        return f"「{act.name.strip()}」({' | '.join(ctx_parts)})" if ctx_parts else f"「{act.name.strip()}」"

    desc = "、".join(_fmt_missing(a) for a in missing_btns[:8])
    return [CriticFinding(
        code="MISSING_UI_BUTTON",
        message=f"源码可见操作按钮遗漏，未出现在任何子用例的 `buttons` 表中: {desc}。请按源码文案补齐至对应子用例的 `buttons`。",
    )]


def verify_asset(
    asset: FeatureAsset,
    scope: Any,
    ledger: SourceLedger,
    *,
    require_test_cases: bool = True,
    is_unit_scope: Optional[bool] = None,
) -> CriticReport:
    """Run deterministic Tier-1 grounding, contract, and anti-hallucination checks."""
    eff_unit_scope = bool(getattr(scope, "is_unit_scoped", False)) if is_unit_scope is None else bool(is_unit_scope)
    findings: List[CriticFinding] = []
    anomalies = getattr(scope, "anomalies", None) or ()
    backend_slices = getattr(scope, "backend_slices", None) or ()
    unresolved_dict_codes = getattr(scope, "unresolved_dict_codes", None) or ()
    known_roles = getattr(scope, "known_roles", None) or ()
    network_calls = getattr(scope, "network_calls", None) or ()
    ui_rules = getattr(scope, "ui_rules", None)
    ui_actions = (getattr(ui_rules, "actions", None) or ()) if ui_rules is not None else ()
    has_high_anomalies = any(a.severity == "HIGH" for a in anomalies)

    # 1. Core non-empty checks
    if not asset.sub_use_cases and not asset.business_rules:
        findings.append(CriticFinding(code="EMPTY_CORE", message="既未提取到 sub_use_cases 也未提取到 business_rules。"))
    if not asset.business_rules:
        findings.append(CriticFinding(code="EMPTY_RULES", message="business_rules 为空，必须提炼可实证的业务规则。"))
    if require_test_cases and not asset.test_cases:
        findings.append(CriticFinding(code="EMPTY_CASES", stage="STAGE2_CASES", message="test_cases 为空，full 模式下必须输出端到端测试用例。"))
    _placeholders = {"-", "--", "---", "—", "n/a", "na", "null", "none", "暂无", "待补充"}
    rule_ids = {(r.rule_id or "").strip().upper() for r in asset.business_rules if (r.rule_id or "").strip()}
    for uc in asset.sub_use_cases:
        for fname, fval in (("description(描述)", uc.description), ("post_condition(后置条件)", uc.post_condition), ("actors(参与者)", uc.actors)):
            if (fval or "").strip().lower() in _placeholders:
                findings.append(CriticFinding(
                    code="EMPTY_SUB_USE_CASE_FIELD",
                    message=f"子用例 `{uc.use_case_name}` 的 `{fname}` 为无效占位符 `{fval!r}`，请基于源码补全真实语义。",
                ))
        if (
            uc.flow_steps
            and (uc.scene_type or "").strip().upper() != "BACKGROUND"
            and not uc.buttons
            and not uc.form_fields
            and not uc.list_columns
            and not uc.page_elements
            and not (uc.case_business_rules or "").strip()
        ):
            findings.append(CriticFinding(
                code="EMPTY_SUB_USE_CASE_STRUCTURE",
                message=f"子用例 `{uc.use_case_name}` 缺失结构化详情（`buttons` / `case_business_rules` / `page_elements` / `form_fields` / `list_columns` 全为空），请补全该子用例对应的操作按钮、权限及用例级规则。",
            ))
        if rule_ids:
            for st in uc.flow_steps:
                step_refs = re.findall(r"\bBR_[A-Za-z0-9_]+\b", st.business_rule or "", flags=re.IGNORECASE)
                bad_refs = [ref for ref in step_refs if ref.upper() not in rule_ids]
                if bad_refs:
                    findings.append(CriticFinding(
                        code="INVALID_STEP_RULE_REF",
                        message=f"子用例 `{uc.use_case_name}` 步骤 {st.step_no} 引用了不存在的规则编号: {', '.join(bad_refs)}。",
                    ))

    # 2. Source anchor grounding & line-span verification
    total_rules = len(asset.business_rules)
    grounded_count = 0
    inferred_count = 0
    for idx, rule in enumerate(asset.business_rules, 1):
        rid = (rule.rule_id or f"BR_{idx:03d}").strip()
        raw_ca = (rule.code_anchor or "").strip()
        refs = CodeAnchor.references(raw_ca)
        is_inferred = ("契约推演" in raw_ca) or (rule.anchor is not None and rule.anchor.grounding == "inferred")
        if is_inferred and not refs:
            inferred_count += 1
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
                        lo = max(0, ref.line_start - 4)
                        hi = min(len(lines), end_ln + 3)
                        haystack = "\n".join(lines[lo:hi])
                    else:
                        haystack = "\n".join(lines)
                    if not sym_pat.search(haystack):
                        all_ok = False
                        findings.append(CriticFinding(code="ANCHOR_SYMBOL_NOT_FOUND", message=f"规则 {rid} 锚点符号 `{sym}` 未在 `{matched.name}` 对应源码区间中出现。"))
        if all_ok:
            grounded_count += 1

    if has_high_anomalies and total_rules > 0 and inferred_count == total_rules:
        findings.append(CriticFinding(code="HIGH_ANOMALY_ALL_INFERRED", message="存在高优先级静态盲区但全部规则均为契约推演，请先调只读工具补查真实源码。"))

    # 3. External backend honesty (unmatched backend must not forge backend line anchors)
    has_matched_be = any(s.matched for s in backend_slices)
    if backend_slices and not has_matched_be:
        for rule in asset.business_rules:
            if rule.tier == "BACKEND_SERVICE" and re.search(BACKEND_LINE_REF_PATTERN, rule.code_anchor or ""):
                if not any(ledger.match(r.file) is not None for r in CodeAnchor.references(rule.code_anchor or "")):
                    findings.append(CriticFinding(code="FORGED_EXTERNAL_BACKEND_ANCHOR", message=f"外部未命中后端接口的规则 {rule.rule_id} 伪造了后端行号锚点 `{rule.code_anchor}`。"))

    # 4. Pseudo UI inputs & related_rules validity (Stage 2)
    for tc in asset.test_cases:
        if PSEUDO_INPUT_RE.search(tc.input_and_steps or ""):
            findings.append(CriticFinding(code="PSEUDO_UI_INPUT", stage="STAGE2_CASES", message=f"用例 {tc.case_id} 将内部 UI/Loading 状态变量当作用户输入项。"))
        unknown_refs = [r for r in (tc.related_rules or []) if r and r.strip().upper() not in rule_ids]
        if rule_ids and unknown_refs:
            findings.append(CriticFinding(code="INVALID_RULE_REF", stage="STAGE2_CASES", message=f"用例 {tc.case_id} 引用了不存在的规则编号: {', '.join(unknown_refs)}。"))

    # 5. Unresolved dictionary hallucination guard (WARNING, granular per field & rule)
    if unresolved_dict_codes:
        warned_dict_keys: Set[Tuple[str, str]] = set()
        for uc in asset.sub_use_cases:
            for fld in uc.form_fields:
                fld_txt = f"{fld.dict_code} {fld.business_rule}".strip()
                for code in unresolved_dict_codes:
                    if (fld.dict_code == code or code in fld_txt) and HALLUCINATED_ENUM_RE.search(fld.business_rule or ""):
                        k = (code, f"field:{uc.use_case_name}:{fld.label}")
                        if k not in warned_dict_keys:
                            warned_dict_keys.add(k)
                            findings.append(CriticFinding(code="UNRESOLVED_DICT_ENUM_HINT", severity="WARNING", message=f"表单字段 `{fld.label}` 引用的字典 `{code}` 未解析，请确认未臆造其枚举选项值。"))
        for idx, r in enumerate(asset.business_rules, 1):
            rid = (r.rule_id or f"BR_{idx:03d}").strip()
            desc = r.description or ""
            for code in unresolved_dict_codes:
                if code in desc and HALLUCINATED_ENUM_RE.search(desc):
                    k = (code, f"rule:{rid}")
                    if k not in warned_dict_keys:
                        warned_dict_keys.add(k)
                        findings.append(CriticFinding(code="UNRESOLVED_DICT_ENUM_HINT", severity="WARNING", message=f"规则 {rid} 引用的字典 `{code}` 未解析，请确认未臆造其枚举选项值。"))

    # 6. Actor grounding (WARNING, zero-hardcoding reverse corpus check including tool-read corpus)
    corpus_lower = (ledger.get_source_corpus() or getattr(scope, "source_corpus", "") or "").lower()
    known_roles_lower = [r.strip().lower() for r in known_roles if r and r.strip()]
    for uc in asset.sub_use_cases:
        act = (uc.actors or "").strip()
        if not act:
            continue
        cleaned = re.sub(r"[（(][^（）()]*[）)]", " ", act)
        tokens = [t.strip() for t in re.split(r"[,，、/|；;\s]+", cleaned) if t.strip()]
        for tok in tokens:
            if any(h in tok for h in GENERIC_ACTOR_HINTS):
                continue
            tl = tok.lower()
            if any(kr in tl or tl in kr for kr in known_roles_lower):
                continue
            if tl and tl in corpus_lower:
                continue
            findings.append(CriticFinding(code="UNVERIFIED_ACTOR", severity="WARNING", message=f"子用例 `{uc.use_case_name}` 提及角色 `{tok}` 未在实证角色快照或本轮源码中出现。"))
            break

    # 7. Critical write endpoints coverage (WARNING)
    if network_calls and asset.api_contracts:
        covered_eps = {" ".join(c.endpoint.split()).lower() for c in asset.api_contracts}
        for nc in network_calls:
            stem = (nc.path or "").strip("/").split("/")[-1].split(".")[0].lower()
            if stem in WRITE_ENDPOINT_STEMS and not any(nc.path.lower() in ep for ep in covered_eps):
                findings.append(CriticFinding(code="MISSING_WRITE_ENDPOINT", severity="WARNING", message=f"关键写操作接口 `{nc.method} {nc.path}` 未出现在 api_contracts 中。"))

    # 7b. Deterministic UI button grounding
    if ui_actions:
        output_btn_names = [
            (b.name or "").strip()
            for uc in asset.sub_use_cases
            for b in (uc.buttons or [])
            if (b.name or "").strip()
        ]
        output_norms = [_norm_btn(n) for n in output_btn_names]
        active_actions = [a for a in ui_actions if a.status == "active" and (a.name or "").strip()]
        commented_actions = [a for a in ui_actions if a.status == "commented" and (a.name or "").strip()]
        active_norms = [_norm_btn(a.name) for a in active_actions]

        for ca in commented_actions:
            cn = _norm_btn(ca.name)
            if not cn or any(cn == an or cn in an for an in active_norms):
                continue
            hit = next((raw for raw, rn in zip(output_btn_names, output_norms) if rn == cn or (len(cn) >= 2 and cn in rn)), None)
            if hit:
                ca_f = getattr(ca, "source_file", "") or getattr(ca, "file", "")
                ca_l = getattr(ca, "source_line", 0) or getattr(ca, "line", 0)
                findings.append(CriticFinding(
                    code="COMMENTED_BUTTON_LISTED",
                    message=f"操作按钮 `{hit}` 对应源码 `{ca_f}:{ca_l}` 中已被注释隐藏的按钮，请从 `buttons` 表中移除（如需说明可写入备注）。",
                ))

        if not eff_unit_scope and active_actions:
            findings.extend(check_missing_ui_buttons(asset, scope))
        elif eff_unit_scope and active_actions:
            route_norm = getattr(scope, "route_normalizer", None) or _ROUTE_NORMALIZER
            unit_bound_actions: List[Any] = []
            seen_bound: Set[Tuple[str, str, str, str, str, int]] = set()

            def _add_bound(act: Any) -> None:
                k = action_identity_key(act)
                if k not in seen_bound:
                    seen_bound.add(k)
                    unit_bound_actions.append(act)

            for a in getattr(scope, "assigned_action_specs", None) or ():
                if a.status == "active" and (a.name or "").strip():
                    _add_bound(a)

            if backend_slices:
                for a in active_actions:
                    if (a.api_ref or "").strip() and any(
                        route_norm.routes_match(a.api_ref, s.route_path or s.route_name or "", method_b=s.route_method)
                        for s in backend_slices
                    ):
                        _add_bound(a)
            if unit_bound_actions:
                findings.extend(check_missing_ui_buttons(asset, scope, actions=unit_bound_actions))

        if active_actions and output_btn_names:
            unverified_btns: List[str] = []
            for raw, rn in zip(output_btn_names, output_norms):
                if rn in IMPLICIT_DIALOG_BUTTONS:
                    continue
                if not any(_btn_matches(a.name, [rn]) for a in active_actions):
                    if raw not in unverified_btns:
                        unverified_btns.append(raw)
            if unverified_btns:
                findings.append(CriticFinding(
                    code="UNVERIFIED_UI_BUTTON",
                    severity="WARNING",
                    message=f"以下 `buttons` 条目未在静态提取的活跃模板按钮清单中命中，请确认非脚本残留孤儿方法或文案改写: {', '.join(unverified_btns[:6])}。",
                ))

    # 8. Language-agnostic rule lint
    lint_findings, lint_summary = run_rule_lint(asset, ledger)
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
