import os
from typing import List
from ..model.entities import FeatureAsset


class MarkdownExporter:
    """Markdown 格式需求规格与测试资产导出器 (面向需求人员阅读动线)"""

    _CN_NUMS = ["一", "二", "三", "四", "五", "六", "七", "八", "九", "十"]

    @classmethod
    def _sec_no(cls, idx: int) -> str:
        return cls._CN_NUMS[idx - 1] if 1 <= idx <= len(cls._CN_NUMS) else str(idx)

    @staticmethod
    def _escape_cell(value: str) -> str:
        if not value:
            return ""
        return value.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").strip()

    @staticmethod
    def export_feature(asset: FeatureAsset, output_path: str):
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        content = MarkdownExporter.render_feature_markdown(asset)
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(content)

    @classmethod
    def render_feature_markdown(cls, asset: FeatureAsset) -> str:
        if asset.sub_use_cases:
            return cls._render_use_case_template(asset)
        return cls._render_legacy_srs_markdown(asset)

    @classmethod
    def _render_use_case_template(cls, asset: FeatureAsset) -> str:
        """按需求团队标准功能用例模板渲染 (支持场景一~四 + 顺排 1,2,3,4 + 技术附录)"""
        md: List[str] = []
        md.append(f"## 3.1 {asset.feature_name}\n")
        if asset.summary:
            md.append(f"{asset.summary}\n")
        md.append(f"- **菜单路径**: `{asset.menu_path}`")
        meta = asset.agent_metadata or {}
        if meta and meta.get("grounding_score") is not None:
            status_txt = "✅ 已实证" if meta.get("critic_passed") else "⚠️ 含推演"
            md.append(f"- **可信度状态**: {status_txt}（实证置信度 `{meta.get('grounding_score')}`）")
        md.append("")

        for idx, uc in enumerate(asset.sub_use_cases, 1):
            md.append("---\n")
            md.append(f"### 3.1.{idx} {uc.use_case_name}\n")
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

            # 2 规则与约束 (按场景类型渲染)
            md.append("**2 规则与约束**\n")
            scene = (uc.scene_type or "FORM").upper()
            if scene == "LIST":
                if uc.list_columns:
                    md.append("**列表字段说明**\n")
                    md.append("| 序号 | 字段值 | 显示规则 |")
                    md.append("| :--- | :--- | :--- |")
                    for i, col in enumerate(uc.list_columns, 1):
                        md.append(f"| {i} | {cls._escape_cell(col.label)} | {cls._escape_cell(col.display_rule or '-')} |")
                    md.append("")
                if uc.filters:
                    md.append("**筛选条件**\n")
                    md.append("| 序号 | 字段值 | 控件类型 | 说明 |")
                    md.append("| :--- | :--- | :--- | :--- |")
                    for i, flt in enumerate(uc.filters, 1):
                        md.append(
                            f"| {i} | {cls._escape_cell(flt.label)} "
                            f"| {cls._escape_cell(flt.widget_type or '-')} "
                            f"| {cls._escape_cell(flt.description or '-')} |"
                        )
                    md.append("")
            elif scene == "CUSTOM_PAGE":
                if uc.page_elements:
                    md.append("**页面元素说明**\n")
                    md.append("| 序号 | 元素 | 说明 |")
                    md.append("| :--- | :--- | :--- |")
                    for i, el in enumerate(uc.page_elements, 1):
                        md.append(f"| {i} | {cls._escape_cell(el.element)} | {cls._escape_cell(el.description or '-')} |")
                    md.append("")
            elif scene == "FORM":
                if uc.form_fields:
                    md.append("**表单字段说明**\n")
                    md.append("| 序号 | 字段值 | 控件类型 | 业务规则 |")
                    md.append("| :--- | :--- | :--- | :--- |")
                    for i, ff in enumerate(uc.form_fields, 1):
                        md.append(
                            f"| {i} | {cls._escape_cell(ff.label)} "
                            f"| {cls._escape_cell(ff.widget_type or '-')} "
                            f"| {cls._escape_cell(ff.business_rule or '-')} |"
                        )
                    md.append("")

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
            md.append("## 附录 B：源码实证规则与验收用例\n")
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
            grounded_cnt = len(asset.business_rules) - contract_cnt
            md.append(f"- **规则来源统计**: 源码实证 `{grounded_cnt}` 条 / 契约推演 `{contract_cnt}` 条")
            md.append(f"- **生成模式与轮次**: 模式 `{meta.get('mode', 'full')}` | 迭代轮次 `{meta.get('steps_taken', 1)}`")
            tool_calls = meta.get("tool_calls") or []
            md.append(f"- **运行期工具补查次数**: `{len(tool_calls)}` 次")
            for tc_str in tool_calls:
                md.append(f"  * `{tc_str}`")
            md.append("")

        return "\n".join(md)

    @classmethod
    def _render_legacy_srs_markdown(cls, asset: FeatureAsset) -> str:
        md = []
        md.append(f"# 功能需求规格说明书：{asset.feature_name}\n")
        md.append(f"- **菜单路径**: `{asset.menu_path}`")

        meta = asset.agent_metadata or {}
        if meta:
            score = meta.get("grounding_score")
            passed = meta.get("critic_passed")
            if score is not None:
                status_txt = "✅ 已实证" if passed else ("⚠️ 含推演" if passed is not None else "N/A")
                md.append(f"- **可信度状态**: {status_txt}（实证置信度 `{score}`）")

        md.append("\n---\n")
        sec_idx = 0

        # 一、功能定位与角色权限
        sec_idx += 1
        md.append(f"## {cls._sec_no(sec_idx)}、 功能定位与权限范围\n")
        if asset.summary:
            md.append(f"- **业务定位**: {asset.summary}")
        if asset.access_control:
            if asset.access_control.data_scope:
                md.append(f"- **数据可见范围**: {asset.access_control.data_scope}")
            if asset.access_control.roles_or_permissions:
                md.append("- **角色与权限说明**:")
                for rp in asset.access_control.roles_or_permissions:
                    md.append(f"  * {rp}")
        elif not asset.summary:
            md.append("- 暂无功能定位与显式权限说明。")
        md.append("")

        # 二、页面结构与操作说明
        if asset.ui_layout or asset.ui_actions:
            sec_idx += 1
            md.append("---\n")
            md.append(f"## {cls._sec_no(sec_idx)}、 页面结构与操作说明\n")
            if asset.ui_layout:
                md.append(f"- **页面区域划分**: {' | '.join(asset.ui_layout)}\n")
            if asset.ui_actions:
                md.append("| 操作名称 | 所在区域 | 权限要求 | 交互与业务规则说明 | 关联规则 |")
                md.append("| :--- | :--- | :--- | :--- | :--- |")
                for act in asset.ui_actions:
                    rules_str = ", ".join(f"`{r}`" for r in act.related_rules) if act.related_rules else "-"
                    md.append(
                        f"| **{cls._escape_cell(act.action_name)}** "
                        f"| {cls._escape_cell(act.area)} "
                        f"| {cls._escape_cell(act.permission_code or '无特殊限制')} "
                        f"| {cls._escape_cell(act.trigger_and_guard or '-')} "
                        f"| {rules_str} |"
                    )
                md.append("")

        # 三、核心业务流程
        if asset.business_flow_mermaid:
            sec_idx += 1
            md.append("---\n")
            md.append(f"## {cls._sec_no(sec_idx)}、 核心业务流程\n")
            flow_code = asset.business_flow_mermaid.strip()
            if not flow_code.startswith("```"):
                md.append("```mermaid")
                md.append(flow_code)
                md.append("```\n")
            else:
                md.append(flow_code + "\n")

        # 四、业务字段字典 (仅保留用户可见/可操作字段)
        if asset.data_dictionary:
            sec_idx += 1
            md.append("---\n")
            md.append(f"## {cls._sec_no(sec_idx)}、 业务字段字典\n")
            md.append("| 字段名称 | 字段标识 | 控件类型 | 必填 | 展示位置 | 业务约束 / 字典选项 |")
            md.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
            for f in asset.data_dictionary:
                req_txt = "是" if f.required else "否"
                md.append(
                    f"| {cls._escape_cell(f.label)} "
                    f"| `{cls._escape_cell(f.prop or '-')}` "
                    f"| `{cls._escape_cell(f.widget_type or '-')}` "
                    f"| {req_txt} "
                    f"| {cls._escape_cell(f.display_scope or '-')} "
                    f"| {cls._escape_cell(f.constraints_or_dict or '-')} |"
                )
            md.append("")

        # 五、状态流转说明 (条件渲染，动态编号不跳号)
        if asset.state_transitions:
            sec_idx += 1
            md.append("---\n")
            md.append(f"## {cls._sec_no(sec_idx)}、 状态流转说明\n")
            md.append("| 状态字段 | 前置状态 | 触发动作 | 目标状态 | 流转条件与说明 |")
            md.append("| :--- | :--- | :--- | :--- | :--- |")
            for st in asset.state_transitions:
                md.append(
                    f"| `{cls._escape_cell(st.state_field or '-')}` "
                    f"| {cls._escape_cell(st.from_state)} "
                    f"| {cls._escape_cell(st.event_or_action)} "
                    f"| {cls._escape_cell(st.to_state)} "
                    f"| {cls._escape_cell(st.guard_condition or '-')} |"
                )
            md.append("")

        # 六、核心业务规则
        sec_idx += 1
        md.append("---\n")
        md.append(f"## {cls._sec_no(sec_idx)}、 核心业务规则\n")
        md.append("| 规则编号 | 关联操作 | 规则分类 | 生效层级 | 规则描述 | 源码依据 |")
        md.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
        for i, rule in enumerate(asset.business_rules, 1):
            rid = cls._escape_cell(rule.rule_id or f"BR_{i:03d}")
            raction = cls._escape_cell(rule.related_action or "-")
            rtype = cls._escape_cell(rule.rule_type)
            tier = "前端校验" if rule.tier == "CLIENT_UI" else ("后端逻辑" if rule.tier == "BACKEND_SERVICE" else cls._escape_cell(rule.tier))
            anchor = cls._escape_cell(rule.code_anchor)
            desc = cls._escape_cell(rule.description)
            md.append(f"| **{rid}** | {raction} | `{rtype}` | {tier} | {desc} | `{anchor}` |")
        md.append("")

        # 七、关联模块与影响范围
        if asset.dependencies:
            sec_idx += 1
            md.append("---\n")
            md.append(f"## {cls._sec_no(sec_idx)}、 关联模块与影响范围\n")
            md.append("| 关联对象 | 关联类型 | 业务影响与约束说明 |")
            md.append("| :--- | :--- | :--- |")
            for dep in asset.dependencies:
                md.append(
                    f"| `{cls._escape_cell(dep.target)}` "
                    f"| {cls._escape_cell(dep.relation_type or '-')} "
                    f"| {cls._escape_cell(dep.impact_description or '-')} |"
                )
            md.append("")

        # ------------------------------------------------------------------
        # 技术实现与验收附录 (不打断需求人员阅读正文)
        # ------------------------------------------------------------------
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

        if asset.test_cases:
            md.append("---\n")
            md.append("## 附录 B：功能与验收测试用例\n")
            for i, tc in enumerate(asset.test_cases, 1):
                cid = tc.case_id or f"TC_{i:03d}"
                badge = "🟢" if tc.type == "POSITIVE" else "🔴" if tc.type == "NEGATIVE" else "🟡" if tc.type == "BOUNDARY" else "🛡️"
                md.append(f"### {badge} [{cid}] {tc.title} (`{tc.type}`)\n")
                if tc.related_rules:
                    md.append(f"- **关联规则**: {', '.join(f'`{r}`' for r in tc.related_rules)}")
                md.append(f"- **前置条件**: {tc.pre_condition}")
                md.append(f"- **操作步骤与输入**: {tc.input_and_steps}")
                md.append(f"- **前端界面预期表现**: {tc.expected_ui}")
                md.append(f"- **后端状态与数据预期**: {tc.expected_db}")
                md.append("")

        if meta:
            md.append("---\n")
            md.append("## 附录 C：智能体实证与溯源报告\n")
            contract_cnt = sum(
                1 for r in asset.business_rules
                if "契约推演" in (r.code_anchor or "") or "契约推演" in (r.description or "")
            )
            grounded_cnt = len(asset.business_rules) - contract_cnt
            md.append(f"- **规则来源统计**: 源码实证 `{grounded_cnt}` 条 / 契约推演 `{contract_cnt}` 条")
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

    @staticmethod
    def export_summary_catalog(assets: List[FeatureAsset], output_path: str):
        """生成全项目功能需求与用例资产汇总目录"""
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        md = []
        md.append("# 全系统端到端需求规格与测试资产总览\n")
        md.append(f"> 自动构建自代码拓扑图谱 (CodeGraph) 与智能体双闭环网关。共计包含 **{len(assets)}** 个功能入口。\n")
        md.append("| 序号 | 功能入口名称 | 菜单/页面路径 | 绑定接口端点 | 字段数 | 规则数 | 用例数 | 实证分 | Critic / 轮次 |")
        md.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |")

        total_fields = 0
        total_rules = 0
        total_cases = 0
        scores = []
        pass_cnt = 0

        for i, a in enumerate(assets, 1):
            fcount = len(a.data_dictionary)
            rcount = len(a.business_rules)
            tccount = len(a.test_cases)
            total_fields += fcount
            total_rules += rcount
            total_cases += tccount

            meta = a.agent_metadata or {}
            score = meta.get("grounding_score")
            passed = meta.get("critic_passed")
            steps = meta.get("steps_taken")
            if score is not None:
                scores.append(float(score))
                score_str = f"`{score}`"
            else:
                score_str = "-"

            if passed is True:
                pass_cnt += 1
                critic_str = f"✅ PASS ({steps or 1}轮)"
            elif passed is False:
                critic_str = f"⚠️ WARN ({steps or 1}轮)"
            else:
                critic_str = "-"

            fname = MarkdownExporter._escape_cell(a.feature_name)
            mpath = MarkdownExporter._escape_cell(a.menu_path)
            api = MarkdownExporter._escape_cell(a.api_endpoint)
            md.append(f"| {i} | **{fname}** | `{mpath}` | `{api}` | {fcount} | {rcount} | {tccount} | {score_str} | {critic_str} |")

        avg_score = f"{round(sum(scores) / len(scores), 2)}" if scores else "N/A"
        md.append(
            f"\n**汇总统计**: 总计沉淀字段 **{total_fields}** 个、业务规则 **{total_rules}** 条、测试用例 **{total_cases}** 条 | "
            f"平均实证分 **`{avg_score}`** | Critic 通过 **`{pass_cnt}/{len(scores) if scores else len(assets)}`**。\n"
        )

        with open(output_path, "w", encoding="utf-8") as f:
            f.write("\n".join(md))
