"""Backend slice budget formatting, evidence manifest rendering, and locked skeleton extraction."""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Set, Tuple

from ..frontend import ClientEntry, NetworkCall, UIRules
from ..languages import fence_language_for_path
from ..utils import norm_rel_path, render_numbered_lines
from ..workspace import BackendSlice, GraphStore, PathNormalizer, RepoIndex

_WRITE_ENDPOINT_STEMS = frozenset({
    "save", "create", "add", "update", "edit", "delete", "remove", "submit",
    "publish", "approve", "reject", "export", "import", "upload", "login",
})
_READ_ENDPOINT_STEMS = frozenset({
    "list", "page", "query", "search", "get", "detail", "info", "view",
    "find", "count", "stat", "overview", "tree", "dict", "select", "load", "fetch",
})


def is_write_slice(s: BackendSlice) -> bool:
    """Determine whether a backend route slice represents a state-mutating (write) endpoint."""
    method = (s.route_method or "").strip().upper()
    raw_path = (s.route_path or s.route_name or "").strip()
    segs = [seg for seg in raw_path.split("/") if seg and not seg.startswith((":", "{", "$"))]
    tail = segs[-1].split(".")[0].lower() if segs else ""
    if tail and any(tail == st or tail.startswith(st) for st in _WRITE_ENDPOINT_STEMS):
        return True
    if method in ("PUT", "DELETE", "PATCH"):
        return True
    if method == "POST" and not (tail and any(tail == st or tail.startswith(st) for st in _READ_ENDPOINT_STEMS)):
        return True
    return False


def is_xml_snippet(fp: str, kind: str) -> bool:
    """Return True when a call-tree snippet originates from an XML/SQL mapper artifact."""
    return fp.endswith(".xml") or kind in ("sql_mapper", "xml_mapper")


def is_executable_kind(kind: str) -> bool:
    """Return True when a symbol kind represents executable logic rather than a data container."""
    return (kind or "").strip().lower() in ("method", "function", "procedure", "handler")


