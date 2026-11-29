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
            "ANOMALY_ZERO_API | ANOMALY_ZERO_UI_RULES | ANOMALY_PARTIAL_DICT_LOSS | "
            "ANOMALY_PARTIAL_RULE_LOSS | ANOMALY_ORPHAN_BACKEND | ANOMALY_TRUNCATED_SLICE"
        )
    )
    severity: str = Field(default="MEDIUM", description="HIGH | MEDIUM | LOW")
    message: str = Field(description="具体异常描述")
    target_file: str = Field(default="", description="触发异常的源码文件路径")
    repair_target: str = Field(default="", description="Inner Loop II 建议修复的模块 (vue_adapter | path_normalizer | graph_slicer)")


class AnomalyDetector:
    """
    确定性覆盖度与静默失效探测器
    用于在进入大模型之前捕捉静态适配器漏抓（全零与局部守恒丢失）、截断与孤立路由信号
    """

    @staticmethod
    def _extract_required_field_key(clean_src: str, start_idx: int, end_idx: int) -> str:
        """定位 required: true 所属的最近对象字面量，提取 prop 或 rules 键名用于去重。"""
        limit = 600
        # 向左找最近的未闭合 '{'
        obj_start = -1
        depth = 0
        for i in range(start_idx - 1, max(-1, start_idx - limit), -1):
            ch = clean_src[i]
            if ch == "}":
                depth += 1
            elif ch == "{":
                if depth == 0:
                    obj_start = i
                    break
                depth -= 1

        # 向右找对应的闭合 '}'
        obj_end = -1
        depth = 0
        for i in range(end_idx, min(len(clean_src), end_idx + limit)):
            ch = clean_src[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                if depth == 0:
                    obj_end = i
                    break
                depth -= 1

        if obj_start == -1 or obj_end == -1:
            return ""

        obj_text = clean_src[obj_start:obj_end + 1]
        pm = re.search(r'\bprop\s*:\s*[\'"`]([^\'"`]+)[\'"`]', obj_text)
        if pm:
            return pm.group(1).strip().lower()

        # ElementUI / Vue rules: { fieldKey: [{ required: true, ... }] } 或 fieldKey: { required: true }
        ignored_keys = {"rules", "rule", "default", "props", "validator"}
        prefix_obj = clean_src[max(0, obj_start - 60):obj_start]
        km = re.search(r'(?:[\'"`]([^\'"`]+)[\'"`]|([A-Za-z_$][\w$]*))\s*:\s*$', prefix_obj)
        if km:
            key = (km.group(1) or km.group(2) or "").strip().lower()
            if key and key not in ignored_keys:
                return key

        # 向左越过同级校验对象找外层 '[' 前的字段键名
        b_depth = 0
        c_depth = 0
        arr_start = -1
        for i in range(obj_start - 1, max(-1, obj_start - 400), -1):
            ch = clean_src[i]
            if ch == "}":
                c_depth += 1
            elif ch == "{":
                if c_depth == 0:
                    # 退出了数组作用域
                    break
                c_depth -= 1
            elif ch == "]":
                b_depth += 1
            elif ch == "[":
                if b_depth == 0 and c_depth == 0:
                    arr_start = i
                    break
                if b_depth > 0:
                    b_depth -= 1
        if arr_start != -1:
            prefix_arr = clean_src[max(0, arr_start - 60):arr_start]
            am = re.search(r'(?:[\'"`]([^\'"`]+)[\'"`]|([A-Za-z_$][\w$]*))\s*:\s*$', prefix_arr)
            if am:
                key = (am.group(1) or am.group(2) or "").strip().lower()
                if key and key not in ignored_keys:
                    return key
        return ""

    @staticmethod
    def _strip_comments(src: str) -> str:
        no_block = re.sub(r"/\*[\s\S]*?\*/", "", src)
        return re.sub(r"(?<!:)//[^\n]*", "", no_block)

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
        extra_cfg_files = ["custom.js", "custom.ts", "config.js", "rules.js"]
        for fn in (getattr(ui_d, "field_config_files", None) or []):
            if fn and fn not in extra_cfg_files:
                extra_cfg_files.append(fn)

        comp_dir = os.path.dirname(comp_full)
        combined_ui_src = comp_src
        for extra in extra_cfg_files:
            ep = os.path.join(comp_dir, extra)
            if os.path.isfile(ep):
                try:
                    with open(ep, "r", encoding="utf-8", errors="ignore") as ef:
                        combined_ui_src += "\n" + ef.read()
                except Exception:
                    pass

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

        # 2. ANOMALY_ZERO_UI_RULES: 源码中有校验/权限关键字但 UI 规则为空
        has_rule_hint = bool(re.search(r'\brequired\s*[:=]|\bvalidate\s*:|\brules\s*:|v-permission\s*=|\$confirm\s*\(', combined_ui_src))
        zero_ui_rules = has_rule_hint and not ui_rules.validation_rules and not ui_rules.state_controls
        if zero_ui_rules:
            signals.append(AnomalySignal(
                code="ANOMALY_ZERO_UI_RULES",
                severity="HIGH",
                message=f"组件 {entry.component_path} (或同目录配置文件) 包含校验/权限关键字，但未提取到任何 UI 规则。",
                target_file=entry.component_path,
                repair_target="vue_adapter"
            ))

        # 2.1 ANOMALY_PARTIAL_DICT_LOSS: 源码守恒对账 — 原文声明的字典码集合与结构化提取结果存在差集
        clean_ui_src = AnomalyDetector._strip_comments(combined_ui_src)
        dict_keys = ["dicCode", "dictCode", "dictType"]
        for dk in (getattr(ui_d, "dict_code_arg_keys", None) or []):
            if dk and re.match(r'^[A-Za-z_$][\w$]*$', dk.strip()) and dk.strip() not in dict_keys:
                dict_keys.append(dk.strip())
        dk_alt = "|".join(re.escape(k) for k in dict_keys)
        raw_dict_codes = {
            m.group(1).strip()
            for m in re.finditer(rf'\b(?:{dk_alt})\s*:\s*[\'"`]([A-Za-z0-9_$.:-]{{2,}})[\'"`]', clean_ui_src)
        }
        if raw_dict_codes:
            extracted_dict_upper = {f.dict_code.strip().upper() for f in ui_rules.fields if f.dict_code}
            extracted_dict_upper.update(
                c.strip().upper() for c in (getattr(ui_rules, "referenced_dict_codes", None) or []) if c and c.strip()
            )
            missed_dicts = sorted(c for c in raw_dict_codes if c.upper() not in extracted_dict_upper)
            if missed_dicts:
                signals.append(AnomalySignal(
                    code="ANOMALY_PARTIAL_DICT_LOSS",
                    severity="MEDIUM",
                    message=(
                        f"源码守恒对账发现字典编码局部漏抓：源码中声明了 {len(raw_dict_codes)} 个字典码，"
                        f"但结构化提取丢失了 {', '.join(missed_dicts)}。"
                    ),
                    target_file=entry.component_path,
                    repair_target="vue_adapter"
                ))

        # 2.2 ANOMALY_PARTIAL_RULE_LOSS: 源码守恒对账 — 按去重必填字段口径对比，避免新增/编辑重复声明同一 prop 误报
        if not zero_ui_rules:
            req_matches = list(re.finditer(r'\brequired\s*:\s*true\b', clean_ui_src))
            unique_req_props = set()
            unkeyed_req = 0
            for rm in req_matches:
                field_key = AnomalyDetector._extract_required_field_key(clean_ui_src, rm.start(), rm.end())
                if field_key:
                    unique_req_props.add(field_key)
                else:
                    unkeyed_req += 1
            expected_req_cnt = len(unique_req_props) + unkeyed_req
            extracted_req_cnt = max(
                len({(f.prop or f.label).strip().lower() for f in ui_rules.fields if f.required}),
                sum(1 for r in ui_rules.validation_rules if "必填" in r)
            )
            if expected_req_cnt >= 2 and extracted_req_cnt < expected_req_cnt:
                signals.append(AnomalySignal(
                    code="ANOMALY_PARTIAL_RULE_LOSS",
                    severity="MEDIUM",
                    message=(
                        f"源码守恒对账发现必填校验局部漏抓：源码检测到 {expected_req_cnt} 处去重必填字段，"
                        f"但结构化提取仅捕获 {extracted_req_cnt} 处。"
                    ),
                    target_file=entry.component_path,
                    repair_target="vue_adapter"
                ))

        # 3. ANOMALY_ORPHAN_BACKEND: 有调用且全部未命中本地路由，但后端明显有对应前缀的 Route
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
