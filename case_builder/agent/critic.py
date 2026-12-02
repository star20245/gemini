import os
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple
from pydantic import BaseModel, Field

from ..client.base import NetworkCall
from ..graph.graph_slicer import BackendSlice
from ..languages import BACKEND_CODE_EXTS, BACKEND_LINE_REF_PATTERN
from ..model.entities import CODE_FILE_PATTERN, CRITIC_GATE_VERSION, CodeAnchor, FeatureAsset
from ..utils import DEFAULT_IGNORE_DIRS


class CriticFinding(BaseModel):
    """单条结构化裁判发现（替代纯字符串匹配，支持按阶段过滤、教训归因与记忆准入控制）"""
    code: str = Field(description="规范化发现码")
    severity: str = Field(default="ISSUE", description="ISSUE | WARNING")
    stage: str = Field(default="STAGE1_SRS", description="STAGE1_SRS | STAGE2_CASES")
    message: str = Field(description="可读诊断说明")
    blocks_memory: bool = Field(default=False, description="是否阻断本轮事实写入项目实证记忆")


class CriticReport(BaseModel):
    """Critic 裁判门禁审查报告"""
    gate_version: str = CRITIC_GATE_VERSION
    passed: bool = True
    memory_safe: bool = Field(default=True, description="是否允许写入实证项目记忆（无 ISSUE 且无阻断级幻觉告警）")
    issues: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    findings: List[CriticFinding] = Field(default_factory=list)
    grounding_score: float = Field(default=1.0, description="实证锚点命中率 (0.0 ~ 1.0)")

    def stage_issues(self, stage: str) -> List[str]:
        """按阶段提取阻断级问题（替代脆弱的中文子串匹配）"""
        if self.findings:
            return [f.message for f in self.findings if f.severity == "ISSUE" and f.stage == stage]
        if stage == "STAGE2_CASES":
            return [iss for iss in self.issues if "test_cases" in iss or "测试用例" in iss]
        return list(self.issues)


@dataclass
class EvidenceContext:
    """运行期实证上下文（一次性构造，贯穿 Investigator 与 Critic 各检查规则）"""
    observed_files: Set[str] = field(default_factory=set)
    observed_ranges: Dict[str, Optional[List[Tuple[int, int]]]] = field(default_factory=dict)
    network_calls: List[NetworkCall] = field(default_factory=list)
    backend_slices: List[BackendSlice] = field(default_factory=list)
    require_test_cases: bool = True
    unresolved_dict_codes: List[str] = field(default_factory=list)
    field_label_to_dict: Dict[str, str] = field(default_factory=dict)
    expected_field_labels: List[str] = field(default_factory=list)
    expected_action_names: List[str] = field(default_factory=list)
    known_roles: List[str] = field(default_factory=list)
    source_corpus: str = ""
    project_root: Optional[str] = None
    client_root: Optional[str] = None

    def with_updates(self, **kwargs) -> "EvidenceContext":
        data = {
            "observed_files": set(self.observed_files),
            "observed_ranges": {
                k: (None if v is None else list(v))
                for k, v in self.observed_ranges.items()
            },
            "network_calls": list(self.network_calls),
            "backend_slices": list(self.backend_slices),
            "require_test_cases": self.require_test_cases,
            "unresolved_dict_codes": list(self.unresolved_dict_codes),
            "field_label_to_dict": dict(self.field_label_to_dict),
            "expected_field_labels": list(self.expected_field_labels),
            "expected_action_names": list(self.expected_action_names),
            "known_roles": list(self.known_roles),
            "source_corpus": self.source_corpus,
            "project_root": self.project_root,
            "client_root": self.client_root,
        }
        data.update(kwargs)
        return EvidenceContext(**data)


CriticRule = Callable[[FeatureAsset, EvidenceContext], List[CriticFinding]]

