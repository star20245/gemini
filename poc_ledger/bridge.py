from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .indexer import scan_method_node
from .schema import EndpointIndex, FactIndex, MethodNodeSummary

_WRITE_STEMS = frozenset(
    {
        "save",
        "create",
        "add",
        "update",
        "edit",
        "delete",
        "remove",
        "submit",
        "publish",
        "approve",
        "reject",
        "export",
        "import",
        "upload",
        "login",
        "move",
        "start",
        "stop",
        "enable",
        "disable",
        "sync",
        "push",
        "repush",
        "regenerate",
        "reset",
    }
)
_READ_STEMS = frozenset(
    {
        "list",
        "page",
        "query",
        "search",
        "get",
        "detail",
        "info",
        "view",
        "find",
        "count",
        "stat",
        "overview",
        "tree",
        "dict",
        "select",
        "load",
        "fetch",
    }
)


def default_is_write_endpoint(method: str, path: str) -> bool:
    m = (method or "").strip().upper()
    segs = [
        seg
        for seg in (path or "").strip().split("/")
        if seg and not seg.startswith((":", "{", "$"))
    ]
    tail = segs[-1].split(".")[0].lower() if segs else ""
    if tail and any(tail == st or tail.startswith(st) for st in _WRITE_STEMS):
        return True
    if m in ("PUT", "DELETE", "PATCH"):
        return True
    if m == "POST" and not (
        tail and any(tail == st or tail.startswith(st) for st in _READ_STEMS)
    ):
        return True
    return False


def _extract_entry_meta(entry: Any) -> Tuple[str, str]:
    """Extract stable (entry_id, page_title) from a case_builder ClientEntry."""
    title = (
        getattr(entry, "title", None)
        or getattr(entry, "menu_name", None)
        or getattr(entry, "entry_name", None)
        or getattr(entry, "name", None)
        or getattr(entry, "route_path", None)
        or "unknown_entry"
    )
    route_path = getattr(entry, "route_path", "") or ""
    raw_id = getattr(entry, "entry_id", None) or route_path or str(title)
    safe_id = re.sub(r"[^0-9A-Za-z_\u4e00-\u9fff-]+", "_", str(raw_id)).strip("_")
    return safe_id or "entry", str(title)


def _extract_frontend_actions(ui_rules: Any) -> List[Dict[str, str]]:
    """Defensively extract UI interaction actions from case_builder UIRules."""
    if ui_rules is None:
        return []
    actions: List[Dict[str, str]] = []
    seen = set()

    def _add(label: str, trigger_type: str, site: str = "") -> None:
        clean = (label or "").strip()
        if not clean:
            return
        key = (clean, trigger_type)
        if key not in seen:
            seen.add(key)
            actions.append(
                {"ui_label": clean, "trigger_type": trigger_type, "site": site}
            )

    for attr, ttype in (
        ("buttons", "button"),
        ("row_actions", "row_action"),
        ("actions", "button"),
        ("toolbar_actions", "button"),
        ("events", "button"),
    ):
        items = getattr(ui_rules, attr, None)
        if not items:
            continue
        for item in items:
            if isinstance(item, str):
                _add(item, ttype)
            elif isinstance(item, dict):
                _add(
                    str(item.get("label") or item.get("text") or item.get("name") or ""),
                    str(item.get("trigger_type") or ttype),
                    str(item.get("site") or item.get("location") or ""),
                )
            else:
                _add(
                    str(
                        getattr(item, "label", None)
                        or getattr(item, "text", None)
                        or getattr(item, "name", None)
                        or ""
                    ),
                    str(getattr(item, "trigger_type", None) or ttype),
                    str(getattr(item, "site", None) or getattr(item, "file_path", None) or ""),
                )

    return actions


def _parse_route_method_path(bs: Any) -> Tuple[str, str]:
    method = (getattr(bs, "route_method", None) or "").strip().upper()
    path = (getattr(bs, "route_path", None) or "").strip()
    if not method or not path:
        rname = (getattr(bs, "route_name", None) or "").strip()
        parts = rname.split(None, 1)
        if len(parts) == 2:
            method = method or parts[0].upper()
            path = path or parts[1]
        elif rname and not path:
            path = rname
    return method or "ANY", path


