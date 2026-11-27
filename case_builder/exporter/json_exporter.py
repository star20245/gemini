import os
import json
import threading
from typing import List, Dict, Any
from ..model.entities import FeatureAsset


class JsonExporter:
    """JSON 格式资产导出器 (便于对接自动化测试平台、Jira、禅道等，采用线程隔离临时文件+原子替换防损坏)"""

    @staticmethod
    def _atomic_dump(obj: Any, output_path: str):
        abs_path = os.path.abspath(output_path)
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        tmp_path = f"{abs_path}.tmp.{os.getpid()}.{threading.get_ident()}"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, abs_path)

    @staticmethod
    def export_feature(asset: FeatureAsset, output_path: str):
        JsonExporter._atomic_dump(asset.model_dump(), output_path)

    @staticmethod
    def export_all(assets: List[FeatureAsset], output_path: str):
        payload = [a.model_dump() for a in assets]
        JsonExporter._atomic_dump(payload, output_path)
