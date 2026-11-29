import collections
from typing import Any, Dict, List, Optional

from .models import (
    AuditDiffReport,
    AuditMetrics,
    AuditReport,
    MetricRegression,
    RootCauseCluster,
    SampleEvidence,
)

_SEVERITY_WEIGHT = {"HIGH": 3, "MEDIUM": 2, "LOW": 1}
_SEVERITY_ORDER = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}


def _normalize_url_prefix(path: str) -> str:
    segs = [s for s in (path or "").strip().split("/") if s]
    if not segs:
        return "/"
    if segs[0] == "{param}":
        return "{param}/*"
    if len(segs) >= 2:
        return f"/{segs[0]}/{segs[1]}/*"
    return f"/{segs[0]}/*"


def build_clusters(
    metrics: AuditMetrics,
    entry_records: List[Dict[str, Any]],
    xml_stats: Optional[Dict[str, Any]] = None,
    telemetry: Optional[Dict[str, Any]] = None,
) -> List[RootCauseCluster]:
    """基于全仓指标与逐入口记录，评估 INV-01..INV-06 并按根因指纹聚类排序"""
    clusters: List[RootCauseCluster] = []
    xml_stats = xml_stats or {"xml_count": 0, "vendor_suffixes": []}
    telemetry = telemetry or {}

    def _add(
        cluster_id: str,
        probe_id: str,
        severity: str,
        affected: int,
        recommended_layer: str,
        suggested_targets: List[str],
        summary: str,
        samples: List[SampleEvidence],
    ):
        clusters.append(RootCauseCluster(
            cluster_id=cluster_id,
            probe_id=probe_id,
            severity=severity,
            impact_score=max(1, affected) * _SEVERITY_WEIGHT.get(severity, 1),
            affected_entries=affected,
            recommended_layer=recommended_layer,
            suggested_targets=suggested_targets,
            summary=summary,
            samples=samples[:3],
        ))

    # ── INV-02: 图谱索引陈旧度（最高优先级诊断，决定 INV-01/INV-03 是否误报）──
    stale_index = metrics.backend_controller_files >= 5 and metrics.registered_routes <= 2
    if stale_index:
        _add(
            cluster_id="INV02_STALE_OR_MISSING_INDEX",
            probe_id="INV-02",
            severity="HIGH",
            affected=max(1, metrics.total_entries),
            recommended_layer="INDEX_REFRESH",
            suggested_targets=["codegraph init"],
            summary=(
                f"后端存在 {metrics.backend_controller_files} 个 Controller 文件，但 CodeGraph 仅索引到 "
                f"{metrics.registered_routes} 条路由，请先在项目根执行 `codegraph init` 刷新图谱索引。"
            ),
            samples=[],
        )

    # ── INV-01: 路由匹配与占位符退化率 ──
    param_prefix_samples: List[SampleEvidence] = []
    param_prefix_entries = set()
    prefix_groups: Dict[str, List[SampleEvidence]] = collections.defaultdict(list)
    prefix_entry_sets: Dict[str, set] = collections.defaultdict(set)

    for rec in entry_records:
        for um in rec.get("unmatched_calls", []):
            path = um.get("path", "")
            method = um.get("method", "GET")
            norm_p = _normalize_url_prefix(path)
            ev = SampleEvidence(
                entry_title=rec["entry_title"],
                route_path=rec["route_path"],
                component_path=rec["component_path"],
                detail=f"未命中调用: {method} {path}",
            )
            if norm_p == "{param}/*":
                param_prefix_entries.add(rec["component_path"])
                if len(param_prefix_samples) < 3:
                    param_prefix_samples.append(ev)
            else:
                prefix_entry_sets[norm_p].add(rec["component_path"])
                if len(prefix_groups[norm_p]) < 3:
                    prefix_groups[norm_p].append(ev)

    param_ratio = (
        metrics.param_prefix_unmatched_calls / metrics.unmatched_calls_total
        if metrics.unmatched_calls_total > 0 else 0.0
    )
    if metrics.param_prefix_unmatched_calls >= 2 or (metrics.unmatched_calls_total >= 5 and param_ratio > 0.10):
        _add(
            cluster_id="INV01_PARAM_PREFIX_URL",
            probe_id="INV-01",
            severity="HIGH",
            affected=len(param_prefix_entries) or metrics.param_prefix_unmatched_calls,
            recommended_layer="ENGINE_HEAL",
            suggested_targets=["vue_adapter", "path_normalizer"],
            summary=(
                f"检测到 {metrics.param_prefix_unmatched_calls} 次未匹配接口以 `{{param}}` 开头 "
                f"（占比 {param_ratio:.0%}），通常由模板前缀常量未展开导致。"
            ),
            samples=param_prefix_samples,
        )

    if not stale_index and metrics.registered_routes >= 5:
        if entry_records:
            entries_with_calls = sum(
                1 for r in entry_records
                if r.get("calls_count", 0) > 0 and not r.get("all_calls_ignored")
            )
        else:
            entries_with_calls = max(0, metrics.total_entries - metrics.zero_call_entries)
        if entries_with_calls >= 3:
            match_rate = metrics.matched_be_entries / entries_with_calls
            if match_rate < 0.50:
                top_prefixes = sorted(
                    prefix_entry_sets.items(),
                    key=lambda kv: (-len(kv[1]), kv[0])
                )[:3]
                top_desc = ", ".join(f"`{p}` ({len(s)}页)" for p, s in top_prefixes) or "无明显单一前缀"
                sample_pool = [ev for p, _ in top_prefixes for ev in prefix_groups[p][:1]]
                _add(
                    cluster_id="INV01_LOW_ROUTE_MATCH_RATE",
                    probe_id="INV-01",
                    severity="HIGH",
                    affected=max(1, entries_with_calls - metrics.matched_be_entries),
                    recommended_layer="DIALECT_CONFIG",
                    suggested_targets=[".casebuilder.yml", "path_normalizer"],
                    summary=(
                        f"全仓路由匹配率偏低 ({metrics.matched_be_entries}/{entries_with_calls} = {match_rate:.0%})，"
                        f"高频未命中前缀: {top_desc}。建议检查网关前缀或代理映射配置。"
                    ),
                    samples=sample_pool,
                )

    # ── INV-03: 后端抽表转化率 ──
    if metrics.matched_be_entries >= 1:
        table_rate = metrics.entries_with_tables / metrics.matched_be_entries
        should_flag_tables = (
            (metrics.matched_be_entries >= 3 and table_rate < 0.30)
            or (metrics.entries_with_tables == 0 and xml_stats.get("xml_count", 0) > 0)
        )
        if should_flag_tables:
            zero_tbl_samples = [
                SampleEvidence(
                    entry_title=r["entry_title"],
                    route_path=r["route_path"],
                    component_path=r["component_path"],
                    detail=f"命中 {r['matched_routes_count']} 条后端路由但抽取 0 张数据表",
                    related_files=r.get("controller_files", [])[:2],
                )
                for r in entry_records
                if r.get("matched_routes_count", 0) > 0 and r.get("tables_count", 0) == 0
            ]
            vendors = xml_stats.get("vendor_suffixes") or []
            vendor_hint = f"（仓库存在厂商后缀 XML: {', '.join(vendors)}）" if vendors else ""
            _add(
                cluster_id="INV03_ZERO_TABLE_CONVERSION",
                probe_id="INV-03",
                severity="HIGH",
                affected=metrics.matched_be_entries - metrics.entries_with_tables,
                recommended_layer="ENGINE_HEAL",
                suggested_targets=["graph_slicer", ".casebuilder.yml"],
                summary=(
                    f"后端抽表转化率过低 ({metrics.entries_with_tables}/{metrics.matched_be_entries} = {table_rate:.0%})，"
                    f"仓库共有 {xml_stats.get('xml_count', 0)} 份 XML 候选{vendor_hint}。"
                ),
                samples=zero_tbl_samples,
            )

    # ── INV-04: 上下文预算与 Controller 核心源码留存率 ──
    if metrics.max_call_tree_nodes > 60 or metrics.max_prompt_slice_chars > 36000:
        heavy_samples = [
            SampleEvidence(
                entry_title=r["entry_title"],
                route_path=r["route_path"],
                component_path=r["component_path"],
                detail=f"最大调用树 {r['max_tree_nodes']} 节点，Prompt 切片 {r['prompt_slice_chars']} 字符",
            )
            for r in sorted(entry_records, key=lambda x: (-x.get("prompt_slice_chars", 0), -x.get("max_tree_nodes", 0)))
            if r.get("max_tree_nodes", 0) > 60 or r.get("prompt_slice_chars", 0) > 36000
        ]
        _add(
            cluster_id="INV04_FANOUT_OR_BUDGET_OVERFLOW",
            probe_id="INV-04",
            severity="MEDIUM",
            affected=len(heavy_samples) or 1,
            recommended_layer="ENGINE_HEAL",
            suggested_targets=["graph_slicer", "orchestrator"],
            summary=(
                f"后端切片超过预算警戒线：最大调用树 {metrics.max_call_tree_nodes} 节点（阈值 60），"
                f"最大 Prompt 切片 {metrics.max_prompt_slice_chars} 字符（阈值 36000）。"
            ),
            samples=heavy_samples,
        )

    if metrics.controller_survival_rate < 0.90:
        starved = [
            SampleEvidence(
                entry_title=r["entry_title"],
                route_path=r["route_path"],
                component_path=r["component_path"],
                detail=f"depth<=1 核心 Controller/Service 代码被裁剪饿死（总切片 {r['prompt_slice_chars']} 字符）",
            )
            for r in entry_records
            if r.get("has_core_be") and not r.get("core_be_survived")
        ]
        _add(
            cluster_id="INV04_CONTROLLER_STARVATION",
            probe_id="INV-04",
            severity="HIGH",
            affected=len(starved) or 1,
            recommended_layer="MANUAL",
            suggested_targets=["orchestrator"],
            summary=(
                f"核心 Controller/Service 代码在最终 Prompt 中的留存率仅为 {metrics.controller_survival_rate:.0%} "
                f"（阈值 >= 90%），疑似超大 XML 或深层切片独占预算。"
            ),
            samples=starved,
        )

    # ── INV-05: 前端表单/字典/薄壳覆盖度 ──
    if metrics.total_entries > 0:
        zero_hint_rate = metrics.zero_field_with_hint_entries / metrics.total_entries
        if metrics.zero_field_with_hint_entries >= 2 and zero_hint_rate > 0.25:
            zf_samples = [
                SampleEvidence(
                    entry_title=r["entry_title"],
                    route_path=r["route_path"],
                    component_path=r["component_path"],
                    detail="源码含表单/校验线索但提取出 0 个结构化字段",
                )
                for r in entry_records
                if r.get("fields_count", 0) == 0 and r.get("has_form_hint")
            ]
            _add(
                cluster_id="INV05_ZERO_FIELD_WITH_FORM_HINT",
                probe_id="INV-05",
                severity="MEDIUM",
                affected=metrics.zero_field_with_hint_entries,
                recommended_layer="DIALECT_CONFIG",
                suggested_targets=[".casebuilder.yml", "vue_adapter"],
                summary=(
                    f"共 {metrics.zero_field_with_hint_entries}/{metrics.total_entries} ({zero_hint_rate:.0%}) "
                    "个页面包含表单/校验线索但结构化字段提取为 0，可能使用了未登记的自定义表单配置风格。"
                ),
                samples=zf_samples,
            )

    anomaly_layer_map = {
        "ANOMALY_ZERO_API": ("HIGH", "ENGINE_HEAL", ["vue_adapter"]),
        "ANOMALY_PARTIAL_API_LOSS": ("HIGH", "ENGINE_HEAL", ["vue_adapter", "js_ast"]),
        "ANOMALY_ZERO_UI_RULES": ("HIGH", "DIALECT_CONFIG", [".casebuilder.yml", "vue_adapter"]),
        "ANOMALY_SHELL_COMPONENT": ("HIGH", "DIALECT_CONFIG", [".casebuilder.yml", "vue_adapter"]),
        "ANOMALY_PARTIAL_DICT_LOSS": ("MEDIUM", "DIALECT_CONFIG", [".casebuilder.yml", "vue_adapter"]),
        "ANOMALY_PARTIAL_RULE_LOSS": ("MEDIUM", "ENGINE_HEAL", ["vue_adapter"]),
        "ANOMALY_ORPHAN_BACKEND": ("MEDIUM", "DIALECT_CONFIG", [".casebuilder.yml", "path_normalizer"]),
    }
    for code, (default_sev, rec_layer, targets) in anomaly_layer_map.items():
        cnt = metrics.anomaly_counts.get(code, 0)
        if cnt <= 0:
            continue
        # 若索引本身陈旧，避免重复把孤立路由当成核心故障
        if code == "ANOMALY_ORPHAN_BACKEND" and stale_index:
            continue
        sev = default_sev if cnt >= 2 else ("MEDIUM" if default_sev == "HIGH" else "LOW")
        samples = [
            SampleEvidence(
                entry_title=r["entry_title"],
                route_path=r["route_path"],
                component_path=r["component_path"],
                detail=r["anomaly_messages"].get(code, code),
            )
            for r in entry_records
            if code in r.get("anomaly_codes", ())
        ]
        _add(
            cluster_id=f"INV05_{code}",
            probe_id="INV-05",
            severity=sev,
            affected=cnt,
            recommended_layer=rec_layer,
            suggested_targets=targets,
            summary=f"全仓共 {cnt} 个入口触发 `{code}` 异常信号。",
            samples=samples,
        )

    # ── INV-06: 产后运行遥测分析 ──
    hotspots = telemetry.get("hotspots") or []
    if hotspots:
        top_hs = hotspots[:3]
        hs_desc = ", ".join(f"`{h['file']}` ({h['queried_entries']}页)" for h in top_hs)
        _add(
            cluster_id="INV06_TELEMETRY_HOTSPOT_FILES",
            probe_id="INV-06",
            severity="MEDIUM",
            affected=top_hs[0]["queried_entries"],
            recommended_layer="DIALECT_CONFIG",
            suggested_targets=[".casebuilder.yml", "baseline_distiller"],
            summary=f"InnerLoop I 在多个模块中反复补查相同文件: {hs_desc}，建议纳入 Phase 0 全局基座或静态切片。",
            samples=[],
        )

    rej_rate = float(telemetry.get("critic_rejection_rate") or 0.0)
    if telemetry.get("total_assets", 0) >= 3 and rej_rate > 0.30:
        _add(
            cluster_id="INV06_HIGH_CRITIC_REJECTION",
            probe_id="INV-06",
            severity="MEDIUM",
            affected=int(telemetry.get("critic_failed_count") or 1),
            recommended_layer="MANUAL",
            suggested_targets=["prompts", "orchestrator"],
            summary=f"产后资产 Critic 失败率偏高 ({rej_rate:.0%})，建议人工核查高频驳回原因并优化切片上下文。",
            samples=[],
        )

    clusters.sort(key=lambda c: (-c.impact_score, _SEVERITY_ORDER.get(c.severity, 9), c.cluster_id))
    return clusters


