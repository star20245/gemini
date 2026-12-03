import collections
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..exporter.repository import rejection_draft_path
from ..graph.models import BackendSlice
from ..repo_index import RepoIndex

_XML_VENDOR_RE = re.compile(r"_([a-z0-9]{2,12})\.xml$", re.I)
_KNOWN_VENDORS = frozenset({"mysql", "oracle", "pg", "postgres", "postgresql", "dm", "kingbase", "mssql", "sqlserver", "sqlite", "gauss", "tidb", "db2"})
_CTRL_RE = re.compile(r"controller\.(?:java|kt|cs|py|go|ts|js)$", re.I)
_SKIP_XML = ("pom.xml", "logback", "log4j", "mybatis-config", "web.xml", "spring", "checkstyle")


def count_backend_controller_files(project_root: str, repo_index: Optional[RepoIndex] = None) -> int:
    if not project_root or not os.path.isdir(project_root):
        return 0
    idx = repo_index or RepoIndex(project_root)
    return sum(1 for f in idx.all_files() if _CTRL_RE.search(f.name_lower))


def scan_xml_mapper_stats(project_root: str, repo_index: Optional[RepoIndex] = None) -> Dict[str, Any]:
    if not project_root or not os.path.isdir(project_root):
        return {"xml_count": 0, "vendor_suffixes": []}
    idx = repo_index or RepoIndex(project_root)
    xml_count = 0
    vendors = collections.Counter()
    for f in idx.all_files(exts=(".xml",)):
        low = f.name_lower
        if any(k in low for k in _SKIP_XML):
            continue
        xml_count += 1
        if (vm := _XML_VENDOR_RE.search(low)) and vm.group(1) in _KNOWN_VENDORS:
            vendors[f"_{vm.group(1)}"] += 1
    return {"xml_count": xml_count, "vendor_suffixes": [k for k, _ in vendors.most_common(5)]}


def evaluate_controller_survival(slices: List[BackendSlice], formatted_prompt_text: str) -> Tuple[bool, bool]:
    headers = [
        f"#### `{it.name}` ({it.file_path}:{it.start_line}-{it.end_line})"
        for s in slices if s.matched
        for it in s.call_tree
        if it.code_snippet and not (it.file_path.endswith(".xml") or it.kind in ("xml_mapper", "sql_mapper")) and it.depth <= 1
    ]
    return (False, True) if not headers else (True, any(h in formatted_prompt_text for h in headers))


def _telemetry_assets(path: Path) -> Tuple[List[dict], int]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = []
    if isinstance(data, dict):
        data = data.get("features") or data.get("assets") or []
    items = [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []
    if path.name != "all_test_cases.json":
        return items, 0
    drafts = {}
    for cand in (path.parent / "drafts").glob("*.json"):
        try:
            item = json.loads(cand.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(item, dict):
            key, meta = item.get("menu_path") or item.get("feature_name"), item.get("agent_metadata")
            if isinstance(key, str) and key and isinstance(meta, dict) and meta.get("critic_passed") is False and cand == rejection_draft_path(path.parent, key):
                drafts[key] = item
    if drafts:
        items = [it for it in items if (it.get("menu_path") or it.get("feature_name")) not in drafts]
        items.extend(drafts.values())
    return items, len(drafts)


def analyze_post_generation_telemetry(assets_json_path: str) -> Dict[str, Any]:
    res: Dict[str, Any] = {
        "total_assets": 0, "pending_drafts": 0, "critic_evaluated_count": 0, "critic_failed_count": 0,
        "critic_rejection_rate": 0.0, "avg_tool_calls": 0.0, "avg_steps_taken": 0.0, "hotspots": [], "rejection_reasons": [],
    }
    if not assets_json_path:
        return res
    assets, res["pending_drafts"] = _telemetry_assets(Path(assets_json_path))
    if not assets:
        return res
    res["total_assets"] = len(assets)
    f_cnt, r_cnt = collections.Counter(), collections.Counter()
    tc_sum = steps_sum = steps_cnt = c_fail = 0
    for item in assets:
        meta = item.get("agent_metadata") or {}
        if isinstance(meta.get("critic_passed"), bool):
            res["critic_evaluated_count"] += 1
        if meta.get("critic_passed") is False:
            c_fail += 1
        if meta.get("steps_taken") is not None:
            steps_sum += int(meta.get("steps_taken") or 0)
            steps_cnt += 1
        raw_tc = meta.get("tool_calls")
        tc_n = int(meta["tool_calls_count"]) if meta.get("tool_calls_count") is not None else (len(raw_tc) if isinstance(raw_tc, list) else 0)
        tc_sum += tc_n
        if tc_n > 0:
            per_f = set()
            qlist = meta.get("tool_queried_files")
            if isinstance(qlist, list):
                per_f.update(qf.replace("\\", "/") for qf in qlist if isinstance(qf, str) and qf.strip())
            elif isinstance(raw_tc, list):
                for tce in raw_tc:
                    for fm in re.finditer(r"['\"](?:file_path|file)['\"]\s*:\s*['\"]([^'\"]+)['\"]", str(tce)):
                        per_f.add(fm.group(1).replace("\\", "/"))
            for fp in per_f:
                f_cnt[fp] += 1
        for msg in (*(meta.get("critic_warnings") or ()), *(meta.get("critic_issues") or ())):
            if isinstance(msg, str) and msg.strip():
                r_cnt[msg[:80]] += 1
    res["critic_failed_count"] = c_fail
    if res["critic_evaluated_count"]:
        res["critic_rejection_rate"] = round(c_fail / res["critic_evaluated_count"], 4)
    res["avg_tool_calls"] = round(tc_sum / len(assets), 2)
    res["avg_steps_taken"] = round(steps_sum / steps_cnt, 2) if steps_cnt else 0.0
    res["hotspots"] = [{"file": fp, "queried_entries": cnt} for fp, cnt in f_cnt.most_common(10) if cnt >= 3]
    res["rejection_reasons"] = [{"reason": r, "count": cnt} for r, cnt in r_cnt.most_common(8)]
    return res
