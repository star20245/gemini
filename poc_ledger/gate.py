from __future__ import annotations

import re
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from .schema import FactIndex, GateFinding, GateReport, PageRuleLedger, RuleAtom

_PLACEHOLDER_WORDS = {"无", "略", "同上", "详见代码", "n/a", "none", "todo", "-"}
_MAX_RULE_CHARS = 300


def merge_ranges(ranges: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    if not ranges:
        return []
    ordered = sorted((min(a, b), max(a, b)) for a, b in ranges)
    merged = [ordered[0]]
    for s, e in ordered[1:]:
        ps, pe = merged[-1]
        if s <= pe + 1:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def is_range_covered(
    observed: List[Tuple[int, int]],
    start_line: int,
    end_line: int,
    tolerance: int = 2,
) -> bool:
    for os_ln, oe_ln in merge_ranges(observed):
        if os_ln - tolerance <= start_line and end_line <= oe_ln + tolerance:
            return True
    return False


def _is_blank_or_placeholder(text: str) -> bool:
    norm = text.strip().lower()
    return (not norm) or (norm in _PLACEHOLDER_WORDS)


def _read_file_lines_from_roots(
    roots: List[Path], rel_path: str
) -> Optional[List[str]]:
    clean = rel_path.replace("\\", "/").lstrip("./")
    for root in roots:
        full = (root / clean).resolve()
        try:
            full.relative_to(root.resolve())
        except ValueError:
            continue
        if full.is_file():
            return full.read_text(encoding="utf-8", errors="replace").splitlines()
    return None


def validate_ledger(
    ledger: PageRuleLedger,
    fact_index: FactIndex,
    repo_root: Path,
    *,
    client_root: Optional[Path] = None,
    line_reader: Optional[Callable[[str], Optional[List[str]]]] = None,
    enforce_observed: bool = True,
) -> GateReport:
    """S3 Gate: deterministic G1-G5 checks + exact reflow_action_ids for S3 -> S2 feedback."""
    findings: List[GateFinding] = []
    patch_targets: List[Dict[str, str]] = []
    reflow_action_ids: Set[str] = set()
    file_cache: Dict[str, Optional[List[str]]] = {}
    roots = [repo_root] + ([client_root] if client_root else [])

    def get_lines(fp: str) -> Optional[List[str]]:
        if fp not in file_cache:
            file_cache[fp] = (
                line_reader(fp)
                if line_reader
                else _read_file_lines_from_roots(roots, fp)
            )
        return file_cache[fp]

    ctx_ids: Set[str] = {c.context_id for c in ledger.shared_contexts}
    behavior_map = {b.action_id: b for b in ledger.behaviors}
    rules_by_action: Dict[str, List[RuleAtom]] = {aid: [] for aid in behavior_map}
    seen_rule_ids: Set[str] = set()
    total_anchors = 0
    valid_anchors = 0
    has_observed_trace = bool(ledger.observed_ranges)

    def _mark_rule_reflow(rule: RuleAtom) -> None:
        for aid in rule.action_ids:
            if aid in behavior_map:
                reflow_action_ids.add(aid)

    for rule in ledger.rules:
        if rule.rule_id in seen_rule_ids:
            findings.append(
                GateFinding(
                    gate="G4",
                    severity="ERROR",
                    code="DUPLICATE_RULE_ID",
                    target_id=rule.rule_id,
                    message=f"重复的 rule_id: {rule.rule_id}",
                )
            )
            _mark_rule_reflow(rule)
        seen_rule_ids.add(rule.rule_id)

        for field_name in ("condition", "constraint_or_logic", "outcome"):
            if _is_blank_or_placeholder(getattr(rule, field_name)):
                findings.append(
                    GateFinding(
                        gate="G3",
                        severity="ERROR",
                        code="INCOMPLETE_RULE_FIELD",
                        target_id=rule.rule_id,
                        message=f"规则缺少有效字段: {field_name}",
                    )
                )
                patch_targets.append(
                    {"target_id": rule.rule_id, "reason": f"补全 {field_name}"}
                )
                _mark_rule_reflow(rule)

        total_len = (
            len(rule.condition) + len(rule.constraint_or_logic) + len(rule.outcome)
        )
        if total_len > _MAX_RULE_CHARS:
            findings.append(
                GateFinding(
                    gate="G3",
                    severity="WARNING",
                    code="COMPOSITE_RULE_TOO_LONG",
                    target_id=rule.rule_id,
                    message=f"规则三段总长 {total_len} 字超过 {_MAX_RULE_CHARS}，建议拆分为原子规则",
                )
            )

        if not rule.action_ids:
            findings.append(
                GateFinding(
                    gate="G3",
                    severity="ERROR",
                    code="RULE_NO_ACTION",
                    target_id=rule.rule_id,
                    message="规则未绑定任何 action_id",
                )
            )
        for aid in rule.action_ids:
            if aid not in behavior_map:
                findings.append(
                    GateFinding(
                        gate="G3",
                        severity="ERROR",
                        code="DANGLING_ACTION_REF",
                        target_id=rule.rule_id,
                        message=f"引用了不存在的 action_id: {aid}",
                    )
                )
            else:
                rules_by_action[aid].append(rule)

        for cid in rule.shared_context_refs:
            if cid not in ctx_ids:
                findings.append(
                    GateFinding(
                        gate="G3",
                        severity="ERROR",
                        code="DANGLING_CTX_REF",
                        target_id=rule.rule_id,
                        message=f"引用了不存在的 shared_context: {cid}",
                    )
                )
                _mark_rule_reflow(rule)

        rule_valid_anchors = 0
        for anc in rule.anchors:
            total_anchors += 1
            if anc.start_line < 1 or anc.end_line < anc.start_line:
                findings.append(
                    GateFinding(
                        gate="G1",
                        severity="ERROR",
                        code="INVALID_LINE_RANGE",
                        target_id=rule.rule_id,
                        message=f"非法行区间: {anc.file_path}:{anc.start_line}-{anc.end_line}",
                    )
                )
                _mark_rule_reflow(rule)
                continue
            lines = get_lines(anc.file_path)
            if lines is None:
                findings.append(
                    GateFinding(
                        gate="G1",
                        severity="ERROR",
                        code="ANCHOR_FILE_NOT_FOUND",
                        target_id=rule.rule_id,
                        message=f"锚点文件不存在: {anc.file_path}",
                    )
                )
                _mark_rule_reflow(rule)
                continue
            if anc.end_line > len(lines):
                findings.append(
                    GateFinding(
                        gate="G1",
                        severity="ERROR",
                        code="ANCHOR_LINE_OUT_OF_BOUNDS",
                        target_id=rule.rule_id,
                        message=(
                            f"行号越界: {anc.file_path}:{anc.start_line}-{anc.end_line} "
                            f"(总行数 {len(lines)})"
                        ),
                    )
                )
                _mark_rule_reflow(rule)
                continue
            if enforce_observed and has_observed_trace:
                norm_fp = anc.file_path.replace("\\", "/").lstrip("./")
                obs = ledger.observed_ranges.get(norm_fp, [])
                if not is_range_covered(obs, anc.start_line, anc.end_line):
                    findings.append(
                        GateFinding(
                            gate="G1",
                            severity="ERROR",
                            code="ANCHOR_LINE_UNOBSERVED",
                            target_id=rule.rule_id,
                            message=(
                                f"锚点区间未经工具实际读取: "
                                f"{norm_fp}:{anc.start_line}-{anc.end_line}"
                            ),
                        )
                    )
                    _mark_rule_reflow(rule)
                    continue
            if anc.symbol and anc.symbol.strip():
                sym = anc.symbol.strip().split(".")[-1]
                lo = max(0, anc.start_line - 4)
                hi = min(len(lines), anc.end_line + 3)
                snippet = "\n".join(lines[lo:hi])
                if not re.search(rf"\b{re.escape(sym)}\b", snippet):
                    findings.append(
                        GateFinding(
                            gate="G1",
                            severity="WARNING",
                            code="ANCHOR_SYMBOL_MISMATCH",
                            target_id=rule.rule_id,
                            message=(
                                f"锚点区间内未匹配到符号 {sym}: "
                                f"{anc.file_path}:{anc.start_line}-{anc.end_line}"
                            ),
                        )
                    )
            rule_valid_anchors += 1
            valid_anchors += 1

        if rule_valid_anchors == 0:
            findings.append(
                GateFinding(
                    gate="G1",
                    severity="ERROR",
                    code="MISSING_VALID_EVIDENCE",
                    target_id=rule.rule_id,
                    message="规则缺少任何有效的源码证据锚点",
                )
            )
            patch_targets.append(
                {"target_id": rule.rule_id, "reason": "补齐有效文件与行号锚点"}
            )
            _mark_rule_reflow(rule)

    covered_labels = {(b.ui_label or "").strip() for b in ledger.behaviors if b.ui_label}
    for fa in fact_index.frontend_actions:
        label = fa.get("ui_label", "").strip()
        if label and label not in covered_labels:
            findings.append(
                GateFinding(
                    gate="G2",
                    severity="ERROR",
                    code="UNCOVERED_FRONTEND_ACTION",
                    target_id=label,
                    message=f"前端交互动作未映射到 BehaviorUnit: {label} ({fa.get('site', '')})",
                )
            )
            patch_targets.append(
                {
                    "target_id": label,
                    "reason": f"补充前端动作 {label} 的 BehaviorUnit 与规则",
                }
            )

    covered_apis = {ep for b in ledger.behaviors for ep in b.api_endpoints}
    for ep in fact_index.endpoints:
        key = f"{ep.method} {ep.path}"
        if key not in covered_apis:
            findings.append(
                GateFinding(
                    gate="G2",
                    severity="ERROR",
                    code="UNASSIGNED_API",
                    target_id=key,
                    message=f"已匹配后端接口未归属任何动作: {key}",
                )
            )
            patch_targets.append(
                {
                    "target_id": key,
                    "reason": f"将接口 {key} 归属到对应动作并补读核心规则",
                }
            )

    write_actions = [b for b in ledger.behaviors if b.is_write_op]
    write_covered = 0
    for b in write_actions:
        if not rules_by_action.get(b.action_id):
            findings.append(
                GateFinding(
                    gate="G2",
                    severity="ERROR",
                    code="WRITE_ACTION_NO_RULE",
                    target_id=b.action_id,
                    message=f"写操作动作缺少规则: {b.name} ({b.api_endpoints})",
                )
            )
            patch_targets.append(
                {
                    "target_id": b.action_id,
                    "reason": f"深挖写操作 {b.name} 的校验/状态/结果规则",
                }
            )
            reflow_action_ids.add(b.action_id)
        else:
            write_covered += 1

    sig_seen: Dict[Tuple[Tuple[str, ...], str, str], str] = {}
    for rule in ledger.rules:
        sig = (
            tuple(sorted(rule.action_ids)),
            rule.category,
            rule.condition.strip()[:40],
        )
        if sig in sig_seen:
            findings.append(
                GateFinding(
                    gate="G4",
                    severity="WARNING",
                    code="POTENTIAL_DUPLICATE_RULE",
                    target_id=rule.rule_id,
                    message=f"与 {sig_seen[sig]} 在动作/类别/条件前缀高度重合，建议合并",
                )
            )
        else:
            sig_seen[sig] = rule.rule_id

    neg_count = sum(1 for r in ledger.rules if r.is_negative_branch)
    if write_actions and neg_count == 0:
        findings.append(
            GateFinding(
                gate="G5",
                severity="WARNING",
                code="ZERO_NEGATIVE_BRANCHES",
                target_id="LEDGER",
                message="存在写操作但异常/拦截分支规则数为 0，建议检查是否漏读校验逻辑",
            )
        )

    has_error = any(f.severity == "ERROR" for f in findings)
    metrics = {
        "behavior_count": float(len(ledger.behaviors)),
        "rule_count": float(len(ledger.rules)),
        "negative_branch_ratio": round(neg_count / max(len(ledger.rules), 1), 3),
        "valid_anchor_ratio": round(valid_anchors / max(total_anchors, 1), 3),
        "write_action_rule_coverage": round(
            write_covered / max(len(write_actions), 1), 3
        ),
    }

    return GateReport(
        passed=not has_error,
        findings=findings,
        metrics=metrics,
        reflow_action_ids=sorted(reflow_action_ids),
        patch_targets=patch_targets,
    )
