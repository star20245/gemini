import os
import json
from typing import List, Dict, Any
from ..model.entities import FeatureAsset


class JsonExporter:
    """JSON 格式资产导出器 (便于对接自动化测试平台、Jira、禅道等)"""

    @staticmethod
    def export_feature(asset: FeatureAsset, output_path: str):
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(asset.model_dump(), f, ensure_ascii=False, indent=2)

    @staticmethod
    def export_all(assets: List[FeatureAsset], output_path: str):
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        payload = [a.model_dump() for a in assets]
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