FILE_REF_REGEX = re.compile(CODE_FILE_PATTERN)
PSEUDO_INPUT_REGEX = re.compile(
    r"(?:将|把|设置|输入)\s*(?:变量|字段|属性)?\s*"
    r"(?:width|height|show|loading|isLoading|spinning|visible|dialogVisible|modalVisible|drawerVisible|collapsed|activeTab|isEdit|showModal|showDialog|openModal)"
    r"\s*(?:设置为|设为|改为|=|为)\s*(?:\d+|true|false|null|空)",
    re.IGNORECASE,
)
HALLUCINATED_ENUM_HINT_REGEX = re.compile(
    r"(?:如|例如|包括|可选值|枚举值|选项)\s*[：:]\s*[^，。；\n]{2,}"
)
GENERIC_ACTOR_HINTS = (
    "已登录用户", "登录用户", "匿名", "免登录", "访客", "所有用户", "普通用户",
    "权限管理动态配置", "访问权限", "系统", "定时任务", "后台任务", "调用方", "外部应用", "第三方",
)
CRITICAL_ENDPOINT_STEMS = frozenset({
    "save", "delete", "update", "dologin", "login",
    "add", "create", "remove", "deletebatch", "batchdelete",
    "submit", "publish", "approve", "reject", "export", "import", "upload", "saveorupdate", "edit",
})


