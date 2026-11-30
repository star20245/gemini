import json
import logging
import os
import re
import threading
from typing import Dict, List, Optional

from ..client.base import ClientEntry, IClientAdapter, ProjectBaseline
from ..knowledge import BaselineDistiller, DictCatalog
from ..model.entities import FeatureAsset
from .csv_exporter import CsvExporter
from .json_exporter import JsonExporter
from .markdown_exporter import MarkdownExporter

logger = logging.getLogger(__name__)


class AssetRepository:
    """
    交付资产持久化与汇总仓储：
    负责断点恢复加载、唯一文件名分配、O(1) 单页增量落盘、收尾汇总导出及纯离线重导出。
    """

    def __init__(self, output_dir: str, dict_catalog: DictCatalog):
        self.output_dir = os.path.abspath(output_dir)
        self.dict_catalog = dict_catalog
        self._lock = threading.Lock()

    @property
    def feature_dir(self) -> str:
        return os.path.join(self.output_dir, "features")

    @property
    def catalog_path(self) -> str:
        return os.path.join(self.output_dir, "README.md")

    @property
    def all_json_path(self) -> str:
        return os.path.join(self.output_dir, "all_test_cases.json")

    @property
    def csv_path(self) -> str:
        return os.path.join(self.output_dir, "test_cases_matrix.csv")

    @property
    def data_dict_path(self) -> str:
        return os.path.join(self.output_dir, "DATA_DICTIONARY.md")

    @property
    def global_baseline_path(self) -> str:
        return os.path.join(self.output_dir, "GLOBAL_BASELINE.md")

    @staticmethod
    def safe_filename(entry_title: str) -> str:
        safe_name = "".join([c if c.isalnum() or c in ("-", "_") else "_" for c in entry_title]).strip("_")
        return "_".join(filter(None, safe_name.split("_"))) or "feature"

    @staticmethod
    def sanitize_template_url_noise(text: str) -> str:
        """清洗历史资产中可能残留的模板字符串截断 URL 噪音"""
        if not text or "${" not in text:
            return text
        return re.sub(r'\$\{[^;}\s]*\}?', '{param}', text)

    @classmethod
    def allocate_unique_feature_file(
        cls,
        title: str,
        route_path: str,
        entry_id: str,
        used_files: set,
    ) -> str:
        """为功能单页分配全局唯一的 features/*.md 相对路径，支持多级路径段与序号兜底防覆盖"""
        base = cls.safe_filename(title)
        cand = f"features/{base}.md"
        if cand not in used_files:
            used_files.add(cand)
            return cand

        segs = [cls.safe_filename(s) for s in (route_path or "").strip("/").split("/") if s and s.strip()]
        if segs:
            for k in (1, 2):
                suffix = "_".join(segs[-k:])
                if suffix and suffix.lower() not in base.lower():
                    cand2 = f"features/{base}_{suffix}.md"
                    if cand2 not in used_files:
                        used_files.add(cand2)
                        return cand2

        eid_safe = cls.safe_filename(entry_id)
        if eid_safe and eid_safe.lower() not in base.lower():
            cand3 = f"features/{base}_{eid_safe}.md"
            if cand3 not in used_files:
                used_files.add(cand3)
                return cand3

        idx = 2
        while True:
            cand_n = f"features/{base}_{idx}.md"
            if cand_n not in used_files:
                used_files.add(cand_n)
                return cand_n
            idx += 1

    def load_cumulative_assets(self) -> Dict[str, FeatureAsset]:
        cumulative_dict: Dict[str, FeatureAsset] = {}
        all_mtime = os.path.getmtime(self.all_json_path) if os.path.exists(self.all_json_path) else -1.0
        if os.path.exists(self.all_json_path):
            try:
                with open(self.all_json_path, "r", encoding="utf-8") as f:
                    old_list = json.load(f)
                for item in old_list:
                    asset_obj = FeatureAsset.model_validate(item)
                    key = asset_obj.menu_path or asset_obj.feature_name
                    cumulative_dict[key] = asset_obj
            except Exception as e:
                logger.warning("[AssetRepository] 读取历史用例总表失败: %s", e)

        if os.path.isdir(self.feature_dir):
            for fname in sorted(os.listdir(self.feature_dir)):
                if not fname.endswith(".json"):
                    continue
                fpath = os.path.join(self.feature_dir, fname)
                try:
                    fmtime = os.path.getmtime(fpath)
                    with open(fpath, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                    asset_obj = FeatureAsset.model_validate(raw)
                    key = asset_obj.menu_path or asset_obj.feature_name
                    if not (asset_obj.agent_metadata or {}).get("feature_file"):
                        asset_obj.agent_metadata["feature_file"] = f"features/{fname[:-5]}.md"
                    if key not in cumulative_dict or fmtime > all_mtime:
                        cumulative_dict[key] = asset_obj
                except Exception:
                    continue
        return cumulative_dict

    def persist_incremental(
        self,
        entry: ClientEntry,
        asset: FeatureAsset,
        cumulative_dict: Dict[str, FeatureAsset],
    ) -> None:
        """O(1) 单页增量落盘：仅持久化当前模块单页 Markdown/JSON"""
        with self._lock:
            key = asset.menu_path or asset.feature_name
            used_files = {
                (other_a.agent_metadata or {}).get("feature_file")
                for other_k, other_a in cumulative_dict.items()
                if other_k != key and (other_a.agent_metadata or {}).get("feature_file")
            }
            prev_self_file = (cumulative_dict.get(key).agent_metadata or {}).get("feature_file") if key in cumulative_dict else None
            if prev_self_file and prev_self_file not in used_files:
                cand_rel = prev_self_file
            else:
                cand_rel = self.allocate_unique_feature_file(
                    entry.entry_title, entry.route_path, entry.entry_id, used_files
                )

            md_path = os.path.join(self.output_dir, cand_rel.replace("/", os.sep))
            json_path = md_path[:-3] + ".json" if md_path.endswith(".md") else md_path + ".json"
            asset.agent_metadata["feature_file"] = cand_rel
            cumulative_dict[key] = asset

            MarkdownExporter.export_feature(asset, md_path, dict_catalog=self.dict_catalog)
            JsonExporter.export_feature(asset, json_path)

    def export_summary_bundle(
        self,
        cumulative_dict: Dict[str, FeatureAsset],
        project_baseline: Optional[ProjectBaseline] = None,
    ) -> None:
        """批量任务收尾一次性导出全部汇总产物，并仅刷新 section_no 发生变化的单页文件"""
        if not cumulative_dict:
            return
        all_assets_final = list(cumulative_dict.values())
        prev_sections = {id(a): a.section_no for a in all_assets_final}
        self.dict_catalog.assign_section_numbers(all_assets_final)

        for a in all_assets_final:
            rel_f = (a.agent_metadata or {}).get("feature_file")
            if not rel_f:
                continue
            abs_md = os.path.join(self.output_dir, rel_f.replace("/", os.sep))
            abs_json = abs_md[:-3] + ".json" if abs_md.endswith(".md") else abs_md + ".json"
            if a.section_no != prev_sections.get(id(a)) or not os.path.isfile(abs_md) or not os.path.isfile(abs_json):
                MarkdownExporter.export_feature(a, abs_md, dict_catalog=self.dict_catalog)
                JsonExporter.export_feature(a, abs_json)

        MarkdownExporter.export_summary_catalog(
            all_assets_final, self.catalog_path, dict_catalog=self.dict_catalog, project_baseline=project_baseline
        )
        JsonExporter.export_all(all_assets_final, self.all_json_path)
        CsvExporter.export_test_cases(all_assets_final, self.csv_path)
        MarkdownExporter.export_data_dictionary(all_assets_final, self.dict_catalog, self.data_dict_path)

    def reexport_all(
        self,
        project_root: str,
        client_root: str,
        client_adapter: IClientAdapter,
        dialect_profile: Optional[object] = None,
    ) -> List[FeatureAsset]:
        """纯离线重新导出：不调用大模型，基于最新菜单树/字典/模板刷新全部文档与统一导航"""
        cumulative_dict = self.load_cumulative_assets()
        if not cumulative_dict:
            logger.warning("[Export] 未在 %s 找到已生成的资产，请先执行 build 或 all。", self.all_json_path)
            return []

        path_to_rel_md: Dict[str, str] = {}
        if os.path.isdir(self.feature_dir):
            for fname in sorted(os.listdir(self.feature_dir)):
                if not fname.endswith(".json"):
                    continue
                try:
                    with open(os.path.join(self.feature_dir, fname), "r", encoding="utf-8") as f:
                        obj = json.load(f)
                    mp = obj.get("menu_path", "")
                    if mp:
                        path_to_rel_md[mp] = f"features/{fname[:-5]}.md"
                except Exception:
                    continue

        all_assets = list(cumulative_dict.values())
        self.dict_catalog.assign_section_numbers(all_assets)
        used_files: set = set()
        for a in all_assets:
            mcode = str((a.agent_metadata or {}).get("menu_code", "") or "")
            bc = self.dict_catalog.resolve_menu_breadcrumb(a.menu_path, menu_code=mcode, entry_title=a.feature_name)
            if bc:
                a.menu_breadcrumb = bc
            a.api_endpoint = self.sanitize_template_url_noise(a.api_endpoint)
            for c in a.api_contracts:
                c.endpoint = self.sanitize_template_url_noise(c.endpoint)
            rel_md = path_to_rel_md.get(a.menu_path) or a.agent_metadata.get("feature_file")
            if rel_md and rel_md not in used_files:
                used_files.add(rel_md)
            else:
                rel_md = self.allocate_unique_feature_file(a.feature_name, a.menu_path, a.menu_path, used_files)
            a.agent_metadata["feature_file"] = rel_md

        os.makedirs(self.feature_dir, exist_ok=True)
        for a in all_assets:
            rel_md = a.agent_metadata["feature_file"]
            abs_md = os.path.join(self.output_dir, rel_md)
            abs_json = abs_md[:-3] + ".json" if abs_md.endswith(".md") else abs_md + ".json"
            MarkdownExporter.export_feature(a, abs_md, dict_catalog=self.dict_catalog)
            JsonExporter.export_feature(a, abs_json)

        baseline = BaselineDistiller.build_or_load(
            project_root=project_root,
            client_root=client_root,
            adapter=client_adapter,
            model_provider=None,
            use_llm=False,
            dialect_profile=dialect_profile,
        )
        if not baseline.is_empty() or self.dict_catalog.runtime_configs or self.dict_catalog.workflows:
            MarkdownExporter.export_global_baseline(baseline, self.dict_catalog, self.global_baseline_path)

        MarkdownExporter.export_summary_catalog(
            all_assets, self.catalog_path, dict_catalog=self.dict_catalog, project_baseline=baseline
        )
        JsonExporter.export_all(all_assets, self.all_json_path)
        CsvExporter.export_test_cases(all_assets, self.csv_path)
        MarkdownExporter.export_data_dictionary(all_assets, self.dict_catalog, self.data_dict_path)

        logger.info("[Export] 纯离线重导出完成：共刷新 %s 份单页文档与统一导航 -> %s", len(all_assets), self.catalog_path)
        return all_assets