def compare_audit_reports(
    baseline: AuditReport,
    current: AuditReport,
    max_call_tree_nodes: int = 60,
    max_prompt_slice_chars: int = 36000,
    min_controller_survival: float = 0.90,
    max_metrics: Optional[Dict[str, int]] = None,
) -> AuditDiffReport:
    """对比基线与当前体检报告，用于 CI 回归门禁与 Phase C 门禁 3（零退化校验）"""
    b = baseline.metrics
    c = current.metrics

    regressions: List[MetricRegression] = []
    improvements: List[str] = []
    metric_deltas: Dict[str, Any] = {}

    # 1. 越高越好的核心召回指标（绝不允许退化）
    higher_better = [
        ("total_fields", "前端结构化字段总数"),
        ("matched_be_entries", "命中后端路由入口数"),
        ("matched_unique_routes", "命中去重后端路由数"),
        ("entries_with_tables", "成功抽表入口数"),
        ("total_unique_tables", "抽取去重数据表总数"),
        ("unique_dict_codes", "提取去重字典编码数"),
    ]
    for field_name, label in higher_better:
        bv = getattr(b, field_name)
        cv = getattr(c, field_name)
        delta = cv - bv
        metric_deltas[field_name] = {"before": bv, "after": cv, "delta": delta}
        if cv < bv:
            regressions.append(MetricRegression(
                metric=field_name,
                before=bv,
                after=cv,
                reason=f"{label}退化: {bv} -> {cv} ({delta})",
            ))
        elif cv > bv:
            improvements.append(f"{label}提升: {bv} -> {cv} (+{delta})")

    # 2. 预算与留存率硬红线
    metric_deltas["max_call_tree_nodes"] = {
        "before": b.max_call_tree_nodes, "after": c.max_call_tree_nodes,
        "delta": c.max_call_tree_nodes - b.max_call_tree_nodes,
    }
    if c.max_call_tree_nodes > max(b.max_call_tree_nodes, max_call_tree_nodes):
        regressions.append(MetricRegression(
            metric="max_call_tree_nodes",
            before=b.max_call_tree_nodes,
            after=c.max_call_tree_nodes,
            reason=f"最大调用树节点超限恶化: {b.max_call_tree_nodes} -> {c.max_call_tree_nodes}",
        ))
    elif c.max_call_tree_nodes < b.max_call_tree_nodes:
        improvements.append(f"最大调用树节点收敛: {b.max_call_tree_nodes} -> {c.max_call_tree_nodes}")

    metric_deltas["max_prompt_slice_chars"] = {
        "before": b.max_prompt_slice_chars, "after": c.max_prompt_slice_chars,
        "delta": c.max_prompt_slice_chars - b.max_prompt_slice_chars,
    }
    if c.max_prompt_slice_chars > max(b.max_prompt_slice_chars, max_prompt_slice_chars):
        regressions.append(MetricRegression(
            metric="max_prompt_slice_chars",
            before=b.max_prompt_slice_chars,
            after=c.max_prompt_slice_chars,
            reason=f"最大 Prompt 切片字符超限恶化: {b.max_prompt_slice_chars} -> {c.max_prompt_slice_chars}",
        ))

    metric_deltas["controller_survival_rate"] = {
        "before": b.controller_survival_rate, "after": c.controller_survival_rate,
        "delta": round(c.controller_survival_rate - b.controller_survival_rate, 4),
    }
    if c.controller_survival_rate < min(b.controller_survival_rate, min_controller_survival):
        regressions.append(MetricRegression(
            metric="controller_survival_rate",
            before=b.controller_survival_rate,
            after=c.controller_survival_rate,
            reason=f"核心 Controller/Service 留存率下降: {b.controller_survival_rate:.0%} -> {c.controller_survival_rate:.0%}",
        ))

    # 3. 关键高危异常不允许新增
    for code in ("ANOMALY_ZERO_API", "ANOMALY_PARTIAL_API_LOSS", "ANOMALY_ZERO_UI_RULES", "ANOMALY_SHELL_COMPONENT"):
        bv = b.anomaly_counts.get(code, 0)
        cv = c.anomaly_counts.get(code, 0)
        if cv > bv:
            regressions.append(MetricRegression(
                metric=f"anomaly:{code}",
                before=bv,
                after=cv,
                reason=f"高危异常 `{code}` 增加: {bv} -> {cv}",
            ))
        elif cv < bv:
            improvements.append(f"高危异常 `{code}` 减少: {bv} -> {cv}")

    # 3.5 反误报精确率上限护栏 (Precision Guard：防止过于宽泛的正则通过过提取刷高分)
    if max_metrics:
        for mkey, upper_bound in max_metrics.items():
            if upper_bound is None or not hasattr(c, mkey):
                continue
            cv = getattr(c, mkey)
            if isinstance(cv, (int, float)) and cv > int(upper_bound):
                regressions.append(MetricRegression(
                    metric=f"max:{mkey}",
                    before=int(upper_bound),
                    after=cv,
                    reason=f"{mkey} 疑似过提取/误报膨胀: {cv} > 上限 {int(upper_bound)}",
                ))

    # 4. 集群对比
    b_clusters = {cl.cluster_id: cl.affected_entries for cl in baseline.clusters}
    c_clusters = {cl.cluster_id: cl.affected_entries for cl in current.clusters}
    cluster_deltas: Dict[str, Dict[str, int]] = {}
    for cid in sorted(set(b_clusters) | set(c_clusters)):
        bv = b_clusters.get(cid, 0)
        cv = c_clusters.get(cid, 0)
        if bv != cv:
            cluster_deltas[cid] = {"before": bv, "after": cv, "delta": cv - bv}

    passed = len(regressions) == 0
    if passed:
        summary = f"PASS: 无指标退化，共 {len(improvements)} 项正向改善。"
    else:
        summary = f"FAIL: 检测到 {len(regressions)} 项指标退化 (" + "; ".join(r.reason for r in regressions[:3]) + ")"

    return AuditDiffReport(
        passed=passed,
        regressions=regressions,
        improvements=improvements,
        metric_deltas=metric_deltas,
        cluster_deltas=cluster_deltas,
        summary=summary,
    )
