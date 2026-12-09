"""Tier-1 deterministic Critic gate + 3 language-agnostic rule-alignment lint checks."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Set, Tuple
from pydantic import BaseModel, Field

from ..context.builder import EntryContext
from ..languages import BACKEND_LINE_REF_PATTERN
from ..llm.entities import CRITIC_GATE_VERSION, CodeAnchor, FeatureAsset
from .ledger import SourceLedger

PSEUDO_INPUT_RE = re.compile(
    r"(?:将|把|设置|输入)\s*(?:变量|字段|属性)?\s*(?:width|height|show|loading|isLoading|spinning|visible|dialogVisible|modalVisible|drawerVisible|collapsed|activeTab|isEdit)\s*(?:设置为|设为|改为|=|为)\s*(?:\d+|true|false|null|空)",
    re.I,
)
HALLUCINATED_ENUM_RE = re.compile(r"(?:如|例如|包括|可选值|枚举值|选项)\s*[：:]\s*[^，。；\n]{2,}")
GENERIC_ACTOR_HINTS = ("已登录用户", "登录用户", "匿名", "免登录", "访客", "所有用户", "普通用户", "权限管理动态配置", "访问权限", "系统", "定时任务", "后台任务", "调用方", "外部应用", "第三方")
CRITICAL_ENDPOINT_STEMS = frozenset({"save", "delete", "update", "login", "add", "create", "remove", "submit", "publish", "approve", "reject", "export", "import", "upload", "edit"})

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
        for f in extra:
            self.findings.append(f)
            if f.severity == "ISSUE":
                if f.message not in self.issues:
                    self.issues.append(f.message)
                self.passed = False
            else:
                if f.message not in self.warnings:
                    self.warnings.append(f.message)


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


def verify_asset(
    asset: FeatureAsset,
    ctx: EntryContext,
    ledger: SourceLedger,
    *,
    require_test_cases: bool = True,
) -> CriticReport:
    """Run deterministic Tier-1 grounding, contract, and anti-hallucination checks."""
    findings: List[CriticFinding] = []
    has_high_anomalies = any(a.severity == "HIGH" for a in ctx.anomalies)

    # 1. Core non-empty checks
    if not asset.sub_use_cases and not asset.business_rules:
        findings.append(CriticFinding(code="EMPTY_CORE", message="既未提取到 sub_use_cases 也未提取到 business_rules。"))
    if not asset.business_rules:
        findings.append(CriticFinding(code="EMPTY_RULES", message="business_rules 为空，必须提炼可实证的业务规则。"))
    if require_test_cases and not asset.test_cases:
        findings.append(CriticFinding(code="EMPTY_CASES", stage="STAGE2_CASES", message="test_cases 为空，full 模式下必须输出端到端测试用例。"))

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
            if ref.line_start is not None:
                if ledger.on_disk:
                    lines = ledger.read_lines(matched)
                    if lines is not None and (ref.line_start < 1 or (ref.line_end or ref.line_start) > len(lines)):
                        all_ok = False
                        findings.append(CriticFinding(code="ANCHOR_LINE_OUT_OF_RANGE", message=f"规则 {rid} 锚点 `{ref.format_str()}` 行号超出文件总行数 ({len(lines)})。"))
                        continue
                obs_ok, obs_spans = ledger.is_range_observed(matched, ref.line_start, ref.line_end or ref.line_start)
                if not obs_ok:
                    all_ok = False
                    spans_txt = ", ".join(f"L{s}-{e}" for s, e in (obs_spans or [])) or "无"
                    findings.append(CriticFinding(code="ANCHOR_LINE_UNOBSERVED", message=f"规则 {rid} 锚点 `{ref.format_str()}` 未被本轮读取过（已读区间: {spans_txt}），请先调 `read_code_lines` 核实。"))
        if all_ok:
            grounded_count += 1

    if has_high_anomalies and total_rules > 0 and inferred_count == total_rules:
        findings.append(CriticFinding(code="HIGH_ANOMALY_ALL_INFERRED", message="存在高优先级静态盲区但全部规则均为契约推演，请先调只读工具补查真实源码。"))

    # 3. External backend honesty (unmatched backend must not forge backend line anchors)
    has_matched_be = any(s.matched for s in ctx.backend_slices)
    if ctx.backend_slices and not has_matched_be:
        for rule in asset.business_rules:
            if rule.tier == "BACKEND_SERVICE" and re.search(BACKEND_LINE_REF_PATTERN, rule.code_anchor or ""):
                if not any(ledger.match(r.file) is not None for r in CodeAnchor.references(rule.code_anchor or "")):
                    findings.append(CriticFinding(code="FORGED_EXTERNAL_BACKEND_ANCHOR", message=f"外部未命中后端接口的规则 {rule.rule_id} 伪造了后端行号锚点 `{rule.code_anchor}`。"))

    # 4. Pseudo UI inputs & related_rules validity (Stage 2)
    rule_ids = {(r.rule_id or "").strip().upper() for r in asset.business_rules if (r.rule_id or "").strip()}
    for tc in asset.test_cases:
        if PSEUDO_INPUT_RE.search(tc.input_and_steps or ""):
            findings.append(CriticFinding(code="PSEUDO_UI_INPUT", stage="STAGE2_CASES", message=f"用例 {tc.case_id} 将内部 UI/Loading 状态变量当作用户输入项。"))
        unknown_refs = [r for r in (tc.related_rules or []) if r and r.strip().upper() not in rule_ids]
        if rule_ids and unknown_refs:
            findings.append(CriticFinding(code="INVALID_RULE_REF", stage="STAGE2_CASES", message=f"用例 {tc.case_id} 引用了不存在的规则编号: {', '.join(unknown_refs)}。"))

    # 5. Unresolved dictionary hallucination guard (WARNING)
    if ctx.unresolved_dict_codes:
        full_text = "\n".join(r.description for r in asset.business_rules)
        for code in ctx.unresolved_dict_codes:
            if code in full_text and HALLUCINATED_ENUM_RE.search(full_text):
                findings.append(CriticFinding(code="UNRESOLVED_DICT_ENUM_HINT", severity="WARNING", message=f"字典 `{code}` 未解析，请确认未臆造其枚举选项值。"))

    # 6. Actor grounding (WARNING if fabricated specific roles without role snapshot)
    if not ctx.known_roles:
        for uc in asset.sub_use_cases:
            act = (uc.actors or "").strip()
            if act and not any(h in act for h in GENERIC_ACTOR_HINTS) and re.search(r"(?:经理|主管|专员|主任|财务|审计|审批人|管理员)", act):
                findings.append(CriticFinding(code="UNVERIFIED_ACTOR", severity="WARNING", message=f"子用例 `{uc.use_case_name}` 提及具体角色 `{act}` 但无实证角色快照支持。"))

    # 7. Critical write endpoints coverage (WARNING)
    if ctx.network_calls and asset.api_contracts:
        covered_eps = {" ".join(c.endpoint.split()).lower() for c in asset.api_contracts}
        for nc in ctx.network_calls:
            stem = (nc.path or "").strip("/").split("/")[-1].split(".")[0].lower()
            if stem in CRITICAL_ENDPOINT_STEMS and not any(nc.path.lower() in ep for ep in covered_eps):
                findings.append(CriticFinding(code="MISSING_WRITE_ENDPOINT", severity="WARNING", message=f"关键写操作接口 `{nc.method} {nc.path}` 未出现在 api_contracts 中。"))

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
