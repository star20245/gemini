from __future__ import annotations

import inspect
import re
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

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
_GENERIC_CALLEE_NAMES = frozenset({"cross_tier", "request", "axios", "fetch", "post", "get"})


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
    seen_spans: Set[Tuple[str, int, int]] = set()
    seen_files: Set[str] = set()

    if component_path:
        norm = component_path.replace("\\", "/").lstrip("./")
        seen_spans.add((norm, 1, 0))
        seen_files.add(norm)
        refs.append(FrontendSourceRef(file_path=norm, start_line=1, end_line=0, role="entry"))

    if ui_rules is not None:
        for sb in getattr(ui_rules, "source_blocks", None) or []:
            rel = (getattr(sb, "rel_path", "") or "").replace("\\", "/").lstrip("./")
            if not rel:
                continue
            s = max(1, int(getattr(sb, "start_line", 1) or 1))
            e = int(getattr(sb, "end_line", 0) or 0)
            key = (rel, s, e)
            if key not in seen_spans:
                seen_spans.add(key)
                seen_files.add(rel)
                refs.append(
                    FrontendSourceRef(file_path=rel, start_line=s, end_line=e, role="source_block")
                )

        # Preserve aggregated child/companion components (including UI-only components)
        for comp in getattr(ui_rules, "aggregated_components", None) or []:
            raw = comp if isinstance(comp, str) else getattr(comp, "rel_path", "") or getattr(comp, "file_path", "")
            rel = (raw or "").replace("\\", "/").lstrip("./")
            if rel and rel not in seen_files:
                seen_files.add(rel)
                refs.append(
                    FrontendSourceRef(file_path=rel, start_line=1, end_line=0, role="component")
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


def _route_candidate_paths(path: str, normalizer: Any = None) -> Set[str]:
    out: Set[str] = set()
    raw = (path or "").strip()
    if not raw:
        return out
    if normalizer is not None and callable(getattr(normalizer, "generate_candidate_paths", None)):
        for cand in normalizer.generate_candidate_paths(raw) or []:
            if cand:
                out.add(cand.strip().lower())
    clean = raw.split("?", 1)[0].strip()
    clean = re.sub(r"\.[A-Za-z0-9]+$", "", clean)
    clean = re.sub(r"\{[^}]+\}|:[A-Za-z_]\w*", "{}", clean)
    norm = "/" + clean.strip("/")
    out.add(norm.lower())
    out.add(norm.lstrip("/").lower())
    return out


def _route_quoted_suffix(path: str) -> str:
    """Build a multi-segment concrete route suffix (last 2 non-param segments) for quoted string fallback."""
    clean = (path or "").split("?", 1)[0].strip()
    clean = re.sub(r"\.[A-Za-z0-9]+$", "", clean)
    segs = [
        seg
        for seg in clean.split("/")
        if seg and not seg.startswith(("{", ":", "$"))
    ]
    if len(segs) < 2:
        return ""
    suffix = f"{segs[-2]}/{segs[-1]}"
    return suffix if len(suffix) >= 8 else ""


def _iter_non_import_lines(lines: Sequence[str]) -> Iterable[Tuple[int, str]]:
    """Yield (1-based line_no, raw_line) skipping comments and single/multi-line import/export blocks."""
    in_import = False
    for ln, raw in enumerate(lines, start=1):
        st = raw.strip()
        if in_import:
            if re.search(r"\bfrom\s*['\"]", st) or ";" in st or "}" in st:
                in_import = False
            continue
        if not st or st.startswith(("//", "/*", "*", "<!--")):
            continue
        if st.startswith("import ") or re.match(r"^export\s+(?:type\s+)?\{", st):
            if "{" in st and not re.search(r"\bfrom\s*['\"]", st) and ";" not in st:
                in_import = True
            continue
        yield ln, raw


def find_full_frontend_callsites(
    bs: Any,
    network_calls: Sequence[Any],
    frontend_file_paths: Sequence[str],
    line_reader: Optional[Callable[[str], Optional[List[str]]]],
    *,
    normalizer: Any = None,
    base_callsites: Sequence[str] = (),
    max_pointers: int = 3,
) -> List[str]:
    """Locate frontend call sites across FULL page frontend files (not truncated source_blocks)."""
    pointers: List[str] = []
    seen_labels: Set[str] = set()
    seen_coords: Set[Tuple[str, int]] = set()

    def _add(rel: str, ln: int, sym: str = "") -> None:
        norm = (rel or "").replace("\\", "/").lstrip("./")
        if not norm or ln <= 0:
            return
        if (norm, ln) in seen_coords:
            return
        label = f"`{norm}:{ln}`" + (f" (`{sym}`)" if sym else "")
        if label not in seen_labels and len(pointers) < max_pointers:
            seen_labels.add(label)
            seen_coords.add((norm, ln))
            pointers.append(label)

    for raw in base_callsites:
        txt = (raw or "").strip()
        if not txt or txt in seen_labels or len(pointers) >= max_pointers:
            continue
        seen_labels.add(txt)
        pointers.append(txt)
        m = re.search(r"`?([^`:\s][^`:]*?):(\d+)`?", txt)
        if m:
            seen_coords.add((m.group(1).replace("\\", "/").lstrip("./"), int(m.group(2))))

    bs_method, bs_path = _parse_route_method_path(bs)
    bs_cands = _route_candidate_paths(bs_path, normalizer)

    matched_calls: List[Any] = []
    for nc in network_calls or []:
        nc_method = (getattr(nc, "method", None) or "").strip().upper()
        if bs_method and nc_method and bs_method != nc_method and bs_method != "ANY":
            continue
        nc_path = (getattr(nc, "path", None) or "").strip()
        nc_cands = _route_candidate_paths(nc_path, normalizer)
        if (bs_cands and nc_cands and (bs_cands & nc_cands)) or (
            nc_path and bs_path and nc_path.lower() in bs_path.lower()
        ):
            matched_calls.append(nc)

    unique_fe_files = list(
        dict.fromkeys(
            fp.replace("\\", "/").lstrip("./")
            for fp in frontend_file_paths
            if (fp or "").strip()
        )
    )
    fe_file_set = set(unique_fe_files)

    external_channel_b: List[Tuple[str, int, str]] = []
    candidate_syms: List[str] = []
    for nc in matched_calls:
        callee = (getattr(nc, "callee_name", None) or "").strip()
        api_file = (getattr(nc, "api_file", None) or "").replace("\\", "/").lstrip("./")
        src_ln = int(getattr(nc, "source_line", 0) or 0)
        if src_ln > 0 and api_file:
            if api_file in fe_file_set:
                _add(api_file, src_ln, callee)
            else:
                external_channel_b.append((api_file, src_ln, callee))
        if callee and callee.lower() not in _GENERIC_CALLEE_NAMES:
            if callee not in candidate_syms:
                candidate_syms.append(callee)
            if "." in callee:
                tail = callee.rsplit(".", 1)[-1].strip()
                if len(tail) >= 4 and tail.lower() not in _GENERIC_CALLEE_NAMES and tail not in candidate_syms:
                    candidate_syms.append(tail)

    if len(pointers) >= max_pointers or line_reader is None:
        for af, ln, sym in external_channel_b:
            if len(pointers) >= max_pointers:
                break
            _add(af, ln, sym)
        return pointers

    file_lines_cache: Dict[str, List[str]] = {}

    def _get_lines(fp: str) -> List[str]:
        if fp not in file_lines_cache:
            file_lines_cache[fp] = list(line_reader(fp) or [])
        return file_lines_cache[fp]

    call_hits: List[Tuple[int, str, int, str]] = []
    for sym in candidate_syms:
        esc = re.escape(sym)
        ident_pat = re.compile(rf"(?<![\w$]){esc}(?![\w$])")
        invoke_pat = re.compile(rf"(?<![\w$]){esc}\s*\(")
        for fp in unique_fe_files:
            lines = _get_lines(fp)
            if not lines:
                continue
            for ln, raw in _iter_non_import_lines(lines):
                if not ident_pat.search(raw):
                    continue
                is_invoke = bool(invoke_pat.search(raw))
                call_hits.append((0 if is_invoke else 1, fp, ln, sym))

    call_hits.sort(key=lambda item: (item[0], -item[2]))
    for _, fp, ln, sym in call_hits:
        if len(pointers) >= max_pointers:
            break
        _add(fp, ln, sym)

    if not pointers:
        suffix = _route_quoted_suffix(bs_path)
        if suffix:
            q_pat = re.compile(rf"""['"`][^'"`\n]*{re.escape(suffix)}(?:\.[A-Za-z0-9]+)?['"`]""")
            for fp in unique_fe_files:
                lines = _get_lines(fp)
                if not lines:
                    continue
                for ln, raw in _iter_non_import_lines(lines):
                    if q_pat.search(raw):
                        _add(fp, ln, suffix)
                        if len(pointers) >= max_pointers:
                            break
                if len(pointers) >= max_pointers:
                    break

    if not pointers:
        for af, ln, sym in external_channel_b:
            if len(pointers) >= max_pointers:
                break
            _add(af, ln, sym)

    return pointers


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
    client_line_reader: Optional[Callable[[str], Optional[List[str]]]] = None,
    normalizer: Any = None,
    include_unmatched: bool = False,
) -> FactIndex:
    """S0: Build an ultra-lightweight FactIndex with entry coordinates ONLY (no call_tree / dirty tables)."""
    fe_refs = _extract_frontend_files(ui_rules, component_path=component_path)
    fe_file_paths = [ref.file_path for ref in fe_refs]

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
        base_callsites: List[str] = []
        if callsite_finder is not None:
            base_callsites = list(callsite_finder(bs, network_calls, ui_rules) or [])

        if client_line_reader is not None or network_calls:
            callsites = find_full_frontend_callsites(
                bs,
                network_calls,
                fe_file_paths,
                client_line_reader,
                normalizer=normalizer,
                base_callsites=base_callsites,
            )
        else:
            callsites = base_callsites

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
        frontend_files=fe_refs,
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


