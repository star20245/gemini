"""Delivery isolation store: features/ vs drafts/ tombstones, content-addressed resume, and run.log."""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from ..substrate.discovery import ClientEntry
from ..substrate.workspace import RepoIndex, atomic_write_json, atomic_write_text
from .render import (
    asset_key,
    export_test_cases_csv,
    feature_filename,
    render_feature_markdown,
    render_readme_markdown,
)
from .schema import GATE_VERSION, CriticReport, FeatureAsset

logger = logging.getLogger(__name__)

_RUN_LOG_LOCK = threading.Lock()
_RUN_LOG_DEPTH = 0
_RUN_LOG_SAVED_LEVEL: Optional[int] = None


def draft_path_for_key(output_dir: str | Path, key: str) -> Path:
    digest = hashlib.sha256((key or "unknown").encode("utf-8")).hexdigest()
    return Path(output_dir) / "drafts" / f"{digest}.json"


class DeliveryRejected(RuntimeError):
    """Raised when an asset fails verification gates and is quarantined into drafts/."""

    def __init__(self, asset: FeatureAsset, reason: str, *, draft_file: str = "") -> None:
        super().__init__(reason)
        self.asset = asset
        self.reason = reason
        self.draft_file = draft_file


class AssetStore:
    """Thread-safe atomic delivery repository with features/ vs drafts/ isolation."""

    def __init__(self, output_dir: str | Path) -> None:
        self.output_dir = Path(output_dir).resolve()
        self._lock = threading.RLock()

    @property
    def features_dir(self) -> Path:
        return self.output_dir / "features"

    @property
    def drafts_dir(self) -> Path:
        return self.output_dir / "drafts"

    @property
    def all_json_path(self) -> Path:
        return self.output_dir / "all_test_cases.json"

    @property
    def csv_path(self) -> Path:
        return self.output_dir / "test_cases_matrix.csv"

    @property
    def readme_path(self) -> Path:
        return self.output_dir / "README.md"

    @property
    def summary_path(self) -> Path:
        return self.output_dir / "run_summary.json"

    @property
    def run_log_path(self) -> Path:
        return self.output_dir / "run.log"

    @staticmethod
    def compute_evidence_hashes(observed_files: Iterable[str], repo_index: RepoIndex) -> Dict[str, str]:
        hashes: Dict[str, str] = {}
        for raw in sorted({(f or "").replace("\\", "/").lstrip("./") for f in observed_files if f}):
            if "/" not in raw and not os.path.isfile(os.path.join(repo_index.root, raw)):
                continue
            digest = repo_index.file_sha12(raw)
            if digest:
                hashes[raw] = digest
        return hashes

    def load_passed_assets(self) -> Dict[str, FeatureAsset]:
        """Load previously committed passing assets from all_test_cases.json (thread-safe)."""
        result: Dict[str, FeatureAsset] = {}
        with self._lock:
            if not self.all_json_path.is_file():
                return result
            try:
                raw = json.loads(self.all_json_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return result
        items = raw if isinstance(raw, list) else (raw.get("features") or raw.get("items") or [] if isinstance(raw, dict) else [])
        for item in items:
            if not isinstance(item, dict):
                continue
            if "metadata" not in item and isinstance(item.get("agent_metadata"), dict):
                item = {**item, "metadata": item["agent_metadata"]}
            try:
                asset = FeatureAsset.model_validate(item)
            except Exception:
                continue
            if (asset.metadata or {}).get("critic_passed") is False:
                continue
            result[asset_key(asset)] = asset
        return result

    def can_resume_entry(
        self,
        entry: ClientEntry,
        existing: Dict[str, FeatureAsset],
        *,
        repo_index: RepoIndex,
        mode: str = "full",
    ) -> Tuple[bool, Optional[FeatureAsset]]:
        """Check strict content-addressed resume preconditions for an entry."""
        key = (entry.route_path or entry.entry_title).strip()
        if draft_path_for_key(self.output_dir, key).is_file():
            return False, None
        asset = existing.get(key)
        if asset is None:
            return False, None
        meta = asset.metadata or {}
        if meta.get("critic_passed") is not True:
            return False, None
        if str(meta.get("critic_gate_version") or "") != GATE_VERSION:
            return False, None
        if mode == "full" and not asset.test_cases:
            return False, None
        rel_md = str(meta.get("feature_file") or "")
        if not rel_md or not (self.output_dir / rel_md).is_file():
            return False, None
        ev_hashes = meta.get("evidence_hashes")
        if not isinstance(ev_hashes, dict) or not ev_hashes:
            return False, None
        for rel_p, stored_sha in ev_hashes.items():
            if not rel_p or not stored_sha or repo_index.file_sha12(rel_p) != stored_sha:
                return False, None
        return True, asset

    def commit_feature(
        self,
        entry: ClientEntry,
        asset: FeatureAsset,
        *,
        evidence_hashes: Optional[Dict[str, str]] = None,
        cumulative: Optional[Dict[str, FeatureAsset]] = None,
    ) -> Path:
        """Atomically persist a verified FeatureAsset to features/ and remove any old draft tombstone."""
        key = (entry.route_path or asset.menu_path or entry.entry_title).strip()
        slug = feature_filename(key, asset.feature_name or entry.entry_title)
        rel_md = f"features/{slug}.md"
        md_path = self.features_dir / f"{slug}.md"
        json_path = self.features_dir / f"{slug}.json"
        tombstone = draft_path_for_key(self.output_dir, key)

        with self._lock:
            asset.metadata = dict(asset.metadata or {})
            asset.metadata["feature_file"] = rel_md
            if evidence_hashes is not None:
                asset.metadata["evidence_hashes"] = dict(evidence_hashes)

            atomic_write_text(md_path, render_feature_markdown(asset))
            atomic_write_json(json_path, asset.model_dump())

            if tombstone.is_file():
                try:
                    tombstone.unlink()
                except OSError:
                    pass
            if cumulative is not None:
                cumulative[key] = asset
        return md_path

    def quarantine_draft(
        self,
        entry: ClientEntry,
        asset: Optional[FeatureAsset],
        report: CriticReport,
        *,
        reason: str = "",
        cumulative: Optional[Dict[str, FeatureAsset]] = None,
    ) -> Path:
        """Quarantine a failed asset into drafts/<sha256>.json and retract any stale passed exports."""
        key = (entry.route_path or (asset.menu_path if asset else "") or entry.entry_title).strip()
        draft_obj = asset.model_copy(deep=True) if asset is not None else FeatureAsset(
            feature_name=entry.entry_title,
            menu_path=entry.route_path or entry.entry_title,
        )
        draft_obj.metadata = dict(draft_obj.metadata or {})
        draft_obj.metadata["critic_passed"] = False
        draft_obj.metadata["critic_gate_version"] = report.gate_version
        draft_obj.metadata["critic_issues"] = list(report.issues)
        draft_obj.metadata["critic_warnings"] = list(report.warnings)
        draft_obj.metadata["delivery_rejection"] = reason or (report.issues[0] if report.issues else "未通过门禁校验")

        draft_p = draft_path_for_key(self.output_dir, key)
        slug = feature_filename(key, draft_obj.feature_name or entry.entry_title)
        digest6 = hashlib.sha256(key.encode("utf-8")).hexdigest()[:6]

        with self._lock:
            atomic_write_json(draft_p, draft_obj.model_dump())
            stale_paths: List[Path] = [
                self.features_dir / f"{slug}.md",
                self.features_dir / f"{slug}.json",
            ]
            if self.features_dir.is_dir():
                for ext in (".md", ".json"):
                    stale_paths.extend(self.features_dir.glob(f"*_{digest6}{ext}"))
            if cumulative is not None and key in cumulative:
                old_rel = str((cumulative[key].metadata or {}).get("feature_file") or "")
                if old_rel:
                    old_md = self.output_dir / old_rel
                    stale_paths.extend([old_md, old_md.with_suffix(".json")])
                cumulative.pop(key, None)
            seen_sp: set[Path] = set()
            for sp in stale_paths:
                if sp in seen_sp:
                    continue
                seen_sp.add(sp)
                if sp.is_file():
                    try:
                        sp.unlink()
                    except OSError:
                        pass
        return draft_p

    def export_bundle(
        self,
        assets: Sequence[FeatureAsset],
        *,
        project_name: str = "",
    ) -> Dict[str, str]:
        """Atomically render features/*.md, README.md, all_test_cases.json, and test_cases_matrix.csv."""
        passed = [a for a in assets if (a.metadata or {}).get("critic_passed") is not False]
        ordered = sorted(passed, key=lambda a: (a.menu_path.lower(), a.feature_name.lower()))
        feature_files: Dict[str, str] = {}

        with self._lock:
            self.features_dir.mkdir(parents=True, exist_ok=True)
            for asset in ordered:
                key = asset_key(asset)
                slug = feature_filename(key, asset.feature_name)
                rel_md = f"features/{slug}.md"
                asset.metadata = dict(asset.metadata or {})
                asset.metadata["feature_file"] = rel_md
                feature_files[key] = rel_md
                atomic_write_text(self.features_dir / f"{slug}.md", render_feature_markdown(asset))
                atomic_write_json(self.features_dir / f"{slug}.json", asset.model_dump())

            atomic_write_text(
                self.readme_path,
                render_readme_markdown(ordered, feature_files=feature_files, project_name=project_name),
            )
            atomic_write_json(self.all_json_path, [a.model_dump() for a in ordered])
            export_test_cases_csv(ordered, self.csv_path)

        return {
            "readme": str(self.readme_path),
            "all_json": str(self.all_json_path),
            "csv": str(self.csv_path),
        }

    def export_from_disk(self, *, project_name: str = "") -> List[FeatureAsset]:
        """0-LLM refresh of all delivery artifacts from existing all_test_cases.json."""
        assets = list(self.load_passed_assets().values())
        self.export_bundle(assets, project_name=project_name)
        return assets

    def write_run_summary(self, summary: Dict[str, Any]) -> Path:
        with self._lock:
            atomic_write_json(self.summary_path, summary)
        return self.summary_path

    @contextlib.contextmanager
    def open_run_log(self, *, resume: bool = False) -> Iterator[Path]:
        """Attach run.log handler to the `code2req` logger (append with marker on resume, thread-safe)."""
        global _RUN_LOG_DEPTH, _RUN_LOG_SAVED_LEVEL
        pkg_logger = logging.getLogger("code2req")
        handler: Optional[logging.FileHandler] = None
        acquired_depth = False
        try:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            handler = logging.FileHandler(self.run_log_path, mode="a" if resume else "w", encoding="utf-8")
            handler.setLevel(logging.INFO)
            handler.setFormatter(logging.Formatter(
                fmt="%(asctime)s [%(levelname)s] %(message)s",
                datefmt="%H:%M:%S",
            ))
            with _RUN_LOG_LOCK:
                if _RUN_LOG_DEPTH == 0 and pkg_logger.getEffectiveLevel() > logging.INFO:
                    _RUN_LOG_SAVED_LEVEL = pkg_logger.level
                    pkg_logger.setLevel(logging.INFO)
                _RUN_LOG_DEPTH += 1
                acquired_depth = True
                pkg_logger.addHandler(handler)
            if resume:
                logger.info("[Store] --- RESUME RUN ---")
        except OSError as exc:
            logger.warning("[Store] 创建 run.log 失败: %s", exc)
            handler = None

        try:
            yield self.run_log_path
        finally:
            if handler is not None:
                with _RUN_LOG_LOCK:
                    pkg_logger.removeHandler(handler)
                    if acquired_depth:
                        _RUN_LOG_DEPTH = max(0, _RUN_LOG_DEPTH - 1)
                        if _RUN_LOG_DEPTH == 0 and _RUN_LOG_SAVED_LEVEL is not None:
                            pkg_logger.setLevel(_RUN_LOG_SAVED_LEVEL)
                            _RUN_LOG_SAVED_LEVEL = None
                try:
                    handler.close()
                except Exception:
                    pass
