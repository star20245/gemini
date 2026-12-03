import collections
from typing import Any, Dict, List, Optional

from .models import AuditDiffReport, AuditMetrics, AuditReport, MetricRegression, RootCauseCluster, SampleEvidence

_WEIGHT = {"HIGH": 3, "MEDIUM": 2, "LOW": 1}
_ORDER = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}


def _norm_prefix(path: str) -> str:
    segs = [s for s in (path or "").strip().split("/") if s]
    if not segs:
        return "/"
    return "{param}/*" if segs[0] == "{param}" else (f"/{segs[0]}/{segs[1]}/*" if len(segs) >= 2 else f"/{segs[0]}/*")


def build_clusters(
    metrics: AuditMetrics, entry_records: List[Dict[str, Any]], xml_stats: Optional[Dict[str, Any]] = None, telemetry: Optional[Dict[str, Any]] = None,
) -> List[RootCauseCluster]:
    clusters: List[RootCauseCluster] = []
    xml_stats, telemetry = xml_stats or {"xml_count": 0, "vendor_suffixes": []}, telemetry or {}

    def _add(cid: str, pid: str, sev: str, aff: int, layer: str, tgts: List[str], summary: str, samples: List[SampleEvidence]):
        clusters.append(RootCauseCluster(
            cluster_id=cid, probe_id=pid, severity=sev, impact_score=max(1, aff) * _WEIGHT.get(sev, 1),
            affected_entries=aff, recommended_layer=layer, suggested_targets=tgts, summary=summary, samples=samples[:3],
        ))

    stale_index = metrics.backend_controller_files >= 5 and metrics.registered_routes <= 2
    if stale_index:
        _add("INV02_STALE_OR_MISSING_INDEX", "INV-02", "HIGH", max(1, metrics.total_entries), "INDEX_REFRESH", ["codegraph init"],
             f"后端存在 {metrics.backend_controller_files} 个 Controller，但仅索引 {metrics.registered_routes} 条路由。", [])
    if metrics.total_entries == 0 and metrics.registered_routes >= 3:
        _add("INV00_ZERO_CLIENT_ENTRIES", "INV-00", "HIGH", max(1, metrics.registered_routes), "ENGINE_HEAL", ["analyzer", "client_adapter"],
             f"后端已索引 {metrics.registered_routes} 条路由，但前端扫描入口数为 0。", [])

    param_samples, param_entries = [], set()
    pfx_groups, pfx_entries = collections.defaultdict(list), collections.defaultdict(set)
    for rec in entry_records:
        for um in rec.get("unmatched_calls", []):
            ev = SampleEvidence(entry_title=rec["entry_title"], route_path=rec["route_path"], component_path=rec["component_path"], detail=f"未命中调用: {um.get('method', 'GET')} {um.get('path', '')}")
            np = _norm_prefix(um.get("path", ""))
            if np == "{param}/*":
                param_entries.add(rec["component_path"])
                if len(param_samples) < 3:
                    param_samples.append(ev)
            else:
                pfx_entries[np].add(rec["component_path"])
                if len(pfx_groups[np]) < 3:
                    pfx_groups[np].append(ev)

    param_ratio = (metrics.param_prefix_unmatched_calls / metrics.unmatched_calls_total) if metrics.unmatched_calls_total > 0 else 0.0
    if metrics.param_prefix_unmatched_calls >= 2 or (metrics.unmatched_calls_total >= 5 and param_ratio > 0.10):
        _add("INV01_PARAM_PREFIX_URL", "INV-01", "HIGH", len(param_entries) or metrics.param_prefix_unmatched_calls, "ENGINE_HEAL", ["vue_adapter", "path_normalizer"],
             f"检测到 {metrics.param_prefix_unmatched_calls} 次未匹配接口以 `{{param}}` 开头。", param_samples)

    if not stale_index and metrics.registered_routes >= 5:
        ewc = sum(1 for r in entry_records if r.get("calls_count", 0) > 0 and not r.get("all_calls_ignored")) if entry_records else max(0, metrics.total_entries - metrics.zero_call_entries)
        if ewc >= 3 and (metrics.matched_be_entries / ewc) < 0.50:
            tops = sorted(pfx_entries.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:3]
            _add("INV01_LOW_ROUTE_MATCH_RATE", "INV-01", "HIGH", max(1, ewc - metrics.matched_be_entries), "DIALECT_CONFIG", [".casebuilder.yml", "path_normalizer"],
                 f"全仓路由匹配率偏低 ({metrics.matched_be_entries}/{ewc})，高频未命中前缀: {', '.join(f'`{p}` ({len(s)}页)' for p, s in tops) or '无'}。",
                 [ev for p, _ in tops for ev in pfx_groups[p][:1]])

    if metrics.matched_be_entries >= 1:
        trate = metrics.entries_with_tables / metrics.matched_be_entries
        if (metrics.matched_be_entries >= 3 and trate < 0.30) or (metrics.entries_with_tables == 0 and xml_stats.get("xml_count", 0) > 0):
            samps = [SampleEvidence(entry_title=r["entry_title"], route_path=r["route_path"], component_path=r["component_path"], detail=f"命中 {r['matched_routes_count']} 条路由但抽取 0 张表", related_files=r.get("controller_files", [])[:2]) for r in entry_records if r.get("matched_routes_count", 0) > 0 and r.get("tables_count", 0) == 0]
            _add("INV03_ZERO_TABLE_CONVERSION", "INV-03", "HIGH", metrics.matched_be_entries - metrics.entries_with_tables, "ENGINE_HEAL", ["graph_slicer", ".casebuilder.yml"],
                 f"后端抽表转化率过低 ({metrics.entries_with_tables}/{metrics.matched_be_entries})，XML 候选 {xml_stats.get('xml_count', 0)} 份。", samps)

    if metrics.max_call_tree_nodes > 60 or metrics.max_prompt_slice_chars > 36000:
        hs = [SampleEvidence(entry_title=r["entry_title"], route_path=r["route_path"], component_path=r["component_path"], detail=f"最大调用树 {r['max_tree_nodes']} 节点，切片 {r['prompt_slice_chars']} 字符")
              for r in sorted(entry_records, key=lambda x: (-x.get("prompt_slice_chars", 0), -x.get("max_tree_nodes", 0))) if r.get("max_tree_nodes", 0) > 60 or r.get("prompt_slice_chars", 0) > 36000]
        _add("INV04_FANOUT_OR_BUDGET_OVERFLOW", "INV-04", "MEDIUM", len(hs) or 1, "ENGINE_HEAL", ["graph_slicer", "orchestrator"],
             f"后端切片超过预算警戒线：最大调用树 {metrics.max_call_tree_nodes} 节点，最大切片 {metrics.max_prompt_slice_chars} 字符。", hs)

    if metrics.controller_survival_rate < 0.90:
        st = [SampleEvidence(entry_title=r["entry_title"], route_path=r["route_path"], component_path=r["component_path"], detail=f"核心代码被裁剪 ({r['prompt_slice_chars']} 字符)") for r in entry_records if r.get("has_core_be") and not r.get("core_be_survived")]
        _add("INV04_CONTROLLER_STARVATION", "INV-04", "HIGH", len(st) or 1, "MANUAL", ["orchestrator"],
             f"核心 Controller/Service 留存率仅 {metrics.controller_survival_rate:.0%}。", st)

    for code, (dsev, layer, tgts) in {
        "ANOMALY_ZERO_API": ("HIGH", "ENGINE_HEAL", ["vue_adapter"]),
        "ANOMALY_PARTIAL_API_LOSS": ("HIGH", "ENGINE_HEAL", ["vue_adapter", "js_ast"]),
        "ANOMALY_SHELL_COMPONENT": ("HIGH", "DIALECT_CONFIG", [".casebuilder.yml", "vue_adapter"]),
        "ANOMALY_ORPHAN_BACKEND": ("MEDIUM", "DIALECT_CONFIG", [".casebuilder.yml", "path_normalizer"]),
    }.items():
        cnt = metrics.anomaly_counts.get(code, 0)
        if cnt <= 0 or (code == "ANOMALY_ORPHAN_BACKEND" and stale_index):
            continue
        sev = dsev if cnt >= 2 else ("MEDIUM" if dsev == "HIGH" else "LOW")
        samps = [SampleEvidence(entry_title=r["entry_title"], route_path=r["route_path"], component_path=r["component_path"], detail=r["anomaly_messages"].get(code, code)) for r in entry_records if code in r.get("anomaly_codes", ())]
        _add(f"INV05_{code}", "INV-05", sev, cnt, layer, tgts, f"全仓共 {cnt} 个入口触发 `{code}` 异常信号。", samps)

    if hot := (telemetry.get("hotspots") or []):
        hot_desc = ", ".join(f"`{h['file']}` ({h['queried_entries']}页)" for h in hot[:3])
        _add("INV06_TELEMETRY_HOTSPOT_FILES", "INV-06", "MEDIUM", hot[0]["queried_entries"], "DIALECT_CONFIG", [".casebuilder.yml", "baseline_distiller"],
             f"运行期重复补查热点: {hot_desc}。", [])
    rej_rate = float(telemetry.get("critic_rejection_rate") or 0.0)
    if telemetry.get("critic_evaluated_count", telemetry.get("total_assets", 0)) >= 3 and rej_rate > 0.30:
        _add("INV06_HIGH_CRITIC_REJECTION", "INV-06", "MEDIUM", int(telemetry.get("critic_failed_count") or 1), "MANUAL", ["prompts", "orchestrator"],
             f"产后资产 Critic 失败率偏高 ({rej_rate:.0%})。", [])

    clusters.sort(key=lambda c: (-c.impact_score, _ORDER.get(c.severity, 9), c.cluster_id))
    return clusters