class ObservedSourceIndex:
    """Index observed paths by physical identity, including aliases relative to either root."""

    def __init__(self, ctx: EvidenceContext):
        self.on_disk = bool(ctx.project_root or ctx.client_root)
        self.project_root = Path(ctx.project_root).resolve() if ctx.project_root and Path(ctx.project_root).is_dir() else None
        self.roots = {Path(r).resolve() for r in (ctx.project_root, ctx.client_root) if r and Path(r).is_dir()}
        self._db_path: Optional[Path] = (
            self.project_root / ".codegraph" / "codegraph.db"
            if self.project_root and (self.project_root / ".codegraph" / "codegraph.db").is_file()
            else None
        )
        self.observed: Set[Path] = set()
        self.by_name: Dict[Path, Set[Path]] = defaultdict(set)
        self.observed_ranges: Dict[Path, Optional[List[Tuple[int, int]]]] = {}
        self._lines_cache: Dict[Path, List[str]] = {}
        paths = {Path(p.replace("\\", "/")) for p in ctx.observed_files if p}
        qualified = {p for p in paths if p.parent != Path(".")}
        # The toolkit registers the basename along with every qualified path.
        # That alias is not evidence that another file with the same name was read.
        aliases = {Path(p.name) for p in qualified}
        self.basename_only = paths - qualified - aliases
        for path in qualified:
            candidates = self._files(path) if self.on_disk else {path}
            if len(candidates) == 1:
                self._register(candidates.pop())
        if not self.on_disk:
            for path in self.basename_only:
                self._register(path)
        for raw_p, ranges in (ctx.observed_ranges or {}).items():
            if not raw_p:
                continue
            p_obj = Path(raw_p.replace("\\", "/"))
            targets = self._files(p_obj) if self.on_disk else {p_obj}
            for tgt in targets:
                if ranges is None:
                    self.observed_ranges[tgt] = None
                elif tgt not in self.observed_ranges:
                    self.observed_ranges[tgt] = list(ranges)
                elif self.observed_ranges[tgt] is not None:
                    self.observed_ranges[tgt].extend(ranges)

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
        # Older observations may contain only a filename. Scan once only when
        # such evidence is cited; never choose the first basename match.
        found = defaultdict(set)
        for root in self.roots:
            for folder, dirs, files in os.walk(root):
                dirs[:] = [d for d in dirs if d not in DEFAULT_IGNORE_DIRS and not d.startswith(".")]
                for name in files:
                    key = Path(name)
                    if key in self.basename_only:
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
        if path.parent == Path("."):
            candidates = self.by_name.get(name, set())
        elif self.on_disk:
            candidates = self._files(path)
        else:
            candidates = {path}
        if len(candidates) == 1:
            candidate = next(iter(candidates))
            if candidate in self.observed:
                return candidate
        return None

    def read_lines(self, source: Path) -> Optional[List[str]]:
        if source not in self._lines_cache:
            try:
                self._lines_cache[source] = source.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                return None
        return self._lines_cache[source]

    def is_range_observed(
        self,
        source: Path,
        start: int,
        end: int,
        tolerance: int = 2,
    ) -> Tuple[bool, Optional[List[Tuple[int, int]]]]:
        """Check whether [start, end] falls inside observed line ranges for `source` (merging adjacent/overlapping spans)."""
        if source not in self.observed_ranges or self.observed_ranges[source] is None:
            return True, None
        raw_ranges = sorted(self.observed_ranges[source] or [])
        if not raw_ranges:
            return False, []
        # 合并重叠、紧邻或仅隔少量空行/属性行 (<= max(1, tolerance)) 的已观察区间，避免跨相邻函数误驳回
        merge_gap = max(1, int(tolerance))
        merged: List[Tuple[int, int]] = [raw_ranges[0]]
        for rs, re_ln in raw_ranges[1:]:
            prev_s, prev_e = merged[-1]
            if rs <= prev_e + merge_gap:
                merged[-1] = (prev_s, max(prev_e, re_ln))
            else:
                merged.append((rs, re_ln))
        for rs, re_ln in merged:
            if start >= rs - tolerance and end <= re_ln + tolerance:
                return True, None
        return False, merged

    def _find_enclosing_node(self, source: Path, line_no: int) -> Optional[Tuple[int, int]]:
        if self._db_path is None or self.project_root is None:
            return None
        try:
            rel = source.relative_to(self.project_root).as_posix()
        except ValueError:
            rel = source.as_posix()
        conn = None
        try:
            conn = sqlite3.connect(str(self._db_path))
            row = conn.execute(
                """
                SELECT start_line, end_line FROM nodes
                WHERE kind IN ('method', 'function', 'constructor', 'route')
                  AND start_line <= ? AND end_line >= ?
                  AND (replace(file_path, '\\', '/') = ? OR replace(file_path, '\\', '/') LIKE ?)
                ORDER BY (end_line - start_line) ASC
                LIMIT 1
                """,
                (line_no, line_no, rel, f"%/{source.name}"),
            ).fetchone()
            if row and row[0] and row[1] and int(row[1]) >= int(row[0]):
                return int(row[0]), int(row[1])
        except Exception:
            return None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        return None

    def extract_excerpt(
        self,
        anchor: Optional[CodeAnchor],
        radius: int = 5,
        max_lines: int = 40,
        *,
        expand_enclosing: bool = False,
    ) -> Optional[str]:
        """Extract numbered source lines around an observed CodeAnchor (optionally expanding to enclosing method)."""
        if not self.on_disk or anchor is None or not anchor.file or anchor.grounding == "inferred":
            return None
        source = self.match(anchor.file)
        if source is None:
            return None
        lines = self.read_lines(source)
        if not lines:
            return None

        total = len(lines)
        start: Optional[int] = anchor.line_start
        end: Optional[int] = anchor.line_end

        if start is not None:
            e_base = end if (end is not None and end >= start) else start
            if start < 1 or start > total:
                return None
            if expand_enclosing:
                enc = self._find_enclosing_node(source, start)
                if enc is not None:
                    node_start = max(1, enc[0])
                    node_end = min(total, enc[1])
                    # Include contiguous @annotations / decorators immediately above method header
                    ann_steps = 0
                    while node_start > 1 and ann_steps < 6:
                        prev_txt = lines[node_start - 2].strip()
                        if prev_txt.startswith("@"):
                            node_start -= 1
                            ann_steps += 1
                        else:
                            break
                    if node_end - node_start + 1 <= max_lines:
                        return "\n".join(f"{ln}: {lines[ln - 1]}" for ln in range(node_start, node_end + 1))
                    head_end = min(node_end, node_start + 11)
                    win_s = max(head_end + 1, start - max(0, radius))
                    win_e = min(node_end, e_base + max(0, radius))
                    remain = max(1, max_lines - (head_end - node_start + 1))
                    if win_e - win_s + 1 > remain:
                        win_e = min(node_end, win_s + remain - 1)
                    parts = [f"{ln}: {lines[ln - 1]}" for ln in range(node_start, head_end + 1)]
                    if win_s <= win_e:
                        if win_s > head_end + 1:
                            parts.append("... (方法体中间省略)")
                        parts.extend(f"{ln}: {lines[ln - 1]}" for ln in range(win_s, win_e + 1))
                    return "\n".join(parts)

            s_idx = max(1, start - max(0, radius))
            e_idx = min(total, e_base + max(0, radius), s_idx + max(1, max_lines) - 1)
        elif anchor.symbol and anchor.symbol.strip():
            sym = anchor.symbol.strip()
            token = re.compile(r"(?<![\w$])" + re.escape(sym) + r"(?![\w$])")
            hit_line = next((idx for idx, line in enumerate(lines, 1) if token.search(line)), None)
            if hit_line is None:
                return None
            s_idx = max(1, hit_line - max(0, radius))
            e_idx = min(total, hit_line + max(0, radius), s_idx + max(1, max_lines) - 1)
        else:
            return None

        return "\n".join(f"{ln}: {lines[ln - 1]}" for ln in range(s_idx, e_idx + 1))