def convert_to_spec_dict(
    entry_id: str,
    page_title: str,
    ui_rules: Any,
    network_calls: Sequence[Any],
    backend_slices: Sequence[Any],
    *,
    write_classifier: Optional[Callable[[Any], bool]] = None,
    callsite_finder: Optional[Callable[[Any, Sequence[Any], Any], List[str]]] = None,
    noise_filter: Optional[Callable[[Any], bool]] = None,
    include_unmatched: bool = False,
) -> Dict[str, Any]:
    """Convert case_builder extract_and_slice outputs into poc_ledger raw spec JSON dict."""
    endpoints_spec: List[Dict[str, Any]] = []

    for bs in backend_slices:
        matched = bool(getattr(bs, "matched", True))
        if not matched and not include_unmatched:
            continue
        method, path = _parse_route_method_path(bs)
        is_write = (
            bool(write_classifier(bs))
            if write_classifier is not None
            else default_is_write_endpoint(method, path)
        )
        callsites: List[str] = []
        if callsite_finder is not None:
            callsites = list(callsite_finder(bs, network_calls, ui_rules) or [])

        chain_spec: List[Dict[str, Any]] = []
        for item in getattr(bs, "call_tree", None) or []:
            if noise_filter is not None and noise_filter(item):
                continue
            snippet = getattr(item, "code_snippet", None) or ""
            chain_spec.append(
                {
                    "symbol": getattr(item, "name", "") or "unknown",
                    "file_path": (getattr(item, "file_path", "") or "").replace("\\", "/"),
                    "start_line": int(getattr(item, "start_line", 1) or 1),
                    "end_line": int(getattr(item, "end_line", 1) or 1),
                    "depth": int(getattr(item, "depth", 0) or 0),
                    "node_kind": getattr(item, "kind", "method") or "method",
                    "code_lines": snippet.splitlines() if snippet else [],
                }
            )

        endpoints_spec.append(
            {
                "method": method,
                "path": path,
                "is_write_op": is_write,
                "matched": matched,
                "frontend_call_sites": callsites,
                "call_chain": chain_spec,
            }
        )

    return {
        "entry_id": entry_id,
        "page_title": page_title,
        "frontend_actions": _extract_frontend_actions(ui_rules),
        "endpoints": endpoints_spec,
    }


def convert_to_fact_index(
    entry_id: str,
    page_title: str,
    ui_rules: Any,
    network_calls: Sequence[Any],
    backend_slices: Sequence[Any],
    *,
    write_classifier: Optional[Callable[[Any], bool]] = None,
    callsite_finder: Optional[Callable[[Any, Sequence[Any], Any], List[str]]] = None,
    noise_filter: Optional[Callable[[Any], bool]] = None,
    include_unmatched: bool = False,
) -> FactIndex:
    """Convert case_builder outputs directly into a probed FactIndex."""
    spec = convert_to_spec_dict(
        entry_id,
        page_title,
        ui_rules,
        network_calls,
        backend_slices,
        write_classifier=write_classifier,
        callsite_finder=callsite_finder,
        noise_filter=noise_filter,
        include_unmatched=include_unmatched,
    )
    endpoints: List[EndpointIndex] = []
    for ep in spec["endpoints"]:
        nodes: List[MethodNodeSummary] = []
        for n in ep["call_chain"]:
            nodes.append(
                scan_method_node(
                    symbol=n["symbol"],
                    file_path=n["file_path"],
                    start_line=n["start_line"],
                    code_lines=n["code_lines"],
                    depth=n["depth"],
                    node_kind=n["node_kind"],
                )
            )
        endpoints.append(
            EndpointIndex(
                method=ep["method"],
                path=ep["path"],
                is_write_op=ep["is_write_op"],
                frontend_call_sites=ep["frontend_call_sites"],
                call_chain=nodes,
            )
        )

    return FactIndex(
        entry_id=spec["entry_id"],
        page_title=spec["page_title"],
        frontend_actions=spec["frontend_actions"],
        endpoints=endpoints,
    )


