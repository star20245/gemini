"""Clean Markdown, JSON, and CSV exporters for FeatureAsset deliverables."""
from __future__ import annotations

import csv
import io
from typing import Dict, List, Optional

from ..context.catalog import DictCatalog
from ..llm.entities import FeatureAsset
from ..utils import atomic_write_json, atomic_write_text


def _esc(val: object) -> str:
    return str(val or "").replace("\r\n", " ").replace("\n", " ").replace("|", "\\|").strip()


class JsonExporter:
    @staticmethod
    def export_feature(asset: FeatureAsset, output_path: str) -> None:
        atomic_write_json(output_path, asset.model_dump())

    @staticmethod
    def export_all(assets: List[FeatureAsset], output_path: str) -> None:
        atomic_write_json(output_path, [a.model_dump() for a in assets])


class CsvExporter:
    @staticmethod
    def export_test_cases(assets: List[FeatureAsset], output_path: str) -> None:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "功能名称", "菜单路径", "接口端点", "用例编号", "用例类型", "关联规则",
            "用例标题", "前置条件", "测试步骤与输入", "前端预期表现", "后端数据预期", "源码锚点命中率",
        ])
        for asset in assets:
            score = (asset.agent_metadata or {}).get("grounding_score", "")
            for tc in asset.test_cases:
                writer.writerow([
                    asset.feature_name, asset.menu_path, asset.api_endpoint,
                    tc.case_id, tc.type, ", ".join(tc.related_rules), tc.title,
                    tc.pre_condition, tc.input_and_steps, tc.expected_ui, tc.expected_db, score,
                ])
        atomic_write_text(output_path, buf.getvalue(), encoding="utf-8-sig", newline="")