def _resolve_builder_hooks(
    builder: Any,
    *,
    write_classifier: Optional[Callable[[Any], bool]] = None,
    callsite_finder: Optional[Callable[[Any, Sequence[Any], Any], List[str]]] = None,
) -> Tuple[
    Optional[Callable[[Any], bool]],
    Optional[Callable[[Any, Sequence[Any], Any], List[str]]],
]:
    """Resolve optional endpoint classifiers from ContextBuilder via public API first,
    falling back to legacy private hooks for backwards compatibility."""
    resolved_write = (
        write_classifier
        or getattr(builder, "is_write_slice", None)
        or getattr(builder, "_is_write_slice", None)
    )
    resolved_callsite = (
        callsite_finder
        or getattr(builder, "find_frontend_callsites", None)
        or getattr(builder, "_find_frontend_callsites", None)
    )
    return resolved_write, resolved_callsite


def export_fact_index_from_case_builder(
    project_root: Path,
    out_dir: Path,
    *,
    client_dir: Optional[Path] = None,
    framework: Optional[str] = None,
    entry_queries: Sequence[str] = (),
    include_unmatched: bool = False,
    list_only: bool = False,
    limit: Optional[int] = None,
    write_classifier: Optional[Callable[[Any], bool]] = None,
    callsite_finder: Optional[Callable[[Any, Sequence[Any], Any], List[str]]] = None,
) -> List[Path]:
    """S0 CLI bridge: export lightweight 01_fact_index.json per selected page."""
    from case_builder.config import PipelineConfig
    from case_builder.context.builder import ContextBuilder

    cfg_kwargs: Dict[str, Any] = {
        "project_root": str(project_root.resolve()),
        "client_dir": str(client_dir.resolve()) if client_dir is not None else None,
        "auto_index": False,
    }
    if framework:
        sig_params = inspect.signature(PipelineConfig).parameters
        if "framework" in sig_params:
            cfg_kwargs["framework"] = framework
        elif "client_framework" in sig_params:
            cfg_kwargs["client_framework"] = framework

    cfg = PipelineConfig(**cfg_kwargs)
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
    if limit is not None and limit > 0:
        selected = selected[:limit]

    client_index = getattr(builder, "client_index", None)
    client_line_reader = getattr(client_index, "read_lines", None) if client_index is not None else None
    resolved_write_fn, resolved_callsite_fn = _resolve_builder_hooks(
        builder,
        write_classifier=write_classifier,
        callsite_finder=callsite_finder,
    )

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
            write_classifier=resolved_write_fn,
            callsite_finder=resolved_callsite_fn,
            client_line_reader=client_line_reader,
            normalizer=getattr(builder, "normalizer", None),
            include_unmatched=include_unmatched,
        )

        entry_dir = out_dir / eid
        entry_dir.mkdir(parents=True, exist_ok=True)
        out_file = entry_dir / "01_fact_index.json"
        payload = fact_index.model_dump_json(indent=2)
        out_file.write_text(payload, encoding="utf-8")
        written_dirs.append(entry_dir)
        with_cs = sum(1 for ep in fact_index.endpoints if ep.frontend_call_sites)
        print(
            f"[S0] Exported '{title}' -> {out_file} "
            f"(endpoints={len(fact_index.endpoints)}, with_callsites={with_cs}, "
            f"frontend_files={len(fact_index.frontend_files)}, json_chars={len(payload)})"
        )

    return written_dirs
