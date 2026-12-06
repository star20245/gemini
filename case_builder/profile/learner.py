"""Read-only Error-Driven Harness diagnostic reporter (`code2req learn`)."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple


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


def _classify_finding_bucket(
    code: str,
    message: str,
    *,
    is_semantic_contradiction: bool,
    is_unverifiable: bool,
) -> Tuple[str, str, str]:
    """Classify into A (tool/context gap) > B (judge bias) > C (writer habit)."""
    cu = (code or "").upper()
    msg = message or ""

    # Wave-2 deterministic rule_lint codes
    if cu == "RULE_LINT_UI_MISSING_TEMPLATE":
        return "A", "A_RULE_LINT_UI_MISSING_TEMPLATE", "前端视图状态规则缺少模板绑定行覆盖"
    if cu == "RULE_LINT_MISSING_CONST_DEF":
        return "A", "A_RULE_LINT_MISSING_CONST_DEF", "规则引用常量但锚点未覆盖同文件常量定义行"
    if cu in ("RULE_LINT_GLOBAL_CLAIM", "RULE_LINT_COMPOUND_SINGLE_ANCHOR"):
        return "C", f"C_{cu}", f"规则粒度/锚点对齐习惯 ({cu})"

    # Bucket A: missing context / truncation / tool blind spot / anchor gap
    if is_unverifiable or cu in (
        "SEMANTIC_UNVERIFIABLE",
        "SEMANTIC_BATCH_SKIPPED",
        "SEMANTIC_OMITTED",
        "UNOBSERVED_FILE_CITATION",
        "UNOBSERVED_LINE_RANGE",
        "MISSING_BACKEND_SLICE",
        "ANOMALY_ZERO_API",
        "ANOMALY_UNRESOLVED_API",
        "ANOMALY_EMPTY_DICT",
    ) or any(k in msg for k in ("切片", "未包含", "未提供", "截断", "未观察", "无法确认")):
        if "SQL" in msg or "Mapper" in msg:
            return "A", "A_MISSING_SQL_CONTEXT", "后端 Mapper/SQL 切片缺失导致无法证伪或证实"
        if "被调" in msg or "方法" in msg or "注解" in msg:
            return "A", "A_TRUNCATED_CALLEE_SLICE", "切片截断或未包含被调方法/相邻注解"
        return "A", "A_CONTEXT_OR_TOOL_GAP", "上下文切片不足或工具盲区"

    # Bucket B: judge calibration bias (semantic contradiction on annotations/metadata/UI)
    if is_semantic_contradiction or cu in ("SEMANTIC_CONTRADICTION", "SEMANTIC_BODY_CONTRADICTION"):
        if re.search(r"@(?:OperateLog|Log|Audit)\b", msg, re.I):
            return "B", "B_JUDGE_AUDIT_ANNOTATION", "裁判误将审计注解元数据当作业务风险否定依据"
        if re.search(r":disabled|置灰|按钮", msg, re.I):
            return "B", "B_JUDGE_UI_DISABLED_INFERENCE", "裁判在缺少模板上下文时反推前端按钮禁用状态"
        return "B", "B_JUDGE_SEMANTIC_DISPUTE", "Tier-2 语义裁判驳回需人工复核标尺"

    # Bucket C: writer / model habit
    return "C", f"C_{cu or 'WRITER_HABIT'}", f"模型编写/锚定习惯偏差 ({cu or 'GENERAL'})"


def _build_yaml_draft(cluster_key: str, bucket: str) -> str:
    if bucket == "A":
        return ""
    if cluster_key == "B_JUDGE_AUDIT_ANNOTATION":
        return (
            "- id: audit_annotation_not_biz_risk\n"
            "  role: judge\n"
            '  when: { ext: [".java"], regex: "@(?:OperateLog|Log)\\\\b" }\n'
            '  text: "仅依据控制流、边界校验与权限拦截判定矛盾；严禁仅凭审计注解否定业务风险描述。"'
        )
    if bucket == "B":
        return (
            "- id: judge_custom_calibration\n"
            "  role: judge\n"
            '  when: { ext: [".java"] }\n'
            '  text: "请结合项目实际规范核对，勿将框架切面或元数据误判为业务矛盾。"'
        )
    return (
        "- id: writer_custom_habit_fix\n"
        "  role: writer\n"
        '  when: { ext: [".java", ".vue"] }\n'
        '  text: "请严格拆分为独立单句业务规则，并显式说明框架隐式约束。"'
    )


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
            }
        return buckets[key]

    for feat in features:
        page_name = str(feat.get("feature_name") or feat.get("entry_path") or "unknown")
        meta = feat.get("agent_metadata") or {}
        is_draft = bool(feat.get("_is_draft")) or not bool(meta.get("critic_passed", True))
        critic_hist = meta.get("critic_history") or []
        had_first_fail = any(not bool(h.get("passed", True)) for h in critic_hist)
        first_fail_fixed = had_first_fail and not is_draft

        rejected_samples = meta.get("rejected_samples") or []
        sem_verdicts = meta.get("semantic_verdicts") or []
        seen_keys_for_page = set()

        # 1) Process rejected_samples (from Critic rejections, including first-fail->fixed)
        for rs in rejected_samples:
            if not isinstance(rs, dict):
                continue
            reason = str(rs.get("reason") or "")
            bucket, key, title = _classify_finding_bucket(
                "SEMANTIC_CONTRADICTION", reason, is_semantic_contradiction=True, is_unverifiable=False
            )
            entry = _ensure(bucket, key, title)
            if page_name not in entry["pages"]:
                entry["pages"].append(page_name)
            if first_fail_fixed and page_name not in entry["first_fail_fixed"]:
                entry["first_fail_fixed"].append(page_name)
            if is_draft and page_name not in entry["final_fail"]:
                entry["final_fail"].append(page_name)
            if len(entry["samples"]) < 3:
                entry["samples"].append({
                    "page": page_name,
                    "rule_claim": str(rs.get("rule_claim") or ""),
                    "source_excerpt": str(rs.get("source_excerpt") or ""),
                    "reason": reason,
                })
            seen_keys_for_page.add(key)

        # 2) Process semantic_verdicts (CONTRADICTED / UNVERIFIABLE)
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
            reason = str(sv.get("reason") or "")
            is_con = verdict == "CONTRADICTED"
            is_unv = verdict == "UNVERIFIABLE"
            bucket, key, title = _classify_finding_bucket(
                "SEMANTIC_CONTRADICTION" if is_con else "SEMANTIC_UNVERIFIABLE",
                reason,
                is_semantic_contradiction=is_con,
                is_unverifiable=is_unv,
            )
            entry = _ensure(bucket, key, title)
            if page_name not in entry["pages"]:
                entry["pages"].append(page_name)
            if first_fail_fixed and page_name not in entry["first_fail_fixed"]:
                entry["first_fail_fixed"].append(page_name)
            if is_draft and page_name not in entry["final_fail"]:
                entry["final_fail"].append(page_name)
            if len(entry["samples"]) < 3:
                rid_u = str(sv.get("rule_id") or "").strip().upper()
                clauses = sv.get("unsupported_clauses") or []
                clause_note = f" [未证实子句: {'; '.join(str(c) for c in clauses[:2])}]" if clauses else ""
                entry["samples"].append({
                    "page": page_name,
                    "rule_claim": "[SRS_BODY]" if rid_u == "SRS_BODY" else rule_desc_map.get(rid_u, rid_u),
                    "source_excerpt": str(sv.get("evidence_quote") or ""),
                    "reason": reason + clause_note,
                })
            seen_keys_for_page.add(key)

        # 2b) Process Wave-2 structured rule_lint summary
        lint_by_code = (meta.get("rule_lint") or {}).get("by_code") or {}
        for lcode, linfo in lint_by_code.items():
            if not isinstance(linfo, dict) or not linfo.get("count"):
                continue
            bucket, key, title = _classify_finding_bucket(
                str(lcode), str(lcode), is_semantic_contradiction=False, is_unverifiable=False
            )
            if key in seen_keys_for_page:
                continue
            entry = _ensure(bucket, key, title)
            if page_name not in entry["pages"]:
                entry["pages"].append(page_name)
            if len(entry["samples"]) < 3:
                rids = ", ".join(str(x) for x in (linfo.get("rule_ids") or [])[:3])
                entry["samples"].append({
                    "page": page_name,
                    "rule_claim": rids or str(lcode),
                    "source_excerpt": "",
                    "reason": f"Wave-2 静态对齐检查命中 {lcode} (共 {linfo.get('count')} 处)",
                })
            seen_keys_for_page.add(key)

        # 3) Process critic_history issues & finding_codes (for Bucket C or missed A/B)
        for h in critic_hist:
            if not isinstance(h, dict) or h.get("passed", True):
                continue
            codes = list(h.get("finding_codes") or [])
            issues = list(h.get("issues") or [])
            for idx, iss in enumerate(issues):
                code = codes[idx] if idx < len(codes) else ""
                bucket, key, title = _classify_finding_bucket(
                    code, str(iss), is_semantic_contradiction=False, is_unverifiable=False
                )
                if key in seen_keys_for_page:
                    continue
                entry = _ensure(bucket, key, title)
                if page_name not in entry["pages"]:
                    entry["pages"].append(page_name)
                if first_fail_fixed and page_name not in entry["first_fail_fixed"]:
                    entry["first_fail_fixed"].append(page_name)
                if is_draft and page_name not in entry["final_fail"]:
                    entry["final_fail"].append(page_name)
                if len(entry["samples"]) < 3:
                    entry["samples"].append({
                        "page": page_name,
                        "rule_claim": code or "CriticIssue",
                        "source_excerpt": "",
                        "reason": str(iss),
                    })
                seen_keys_for_page.add(key)

    order_map = {"A": 0, "B": 1, "C": 2}
    clusters: List[LearnCluster] = []
    for key, info in buckets.items():
        if len(info["pages"]) < min_pages:
            continue
        b = info["bucket"]
        advice = (
            "归口引擎/适配器/Phase 0 修复，严禁用 Prompt 规则掩盖工具缺陷。"
            if b == "A"
            else (
                "请核对下方对账样本；若确属裁判标尺偏差，复制 YAML 至 `.casebuilder/rules.yml` 后用 `all --include` 抽跑验证。"
                if b == "B"
                else "请复制 YAML 规则至 `.casebuilder/rules.yml` 规范模型编写习惯，并用 `all --include` 抽跑验证。"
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
                yaml_draft=_build_yaml_draft(key, b),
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
        lines.append("> 未发现跨 `>= 3` 页的高频错误聚类，当前配置与上下文切片健康。")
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
                    "### 可复制规则草案（`.casebuilder/rules.yml`）",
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