class MarkdownExporter:
    @staticmethod
    def _with_dict(text: str, dict_code: str, dict_catalog: Optional[DictCatalog]) -> str:
        base = _esc(text)
        if dict_catalog is None or not (dict_code or "").strip():
            return base
        hint = _esc(dict_catalog.format_inline_hint(dict_code))
        if not hint or hint in base:
            return base
        return f"{base} {hint}".strip()

    @staticmethod
    def export_feature(asset: FeatureAsset, output_path: str, dict_catalog: Optional[DictCatalog] = None) -> None:
        lines: List[str] = [
            f"# {asset.feature_name}",
            "",
            f"- **菜单路径**: `{asset.menu_path}`" + (f" ({asset.menu_breadcrumb})" if asset.menu_breadcrumb else ""),
            f"- **关联接口**: `{asset.api_endpoint}`",
        ]
        if asset.summary:
            lines.extend(["", f"> {asset.summary}"])

        if asset.sub_use_cases:
            lines.extend(["", "## 一、功能需求规格（SRS）"])
            for idx, uc in enumerate(asset.sub_use_cases, 1):
                lines.extend([
                    "",
                    f"### 1.{idx} {uc.use_case_name} (`{uc.scene_type}`)",
                    f"- **描述**: {uc.description or '-'}",
                    f"- **参与者**: {uc.actors or '-'} | **优先级**: {uc.priority}",
                    f"- **前置条件**: {uc.pre_condition or '-'}",
                    f"- **后置条件**: {uc.post_condition or '-'}",
                ])
                if uc.need_flowchart and uc.flow_mermaid:
                    lines.extend(["", "```mermaid", uc.flow_mermaid.strip(), "```"])
                if uc.flow_steps:
                    lines.extend(["", "| 步骤 | 参与者 | 系统/操作行为 | 业务规则 |", "| :---: | :--- | :--- | :--- |"])
                    for st in uc.flow_steps:
                        lines.append(f"| {st.step_no} | {_esc(st.actor)} | {_esc(st.system_behavior)} | {_esc(st.business_rule)} |")
                if uc.form_fields:
                    lines.extend(["", "**表单字段**", "", "| 字段 | 控件 | 业务规则 |", "| :--- | :--- | :--- |"])
                    for f in uc.form_fields:
                        rule_txt = MarkdownExporter._with_dict(f.business_rule, f.dict_code, dict_catalog)
                        lines.append(f"| {_esc(f.label)} | {_esc(f.widget_type)} | {rule_txt} |")
                if uc.list_columns:
                    lines.extend(["", "**列表列定义**", "", "| 列名 | 显示规则 |", "| :--- | :--- |"])
                    for c in uc.list_columns:
                        disp_txt = MarkdownExporter._with_dict(c.display_rule, c.dict_code, dict_catalog)
                        lines.append(f"| {_esc(c.label)} | {disp_txt} |")
                if uc.filters:
                    lines.extend(["", "**筛选条件**", "", "| 条件 | 控件 | 说明 |", "| :--- | :--- | :--- |"])
                    for flt in uc.filters:
                        flt_txt = MarkdownExporter._with_dict(flt.description, flt.dict_code, dict_catalog)
                        lines.append(f"| {_esc(flt.label)} | {_esc(flt.widget_type)} | {flt_txt} |")
                if uc.page_elements:
                    lines.extend(["", "**页面元素**", "", "| 元素 | 说明 |", "| :--- | :--- |"])
                    for pe in uc.page_elements:
                        lines.append(f"| {_esc(pe.element)} | {_esc(pe.description)} |")
                if uc.buttons:
                    lines.extend(["", "**操作按钮**", "", "| 按钮 | 逻辑 |", "| :--- | :--- |"])
                    for b in uc.buttons:
                        lines.append(f"| {_esc(b.name)} | {_esc(b.logic)} |")
                if uc.case_business_rules:
                    lines.extend(["", f"- **用例级规则**: {uc.case_business_rules}"])
                if uc.permissions and uc.permissions != "无":
                    lines.append(f"- **权限要求**: {uc.permissions}")
                if uc.non_functional_reqs and uc.non_functional_reqs != "无":
                    lines.append(f"- **非功能性需求**: {uc.non_functional_reqs}")

        if asset.api_contracts or asset.table_schemas:
            lines.extend(["", "## 二、附录 A：接口契约与库表映射"])
            if asset.api_contracts:
                lines.extend(["", "| 接口端点 | 实证类型 | 用途 | 请求参数 | 响应/异常处理 |", "| :--- | :---: | :--- | :--- | :--- |"])
                for ac in asset.api_contracts:
                    resp_err = " / ".join(filter(None, [ac.response_schema, ac.error_handling]))
                    lines.append(f"| `{_esc(ac.endpoint)}` | {_esc(ac.grounding_type)} | {_esc(ac.purpose)} | {_esc(ac.request_params)} | {_esc(resp_err)} |")
            if asset.table_schemas:
                lines.extend(["", "| 物理表名 | 实体 | 主键 | 核心列 | 约束与锚点 |", "| :--- | :--- | :--- | :--- | :--- |"])
                for ts in asset.table_schemas:
                    cols = ", ".join(ts.key_columns[:10])
                    note = " / ".join(filter(None, [ts.constraints, ts.source_anchor]))
                    lines.append(f"| `{_esc(ts.table_name)}` | {_esc(ts.entity_name)} | `{_esc(ts.primary_key)}` | {_esc(cols)} | {_esc(note)} |")

        if asset.business_rules:
            lines.extend(["", "## 三、附录 B：业务规则矩阵", "", "| 规则编号 | 类型 | 层级 | 实证等级 | 源码锚点 | 规则描述 |", "| :--- | :--- | :--- | :---: | :--- | :--- |"])
            for r in asset.business_rules:
                lines.append(f"| `{_esc(r.rule_id)}` | {_esc(r.rule_type)} | {_esc(r.tier)} | {r.verification_tier} | `{_esc(r.code_anchor)}` | {_esc(r.description)} |")

        if asset.test_cases:
            lines.extend(["", "## 四、附录 C：端到端测试用例", "", "| 用例编号 | 类型 | 标题 | 关联规则 | 前置条件 | 输入与步骤 | 前端预期 | 后端预期 |", "| :--- | :---: | :--- | :--- | :--- | :--- | :--- | :--- |"])
            for tc in asset.test_cases:
                lines.append(f"| `{_esc(tc.case_id)}` | {_esc(tc.type)} | {_esc(tc.title)} | {_esc(', '.join(tc.related_rules))} | {_esc(tc.pre_condition)} | {_esc(tc.input_and_steps)} | {_esc(tc.expected_ui)} | {_esc(tc.expected_db)} |")

        meta = asset.agent_metadata or {}
        if meta:
            lines.extend([
                "", "## 五、实证门禁元数据", "",
                f"- Critic 通过: `{meta.get('critic_passed')}` | 锚点命中率: `{meta.get('grounding_score', '-')}` | 语义实证率: `{meta.get('semantic_verified_ratio', '-')}`",
                f"- 执行轮次: `{meta.get('steps_taken', '-')}` | 工具补查: `{meta.get('tool_calls_count', 0)}` 次",
            ])

        atomic_write_text(output_path, "\n".join(lines) + "\n")

    @staticmethod
    def export_data_dictionary(dict_catalog: DictCatalog, output_path: str) -> None:
        lines: List[str] = ["# 全局数据字典附录", ""]
        if not dict_catalog.dictionaries:
            lines.append("当前未加载到全局数据字典。")
        else:
            for code, defn in sorted(dict_catalog.dictionaries.items()):
                slug = dict_catalog.anchor_slug(defn.dict_code)
                lines.extend([
                    f'<a id="{slug}"></a>',
                    f"## `{defn.dict_code}`" + (f" ({defn.dict_name})" if defn.dict_name else ""),
                    f"- 来源: `{defn.source_tag()}`", "",
                    "| 枚举值 | 显示标签 |", "| :--- | :--- |",
                ])
                for it in defn.items:
                    lines.append(f"| `{_esc(it.value)}` | {_esc(it.label)} |")
                lines.append("")
        atomic_write_text(output_path, "\n".join(lines) + "\n")

    @staticmethod
    def export_catalog(assets: List[FeatureAsset], output_path: str, dict_catalog: Optional[DictCatalog] = None) -> None:
        total_rules = sum(len(a.business_rules) for a in assets)
        total_cases = sum(len(a.test_cases) for a in assets)
        lines: List[str] = [
            "# 功能需求与测试用例总览",
            "",
            f"- **已通过门禁功能数**: {len(assets)} | **总业务规则**: {total_rules} | **总测试用例**: {total_cases}",
            "",
            "| 序号 | 功能名称 | 菜单路径 | 规则数 | 用例数 | 锚点命中率 | 语义实证率 | 详情文档 |",
            "| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :--- |",
        ]
        for idx, a in enumerate(sorted(assets, key=lambda x: (x.menu_path or "", x.feature_name)), 1):
            meta = a.agent_metadata or {}
            rel_f = meta.get("feature_file") or ""
            link = f"[{_esc(a.feature_name)}]({rel_f})" if rel_f else "-"
            gs = meta.get("grounding_score")
            sr = meta.get("semantic_verified_ratio")
            gs_txt = f"{float(gs):.0%}" if isinstance(gs, (int, float)) else "-"
            sr_txt = f"{float(sr):.0%}" if isinstance(sr, (int, float)) else "-"
            lines.append(f"| {idx} | {_esc(a.feature_name)} | `{_esc(a.menu_path)}` | {len(a.business_rules)} | {len(a.test_cases)} | {gs_txt} | {sr_txt} | {link} |")
        atomic_write_text(output_path, "\n".join(lines) + "\n")
