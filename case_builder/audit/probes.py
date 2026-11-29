import collections
import json
import os
import re
from typing import Any, Dict, List, Tuple

from ..graph.graph_slicer import BackendSlice

_SKIP_DIRS = frozenset({
    "node_modules", ".git", ".codegraph", "target", "build", "dist",
    "__pycache__", ".venv", "venv", ".idea", ".vscode", "output_cases",
})

_FORM_HINT_RE = re.compile(
    r"<(?:el|a|x|n|t)-(?:input|select|form|form-item|text-area|date-picker|radio|checkbox|switch)\b|"
    r"\bv-model\s*=|"
    r"\b(?:formlist|formCols|formItems|formConfig|formRules)\b|"
    r"\brequired\s*:\s*true\b",
    re.IGNORECASE,
)
_TABLE_TAG_STRIP_RE = re.compile(r"<(?:el|a|x|n|t|vxe)-table\b[^>]*>", re.IGNORECASE)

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


def has_form_hint_in_component(client_root: str, component_path: str, extra_files: Tuple[str, ...] = ("custom.js", "custom.ts", "config.js", "rules.js")) -> bool:
    """检查页面组件及同级配置文件是否包含显式表单/校验线索"""
    comp_full = os.path.join(client_root, component_path)
    if not os.path.isfile(comp_full):
        return False
    paths = [comp_full]
    comp_dir = os.path.dirname(comp_full)
    for extra in extra_files:
        ep = os.path.join(comp_dir, extra)
        if os.path.isfile(ep):
            paths.append(ep)
    for p in paths:
        try:
            with open(p, "r", encoding="utf-8", errors="ignore") as f:
                src = f.read(65536)
            src_cleaned = _TABLE_TAG_STRIP_RE.sub("", src)
            if _FORM_HINT_RE.search(src_cleaned):
                return True
        except Exception:
            continue
    return False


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


def analyze_post_generation_telemetry(assets_json_path: str) -> Dict[str, Any]:
    """
    INV-06 产后运行遥测分析：
    读取 all_test_cases.json，统计高频补查/观察文件热点、Critic 驳回率及高频告警，
    定位“静态切片系统性遗漏、迫使 InnerLoop I 反复查同一类文件”的根因。
    """
    result: Dict[str, Any] = {
        "total_assets": 0,
        "critic_failed_count": 0,
        "critic_rejection_rate": 0.0,
        "avg_tool_calls": 0.0,
        "avg_steps_taken": 0.0,
        "hotspots": [],
        "rejection_reasons": [],
    }
    if not assets_json_path or not os.path.isfile(assets_json_path):
        return result

    try:
        with open(assets_json_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return result

    assets = raw if isinstance(raw, list) else (raw.get("features") or raw.get("assets") or [])
    if not isinstance(assets, list) or not assets:
        return result

    result["total_assets"] = len(assets)
    file_counter = collections.Counter()
    reason_counter = collections.Counter()
    tool_calls_sum = 0
    steps_sum = 0
    steps_cnt = 0
    critic_failed = 0

    for item in assets:
        if not isinstance(item, dict):
            continue
        meta = item.get("agent_metadata") or {}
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
        # 2) 否则解析 tool_calls 中的 file_path/file（不混入 Phase 0 基座 observed_files）；
        # 3) 仅在无 tool_calls 记录的历史旧产物上回退 observed_files。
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
            else:
                for obs in (meta.get("observed_files") or []):
                    if isinstance(obs, str) and obs.strip():
                        per_entry_files.add(obs.replace("\\", "/"))
            for fpath in per_entry_files:
                file_counter[fpath] += 1

        for warn in (meta.get("critic_warnings") or []):
            if isinstance(warn, str) and warn.strip():
                reason_counter[warn[:80]] += 1
        for rej in (meta.get("critic_issues") or meta.get("critic_rejections") or []):
            if isinstance(rej, str) and rej.strip():
                reason_counter[rej[:80]] += 1

    result["critic_failed_count"] = critic_failed
    result["critic_rejection_rate"] = round(critic_failed / len(assets), 4)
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
