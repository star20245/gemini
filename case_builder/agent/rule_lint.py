"""Deterministic static rule-to-anchor alignment linter (Wave 2)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from case_builder.agent.evidence_ledger import ObservedSourceIndex, parse_code_anchors
from case_builder.model.entities import BusinessRule, FeatureAsset

_GLOBAL_QUANTIFIER_RE = re.compile(r"(所有|全部|任何|统一)")
_GLOBAL_DOMAIN_RE = re.compile(r"(接口|API|api|请求|页面|模块|操作|用户|角色)")
_NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_UPPER_CONST_RE = re.compile(r"\b[A-Z][A-Z0-9_]{2,}\b")
_UI_INTERACTION_RE = re.compile(
    r"(置灰|禁用|不可点|显示|隐藏|默认选中|默认展开|默认隐藏)"
)

_CONST_BLACKLIST: Set[str] = {
    "GET",
    "POST",
    "PUT",
    "DELETE",
    "PATCH",
    "HEAD",
    "OPTIONS",
    "UTF",
    "UTF_8",
    "UTF8",
    "ASCII",
    "ISO",
    "JSON",
    "XML",
    "HTML",
    "CSS",
    "HTTP",
    "HTTPS",
    "URL",
    "URI",
    "UUID",
    "ID",
    "API",
    "SDK",
    "JWT",
    "SSO",
    "SQL",
    "TRUE",
    "FALSE",
    "NULL",
    "NONE",
    "UNDEFINED",
    "NAN",
    "SELECT",
    "INSERT",
    "UPDATE",
    "FROM",
    "WHERE",
    "AND",
    "OR",
    "NOT",
    "IN",
    "IS",
    "AS",
    "ON",
    "BY",
    "ASC",
    "DESC",
    "LIMIT",
    "OFFSET",
    "JOIN",
    "LEFT",
    "RIGHT",
    "INNER",
    "OUTER",
    "GROUP",
    "ORDER",
    "HAVING",
    "UNION",
    "ALL",
    "DISTINCT",
    "INTO",
    "VALUES",
    "SET",
    "CREATE",
    "ALTER",
    "DROP",
    "TABLE",
    "INDEX",
    "PRIMARY",
    "KEY",
    "FOREIGN",
    "DEFAULT",
    "CHECK",
    "UNIQUE",
    "VARCHAR",
    "INT",
    "BIGINT",
    "DECIMAL",
    "DATETIME",
    "TIMESTAMP",
    "TEXT",
    "BLOB",
    "BOOLEAN",
    "TODO",
    "FIXME",
    "NOTE",
    "XXX",
    "INFO",
    "WARN",
    "WARNING",
    "ERROR",
    "DEBUG",
    "TRACE",
    "FATAL",
    "OK",
    "SUCCESS",
    "FAIL",
    "FAILED",
    "PENDING",
    "ACTIVE",
    "INACTIVE",
    "ENABLED",
    "DISABLED",
}


@dataclass
class RuleLintFinding:
    code: str
    rule_id: str
    message: str


@dataclass
class RuleLintSummary:
    findings: List[RuleLintFinding] = field(default_factory=list)
    counts: Dict[str, int] = field(
        default_factory=lambda: {
            "RULE_LINT_GLOBAL_CLAIM": 0,
            "RULE_LINT_COMPOUND_SINGLE_ANCHOR": 0,
            "RULE_LINT_MISSING_CONST_DEF": 0,
            "RULE_LINT_UI_MISSING_TEMPLATE": 0,
        }
    )
    rule_ids_by_code: Dict[str, List[str]] = field(
        default_factory=lambda: {
            "RULE_LINT_GLOBAL_CLAIM": [],
            "RULE_LINT_COMPOUND_SINGLE_ANCHOR": [],
            "RULE_LINT_MISSING_CONST_DEF": [],
            "RULE_LINT_UI_MISSING_TEMPLATE": [],
        }
    )

    def add(self, code: str, rule_id: str, message: str) -> None:
        self.findings.append(RuleLintFinding(code=code, rule_id=rule_id, message=message))
        self.counts[code] = self.counts.get(code, 0) + 1
        bucket = self.rule_ids_by_code.setdefault(code, [])
        if rule_id not in bucket:
            bucket.append(rule_id)

    def to_metadata(self) -> Dict[str, Any]:
        return {
            "total_warnings": len(self.findings),
            "counts": dict(self.counts),
            "rule_ids_by_code": {k: list(v) for k, v in self.rule_ids_by_code.items()},
        }


def _split_clauses(description: str) -> List[str]:
    """Split rule description into meaningful clauses while avoiding decimals/filenames/chains."""
    text = (description or "").strip()
    if not text:
        return []
    # Mask decimals like 3.14, filenames like user.vue / foo.py, and chained identifiers a.b
    masked = re.sub(r"(?<=\d)\.(?=\d)", "<DOT>", text)
    masked = re.sub(r"(?<=[A-Za-z0-9_])\.(?=[A-Za-z0-9_])", "<DOT>", masked)
    raw_parts = re.split(r"[。;；\.]", masked)
    clauses = [
        part.replace("<DOT>", ".").strip()
        for part in raw_parts
        if part.replace("<DOT>", ".").strip()
    ]
    return clauses


def _collect_file_lines(
    observed_index: Optional[ObservedSourceIndex],
) -> Dict[str, Dict[int, str]]:
    """Build a per-file line map directly from ObservedSourceIndex without disk I/O."""
    file_lines: Dict[str, Dict[int, str]] = {}
    if observed_index is None:
        return file_lines
    records = getattr(observed_index, "slice_records", None) or []
    for rec in records:
        path = getattr(rec, "path", None) or (rec.get("path") if isinstance(rec, dict) else None)
        start_line = getattr(rec, "start_line", None) if not isinstance(rec, dict) else rec.get("start_line")
        content = getattr(rec, "content", None) if not isinstance(rec, dict) else rec.get("content")
        if not path or not start_line or not content:
            continue
        norm_path = str(path).replace("\\", "/").lstrip("./")
        line_map = file_lines.setdefault(norm_path, {})
        for idx, line in enumerate(str(content).splitlines()):
            line_map.setdefault(int(start_line) + idx, line)
    return file_lines


def _find_const_definition_lines(line_map: Dict[int, str], const_name: str) -> List[int]:
    """Locate lines in the observed file that define the given uppercase constant."""
    escaped = re.escape(const_name)
    def_re = re.compile(
        rf"(?:^|\b(?:const|let|var|final|static|readonly|public|private|protected|#define)\b\s+(?:[A-Za-z0-9_<>\[\],\s]+\s+)?){escaped}\s*(?:=|\(|:|\b)"
    )
    matched_lines: List[int] = []
    for lineno, line in sorted(line_map.items()):
        stripped = line.strip()
        if not stripped or stripped.startswith(("//", "#", "/*", "*")):
            continue
        if def_re.search(stripped):
            matched_lines.append(lineno)
    return matched_lines


def _find_vue_template_range(line_map: Dict[int, str]) -> Optional[Tuple[int, int]]:
    """Return (start_line, end_line) of <template> block in a .vue file if observed."""
    start: Optional[int] = None
    end: Optional[int] = None
    for lineno, line in sorted(line_map.items()):
        low = line.lower()
        if start is None and "<template" in low:
            start = lineno
        if start is not None and "</template>" in low:
            end = lineno
            break
    if start is not None and end is not None and end >= start:
        return (start, end)
    return None


def _anchor_covers_any(anchor_ranges: Sequence[Tuple[int, int]], target_lines: Sequence[int]) -> bool:
    for t in target_lines:
        for s, e in anchor_ranges:
            if s <= t <= e:
                return True
    return False


def _ranges_overlap(a: Tuple[int, int], b: Tuple[int, int]) -> bool:
    return a[0] <= b[1] and b[0] <= a[1]


def lint_business_rules(
    asset: FeatureAsset,
    observed_index: Optional[ObservedSourceIndex] = None,
) -> RuleLintSummary:
    """Run deterministic rule-to-anchor alignment checks over FeatureAsset.business_rules."""
    summary = RuleLintSummary()
    file_lines = _collect_file_lines(observed_index)

    for rule in asset.business_rules or []:
        rule_id = getattr(rule, "rule_id", "") or "UNKNOWN_RULE"
        desc = getattr(rule, "description", "") or ""
        tier = getattr(rule, "tier", "") or ""
        anchor_str = getattr(rule, "code_anchor", "") or ""

        parsed_anchors = parse_code_anchors(anchor_str)
        anchor_count = len(parsed_anchors)

        # 1. RULE_LINT_GLOBAL_CLAIM
        if (
            "【契约推演】" not in desc
            and anchor_count <= 1
            and _GLOBAL_QUANTIFIER_RE.search(desc)
            and _GLOBAL_DOMAIN_RE.search(desc)
        ):
            summary.add(
                "RULE_LINT_GLOBAL_CLAIM",
                rule_id,
                f"[{rule_id}] 规则包含全局泛化表述，但仅绑定 {anchor_count} 段代码锚点，请核实是否以偏概全或补充多点锚点。",
            )

        # 2. RULE_LINT_COMPOUND_SINGLE_ANCHOR
        clauses = _split_clauses(desc)
        if len(clauses) >= 3 and anchor_count <= 1:
            summary.add(
                "RULE_LINT_COMPOUND_SINGLE_ANCHOR",
                rule_id,
                f"[{rule_id}] 规则包含 {len(clauses)} 个独立子句，但仅绑定 {anchor_count} 段代码锚点，建议拆分为原子规则或补充对应代码行锚点。",
            )

        # Group anchor intervals by normalized file path
        anchors_by_file: Dict[str, List[Tuple[int, int]]] = {}
        for anc in parsed_anchors:
            norm_path = str(anc.file_path).replace("\\", "/").lstrip("./")
            anchors_by_file.setdefault(norm_path, []).append((anc.start_line, anc.end_line))

        # 3. RULE_LINT_MISSING_CONST_DEF
        if _NUMBER_RE.search(desc) and anchors_by_file:
            missing_consts: List[str] = []
            for norm_path, ranges in anchors_by_file.items():
                line_map = file_lines.get(norm_path)
                if not line_map:
                    continue
                referenced_consts: Set[str] = set()
                for s, e in ranges:
                    for lineno in range(s, e + 1):
                        src_line = line_map.get(lineno, "")
                        for token in _UPPER_CONST_RE.findall(src_line):
                            if token not in _CONST_BLACKLIST:
                                referenced_consts.add(token)
                for const_name in sorted(referenced_consts):
                    def_lines = _find_const_definition_lines(line_map, const_name)
                    if def_lines and not _anchor_covers_any(ranges, def_lines):
                        missing_consts.append(f"{const_name}({norm_path}:{def_lines[0]})")
            if missing_consts:
                summary.add(
                    "RULE_LINT_MISSING_CONST_DEF",
                    rule_id,
                    f"[{rule_id}] 规则涉及具体数值且锚点引用了常量 {', '.join(missing_consts)}，但锚点区间未覆盖同文件常量定义行。",
                )

        # 4. RULE_LINT_UI_MISSING_TEMPLATE
        if tier == "CLIENT_UI" and _UI_INTERACTION_RE.search(desc) and anchors_by_file:
            missing_tpl_files: List[str] = []
            for norm_path, ranges in anchors_by_file.items():
                if not norm_path.lower().endswith(".vue"):
                    continue
                line_map = file_lines.get(norm_path)
                if not line_map:
                    continue
                tpl_range = _find_vue_template_range(line_map)
                if tpl_range is None:
                    continue
                if not any(_ranges_overlap(r, tpl_range) for r in ranges):
                    missing_tpl_files.append(f"{norm_path}:{tpl_range[0]}-{tpl_range[1]}")
            if missing_tpl_files:
                summary.add(
                    "RULE_LINT_UI_MISSING_TEMPLATE",
                    rule_id,
                    f"[{rule_id}] 前端 UI 交互状态规则未覆盖 .vue <template> 绑定行（{', '.join(missing_tpl_files)}）。",
                )

    return summary