# ──────────────────────────────────────────────────────────────────────
# 可插拔 Critic 核查规则（每项职责单一，可单独单测与按需组合）
# ──────────────────────────────────────────────────────────────────────

def check_non_empty_core(asset: FeatureAsset, ctx: EvidenceContext) -> List[CriticFinding]:
    """规则 0: 核心规则与用例非空核查"""
    findings: List[CriticFinding] = []
    if not asset.business_rules:
        findings.append(CriticFinding(
            code="EMPTY_RULES",
            severity="ISSUE",
            stage="STAGE1_SRS",
            message="未生成任何业务规则 (business_rules 为空)。",
            blocks_memory=True,
        ))
    if ctx.require_test_cases and not asset.test_cases:
        findings.append(CriticFinding(
            code="EMPTY_TEST_CASES",
            severity="ISSUE",
            stage="STAGE2_CASES",
            message="未生成任何测试用例 (test_cases 为空)。",
            blocks_memory=True,
        ))
    return findings


def _evaluate_anchor_grounding(asset: FeatureAsset, ctx: EvidenceContext) -> Tuple[List[CriticFinding], int, int]:
    """规则 1: 代码锚点真实性核查（路径存在 + 可选结构化行号越界与符号核验）"""
    findings: List[CriticFinding] = []
    sources = ObservedSourceIndex(ctx)
    total_anchors = 0
    grounded_anchors = 0
    file_lines_cache: Dict[Path, List[str]] = {}

    def reject(code: str, message: str) -> None:
        findings.append(CriticFinding(code=code, severity="ISSUE", stage="STAGE1_SRS",
                                      message=message, blocks_memory=True))

    for i, rule in enumerate(asset.business_rules, 1):
        rid = rule.rule_id or f"BR_{i:03d}"
        structured = rule.anchor
        # Structured locations can contain spaces and an invalid end before
        # the start, neither of which should be lost by formatting as text.
        if structured and structured.file and rule.code_anchor == structured.format_str():
            refs = [structured]
        else:
            refs = CodeAnchor.references(rule.code_anchor or "")
            if structured and structured.file and structured not in refs:
                refs.append(structured)
        if not refs and not (structured and structured.grounding == "inferred"):
            total_anchors += 1
            reject("MISSING_SOURCE_ANCHOR", f"规则 {rid} 缺少可核验的源码位置，请补查并引用实际文件。")
        for ref in refs:
            total_anchors += 1
            source = sources.match(ref.file)
            if source is None:
                reject("UNOBSERVED_ANCHOR", f"规则 {rid} 的源码文件 '{ref.file}' 未能唯一对应本轮观察到的文件。")
                continue

            if sources.on_disk and (ref.line_start is not None or ref.line_end is not None or ref.symbol):
                try:
                    if source not in file_lines_cache:
                        file_lines_cache[source] = source.read_text(encoding="utf-8", errors="replace").splitlines()
                    lines = file_lines_cache[source]
                except OSError:
                    reject("UNOBSERVED_ANCHOR", f"规则 {rid} 的源码文件 '{ref.file}' 当前不可读取。")
                    continue
                start = ref.line_start
                end = ref.line_end if ref.line_end is not None else start
                if start is not None or end is not None:
                    if start is None or not 1 <= start <= end <= len(lines):
                        reject("ANCHOR_LINE_OUT_OF_RANGE",
                               f"规则 {rid} 的源码行区间 '{ref.file}:{start}-{end}' 无效，文件共有 {len(lines)} 行。")
                        continue
                    ok_range, seen_ranges = sources.is_range_observed(source, start, end)
                    if not ok_range:
                        fmt = ", ".join(f"L{rs}-L{re_ln}" for rs, re_ln in (seen_ranges or []))
                        reject(
                            "ANCHOR_LINE_UNOBSERVED",
                            f"规则 {rid} 引用了 '{ref.file}:{start}-{end}'，但本轮仅观察过该文件的行区间 {fmt}，"
                            f"请先调用 read_code_lines 核实该区段代码后再引用。",
                        )
                        continue
                    lines = lines[start - 1:end]
                symbol = ref.symbol.strip()
                if symbol:
                    token = re.compile(r"(?<![\w$])" + re.escape(symbol) + r"(?![\w$])")
                    if not any(token.search(line) for line in lines):
                        reject("ANCHOR_SYMBOL_NOT_FOUND",
                               f"规则 {rid} 的符号 '{symbol}' 未出现在 '{ref.file}' 的引用范围内。")
                        continue
            grounded_anchors += 1

    return findings, total_anchors, grounded_anchors