class SliceFormatter:
    """Deterministic formatter for backend call-tree slices, evidence manifests, and locked skeletons."""

    def __init__(
        self,
        *,
        normalizer: PathNormalizer,
        repo_index: RepoIndex,
        client_index: RepoIndex,
        graph_store: GraphStore,
        noise_backend_symbols: FrozenSet[str],
        max_backend_slice_chars: int,
        max_single_snippet_chars: int,
        to_project_rel: Callable[[str], str],
    ) -> None:
        self.normalizer = normalizer
        self.repo_index = repo_index
        self.client_index = client_index
        self.graph_store = graph_store
        self.noise_backend_symbols = noise_backend_symbols
        self.max_backend_slice_chars = int(max_backend_slice_chars)
        self.max_single_snippet_chars = int(max_single_snippet_chars)
        self._to_project_rel = to_project_rel

    def is_noise_call_item(self, item: Any) -> bool:
        return item.name in self.noise_backend_symbols

    def find_frontend_callsites(
        self,
        bs: BackendSlice,
        network_calls: Optional[List[NetworkCall]],
        ui_rules: Optional[UIRules],
    ) -> List[str]:
        if not network_calls:
            return []
        matched_calls: List[NetworkCall] = [
            nc for nc in network_calls
            if self.normalizer.routes_match(
                bs.route_path or bs.route_name or "",
                nc.path or "",
                method_a=bs.route_method,
                method_b=nc.method,
            )
        ]
        if not matched_calls:
            return []

        pointers: List[str] = []
        seen_ptr: Set[str] = set()

        def _add_ptr(rel: str, ln: int, sym: str) -> None:
            if not rel or ln <= 0:
                return
            label = f"`{rel}:{ln}`" + (f" (`{sym}`)" if sym else "")
            if label not in seen_ptr and len(pointers) < 2:
                seen_ptr.add(label)
                pointers.append(label)

        # Channel B: direct cross-tier source location
        for nc in matched_calls:
            if nc.source_line > 0 and nc.api_file:
                _add_ptr(nc.api_file.replace("\\", "/"), nc.source_line, nc.callee_name)

        # Channel A: identifier word-boundary scan across full frontend files (skip import/export)
        if len(pointers) < 2 and ui_rules is not None:
            callees = list(dict.fromkeys((nc.callee_name or "").strip() for nc in matched_calls if (nc.callee_name or "").strip()))
            scan_rels = list(dict.fromkeys(
                r.replace("\\", "/")
                for r in [
                    *(ui_rules.aggregated_components or []),
                    *(sb.rel_path for sb in (ui_rules.source_blocks or []) if sb.rel_path),
                ]
                if r
            ))
            # Prefer view/component files over matched API definition modules when searching callsites
            api_files = {
                norm_rel_path(nc.api_file).lower()
                for nc in matched_calls
                if nc.api_file
            }
            scan_rels.sort(key=lambda r: (1 if norm_rel_path(r).lower() in api_files else 0))
            for callee in callees:
                if len(pointers) >= 2:
                    break
                pat = re.compile(rf"(?<![\w$]){re.escape(callee)}(?![\w$])")
                for rel in scan_rels:
                    if len(pointers) >= 2:
                        break
                    lines = self.client_index.read_lines(rel)
                    if not lines:
                        continue
                    in_import = False
                    for ln, raw_ln in enumerate(lines, 1):
                        st = raw_ln.strip()
                        if in_import:
                            if re.search(r"\bfrom\s*['\"]", st) or ";" in st or "}" in st:
                                in_import = False
                            continue
                        if not st or st.startswith(("//", "/*", "*")):
                            continue
                        if st.startswith("import ") or re.match(r"^export\s+(?:type\s+)?\{", st):
                            if "{" in st and not re.search(r"\bfrom\s*['\"]", st) and ";" not in st:
                                in_import = True
                            continue
                        if pat.search(raw_ln):
                            _add_ptr(rel, ln, callee)
                            if len(pointers) >= 2:
                                break
        return pointers

    def _merge_chain_snippets(
        self,
        exclusive_snippets: Dict[Tuple[str, int, int], Tuple[int, str, str, str]],
    ) -> List[Tuple[Tuple[str, int, int], Tuple[int, str, str, str, Set[Tuple[str, int, int]]]]]:
        """Merge adjacent same-file snippets (gap <= 30 lines) strictly within a single chain."""
        merged_cands: Dict[Tuple[str, int, int], Tuple[int, str, str, str, Set[Tuple[str, int, int]]]] = {}
        by_file: Dict[str, List[Tuple[Tuple[str, int, int], Tuple[int, str, str, str]]]] = {}
        for k, v in sorted(exclusive_snippets.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2])):
            by_file.setdefault(k[0], []).append((k, v))
        for fpath, flist in by_file.items():
            flines = self.repo_index.read_lines(fpath)
            for k, (depth, kind, name, code) in flist:
                sline, eline = k[1], k[2]
                merged = False
                if flines and sline > 0 and eline >= sline:
                    prev_k = next((mk for mk in merged_cands if mk[0] == fpath and mk[1] > 0 and 0 < sline - mk[2] - 1 <= 30), None)
                    if prev_k is not None and eline <= len(flines):
                        new_end = max(prev_k[2], eline)
                        mcode = "\n".join(flines[prev_k[1] - 1:new_end])
                        if len(mcode) <= self.max_single_snippet_chars:
                            pd, pk, pn, _, po = merged_cands.pop(prev_k)
                            merged_cands[(fpath, prev_k[1], new_end)] = (min(pd, depth), pk, pn if name in pn else f"{pn}, {name}", mcode, po | {k})
                            merged = True
                if not merged:
                    merged_cands[k] = (depth, kind, name, code, {k})
        return sorted(merged_cands.items(), key=lambda kv: (kv[1][0], 1 if is_xml_snippet(kv[0][0], kv[1][1]) else 0, kv[0][0], kv[0][1]))

    def format_backend_slices_with_ranges(
        self,
        slices: List[BackendSlice],
        *,
        network_calls: Optional[List[NetworkCall]] = None,
        ui_rules: Optional[UIRules] = None,
        max_slice_chars: Optional[int] = None,
    ) -> Tuple[str, Dict[str, Optional[List[Tuple[int, int]]]]]:
        text, included_ranges, _, _ = self.format_backend_slices_detailed(
            slices, network_calls=network_calls, ui_rules=ui_rules, max_slice_chars=max_slice_chars
        )
        return text, included_ranges

    def format_backend_slices_detailed(
        self,
        slices: List[BackendSlice],
        *,
        network_calls: Optional[List[NetworkCall]] = None,
        ui_rules: Optional[UIRules] = None,
        max_slice_chars: Optional[int] = None,
    ) -> Tuple[str, Dict[str, Optional[List[Tuple[int, int]]]], int, int]:
        if not slices:
            return "未关联或未检测到后端调用切片。", {}, 0, 0
        effective_max_chars = int(max_slice_chars) if max_slice_chars is not None else self.max_backend_slice_chars

        # 1. Stable priority sort: matched write > matched read > unmatched external
        def _chain_prio(pair: Tuple[int, BackendSlice]) -> Tuple[int, int]:
            idx, s = pair
            if not s.matched:
                return (2, idx)
            return (0 if is_write_slice(s) else 1, idx)

        ordered_slices = [s for _, s in sorted(enumerate(slices), key=_chain_prio)]
        included_ranges: Dict[str, Optional[List[Tuple[int, int]]]] = {}

        # 2. Filter call_tree items per chain and count cross-chain snippet references
        chain_items: List[List[Any]] = []
        chain_raw_snips: List[Dict[Tuple[str, int, int], Tuple[int, str, str, str]]] = []
        key_ref_count: Dict[Tuple[str, int, int], int] = {}
        shared_pool: Dict[Tuple[str, int, int], Tuple[int, str, str, str]] = {}

        for s in ordered_slices:
            if not s.matched:
                chain_items.append([])
                chain_raw_snips.append({})
                continue
            if s.controller_file and not s.call_tree:
                included_ranges[s.controller_file] = None
            filtered: List[Any] = []
            snips: Dict[Tuple[str, int, int], Tuple[int, str, str, str]] = {}
            for item in s.call_tree:
                if self.is_noise_call_item(item):
                    continue
                filtered.append(item)
                key = (item.file_path, item.start_line, item.end_line)
                if item.code_snippet and key not in snips:
                    snips[key] = (item.depth, item.kind, item.name, item.code_snippet)
            chain_items.append(filtered)
            chain_raw_snips.append(snips)
            for k in snips:
                key_ref_count[k] = key_ref_count.get(k, 0) + 1

        # Partition snippets into shared (ref >= 2) vs exclusive (ref == 1) and merge exclusively within each chain
        chain_cands: List[List[Tuple[Tuple[str, int, int], Tuple[int, str, str, str, Set[Tuple[str, int, int]]]]]] = []
        for snips in chain_raw_snips:
            exclusive: Dict[Tuple[str, int, int], Tuple[int, str, str, str]] = {}
            for k, val in snips.items():
                if key_ref_count.get(k, 0) >= 2:
                    if k not in shared_pool or val[0] < shared_pool[k][0]:
                        shared_pool[k] = val
                else:
                    exclusive[k] = val
            chain_cands.append(self._merge_chain_snippets(exclusive) if exclusive else [])

        # 3. Three-round Round-Robin budget allocation
        used_chars = 0
        omitted = 0
        truncated_bodies = 0
        inlined_keys: Set[Tuple[str, int, int]] = set()
        shared_inlined_keys: Set[Tuple[str, int, int]] = set()
        chain_blocks: List[List[str]] = [[] for _ in ordered_slices]
        shared_blocks: List[str] = []

        def _try_inline(
            fp: str, sl: int, el: int, name: str, code: str, orig_keys: Set[Tuple[str, int, int]],
            *, is_shared: bool = False,
        ) -> Optional[str]:
            nonlocal used_chars, omitted, truncated_bodies
            if orig_keys and orig_keys.issubset(inlined_keys):
                return None
            lang = fence_language_for_path(fp)
            kept_end = el
            body_truncated = False
            code_lines = code.splitlines()
            if sl > 0 and code_lines:
                trimmed, actual_end, body_truncated = render_numbered_lines(
                    code_lines,
                    start_line=1,
                    display_start_line=sl,
                    char_budget=self.max_single_snippet_chars,
                    truncation_hint="// ... (单文件切片已截断，可按需使用 read_code_lines 补读)",
                )
                if body_truncated:
                    kept_end = min(el, actual_end) if el >= sl else actual_end
            else:
                trimmed = code
                if len(trimmed) > self.max_single_snippet_chars:
                    cut = trimmed[:self.max_single_snippet_chars]
                    nl = cut.rfind("\n")
                    if nl > 0:
                        cut = cut[:nl]
                    trimmed = cut + "\n// ... (单文件切片已截断，可按需使用 read_code_lines 补读)"
                    body_truncated = True
            block = f"#### `{name}` ({fp}:{sl}-{el})\n```{lang}\n{trimmed}\n```"
            if used_chars + len(block) > effective_max_chars and used_chars > 0:
                omitted += 1
                return None
            used_chars += len(block)
            if body_truncated:
                truncated_bodies += 1
            inlined_keys.update(orig_keys)
            if is_shared:
                shared_inlined_keys.update(orig_keys)
            if sl > 0 and kept_end >= sl:
                if fp not in included_ranges:
                    included_ranges[fp] = [(sl, kept_end)]
                elif included_ranges[fp] is not None:
                    included_ranges[fp].append((sl, kept_end))
            else:
                included_ranges[fp] = None
            return block

        def _round_robin_chains(predicate) -> None:
            queues = [
                [cand for cand in cands if predicate(cand) and not cand[1][4].issubset(inlined_keys)]
                for cands in chain_cands
            ]
            while any(queues):
                progressed = False
                for ci, q in enumerate(queues):
                    if not q:
                        continue
                    (fp, sl, el), (_, _, name, code, orig_keys) = q.pop(0)
                    progressed = True
                    if blk := _try_inline(fp, sl, el, name, code, orig_keys):
                        chain_blocks[ci].append(blk)
                if not progressed:
                    break

        # Round 1: depth == 0 non-XML entry methods (floor guarantee per chain)
        _round_robin_chains(lambda c: c[1][0] == 0 and not is_xml_snippet(c[0][0], c[1][1]))
        # Round 2a: shared core executable methods (depth <= 1, non-XML) before DTO/class dumps
        shared_done_keys: Set[Tuple[str, int, int]] = set()
        for (fp, sl, el), (d, kind, name, code) in sorted(
            shared_pool.items(),
            key=lambda kv: (kv[1][0], kv[0][0], kv[0][1]),
        ):
            if d <= 1 and not is_xml_snippet(fp, kind) and is_executable_kind(kind):
                shared_done_keys.add((fp, sl, el))
                if blk := _try_inline(fp, sl, el, name, code, {(fp, sl, el)}, is_shared=True):
                    shared_blocks.append(blk)
        # Round 2b: exclusive depth == 1 non-XML executable methods (write chains first via ordered_slices)
        _round_robin_chains(lambda c: c[1][0] == 1 and not is_xml_snippet(c[0][0], c[1][1]) and is_executable_kind(c[1][1]))
        # Round 2c: deeper executable methods (depth >= 2, non-XML) BEFORE heavy DTO/Entity class dumps & XML mappers
        for (fp, sl, el), (d, kind, name, code) in sorted(
            shared_pool.items(),
            key=lambda kv: (kv[1][0], kv[0][0], kv[0][1]),
        ):
            if (fp, sl, el) in shared_done_keys:
                continue
            if d >= 2 and not is_xml_snippet(fp, kind) and is_executable_kind(kind):
                shared_done_keys.add((fp, sl, el))
                if blk := _try_inline(fp, sl, el, name, code, {(fp, sl, el)}, is_shared=True):
                    shared_blocks.append(blk)
        _round_robin_chains(lambda c: c[1][0] >= 2 and not is_xml_snippet(c[0][0], c[1][1]) and is_executable_kind(c[1][1]))
        # Round 3a: remaining shared cross-chain snippets (DTO/Entity classes, constants, enums, XML mappers)
        for (fp, sl, el), (d, kind, name, code) in sorted(
            shared_pool.items(),
            key=lambda kv: (1 if is_xml_snippet(kv[0][0], kv[1][1]) else 0, kv[1][0], kv[0][0], kv[0][1]),
        ):
            if (fp, sl, el) in shared_done_keys:
                continue
            if blk := _try_inline(fp, sl, el, name, code, {(fp, sl, el)}, is_shared=True):
                shared_blocks.append(blk)
        # Round 3b: remaining exclusive non-method snippets & XML mappers
        _round_robin_chains(lambda c: is_xml_snippet(c[0][0], c[1][1]) or not is_executable_kind(c[1][1]))

        # 4. Render grouped Markdown (global 80-line summary cap + compact overflow for unmatched external slices)
        matched_count = sum(1 for s in ordered_slices if s.matched)
        per_chain_tree_cap = max(2, min(12, 60 // max(1, matched_count)))
        remaining_tree_lines = 60
        unmatched_shown = 0
        unmatched_overflow: List[str] = []
        parts: List[str] = ["### 4.1 后端接口与调用链路切片 (按接口分组 · 共享代码去重)"]
        for ci, s in enumerate(ordered_slices, 1):
            if not s.matched:
                if unmatched_shown >= 8:
                    unmatched_overflow.append(f"`{s.route_name}`")
                    continue
                unmatched_shown += 1
                parts.append(f"\n#### 链路 {ci}：`{s.route_name}` [契约推演]")
                if callsites := self.find_frontend_callsites(s, network_calls, ui_rules):
                    parts.append(f"- 前端调用点: {', '.join(callsites)}")
                if s.markdown_context.strip():
                    parts.append(s.markdown_context.strip())
                continue

            parts.append(f"\n#### 链路 {ci}：`{s.route_name}` [源码实证]")
            if callsites := self.find_frontend_callsites(s, network_calls, ui_rules):
                parts.append(f"- 前端调用点: {', '.join(callsites)}")
            tables = list(dict.fromkeys((ts.table_name or "").strip() for ts in s.table_schemas if (ts.table_name or "").strip()))
            entry_meta = f"- 后端入口: `{s.controller_file}:{s.controller_line}`"
            if tables:
                entry_meta += " | 关联表: " + ", ".join(f"`{t}`" for t in tables[:8])
            parts.append(entry_meta)
            if s.notes:
                parts.append(f"- 说明: {s.notes}")

            items = chain_items[ci - 1]
            if items and remaining_tree_lines > 0:
                budget_here = min(len(items), per_chain_tree_cap, remaining_tree_lines)
                # Always keep inlined/shared nodes visible before index-only nodes when truncated
                inlined_or_shared = [
                    it for it in items
                    if (it.file_path, it.start_line, it.end_line) in inlined_keys
                ]
                index_only_raw = [
                    it for it in items
                    if (it.file_path, it.start_line, it.end_line) not in inlined_keys
                ]
                exec_idx = [it for it in index_only_raw if not is_xml_snippet(it.file_path, it.kind) and is_executable_kind(it.kind)]
                other_idx = [it for it in index_only_raw if it not in exec_idx]
                if len(exec_idx) >= 2:
                    deepest_exec = max(exec_idx, key=lambda it: (it.depth, len(it.code_snippet or "")))
                    exec_idx = [deepest_exec] + [it for it in exec_idx if it is not deepest_exec]
                other_idx.sort(key=lambda it: (1 if is_xml_snippet(it.file_path, it.kind) else 0, it.depth))
                index_only_items = exec_idx + other_idx
                shown_items = (inlined_or_shared + index_only_items)[:budget_here]
                remaining_tree_lines -= len(shown_items)
                parts.append("- 调用树:")
                for item in shown_items:
                    indent = "  " * (item.depth + 1)
                    ikey = (item.file_path, item.start_line, item.end_line)
                    if ikey in shared_inlined_keys:
                        parts.append(f"{indent}* [深度 {item.depth} | 共享片段·见 4.9] `{item.kind}` **{item.name}** (`{item.file_path}:{item.start_line}-{item.end_line}`)")
                    elif ikey in inlined_keys:
                        parts.append(f"{indent}* [深度 {item.depth} | 已内联源码] `{item.kind}` **{item.name}** (`{item.file_path}:{item.start_line}-{item.end_line}`)")
                    else:
                        parts.append(f"{indent}* [深度 {item.depth} | 仅索引·未内联源码·严禁直接引用] `{item.kind}` **{item.name}** (`{item.file_path}`，需先调 `read_code_lines` 查证)")
                if len(items) > len(shown_items):
                    parts.append(f"  * ... (该链路共 {len(items)} 项，其余 {len(items) - len(shown_items)} 项已省略)")

            # Decouple shared-snippet pointers from the 60-line call-tree cap so links to 4.9 never break
            shared_refs = list(dict.fromkeys(
                f"`{it.file_path}:{it.start_line}-{it.end_line}`"
                for it in items
                if (it.file_path, it.start_line, it.end_line) in shared_inlined_keys
            ))
            if shared_refs:
                parts.append(f"- 复用共享片段: {', '.join(shared_refs)} (见 4.9 节)")

            if chain_blocks[ci - 1]:
                parts.append("")
                parts.extend(chain_blocks[ci - 1])

        if unmatched_overflow:
            parts.append(f"\n- 其余 {len(unmatched_overflow)} 条外部未匹配接口（契约推演）: {', '.join(unmatched_overflow[:15])}" + (" 等" if len(unmatched_overflow) > 15 else ""))
        if shared_blocks:
            parts.append("\n### 4.9 跨链路共享后端片段 (被 2 条及以上链路复用，仅内联 1 次)")
            parts.extend(shared_blocks)
        if omitted:
            parts.append(f"\n// ... (另有 {omitted} 个深层代码片段已截断，可按需使用 read_code_lines 补读)")

        unread_index_keys: Set[Tuple[str, int, int]] = set()
        for items in chain_items:
            for it in items:
                ikey = (it.file_path, it.start_line, it.end_line)
                if ikey not in inlined_keys:
                    unread_index_keys.add(ikey)
        return "\n".join(parts), included_ranges, len(unread_index_keys), (truncated_bodies + omitted)

    def build_evidence_manifest(
        self,
        entry: ClientEntry,
        ui_rules: UIRules,
        network_calls: List[NetworkCall],
        backend_slices: List[BackendSlice],
        unresolved_api_imports: Dict[str, List[str]],
        observed_backend_files: Set[str],
    ) -> str:
        lines: List[str] = []
        fe_files = list(dict.fromkeys(r for r in [entry.component_path, *ui_rules.aggregated_components] if r))
        if fe_files:
            lines.append("- 前端组件:")
            for idx, rel in enumerate(fe_files):
                lc = self.client_index.line_count(rel)
                sym_str = ""
                if self.graph_store.is_indexed():
                    syms = self.graph_store.get_file_symbols(self._to_project_rel(rel), limit=10)
                    if syms:
                        sym_str = " | 符号: " + ", ".join(f"{s['name']}(L{s['start_line']}-{s['end_line']})" for s in syms)
                lines.append(f"  * [{'入口' if idx == 0 else '子组件'}] `{rel}` ({f'{lc} 行' if lc is not None else '未知行数'}{sym_str})")
            fe_seen = {r.replace("\\", "/") for r in fe_files}
            for sb in ui_rules.source_blocks:
                sb_rel = (sb.rel_path or "").replace("\\", "/")
                if sb_rel and sb_rel not in fe_seen and (lc := self.client_index.line_count(sb_rel)) is not None:
                    fe_seen.add(sb_rel)
                    lines.append(f"  * [{sb.title or '伴随文件'}] `{sb_rel}` ({lc} 行)")

        api_funcs: Dict[str, List[str]] = {}
        for nc in network_calls:
            if nc.api_file:
                api_funcs.setdefault(nc.api_file, [])
                if nc.callee_name and nc.callee_name not in api_funcs[nc.api_file]:
                    api_funcs[nc.api_file].append(nc.callee_name)
        for af, fns in unresolved_api_imports.items():
            api_funcs.setdefault(af, []).extend(fn for fn in fns if fn and fn not in api_funcs.get(af, []))
        if api_funcs:
            lines.append("- 前端 API 模块:")
            for af, fns in api_funcs.items():
                lc = self.client_index.line_count(af)
                fn_str = f" | 函数: {', '.join(fns[:8])}" if fns else ""
                lines.append(f"  * `{af}` ({f'{lc} 行' if lc is not None else '未知行数'}{fn_str})")

        be_files: Dict[str, List[str]] = {}
        for bs in backend_slices:
            if bs.matched:
                for item in bs.call_tree:
                    if fp := (item.file_path or "").strip():
                        be_files.setdefault(fp, [])
                        if item.name and item.name not in be_files[fp]:
                            be_files[fp].append(item.name)
        inlined = {fp: syms for fp, syms in be_files.items() if fp in observed_backend_files}
        index_only = {fp: syms for fp, syms in be_files.items() if fp not in observed_backend_files}
        if inlined:
            lines.append("- 后端已内联源码文件（可直接作为 code_anchor 引用）:")
            for fp, syms in inlined.items():
                lc = self.repo_index.line_count(fp)
                lines.append(f"  * `{fp}` ({f'{lc} 行' if lc is not None else '未知行数'} | 符号: {', '.join(syms[:6])})")
        if index_only:
            lines.append("- 后端关联索引文件（未内联正文，需先调 `read_code_lines`/`codegraph_explore` 再引用）:")
            for fp, syms in index_only.items():
                lc = self.repo_index.line_count(fp)
                lines.append(f"  * `{fp}` ({f'{lc} 行' if lc is not None else '未知行数'} | 符号: {', '.join(syms[:6])})")

        if ui_rules.widget_refs:
            lines.append("- 引用共用组件（默认按钮已提取或声明，深层细节可按需用 `read_code_lines` 精读）:")
            for wr in ui_rules.widget_refs[:15]:
                lc_txt = f" ({wr['lines']} 行)" if wr.get("lines") else ""
                sum_txt = f" | {wr['summary']}" if wr.get("summary") else ""
                lines.append(f"  * `<{wr.get('tag', '')}>` -> `{wr.get('rel_path', '')}`{lc_txt}{sum_txt}")

        if ui_rules.permissions:
            lines.append(f"- 权限标识: {', '.join(f'`{p}`' for p in ui_rules.permissions[:15])}")
        return "\n".join(lines) if lines else "暂无关联文件索引"

    def is_call_matched_in_slices(self, method: str, raw_path: str, backend_slices: List[BackendSlice]) -> bool:
        for s in backend_slices:
            if not s.matched:
                continue
            if self.normalizer.routes_match(
                raw_path or "",
                s.route_path or s.route_name or "",
                method_a=method,
                method_b=s.route_method,
            ):
                return True
        return False

    def format_locked_skeleton(self, network_calls: List[NetworkCall], backend_slices: List[BackendSlice]) -> str:
        lines: List[str] = []
        if network_calls:
            seen_eps: Set[str] = set()
            ep_lines: List[str] = []
            for c in network_calls:
                ep = f"{c.method} {c.path}"
                if ep.lower() not in seen_eps:
                    seen_eps.add(ep.lower())
                    is_m = self.is_call_matched_in_slices(c.method, c.path, backend_slices)
                    ep_lines.append(f"  * `{ep}` [{'源码实证' if is_m else '契约推演'}]")
            if ep_lines:
                lines.append("- 已锁定接口主键 (`api_contracts[].endpoint` 原样复用):")
                lines.extend(ep_lines[:15])
        seen_t: Set[str] = set()
        t_lines: List[str] = []
        for bs in backend_slices:
            for ts in bs.table_schemas:
                tn = (ts.table_name or "").strip()
                if tn and tn.lower() not in seen_t:
                    seen_t.add(tn.lower())
                    meta = ", ".join(filter(None, [f"entity={ts.entity_name}" if ts.entity_name else "", f"pk={ts.primary_key}" if ts.primary_key else "", f"anchor={ts.source_anchor}" if ts.source_anchor else ""]))
                    t_lines.append(f"  * `{tn}`{f' ({meta})' if meta else ''}")
        if t_lines:
            lines.append("- 已锁定物理表主键 (`table_schemas[].table_name` 原样复用):")
            lines.extend(t_lines[:12])
        return "\n".join(lines)

    @staticmethod
    def format_ui_action_skeleton(ui_rules: UIRules, *, unit_scope: bool = False) -> str:
        """Render deterministic active & commented UI buttons extracted from full untruncated markup/JSX."""
        if not ui_rules.actions:
            return ""
        active = [a for a in ui_rules.actions if a.status == "active" and (a.name or "").strip()]
        commented = [a for a in ui_rules.actions if a.status == "commented" and (a.name or "").strip()]
        lines: List[str] = []
        if active:
            if unit_scope:
                lines.append("- 本页/相关组件前端可见操作按钮参考清单（仅将归属本单元职责与前端聚焦范围的按钮列入本单元子用例 `buttons` 表，严禁把兄弟单元按钮塞入本单元；按钮名称严格沿用源码文案）:")
            else:
                lines.append("- 已锁定前端可见操作按钮（须全部归入对应子用例 `buttons` 表，按钮名称严格沿用源码文案）:")
            _dialog_btns = {"确定", "确认", "取消", "关闭", "ok", "cancel", "close", "confirm"}
            ordered_active = sorted(
                active,
                key=lambda a: 1 if re.sub(r"\s+", "", a.name.strip()).lower() in _dialog_btns else 0,
            )
            seen_a: Set[Tuple[str, str, str, str]] = set()
            deduped_active: List[Any] = []
            for a in ordered_active:
                key = (a.name.strip(), a.container.strip(), a.permission.strip(), a.widget_tag.strip())
                if key in seen_a:
                    continue
                seen_a.add(key)
                deduped_active.append(a)
            for a in deduped_active[:60]:
                loc = f"{a.source_file}:{a.source_line}" if (a.source_file and a.source_line) else a.source_file
                meta_parts = [
                    f"容器={a.container}" if a.container else "",
                    f"复用组件=<{a.widget_tag}>" if a.widget_tag else "",
                    f"权限={a.permission}" if a.permission else "",
                    f"事件={a.handler}" if a.handler else "",
                    f"接口={a.api_ref}" if a.api_ref else "",
                    f"条件={a.trigger_condition}" if a.trigger_condition else "",
                    "来源=运行时实测" if a.origin == "runtime" else "",
                    loc,
                ]
                meta_str = " | ".join(p for p in meta_parts if p)
                lines.append(f"  * 「{a.name.strip()}」" + (f" ({meta_str})" if meta_str else ""))
            if len(deduped_active) > 60:
                lines.append(f"  * ... (另有 {len(deduped_active) - 60} 个可见操作按钮未展开)")
            lines.append("  * [严格约束] 仅在脚本中定义而未在上方可见按钮清单或模板中挂载的孤儿方法，严禁编造为 `buttons` 表项（仅可在规则/接口备注说明未挂载）。")
        if commented:
            seen_c: Set[Tuple[str, int]] = set()
            c_items: List[str] = []
            for a in commented:
                ck = (a.name.strip(), a.source_line)
                if ck not in seen_c:
                    seen_c.add(ck)
                    c_items.append(f"「{a.name.strip()}」({a.source_file}:{a.source_line})")
            if c_items:
                lines.append(f"- 已注释/隐藏按钮（源码已注释不可达，严禁列入 `buttons` 表或编造操作用例）: {', '.join(c_items[:12])}")
        return "\n".join(lines)
