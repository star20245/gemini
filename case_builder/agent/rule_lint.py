"""Deterministic zero-LLM static rule-to-anchor alignment linter (Wave-2)."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

from ..model.entities import CodeAnchor, FeatureAsset
from .critic import CriticFinding, EvidenceContext, ObservedSourceIndex

_GLOBAL_QUANT_RE = re.compile(r"(所有|全部|任何|统一)")
_GLOBAL_DOMAIN_RE = re.compile(r"(接口|API|请求|页面|模块|操作|用户|角色)", re.I)
_CLAUSE_SPLIT_RE = re.compile(r"[。；;]|(?<!\d)\.(?!\d)(?=[A-Za-z\u4e00-\u9fff\s])")
_NUMBER_RE = re.compile(r"\b\d+\b")
_CONST_NAME_RE = re.compile(r"\b[A-Z][A-Z0-9_]{2,}\b")
_CONST_BLACKLIST = frozenset({
    "GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS",
    "UTF_8", "UTF8", "TRUE", "FALSE", "NULL", "NONE",
    "SELECT", "INSERT", "UPDATE", "FROM", "WHERE", "AND", "OR", "NOT",
    "HTTP", "HTTPS", "JSON", "XML", "SQL", "DTO", "VO", "DAO", "API",
})
_UI_STATE_RE = re.compile(r"(置灰|禁用|不可点|显示|隐藏|默认选中|默认展开|默认隐藏)")


def run_rule_lint(
    asset: FeatureAsset,
    ctx: EvidenceContext,
    sources: ObservedSourceIndex | None = None,
) -> Tuple[List[CriticFinding], Dict[str, Any]]:
    """Run 4 deterministic alignment lint checks on asset.business_rules."""
    if not asset.business_rules:
        return [], {"total_warnings": 0, "by_code": {}}

    src_idx = sources if sources is not None else ObservedSourceIndex(ctx)
    findings: List[CriticFinding] = []
    by_code: Dict[str, List[str]] = {}

    def _add(code: str, rule_id: str, msg: str) -> None:
        by_code.setdefault(code, []).append(rule_id)
        findings.append(
            CriticFinding(
                code=code,
                severity="WARNING",
                stage="STAGE1_SRS",
                blocks_memory=False,
                message=msg,
            )
        )

    for idx, rule in enumerate(asset.business_rules, 1):
        rid = (rule.rule_id or f"BR_{idx:03d}").strip()
        desc = (rule.description or "").strip()
        if not desc:
            continue

        refs = [r for r in CodeAnchor.references(rule.code_anchor or "") if r.file and r.grounding != "inferred"]
        if not refs and rule.anchor is not None and rule.anchor.file and rule.anchor.grounding != "inferred":
            refs = [rule.anchor]
        anchor_count = len(refs)

        # 1. RULE_LINT_GLOBAL_CLAIM
        if (
            "【契约推演】" not in desc
            and anchor_count <= 1
            and _GLOBAL_QUANT_RE.search(desc)
            and _GLOBAL_DOMAIN_RE.search(desc)
        ):
            _add(
                "RULE_LINT_GLOBAL_CLAIM",
                rid,
                f"[RULE_LINT_GLOBAL_CLAIM] 规则 {rid} 含全量泛化断言但仅关联 {anchor_count} 个锚点，请核实是否覆盖全部目标或缩小作用域。",
            )

        # 2. RULE_LINT_COMPOUND_SINGLE_ANCHOR
        clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(desc) if c and c.strip()]
        if len(clauses) >= 3 and anchor_count <= 1:
            _add(
                "RULE_LINT_COMPOUND_SINGLE_ANCHOR",
                rid,
                f"[RULE_LINT_COMPOUND_SINGLE_ANCHOR] 规则 {rid} 含 {len(clauses)} 个子句但仅关联 {anchor_count} 个锚点，建议拆分为原子规则或补齐多段锚点。",
            )

        # 3. RULE_LINT_MISSING_CONST_DEF
        if _NUMBER_RE.search(desc) and refs and src_idx.on_disk:
            for ref in refs[:2]:
                ex = src_idx.extract_excerpt(ref, radius=4, max_lines=30, expand_enclosing=False) or ""
                consts = [c for c in _CONST_NAME_RE.findall(ex) if c not in _CONST_BLACKLIST]
                if not consts:
                    continue
                f_path = src_idx.match(ref.file)
                lines = src_idx.read_lines(f_path) if f_path is not None else None
                if not lines:
                    continue
                s_ln = ref.line_start or 1
                e_ln = ref.line_end or s_ln
                for cname in consts[:3]:
                    def_pat = re.compile(rf"\b(?:final\s+|const\s+|let\s+|var\s+)?{re.escape(cname)}\s*=")
                    hit_ln = next(
                        (i for i, ln in enumerate(lines, 1) if def_pat.search(ln)),
                        None,
                    )
                    if hit_ln is not None and not (s_ln - 2 <= hit_ln <= e_ln + 2):
                        _add(
                            "RULE_LINT_MISSING_CONST_DEF",
                            rid,
                            f"[RULE_LINT_MISSING_CONST_DEF] 规则 {rid} 引用常量 {cname}（定义于 {ref.file}:{hit_ln}），当前锚点未覆盖其定义行。",
                        )
                        break

        # 4. RULE_LINT_UI_MISSING_TEMPLATE
        if (rule.tier or "").upper() == "CLIENT_UI" and _UI_STATE_RE.search(desc) and refs and src_idx.on_disk:
            for ref in refs:
                if not ref.file.lower().endswith(".vue"):
                    continue
                f_path = src_idx.match(ref.file)
                lines = src_idx.read_lines(f_path) if f_path is not None else None
                if not lines:
                    continue
                tpl_start = next((i for i, ln in enumerate(lines, 1) if "<template" in ln.lower()), None)
                tpl_end = next((i for i, ln in enumerate(lines, 1) if "</template>" in ln.lower()), None)
                if tpl_start and tpl_end and tpl_end >= tpl_start:
                    s_ln = ref.line_start or 0
                    e_ln = ref.line_end or s_ln
                    if not (tpl_start <= s_ln <= tpl_end or tpl_start <= e_ln <= tpl_end):
                        _add(
                            "RULE_LINT_UI_MISSING_TEMPLATE",
                            rid,
                            f"[RULE_LINT_UI_MISSING_TEMPLATE] 规则 {rid} 描述前端视图状态但锚点未覆盖 {ref.file} 的 <template> 绑定行 (L{tpl_start}-L{tpl_end})。",
                        )
                        break

    summary = {
        "total_warnings": len(findings),
        "by_code": {k: {"count": len(v), "rule_ids": v} for k, v in by_code.items()},
    }
    return findings, summary
