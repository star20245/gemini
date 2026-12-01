import os
from typing import Dict, List, Optional
from ..model.entities import CRITIC_GATE_VERSION, FeatureAsset
from ..client.base import ProjectBaseline
from ..knowledge.base import DictCatalog


class MarkdownExporter:
    """Markdown 格式需求规格与测试资产导出器 (统一功能用例模板 + 技术附录)"""

    @staticmethod
    def _escape_cell(value: str) -> str:
        if not value:
            return ""
        return value.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").strip()

    @staticmethod
    def export_feature(
        asset: FeatureAsset,
        output_path: str,
        dict_catalog: Optional[DictCatalog] = None
    ):
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        content = MarkdownExporter.render_feature_markdown(asset, dict_catalog=dict_catalog)
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(content)

    @classmethod
    def render_feature_markdown(
        cls,
        asset: FeatureAsset,
        dict_catalog: Optional[DictCatalog] = None
    ) -> str:
        """按需求团队标准功能用例模板渲染 (支持场景一~四 + 顺排 1,2,3,4 + 技术附录)"""
        # 建立 字段中文名 -> dict_code 的映射，便于在统一用例模板中自动补齐来源标注与全局字典跳转链接
        label_to_dict_code: Dict[str, str] = {}
        for fd in asset.data_dictionary:
            if fd.dict_code and fd.label:
                label_to_dict_code[fd.label.strip().lower()] = fd.dict_code
        sec = (asset.section_no or "").strip() or "3.1"
        md: List[str] = []
        md.append(f"## {sec} {asset.feature_name}\n")
        if asset.summary:
            md.append(f"{asset.summary}\n")
        if asset.menu_breadcrumb:
            md.append(f"- **所属菜单层级**: `{asset.menu_breadcrumb}`")
        md.append(f"- **菜单路径**: `{asset.menu_path}`")
        meta = asset.agent_metadata or {}
        if meta.get("critic_passed") is None:
            md.append("- **审核状态**：历史资产尚无 Critic 判定，续跑时重新审核。")
        elif meta.get("critic_passed") is True and meta.get("critic_gate_version") != CRITIC_GATE_VERSION:
            md.append("- **审核状态**：旧版 PASS，续跑时按当前 Critic 门禁重新审核。")
        elif meta.get("grounding_score") is not None:
            status_txt = "通过" if meta.get("critic_passed") else "驳回"
            md.append(f"- **程序审核** {status_txt}（源码锚点命中率 `{meta.get('grounding_score')}`）")
        md.append("")

        for idx, uc in enumerate(asset.sub_use_cases, 1):
            md.append("---\n")
            md.append(f"### {sec}.{idx} {uc.use_case_name}\n")
            md.append("| 属性 | 内容 |")
            md.append("| :--- | :--- |")
            md.append(f"| **用例名称** | {cls._escape_cell(uc.use_case_name)} |")
            md.append(f"| **用例描述** | {cls._escape_cell(uc.description or '-')} |")
            md.append(f"| **参与者** | {cls._escape_cell(uc.actors or '-')} |")
            md.append(f"| **优先级** | {cls._escape_cell(uc.priority or '中')} |")
            md.append(f"| **前置条件** | {cls._escape_cell(uc.pre_condition or '-')} |")
            md.append(f"| **后置条件** | {cls._escape_cell(uc.post_condition or '-')} |\n")

            # 1 系统操作流程/审批流程
            md.append("**1 系统操作流程/审批流程**\n")
            if uc.need_flowchart and uc.flow_mermaid:
                flow_code = uc.flow_mermaid.strip()
                if not flow_code.startswith("```"):
                    md.append("```mermaid")
                    md.append(flow_code)
                    md.append("```\n")
                else:
                    md.append(flow_code + "\n")
            if uc.flow_steps:
                md.append("| 步骤 | 参与者 | 系统行为 | 业务规则 |")
                md.append("| :--- | :--- | :--- | :--- |")
                for st in uc.flow_steps:
                    md.append(
                        f"| {st.step_no} "
                        f"| {cls._escape_cell(st.actor)} "
                        f"| {cls._escape_cell(st.system_behavior)} "
                        f"| {cls._escape_cell(st.business_rule or '-')} |"
                    )
                md.append("")

            # 2 规则与约束 (按场景类型渲染，同时保留跨场景非空字段块与 LIST 字典注解避免静默丢失)
            md.append("**2 规则与约束**\n")
            scene = (uc.scene_type or "FORM").upper()

            def _append_dict_annotation(base_text: str, raw_code: str, field_label: str) -> str:
                txt = base_text or "-"
                dcode = (raw_code or label_to_dict_code.get((field_label or "").strip().lower(), "")).strip()
                if dcode and dict_catalog is not None:
                    annotation = dict_catalog.format_field_annotation(dcode)
                    if annotation and f"`{dcode}`" not in txt and "DATA_DICTIONARY.md" not in txt:
                        txt = f"{txt}；{annotation}" if txt != "-" else annotation
                return txt

            def _render_list_blocks():
                if uc.list_columns:
                    md.append("**列表字段说明**\n")
                    md.append("| 序号 | 字段值 | 显示规则 |")
                    md.append("| :--- | :--- | :--- |")
                    for i, col in enumerate(uc.list_columns, 1):
                        rule_txt = _append_dict_annotation(col.display_rule, getattr(col, "dict_code", ""), col.label)
                        md.append(f"| {i} | {cls._escape_cell(col.label)} | {cls._escape_cell(rule_txt)} |")
                    md.append("")
                if uc.filters:
                    md.append("**筛选条件**\n")
                    md.append("| 序号 | 字段值 | 控件类型 | 说明 |")
                    md.append("| :--- | :--- | :--- | :--- |")
                    for i, flt in enumerate(uc.filters, 1):
                        desc_txt = _append_dict_annotation(flt.description, getattr(flt, "dict_code", ""), flt.label)
                        md.append(
                            f"| {i} | {cls._escape_cell(flt.label)} "
                            f"| {cls._escape_cell(flt.widget_type or '-')} "
                            f"| {cls._escape_cell(desc_txt)} |"
                        )
                    md.append("")

            def _render_form_block():
                if uc.form_fields:
                    md.append("**表单字段说明**\n")
                    md.append("| 序号 | 字段值 | 控件类型 | 业务规则 |")
                    md.append("| :--- | :--- | :--- | :--- |")
                    for i, ff in enumerate(uc.form_fields, 1):
                        rule_text = _append_dict_annotation(ff.business_rule, ff.dict_code, ff.label)
                        md.append(
                            f"| {i} | {cls._escape_cell(ff.label)} "
                            f"| {cls._escape_cell(ff.widget_type or '-')} "
                            f"| {cls._escape_cell(rule_text)} |"
                        )
                    md.append("")

            def _render_custom_block():
                if uc.page_elements:
                    md.append("**页面元素说明**\n")
                    md.append("| 序号 | 元素 | 说明 |")
                    md.append("| :--- | :--- | :--- |")
                    for i, el in enumerate(uc.page_elements, 1):
                        md.append(f"| {i} | {cls._escape_cell(el.element)} | {cls._escape_cell(el.description or '-')} |")
                    md.append("")

            if scene == "LIST":
                _render_list_blocks()
                _render_form_block()
                _render_custom_block()
            elif scene == "CUSTOM_PAGE":
                _render_custom_block()
                _render_list_blocks()
                _render_form_block()
            elif scene == "FORM":
                _render_form_block()
                _render_list_blocks()
                _render_custom_block()
            else:
                _render_form_block()
                _render_list_blocks()
                _render_custom_block()

            if uc.buttons and scene != "BACKGROUND":
                md.append("**操作按钮：**\n")
                for btn in uc.buttons:
                    md.append(f"- **{btn.name}**：{btn.logic or '-'}")
                md.append("")

            if uc.case_business_rules:
                md.append(f"**业务规则**：{uc.case_business_rules}\n")

            # 3 功能及数据权限
            md.append("**3 功能及数据权限**\n")
            md.append(f"{uc.permissions or '无'}\n")

            # 4 非功能性需求
            md.append("**4 非功能性需求**\n")
            md.append(f"{uc.non_functional_reqs or '无'}\n")

        # 附录 A：接口契约与库表技术映射
        if asset.api_contracts or asset.table_schemas:
            md.append("---\n")
            md.append("## 附录 A：接口契约与库表技术映射\n")
            if asset.api_contracts:
                md.append("### A.1 后端接口契约\n")
                md.append("| 接口端点 | 用途说明 | 请求参数 | 响应结构 | 异常与事务 | 实证类型 |")
                md.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
                for api in asset.api_contracts:
                    md.append(
                        f"| `{cls._escape_cell(api.endpoint)}` "
                        f"| {cls._escape_cell(api.purpose or '-')} "
                        f"| {cls._escape_cell(api.request_params or '-')} "
                        f"| {cls._escape_cell(api.response_schema or '-')} "
                        f"| {cls._escape_cell(api.error_handling or '-')} "
                        f"| `{cls._escape_cell(api.grounding_type)}` |"
                    )
                md.append("")
            if asset.table_schemas:
                md.append("### A.2 后端库表与实体映射\n")
                md.append("| 数据表名 | 关联实体 | 主键 | 核心列 | 约束与审计 | 源码锚点 |")
                md.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
                for t in asset.table_schemas:
                    cols = ", ".join(t.key_columns[:12]) if t.key_columns else "-"
                    md.append(
                        f"| `{cls._escape_cell(t.table_name)}` "
                        f"| `{cls._escape_cell(t.entity_name or '-')}` "
                        f"| `{cls._escape_cell(t.primary_key or '-')}` "
                        f"| {cls._escape_cell(cols)} "
                        f"| {cls._escape_cell(t.constraints or '-')} "
                        f"| `{cls._escape_cell(t.source_anchor or '-')}` |"
                    )
                md.append("")

        # 附录 B：核心业务规则与测试用例
        if asset.business_rules or asset.test_cases:
            md.append("---\n")
            md.append("## 附录 B：业务规则来源与验收用例\n")
            if asset.business_rules:
                md.append("### B.1 核心业务规则溯源\n")
                md.append("| 规则编号 | 关联操作 | 规则分类 | 生效层级 | 规则描述 | 源码依据 |")
                md.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
                for i, rule in enumerate(asset.business_rules, 1):
                    rid = cls._escape_cell(rule.rule_id or f"BR_{i:03d}")
                    raction = cls._escape_cell(rule.related_action or "-")
                    rtype = cls._escape_cell(rule.rule_type)
                    tier = "前端校验" if rule.tier == "CLIENT_UI" else ("后端逻辑" if rule.tier == "BACKEND_SERVICE" else cls._escape_cell(rule.tier))
                    md.append(f"| **{rid}** | {raction} | `{rtype}` | {tier} | {cls._escape_cell(rule.description)} | `{cls._escape_cell(rule.code_anchor)}` |")
                md.append("")
            if asset.test_cases:
                md.append("### B.2 验收测试用例\n")
                for i, tc in enumerate(asset.test_cases, 1):
                    cid = tc.case_id or f"TC_{i:03d}"
                    badge = "🟢" if tc.type == "POSITIVE" else "🔴" if tc.type == "NEGATIVE" else "🟡" if tc.type == "BOUNDARY" else "🛡️"
                    md.append(f"#### {badge} [{cid}] {tc.title} (`{tc.type}`)\n")
                    if tc.related_rules:
                        md.append(f"- **关联规则**: {', '.join(f'`{r}`' for r in tc.related_rules)}")
                    md.append(f"- **前置条件**: {tc.pre_condition}")
                    md.append(f"- **操作步骤与输入**: {tc.input_and_steps}")
                    md.append(f"- **前端界面预期表现**: {tc.expected_ui}")
                    md.append(f"- **后端状态与数据预期**: {tc.expected_db}\n")

        # 附录 C：智能体实证与溯源报告
        if meta:
            md.append("---\n")
            md.append("## 附录 C：智能体实证与溯源报告\n")
            contract_cnt = sum(
                1 for r in asset.business_rules
                if "契约推演" in (r.code_anchor or "") or "契约推演" in (r.description or "")
            )
            md.append(f"- **规则来源统计** 共 `{len(asset.business_rules)}` 条，其中标注契约推演 `{contract_cnt}` 条")
            md.append(f"- **生成模式与轮次**: 模式 `{meta.get('mode', 'full')}` | 迭代轮次 `{meta.get('steps_taken', 1)}`")
            tool_calls = meta.get("tool_calls") or []
            md.append(f"- **运行期工具补查次数**: `{len(tool_calls)}` 次")
            for tc_str in tool_calls:
                md.append(f"  * `{tc_str}`")
            anomalies = meta.get("anomalies_detected") or []
            if anomalies:
                md.append("- **前置异常信号**:")
                for a in anomalies:
                    md.append(f"  * `[{a.get('code')}]` ({a.get('severity')}) {a.get('message')}")
            issues = meta.get("critic_issues") or []
            warnings = meta.get("critic_warnings") or []
            if issues:
                md.append("- **Critic 驳回遗留项**:")
                for iss in issues:
                    md.append(f"  * ❌ {iss}")
            if warnings:
                md.append("- **Critic 提示项**:")
                for w in warnings:
                    md.append(f"  * ⚠️ {w}")
            md.append("")

        return "\n".join(md)

    @classmethod
    def _collect_dict_references(cls, assets: List[FeatureAsset]) -> Dict[str, List[str]]:
        """跨全量 FeatureAsset 汇总每个 dict_code 的引用功能模块列表 (天然兼容 --resume)"""
        refs: Dict[str, List[str]] = {}
        canonical_map: Dict[str, str] = {}

        def _add(raw_code: str, feat_name: str):
            code = (raw_code or "").strip()
            if not code:
                return
            upper = code.upper()
            canon = canonical_map.setdefault(upper, code)
            bucket = refs.setdefault(canon, [])
            if feat_name and feat_name not in bucket:
                bucket.append(feat_name)

        for asset in assets:
            fname = asset.feature_name or asset.menu_path or "未命名功能"
            meta = asset.agent_metadata or {}
            for c in meta.get("referenced_dict_codes") or []:
                _add(str(c), fname)
            for fd in asset.data_dictionary:
                if fd.dict_code:
                    _add(fd.dict_code, fname)
            for uc in asset.sub_use_cases:
                for ff in uc.form_fields:
                    if ff.dict_code:
                        _add(ff.dict_code, fname)

        return refs

    @classmethod
    def export_data_dictionary(
        cls,
        assets: List[FeatureAsset],
        dict_catalog: Optional[DictCatalog],
        output_path: str
    ) -> bool:
        """生成全局数据字典全量附录 (DATA_DICTIONARY.md) 及未解析字典编码清单"""
        catalog = dict_catalog or DictCatalog()
        refs = cls._collect_dict_references(assets)
        if not refs and not catalog.dictionaries:
            return False

        resolved_codes: List[str] = []
        unresolved: Dict[str, List[str]] = {}

        seen_upper = set()
        for code, feat_list in refs.items():
            seen_upper.add(code.upper())
            defn = catalog.get(code)
            if defn and defn.items:
                resolved_codes.append(defn.dict_code)
            else:
                unresolved[code] = feat_list

        # 补充快照/仓库中存在但暂未被已扫描页面引用的字典
        for code, defn in catalog.dictionaries.items():
            if code.upper() not in seen_upper and defn.items:
                resolved_codes.append(defn.dict_code)

        catalog.unresolved_codes = dict(unresolved)

        md: List[str] = []
        md.append("# 全局数据字典附录 (Data Dictionary)\n")
        md.append(
            f"> 共检测到 **{len(refs)}** 个页面引用字典编码；已解析 **{len(resolved_codes)}** 个字典"
            f"，未解析（待补录） **{len(unresolved)}** 个。\n"
        )

        if resolved_codes:
            md.append("## 一、 已解析业务字典明细\n")
            for code in resolved_codes:
                defn = catalog.get(code)
                if not defn:
                    continue
                ref_pages = []
                for rc, flist in refs.items():
                    if rc.upper() == code.upper():
                        ref_pages = flist
                        break
                slug = DictCatalog.anchor_slug(defn.dict_code)
                title_suffix = f"（{defn.dict_name}）" if defn.dict_name else ""
                md.append(f"<a id=\"{slug}\"></a>")
                md.append(f"### `{defn.dict_code}`{title_suffix}\n")
                md.append(f"- **来源**: `{defn.source_tag()}` (`{defn.source}`)")
                md.append(f"- **条目数**: `{len(defn.items)}`")
                md.append(f"- **引用功能**: {', '.join(ref_pages) if ref_pages else '未在本次扫描入口中直接引用'}\n")
                md.append("| 存储值 | 业务展示名称 |")
                md.append("| :--- | :--- |")
                for it in defn.items:
                    md.append(f"| `{cls._escape_cell(it.value)}` | {cls._escape_cell(it.label)} |")
                md.append("")

        if unresolved:
            md.append("---\n")
            md.append("## 二、 未解析字典编码清单（待补录）\n")
            md.append("以下字典编码在前端/业务源码中被引用，但仓库静态扫描与外部快照中均未提供枚举明细；为避免大模型幻觉，单页文档已诚实留白，请通过 `--dict-file` 补充快照后重新构建：\n")
            md.append("| 字典编码 | 引用功能模块 | 状态 |")
            md.append("| :--- | :--- | :--- |")
            for code, flist in unresolved.items():
                md.append(f"| `{cls._escape_cell(code)}` | {cls._escape_cell('、'.join(flist))} | `待补录字典` |")
            md.append("")

        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as f:
            f.write("\n".join(md))
        return True

    @classmethod
    def export_global_baseline(
        cls,
        baseline: Optional[ProjectBaseline],
        dict_catalog: Optional[DictCatalog],
        output_path: str
    ) -> bool:
        """生成工程全局基座与通用规范文档 (GLOBAL_BASELINE.md)"""
        has_baseline = baseline is not None and not baseline.is_empty()
        runtime_configs = dict_catalog.runtime_configs if dict_catalog else []
        workflows = dict_catalog.workflows if dict_catalog else []
        if not has_baseline and not runtime_configs and not workflows:
            return False

        md: List[str] = []
        md.append("# 工程全局基座与通用规范 (Global Baseline)\n")
        if baseline and baseline.summary_for_prompt:
            md.append(f"> {baseline.summary_for_prompt.strip()}\n")

        if baseline and baseline.global_auth_and_guards:
            md.append("## 一、 全局鉴权与路由守卫\n")
            md.append("| 机制名称 | 作用范围 | 业务流转与阻断规则 | 源码依据 |")
            md.append("| :--- | :--- | :--- | :--- |")
            for g in baseline.global_auth_and_guards:
                md.append(
                    f"| **{cls._escape_cell(g.name)}** "
                    f"| {cls._escape_cell(g.trigger_scope)} "
                    f"| {cls._escape_cell(g.behavior)} "
                    f"| `{cls._escape_cell(g.source_anchor or '-')}` |"
                )
            md.append("")

        if baseline and baseline.shared_widget_defaults:
            md.append("## 二、 公共基础组件默认契约\n")
            md.append("| 组件角色 | 默认行为契约 | 源码/文档依据 |")
            md.append("| :--- | :--- | :--- |")
            for w in baseline.shared_widget_defaults:
                behaviors = "；".join(w.default_behaviors) if w.default_behaviors else "-"
                md.append(
                    f"| **{cls._escape_cell(w.widget_role)}** "
                    f"| {cls._escape_cell(behaviors)} "
                    f"| `{cls._escape_cell(w.source_anchor or '-')}` |"
                )
            md.append("")

        if baseline and baseline.global_http_contracts:
            md.append("## 三、 全局请求与响应拦截契约\n")
            for c in baseline.global_http_contracts:
                md.append(f"- {c}")
            md.append("")

        if baseline and getattr(baseline, "backend_global_contracts", None):
            md.append("## 四、 后端全局横切契约（异常 / 安全 / 数据权限 / 限额）\n")
            for bc in baseline.backend_global_contracts:
                md.append(f"- {bc}")
            md.append("")

        if baseline and baseline.state_action_index:
            md.append("## 五、 全局状态动作索引\n")
            md.append("| 状态动作标识 | 源码路径 |")
            md.append("| :--- | :--- |")
            for act, fpath in sorted(baseline.state_action_index.items()):
                md.append(f"| `{cls._escape_cell(act)}` | `{cls._escape_cell(fpath)}` |")
            md.append("")

        if runtime_configs:
            md.append("## 六、 外部部署参数与运行开关\n")
            md.append("| 配置键 | 说明 | 默认值/当前值 | 来源 |")
            md.append("| :--- | :--- | :--- | :--- |")
            for cfg in runtime_configs:
                md.append(
                    f"| `{cls._escape_cell(cfg.key)}` "
                    f"| {cls._escape_cell(cfg.description or '-')} "
                    f"| `{cls._escape_cell(cfg.default_or_value or '-')}` "
                    f"| `{cls._escape_cell(cfg.source)}` |"
                )
            md.append("")

        if workflows:
            md.append("## 七、 流程与工作流先验契约\n")
            md.append("| 流程编码 | 流程名称 | 关联触发菜单 | 审批/状态节点 | 流转约束 |")
            md.append("| :--- | :--- | :--- | :--- | :--- |")
            for wf in workflows:
                triggers = ", ".join(wf.trigger_menus) if wf.trigger_menus else "全局通用"
                nodes_str = " -> ".join(wf.nodes) if wf.nodes else "-"
                trans_str = "；".join(wf.transitions) if wf.transitions else (wf.description or "-")
                md.append(
                    f"| `{cls._escape_cell(wf.workflow_code)}` "
                    f"| {cls._escape_cell(wf.workflow_name or '-')} "
                    f"| {cls._escape_cell(triggers)} "
                    f"| {cls._escape_cell(nodes_str)} "
                    f"| {cls._escape_cell(trans_str)} |"
                )
            md.append("")

        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as f:
            f.write("\n".join(md))
        return True

    @staticmethod
    def export_summary_catalog(
        assets: List[FeatureAsset],
        output_path: str,
        dict_catalog: Optional[DictCatalog] = None,
        project_baseline: Optional[ProjectBaseline] = None,
        feature_links: Optional[Dict[str, str]] = None
    ):
        """生成全项目功能需求与用例资产汇总目录 (含统一可点击多级菜单导航树)"""
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)

        def _get_link(a: FeatureAsset) -> str:
            if feature_links:
                lk = feature_links.get(a.menu_path) or feature_links.get(a.feature_name)
                if lk:
                    return lk.replace("\\", "/")
            meta_lk = (a.agent_metadata or {}).get("feature_file", "")
            return str(meta_lk).replace("\\", "/") if meta_lk else ""

        def _status_badge(a: FeatureAsset) -> str:
            meta = a.agent_metadata or {}
            passed = meta.get("critic_passed")
            score = meta.get("grounding_score")
            if passed is True:
                if meta.get("critic_gate_version") != CRITIC_GATE_VERSION:
                    return "旧版 PASS，待复核"
                return f"✅ PASS (`{score}`)" if score is not None else "✅ PASS"
            if passed is False:
                return f"驳回 (`{score}`)" if score is not None else "驳回"
            return "历史资产未验"

        md = []
        md.append("# 全系统端到端需求规格与测试资产总览\n")
        md.append(f"> 自动构建自代码拓扑图谱 (CodeGraph) 与智能体双闭环网关。共计包含 **{len(assets)}** 个功能入口。\n")

        # 若已解析到多级菜单树，在总览顶部输出统一可点击的树形功能菜单导航
        if dict_catalog and dict_catalog.menus:
            menu_tree = dict_catalog.build_menu_tree()
            if menu_tree:
                md.append("## 一、 系统功能菜单层级树（统一导航）\n")
                md.append(f"> 已从运行时元数据（SQL / 快照）解析出 **{len(dict_catalog.menus)}** 个菜单节点（标记 `[子页/隐藏]` 表示非侧边栏直显的下挂页面，点击节点名称可直达对应需求文档）。\n")
                asset_by_norm = {
                    (a.menu_path or "").strip().strip("/").lower(): a
                    for a in assets if a.menu_path
                }
                tail_buckets: Dict[str, list] = {}
                for a in assets:
                    if a.menu_path:
                        t = (a.menu_path or "").strip().strip("/").lower().split("/")[-1]
                        if t:
                            tail_buckets.setdefault(t, []).append(a)
                asset_by_tail = {t: lst[0] for t, lst in tail_buckets.items() if len(lst) == 1}
                linked_asset_ids = set()

                def _render_tree(nodes: List[Dict], depth: int = 0, parent_asset_id: Optional[int] = None) -> None:
                    indent = "  " * depth
                    for item in nodes:
                        node = item["node"]
                        nu = (node.url or "").strip().strip("/").lower()
                        nc = (node.menu_code or "").strip().lower()
                        matched_asset = None
                        if nu and nu != "#":
                            matched_asset = asset_by_norm.get(nu)
                        if not matched_asset and nc:
                            matched_asset = asset_by_tail.get(nc)

                        # 折叠与父节点指向同一份文档的冗余隐藏叶子节点（低代码平台常为同页生成父菜单+隐藏资源两行）
                        if (
                            not node.visible
                            and matched_asset is not None
                            and id(matched_asset) == parent_asset_id
                            and not item["children"]
                        ):
                            continue

                        vis_tag = "" if node.visible else " `[子页/隐藏]`"
                        url_tag = f" (`{node.url}`)" if node.url and node.url != "#" else (f" (`code:{node.menu_code}`)" if node.menu_code else "")
                        title_txt = MarkdownExporter._escape_cell(node.menu_name)
                        if matched_asset:
                            linked_asset_ids.add(id(matched_asset))
                            lk = _get_link(matched_asset)
                            sec_prefix = f"`{matched_asset.section_no}` " if matched_asset.section_no else ""
                            label = f"{sec_prefix}[**{title_txt}**]({lk})" if lk else f"{sec_prefix}**{title_txt}**"
                            gen_tag = f" — {_status_badge(matched_asset)}"
                        else:
                            label = f"**{title_txt}**"
                            gen_tag = ""
                        md.append(f"{indent}- {label}{vis_tag}{url_tag}{gen_tag}")
                        if item["children"]:
                            _render_tree(item["children"], depth + 1, parent_asset_id=id(matched_asset) if matched_asset else parent_asset_id)

                _render_tree(menu_tree, 0)

                unlinked_assets = [a for a in assets if id(a) not in linked_asset_ids]
                if unlinked_assets:
                    md.append("- **其他独立入口（未挂入导航菜单树）**")
                    for ua in unlinked_assets:
                        lk = _get_link(ua)
                        utitle = MarkdownExporter._escape_cell(ua.feature_name)
                        sec_prefix = f"`{ua.section_no}` " if ua.section_no else ""
                        label = f"{sec_prefix}[**{utitle}**]({lk})" if lk else f"{sec_prefix}**{utitle}**"
                        md.append(f"  - {label} (`{MarkdownExporter._escape_cell(ua.menu_path)}`) — {_status_badge(ua)}")

                md.append("\n## 二、 功能需求与测试资产明细\n")

        has_breadcrumbs = any(a.menu_breadcrumb for a in assets)
        if has_breadcrumbs:
            md.append("| 序号 | 功能入口名称 | 所属菜单层级 | 菜单/页面路径 | 绑定接口端点 | 字段数 | 规则数 | 用例数 | 源码锚点命中率 | Critic / 轮次 |")
            md.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
        else:
            md.append("| 序号 | 功能入口名称 | 菜单/页面路径 | 绑定接口端点 | 字段数 | 规则数 | 用例数 | 源码锚点命中率 | Critic / 轮次 |")
            md.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |")

        total_fields = 0
        total_rules = 0
        total_cases = 0
        scores = []
        pass_cnt = 0
        judged_count = 0

        for i, a in enumerate(assets, 1):
            # 优先统计结构化 data_dictionary，若静态字段为空则兼容统计子用例中已实证的去重表单/列表字段数
            if a.data_dictionary:
                fcount = len(a.data_dictionary)
            else:
                uc_fields = {
                    (ff.label or "").strip().lower()
                    for uc in a.sub_use_cases
                    for ff in uc.form_fields
                    if (ff.label or "").strip()
                }
                if not uc_fields:
                    uc_fields = {
                        (lc.label or "").strip().lower()
                        for uc in a.sub_use_cases
                        for lc in uc.list_columns
                        if (lc.label or "").strip()
                    }
                fcount = len(uc_fields)
            rcount = len(a.business_rules)
            tccount = len(a.test_cases)
            total_fields += fcount
            total_rules += rcount
            total_cases += tccount

            meta = a.agent_metadata or {}
            score = meta.get("grounding_score")
            passed = meta.get("critic_passed")
            steps = meta.get("steps_taken")
            current_gate = meta.get("critic_gate_version") == CRITIC_GATE_VERSION
            if passed is not None and current_gate:
                judged_count += 1
            if passed is not None and score is not None:
                if current_gate:
                    scores.append(float(score))
                score_str = f"`{score}`"
            else:
                score_str = "-"

            if passed is True and not current_gate:
                critic_str = "旧版 PASS，待复核"
            elif passed is True:
                pass_cnt += 1
                critic_str = f"✅ PASS ({steps or 1}轮)"
            elif passed is False:
                critic_str = f"驳回 ({steps or 1}轮)"
            else:
                critic_str = "历史资产未验"

            fname = MarkdownExporter._escape_cell(a.feature_name)
            flk = _get_link(a)
            fname_cell = f"[**{fname}**]({flk})" if flk else f"**{fname}**"
            mpath = MarkdownExporter._escape_cell(a.menu_path)
            api = MarkdownExporter._escape_cell(a.api_endpoint)
            if has_breadcrumbs:
                bc = MarkdownExporter._escape_cell(a.menu_breadcrumb or "-")
                md.append(f"| {i} | {fname_cell} | {bc} | `{mpath}` | `{api}` | {fcount} | {rcount} | {tccount} | {score_str} | {critic_str} |")
            else:
                md.append(f"| {i} | {fname_cell} | `{mpath}` | `{api}` | {fcount} | {rcount} | {tccount} | {score_str} | {critic_str} |")

        avg_score = f"{round(sum(scores) / len(scores), 2)}" if scores else "N/A"
        md.append(
            f"\n**汇总统计**: 总计沉淀字段 **{total_fields}** 个、业务规则 **{total_rules}** 条、测试用例 **{total_cases}** 条 | "
            f"平均源码锚点命中率 **`{avg_score}`** | Critic 通过 **`{pass_cnt}/{judged_count}`**。\n"
        )

        if project_baseline and not project_baseline.is_empty():
            md.append(
                f"**工程全局基座**: 已提取守卫 **{len(project_baseline.global_auth_and_guards)}** 条、"
                f"公共组件契约 **{len(project_baseline.shared_widget_defaults)}** 项、"
                f"状态动作索引 **{len(project_baseline.state_action_index)}** 个，"
                f"详见 [GLOBAL_BASELINE.md](GLOBAL_BASELINE.md)。\n"
            )

        refs = MarkdownExporter._collect_dict_references(assets)
        if refs or (dict_catalog and dict_catalog.dictionaries):
            resolved_ref_cnt = sum(
                1 for code in refs
                if dict_catalog and dict_catalog.get(code) and dict_catalog.get(code).items
            )
            missing_cnt = len(refs) - resolved_ref_cnt
            md.append(
                f"**全局数据字典**: 引用编码 **{len(refs)}** 个（已解析 `{resolved_ref_cnt}` / 待补录 `{missing_cnt}`），"
                f"详见 [DATA_DICTIONARY.md](DATA_DICTIONARY.md)。\n"
            )

        with open(output_path, "w", encoding="utf-8") as f:
            f.write("\n".join(md))
