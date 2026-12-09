"""Pluggable Critic grounding and verification gate engine."""
from __future__ import annotations

import os
import re
import sqlite3
from abc import ABC, abstractmethod
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from pydantic import BaseModel, Field

from ..client.base import NetworkCall
from ..graph.graph_slicer import BackendSlice
from ..languages import BACKEND_CODE_EXTS, BACKEND_LINE_REF_PATTERN
from ..model.entities import CODE_FILE_PATTERN, CRITIC_GATE_VERSION, CodeAnchor, FeatureAsset
from ..utils import DEFAULT_IGNORE_DIRS


class CriticFinding(BaseModel):
    code: str = Field(description="规范化发现码")
    severity: str = Field(default="ISSUE", description="ISSUE | WARNING")
    stage: str = Field(default="STAGE1_SRS", description="STAGE1_SRS | STAGE2_CASES")
    message: str = Field(description="可读诊断说明")
    blocks_memory: bool = Field(default=False, description="是否阻断本轮事实写入项目实证记忆")


class CriticReport(BaseModel):
    gate_version: str = CRITIC_GATE_VERSION
    passed: bool = True
    memory_safe: bool = Field(default=True, description="是否允许写入实证项目记忆（无 ISSUE 且无阻断级幻觉告警）")
    issues: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    findings: List[CriticFinding] = Field(default_factory=list)
    grounding_score: float = Field(default=1.0, description="实证锚点命中率 (0.0 ~ 1.0)")
    rule_lint_summary: Dict[str, Any] = Field(default_factory=dict, description="Wave-2 规则-锚点对齐静态 Lint 统计")

    def stage_issues(self, stage: str) -> List[str]:
        return [f.message for f in self.findings if f.severity == "ISSUE" and f.stage == stage]


@dataclass
class EvidenceContext:
    observed_files: Set[str] = field(default_factory=set)
    observed_ranges: Dict[str, Optional[List[Tuple[int, int]]]] = field(default_factory=dict)
    network_calls: List[NetworkCall] = field(default_factory=list)
    backend_slices: List[BackendSlice] = field(default_factory=list)
    require_test_cases: bool = True
    unresolved_dict_codes: List[str] = field(default_factory=list)
    known_roles: List[str] = field(default_factory=list)
    source_corpus: str = ""
    project_root: Optional[str] = None
    client_root: Optional[str] = None
    repo_index: Optional[Any] = None
    has_high_anomalies: bool = False
    supplemental_context: str = ""

    def with_updates(self, **kwargs) -> "EvidenceContext":
        data = {
            "observed_files": set(self.observed_files),
            "observed_ranges": {k: (None if v is None else list(v)) for k, v in self.observed_ranges.items()},
            "network_calls": list(self.network_calls),
            "backend_slices": list(self.backend_slices),
            "require_test_cases": self.require_test_cases,
            "unresolved_dict_codes": list(self.unresolved_dict_codes),
            "known_roles": list(self.known_roles),
            "source_corpus": self.source_corpus,
            "project_root": self.project_root,
            "client_root": self.client_root,
            "repo_index": self.repo_index,
            "has_high_anomalies": self.has_high_anomalies,
            "supplemental_context": self.supplemental_context,
        }
        data.update(kwargs)
        return EvidenceContext(**data)


CriticRule = Callable[[FeatureAsset, EvidenceContext], List[CriticFinding]]


class IVerifier(ABC):
    name: str = "custom_verifier"
    @abstractmethod
    def verify(self, asset: FeatureAsset, ctx: EvidenceContext) -> List[CriticFinding]:
        raise NotImplementedError


