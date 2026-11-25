import os
from typing import List
from ..model.entities import FeatureAsset


class MarkdownExporter:
    """Markdown 格式业务资产导出器"""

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

    @staticmethod
    def render_feature_markdown(asset: FeatureAsset) -> str:
        md = []
        md.append(f"# 功能规格与测试用例：{asset.feature_name}\n")
        md.append(f"- **菜单路径**: `{asset.menu_path}`")
        md.append(f"- **对应接口**: `{asset.api_endpoint}`")

        meta = asset.agent_metadata or {}
        if meta:
            score = meta.get("grounding_score")
            passed = meta.get("critic_passed")
            steps = meta.get("steps_taken", 1)
            status_txt = "✅ PASS" if passed else ("⚠️ WARN" if passed is not None else "N/A")
            if score is not None:
                md.append(f"- **实证与校验**: `Critic {status_txt}` | 实证置信度 `{score}` | 迭代轮次 `{steps}`")

        if asset.summary:
            md.append(f"- **功能概述**: {asset.summary}")
        md.append("\n---\n")

        # 1. 业务规则矩阵
        md.append("## 一、 核心业务规则矩阵 (Business Rules Matrix)\n")
        md.append("| 规则编号 | 规则类型 | 产生层级 | 代码锚点 | 规则详细描述 |")
        md.append("| :--- | :--- | :--- | :--- | :--- |")
        for i, rule in enumerate(asset.business_rules, 1):
            rid = MarkdownExporter._escape_cell(rule.rule_id or f"BR_{i:03d}")
            rtype = MarkdownExporter._escape_cell(rule.rule_type)
            tier = MarkdownExporter._escape_cell(rule.tier)
            anchor = MarkdownExporter._escape_cell(rule.code_anchor)
            desc = MarkdownExporter._escape_cell(rule.description)
            md.append(f"| **{rid}** | `{rtype}` | `{tier}` | `{anchor}` | {desc} |")
        md.append("\n---\n")

        # 2. 测试用例库
        md.append("## 二、 自动化与功能测试用例库 (Test Case Repository)\n")
        for i, tc in enumerate(asset.test_cases, 1):
            cid = tc.case_id or f"TC_{i:03d}"
            badge = "🟢" if tc.type == "POSITIVE" else "🔴" if tc.type == "NEGATIVE" else "🟡" if tc.type == "BOUNDARY" else "🛡️"
            md.append(f"### {badge} [{cid}] {tc.title} (`{tc.type}`)\n")
            md.append(f"- **前置条件**: {tc.pre_condition}")
            md.append(f"- **操作步骤与输入**: {tc.input_and_steps}")
            md.append(f"- **前端界面预期表现**: {tc.expected_ui}")
            md.append(f"- **后端状态与数据预期**: {tc.expected_db}")
            md.append("")

        # 3. 智能体实证与溯源报告
        if meta:
            md.append("---\n")
            md.append("## 三、 智能体实证与溯源报告 (Agent Grounding & Trace)\n")
            contract_cnt = sum(
                1 for r in asset.business_rules
                if "契约推演" in (r.code_anchor or "") or "契约推演" in (r.description or "")
            )
            grounded_cnt = len(asset.business_rules) - contract_cnt
            md.append(f"- **规则来源统计**: 源码实证 `{grounded_cnt}` 条 / 契约推演 `{contract_cnt}` 条")
            tool_calls = meta.get("tool_calls") or []
            md.append(f"- **运行期工具补查次数**: `{len(tool_calls)}` 次")
            for tc_str in tool_calls:
                md.append(f"  * `{tc_str}`")
            anomalies = meta.get("anomalies_detected") or []
            if anomalies:
                md.append(f"- **前置异常信号**:")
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
        """生成全项目功能与用例汇总目录"""
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        md = []
        md.append("# 全系统端到端功能点与测试用例资产总览\n")
        md.append(f"> 自动构建自代码拓扑图谱 (CodeGraph) 与智能体双闭环网关。共计包含 **{len(assets)}** 个功能入口。\n")
        md.append("| 序号 | 功能入口名称 | 菜单/页面路径 | 绑定接口端点 | 规则数 | 用例数 | 实证分 | Critic / 轮次 |")
        md.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |")

        total_rules = 0
        total_cases = 0
        scores = []
        pass_cnt = 0

        for i, a in enumerate(assets, 1):
            rcount = len(a.business_rules)
            tccount = len(a.test_cases)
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
            md.append(f"| {i} | **{fname}** | `{mpath}` | `{api}` | {rcount} | {tccount} | {score_str} | {critic_str} |")

        avg_score = f"{round(sum(scores) / len(scores), 2)}" if scores else "N/A"
        md.append(
            f"\n**汇总统计**: 总计提取业务规则 **{total_rules}** 条，构建测试用例 **{total_cases}** 条 | "
            f"平均实证分 **`{avg_score}`** | Critic 通过 **`{pass_cnt}/{len(scores) if scores else len(assets)}`**。\n"
        )

        with open(output_path, "w", encoding="utf-8") as f:
            f.write("\n".join(md))