def check_anchor_grounding(asset: FeatureAsset, ctx: EvidenceContext) -> List[CriticFinding]:
    findings, _tot, _ok = _evaluate_anchor_grounding(asset, ctx)
    return findings


def check_pseudo_ui_inputs(asset: FeatureAsset, ctx: EvidenceContext) -> List[CriticFinding]:
    """规则 2: 伪输入状态变量拦截"""
    findings: List[CriticFinding] = []
    for i, tc in enumerate(asset.test_cases, 1):
        cid = tc.case_id or f"TC_{i:03d}"
        combined = f"{tc.title} {tc.input_and_steps}"
        if PSEUDO_INPUT_REGEX.search(combined):
            findings.append(CriticFinding(
                code="PSEUDO_UI_INPUT",
                severity="ISSUE",
                stage="STAGE2_CASES",
                message=(
                    f"测试用例 {cid} ('{tc.title}') 疑似将前端内部 UI/Loading 状态变量作为用户手动输入项，"
                    f"请改为真实的用户交互触发条件（如点击提交按钮后的禁用状态检查）。"
                ),
                blocks_memory=True,
            ))
    return findings


def check_external_backend_honesty(asset: FeatureAsset, ctx: EvidenceContext) -> List[CriticFinding]:
    """规则 3: 无本地后端源码切片时禁止编造 .java/.kt:行号"""
    findings: List[CriticFinding] = []
    observed_lower = {p.replace("\\", "/").lower() for p in ctx.observed_files if p}
    has_observed_backend = any(
        obs.endswith(BACKEND_CODE_EXTS)
        for obs in observed_lower
    )
    has_any_local_backend = any(s.matched for s in ctx.backend_slices) or has_observed_backend
    if ctx.network_calls and not has_any_local_backend:
        for rule in asset.business_rules:
            if rule.tier == "BACKEND_SERVICE" and re.search(BACKEND_LINE_REF_PATTERN, rule.code_anchor or "", re.IGNORECASE):
                findings.append(CriticFinding(
                    code="FABRICATED_BACKEND_LINE",
                    severity="ISSUE",
                    stage="STAGE1_SRS",
                    message=(
                        f"规则 {rule.rule_id} 声称存在本地后端源码行号 ({rule.code_anchor})，"
                        f"但当前后端无本地源码匹配，请修正。"
                    ),
                    blocks_memory=True,
                ))
    return findings


def check_write_endpoints_and_rule_refs(asset: FeatureAsset, ctx: EvidenceContext) -> List[CriticFinding]:
    """规则 4: 关键写操作端点覆盖检查 & 测试用例 related_rules 引用一致性检查"""
    if not ctx.require_test_cases:
        return []
    findings: List[CriticFinding] = []
    full_text = (
        " ".join(r.description + " " + r.code_anchor for r in asset.business_rules) + " "
        + " ".join(tc.title + " " + tc.input_and_steps + " " + tc.expected_db for tc in asset.test_cases)
    ).lower()

    missing_critical: List[str] = []
    for c in ctx.network_calls:
        segs = [s for s in c.path.strip("/").lower().split("/") if s and not s.startswith("{")]
        tail = segs[-1] if segs else ""
        stem = tail[:-3] if tail.endswith(".do") else (tail[:-7] if tail.endswith(".action") else tail)
        is_write_verb = (c.method or "").upper() in ("PUT", "DELETE", "PATCH")
        if stem in CRITICAL_ENDPOINT_STEMS or is_write_verb:
            if (not stem or stem not in full_text) and c.path.lower() not in full_text:
                missing_critical.append(f"{c.method} {c.path}")

    if missing_critical:
        findings.append(CriticFinding(
            code="MISSING_WRITE_ENDPOINT",
            severity="WARNING",
            stage="STAGE2_CASES",
            message=f"以下关键变更/认证接口未在用例描述中显式体现: {', '.join(missing_critical)}",
            blocks_memory=False,
        ))

    valid_rule_ids = {
        (r.rule_id or f"BR_{idx:03d}").strip().upper()
        for idx, r in enumerate(asset.business_rules, 1)
    }
    dangling_refs: List[str] = []
    for tc in asset.test_cases:
        for rid in tc.related_rules or []:
            rnorm = (rid or "").strip().upper()
            if rnorm and valid_rule_ids and rnorm not in valid_rule_ids and rnorm not in dangling_refs:
                dangling_refs.append(rid)
    if dangling_refs:
        findings.append(CriticFinding(
            code="DANGLING_RULE_REF",
            severity="WARNING",
            stage="STAGE2_CASES",
            message=f"测试用例关联了不存在的业务规则编号: {', '.join(dangling_refs[:6])}",
            blocks_memory=False,
        ))
    return findings


