"""Modular Markdown, navigation README, and UTF-8 BOM CSV renderers for FeatureAsset."""
from __future__ import annotations

import csv
import hashlib
import io
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from ..substrate.workspace import atomic_write_text
from .schema import FeatureAsset

_UNSAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9\u4e00-\u9fff._-]+")


def _cell(val: Any) -> str:
    txt = "-" if val is None else str(val).strip()
    return (txt or "-").replace("|", "\\|").replace("\r\n", " ").replace("\n", " ")


def asset_key(asset: FeatureAsset) -> str:
    return (asset.menu_path or asset.feature_name or "unknown").strip()


def feature_filename(key: str, feature_name: str = "") -> str:
    """Build a collision-free, cross-platform safe stem for features/<stem>.md|.json."""
    raw = (feature_name or key or "feature").strip()
    cleaned = _UNSAFE_SLUG_RE.sub("_", raw).strip("._-")[:48] or "feature"
    digest = hashlib.sha256((key or raw).encode("utf-8")).hexdigest()[:6]
    return f"{cleaned}_{digest}"


def render_feature_markdown(asset: FeatureAsset) -> str:
    """Render a single FeatureAsset into a clean, self-contained SRS + Test Cases Markdown doc."""
    meta = asset.metadata or {}
    g_score = meta.get("grounding_score")
    sem_ratio = meta.get("semantic_verified_ratio")
    sem_txt = f"{sem_ratio * 100:.1f}%" if isinstance(sem_ratio, (int, float)) else "-"
    g_txt = f"{g_score:.2f}" if isinstance(g_score, (int, float)) else "-"
    perms_txt = ", ".join(f"`{p}`" for p in asset.permissions) if asset.permissions else "-"

    lines: List[str] = [
        f"# {asset.feature_name}",
        "",
        f"- **路由/菜单**: `{asset.menu_path}` | **主接口**: `{asset.api_endpoint}`",
        f"- **权限标识**: {perms_txt} | **锚点实证**: `{g_txt}` | **语义实证率**: `{sem_txt}`",
        "",
    ]

    if asset.summary:
        lines.extend(["## 1. 功能概述", "", asset.summary.strip(), ""])

    if asset.sub_use_cases:
        lines.extend(["## 2. 功能子用例", ""])
        for idx, uc in enumerate(asset.sub_use_cases, 1):
            lines.append(f"### 2.{idx} [{uc.scene_type}] {uc.use_case_name}")
            lines.append("")
            if uc.actors:
                lines.append(f"- **参与者**: {uc.actors}")
            if uc.pre_condition:
                lines.append(f"- **前置条件**: {uc.pre_condition}")
            if uc.description:
                lines.append(f"- **流程说明**: {uc.description}")
            if uc.case_business_rules:
                lines.append(f"- **业务约束**: {uc.case_business_rules}")
            lines.append("")

            if uc.form_fields:
                lines.extend([
                    "| 字段 | 标识 | 控件 | 必填 | 校验与业务规则 |",
                    "| :--- | :--- | :---: | :---: | :--- |",
                ])
                for ff in uc.form_fields:
                    lines.append(
                        f"| {_cell(ff.label)} | `{_cell(ff.prop)}` | {_cell(ff.widget_type)} | "
                        f"{'是' if ff.required else '否'} | {_cell(ff.business_rule)} |"
                    )
                lines.append("")

            if uc.list_columns:
                lines.extend([
                    "| 列名 | 标识 | 展示规则 |",
                    "| :--- | :--- | :--- |",
                ])
                for lc in uc.list_columns:
                    lines.append(f"| {_cell(lc.label)} | `{_cell(lc.prop)}` | {_cell(lc.display_rule)} |")
                lines.append("")

            if uc.need_flowchart and uc.flow_mermaid.strip():
                lines.extend(["```mermaid", uc.flow_mermaid.strip(), "```", ""])

    if asset.api_contracts or asset.table_schemas:
        lines.extend(["## 3. 接口契约与数据表", ""])
        if asset.api_contracts:
            lines.extend([
                "| 端点 | 实证类型 | 用途 | 请求参数 | 异常处理 |",
                "| :--- | :---: | :--- | :--- | :--- |",
            ])
            for ac in asset.api_contracts:
                lines.append(
                    f"| `{_cell(ac.endpoint)}` | {_cell(ac.grounding_type)} | {_cell(ac.purpose)} | "
                    f"{_cell(ac.request_params)} | {_cell(ac.error_handling)} |"
                )
            lines.append("")
        if asset.table_schemas:
            lines.extend([
                "| 物理表 | 实体 | 主键 | 关键列 | 源码锚点 |",
                "| :--- | :--- | :--- | :--- | :--- |",
            ])
            for ts in asset.table_schemas:
                cols = ", ".join(ts.key_columns) if ts.key_columns else "-"
                lines.append(
                    f"| `{_cell(ts.table_name)}` | {_cell(ts.entity_name)} | `{_cell(ts.primary_key)}` | "
                    f"{_cell(cols)} | `{_cell(ts.source_anchor)}` |"
                )
            lines.append("")

    if asset.business_rules:
        lines.extend([
            "## 4. 实证业务规则",
            "",
            "| 编号 | 类型 | 层级 | 实证级别 | 源码锚点 | 规则描述 |",
            "| :--- | :---: | :---: | :---: | :--- | :--- |",
        ])
        for r in asset.business_rules:
            lines.append(
                f"| `{_cell(r.rule_id)}` | `{_cell(r.rule_type)}` | `{_cell(r.tier)}` | "
                f"`{_cell(r.verification_tier)}` | `{_cell(r.code_anchor)}` | {_cell(r.description)} |"
            )
        lines.append("")

    if asset.test_cases:
        lines.extend([
            "## 5. 端到端测试用例",
            "",
            "| 编号 | 类型 | 标题 | 前置条件 | 操作步骤 | 预期界面/响应 | 预期数据变更 | 关联规则 |",
            "| :--- | :---: | :--- | :--- | :--- | :--- | :--- | :--- |",
        ])
        for tc in asset.test_cases:
            rel = ", ".join(tc.related_rules) if tc.related_rules else "-"
            lines.append(
                f"| `{_cell(tc.case_id)}` | `{_cell(tc.type)}` | {_cell(tc.title)} | {_cell(tc.pre_condition)} | "
                f"{_cell(tc.input_and_steps)} | {_cell(tc.expected_ui)} | {_cell(tc.expected_db)} | {_cell(rel)} |"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_readme_markdown(
    assets: Sequence[FeatureAsset],
    *,
    feature_files: Optional[Dict[str, str]] = None,
    project_name: str = "",
) -> str:
    """Render top-level output_cases/README.md navigation catalog."""
    ordered = sorted(assets, key=lambda a: (a.menu_path.lower(), a.feature_name.lower()))
    total_rules = sum(len(a.business_rules) for a in ordered)
    total_cases = sum(len(a.test_cases) for a in ordered)
    title = f"# {project_name} 需求规格与测试用例总览" if project_name else "# Code2Req 需求规格与测试用例总览"

    lines: List[str] = [
        title,
        "",
        f"- **已交付模块**: `{len(ordered)}` | **实证规则**: `{total_rules}` | **测试用例**: `{total_cases}`",
        "",
        "| 序号 | 功能模块 | 路由/菜单 | 规则数 | 用例数 | 语义实证率 | 文档 |",
        "| ---: | :--- | :--- | ---: | ---: | :---: | :--- |",
    ]
    fmap = feature_files or {}
    for idx, asset in enumerate(ordered, 1):
        key = asset_key(asset)
        rel_md = fmap.get(key) or (asset.metadata or {}).get("feature_file") or f"features/{feature_filename(key, asset.feature_name)}.md"
        ratio = (asset.metadata or {}).get("semantic_verified_ratio")
        ratio_txt = f"{ratio * 100:.1f}%" if isinstance(ratio, (int, float)) else "-"
        lines.append(
            f"| {idx} | {_cell(asset.feature_name)} | `{_cell(asset.menu_path)}` | "
            f"{len(asset.business_rules)} | {len(asset.test_cases)} | `{ratio_txt}` | [查看]({rel_md}) |"
        )
    lines.append("")
    return "\n".join(lines)


def export_test_cases_csv(assets: Sequence[FeatureAsset], csv_path: str | Path) -> str:
    """Atomically export all test cases to UTF-8 BOM CSV for direct Excel import."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([
        "feature_name", "menu_path", "case_id", "type", "title",
        "pre_condition", "input_and_steps", "expected_ui", "expected_db", "related_rules",
    ])
    for asset in sorted(assets, key=lambda a: (a.menu_path.lower(), a.feature_name.lower())):
        for tc in asset.test_cases:
            writer.writerow([
                asset.feature_name,
                asset.menu_path,
                tc.case_id,
                tc.type,
                tc.title,
                tc.pre_condition,
                tc.input_and_steps,
                tc.expected_ui,
                tc.expected_db,
                ", ".join(tc.related_rules),
            ])
    atomic_write_text(csv_path, buf.getvalue(), encoding="utf-8-sig")
    return str(csv_path)
