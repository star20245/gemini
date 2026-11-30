import os
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple
from pydantic import BaseModel, Field

from ..client.base import NetworkCall
from ..graph.graph_slicer import BackendSlice
from ..model.entities import FeatureAsset


class CriticFinding(BaseModel):
    """单条结构化裁判发现（替代纯字符串匹配，支持按阶段过滤、教训归因与记忆准入控制）"""
    code: str = Field(description="规范化发现码")
    severity: str = Field(default="ISSUE", description="ISSUE | WARNING")
    stage: str = Field(default="STAGE1_SRS", description="STAGE1_SRS | STAGE2_CASES")
    message: str = Field(description="可读诊断说明")
    blocks_memory: bool = Field(default=False, description="是否阻断本轮事实写入项目实证记忆")


class CriticReport(BaseModel):
    """Critic 裁判门禁审查报告"""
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

FILE_REF_REGEX = re.compile(
    r"([A-Za-z0-9_./\\-]+\.(?:java|kt|py|go|cs|vue|js|ts|jsx|tsx|xml|sql|yml|yaml|json|md))"
)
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


def _resolve_anchor_file_on_disk(ref_path: str, ctx: EvidenceContext) -> Optional[str]:
    """当上下文提供了 project_root/client_root 时，安全解析锚点对应的磁盘真实文件以核验行号区间"""
    bases = [b for b in (ctx.project_root, ctx.client_root) if b and os.path.isdir(b)]
    if not bases or not ref_path:
        return None
    norm = ref_path.replace("\\", "/").lstrip("./")
    if not norm or os.path.isabs(norm) or ".." in norm.split("/"):
        return None

    # 1. 直接相对路径拼接
    for base in bases:
        base_abs = os.path.abspath(base)
        cand = os.path.abspath(os.path.join(base_abs, norm.replace("/", os.sep)))
        if cand.startswith(base_abs + os.sep) and os.path.isfile(cand):
            return cand

    # 2. 从 observed_files 的完整路径中定位匹配项
    norm_l = norm.lower()
    for obs in ctx.observed_files:
        obs_norm = (obs or "").replace("\\", "/").lstrip("./")
        obs_l = obs_norm.lower()
        if obs_l == norm_l or obs_l.endswith("/" + norm_l) or os.path.basename(obs_l) == norm_l:
            for base in bases:
                base_abs = os.path.abspath(base)
                cand = os.path.abspath(os.path.join(base_abs, obs_norm.replace("/", os.sep)))
                if cand.startswith(base_abs + os.sep) and os.path.isfile(cand):
                    return cand
    return None


def _match_observed_path(
    norm_ref: str,
    observed_lower: Set[str],
    observed_full_paths: Set[str],
    observed_basenames: Set[str],
) -> bool:
    if "/" in norm_ref and observed_full_paths:
        return any(
            obs == norm_ref or obs.endswith("/" + norm_ref) or norm_ref.endswith("/" + obs)
            for obs in observed_full_paths
        )
    base_ref = os.path.basename(norm_ref)
    return (
        norm_ref in observed_lower
        or base_ref in observed_basenames
        or any(obs.endswith("/" + norm_ref) for obs in observed_lower)
    )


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
    observed_lower = {p.replace("\\", "/").lstrip("./").lower() for p in ctx.observed_files if p}
    observed_full_paths = {p for p in observed_lower if "/" in p}
    observed_basenames = {os.path.basename(p) for p in observed_lower}

    total_anchors = 0
    grounded_anchors = 0
    file_lines_cache: Dict[str, List[str]] = {}

    for i, rule in enumerate(asset.business_rules, 1):
        rid = rule.rule_id or f"BR_{i:03d}"
        anchor_str = rule.code_anchor or ""
        refs = FILE_REF_REGEX.findall(anchor_str)
        struct_anchor = getattr(rule, "anchor", None)
        if not refs and struct_anchor and struct_anchor.file and struct_anchor.grounding != "inferred":
            refs = [struct_anchor.file]

        for fname in refs:
            norm_ref = fname.replace("\\", "/").lstrip("./").lower()
            if not norm_ref:
                continue
            total_anchors += 1
            if not _match_observed_path(norm_ref, observed_lower, observed_full_paths, observed_basenames):
                findings.append(CriticFinding(
                    code="UNOBSERVED_ANCHOR",
                    severity="ISSUE",
                    stage="STAGE1_SRS",
                    message=(
                        f"规则 {rid} 的 code_anchor 引用了未在本轮切片或工具读取中出现的源码文件 '{fname}'。"
                        f"请使用 search_code/codegraph_explore 查证该文件，或移除虚构文件锚点。"
                    ),
                    blocks_memory=True,
                ))
                continue

            # 若具备结构化行号且上下文带有源码根目录，进一步核验行号区间与符号存在性
            line_ok = True
            if (
                struct_anchor is not None
                and struct_anchor.grounding != "inferred"
                and struct_anchor.line_start is not None
                and (ctx.project_root or ctx.client_root)
            ):
                abs_f = _resolve_anchor_file_on_disk(fname, ctx)
                if abs_f:
                    if abs_f not in file_lines_cache:
                        try:
                            with open(abs_f, "r", encoding="utf-8", errors="ignore") as fp:
                                file_lines_cache[abs_f] = fp.readlines()
                        except Exception:
                            file_lines_cache[abs_f] = []
                    lines = file_lines_cache[abs_f]
                    total_lines = len(lines)
                    if total_lines > 0 and (struct_anchor.line_start < 1 or struct_anchor.line_start > total_lines):
                        line_ok = False
                        findings.append(CriticFinding(
                            code="ANCHOR_LINE_OUT_OF_RANGE",
                            severity="ISSUE",
                            stage="STAGE1_SRS",
                            message=(
                                f"规则 {rid} 的 code_anchor 行号越界: '{fname}:{struct_anchor.line_start}' "
                                f"(文件实际仅 {total_lines} 行)，请核对真实行号。"
                            ),
                            blocks_memory=True,
                        ))
                    elif total_lines > 0 and struct_anchor.symbol:
                        sym = struct_anchor.symbol.strip()
                        if len(sym) >= 2 and not any(sym in ln for ln in lines):
                            findings.append(CriticFinding(
                                code="ANCHOR_SYMBOL_NOT_FOUND",
                                severity="WARNING",
                                stage="STAGE1_SRS",
                                message=f"规则 {rid} 声称的符号 '{sym}' 未在文件 '{fname}' 中出现，请核查锚点准确性。",
                                blocks_memory=False,
                            ))
            if line_ok:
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
        obs.endswith((".java", ".kt", ".py", ".go", ".cs"))
        for obs in observed_lower
    )
    has_any_local_backend = any(s.matched for s in ctx.backend_slices) or has_observed_backend
    if ctx.network_calls and not has_any_local_backend:
        for rule in asset.business_rules:
            if rule.tier == "BACKEND_SERVICE" and re.search(r"\.(?:java|kt):\d+", rule.code_anchor or ""):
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

        score = 1.0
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
