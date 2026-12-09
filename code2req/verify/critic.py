"""Tier-1 deterministic grounding critic, 3 language-agnostic rule_lint checks, and report merging."""
from __future__ import annotations

import os
import re
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from ..deliver.schema import (
    CodeAnchor,
    CriticFinding,
    CriticReport,
    FeatureAsset,
    SemanticReport,
)
from ..substrate.codegraph import BackendSlice, CodeGraphStore
from ..substrate.discovery import NetworkCall
from ..substrate.workspace import BACKEND_EXTS, DEFAULT_IGNORE_DIRS, RepoIndex

_BACKEND_EXT_ALTS = "|".join(re.escape(e.lstrip(".")) for e in sorted(BACKEND_EXTS, key=lambda x: (-len(x), x)))
_BACKEND_LINE_REF_RE = re.compile(rf"\.(?:{_BACKEND_EXT_ALTS}):\d+", re.I)

PSEUDO_INPUT_RE = re.compile(
    r"(?:将|把|设置|输入)\s*(?:变量|字段|属性)?\s*"
    r"(?:width|height|show|loading|isLoading|spinning|visible|dialogVisible|modalVisible|"
    r"drawerVisible|collapsed|activeTab|isEdit|showModal|showDialog|openModal)"
    r"\s*(?:设置为|设为|改为|=|为)\s*(?:\d+|true|false|null|空)",
    re.I,
)
GENERIC_ACTOR_HINTS = (
    "已登录用户", "登录用户", "匿名", "免登录", "访客", "所有用户", "普通用户",
    "权限管理动态配置", "访问权限", "系统", "定时任务", "后台任务", "调用方", "外部应用", "第三方",
)
CRITICAL_ENDPOINT_STEMS = frozenset({
    "save", "delete", "update", "dologin", "login", "add", "create", "remove",
    "deletebatch", "batchdelete", "submit", "publish", "approve", "reject",
    "export", "import", "upload", "saveorupdate", "edit",
})

# Language-agnostic rule_lint regexes
_GLOBAL_QUANT_RE = re.compile(r"(所有|全部|任何|统一)")
_GLOBAL_DOMAIN_RE = re.compile(r"(接口|API|请求|页面|模块|操作|用户|角色)", re.I)
_CLAUSE_SPLIT_RE = re.compile(r"[。；;]|(?<!\d)\.(?!\d)(?=[A-Za-z\u4e00-\u9fff\s])")
_NUMBER_RE = re.compile(r"\b\d+\b")
_CONST_NAME_RE = re.compile(r"\b[A-Z][A-Z0-9_]{2,}\b")
_CONST_BLACKLIST = frozenset({
    "GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS",
    "UTF_8", "UTF8", "TRUE", "FALSE", "NULL", "NONE",
    "SELECT", "INSERT", "UPDATE", "FROM", "WHERE", "AND", "OR", "NOT",
    "HTTP", "HTTPS", "JSON", "XML", "SQL", "DTO", "VO", "DAO", "API", "IPC", "RPC",
})


@dataclass
class EvidenceContext:
    observed_files: Set[str] = field(default_factory=set)
    observed_ranges: Dict[str, Optional[List[Tuple[int, int]]]] = field(default_factory=dict)
    network_calls: List[NetworkCall] = field(default_factory=list)
    backend_slices: List[BackendSlice] = field(default_factory=list)
    require_test_cases: bool = True
    known_roles: List[str] = field(default_factory=list)
    source_corpus: str = ""
    project_root: Optional[str] = None
    client_root: Optional[str] = None
    repo_index: Optional[RepoIndex] = None
    codegraph: Optional[CodeGraphStore] = None
    has_high_anomalies: bool = False
    supplemental_context: str = ""

    def with_updates(self, **kwargs: Any) -> "EvidenceContext":
        data = {
            "observed_files": set(self.observed_files),
            "observed_ranges": {k: (None if v is None else list(v)) for k, v in self.observed_ranges.items()},
            "network_calls": list(self.network_calls),
            "backend_slices": list(self.backend_slices),
            "require_test_cases": self.require_test_cases,
            "known_roles": list(self.known_roles),
            "source_corpus": self.source_corpus,
            "project_root": self.project_root,
            "client_root": self.client_root,
            "repo_index": self.repo_index,
            "codegraph": self.codegraph,
            "has_high_anomalies": self.has_high_anomalies,
            "supplemental_context": self.supplemental_context,
        }
        data.update(kwargs)
        return EvidenceContext(**data)