FILE_REF_REGEX = re.compile(CODE_FILE_PATTERN)
PSEUDO_INPUT_REGEX = re.compile(
    r"(?:将|把|设置|输入)\s*(?:变量|字段|属性)?\s*(?:width|height|show|loading|isLoading|spinning|visible|dialogVisible|modalVisible|drawerVisible|collapsed|activeTab|isEdit|showModal|showDialog|openModal)\s*(?:设置为|设为|改为|=|为)\s*(?:\d+|true|false|null|空)",
    re.I,
)
HALLUCINATED_ENUM_HINT_REGEX = re.compile(r"(?:如|例如|包括|可选值|枚举值|选项)\s*[：:]\s*[^，。；\n]{2,}")
GENERIC_ACTOR_HINTS = ("已登录用户", "登录用户", "匿名", "免登录", "访客", "所有用户", "普通用户", "权限管理动态配置", "访问权限", "系统", "定时任务", "后台任务", "调用方", "外部应用", "第三方")
CRITICAL_ENDPOINT_STEMS = frozenset({"save", "delete", "update", "dologin", "login", "add", "create", "remove", "deletebatch", "batchdelete", "submit", "publish", "approve", "reject", "export", "import", "upload", "saveorupdate", "edit"})


class ObservedSourceIndex:
    """Index observed source paths and merged line spans by physical file identity."""

    def __init__(self, ctx: EvidenceContext):
        self.repo_index = ctx.repo_index
        self.on_disk = bool(ctx.project_root or ctx.client_root)
        self.project_root = Path(ctx.project_root).resolve() if ctx.project_root and Path(ctx.project_root).is_dir() else None
        self.roots = {Path(r).resolve() for r in (ctx.project_root, ctx.client_root) if r and Path(r).is_dir()}
        dbp = (self.project_root / ".codegraph" / "codegraph.db") if self.project_root else None
        self._db_path: Optional[Path] = dbp if (dbp and dbp.is_file()) else None
        self.observed: Set[Path] = set()
        self.by_name: Dict[Path, Set[Path]] = defaultdict(set)
        self.observed_ranges: Dict[Path, Optional[List[Tuple[int, int]]]] = {}
        self._lines_cache: Dict[Path, List[str]] = {}
        self._db_conn: Optional[sqlite3.Connection] = None
        self._enclosing_cache: Dict[Tuple[Path, int], Optional[Tuple[int, int]]] = {}
        self._context_depth = 0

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

    def close(self) -> None:
        """Close any cached read-only SQLite connection held by this index."""
        if self._db_conn is not None:
            try:
                self._db_conn.close()
            except Exception:
                pass
            finally:
                self._db_conn = None

    def __enter__(self) -> "ObservedSourceIndex":
        self._context_depth += 1
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        # 退出最外层上下文时必定释放 SQLite 句柄，避免 Windows 下临时目录文件锁冲突。
        self._context_depth = max(0, self._context_depth - 1)
        if self._context_depth == 0:
            self.close()
        return False

    @staticmethod
    def _open_readonly_sqlite(db_path: Path) -> sqlite3.Connection:
        try:
            return sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        except sqlite3.Error:
            return sqlite3.connect(str(db_path))

    def _connect(self) -> Optional[sqlite3.Connection]:
        if self._db_path is None:
            return None
        if self._context_depth > 0:
            if self._db_conn is None:
                self._db_conn = self._open_readonly_sqlite(self._db_path)
            return self._db_conn
        return self._open_readonly_sqlite(self._db_path)

    def _register(self, path: Path) -> None:
        self.observed.add(path)
        self.by_name[Path(path.name)].add(path)

    def _files(self, path: Path) -> Set[Path]:
        if ".." in path.parts:
            return set()
        found = set()
        for root in self.roots:
            try:
                actual = (root / path).resolve()
                if actual.is_relative_to(root) and actual.is_file():
                    found.add(actual)
            except (OSError, RuntimeError):
                continue
        return found

    def _resolve_legacy_names(self) -> None:
        found: Dict[Path, Set[Path]] = defaultdict(set)
        if self.repo_index is not None:
            for item in self.repo_index.all_files():
                # Match case-sensitively on basename against self.basename_only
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
        path = Path(ref.replace("\\", "/"))
        if ".." in path.parts:
            return None
        name = Path(path.name)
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
        if source not in self._lines_cache:
            if self.repo_index is not None and (lines := self.repo_index.read_lines(str(source))) is not None:
                self._lines_cache[source] = lines
            else:
                try:
                    self._lines_cache[source] = source.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    return None
        return self._lines_cache[source]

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
        nums: List[int] = []
        for ln in (excerpt or "").splitlines():
            if m := re.match(r"^\s*(\d+):\s", ln):
                nums.append(int(m.group(1)))
        if not nums:
            return []
        return cls.merge_spans([(n, n) for n in nums])

    def compute_unobserved_spans(self, visible_spans_by_file: Dict[str, Sequence[Tuple[int, int]]]) -> List[str]:
        """Format judge-visible vs unobserved line spans per file against total disk lines."""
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
        if re.match(r"^</?(?:template|script|style)(?:\s[^>]*)?>$", s, re.I):
            return True
        return False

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
                    between = disk_lines[merged[-1][1]:rs - 1]
                    can_bridge = all(self._is_trivial_bridge_line(ln) for ln in between)
            if can_bridge:
                merged[-1] = (merged[-1][0], max(merged[-1][1], re_ln))
            else:
                merged.append((rs, re_ln))
        for rs, re_ln in merged:
            if start >= rs - tolerance and end <= re_ln + tolerance:
                return True, None
        return False, merged

    def _find_enclosing_node(self, source: Path, line_no: int) -> Optional[Tuple[int, int]]:
        cache_key = (source, line_no)
        if cache_key in self._enclosing_cache:
            return self._enclosing_cache[cache_key]
        if self._db_path is None or self.project_root is None:
            self._enclosing_cache[cache_key] = None
            return None
        try:
            rel = source.relative_to(self.project_root).as_posix()
        except ValueError:
            rel = source.as_posix()
        conn = None
        persistent = self._context_depth > 0
        try:
            conn = self._connect()
            if conn is None:
                self._enclosing_cache[cache_key] = None
                return None
            row = conn.execute(
                "SELECT start_line, end_line FROM nodes WHERE kind IN ('method','function','constructor','route') "
                "AND start_line <= ? AND end_line >= ? AND (replace(file_path,'\\','/') = ? OR replace(file_path,'\\','/') LIKE ?) "
                "ORDER BY (end_line - start_line) ASC LIMIT 1",
                (line_no, line_no, rel, f"%/{source.name}"),
            ).fetchone()
            result: Optional[Tuple[int, int]] = None
            if row and row[0] and row[1] and int(row[1]) >= int(row[0]):
                result = (int(row[0]), int(row[1]))
            self._enclosing_cache[cache_key] = result
            return result
        except Exception:
            return None
        finally:
            if conn is not None and not persistent:
                try:
                    conn.close()
                except Exception:
                    pass

    def extract_excerpt(self, anchor: Optional[CodeAnchor], radius: int = 5, max_lines: int = 40, *, expand_enclosing: bool = False) -> Optional[str]:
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
                # 只向外扩展上下文，绝不将引用区间 [start, e_base] 反向截短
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