def _discover_entries_from_builder(builder: Any) -> List[Any]:
    """Discover ClientEntry list from ContextBuilder across v3-clean adapter layouts."""
    for owner in (builder, getattr(builder, "client_adapter", None), getattr(builder, "frontend_adapter", None)):
        if owner is None:
            continue
        fn = getattr(owner, "discover_entries", None)
        if callable(fn):
            entries = fn()
            if entries is not None:
                return list(entries)
    raise RuntimeError(
        "无法在 ContextBuilder 上定位 discover_entries()，请检查 case_builder 版本或传入具体入口。"
    )


def _match_entries(entries: Iterable[Any], queries: Sequence[str]) -> List[Any]:
    if not queries:
        return list(entries)
    needles = [q.strip().lower() for q in queries if q.strip()]
    matched: List[Any] = []
    for entry in entries:
        eid, title = _extract_entry_meta(entry)
        route = str(getattr(entry, "route_path", "") or "")
        comp = str(getattr(entry, "component_path", "") or "")
        haystack = f"{eid} {title} {route} {comp}".lower()
        if any(n in haystack for n in needles):
            matched.append(entry)
    return matched


def export_entries_from_case_builder(
    project_root: Path,
    out_dir: Path,
    *,
    client_root: Optional[Path] = None,
    entry_queries: Sequence[str] = (),
    include_unmatched: bool = False,
    list_only: bool = False,
) -> List[Path]:
    """Bridge live case_builder ContextBuilder outputs into poc_ledger working dirs."""
    from case_builder.config import PipelineConfig
    from case_builder.context.builder import ContextBuilder

    cfg_kwargs: Dict[str, Any] = {
        "project_root": str(project_root.resolve()),
        "auto_index": False,
    }
    if client_root is not None:
        cfg_kwargs["client_root"] = str(client_root.resolve())

    builder = ContextBuilder(PipelineConfig(**cfg_kwargs))
    all_entries = _discover_entries_from_builder(builder)

    if list_only:
        for idx, entry in enumerate(all_entries, start=1):
            eid, title = _extract_entry_meta(entry)
            route = getattr(entry, "route_path", "") or ""
            print(f"{idx:3d}. [{eid}] {title}  ({route})")
        return []

    selected = _match_entries(all_entries, entry_queries)
    if not selected:
        raise ValueError(f"未匹配到任何页面入口: {list(entry_queries)}")

    written_dirs: List[Path] = []
    for entry in selected:
        eid, title = _extract_entry_meta(entry)
        ui_rules, network_calls, backend_slices, _, _ = builder.extract_and_slice(entry)

        write_fn = getattr(builder, "_is_write_slice", None)
        callsite_fn = getattr(builder, "_find_frontend_callsites", None)
        noise_fn = getattr(builder, "_is_noise_call_item", None)

        spec = convert_to_spec_dict(
            eid,
            title,
            ui_rules,
            network_calls,
            backend_slices,
            write_classifier=write_fn,
            callsite_finder=callsite_fn,
            noise_filter=noise_fn,
            include_unmatched=include_unmatched,
        )
        fact_index = convert_to_fact_index(
            eid,
            title,
            ui_rules,
            network_calls,
            backend_slices,
            write_classifier=write_fn,
            callsite_finder=callsite_fn,
            noise_filter=noise_fn,
            include_unmatched=include_unmatched,
        )

        entry_dir = out_dir / eid
        entry_dir.mkdir(parents=True, exist_ok=True)
        (entry_dir / "00_raw_spec.json").write_text(
            json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (entry_dir / "01_fact_index_and_behaviors.json").write_text(
            fact_index.model_dump_json(indent=2), encoding="utf-8"
        )
        written_dirs.append(entry_dir)
        print(
            f"[Bridge] Exported '{title}' -> {entry_dir} "
            f"(endpoints={len(fact_index.endpoints)}, ui_actions={len(fact_index.frontend_actions)})"
        )

    return written_dirs
