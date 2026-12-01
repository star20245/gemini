import collections
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

from ..graph.graph_slicer import BackendSlice
from ..exporter.repository import rejection_draft_path

_SKIP_DIRS = frozenset({
    "node_modules", ".git", ".codegraph", "target", "build", "dist",
    "__pycache__", ".venv", "venv", ".idea", ".vscode", "output_cases",
})

_XML_VENDOR_RE = re.compile(r"_([a-z0-9]{2,12})\.xml$", re.IGNORECASE)
_KNOWN_VENDORS = frozenset({
    "mysql", "oracle", "pg", "postgres", "postgresql", "dm", "kingbase",
    "mssql", "sqlserver", "sqlite", "gauss", "tidb", "db2",
})


def count_backend_controller_files(project_root: str) -> int:
    """统计项目内的后端 Controller 文件数（用于 INV-02 索引陈旧度判定）"""
    if not project_root or not os.path.isdir(project_root):
        return 0
    cnt = 0
    ctrl_re = re.compile(r"controller\.(?:java|kt|cs|py|go|ts|js)$", re.IGNORECASE)
    for root, dirs, files in os.walk(project_root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
        for fname in files:
            if ctrl_re.search(fname):
                cnt += 1
    return cnt


def scan_xml_mapper_stats(project_root: str) -> Dict[str, Any]:
    """扫描项目中的 MyBatis XML 文件数量及厂商后缀分布（辅助 INV-03 诊断）"""
    if not project_root or not os.path.isdir(project_root):
        return {"xml_count": 0, "vendor_suffixes": []}
    xml_count = 0
    vendors = collections.Counter()
    for root, dirs, files in os.walk(project_root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
        for fname in files:
            if not fname.lower().endswith(".xml"):
                continue
            low = fname.lower()
            if any(k in low for k in ("pom.xml", "logback", "log4j", "mybatis-config", "web.xml", "spring", "checkstyle")):
                continue
            xml_count += 1
            vm = _XML_VENDOR_RE.search(low)
            if vm and vm.group(1) in _KNOWN_VENDORS:
                vendors[f"_{vm.group(1)}"] += 1
    return {
        "xml_count": xml_count,
        "vendor_suffixes": [k for k, _ in vendors.most_common(5)],
    }


def evaluate_controller_survival(slices: List[BackendSlice], formatted_prompt_text: str) -> Tuple[bool, bool]:
    """
    判定当前入口是否存在 depth<=1 的后端非 XML 源码切片，以及在最终 Prompt 裁剪后是否至少保留了 1 段。
    返回 (has_core_backend_code, survived_in_prompt)。
    """
    core_headers: List[str] = []
    for s in slices:
        if not s.matched:
            continue
        for item in s.call_tree:
            if not item.code_snippet:
                continue
            is_xml = item.file_path.endswith(".xml") or item.kind in ("xml_mapper", "sql_mapper")
            if not is_xml and item.depth <= 1:
                core_headers.append(f"#### `{item.name}` ({item.file_path}:{item.start_line}-{item.end_line})")

    if not core_headers:
        return False, True

    survived = any(hdr in formatted_prompt_text for hdr in core_headers)
    return True, survived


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

    # Only the latest verdict per entry contributes to the rate. A pending
    # rejection supersedes a stale cumulative record after an interrupted run.
    drafts = {}
    for candidate in (path.parent / "drafts").glob("*.json"):
        try:
            item = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(item, dict):
            continue
        key = item.get("menu_path") or item.get("feature_name")
        meta = item.get("agent_metadata")
        if (isinstance(key, str) and key and isinstance(meta, dict) and meta.get("critic_passed") is False
                and candidate == rejection_draft_path(path.parent, key)):
            drafts[key] = item
    if drafts:
        items = [item for item in items if (item.get("menu_path") or item.get("feature_name")) not in drafts]
        items.extend(drafts.values())
    return items, len(drafts)


def analyze_post_generation_telemetry(assets_json_path: str) -> Dict[str, Any]:
    """
    INV-06 产后运行遥测分析：
    读取 all_test_cases.json，统计高频补查/观察文件热点、Critic 驳回率及高频告警，
    定位“静态切片系统性遗漏、迫使 InnerLoop I 反复查同一类文件”的根因。
    """
    result: Dict[str, Any] = {
        "total_assets": 0,
        "pending_drafts": 0,
        "critic_evaluated_count": 0,
        "critic_failed_count": 0,
        "critic_rejection_rate": 0.0,
        "avg_tool_calls": 0.0,
        "avg_steps_taken": 0.0,
        "hotspots": [],
        "rejection_reasons": [],
    }
    if not assets_json_path:
        return result
    assets, result["pending_drafts"] = _telemetry_assets(Path(assets_json_path))
    if not assets:
        return result

    result["total_assets"] = len(assets)
    file_counter = collections.Counter()
    reason_counter = collections.Counter()
    tool_calls_sum = 0
    steps_sum = 0
    steps_cnt = 0
    critic_failed = 0

    for item in assets:
        meta = item.get("agent_metadata") or {}
        if isinstance(meta.get("critic_passed"), bool):
            result["critic_evaluated_count"] += 1
        if meta.get("critic_passed") is False:
            critic_failed += 1
        if meta.get("steps_taken") is not None:
            steps_sum += int(meta.get("steps_taken") or 0)
            steps_cnt += 1
        raw_tc = meta.get("tool_calls")
        if "tool_calls_count" in meta and meta.get("tool_calls_count") is not None:
            tool_cnt = int(meta.get("tool_calls_count") or 0)
        elif isinstance(raw_tc, list):
            tool_cnt = len(raw_tc)
        else:
            tool_cnt = 0
        tool_calls_sum += tool_cnt

        # 统计真正通过工具主动补查的高频源码文件：
        # 1) 优先使用精确登记的 tool_queried_files；
        # 2) 否则解析 tool_calls 中的 file_path/file（绝不混入 Phase 0 基座 observed_files）。
        if tool_cnt > 0:
            per_entry_files = set()
            queried_list = meta.get("tool_queried_files")
            if isinstance(queried_list, list):
                for qf in queried_list:
                    if isinstance(qf, str) and qf.strip():
                        per_entry_files.add(qf.replace("\\", "/"))
            elif isinstance(raw_tc, list) and len(raw_tc) > 0:
                for tc_entry in raw_tc:
                    tc_str = str(tc_entry)
                    for fm in re.finditer(r"['\"](?:file_path|file)['\"]\s*:\s*['\"]([^'\"]+)['\"]", tc_str):
                        per_entry_files.add(fm.group(1).replace("\\", "/"))
            for fpath in per_entry_files:
                file_counter[fpath] += 1

        for warn in (meta.get("critic_warnings") or []):
            if isinstance(warn, str) and warn.strip():
                reason_counter[warn[:80]] += 1
        for rej in (meta.get("critic_issues") or []):
            if isinstance(rej, str) and rej.strip():
                reason_counter[rej[:80]] += 1

    result["critic_failed_count"] = critic_failed
    if result["critic_evaluated_count"]:
        result["critic_rejection_rate"] = round(critic_failed / result["critic_evaluated_count"], 4)
    result["avg_tool_calls"] = round(tool_calls_sum / len(assets), 2)
    result["avg_steps_taken"] = round(steps_sum / steps_cnt, 2) if steps_cnt else 0.0
    result["hotspots"] = [
        {"file": fpath, "queried_entries": cnt}
        for fpath, cnt in file_counter.most_common(10)
        if cnt >= 3
    ]
    result["rejection_reasons"] = [
        {"reason": r, "count": cnt}
        for r, cnt in reason_counter.most_common(8)
    ]
    return result
