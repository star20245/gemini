import os
import re
from typing import List, Dict, Any, Optional
from pydantic import BaseModel, Field

from ..client.base import ClientEntry, UIRules, NetworkCall
from ..graph.graph_slicer import BackendSlice


class AnomalySignal(BaseModel):
    """异常与盲区探测信号"""
    code: str = Field(
        description=(
            "ANOMALY_ZERO_API | ANOMALY_PARTIAL_API_LOSS | ANOMALY_SHELL_COMPONENT | "
            "ANOMALY_ORPHAN_BACKEND | ANOMALY_TRUNCATED_SLICE"
        )
    )
    severity: str = Field(default="MEDIUM", description="HIGH | MEDIUM | LOW")
    message: str = Field(description="具体异常描述")
    target_file: str = Field(default="", description="触发异常的源码文件路径")
    repair_target: str = Field(default="", description="Inner Loop II 建议修复的模块 (vue_adapter | path_normalizer | graph_slicer)")


class AnomalyDetector:
    """
    确定性覆盖度与静默失效探测器
    用于在进入大模型之前捕捉静态适配器漏抓（接口/薄壳）、截断与孤立路由信号
    """

    @staticmethod
    def inspect(
        client_root: str,
        entry: ClientEntry,
        ui_rules: UIRules,
        network_calls: List[NetworkCall],
        backend_slices: List[BackendSlice],
        registered_routes: List[Dict[str, Any]],
        dialect_profile: Any = None,
        unresolved_api_imports: Optional[Dict[str, List[str]]] = None,
    ) -> List[AnomalySignal]:
        signals: List[AnomalySignal] = []
        comp_full = os.path.join(client_root, entry.component_path)
        if not os.path.isfile(comp_full):
            return signals

        try:
            with open(comp_full, "r", encoding="utf-8", errors="ignore") as f:
                comp_src = f.read()
        except Exception:
            comp_src = ""

        ui_d = getattr(dialect_profile, "ui_extraction", None) if dialect_profile else None

        # 1. ANOMALY_ZERO_API: 脚本中明显有 API / 请求特征但提取出 0 条
        has_api_hint = bool(re.search(r'@/api/|request\s*\(|axios\b|fetch\s*\(|store\.dispatch\s*\(|\$http\.', comp_src))
        if has_api_hint and len(network_calls) == 0:
            signals.append(AnomalySignal(
                code="ANOMALY_ZERO_API",
                severity="HIGH",
                message=f"组件 {entry.component_path} 包含网络请求或 store.dispatch 特征，但 extract_network_calls 提取结果为 0。",
                target_file=entry.component_path,
                repair_target="vue_adapter"
            ))

        # 1.2 ANOMALY_PARTIAL_API_LOSS: 业务 API 文件中已显式导入的函数未被静态解析出 HTTP URL
        if unresolved_api_imports:
            summary_parts = [
                f"{af}({', '.join(fns[:4])}{'...' if len(fns) > 4 else ''})"
                for af, fns in unresolved_api_imports.items() if fns
            ]
            if summary_parts:
                first_api = next((af for af, fns in unresolved_api_imports.items() if fns), entry.component_path)
                signals.append(AnomalySignal(
                    code="ANOMALY_PARTIAL_API_LOSS",
                    severity="HIGH",
                    message=f"源码守恒对账发现业务 API 封装漏提取：{'；'.join(summary_parts[:3])}（已显式导入但未解析出 HTTP 路径）",
                    target_file=first_api,
                    repair_target="vue_adapter",
                ))

        # 1.5 ANOMALY_SHELL_COMPONENT: 入口为低代码/动态薄壳 (<component is=...>、<x-page> 或方言自定义壳标签) 且未能穿透聚合出真实子组件
        shell_tags = ["x-page"]
        for st in (getattr(ui_d, "shell_component_tags", None) or []):
            if st and re.match(r'^[A-Za-z][A-Za-z0-9_-]*$', st.strip()) and st.strip() not in shell_tags:
                shell_tags.append(st.strip())
        shell_tag_re = "|".join(f"<{re.escape(t)}\\b" for t in shell_tags)
        is_dynamic_shell = bool(re.search(rf'<component\b[^>]*\b:?is\s*=|{shell_tag_re}', comp_src, re.IGNORECASE))
        has_minimal_script = (
            len(comp_src) < 1800
            and (
                bool(re.search(r'methods\s*:\s*\{\s*\}', comp_src))
                or not bool(re.search(r'\b(?:methods|computed|watch|setup)\s*[:(]', comp_src))
                or bool(re.search(r'<script\s+setup\b', comp_src)) and len(comp_src) < 600
            )
        )
        if is_dynamic_shell and has_minimal_script and not ui_rules.aggregated_components:
            signals.append(AnomalySignal(
                code="ANOMALY_SHELL_COMPONENT",
                severity="HIGH",
                message=f"组件 {entry.component_path} 为动态/低代码薄壳组件，但静态适配器未能穿透定位到真实业务子组件。",
                target_file=entry.component_path,
                repair_target="vue_adapter"
            ))

        # 2. ANOMALY_ORPHAN_BACKEND: 有调用且全部未命中本地路由，但后端明显有对应前缀的 Route
        routing_d = getattr(dialect_profile, "routing", None) if dialect_profile else None
        ignored_prefixes = [
            "/" + p.strip().strip("/").lower()
            for p in (getattr(routing_d, "ignore_unmatched_prefixes", None) or [])
            if p and p.strip()
        ]
        if network_calls and backend_slices and all(not s.matched for s in backend_slices):
            route_prefixes = set()
            for r in registered_routes:
                segs = [seg for seg in r.get("path", "").strip("/").lower().split("/") if seg]
                if segs:
                    route_prefixes.add(segs[0])
                    if len(segs) >= 2:
                        route_prefixes.add(f"{segs[0]}/{segs[1]}")

            for c in network_calls:
                c_norm = "/" + (c.path or "").strip().lstrip("/").lower()
                if any(c_norm == ip or c_norm.startswith(ip + "/") for ip in ignored_prefixes):
                    continue
                c_segs = [seg for seg in c.path.strip("/").lower().split("/") if seg]
                if len(c_segs) >= 2 and f"{c_segs[0]}/{c_segs[1]}" in route_prefixes:
                    signals.append(AnomalySignal(
                        code="ANOMALY_ORPHAN_BACKEND",
                        severity="MEDIUM",
                        message=f"前端接口 {c.method} {c.path} 未命中本地切片，但后端图谱中存在同前缀 '{c_segs[0]}/{c_segs[1]}' 路由。",
                        target_file=entry.component_path,
                        repair_target="path_normalizer"
                    ))
                    break

        # 4. ANOMALY_TRUNCATED_SLICE: 存在截断/省略标记，提示内循环按需补全
        if any("已截断" in s for s in ui_rules.raw_snippets) or any("已截断" in s.markdown_context or "已省略" in s.markdown_context for s in backend_slices):
            signals.append(AnomalySignal(
                code="ANOMALY_TRUNCATED_SLICE",
                severity="LOW",
                message="部分源码或 SQL 切片存在截断/省略标记，若关键逻辑缺失可通过工具按行补读。",
                target_file=entry.component_path,
                repair_target=""
            ))

        return signals