CriticRule = Callable[[FeatureAsset, EvidenceContext, "ObservedSourceIndex"], List[CriticFinding]]


# ---------------------------------------------------------------------------
# ObservedSourceIndex — Thread-Safe Physical Path Resolution, Spans & Excerpts
# ---------------------------------------------------------------------------

class ObservedSourceIndex:
    """Thread-safe, context-managed source resolver with span honesty and read-only CodeGraph reuse."""

    def __init__(self, ctx: EvidenceContext) -> None:
        self.repo_index = ctx.repo_index
        self.on_disk = bool(ctx.project_root or ctx.client_root)
        self.project_root = Path(ctx.project_root).resolve() if ctx.project_root and Path(ctx.project_root).is_dir() else None
        self.roots = {Path(r).resolve() for r in (ctx.project_root, ctx.client_root) if r and Path(r).is_dir()}
        self._owns_cg = ctx.codegraph is None and self.project_root is not None
        self._codegraph: Optional[CodeGraphStore] = ctx.codegraph or (
            CodeGraphStore(self.project_root, repo_index=self.repo_index) if self.project_root is not None else None
        )
        self._lock = threading.RLock()
        self._local = threading.local()
        self.observed: Set[Path] = set()
        self.by_name: Dict[Path, Set[Path]] = defaultdict(set)
        self.observed_ranges: Dict[Path, Optional[List[Tuple[int, int]]]] = {}
        self._lines_cache: Dict[Path, List[str]] = {}

        paths = {Path(p.replace("\\", "/")) for p in ctx.observed_files if p}
        qualified = {p for p in paths if p.parent != Path(".")}
        self.basename_only = paths - qualified - {Path(p.name) for p in qualified}
        for path in qualified:
            cands = self._files(path) if self.on_disk else {path}
            if len(cands) == 1:
                self._register(cands.pop())
        if not self.on_disk:
            for path in self.basename_only:
                self._register(path)
        for raw_p, ranges in (ctx.observed_ranges or {}).items():
            if not raw_p:
                continue
            p_obj = Path(raw_p.replace("\\", "/"))
            for tgt in (self._files(p_obj) if self.on_disk else {p_obj}):
                if ranges is None:
                    self.observed_ranges[tgt] = None
                elif tgt not in self.observed_ranges:
                    self.observed_ranges[tgt] = list(ranges)
                elif self.observed_ranges[tgt] is not None:
                    self.observed_ranges[tgt].extend(ranges)

    @property
    def _context_depth(self) -> int:
        return int(getattr(self._local, "depth", 0))

    def __enter__(self) -> "ObservedSourceIndex":
        self._local.depth = self._context_depth + 1
        if self._codegraph is not None:
            self._codegraph.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._local.depth = max(0, self._context_depth - 1)
        if self._codegraph is not None:
            self._codegraph.__exit__(exc_type, exc, tb)
        return False

    def close(self) -> None:
        if self._owns_cg and self._codegraph is not None:
            self._codegraph.close()

    def _register(self, path: Path) -> None:
        self.observed.add(path)
        self.by_name[Path(path.name)].add(path)

    def _files(self, path: Path) -> Set[Path]:
        found: Set[Path] = set()
        if path.is_absolute():
            if path.is_file():
                found.add(path.resolve())
            return found
        for root in self.roots:
            cand = (root / path).resolve()
            try:
                cand.relative_to(root)
            except ValueError:
                continue
            if cand.is_file():
                found.add(cand)
        return found

    def _resolve_legacy_names(self) -> None:
        """Resolve basename-only entries into observed sets (caller must hold self._lock)."""
        if not self.basename_only:
            return
        found: Dict[Path, Set[Path]] = defaultdict(set)
        if self.repo_index is not None:
            for item in self.repo_index.all_files():
                bkey = Path(os.path.basename(item.rel_path))
                if bkey in self.basename_only:
                    found[bkey].update(self._files(Path(item.abs_path)))
        else:
            for root in self.roots:
                for folder, dirs, files in os.walk(root):
                    dirs[:] = [d for d in dirs if d not in DEFAULT_IGNORE_DIRS and not d.startswith(".")]
                    for name in files:
                        if (key := Path(name)) in self.basename_only:
                            found[key].update(self._files(Path(folder, name)))
        for paths in found.values():
            if len(paths) == 1:
                self._register(paths.pop())
        self.basename_only.clear()

    def match(self, ref: str) -> Optional[Path]:
        cleaned = (ref or "").strip().replace("\\", "/")
        if not cleaned:
            return None
        path = Path(cleaned)
        name = Path(path.name)
        with self._lock:
            if self.on_disk and name in self.basename_only:
                self._resolve_legacy_names()
            cands = self.by_name.get(name, set()) if path.parent == Path(".") else (self._files(path) if self.on_disk else {path})
            if len(cands) == 1 and (cand := next(iter(cands))) in self.observed:
                return cand
            if path.parent != Path("."):
                ref_parts = tuple(p.lower() for p in path.parts)
                if len(ref_parts) >= 2:
                    suffix_matches = [
                        obs for obs in self.by_name.get(name, set())
                        if len(obs.parts) >= len(ref_parts)
                        and tuple(p.lower() for p in obs.parts[-len(ref_parts):]) == ref_parts
                    ]
                    if len(suffix_matches) == 1:
                        return suffix_matches[0]
        return None

    def read_lines(self, source: Path) -> Optional[List[str]]:
        with self._lock:
            if source in self._lines_cache:
                return self._lines_cache[source]
        if self.repo_index is not None and (lines := self.repo_index.read_lines(str(source))) is not None:
            loaded = lines
        else:
            try:
                loaded = source.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                return None
        with self._lock:
            return self._lines_cache.setdefault(source, loaded)

    @staticmethod
    def merge_spans(spans: Sequence[Tuple[int, int]]) -> List[Tuple[int, int]]:
        valid = sorted((max(1, int(s)), max(1, int(e))) for s, e in spans if e >= s)
        if not valid:
            return []
        merged: List[Tuple[int, int]] = [valid[0]]
        for s, e in valid[1:]:
            if s <= merged[-1][1] + 1:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))
        return merged

    @classmethod
    def parse_excerpt_line_spans(cls, excerpt: str) -> List[Tuple[int, int]]:
        nums = [int(m.group(1)) for ln in (excerpt or "").splitlines() if (m := re.match(r"^\s*(\d+):\s", ln))]
        return cls.merge_spans([(n, n) for n in nums]) if nums else []

    def compute_unobserved_spans(self, visible_spans_by_file: Dict[str, Sequence[Tuple[int, int]]]) -> List[str]:
        summaries: List[str] = []
        for raw_file, raw_spans in visible_spans_by_file.items():
            vis = self.merge_spans(raw_spans)
            if not vis:
                continue
            source = self.match(raw_file)
            lines = self.read_lines(source) if (source is not None and self.on_disk) else None
            total = len(lines) if lines else 0
            vis_str = ", ".join(f"L{s}-{e}" if e > s else f"L{s}" for s, e in vis)
            if total <= 0:
                summaries.append(f"{raw_file}: judge-visible {vis_str} (total lines unknown)")
                continue
            unobs: List[Tuple[int, int]] = []
            cursor = 1
            for s, e in vis:
                if s > cursor:
                    unobs.append((cursor, min(total, s - 1)))
                cursor = max(cursor, e + 1)
            if cursor <= total:
                unobs.append((cursor, total))
            unobs_str = ", ".join(f"L{s}-{e}" if e > s else f"L{s}" for s, e in unobs) if unobs else "(none)"
            summaries.append(f"{raw_file}: judge-visible {vis_str} / total {total}; unobserved: {unobs_str}")
        return summaries

    @staticmethod
    def _is_trivial_bridge_line(line: str) -> bool:
        s = (line or "").strip()
        if not s:
            return True
        if s.startswith(("//", "/*", "*", "*/", "#", "--", "<!--", "-->", "@")):
            return True
        return bool(re.match(r"^</?(?:template|script|style)(?:\s[^>]*)?>$", s, re.I))

    def is_range_observed(self, source: Path, start: int, end: int, tolerance: int = 2) -> Tuple[bool, Optional[List[Tuple[int, int]]]]:
        if source not in self.observed_ranges or self.observed_ranges[source] is None:
            return True, None
        raw = sorted(self.observed_ranges[source] or [])
        if not raw:
            return False, []
        gap = max(1, int(tolerance))
        disk_lines: Optional[List[str]] = None
        merged: List[Tuple[int, int]] = [raw[0]]
        for rs, re_ln in raw[1:]:
            can_bridge = rs <= merged[-1][1] + gap
            if not can_bridge and self.on_disk and 0 < (rs - merged[-1][1] - 1) <= 12:
                if disk_lines is None:
                    disk_lines = self.read_lines(source) or []
                if disk_lines and rs - 1 <= len(disk_lines):
                    between = disk_lines[merged[-1][1]: rs - 1]
                    can_bridge = all(self._is_trivial_bridge_line(ln) for ln in between)
            if can_bridge:
                merged[-1] = (merged[-1][0], max(merged[-1][1], re_ln))
            else:
                merged.append((rs, re_ln))
        for rs, re_ln in merged:
            if start >= rs - tolerance and end <= re_ln + tolerance:
                return True, merged
        return False, merged

    def _find_enclosing_node(self, source: Path, line_no: int) -> Optional[Tuple[int, int]]:
        if self._codegraph is None or not self._codegraph.is_indexed():
            return None
        try:
            rel = source.relative_to(self.project_root).as_posix() if self.project_root else source.as_posix()
        except ValueError:
            rel = source.as_posix()
        return self._codegraph.find_enclosing_node(rel, line_no)

    def extract_excerpt(
        self,
        anchor: Optional[CodeAnchor],
        radius: int = 5,
        max_lines: int = 40,
        *,
        expand_enclosing: bool = False,
    ) -> Optional[str]:
        if not self.on_disk or anchor is None or not anchor.file or anchor.grounding == "inferred":
            return None
        source = self.match(anchor.file)
        if source is None or not (lines := self.read_lines(source)):
            return None
        total, start, end = len(lines), anchor.line_start, anchor.line_end
        if start is not None:
            e_base = end if (end is not None and end >= start) else start
            if start < 1 or start > total:
                return None
            if expand_enclosing and (enc := self._find_enclosing_node(source, start)) is not None:
                ns, ne = min(max(1, enc[0]), start), max(min(total, enc[1]), e_base)
                steps = 0
                while ns > 1 and steps < 6 and lines[ns - 2].strip().startswith("@"):
                    ns -= 1
                    steps += 1
                if ne - ns + 1 <= max_lines:
                    return "\n".join(f"{ln}: {lines[ln - 1]}" for ln in range(ns, ne + 1))
                cite_len = e_base - start + 1
                if cite_len >= max_lines:
                    we = min(total, start + max(1, max_lines) - 1)
                    return "\n".join(f"{ln}: {lines[ln - 1]}" for ln in range(start, we + 1))
                head_budget = max(0, max_lines - cite_len - 2)
                he = min(start - 1, ns + min(11, head_budget) - 1) if (start > ns and head_budget > 0) else (ns - 1)
                pad = max(0, (max_lines - (max(0, he - ns + 1) + cite_len)) // 2)
                ws = max(he + 1, start - min(max(0, radius), pad))
                rem = max(1, max_lines - (max(0, he - ns + 1) if he >= ns else 0))
                we = min(ne, max(e_base, min(ne, e_base + min(max(0, radius), pad))), ws + rem - 1)
                if we < e_base:
                    we = min(ne, e_base)
                    ws = max(he + 1, we - rem + 1)
                parts = [f"{ln}: {lines[ln - 1]}" for ln in range(ns, he + 1)] if he >= ns else []
                if ws <= we:
                    if he >= ns and ws > he + 1:
                        parts.append("... (方法体中间省略)")
                    parts.extend(f"{ln}: {lines[ln - 1]}" for ln in range(ws, we + 1))
                return "\n".join(parts)
            s_idx = max(1, start - max(0, radius))
            e_idx = min(total, e_base + max(0, radius), s_idx + max(1, max_lines) - 1)
        elif anchor.symbol and anchor.symbol.strip():
            tok = re.compile(r"(?<![\w$])" + re.escape(anchor.symbol.strip()) + r"(?![\w$])")
            if (hit := next((i for i, ln in enumerate(lines, 1) if tok.search(ln)), None)) is None:
                return None
            s_idx = max(1, hit - max(0, radius))
            e_idx = min(total, hit + max(0, radius), s_idx + max(1, max_lines) - 1)
        else:
            return None
        return "\n".join(f"{ln}: {lines[ln - 1]}" for ln in range(s_idx, e_idx + 1))


# ---------------------------------------------------------------------------
# Report Merging & Tier Tagging (Single Place)
# ---------------------------------------------------------------------------

def ensure_critic_report(payload: Any) -> CriticReport:
    if isinstance(payload, CriticReport):
        return payload.model_copy(deep=True)
    return CriticReport(
        passed=False,
        memory_safe=False,
        issues=["未执行校验"],
        findings=[
            CriticFinding(
                code="CRITIC_NOT_RUN",
                severity="ISSUE",
                stage="STAGE1_SRS",
                message="未执行校验",
                blocks_memory=True,
            )
        ],
    )


def merge_findings(rep: CriticReport, new_findings: Sequence[CriticFinding]) -> None:
    if not new_findings:
        return
    existing = {(f.code, f.severity, f.stage, f.message) for f in rep.findings}
    added_issues = 0
    for f in new_findings:
        key = (f.code, f.severity, f.stage, f.message)
        if key in existing:
            continue
        existing.add(key)
        rep.findings.append(f)
        if f.severity == "ISSUE":
            rep.issues.append(f.message)
            added_issues += 1
        elif f.severity == "WARNING":
            rep.warnings.append(f.message)
    rep.passed = len(rep.issues) == 0
    rep.memory_safe = rep.passed and not any(f.blocks_memory for f in rep.findings)
    if added_issues:
        rep.grounding_score = round(max(0.0, rep.grounding_score - 0.15 * added_issues), 2)


def apply_verification_tiers(asset: FeatureAsset, sem_report: Optional[SemanticReport]) -> None:
    supported = {
        (v.rule_id or "").strip().upper()
        for v in (sem_report.verdicts if sem_report else [])
        if v.verdict == "SUPPORTED"
    }
    for idx, rule in enumerate(asset.business_rules, 1):
        if rule.verification_tier == "EXECUTED":
            continue
        atxt = (rule.code_anchor or "").strip()
        rid_u = (rule.rule_id or f"BR_{idx:03d}").strip().upper()
        if "契约推演" in atxt or (not atxt and rule.anchor is None):
            rule.verification_tier = "INFERRED"
        elif rid_u in supported:
            rule.verification_tier = "SEMANTIC"
        else:
            rule.verification_tier = "ANCHOR"


# ---------------------------------------------------------------------------
# Deterministic Tier-1 Rules + 3 Language-Agnostic rule_lint Checks
# ---------------------------------------------------------------------------

def _check_non_empty_core(asset: FeatureAsset, ctx: EvidenceContext, _sources: ObservedSourceIndex) -> List[CriticFinding]:
    out: List[CriticFinding] = []
    if not asset.business_rules:
        out.append(CriticFinding(
            code="EMPTY_RULES", severity="ISSUE", stage="STAGE1_SRS",
            message="未生成任何业务规则 (business_rules 为空)。", blocks_memory=True,
        ))
    if ctx.require_test_cases and not asset.test_cases:
        out.append(CriticFinding(
            code="EMPTY_TEST_CASES", severity="ISSUE", stage="STAGE2_CASES",
            message="未生成任何测试用例 (test_cases 为空)。", blocks_memory=True,
        ))
    return out


def _evaluate_anchor_grounding(
    asset: FeatureAsset,
    ctx: EvidenceContext,
    sources: ObservedSourceIndex,
) -> Tuple[List[CriticFinding], int, int, int]:
    findings: List[CriticFinding] = []
    total_anchors = grounded_anchors = source_rule_count = 0

    def _reject(code: str, msg: str) -> None:
        findings.append(CriticFinding(code=code, severity="ISSUE", stage="STAGE1_SRS", message=msg, blocks_memory=True))

    for idx, rule in enumerate(asset.business_rules, 1):
        rid = rule.rule_id or f"BR_{idx:03d}"
        structured = rule.anchor
        is_inferred = ("契约推演" in (rule.code_anchor or "")) or bool(structured and structured.grounding == "inferred")
        refs = CodeAnchor.parse_all(rule.code_anchor or "")
        if not refs and structured and structured.file:
            refs = [structured]
        if not refs and not is_inferred:
            total_anchors += 1
            _reject("MISSING_SOURCE_ANCHOR", f"规则 {rid} 缺少可核验的源码位置，请补查并引用实际文件。")
            continue

        rule_has_source = False
        for ref in refs:
            total_anchors += 1
            source = sources.match(ref.file)
            if source is None:
                _reject("UNOBSERVED_ANCHOR", f"规则 {rid} 的源码文件 '{ref.file}' 未能唯一对应本轮观察到的文件。")
                continue
            if sources.on_disk and (ref.line_start is not None or ref.line_end is not None or ref.symbol):
                lines = sources.read_lines(source)
                if lines is None:
                    _reject("UNOBSERVED_ANCHOR", f"规则 {rid} 的源码文件 '{ref.file}' 当前不可读取。")
                    continue
                s_ln = ref.line_start
                e_ln = ref.line_end if ref.line_end is not None else s_ln
                if s_ln is not None or e_ln is not None:
                    if s_ln is None or not 1 <= s_ln <= (e_ln or 0) <= len(lines):
                        _reject("ANCHOR_LINE_OUT_OF_RANGE", f"规则 {rid} 的源码行区间 '{ref.file}:{s_ln}-{e_ln}' 无效，文件共有 {len(lines)} 行。")
                        continue
                    ok_rng, seen = sources.is_range_observed(source, s_ln, e_ln)
                    if not ok_rng:
                        fmt = ", ".join(f"L{rs}-L{re_l}" for rs, re_l in (seen or []))
                        _reject(
                            "ANCHOR_LINE_UNOBSERVED",
                            f"规则 {rid} 引用了 '{ref.file}:{s_ln}-{e_ln}'，但本轮仅观察过该文件的行区间 {fmt}，请先调 read_code_lines 核实后再引用。",
                        )
                        continue
                    lines = lines[s_ln - 1: e_ln]
                if sym := ref.symbol.strip():
                    tok = re.compile(r"(?<![\w$])" + re.escape(sym) + r"(?![\w$])")
                    if not any(tok.search(ln) for ln in lines):
                        _reject("ANCHOR_SYMBOL_NOT_FOUND", f"规则 {rid} 的符号 '{sym}' 未出现在 '{ref.file}' 的引用范围内。")
                        continue
            grounded_anchors += 1
            if not is_inferred and ref.grounding != "inferred":
                rule_has_source = True
        if rule_has_source:
            source_rule_count += 1

    return findings, total_anchors, grounded_anchors, source_rule_count


def _check_pseudo_ui_inputs(asset: FeatureAsset, _ctx: EvidenceContext, _sources: ObservedSourceIndex) -> List[CriticFinding]:
    return [
        CriticFinding(
            code="PSEUDO_UI_INPUT",
            severity="ISSUE",
            stage="STAGE2_CASES",
            blocks_memory=True,
            message=f"测试用例 {tc.case_id or f'TC_{i:03d}'} ('{tc.title}') 疑似将前端内部 UI/Loading 状态变量作为用户输入项，请改为真实用户交互。",
        )
        for i, tc in enumerate(asset.test_cases, 1)
        if PSEUDO_INPUT_RE.search(f"{tc.title} {tc.input_and_steps}")
    ]


def _check_external_backend_honesty(asset: FeatureAsset, ctx: EvidenceContext, _sources: ObservedSourceIndex) -> List[CriticFinding]:
    has_be = any(s.matched for s in ctx.backend_slices) or any(
        (p or "").replace("\\", "/").lower().endswith(BACKEND_EXTS) for p in ctx.observed_files
    )
    if not (ctx.network_calls and not has_be):
        return []
    return [
        CriticFinding(
            code="FABRICATED_BACKEND_LINE",
            severity="ISSUE",
            stage="STAGE1_SRS",
            blocks_memory=True,
            message=f"规则 {r.rule_id} 声称存在本地后端源码行号 ({r.code_anchor})，但当前后端无本地源码匹配，请修正。",
        )
        for r in asset.business_rules
        if r.tier == "BACKEND_SERVICE" and _BACKEND_LINE_REF_RE.search(r.code_anchor or "")
    ]


def _check_write_endpoints_and_rule_refs(asset: FeatureAsset, ctx: EvidenceContext, _sources: ObservedSourceIndex) -> List[CriticFinding]:
    if not ctx.require_test_cases:
        return []
    findings: List[CriticFinding] = []
    text = (
        " ".join(f"{r.description} {r.code_anchor}" for r in asset.business_rules) + " "
        + " ".join(f"{tc.title} {tc.input_and_steps} {tc.expected_db}" for tc in asset.test_cases)
    ).lower()
    missing: List[str] = []
    for c in ctx.network_calls:
        segs = [s for s in c.path.strip("/").lower().split("/") if s and not s.startswith("{")]
        tail = segs[-1] if segs else ""
        stem = tail[:-3] if tail.endswith(".do") else (tail[:-7] if tail.endswith(".action") else tail)
        if (stem in CRITICAL_ENDPOINT_STEMS or (c.method or "").upper() in ("PUT", "DELETE", "PATCH")) and (
            not stem or stem not in text
        ) and c.path.lower() not in text:
            missing.append(f"{c.method} {c.path}")
    if missing:
        findings.append(CriticFinding(
            code="MISSING_WRITE_ENDPOINT", severity="WARNING", stage="STAGE2_CASES",
            message=f"以下关键变更/认证接口未在用例描述中显式体现: {', '.join(missing[:6])}",
        ))

    valid_ids = {(r.rule_id or f"BR_{i:03d}").strip().upper() for i, r in enumerate(asset.business_rules, 1)}
    dangling: List[str] = []
    for tc in asset.test_cases:
        for rid in tc.related_rules:
            rn = (rid or "").strip().upper()
            if rn and valid_ids and rn not in valid_ids and rid not in dangling:
                dangling.append(rid)
    if dangling:
        findings.append(CriticFinding(
            code="DANGLING_RULE_REF", severity="WARNING", stage="STAGE2_CASES",
            message=f"测试用例关联了不存在的业务规则编号: {', '.join(dangling[:6])}",
        ))
    return findings


def _check_actor_grounding(asset: FeatureAsset, ctx: EvidenceContext, _sources: ObservedSourceIndex) -> List[CriticFinding]:
    if not asset.sub_use_cases:
        return []
    corpus_l = (ctx.source_corpus or "").lower()
    known_l = [r.strip().lower() for r in ctx.known_roles if r and r.strip()]
    flagged: List[str] = []
    for uc in asset.sub_use_cases:
        raw = (uc.actors or "").strip()
        if not raw or raw in ("-", "无", "用户"):
            continue
        for part in re.split(r"[、,，;；/]+", raw):
            tok = re.sub(r"[（(][^）)]*[）)]", "", part).strip()
            if (
                not tok or len(tok) < 2 or tok in ("用户", "操作人", "前端", "后端")
                or any(h in tok for h in GENERIC_ACTOR_HINTS)
                or re.search(r"[A-Za-z0-9_]+[:_][A-Za-z0-9_]+", tok)
            ):
                continue
            tl = tok.lower()
            if (known_l and any(kr == tl or kr in tl or tl in kr for kr in known_l)) or (corpus_l and tl in corpus_l):
                continue
            if tok not in flagged:
                flagged.append(tok)
    if not flagged:
        return []
    msg = (
        f"参与者包含超出已知权限快照且未在源码出现的具体岗位称谓: {', '.join(flagged[:6])}"
        if known_l
        else f"未提供角色快照且源码未出现以下具体岗位称谓: {', '.join(flagged[:6])}；建议改为通用已登录用户描述。"
    )
    return [CriticFinding(code="UNGROUNDED_ACTOR", severity="WARNING", stage="STAGE1_SRS", message=msg, blocks_memory=True)]


def _check_contract_coverage(asset: FeatureAsset, ctx: EvidenceContext, _sources: ObservedSourceIndex) -> List[CriticFinding]:
    out: List[CriticFinding] = []
    if ctx.network_calls and (asset.api_contracts or asset.sub_use_cases):
        existing = {c.endpoint.strip().lower() for c in asset.api_contracts if c.endpoint}
        missing = list(dict.fromkeys(
            f"{c.method} {c.path}".strip()
            for c in ctx.network_calls
            if f"{c.method} {c.path}".strip().lower() not in existing
        ))
        if missing:
            out.append(CriticFinding(
                code="MISSING_API_CONTRACT", severity="WARNING", stage="STAGE1_SRS",
                message=f"以下已实证网络接口未在 api_contracts 中列出: {', '.join(missing[:6])}",
            ))
    return out


def run_rule_lint(
    asset: FeatureAsset,
    ctx: EvidenceContext,
    *,
    sources: Optional[ObservedSourceIndex] = None,
) -> Tuple[List[CriticFinding], Dict[str, Any]]:
    """Run 3 strictly language-agnostic static rule-to-anchor alignment checks."""
    if not asset.business_rules:
        return [], {"total_warnings": 0, "by_code": {}}
    if sources is None:
        with ObservedSourceIndex(ctx) as own:
            return run_rule_lint(asset, ctx, sources=own)

    findings: List[CriticFinding] = []
    by_code: Dict[str, List[str]] = {}

    def _add(code: str, rid: str, msg: str) -> None:
        by_code.setdefault(code, []).append(rid)
        findings.append(CriticFinding(code=code, severity="WARNING", stage="STAGE1_SRS", blocks_memory=False, message=msg))

    for idx, rule in enumerate(asset.business_rules, 1):
        rid = (rule.rule_id or f"BR_{idx:03d}").strip()
        desc = (rule.description or "").strip()
        if not desc:
            continue
        refs = [r for r in CodeAnchor.parse_all(rule.code_anchor or "") if r.file and r.grounding != "inferred"]
        if not refs and rule.anchor is not None and rule.anchor.file and rule.anchor.grounding != "inferred":
            refs = [rule.anchor]
        anchor_cnt = len(refs)

        if "契约推演" not in desc and anchor_cnt <= 1 and _GLOBAL_QUANT_RE.search(desc) and _GLOBAL_DOMAIN_RE.search(desc):
            _add("RULE_LINT_GLOBAL_CLAIM", rid, f"[RULE_LINT_GLOBAL_CLAIM] 规则 {rid} 含全量泛化断言但仅关联 {anchor_cnt} 个锚点，请缩小作用域或补全锚点。")

        clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(desc) if c and c.strip()]
        if len(clauses) >= 3 and anchor_cnt <= 1:
            _add("RULE_LINT_COMPOUND_SINGLE_ANCHOR", rid, f"[RULE_LINT_COMPOUND_SINGLE_ANCHOR] 规则 {rid} 含 {len(clauses)} 个子句但仅关联 {anchor_cnt} 个锚点，建议拆分为原子规则。")

        if _NUMBER_RE.search(desc) and refs and sources.on_disk:
            for ref in refs[:2]:
                f_path = sources.match(ref.file)
                lines = sources.read_lines(f_path) if f_path is not None else None
                if not lines:
                    continue
                s_ln = max(1, ref.line_start or 1)
                e_ln = min(len(lines), ref.line_end or s_ln)
                anchor_text = "\n".join(lines[s_ln - 1: e_ln])
                consts = list(dict.fromkeys(c for c in _CONST_NAME_RE.findall(anchor_text) if c not in _CONST_BLACKLIST))
                if not consts:
                    continue
                for cname in consts[:3]:
                    def_pat = re.compile(rf"\b{re.escape(cname)}\s*[:=](?!=)")
                    hit_ln = next((i for i, ln in enumerate(lines, 1) if def_pat.search(ln)), None)
                    if hit_ln is not None and not (s_ln - 2 <= hit_ln <= e_ln + 2):
                        _add("RULE_LINT_MISSING_CONST_DEF", rid, f"[RULE_LINT_MISSING_CONST_DEF] 规则 {rid} 引用常量 {cname}（定义于 {ref.file}:{hit_ln}），当前锚点未覆盖其定义行。")
                        break

    return findings, {
        "total_warnings": len(findings),
        "by_code": {k: {"count": len(v), "rule_ids": v} for k, v in by_code.items()},
    }