def check_non_empty_core(asset: FeatureAsset, ctx: EvidenceContext) -> List[CriticFinding]:
    out: List[CriticFinding] = []
    if not asset.business_rules:
        out.append(CriticFinding(code="EMPTY_RULES", severity="ISSUE", stage="STAGE1_SRS", message="未生成任何业务规则 (business_rules 为空)。", blocks_memory=True))
    if ctx.require_test_cases and not asset.test_cases:
        out.append(CriticFinding(code="EMPTY_TEST_CASES", severity="ISSUE", stage="STAGE2_CASES", message="未生成任何测试用例 (test_cases 为空)。", blocks_memory=True))
    return out


def _evaluate_anchor_grounding(
    asset: FeatureAsset,
    ctx: EvidenceContext,
    sources: Optional[ObservedSourceIndex] = None,
) -> Tuple[List[CriticFinding], int, int, int]:
    if sources is None:
        with ObservedSourceIndex(ctx) as own_sources:
            return _evaluate_anchor_grounding(asset, ctx, sources=own_sources)
    findings: List[CriticFinding] = []
    total_anchors, grounded_anchors, source_rule_count = 0, 0, 0
    reject = lambda code, msg: findings.append(CriticFinding(code=code, severity="ISSUE", stage="STAGE1_SRS", message=msg, blocks_memory=True))

    for i, rule in enumerate(asset.business_rules, 1):
        rid, structured = rule.rule_id or f"BR_{i:03d}", rule.anchor
        is_inferred = ("契约推演" in (rule.code_anchor or "")) or bool(structured and structured.grounding == "inferred")
        if structured and structured.file and rule.code_anchor == structured.format_str():
            refs = [structured]
        else:
            refs = CodeAnchor.references(rule.code_anchor or "")
            if structured and structured.file and structured not in refs:
                refs.append(structured)
        if not refs and not (structured and structured.grounding == "inferred"):
            total_anchors += 1
            reject("MISSING_SOURCE_ANCHOR", f"规则 {rid} 缺少可核验的源码位置，请补查并引用实际文件。")
        rule_has_source = False
        for ref in refs:
            total_anchors += 1
            if (source := sources.match(ref.file)) is None:
                reject("UNOBSERVED_ANCHOR", f"规则 {rid} 的源码文件 '{ref.file}' 未能唯一对应本轮观察到的文件。")
                continue
            if sources.on_disk and (ref.line_start is not None or ref.line_end is not None or ref.symbol):
                if (lines := sources.read_lines(source)) is None:
                    reject("UNOBSERVED_ANCHOR", f"规则 {rid} 的源码文件 '{ref.file}' 当前不可读取。")
                    continue
                start, end = ref.line_start, (ref.line_end if ref.line_end is not None else ref.line_start)
                if start is not None or end is not None:
                    if start is None or not 1 <= start <= end <= len(lines):
                        reject("ANCHOR_LINE_OUT_OF_RANGE", f"规则 {rid} 的源码行区间 '{ref.file}:{start}-{end}' 无效，文件共有 {len(lines)} 行。")
                        continue
                    ok_rng, seen = sources.is_range_observed(source, start, end)
                    if not ok_rng:
                        fmt = ", ".join(f"L{rs}-L{re_ln}" for rs, re_ln in (seen or []))
                        reject("ANCHOR_LINE_UNOBSERVED", f"规则 {rid} 引用了 '{ref.file}:{start}-{end}'，但本轮仅观察过该文件的行区间 {fmt}，请先调用 read_code_lines 核实该区段代码后再引用。")
                        continue
                    lines = lines[start - 1:end]
                if sym := ref.symbol.strip():
                    tok = re.compile(r"(?<![\w$])" + re.escape(sym) + r"(?![\w$])")
                    if not any(tok.search(ln) for ln in lines):
                        reject("ANCHOR_SYMBOL_NOT_FOUND", f"规则 {rid} 的符号 '{sym}' 未出现在 '{ref.file}' 的引用范围内。")
                        continue
            grounded_anchors += 1
            if not is_inferred and ref.grounding != "inferred":
                rule_has_source = True
        if rule_has_source:
            source_rule_count += 1
    return findings, total_anchors, grounded_anchors, source_rule_count