def check_unresolved_dict_hallucination(asset: FeatureAsset, ctx: EvidenceContext) -> List[CriticFinding]:
    """规则 5: 未解析字典防幻觉告警"""
    if not ctx.unresolved_dict_codes:
        return []
    findings: List[CriticFinding] = []
    unresolved_upper = {c.strip().upper() for c in ctx.unresolved_dict_codes if c and c.strip()}
    label_map = {k.strip().lower(): v for k, v in (ctx.field_label_to_dict or {}).items()}
    for uc in asset.sub_use_cases:
        for ff in uc.form_fields:
            dcode = (ff.dict_code or label_map.get((ff.label or "").strip().lower(), "")).strip()
            if dcode and dcode.upper() in unresolved_upper:
                if HALLUCINATED_ENUM_HINT_REGEX.search(ff.business_rule or ""):
                    findings.append(CriticFinding(
                        code="UNRESOLVED_DICT_ENUM_HINT",
                        severity="WARNING",
                        stage="STAGE1_SRS",
                        message=(
                            f"字段 '{ff.label}' 关联未解析字典 '{dcode}'，"
                            f"但业务规则描述中疑似包含未经快照实证的示例枚举，请核查避免幻觉。"
                        ),
                        blocks_memory=True,
                    ))
    return findings


def check_static_recall_gate(asset: FeatureAsset, ctx: EvidenceContext) -> List[CriticFinding]:
    """规则 6: 静态要素召回率门禁 (Recall Gate)"""
    if not asset.sub_use_cases or not (ctx.expected_field_labels or ctx.expected_action_names):
        return []
    findings: List[CriticFinding] = []
    srs_corpus = " ".join([
        asset.summary or "",
        " ".join(
            " ".join([
                uc.use_case_name,
                uc.description,
                uc.case_business_rules,
                " ".join(ff.label + " " + ff.business_rule for ff in uc.form_fields),
                " ".join(lc.label + " " + lc.display_rule for lc in uc.list_columns),
                " ".join(fl.label + " " + fl.description for fl in uc.filters),
                " ".join(pe.element + " " + pe.description for pe in uc.page_elements),
                " ".join(bt.name + " " + bt.logic for bt in uc.buttons),
                " ".join(st.system_behavior + " " + st.business_rule for st in uc.flow_steps),
            ])
            for uc in asset.sub_use_cases
        ),
    ]).lower()

    if ctx.expected_field_labels:
        missing_fields = [
            lbl for lbl in ctx.expected_field_labels
            if lbl and lbl.strip().lower() not in srs_corpus
        ]
        if len(missing_fields) >= 2:
            findings.append(CriticFinding(
                code="MISSING_STATIC_FIELDS",
                severity="ISSUE",
                stage="STAGE1_SRS",
                message=(
                    f"静态源码已实证存在以下关键字段，但生成的子用例规格中完全遗漏: "
                    f"{', '.join(missing_fields[:6])}。请补充至对应表单/列表说明。"
                ),
                blocks_memory=True,
            ))
        elif len(missing_fields) == 1:
            findings.append(CriticFinding(
                code="MISSING_STATIC_FIELD_SINGLE",
                severity="WARNING",
                stage="STAGE1_SRS",
                message=f"静态源码关键字段 '{missing_fields[0]}' 未在子用例规格中显式提及。",
                blocks_memory=False,
            ))

    if ctx.expected_action_names:
        missing_actions = [
            act for act in ctx.expected_action_names
            if act and act.strip().lower() not in srs_corpus
        ]
        if missing_actions:
            findings.append(CriticFinding(
                code="MISSING_STATIC_ACTIONS",
                severity="WARNING",
                stage="STAGE1_SRS",
                message=f"静态源码已识别以下操作按钮，但未在子用例按钮/流程说明中显式体现: {', '.join(missing_actions[:6])}",
                blocks_memory=False,
            ))
    return findings


