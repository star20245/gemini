from typing import List
from ..model.entities import FeatureAsset
from ..utils import atomic_write_json


class JsonExporter:
    """JSON 格式资产导出器 (便于对接自动化测试平台、Jira、禅道等，采用线程隔离临时文件+原子替换防损坏)"""

    @staticmethod
    def export_feature(asset: FeatureAsset, output_path: str):
        atomic_write_json(output_path, asset.model_dump())

    @staticmethod
    def export_all(assets: List[FeatureAsset], output_path: str):
        atomic_write_json(output_path, [a.model_dump() for a in assets])