def check_anchor_grounding(asset: FeatureAsset, ctx: EvidenceContext) -> List[CriticFinding]:
    return _evaluate_anchor_grounding(asset, ctx)[0]


def check_pseudo_ui_inputs(asset: FeatureAsset, ctx: EvidenceContext) -> List[CriticFinding]:
    return [
        CriticFinding(
            code="PSEUDO_UI_INPUT", severity="ISSUE", stage="STAGE2_CASES", blocks_memory=True,
            message=f"测试用例 {tc.case_id or f'TC_{i:03d}'} ('{tc.title}') 疑似将前端内部 UI/Loading 状态变量作为用户手动输入项，请改为真实的用户交互触发条件（如点击提交按钮后的禁用状态检查）。",
        )
        for i, tc in enumerate(asset.test_cases, 1) if PSEUDO_INPUT_REGEX.search(f"{tc.title} {tc.input_and_steps}")
    ]


def check_external_backend_honesty(asset: FeatureAsset, ctx: EvidenceContext) -> List[CriticFinding]:
    has_be = any(s.matched for s in ctx.backend_slices) or any((p or "").replace("\\", "/").lower().endswith(BACKEND_CODE_EXTS) for p in ctx.observed_files)
    if not (ctx.network_calls and not has_be):
        return []
    return [
        CriticFinding(code="FABRICATED_BACKEND_LINE", severity="ISSUE", stage="STAGE1_SRS", blocks_memory=True,
                      message=f"规则 {r.rule_id} 声称存在本地后端源码行号 ({r.code_anchor})，但当前后端无本地源码匹配，请修正。")
        for r in asset.business_rules if r.tier == "BACKEND_SERVICE" and re.search(BACKEND_LINE_REF_PATTERN, r.code_anchor or "", re.I)
    ]


