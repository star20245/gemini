"""On-demand lazy Task context loader (Execute-stage only; never inlines widget_refs)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .budget import ModelBudgetProfile, allocate_token_budget, est_tokens, truncate_to_token_budget
from .languages import fence_language_for_path
from .tasks import AnalyzePayload, ResolvedTarget, TaskSpec
from .utils import is_path_within, norm_rel_path
from .workspace.graph_store import GraphStore
from .workspace.models import BackendSlice, CallTreeNode, EXECUTABLE_NODE_KINDS, merge_line_spans
from .workspace.repo_index import RepoIndex


@dataclass
class LoadedTaskContext:
    """Lazy-rendered Execute-stage context for one cache-miss AnalyzeTask."""

    task_id: str
    feature_id: str
    user_prompt: str
    frontend_text: str
    backend_text: str
    observed_ranges: Dict[str, List[Tuple[int, int]]] = field(default_factory=dict)
    slices: List[BackendSlice] = field(default_factory=list)
    frontend_truncated_count: int = 0
    backend_truncated_count: int = 0
    backend_unread_count: int = 0
    unmatched_target_count: int = 0
    est_prompt_tokens: int = 0

    @property
    def has_gaps(self) -> bool:
        """True when truncated snippets, unread backend nodes, or unmatched targets warrant exploration turns."""
        return (
            self.frontend_truncated_count > 0
            or self.backend_truncated_count > 0
            or self.backend_unread_count > 0
            or self.unmatched_target_count > 0
        )


def _render_numbered_by_token_budget(
    lines: Sequence[str],
    *,
    display_start_line: int,
    token_budget: int,
    truncation_hint: str,
) -> Tuple[str, int, bool]:
    """Render 1-based numbered source lines fitting cleanly inside `token_budget`."""
    if not lines or token_budget <= 0:
        return "", display_start_line - 1, bool(lines)
    cap = max(8, int(token_budget))
    numbered = [f"{display_start_line + i}: {raw}" for i, raw in enumerate(lines)]
    line_toks = [est_tokens(s) + 1 for s in numbered]
    if sum(line_toks) <= cap:
        return "\n".join(numbered), display_start_line + len(lines) - 1, False

    hint_tok = est_tokens(truncation_hint) + 2 if truncation_hint else 0
    body_cap = max(8, cap - hint_tok)
    out: List[str] = []
    used = 0
    last_disp = display_start_line - 1

    for offset, (formatted, ln_tok) in enumerate(zip(numbered, line_toks)):
        if out and used + ln_tok > body_cap:
            break
        if not out and ln_tok > body_cap:
            clipped, _ = truncate_to_token_budget(formatted, body_cap, truncation_hint="")
            out.append(clipped)
            last_disp = display_start_line + offset
            break
        out.append(formatted)
        used += ln_tok
        last_disp = display_start_line + offset

    if truncation_hint:
        out.append(truncation_hint)
    return "\n".join(out), last_disp, True


class TaskContextLoader:
    """Loads private frontend snippets and backend call-tree slices lazily for a single cache-miss AnalyzeTask."""

    def __init__(
        self,
        *,
        project_root: str,
        client_root: str,
        graph_store: GraphStore,
        repo_index: Optional[RepoIndex] = None,
        client_index: Optional[RepoIndex] = None,
        budget_profile: Optional[ModelBudgetProfile] = None,
        dict_catalog: Optional[Any] = None,
        rules_text: str = "",
    ) -> None:
        self.project_root = os.path.abspath(project_root)
        self.client_root = os.path.abspath(client_root)
        self.graph_store = graph_store
        self.repo_index = repo_index or graph_store.repo_index
        self.client_index = client_index or (
            self.repo_index if self.client_root == self.project_root else RepoIndex(self.client_root)
        )
        self.budget_profile = budget_profile or ModelBudgetProfile()
        self.dict_catalog = dict_catalog
        self.rules_text = (rules_text or "").strip()

    @staticmethod
    def _record_range(observed: Dict[str, List[Tuple[int, int]]], rel_path: str, s_ln: int, e_ln: int) -> None:
        norm = norm_rel_path(rel_path)
        if not norm or s_ln <= 0 or e_ln < s_ln:
            return
        cur = observed.setdefault(norm, [])
        cur.append((int(s_ln), int(e_ln)))
        observed[norm] = merge_line_spans(cur)

    @staticmethod
    def _node_key(nd: CallTreeNode) -> Tuple[str, int, int, str]:
        """Canonical normalized `(rel_path, start_line, end_line, symbol)` key shared across indexing, inlining, and rendering."""
        fp = norm_rel_path(nd.file_path)
        s_ln = max(1, int(nd.start_line or 1))
        e_ln = max(s_ln, int(nd.end_line or s_ln))
        sym = (nd.name or nd.node_id or "").strip()
        return fp, s_ln, e_ln, sym

    def _safe_client_abs(self, rel_path: str) -> Optional[str]:
        norm = norm_rel_path(rel_path)
        if not norm:
            return None
        cand = os.path.normpath(os.path.join(self.client_root, norm))
        return cand if is_path_within(self.client_root, cand) and os.path.isfile(cand) else None

    def _load_frontend_section(
        self,
        payload: AnalyzePayload,
        observed: Dict[str, List[Tuple[int, int]]],
    ) -> Tuple[str, int]:
        """Lazily read and fairly budget ONLY private `payload.files` (strictly excludes `widget_refs`)."""
        widget_files = {os.path.normcase(w.file) for w in payload.widget_refs if w.file}
        blocks: List[Tuple[str, str, int, List[str]]] = []

        for fspec in payload.files:
            if not fspec.path or os.path.normcase(fspec.path) in widget_files:
                continue
            abs_p = self._safe_client_abs(fspec.path)
            if not abs_p:
                continue
            all_lines = self.client_index.read_lines(abs_p)
            if not all_lines:
                continue
            if fspec.lines is not None:
                s_ln = max(1, int(fspec.lines[0]))
                e_ln = min(len(all_lines), int(fspec.lines[1]))
                if s_ln > e_ln:
                    continue
                sliced = all_lines[s_ln - 1 : e_ln]
                key = f"{fspec.path}:{s_ln}-{e_ln}"
            else:
                s_ln = 1
                sliced = all_lines
                key = fspec.path
            blocks.append((key, fspec.path, s_ln, sliced))

        if not blocks:
            return "本任务无私有前端源码文件。", 0

        needs = {
            key: max(16, sum(est_tokens(f"{s_ln + i}: {ln}") + 1 for i, ln in enumerate(sliced)))
            for key, _, s_ln, sliced in blocks
        }
        alloc = allocate_token_budget(needs, self.budget_profile.max_frontend_tokens)
        parts: List[str] = []
        trunc_cnt = 0
        for key, rel, s_ln, sliced in blocks:
            tok_cap = alloc.get(key, 0)
            if tok_cap <= 0:
                trunc_cnt += 1
                continue
            rendered, kept_end, is_trunc = _render_numbered_by_token_budget(
                sliced,
                display_start_line=s_ln,
                token_budget=tok_cap,
                truncation_hint="// ... (前端私有源码已按预算截断，可按需调用 read_code_lines 补读)",
            )
            if rendered:
                if kept_end >= s_ln:
                    self._record_range(observed, rel, s_ln, kept_end)
                lang = fence_language_for_path(rel)
                orig_end = s_ln + len(sliced) - 1
                disp_end = kept_end if kept_end >= s_ln else s_ln
                trunc_note = f"（已截断，原止 L{orig_end}）" if is_trunc else ""
                parts.append(f"#### `{rel}` (L{s_ln}-L{disp_end}{trunc_note})\n```{lang}\n{rendered}\n```")
            if is_trunc:
                trunc_cnt += 1
        return "\n\n".join(parts) if parts else "本任务无私有前端源码文件。", trunc_cnt

    def _slice_target(self, tgt: ResolvedTarget) -> BackendSlice:
        if not tgt.matched:
            return self.graph_store.create_external_slice(tgt.path, tgt.method)
        if tgt.target_kind == "route":
            return self.graph_store.slice_by_route(
                {
                    "id": tgt.target_id, "name": tgt.display_endpoint, "method": tgt.method,
                    "path": tgt.path, "file_path": tgt.controller_file, "start_line": tgt.controller_line,
                    "language": tgt.language,
                },
                max_depth=6,
            )
        return self.graph_store.slice_by_symbol(
            {
                "target_id": tgt.target_id, "target_kind": tgt.target_kind, "target_name": tgt.path,
                "target_file": tgt.controller_file, "target_start_line": tgt.controller_line,
                "target_language": tgt.language, "method": tgt.method, "path": tgt.path,
                "synthesized_by": tgt.synthesized_by or "cross-tier", "registered_at": tgt.registered_at,
            },
            max_depth=4,
        )

    @staticmethod
    def _is_xml_node(nd: CallTreeNode) -> bool:
        return (nd.file_path or "").lower().endswith(".xml") or (nd.kind or "").lower() == "sql_mapper"

    @staticmethod
    def _is_exec_node(nd: CallTreeNode) -> bool:
        return (nd.kind or "").lower() in EXECUTABLE_NODE_KINDS and not TaskContextLoader._is_xml_node(nd)

    @staticmethod
    def _format_static_table_schemas(slices: Sequence[BackendSlice], *, token_cap: int) -> str:
        """Order-independent canonical merge and rendering of static ORM/DDL `table_schemas`."""
        grouped: Dict[str, List[Any]] = {}
        for bslice in slices:
            for ts in bslice.table_schemas or ():
                tname = (getattr(ts, "table_name", "") or "").strip()
                if tname:
                    grouped.setdefault(tname.lower(), []).append(ts)
        if not grouped:
            return ""

        def _schema_rank(ts: Any) -> Tuple[int, int, int, int, str, str]:
            tn = (getattr(ts, "table_name", "") or "").strip()
            cols = [c.strip() for c in (getattr(ts, "key_columns", None) or ()) if c and c.strip()]
            return (
                0 if tn.islower() else 1,
                0 if (getattr(ts, "entity_name", "") or "").strip() else 1,
                0 if (getattr(ts, "primary_key", "") or "").strip() else 1,
                -len(cols),
                tn,
                norm_rel_path(getattr(ts, "source_anchor", "") or ""),
            )

        merged: Dict[str, Dict[str, Any]] = {}
        order = sorted(grouped.keys())
        for tk in order:
            items = sorted(grouped[tk], key=_schema_rank)
            rec: Dict[str, Any] = {
                "table_name": (getattr(items[0], "table_name", "") or "").strip(),
                "entity_name": "",
                "primary_key": "",
                "key_columns": [],
                "constraints": [],
                "source_anchor": "",
            }
            for ts in items:
                ent = (getattr(ts, "entity_name", "") or "").strip()
                pk = (getattr(ts, "primary_key", "") or "").strip()
                anc = norm_rel_path(getattr(ts, "source_anchor", "") or "")
                if not rec["entity_name"] and ent:
                    rec["entity_name"] = ent
                if not rec["primary_key"] and pk:
                    rec["primary_key"] = pk
                if not rec["source_anchor"] and anc:
                    rec["source_anchor"] = anc
                for col in getattr(ts, "key_columns", None) or ():
                    c = (col or "").strip()
                    if c and c not in rec["key_columns"]:
                        rec["key_columns"].append(c)
                cons = (getattr(ts, "constraints", "") or "").strip()
                if cons and cons not in rec["constraints"]:
                    rec["constraints"].append(cons)
            merged[tk] = rec

        cap = max(120, int(token_cap))
        lines: List[str] = ["#### 静态物理表结构定义（ORM / DDL 实证，`table_schemas` 请原样复用表名与实证列）"]
        used = est_tokens(lines[0])
        omitted = 0
        for tk in order:
            rec = merged[tk]
            cons_str = "; ".join(rec["constraints"])
            meta_parts = [
                f"实体=`{rec['entity_name']}`" if rec["entity_name"] else "",
                f"主键=`{rec['primary_key']}`" if rec["primary_key"] else "",
                f"关键列={', '.join(rec['key_columns'][:16])}" if rec["key_columns"] else "",
                f"约束={cons_str}" if cons_str else "",
                f"来源=`{rec['source_anchor']}`" if rec["source_anchor"] else "",
            ]
            meta_str = " | ".join(p for p in meta_parts if p)
            line = f"- `{rec['table_name']}`" + (f" ({meta_str})" if meta_str else "")
            ltok = est_tokens(line) + 1
            if len(lines) > 1 and used + ltok > cap:
                omitted += 1
                continue
            lines.append(line)
            used += ltok
        if omitted:
            lines.append(f"- ... (另有 {omitted} 张静态表因预算省略)")
        return "\n".join(lines)

    def _load_backend_section(
        self,
        payload: AnalyzePayload,
        observed: Dict[str, List[Tuple[int, int]]],
    ) -> Tuple[str, List[BackendSlice], int, int, int]:
        """Lazily slice `payload.targets` and render within `max_backend_tokens` via 3-pass Round-Robin + static table schemas."""
        if not payload.targets:
            return "本任务无关联后端接口（纯界面交互任务）。", [], 0, 0, 0

        ordered_targets = sorted(
            payload.targets,
            key=lambda t: (0 if (t.matched and t.is_write) else (1 if t.matched else 2), t.method, t.path),
        )
        slices = [self._slice_target(t) for t in ordered_targets]
        unmatched_cnt = sum(1 for t in ordered_targets if not t.matched)

        def _has_real_snippet(snippet: Optional[str]) -> bool:
            s = (snippet or "").strip()
            return bool(s and not s.startswith("// [文件未在磁盘找到:"))

        node_chain_refs: Dict[Tuple[str, int, int, str], Set[int]] = {}
        for idx, bslice in enumerate(slices):
            for nd in bslice.call_tree:
                if not _has_real_snippet(nd.code_snippet) or not nd.file_path:
                    continue
                node_chain_refs.setdefault(self._node_key(nd), set()).add(idx)

        shared_keys = {k for k, refs in node_chain_refs.items() if len(refs) >= 2}
        inlined_keys: Set[Tuple[str, int, int, str]] = set()
        inlined_exec_spans: Dict[str, List[Tuple[int, int]]] = {}
        max_be_tok = self.budget_profile.max_backend_tokens
        max_snip_tok = self.budget_profile.max_single_snippet_tokens
        schema_block = self._format_static_table_schemas(slices, token_cap=min(1_500, max(400, max_be_tok // 5)))
        used_tokens = est_tokens(schema_block) if schema_block else 0
        trunc_cnt = 0
        unread_cnt = 0

        chain_blocks: List[List[str]] = [[] for _ in slices]
        shared_blocks: List[str] = []

        def _try_inline(nd: CallTreeNode, dest: List[str], *, is_exec: bool = False, extra_budget_left: Optional[int] = None) -> int:
            nonlocal used_tokens, trunc_cnt
            key = self._node_key(nd)
            fp, s_ln, e_ln, _ = key
            if not fp or key in inlined_keys or not _has_real_snippet(nd.code_snippet):
                return 0
            lines = nd.code_snippet.splitlines()
            rendered, kept_end, is_trunc = _render_numbered_by_token_budget(
                lines,
                display_start_line=s_ln,
                token_budget=max_snip_tok,
                truncation_hint="// ... (单片段已按预算截断，可按需调用 read_code_lines 补读)",
            )
            if not rendered:
                return 0
            lang = fence_language_for_path(fp)
            disp_end = kept_end if kept_end >= s_ln else s_ln
            trunc_note = f"（已截断，原止 L{e_ln}）" if is_trunc else ""
            block = f"##### `{nd.name}` (`{fp}:{s_ln}-{disp_end}`{trunc_note})\n```{lang}\n{rendered}\n```"
            btok = est_tokens(block)
            if used_tokens > 0 and used_tokens + btok > max_be_tok:
                return 0
            if extra_budget_left is not None and btok > extra_budget_left:
                return 0
            used_tokens += btok
            inlined_keys.add(key)
            if kept_end >= s_ln:
                self._record_range(observed, fp, s_ln, kept_end)
                if is_exec:
                    self._record_range(inlined_exec_spans, fp, s_ln, kept_end)
            if is_trunc:
                trunc_cnt += 1
            dest.append(block)
            return btok

        # 1. Strict BFS by depth across chains; within the same depth, inline shared executable methods before private ones
        exec_candidates: Dict[Tuple[str, int, int, str], Tuple[int, int, int, CallTreeNode, bool]] = {}
        for idx, bslice in enumerate(slices):
            for nd in bslice.call_tree:
                if not self._is_exec_node(nd) or not _has_real_snippet(nd.code_snippet) or not nd.file_path:
                    continue
                k = self._node_key(nd)
                is_shared = k in shared_keys
                cand = (int(nd.depth), 0 if is_shared else 1, idx, nd, is_shared)
                prev = exec_candidates.get(k)
                if prev is None or (cand[0], cand[1], cand[2]) < (prev[0], prev[1], prev[2]):
                    exec_candidates[k] = cand

        for _, (_, _, idx, nd, is_shared) in sorted(exec_candidates.items(), key=lambda kv: (kv[1][0], kv[1][1], kv[1][2], kv[0])):
            _try_inline(nd, shared_blocks if is_shared else chain_blocks[idx], is_exec=True)

        # 2. Non-executable nodes: XML mappings first, then type/constant nodes sorted by (min_depth, span_lines) under a 25% sub-budget
        xml_candidates: Dict[Tuple[str, int, int, str], Tuple[int, int, int, CallTreeNode, bool]] = {}
        type_candidates: Dict[Tuple[str, int, int, str], Tuple[int, int, int, int, CallTreeNode, bool]] = {}
        for idx, bslice in enumerate(slices):
            for nd in bslice.call_tree:
                k = self._node_key(nd)
                if k in inlined_keys or not _has_real_snippet(nd.code_snippet) or not nd.file_path:
                    continue
                fp, s_ln, e_ln, _ = k
                is_shared = k in shared_keys
                if self._is_xml_node(nd):
                    cand_x = (int(nd.depth), 0 if is_shared else 1, idx, nd, is_shared)
                    prev_x = xml_candidates.get(k)
                    if prev_x is None or (cand_x[0], cand_x[1], cand_x[2]) < (prev_x[0], prev_x[1], prev_x[2]):
                        xml_candidates[k] = cand_x
                else:
                    span_lines = max(1, e_ln - s_ln + 1)
                    cand_t = (int(nd.depth), span_lines, 0 if is_shared else 1, idx, nd, is_shared)
                    prev_t = type_candidates.get(k)
                    if prev_t is None or (cand_t[0], cand_t[1], cand_t[2], cand_t[3]) < (prev_t[0], prev_t[1], prev_t[2], prev_t[3]):
                        type_candidates[k] = cand_t

        for _, (_, _, idx, nd, is_shared) in sorted(xml_candidates.items(), key=lambda kv: (kv[1][0], kv[1][1], kv[1][2], kv[0])):
            _try_inline(nd, shared_blocks if is_shared else chain_blocks[idx])

        def _exec_coverage_ratio(fp: str, s_ln: int, e_ln: int) -> float:
            spans = inlined_exec_spans.get(fp)
            if not spans or e_ln < s_ln:
                return 0.0
            covered = 0
            for rs, re_ln in spans:
                lo, hi = max(s_ln, rs), min(e_ln, re_ln)
                if hi >= lo:
                    covered += hi - lo + 1
            return covered / float(e_ln - s_ln + 1)

        non_exec_cap = max(800, max_be_tok // 4)
        non_exec_used = 0
        for k, (depth_v, span_lines, _, idx, nd, is_shared) in sorted(
            type_candidates.items(), key=lambda kv: (kv[1][0], kv[1][1], kv[1][2], kv[0])
        ):
            fp, s_ln, e_ln, _ = k
            if span_lines >= 20 and _exec_coverage_ratio(fp, s_ln, e_ln) >= 0.50:
                continue
            left = non_exec_cap - non_exec_used
            if left <= 0:
                break
            spent = _try_inline(nd, shared_blocks if is_shared else chain_blocks[idx], extra_budget_left=left)
            if spent > 0:
                non_exec_used += spent

        sections: List[str] = []
        for idx, (tgt, bslice) in enumerate(zip(ordered_targets, slices), 1):
            rw = "WRITE" if tgt.is_write else "READ"
            callsite = f" | 前端调用: `{tgt.source_file}:{tgt.source_line}`" if (tgt.source_file and tgt.source_line) else ""
            if not tgt.matched:
                sections.append(f"#### 链路 {idx}: `{tgt.display_endpoint}` [{rw} | 契约推演]{callsite}\n- 无本地后端源码切片，请按前端契约推演并标注 `【契约推演】`。")
                continue
            hdr = f"#### 链路 {idx}: `{tgt.display_endpoint}` [{rw} | 源码实证]{callsite}"
            body_parts = [hdr, *chain_blocks[idx - 1]]
            seen_chain_refs: Set[Tuple[str, int, int, str]] = set()
            shared_ref_names: List[str] = []
            for nd in bslice.call_tree:
                k = self._node_key(nd)
                fp, s_ln, e_ln, _ = k
                if not fp or k in seen_chain_refs:
                    continue
                seen_chain_refs.add(k)
                if k in shared_keys:
                    if k in inlined_keys:
                        label = f"`{nd.name}`" if nd.name else f"`{fp}:{s_ln}`"
                        if label not in shared_ref_names:
                            shared_ref_names.append(label)
                    elif self._is_exec_node(nd) or self._is_xml_node(nd):
                        unread_cnt += 1
                        body_parts.append(f"- [仅索引·未内联源码·严禁直接引用] `{nd.name}` (`{fp}:{s_ln}-{e_ln}`)")
                elif k not in inlined_keys and (self._is_exec_node(nd) or self._is_xml_node(nd)):
                    unread_cnt += 1
                    body_parts.append(f"- [仅索引·未内联源码·严禁直接引用] `{nd.name}` (`{fp}:{s_ln}-{e_ln}`)")
            if shared_ref_names:
                body_parts.append("- 共享片段引用（详见文末共享片段节）: " + ", ".join(shared_ref_names))
            sections.append("\n\n".join(body_parts))

        if shared_blocks:
            sections.append("#### 跨链路共享后端片段（仅内联一次）\n\n" + "\n\n".join(shared_blocks))

        if schema_block:
            sections.append(schema_block)

        return "\n\n".join(sections), slices, trunc_cnt, unread_cnt, unmatched_cnt

    def _format_actions_section(self, payload: AnalyzePayload) -> str:
        lines: List[str] = []
        if payload.mandatory_actions:
            lines.append("- **本任务必须覆盖的活跃操作按钮**（名称严格沿用源码文案）:")
            for act in payload.mandatory_actions:
                loc = f"{act.file}:{act.line}" if (act.file and act.line) else act.file
                meta = [
                    f"位置={act.position}" if act.position else "",
                    f"句柄={act.handler}" if act.handler else "",
                    f"接口={act.api_ref}" if act.api_ref else "",
                    f"权限={act.permission}" if act.permission else "",
                    f"来源={act.origin}" if act.origin != "local" else "",
                    f"组件=<{act.widget_tag}>" if act.widget_tag else "",
                    loc,
                ]
                meta_str = " | ".join(m for m in meta if m)
                lines.append(f"  * 「{act.name}」" + (f" ({meta_str})" if meta_str else ""))
        if payload.commented_actions:
            names = "、".join(f"「{a.name}」" for a in payload.commented_actions[:12])
            lines.append(f"- **已注释/禁用按钮（严禁写入正式功能按钮表）**: {names}")
        if payload.widget_refs:
            lines.append("- **页面共用组件指针（严禁假设未读实现；如需核实细节请用工具按需补读）**:")
            for wr in payload.widget_refs:
                tag = f"<{wr.tag}> " if wr.tag else ""
                summary = f" — {wr.summary}" if wr.summary else ""
                lines.append(f"  * {tag}`{wr.file}`{summary}")
        return "\n".join(lines) if lines else "- 无声明式按钮清单"

    def _format_skeleton_section(self, payload: AnalyzePayload) -> str:
        lines: List[str] = []
        if payload.targets:
            lines.append("- **已锁定接口主键 (`api_contracts[].endpoint` 原样复用)**:")
            for t in payload.targets:
                lines.append(f"  * `{t.display_endpoint}` [{'源码实证' if t.matched else '契约推演'}]")
        if payload.permissions:
            lines.append("- **权限标识**: " + ", ".join(f"`{p}`" for p in payload.permissions))
        if payload.dict_codes:
            hint = self.dict_catalog.format_for_prompt(payload.dict_codes) if (self.dict_catalog is not None and hasattr(self.dict_catalog, "format_for_prompt")) else ""
            lines.append(hint if hint else ("- **引用字典编码**: " + ", ".join(f"`{d}`" for d in payload.dict_codes)))
        return "\n".join(lines) if lines else "- 无锁定接口骨架"

    def load_analyze_context(self, task: TaskSpec) -> LoadedTaskContext:
        """Lazily load and format prompt context for a single cache-miss `AnalyzeTask`."""
        if task.kind != "analyze" or task.analyze is None:
            raise ValueError(f"TaskContextLoader 仅支持 AnalyzeTask，收到 kind={task.kind!r}")
        payload = task.analyze
        observed: Dict[str, List[Tuple[int, int]]] = {}

        frontend_text, fe_trunc = self._load_frontend_section(payload, observed)
        backend_text, slices, be_trunc, be_unread, unmatched_cnt = self._load_backend_section(payload, observed)

        header_lines = [
            f"## 功能分析任务: {payload.feature_title} (`{payload.feature_id}` | task=`{task.task_id}`)",
            f"- 所属模块: `{payload.module}` | 入口引用: `{payload.entry_ref or '无'}` | 覆盖闭环: {', '.join(payload.scope_titles or payload.scope_ids)}",
            f"- 角色定位: {'主 UI + 接口分析任务' if payload.is_primary_ui else '深层接口规则专精任务（共用 UI 按钮由同闭环主任务负责，请勿重复铺陈无关界面按钮）'}",
        ]
        if payload.sibling_summaries:
            header_lines.append("- 兄弟任务职责边界（严禁越界编写兄弟任务归属的接口与子用例）:")
            header_lines.extend(f"  * {sib}" for sib in payload.sibling_summaries)

        prompt_parts = [
            "\n".join(header_lines),
            "### 1. 界面操作与共用组件指针\n" + self._format_actions_section(payload),
            "### 2. 锁定接口骨架与先验字典\n" + self._format_skeleton_section(payload),
        ]
        if self.rules_text:
            prompt_parts.append("### 3. 工程编写规范\n" + self.rules_text)
        prompt_parts.append("### 4. 前端私有源码切片\n" + frontend_text)
        prompt_parts.append("### 5. 后端调用链源码切片\n" + backend_text)

        user_prompt = "\n\n".join(prompt_parts)
        return LoadedTaskContext(
            task_id=task.task_id,
            feature_id=task.feature_id,
            user_prompt=user_prompt,
            frontend_text=frontend_text,
            backend_text=backend_text,
            observed_ranges=observed,
            slices=slices,
            frontend_truncated_count=fe_trunc,
            backend_truncated_count=be_trunc,
            backend_unread_count=be_unread,
            unmatched_target_count=unmatched_cnt,
            est_prompt_tokens=est_tokens(user_prompt),
        )


__all__ = [
    "LoadedTaskContext",
    "TaskContextLoader",
]
