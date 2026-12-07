"""Read-only Error-Driven Harness diagnostic reporter (`code2req learn`)."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

_BUCKET_A_CODES = frozenset({
    "SEMANTIC_UNVERIFIABLE",
    "SEMANTIC_BATCH_SKIPPED",
    "SEMANTIC_OMITTED",
    "SEMANTIC_VERIFIER_SKIPPED",
    "SEMANTIC_BODY_CHECK_SKIPPED",
    "UNOBSERVED_ANCHOR",
    "ANCHOR_LINE_UNOBSERVED",
    "ANCHOR_LINE_OUT_OF_RANGE",
    "ANCHOR_SYMBOL_NOT_FOUND",
    "MISSING_SOURCE_ANCHOR",
    "HIGH_ANOMALY_ALL_INFERRED",
    "UNRESOLVED_DICT_ENUM_HINT",
    "RULE_LINT_MISSING_CONST_DEF",
})

_NON_CODE_EXTS = frozenset({
    ".json", ".md", ".txt", ".yml", ".yaml", ".toml", ".lock", ".log",
    ".csv", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".map",
})
_EXT_RE = re.compile(r"^\.[a-z0-9]{1,8}$")


@dataclass
class LearnCluster:
    bucket: str  # "A" | "B" | "C"
    cluster_key: str
    title: str
    pages: List[str] = field(default_factory=list)
    first_fail_then_fixed_pages: List[str] = field(default_factory=list)
    final_fail_pages: List[str] = field(default_factory=list)
    samples: List[Dict[str, str]] = field(default_factory=list)
    yaml_draft: str = ""
    action_advice: str = ""


@dataclass
class LearnReport:
    total_pages: int
    draft_pages: int
    clusters: List[LearnCluster] = field(default_factory=list)
    markdown: str = ""


def _load_features_and_drafts(assets_path: Path) -> Tuple[List[Dict[str, Any]], int]:
    raw = json.loads(assets_path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        features = [dict(x) for x in raw if isinstance(x, dict)]
    elif isinstance(raw, dict):
        features = [dict(x) for x in raw.get("features", raw.get("items", [])) if isinstance(x, dict)]
    else:
        features = []

    drafts_dir = assets_path.parent / "drafts"
    draft_count = 0
    if drafts_dir.is_dir():
        for dp in sorted(drafts_dir.glob("*.json")):
            try:
                d = json.loads(dp.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    d["_is_draft"] = True
                    features.append(d)
                    draft_count += 1
            except Exception:
                continue
    return features, draft_count


def _extract_ext_from_path(raw_path: str) -> str:
    token = (raw_path or "").strip().strip("`'\"").split(":", 1)[0].strip()
    if not token or "契约推演" in token:
        return ""
    ext = Path(token).suffix.lower()
    if ext and ext not in _NON_CODE_EXTS and _EXT_RE.match(ext):
        return ext
    return ""


def _extract_page_code_exts(feat: Dict[str, Any]) -> List[str]:
    exts: List[str] = []
    seen = set()

    def _add(raw_path: str) -> None:
        ext = _extract_ext_from_path(raw_path)
        if ext and ext not in seen:
            seen.add(ext)
            exts.append(ext)

    for rule in (feat.get("business_rules") or []):
        if not isinstance(rule, dict):
            continue
        anchor_str = str(rule.get("code_anchor") or "")
        for part in re.split(r"[;,\s]+", anchor_str):
            if part:
                _add(part)
        anchor_obj = rule.get("anchor")
        if isinstance(anchor_obj, dict) and anchor_obj.get("file"):
            _add(str(anchor_obj["file"]))

    if not exts:
        meta = feat.get("agent_metadata") or {}
        for obs in (meta.get("observed_files") or []):
            if isinstance(obs, str):
                _add(obs)
    return exts


def _classify_finding_bucket(
    code: str,
    *,
    is_semantic_contradiction: bool = False,
    is_unverifiable: bool = False,
) -> Tuple[str, str, str]:
    """Classify purely from structured signals: A (context/tool gap) > B (judge dispute) > C (writer habit)."""
    cu = (code or "").strip().upper()

    if is_unverifiable or cu in _BUCKET_A_CODES:
        key_suffix = cu or "SEMANTIC_UNVERIFIABLE"
        return "A", f"A_{key_suffix}", f"上下文/锚点缺口 ({key_suffix})"

    if is_semantic_contradiction or cu in ("SEMANTIC_CONTRADICTION", "SEMANTIC_BODY_CONTRADICTION"):
        key_suffix = cu or "SEMANTIC_CONTRADICTION"
        return "B", f"B_{key_suffix}", f"语义裁判分歧待复核 ({key_suffix})"

    key_suffix = cu or "WRITER_HABIT"
    return "C", f"C_{key_suffix}", f"模型编写/规范习惯 ({key_suffix})"


def _slug(cluster_key: str) -> str:
    raw = re.sub(r"^[ABC]_", "", (cluster_key or "").strip(), flags=re.I)
    cleaned = re.sub(r"[^a-z0-9]+", "_", raw.lower()).strip("_")
    return cleaned or "rule"


def _build_yaml_draft(cluster_key: str, bucket: str, exts: Sequence[str] = ()) -> str:
    if bucket == "A":
        return ""
    role = "judge" if bucket == "B" else "writer"
    rule_id = f"{role}_{_slug(cluster_key)}"
    lines = [
        f"- id: {rule_id}",
        f"  role: {role}",
    ]
    clean_exts = [e for e in exts if e]
    if clean_exts:
        lines.append(f"  when: {{ ext: {json.dumps(clean_exts, ensure_ascii=False)} }}")
    placeholder = (
        "TODO: 若经核对确属裁判标尺误杀，请在此填写 1 句项目裁判规则（<=80字）"
        if bucket == "B"
        else "TODO: 请结合上方样本在此填写 1 句项目编写规范（<=80字）"
    )
    lines.append(f"  text: {json.dumps(placeholder, ensure_ascii=False)}")
    return "\n".join(lines)


def analyze_learning_report(
    assets_path: str | Path,
    *,
    min_pages: int = 3,
    output_path: Optional[str | Path] = None,
) -> LearnReport:
    """Analyze all_test_cases.json (+ drafts/) and generate a read-only A/B/C report."""
    ap = Path(assets_path)
    features, draft_count = _load_features_and_drafts(ap)

    buckets: Dict[str, Dict[str, Any]] = {}

    def _ensure(bucket: str, key: str, title: str) -> Dict[str, Any]:
        if key not in buckets:
            buckets[key] = {
                "bucket": bucket,
                "title": title,
                "pages": [],
                "first_fail_fixed": [],
                "final_fail": [],
                "samples": [],
                "ext_counts": Counter(),
            }
        return buckets[key]

    def _record(
        entry: Dict[str, Any],
        page_name: str,
        page_exts: Sequence[str],
        *,
        first_fail_fixed: bool,
        is_draft: bool,
        sample: Optional[Dict[str, str]] = None,
    ) -> None:
        if page_name not in entry["pages"]:
            entry["pages"].append(page_name)
            entry["ext_counts"].update(page_exts)
        if first_fail_fixed and page_name not in entry["first_fail_fixed"]:
            entry["first_fail_fixed"].append(page_name)
        if is_draft and page_name not in entry["final_fail"]:
            entry["final_fail"].append(page_name)
        if sample is not None and len(entry["samples"]) < 3:
            entry["samples"].append(sample)

    for feat in features:
        page_name = str(feat.get("feature_name") or feat.get("entry_path") or "unknown")
        page_exts = _extract_page_code_exts(feat)
        meta = feat.get("agent_metadata") or {}
        is_draft = bool(feat.get("_is_draft")) or not bool(meta.get("critic_passed", True))
        critic_hist = meta.get("critic_history") or []
        had_first_fail = any(not bool(h.get("passed", True)) for h in critic_hist)
        first_fail_fixed = had_first_fail and not is_draft

        rejected_samples = meta.get("rejected_samples") or []
        sem_verdicts = meta.get("semantic_verdicts") or []
        seen_keys_for_page = set()

        # 1) Critic rejected_samples (including first-fail -> fixed)
        for rs in rejected_samples:
            if not isinstance(rs, dict):
                continue
            rid_u = str(rs.get("rule_id") or "").strip().upper()
            code = "SEMANTIC_BODY_CONTRADICTION" if rid_u == "SRS_BODY" else "SEMANTIC_CONTRADICTION"
            bucket, key, title = _classify_finding_bucket(code, is_semantic_contradiction=True)
            entry = _ensure(bucket, key, title)
            _record(
                entry,
                page_name,
                page_exts,
                first_fail_fixed=first_fail_fixed,
                is_draft=is_draft,
                sample={
                    "page": page_name,
                    "rule_claim": str(rs.get("rule_claim") or ""),
                    "source_excerpt": str(rs.get("source_excerpt") or ""),
                    "reason": str(rs.get("reason") or ""),
                },
            )
            seen_keys_for_page.add(key)

        # 2) Semantic verdicts (CONTRADICTED / UNVERIFIABLE)
        rule_desc_map = {
            str(r.get("rule_id") or "").strip().upper(): str(r.get("description") or "")
            for r in (feat.get("business_rules") or [])
            if isinstance(r, dict)
        }
        for sv in sem_verdicts:
            if not isinstance(sv, dict):
                continue
            verdict = str(sv.get("verdict") or "").upper()
            if verdict not in ("CONTRADICTED", "UNVERIFIABLE"):
                continue
            rid_u = str(sv.get("rule_id") or "").strip().upper()
            is_con = verdict == "CONTRADICTED"
            is_unv = verdict == "UNVERIFIABLE"
            code = (
                ("SEMANTIC_BODY_CONTRADICTION" if rid_u == "SRS_BODY" else "SEMANTIC_CONTRADICTION")
                if is_con
                else "SEMANTIC_UNVERIFIABLE"
            )
            bucket, key, title = _classify_finding_bucket(
                code,
                is_semantic_contradiction=is_con,
                is_unverifiable=is_unv,
            )
            entry = _ensure(bucket, key, title)
            clauses = sv.get("unsupported_clauses") or []
            clause_note = f" [未证实子句: {'; '.join(str(c) for c in clauses[:2])}]" if clauses else ""
            _record(
                entry,
                page_name,
                page_exts,
                first_fail_fixed=first_fail_fixed,
                is_draft=is_draft,
                sample={
                    "page": page_name,
                    "rule_claim": "[SRS_BODY]" if rid_u == "SRS_BODY" else rule_desc_map.get(rid_u, rid_u),
                    "source_excerpt": str(sv.get("evidence_quote") or ""),
                    "reason": str(sv.get("reason") or "") + clause_note,
                },
            )
            seen_keys_for_page.add(key)

        # 3) Structured static rule_lint warnings
        lint_by_code = (meta.get("rule_lint") or {}).get("by_code") or {}
        for lcode, linfo in lint_by_code.items():
            if not isinstance(linfo, dict) or not linfo.get("count"):
                continue
            bucket, key, title = _classify_finding_bucket(str(lcode))
            if key in seen_keys_for_page:
                continue
            entry = _ensure(bucket, key, title)
            rids = ", ".join(str(x) for x in (linfo.get("rule_ids") or [])[:3])
            _record(
                entry,
                page_name,
                page_exts,
                first_fail_fixed=first_fail_fixed,
                is_draft=is_draft,
                sample={
                    "page": page_name,
                    "rule_claim": rids or str(lcode),
                    "source_excerpt": "",
                    "reason": f"静态对齐检查命中 {lcode} (共 {linfo.get('count')} 处)",
                },
            )
            seen_keys_for_page.add(key)

        # 4) Failed critic_history turns: structured `findings` list (no legacy fallback)
        for h in critic_hist:
            if not isinstance(h, dict) or h.get("passed", True):
                continue
            for finding in (h.get("findings") or []):
                if not isinstance(finding, dict):
                    continue
                if str(finding.get("severity") or "ISSUE").upper() != "ISSUE":
                    continue
                code = str(finding.get("code") or "").strip()
                if not code:
                    continue
                bucket, key, title = _classify_finding_bucket(code)
                if key in seen_keys_for_page:
                    continue
                entry = _ensure(bucket, key, title)
                _record(
                    entry,
                    page_name,
                    page_exts,
                    first_fail_fixed=first_fail_fixed,
                    is_draft=is_draft,
                    sample={
                        "page": page_name,
                        "rule_claim": code,
                        "source_excerpt": "",
                        "reason": str(finding.get("message") or ""),
                    },
                )
                seen_keys_for_page.add(key)

    order_map = {"A": 0, "B": 1, "C": 2}
    clusters: List[LearnCluster] = []
    for key, info in buckets.items():
        if len(info["pages"]) < min_pages:
            continue
        b = info["bucket"]
        top_exts = [ext for ext, _ in sorted(info["ext_counts"].items(), key=lambda kv: (-kv[1], kv[0]))[:2]]
        advice = (
            "归口引擎/适配器/Phase 0 修复，严禁用 Prompt 规则掩盖工具缺陷。"
            if b == "A"
            else (
                "请核对下方对账样本；若确属裁判标尺偏差，补充下方规则骨架后写入 `.casebuilder/rules.yml` 并用 `all --include` 抽跑验证。"
                if b == "B"
                else "请结合上方样本补充下方规则骨架，写入 `.casebuilder/rules.yml` 并用 `all --include` 抽跑验证。"
            )
        )
        clusters.append(
            LearnCluster(
                bucket=b,
                cluster_key=key,
                title=info["title"],
                pages=info["pages"],
                first_fail_then_fixed_pages=info["first_fail_fixed"],
                final_fail_pages=info["final_fail"],
                samples=info["samples"],
                yaml_draft=_build_yaml_draft(key, b, top_exts),
                action_advice=advice,
            )
        )

    clusters.sort(key=lambda c: (order_map.get(c.bucket, 9), -len(c.pages), c.cluster_key))

    lines = [
        "# Code2Req 离线诊断报告 (`learn_report.md`)",
        "",
        f"- 资产输入: `{ap}`",
        f"- 扫描页面总数: **{len(features)}**（含 `drafts/` 隔离页 **{draft_count}**）",
        f"- 聚类阈值: `>= {min_pages}` 页 | 命中高频错聚类: **{len(clusters)}** 项",
        "- 优先级原则: **桶 A（缺上下文/工具盲区）> 桶 B（裁判标尺偏差）> 桶 C（模型习惯）**（本报告为只读诊断，不自动修改任何配置）",
        "",
    ]
    if not clusters:
        lines.append(f"> 未发现跨 `>= {min_pages}` 页的高频错误聚类，当前配置与上下文切片健康。")
    else:
        for c in clusters:
            lines.extend([
                f"## [桶 {c.bucket}] {c.title}（波及 {len(c.pages)} 页）",
                "",
                f"- **波及页面**: {', '.join(c.pages)}",
                f"- **首败→修通**: {len(c.first_fail_then_fixed_pages)} 页 | **终败隔离**: {len(c.final_fail_pages)} 页",
                f"- **处置建议**: {c.action_advice}",
                "",
            ])
            if c.samples:
                lines.append("### 源码对账样本")
                lines.append("")
                lines.append("| 页面 | 规则断言 | 源码原句 | 驳回/未证实理由 |")
                lines.append("| :--- | :--- | :--- | :--- |")
                for s in c.samples[:3]:
                    rc = (s["rule_claim"] or "-").replace("|", "\\|").replace("\n", " ")[:100]
                    ex = (s["source_excerpt"] or "-").replace("|", "\\|").replace("\n", " ")[:100]
                    rs = (s["reason"] or "-").replace("|", "\\|").replace("\n", " ")[:140]
                    lines.append(f"| {s['page']} | {rc} | {ex} | {rs} |")
                lines.append("")
            if c.yaml_draft:
                lines.extend([
                    "### 规则骨架草案（`.casebuilder/rules.yml`）",
                    "",
                    "```yaml",
                    c.yaml_draft,
                    "```",
                    "",
                ])

    md = "\n".join(lines)
    if output_path is not None:
        op = Path(output_path)
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(md, encoding="utf-8")

    return LearnReport(total_pages=len(features), draft_pages=draft_count, clusters=clusters, markdown=md)
