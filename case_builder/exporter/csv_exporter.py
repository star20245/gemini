import os
import csv
from typing import List
from ..model.entities import FeatureAsset


class CsvExporter:
    """Excel/CSV 测试用例矩阵导出器"""

    @staticmethod
    def export_test_cases(assets: List[FeatureAsset], output_path: str):
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        # 使用 utf-8-sig 以便 Excel 完美打开不乱码
        with open(output_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow([
                "功能名称",
                "菜单路径",
                "接口端点",
                "用例编号",
                "用例类型",
                "关联规则",
                "用例标题",
                "前置条件",
                "测试步骤与输入",
                "前端预期表现",
                "后端数据预期",
                "源码锚点命中率"
            ])

            for asset in assets:
                score = (asset.agent_metadata or {}).get("grounding_score", "")
                for tc in asset.test_cases:
                    writer.writerow([
                        asset.feature_name,
                        asset.menu_path,
                        asset.api_endpoint,
                        tc.case_id,
                        tc.type,
                        ", ".join(tc.related_rules),
                        tc.title,
                        tc.pre_condition,
                        tc.input_and_steps,
                        tc.expected_ui,
                        tc.expected_db,
                        score
                    ])