class CriticValidator:
    """Tier-1 deterministic grounding and structural verification gate."""

    DEFAULT_RULES: Tuple[CriticRule, ...] = (
        _check_non_empty_core,
        _check_pseudo_ui_inputs,
        _check_external_backend_honesty,
        _check_write_endpoints_and_rule_refs,
        _check_actor_grounding,
        _check_contract_coverage,
    )

    @classmethod
    def verify(
        cls,
        asset: FeatureAsset,
        ctx: EvidenceContext,
        *,
        sources: Optional[ObservedSourceIndex] = None,
    ) -> CriticReport:
        if sources is None:
            with ObservedSourceIndex(ctx) as own_sources:
                return cls.verify(asset, ctx, sources=own_sources)

        findings: List[CriticFinding] = []
        anchor_findings, tot, ok, src_rule_cnt = _evaluate_anchor_grounding(asset, ctx, sources)
        findings.extend(anchor_findings)

        for rule_fn in cls.DEFAULT_RULES:
            findings.extend(rule_fn(asset, ctx, sources))

        if asset.business_rules and src_rule_cnt == 0:
            if ctx.has_high_anomalies:
                findings.append(CriticFinding(
                    code="HIGH_ANOMALY_ALL_INFERRED", severity="ISSUE", stage="STAGE1_SRS", blocks_memory=True,
                    message="页面存在高优先级静态盲区，但全部业务规则均为【契约推演】，请先调用只读工具精读真实源码。",
                ))
            else:
                findings.append(CriticFinding(
                    code="ALL_RULES_INFERRED", severity="WARNING", stage="STAGE1_SRS", blocks_memory=True,
                    message="全部业务规则均为【契约推演】，缺乏源码实证锚点，暂不写入实证记忆。",
                ))

        lint_findings, lint_summary = run_rule_lint(asset, ctx, sources=sources)
        findings.extend(lint_findings)

        issues = [f.message for f in findings if f.severity == "ISSUE"]
        warnings = [f.message for f in findings if f.severity == "WARNING"]
        score = round(ok / tot, 2) if tot > 0 else 0.0
        if issues:
            score = round(max(0.0, score - 0.15 * len(issues)), 2)
        passed = len(issues) == 0
        return CriticReport(
            passed=passed,
            memory_safe=passed and not any(f.blocks_memory for f in findings),
            issues=issues,
            warnings=warnings,
            findings=findings,
            grounding_score=score,
            rule_lint_summary=lint_summary,
        )