def compare_audit_reports(
    baseline: AuditReport, current: AuditReport, max_call_tree_nodes: int = 60, max_prompt_slice_chars: int = 36000,
    min_controller_survival: float = 0.90, max_metrics: Optional[Dict[str, int]] = None,
) -> AuditDiffReport:
    b, c = baseline.metrics, current.metrics
    regressions, improvements, deltas = [], [], {}
    for fname, lbl in [("matched_be_entries", "命中后端路由入口数"), ("matched_unique_routes", "命中去重后端路由数"), ("entries_with_tables", "成功抽表入口数"), ("total_unique_tables", "抽取去重数据表总数"), ("unique_dict_codes", "提取去重字典编码数")]:
        bv, cv = getattr(b, fname), getattr(c, fname)
        deltas[fname] = {"before": bv, "after": cv, "delta": cv - bv}
        if cv < bv:
            regressions.append(MetricRegression(metric=fname, before=bv, after=cv, reason=f"{lbl}退化: {bv} -> {cv} ({cv - bv})"))
        elif cv > bv:
            improvements.append(f"{lbl}提升: {bv} -> {cv} (+{cv - bv})")

    deltas["max_call_tree_nodes"] = {"before": b.max_call_tree_nodes, "after": c.max_call_tree_nodes, "delta": c.max_call_tree_nodes - b.max_call_tree_nodes}
    if c.max_call_tree_nodes > max(b.max_call_tree_nodes, max_call_tree_nodes):
        regressions.append(MetricRegression(metric="max_call_tree_nodes", before=b.max_call_tree_nodes, after=c.max_call_tree_nodes, reason=f"最大调用树节点超限: {b.max_call_tree_nodes} -> {c.max_call_tree_nodes}"))
    elif c.max_call_tree_nodes < b.max_call_tree_nodes:
        improvements.append(f"最大调用树节点收敛: {b.max_call_tree_nodes} -> {c.max_call_tree_nodes}")

    deltas["max_prompt_slice_chars"] = {"before": b.max_prompt_slice_chars, "after": c.max_prompt_slice_chars, "delta": c.max_prompt_slice_chars - b.max_prompt_slice_chars}
    if c.max_prompt_slice_chars > max(b.max_prompt_slice_chars, max_prompt_slice_chars):
        regressions.append(MetricRegression(metric="max_prompt_slice_chars", before=b.max_prompt_slice_chars, after=c.max_prompt_slice_chars, reason=f"最大 Prompt 切片超限: {b.max_prompt_slice_chars} -> {c.max_prompt_slice_chars}"))

    deltas["controller_survival_rate"] = {"before": b.controller_survival_rate, "after": c.controller_survival_rate, "delta": round(c.controller_survival_rate - b.controller_survival_rate, 4)}
    if c.controller_survival_rate < min(b.controller_survival_rate, min_controller_survival):
        regressions.append(MetricRegression(metric="controller_survival_rate", before=b.controller_survival_rate, after=c.controller_survival_rate, reason=f"核心代码留存率下降: {b.controller_survival_rate:.0%} -> {c.controller_survival_rate:.0%}"))

    for code in ("ANOMALY_ZERO_API", "ANOMALY_PARTIAL_API_LOSS", "ANOMALY_SHELL_COMPONENT"):
        bv, cv = b.anomaly_counts.get(code, 0), c.anomaly_counts.get(code, 0)
        if cv > bv:
            regressions.append(MetricRegression(metric=f"anomaly:{code}", before=bv, after=cv, reason=f"高危异常 `{code}` 增加: {bv} -> {cv}"))
        elif cv < bv:
            improvements.append(f"高危异常 `{code}` 减少: {bv} -> {cv}")

    for mk, ub in (max_metrics or {}).items():
        if ub is not None and hasattr(c, mk) and isinstance(cv := getattr(c, mk), (int, float)) and cv > int(ub):
            regressions.append(MetricRegression(metric=f"max:{mk}", before=int(ub), after=cv, reason=f"{mk} 过提取膨胀: {cv} > {int(ub)}"))

    bc, cc = {cl.cluster_id: cl.affected_entries for cl in baseline.clusters}, {cl.cluster_id: cl.affected_entries for cl in current.clusters}
    cdeltas = {cid: {"before": bc.get(cid, 0), "after": cc.get(cid, 0), "delta": cc.get(cid, 0) - bc.get(cid, 0)} for cid in sorted(set(bc) | set(cc)) if bc.get(cid, 0) != cc.get(cid, 0)}
    passed = len(regressions) == 0
    summary = f"PASS: 无指标退化，共 {len(improvements)} 项正向改善。" if passed else f"FAIL: 检测到 {len(regressions)} 项指标退化 ({'; '.join(r.reason for r in regressions[:3])})"
    return AuditDiffReport(passed=passed, regressions=regressions, improvements=improvements, metric_deltas=deltas, cluster_deltas=cdeltas, summary=summary)