def check_actor_grounding(asset: FeatureAsset, ctx: EvidenceContext) -> List[CriticFinding]:
    """规则 7: 参与者角色反向实证核查"""
    if not asset.sub_use_cases:
        return []
    corpus_lower = (ctx.source_corpus or "").lower()
    known_lower = [r.strip().lower() for r in (ctx.known_roles or []) if r and r.strip()]
    flagged_actors: List[str] = []
    for uc in asset.sub_use_cases:
        raw_actors = (uc.actors or "").strip()
        if not raw_actors or raw_actors in ("-", "无", "用户"):
            continue
        for part in re.split(r"[、,，;；/]+", raw_actors):
            token = re.sub(r"[（(][^）)]*[）)]", "", part).strip()
            if not token or len(token) < 2 or token in ("用户", "操作人", "前端", "后端"):
                continue
            if any(h in token for h in GENERIC_ACTOR_HINTS):
                continue
            if re.search(r"[A-Za-z0-9_]+[:_][A-Za-z0-9_]+", token):
                continue
            tl = token.lower()
            if known_lower and any(kr == tl or kr in tl or tl in kr for kr in known_lower):
                continue
            if corpus_lower and tl in corpus_lower:
                continue
            if token not in flagged_actors:
                flagged_actors.append(token)

    if not flagged_actors:
        return []

    if known_lower:
        msg = (
            f"参与者包含超出已知权限快照且未在源码出现的具体岗位称谓: "
            f"{', '.join(flagged_actors[:6])}（已实证角色: {', '.join(ctx.known_roles or [])}）。"
        )
    else:
        msg = (
            f"当前未提供角色-菜单绑定快照，且源码中未出现以下具体岗位称谓: "
            f"{', '.join(flagged_actors[:6])}；建议改写为“具备该菜单访问权限的已登录用户（具体角色由权限管理动态配置）”。"
        )
    return [CriticFinding(
        code="UNGROUNDED_ACTOR",
        severity="WARNING",
        stage="STAGE1_SRS",
        message=msg,
        blocks_memory=True,
    )]


def check_deterministic_contract_coverage(asset: FeatureAsset, ctx: EvidenceContext) -> List[CriticFinding]:
    """规则 8: 确定性接口与物理表覆盖检查（只读核查，不篡改模型草稿）"""
    if not ctx.network_calls and not ctx.backend_slices:
        return []
    findings: List[CriticFinding] = []

    if ctx.network_calls and (asset.api_contracts or asset.sub_use_cases):
        existing_eps = {c.endpoint.strip().lower() for c in asset.api_contracts if c.endpoint}
        missing_eps: List[str] = []
        for c in ctx.network_calls:
            ep = f"{c.method} {c.path}".strip()
            if ep.lower() not in existing_eps and ep not in missing_eps:
                missing_eps.append(ep)
        if missing_eps:
            findings.append(CriticFinding(
                code="MISSING_API_CONTRACT",
                severity="WARNING",
                stage="STAGE1_SRS",
                message=f"以下已实证网络接口未在 api_contracts 中列出: {', '.join(missing_eps[:6])}",
                blocks_memory=False,
            ))

    if ctx.backend_slices and (asset.table_schemas or asset.sub_use_cases):
        existing_tables = {
            re.split(r"[（(\s]", (t.table_name or "").strip(), maxsplit=1)[0].strip().lower()
            for t in asset.table_schemas
            if t.table_name
        }
        missing_tables: List[str] = []
        for bs in ctx.backend_slices:
            for raw_ts in (bs.table_schemas or []):
                tname = (getattr(raw_ts, "table_name", None) or (raw_ts.get("table_name") if isinstance(raw_ts, dict) else "") or "").strip()
                if tname and tname.lower() not in existing_tables and tname not in missing_tables:
                    missing_tables.append(tname)
        if missing_tables:
            findings.append(CriticFinding(
                code="MISSING_TABLE_SCHEMA",
                severity="WARNING",
                stage="STAGE1_SRS",
                message=f"以下后端切片关联物理表未在 table_schemas 中列出: {', '.join(missing_tables[:6])}",
                blocks_memory=False,
            ))

    return findings


