from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .schema import EndpointEntry, FactIndex, FrontendSourceRef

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
    title = (
        getattr(entry, "entry_title", None)
        or getattr(entry, "title", None)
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


def _extract_frontend_files(ui_rules: Any, component_path: str = "") -> List[FrontendSourceRef]:
    refs: List[FrontendSourceRef] = []
    seen = set()

    if component_path:
        norm = component_path.replace("\\", "/")
        seen.add((norm, 1, 0))
        refs.append(FrontendSourceRef(file_path=norm, start_line=1, end_line=0, role="entry"))

    if ui_rules is not None:
        for sb in getattr(ui_rules, "source_blocks", None) or []:
            rel = (getattr(sb, "rel_path", "") or "").replace("\\", "/")
            if not rel:
                continue
            s = max(1, int(getattr(sb, "start_line", 1) or 1))
            e = int(getattr(sb, "end_line", 0) or 0)
            key = (rel, s, e)
            if key not in seen:
                seen.add(key)
                refs.append(
                    FrontendSourceRef(file_path=rel, start_line=s, end_line=e, role="source_block")
                )
    return refs


def _extract_frontend_actions(ui_rules: Any) -> List[Dict[str, str]]:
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


def _extract_entry_coordinate(bs: Any) -> Tuple[str, str, int, int]:
    """Extract ONLY the depth=0 entry coordinate, discarding pre-expanded call_tree."""
    for item in getattr(bs, "call_tree", None) or []:
        if int(getattr(item, "depth", 0) or 0) == 0:
            fp = (getattr(item, "file_path", "") or "").replace("\\", "/")
            sym = getattr(item, "name", "") or ""
            s = max(1, int(getattr(item, "start_line", 1) or 1))
            e = max(s, int(getattr(item, "end_line", s) or s))
            if fp:
                return sym, fp, s, e

    ctrl_file = (getattr(bs, "controller_file", "") or "").replace("\\", "/")
    ctrl_line = max(1, int(getattr(bs, "controller_line", 1) or 1))
    return "", ctrl_file, ctrl_line, ctrl_line + 40


def convert_to_fact_index(
    entry_id: str,
    page_title: str,
    ui_rules: Any,
    network_calls: Sequence[Any],
    backend_slices: Sequence[Any],
    *,
    component_path: str = "",
    write_classifier: Optional[Callable[[Any], bool]] = None,
    callsite_finder: Optional[Callable[[Any, Sequence[Any], Any], List[str]]] = None,
    include_unmatched: bool = False,
) -> FactIndex:
    """S0: Build an ultra-lightweight FactIndex with entry coordinates ONLY (no call_tree / dirty tables)."""
    endpoints: List[EndpointEntry] = []
    seen_ep = set()

    for bs in backend_slices:
        matched = bool(getattr(bs, "matched", True))
        if not matched and not include_unmatched:
            continue
        method, path = _parse_route_method_path(bs)
        ep_key = (method, path)
        if ep_key in seen_ep:
            continue
        seen_ep.add(ep_key)

        is_write = (
            bool(write_classifier(bs))
            if write_classifier is not None
            else default_is_write_endpoint(method, path)
        )
        callsites: List[str] = []
        if callsite_finder is not None:
            callsites = list(callsite_finder(bs, network_calls, ui_rules) or [])

        entry_symbol, entry_file, entry_start, entry_end = _extract_entry_coordinate(bs)

        # Intentionally leave tables=[] at S0: pre-expanded BackendSlice.table_schemas can
        # include unrelated XML tables from execute() fanout; real tables are discovered in S2.
        endpoints.append(
            EndpointEntry(
                method=method,
                path=path,
                is_write_op=is_write,
                entry_symbol=entry_symbol,
                entry_file=entry_file,
                entry_start_line=entry_start,
                entry_end_line=entry_end,
                frontend_call_sites=callsites,
                tables=[],
            )
        )

    return FactIndex(
        entry_id=entry_id,
        page_title=page_title,
        frontend_files=_extract_frontend_files(ui_rules, component_path=component_path),
        frontend_actions=_extract_frontend_actions(ui_rules),
        endpoints=endpoints,
    )


def _discover_entries_from_builder(builder: Any) -> List[Any]:
    """Discover ClientEntry list using ContextBuilder.scan_entries() (v3-clean) with fallbacks."""
    if callable(getattr(builder, "scan_entries", None)):
        return list(builder.scan_entries() or [])

    client_root = getattr(builder, "client_root", None)
    for owner in (
        builder,
        getattr(builder, "client_adapter", None),
        getattr(builder, "frontend_adapter", None),
    ):
        if owner is None:
            continue
        fn = getattr(owner, "discover_entries", None)
        if callable(fn):
            entries = fn(client_root) if client_root else fn()
            if entries is not None:
                return list(entries)
    raise RuntimeError("无法在 ContextBuilder 上定位 scan_entries() / discover_entries()。")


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


def export_fact_index_from_case_builder(
    project_root: Path,
    out_dir: Path,
    *,
    client_dir: Optional[Path] = None,
    entry_queries: Sequence[str] = (),
    include_unmatched: bool = False,
    list_only: bool = False,
) -> List[Path]:
    """S0 CLI bridge: export lightweight 01_fact_index.json per selected page."""
    from case_builder.config import PipelineConfig
    from case_builder.context.builder import ContextBuilder

    cfg = PipelineConfig(
        project_root=str(project_root.resolve()),
        client_dir=str(client_dir.resolve()) if client_dir is not None else None,
        auto_index=False,
    )
    builder = ContextBuilder(cfg)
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

        fact_index = convert_to_fact_index(
            eid,
            title,
            ui_rules,
            network_calls,
            backend_slices,
            component_path=str(getattr(entry, "component_path", "") or ""),
            write_classifier=getattr(builder, "_is_write_slice", None),
            callsite_finder=getattr(builder, "_find_frontend_callsites", None),
            include_unmatched=include_unmatched,
        )

        entry_dir = out_dir / eid
        entry_dir.mkdir(parents=True, exist_ok=True)
        out_file = entry_dir / "01_fact_index.json"
        payload = fact_index.model_dump_json(indent=2)
        out_file.write_text(payload, encoding="utf-8")
        written_dirs.append(entry_dir)
        print(
            f"[S0] Exported '{title}' -> {out_file} "
            f"(endpoints={len(fact_index.endpoints)}, frontend_files={len(fact_index.frontend_files)}, "
            f"json_chars={len(payload)})"
        )

    return written_dirs
