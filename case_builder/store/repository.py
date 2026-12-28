"""AssetRepository: O(1) incremental persistence, drafts/ rejection isolation, and offline re-export."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from pathlib import Path
from typing import Dict, List, Optional

from ..context.catalog import DictCatalog
from ..entities import FeatureAsset, FeatureFactIR
from ..utils import atomic_write_json
from .exporters import CsvExporter, JsonExporter, MarkdownExporter

logger = logging.getLogger(__name__)


def rejection_draft_path(output_dir: str | Path, key: str) -> Path:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return Path(output_dir, "drafts", f"{digest}.json")


class DeliveryRejected(Exception):
    def __init__(self, asset: FeatureAsset, draft_file: str, reason: str):
        super().__init__(reason)
        self.asset = asset
        self.draft_file = draft_file


class AssetRepository:
    def __init__(self, output_dir: str, dict_catalog: DictCatalog) -> None:
        self.output_dir = os.path.abspath(output_dir)
        self.dict_catalog = dict_catalog
        self._lock = threading.Lock()

    @property
    def feature_dir(self) -> str:
        return os.path.join(self.output_dir, "features")

    @property
    def ir_dir(self) -> str:
        return os.path.join(self.output_dir, "ir")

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

    @staticmethod
    def safe_filename(title: str) -> str:
        safe = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in (title or "")).strip("_")
        return "_".join(filter(None, safe.split("_"))) or "feature"

    @classmethod
    def allocate_unique_feature_file(cls, title: str, route_path: str, used_files: set) -> str:
        base = cls.safe_filename(title)
        cand = f"features/{base}.md"
        if cand not in used_files:
            used_files.add(cand)
            return cand
        segs = [cls.safe_filename(s) for s in (route_path or "").strip("/").split("/") if s.strip()]
        for k in (1, 2):
            if segs:
                suf = "_".join(segs[-k:])
                if suf and suf.lower() not in base.lower():
                    c2 = f"features/{base}_{suf}.md"
                    if c2 not in used_files:
                        used_files.add(c2)
                        return c2
        idx = 2
        while True:
            cn = f"features/{base}_{idx}.md"
            if cn not in used_files:
                used_files.add(cn)
                return cn
            idx += 1

    def _withdraw_feature(self, rel_file: Optional[str], key: str) -> None:
        if not rel_file:
            return
        md = Path(self.output_dir, rel_file)
        if md.parent.resolve() != Path(self.feature_dir).resolve() or md.suffix != ".md":
            return
        data = md.with_suffix(".json")
        if data.is_file():
            try:
                obj = json.loads(data.read_text(encoding="utf-8"))
                if (obj.get("menu_path") or obj.get("feature_name")) != key:
                    return
            except Exception:
                return
        md.unlink(missing_ok=True)
        data.unlink(missing_ok=True)

    def _save_rejection(self, key: str, asset: FeatureAsset) -> DeliveryRejected:
        meta = asset.agent_metadata
        reasons = meta.get("critic_issues") or []
        reason = "、".join(str(s) for s in reasons) if isinstance(reasons, list) else str(reasons)
        reason = reason or "未通过 Critic 实证门禁"
        meta["critic_passed"] = False
        meta["critic_issues"] = list(reasons) if reasons else [reason]
        meta["delivery_rejection"] = reason
        meta.pop("feature_file", None)
        path = rejection_draft_path(self.output_dir, key)
        JsonExporter.export_feature(asset, str(path))
        return DeliveryRejected(asset, path.relative_to(self.output_dir).as_posix(), reason)

    def load_cumulative_assets(self) -> Dict[str, FeatureAsset]:
        cumulative: Dict[str, FeatureAsset] = {}
        page_files: Dict[str, List[str]] = {}
        latest_mtime: Dict[str, float] = {}
        failed_files = []
        all_mtime = os.path.getmtime(self.all_json_path) if os.path.isfile(self.all_json_path) else -1.0

        if os.path.isfile(self.all_json_path):
            try:
                for item in json.loads(Path(self.all_json_path).read_text(encoding="utf-8")):
                    asset = FeatureAsset.model_validate(item)
                    key = asset.menu_path or asset.feature_name
                    cumulative[key] = asset
                    latest_mtime[key] = all_mtime
            except Exception as exc:
                logger.warning("[Repository] 读取历史总表失败: %s", exc)

        if os.path.isdir(self.feature_dir):
            for fname in sorted(os.listdir(self.feature_dir)):
                if not fname.endswith(".json"):
                    continue
                fpath = os.path.join(self.feature_dir, fname)
                try:
                    fmtime = os.path.getmtime(fpath)
                    asset = FeatureAsset.model_validate(json.loads(Path(fpath).read_text(encoding="utf-8")))
                    key = asset.menu_path or asset.feature_name
                    rel_md = f"features/{fname[:-5]}.md"
                    page_files.setdefault(key, []).append(rel_md)
                    if asset.agent_metadata.get("critic_passed") is False:
                        failed_files.append((rel_md, key))
                    asset.agent_metadata["feature_file"] = rel_md
                    if fmtime >= latest_mtime.get(key, -1.0):
                        cumulative[key] = asset
                        latest_mtime[key] = fmtime
                except Exception:
                    continue

        for key, asset in list(cumulative.items()):
            blocked = rejection_draft_path(self.output_dir, key).is_file()
            if blocked or asset.agent_metadata.get("critic_passed") is False:
                rel = asset.agent_metadata.get("feature_file")
                if not blocked:
                    self._save_rejection(key, asset)
                for rel_md in page_files.get(key, []):
                    self._withdraw_feature(rel_md, key)
                self._withdraw_feature(rel, key)
                del cumulative[key]
        for rel_md, key in failed_files:
            self._withdraw_feature(rel_md, key)
        return cumulative

    def persist_fact_ir(self, fact_ir: FeatureFactIR) -> str:
        """Atomically persist verified intermediate FeatureFactIR under `{output_dir}/ir/{feature_id}.fact.json`."""
        with self._lock:
            os.makedirs(self.ir_dir, exist_ok=True)
            rel_ir = f"ir/{self.safe_filename(fact_ir.feature_id or fact_ir.feature_name)}.fact.json"
            abs_ir = os.path.join(self.output_dir, rel_ir.replace("/", os.sep))
            atomic_write_json(abs_ir, fact_ir.model_dump(mode="json"))
            return rel_ir

    def persist_incremental(self, asset: FeatureAsset, cumulative: Dict[str, FeatureAsset]) -> None:
        with self._lock:
            key = asset.menu_path or asset.feature_name
            used_files = {
                (oa.agent_metadata or {}).get("feature_file")
                for ok, oa in cumulative.items()
                if ok != key and (oa.agent_metadata or {}).get("feature_file")
            }
            prev_self = (cumulative[key].agent_metadata or {}).get("feature_file") if key in cumulative else None
            if asset.agent_metadata.get("critic_passed") is not True:
                err = self._save_rejection(key, asset)
                self._withdraw_feature(prev_self, key)
                cumulative.pop(key, None)
                raise err

            rel_md = prev_self if (prev_self and prev_self not in used_files) else self.allocate_unique_feature_file(
                asset.feature_name, asset.menu_path, used_files
            )
            asset.agent_metadata["feature_file"] = rel_md
            os.makedirs(self.feature_dir, exist_ok=True)
            md_abs = os.path.join(self.output_dir, rel_md.replace("/", os.sep))
            json_abs = os.path.splitext(md_abs)[0] + ".json"
            MarkdownExporter.export_feature(asset, md_abs, dict_catalog=self.dict_catalog)
            JsonExporter.export_feature(asset, json_abs)
            rejection_draft_path(self.output_dir, key).unlink(missing_ok=True)
            cumulative[key] = asset

    def export_summary_bundle(self, cumulative: Dict[str, FeatureAsset]) -> None:
        os.makedirs(self.output_dir, exist_ok=True)
        assets = list(cumulative.values())
        JsonExporter.export_all(assets, self.all_json_path)
        CsvExporter.export_test_cases(assets, self.csv_path)
        MarkdownExporter.export_catalog(assets, self.catalog_path)
        if self.dict_catalog.dictionaries:
            MarkdownExporter.export_data_dictionary(self.dict_catalog, self.data_dict_path)

    def reexport_all(self) -> List[FeatureAsset]:
        cumulative = self.load_cumulative_assets()
        os.makedirs(self.feature_dir, exist_ok=True)
        used: set = set()
        for key, asset in cumulative.items():
            rel_md = (asset.agent_metadata or {}).get("feature_file")
            if not rel_md or rel_md in used:
                rel_md = self.allocate_unique_feature_file(asset.feature_name, asset.menu_path, used)
                asset.agent_metadata["feature_file"] = rel_md
            else:
                used.add(rel_md)
            md_abs = os.path.join(self.output_dir, rel_md.replace("/", os.sep))
            MarkdownExporter.export_feature(asset, md_abs, dict_catalog=self.dict_catalog)
            JsonExporter.export_feature(asset, os.path.splitext(md_abs)[0] + ".json")
        self.export_summary_bundle(cumulative)
        return list(cumulative.values())