class CriticValidator:
    """
    Critic 自检裁判（可插拔规则引擎）：
    通过 EvidenceContext + 一组独立纯函数规则执行程序化实证核查，产出结构化 CriticFinding 与 memory_safe 判定。
    """

    FILE_REF_REGEX = FILE_REF_REGEX
    PSEUDO_INPUT_REGEX = PSEUDO_INPUT_REGEX
    HALLUCINATED_ENUM_HINT_REGEX = HALLUCINATED_ENUM_HINT_REGEX
    GENERIC_ACTOR_HINTS = GENERIC_ACTOR_HINTS
    CRITICAL_ENDPOINT_STEMS = CRITICAL_ENDPOINT_STEMS

    DEFAULT_RULES: Tuple[CriticRule, ...] = (
        check_non_empty_core,
        check_anchor_grounding,
        check_pseudo_ui_inputs,
        check_external_backend_honesty,
        check_write_endpoints_and_rule_refs,
        check_unresolved_dict_hallucination,
        check_static_recall_gate,
        check_actor_grounding,
        check_deterministic_contract_coverage,
    )

    @classmethod
    def verify_with_context(
        cls,
        asset: FeatureAsset,
        context: EvidenceContext,
        rules: Optional[Sequence[CriticRule]] = None,
    ) -> CriticReport:
        active_rules = tuple(rules) if rules is not None else cls.DEFAULT_RULES
        findings: List[CriticFinding] = []
        total_file_anchors = 0
        grounded_anchors = 0

        for rule_fn in active_rules:
            if rule_fn is check_anchor_grounding:
                rule_findings, tot, ok = _evaluate_anchor_grounding(asset, context)
                total_file_anchors += tot
                grounded_anchors += ok
                findings.extend(rule_findings)
            else:
                findings.extend(rule_fn(asset, context))

        issues = [f.message for f in findings if f.severity == "ISSUE"]
        warnings = [f.message for f in findings if f.severity == "WARNING"]

        score = 0.0
        if total_file_anchors > 0:
            score = round(grounded_anchors / total_file_anchors, 2)
        if issues:
            score = round(max(0.0, score - 0.15 * len(issues)), 2)

        passed = len(issues) == 0
        memory_safe = passed and not any(f.blocks_memory for f in findings)

        return CriticReport(
            passed=passed,
            memory_safe=memory_safe,
            issues=issues,
            warnings=warnings,
            findings=findings,
            grounding_score=score,
        )

    @classmethod
    def verify(
        cls,
        asset: FeatureAsset,
        observed_files: Optional[Set[str]] = None,
        network_calls: Optional[List[NetworkCall]] = None,
        backend_slices: Optional[List[BackendSlice]] = None,
        require_test_cases: bool = True,
        unresolved_dict_codes: Optional[List[str]] = None,
        field_label_to_dict: Optional[Dict[str, str]] = None,
        expected_field_labels: Optional[List[str]] = None,
        expected_action_names: Optional[List[str]] = None,
        known_roles: Optional[List[str]] = None,
        source_corpus: str = "",
        context: Optional[EvidenceContext] = None,
        rules: Optional[Sequence[CriticRule]] = None,
    ) -> CriticReport:
        ctx = context if context is not None else EvidenceContext(
            observed_files=set(observed_files or set()),
            network_calls=list(network_calls or []),
            backend_slices=list(backend_slices or []),
            require_test_cases=require_test_cases,
            unresolved_dict_codes=list(unresolved_dict_codes or []),
            field_label_to_dict=dict(field_label_to_dict or {}),
            expected_field_labels=list(expected_field_labels or []),
            expected_action_names=list(expected_action_names or []),
            known_roles=list(known_roles or []),
            source_corpus=source_corpus or "",
        )
        return cls.verify_with_context(asset, ctx, rules=rules)