def check_write_endpoints_and_rule_refs(asset: FeatureAsset, ctx: EvidenceContext) -> List[CriticFinding]:
    if not ctx.require_test_cases:
        return []
    findings: List[CriticFinding] = []
    text = (" ".join(r.description + " " + r.code_anchor for r in asset.business_rules) + " " + " ".join(tc.title + " " + tc.input_and_steps + " " + tc.expected_db for tc in asset.test_cases)).lower()
    missing: List[str] = []
    for c in ctx.network_calls:
        segs = [s for s in c.path.strip("/").lower().split("/") if s and not s.startswith("{")]
        tail = segs[-1] if segs else ""
        stem = tail[:-3] if tail.endswith(".do") else (tail[:-7] if tail.endswith(".action") else tail)
        if (stem in CRITICAL_ENDPOINT_STEMS or (c.method or "").upper() in ("PUT", "DELETE", "PATCH")) and (not stem or stem not in text) and c.path.lower() not in text:
            missing.append(f"{c.method} {c.path}")
    if missing:
        findings.append(CriticFinding(code="MISSING_WRITE_ENDPOINT", severity="WARNING", stage="STAGE2_CASES", message=f"以下关键变更/认证接口未在用例描述中显式体现: {', '.join(missing)}"))

    valid_ids = {(r.rule_id or f"BR_{i:03d}").strip().upper() for i, r in enumerate(asset.business_rules, 1)}
    dangling = []
    for tc in asset.test_cases:
        for rid in (tc.related_rules or []):
            rn = (rid or "").strip().upper()
            if rn and valid_ids and rn not in valid_ids and rid not in dangling:
                dangling.append(rid)
    if dangling:
        findings.append(CriticFinding(code="DANGLING_RULE_REF", severity="WARNING", stage="STAGE2_CASES", message=f"测试用例关联了不存在的业务规则编号: {', '.join(dangling[:6])}"))
    return findings


def check_unresolved_dict_hallucination(asset: FeatureAsset, ctx: EvidenceContext) -> List[CriticFinding]:
    if not ctx.unresolved_dict_codes:
        return []
    umap = {c.strip().upper(): c.strip() for c in ctx.unresolved_dict_codes if c and c.strip()}
    out: List[CriticFinding] = []
    for uc in asset.sub_use_cases:
        for ff in uc.form_fields:
            mcode = umap.get((ff.dict_code or "").strip().upper())
            if not mcode and ff.business_rule:
                mcode = next((orig for orig in umap.values() if re.search(rf"(?<![A-Za-z0-9_]){re.escape(orig)}(?![A-Za-z0-9_])", ff.business_rule, re.I)), None)
            if mcode and HALLUCINATED_ENUM_HINT_REGEX.search(ff.business_rule or ""):
                out.append(CriticFinding(code="UNRESOLVED_DICT_ENUM_HINT", severity="WARNING", stage="STAGE1_SRS", blocks_memory=True,
                                         message=f"字段 '{ff.label}' 关联未解析字典 '{mcode}'，但业务规则描述中疑似包含未经快照实证的示例枚举，请核查避免幻觉。"))
    return out


def check_actor_grounding(asset: FeatureAsset, ctx: EvidenceContext) -> List[CriticFinding]:
    if not asset.sub_use_cases:
        return []
    corpus_l = (ctx.source_corpus or "").lower()
    known_l = [r.strip().lower() for r in (ctx.known_roles or []) if r and r.strip()]
    flagged: List[str] = []
    for uc in asset.sub_use_cases:
        raw = (uc.actors or "").strip()
        if not raw or raw in ("-", "无", "用户"):
            continue
        for part in re.split(r"[、,，;；/]+", raw):
            tok = re.sub(r"[（(][^）)]*[）)]", "", part).strip()
            if not tok or len(tok) < 2 or tok in ("用户", "操作人", "前端", "后端") or any(h in tok for h in GENERIC_ACTOR_HINTS) or re.search(r"[A-Za-z0-9_]+[:_][A-Za-z0-9_]+", tok):
                continue
            tl = tok.lower()
            if (known_l and any(kr == tl or kr in tl or tl in kr for kr in known_l)) or (corpus_l and tl in corpus_l):
                continue
            if tok not in flagged:
                flagged.append(tok)
    if not flagged:
        return []
    msg = (f"参与者包含超出已知权限快照且未在源码出现的具体岗位称谓: {', '.join(flagged[:6])}（已实证角色: {', '.join(ctx.known_roles or [])}）。"
           if known_l else f"当前未提供角色-菜单绑定快照，且源码中未出现以下具体岗位称谓: {', '.join(flagged[:6])}；建议改写为“具备该菜单访问权限的已登录用户（具体角色由权限管理动态配置）”。")
    return [CriticFinding(code="UNGROUNDED_ACTOR", severity="WARNING", stage="STAGE1_SRS", message=msg, blocks_memory=True)]


def check_deterministic_contract_coverage(asset: FeatureAsset, ctx: EvidenceContext) -> List[CriticFinding]:
    if not ctx.network_calls and not ctx.backend_slices:
        return []
    out: List[CriticFinding] = []
    if ctx.network_calls and (asset.api_contracts or asset.sub_use_cases):
        ex_eps = {c.endpoint.strip().lower() for c in asset.api_contracts if c.endpoint}
        miss_eps = list(dict.fromkeys(f"{c.method} {c.path}".strip() for c in ctx.network_calls if f"{c.method} {c.path}".strip().lower() not in ex_eps))
        if miss_eps:
            out.append(CriticFinding(code="MISSING_API_CONTRACT", severity="WARNING", stage="STAGE1_SRS", message=f"以下已实证网络接口未在 api_contracts 中列出: {', '.join(miss_eps[:6])}"))
    if ctx.backend_slices and (asset.table_schemas or asset.sub_use_cases):
        ex_tbls = {re.split(r"[（(\s]", (t.table_name or "").strip(), 1)[0].strip().lower() for t in asset.table_schemas if t.table_name}
        miss_tbls: List[str] = []
        for bs in ctx.backend_slices:
            for rts in (bs.table_schemas or []):
                tn = (getattr(rts, "table_name", None) or (rts.get("table_name") if isinstance(rts, dict) else "") or "").strip()
                if tn and tn.lower() not in ex_tbls and tn not in miss_tbls:
                    miss_tbls.append(tn)
        if miss_tbls:
            out.append(CriticFinding(code="MISSING_TABLE_SCHEMA", severity="WARNING", stage="STAGE1_SRS", message=f"以下后端切片关联物理表未在 table_schemas 中列出: {', '.join(miss_tbls[:6])}"))
    return out


class CriticValidator:
    FILE_REF_REGEX = FILE_REF_REGEX
    PSEUDO_INPUT_REGEX = PSEUDO_INPUT_REGEX
    HALLUCINATED_ENUM_HINT_REGEX = HALLUCINATED_ENUM_HINT_REGEX
    GENERIC_ACTOR_HINTS = GENERIC_ACTOR_HINTS
    CRITICAL_ENDPOINT_STEMS = CRITICAL_ENDPOINT_STEMS
    DEFAULT_RULES: Tuple[CriticRule, ...] = (
        check_non_empty_core, check_anchor_grounding, check_pseudo_ui_inputs, check_external_backend_honesty,
        check_write_endpoints_and_rule_refs, check_unresolved_dict_hallucination, check_actor_grounding, check_deterministic_contract_coverage,
    )

    @classmethod
    def verify_with_context(cls, asset: FeatureAsset, context: EvidenceContext, rules: Optional[Sequence[CriticRule]] = None) -> CriticReport:
        with ObservedSourceIndex(context) as sources:
            findings, tot, ok, src_rule_cnt = [], 0, 0, None
            for rule_fn in (tuple(rules) if rules is not None else cls.DEFAULT_RULES):
                if rule_fn is check_anchor_grounding:
                    rf, t_cnt, o_cnt, sr_cnt = _evaluate_anchor_grounding(asset, context, sources=sources)
                    tot, ok, src_rule_cnt = tot + t_cnt, ok + o_cnt, sr_cnt
                    findings.extend(rf)
                else:
                    findings.extend(rule_fn(asset, context))
            if src_rule_cnt is not None and asset.business_rules and src_rule_cnt == 0:
                if context.has_high_anomalies:
                    findings.append(CriticFinding(
                        code="HIGH_ANOMALY_ALL_INFERRED", severity="ISSUE", stage="STAGE1_SRS", blocks_memory=True,
                        message="页面存在高优先级静态盲区，但全部业务规则均为【契约推演】且缺乏真实业务源码锚点，请先使用工具定位并精读真实组件/接口源码后再输出。",
                    ))
                else:
                    findings.append(CriticFinding(
                        code="ALL_RULES_INFERRED", severity="WARNING", stage="STAGE1_SRS", blocks_memory=True,
                        message="全部业务规则均为【契约推演】，缺乏源码实证锚点，暂不写入实证记忆。",
                    ))
            from .rule_lint import run_rule_lint

            lint_findings, lint_summary = run_rule_lint(asset, context, sources=sources)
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

    @classmethod
    def verify(
        cls, asset: FeatureAsset, observed_files: Optional[Set[str]] = None, network_calls: Optional[List[NetworkCall]] = None,
        backend_slices: Optional[List[BackendSlice]] = None, require_test_cases: bool = True,
        unresolved_dict_codes: Optional[List[str]] = None, known_roles: Optional[List[str]] = None,
        source_corpus: str = "", context: Optional[EvidenceContext] = None, rules: Optional[Sequence[CriticRule]] = None,
    ) -> CriticReport:
        ctx = context if context is not None else EvidenceContext(
            observed_files=set(observed_files or set()), network_calls=list(network_calls or []), backend_slices=list(backend_slices or []),
            require_test_cases=require_test_cases, unresolved_dict_codes=list(unresolved_dict_codes or []), known_roles=list(known_roles or []), source_corpus=source_corpus or "",
        )
        return cls.verify_with_context(asset, ctx, rules=rules)
