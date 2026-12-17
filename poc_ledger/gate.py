from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .schema import EvidenceAnchor, FactIndex, GateFinding, GateReport, PageRuleLedger, RuleAtom

_PLACEHOLDER_WORDS = {"无", "略", "同上", "详见代码", "n/a", "none", "todo", "-"}
_MAX_RULE_CHARS = 300


def merge_ranges(ranges: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    if not ranges:
        return []
    ordered = sorted((min(a, b), max(a, b)) for a, b in ranges)
    merged = [ordered[0]]
    for s, e in ordered[1:]:
        ps, pe = merged[-1]
        if s <= pe + 1:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def is_range_covered(
    observed: List[Tuple[int, int]],
    start_line: int,
    end_line: int,
    tolerance: int = 2,
) -> bool:
    for os_ln, oe_ln in merge_ranges(observed):
        if os_ln - tolerance <= start_line and end_line <= oe_ln + tolerance:
            return True
    return False


def _is_blank_or_placeholder(text: str) -> bool:
    norm = text.strip().lower()
    return (not norm) or (norm in _PLACEHOLDER_WORDS)


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


def _resolve_file_path(
    roots: List[Path],
    rel_path: str,
    *,
    client_root: Optional[Path] = None,
) -> Optional[Path]:
    clean = (rel_path or "").replace("\\", "/").lstrip("./")
    if not clean:
        return None
    candidates = [clean]
    if client_root is not None:
        cname = client_root.resolve().name.strip("/\\")
        if cname and clean.startswith(cname + "/"):
            stripped = clean[len(cname) + 1 :]
            if stripped:
                candidates.append(stripped)
    for cand_rel in candidates:
        for root in roots:
            resolved_root = root.resolve()
            full = (resolved_root / cand_rel).resolve()
            try:
                full.relative_to(resolved_root)
            except ValueError:
                continue
            if full.is_file():
                return full
    return None


def _canonical_path_key(
    roots: List[Path],
    rel_path: str,
    *,
    client_root: Optional[Path] = None,
) -> str:
    """Resolve rel_path against configured roots to a canonical physical file key when present on disk."""
    full = _resolve_file_path(roots, rel_path, client_root=client_root)
    if full is not None:
        return os.path.normcase(str(full)).replace("\\", "/")
    return (rel_path or "").replace("\\", "/").lstrip("./")


def _anchors_overlap(
    a_list: List[EvidenceAnchor],
    b_list: List[EvidenceAnchor],
    canon_fn: Optional[Callable[[str], str]] = None,
) -> bool:
    for a in a_list:
        afp = canon_fn(a.file_path) if canon_fn else a.file_path.replace("\\", "/").lstrip("./")
        for b in b_list:
            bfp = canon_fn(b.file_path) if canon_fn else b.file_path.replace("\\", "/").lstrip("./")
            if afp == bfp and a.start_line <= b.end_line and b.start_line <= a.end_line:
                return True
    return False


def _read_file_lines_from_roots(
    roots: List[Path],
    rel_path: str,
    *,
    client_root: Optional[Path] = None,
) -> Optional[List[str]]:
    full = _resolve_file_path(roots, rel_path, client_root=client_root)
    if full is not None:
        return full.read_text(encoding="utf-8", errors="replace").splitlines()
    return None


def _try_open_graph_store(repo_root: Path) -> Optional[Any]:
    db_path = repo_root / ".codegraph" / "codegraph.db"
    if not db_path.is_file():
        return None
    try:
        from case_builder.workspace.graph_store import GraphStore

        return GraphStore(str(repo_root.resolve()))
    except Exception:
        return None


def _anchor_matches_symbol(
    anc: EvidenceAnchor,
    lines: List[str],
    *,
    roots: List[Path],
    repo_root: Path,
    client_root: Optional[Path] = None,
    graph_store: Optional[Any],
    file_symbols_cache: Dict[str, List[Dict[str, Any]]],
) -> bool:
    sym = (anc.symbol or "").strip().split(".")[-1].split("#")[-1].strip()
    if not sym:
        return True
    sym_re = re.compile(rf"(?<![\w$]){re.escape(sym)}(?![\w$])")

    # 1. Local window match (covers method headers and inline symbol references)
    lo = max(0, anc.start_line - 4)
    hi = min(len(lines), anc.end_line + 3)
    if sym_re.search("\n".join(lines[lo:hi])):
        return True

    norm_fp = anc.file_path.replace("\\", "/").lstrip("./")
    resolved_file = _resolve_file_path(roots, anc.file_path, client_root=client_root)
    graph_fp = norm_fp
    if resolved_file is not None:
        try:
            graph_fp = resolved_file.relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            pass

    # 2. Enclosing AST node check via CodeGraph when indexed
    if graph_store is not None and graph_store.is_indexed():
        if graph_fp not in file_symbols_cache:
            try:
                file_symbols_cache[graph_fp] = list(
                    graph_store.get_file_symbols(graph_fp, limit=500) or []
                )
            except Exception:
                file_symbols_cache[graph_fp] = []
        for node in file_symbols_cache[graph_fp]:
            ns = int(node.get("start_line") or 0)
            ne = int(node.get("end_line") or 0)
            nname = str(node.get("name") or "").split(".")[-1].split("#")[-1].strip()
            if ns <= anc.start_line <= ne and nname == sym:
                return True
        try:
            enc = graph_store.find_enclosing_node(graph_fp, anc.start_line)
        except Exception:
            enc = None
        if enc:
            es = max(1, int(enc[0]))
            hdr = "\n".join(lines[max(0, es - 1) : min(len(lines), es + 3)])
            if sym_re.search(hdr):
                return True

    # 3. Fallback upward declaration scan when CodeGraph is unavailable
    decl_re = re.compile(
        rf"(?:\b(?:class|interface|enum|record|struct|trait|def|func|fn|function)\s+{re.escape(sym)}\b"
        rf"|^(?:public|private|protected|static|final|abstract|synchronized|async|override|export|default)\b"
        rf"[^;=]*?(?<![\w$.]){re.escape(sym)}\s*\()"
    )
    scan_lo = max(0, anc.start_line - 150)
    for idx in range(anc.start_line - 1, scan_lo - 1, -1):
        raw = lines[idx].strip()
        if not raw or raw.startswith(("//", "/*", "*", "#", "--")):
            continue
        if decl_re.search(raw):
            return True

    return False


def validate_ledger(
    ledger: PageRuleLedger,
    fact_index: FactIndex,
    repo_root: Path,
    *,
    client_root: Optional[Path] = None,
    line_reader: Optional[Callable[[str], Optional[List[str]]]] = None,
    graph_store: Optional[Any] = None,
    enforce_observed: bool = True,
) -> GateReport:
    """S3 Gate: deterministic G1-G5 checks + exact reflow_action_ids for S3 -> S2 feedback."""
    findings: List[GateFinding] = []
    patch_targets: List[Dict[str, str]] = []
    reflow_action_ids: Set[str] = set()
    file_cache: Dict[str, Optional[List[str]]] = {}
    canon_cache: Dict[str, str] = {}
    file_symbols_cache: Dict[str, List[Dict[str, Any]]] = {}
    roots = [repo_root] + ([client_root] if client_root else [])
    active_graph = graph_store if graph_store is not None else _try_open_graph_store(repo_root)

    def get_canon_key(fp: str) -> str:
        if fp not in canon_cache:
            canon_cache[fp] = _canonical_path_key(roots, fp, client_root=client_root)
        return canon_cache[fp]

    def get_lines(fp: str) -> Optional[List[str]]:
        if fp not in file_cache:
            file_cache[fp] = (
                line_reader(fp)
                if line_reader
                else _read_file_lines_from_roots(roots, fp, client_root=client_root)
            )
        return file_cache[fp]

    # Canonicalize observed ranges against configured roots so paths relative to
    # repo_root and client_root always align to the exact same physical file.
    canon_observed: Dict[str, List[Tuple[int, int]]] = {}
    for fp, spans in ledger.observed_ranges.items():
        ck = get_canon_key(fp)
        canon_observed[ck] = merge_ranges([*canon_observed.get(ck, []), *spans])

    canon_observed_by_action: Dict[str, Dict[str, List[Tuple[int, int]]]] = {}
    for aid, fp_map in ledger.observed_ranges_by_action.items():
        act_canon: Dict[str, List[Tuple[int, int]]] = {}
        for fp, spans in fp_map.items():
            ck = get_canon_key(fp)
            act_canon[ck] = merge_ranges([*act_canon.get(ck, []), *spans])
        canon_observed_by_action[aid] = act_canon

    # Strict UI observation isolation: UI_xx anchors validate ONLY against ui_observed_ranges
    # (never borrowing S2 backend ranges from page-level observed_ranges).
    canon_ui_observed: Dict[str, List[Tuple[int, int]]] = {}
    for fp, spans in ledger.ui_observed_ranges.items():
        ck = get_canon_key(fp)
        canon_ui_observed[ck] = merge_ranges([*canon_ui_observed.get(ck, []), *spans])

    # Canonicalized backend endpoint entry spans for deterministic CROSS_ENDPOINT_ANCHOR guard.
    endpoint_entry_spans: List[Tuple[str, int, int, str]] = []
    for ep in fact_index.endpoints:
        if ep.entry_file and ep.entry_start_line >= 1:
            ep_end = (
                ep.entry_end_line
                if ep.entry_end_line >= ep.entry_start_line
                else ep.entry_start_line
            )
            endpoint_entry_spans.append(
                (get_canon_key(ep.entry_file), ep.entry_start_line, ep_end, f"{ep.method} {ep.path}")
            )

    ctx_ids: Set[str] = {c.context_id for c in ledger.shared_contexts}
    behavior_map = {b.action_id: b for b in ledger.behaviors}
    rules_by_action: Dict[str, List[RuleAtom]] = {aid: [] for aid in behavior_map}
    seen_rule_ids: Set[str] = set()
    total_anchors = 0
    valid_anchors = 0
    has_per_action_observed = bool(canon_observed_by_action)
    has_observed_trace = bool(canon_observed) or has_per_action_observed

    def _mark_rule_reflow(rule: RuleAtom) -> None:
        for aid in rule.action_ids:
            if aid in behavior_map:
                reflow_action_ids.add(aid)

    for rule in ledger.rules:
        if rule.rule_id in seen_rule_ids:
            findings.append(
                GateFinding(
                    gate="G4",
                    severity="ERROR",
                    code="DUPLICATE_RULE_ID",
                    target_id=rule.rule_id,
                    message=f"重复的 rule_id: {rule.rule_id}",
                )
            )
            _mark_rule_reflow(rule)
        seen_rule_ids.add(rule.rule_id)

        for field_name in ("condition", "constraint_or_logic", "outcome"):
            if _is_blank_or_placeholder(getattr(rule, field_name)):
                findings.append(
                    GateFinding(
                        gate="G3",
                        severity="ERROR",
                        code="INCOMPLETE_RULE_FIELD",
                        target_id=rule.rule_id,
                        message=f"规则缺少有效字段: {field_name}",
                    )
                )
                patch_targets.append(
                    {"target_id": rule.rule_id, "reason": f"补全 {field_name}"}
                )
                _mark_rule_reflow(rule)

        total_len = (
            len(rule.condition) + len(rule.constraint_or_logic) + len(rule.outcome)
        )
        if total_len > _MAX_RULE_CHARS:
            findings.append(
                GateFinding(
                    gate="G3",
                    severity="WARNING",
                    code="COMPOSITE_RULE_TOO_LONG",
                    target_id=rule.rule_id,
                    message=f"规则三段总长 {total_len} 字超过 {_MAX_RULE_CHARS}，建议拆分为原子规则",
                )
            )

        if not rule.action_ids:
            findings.append(
                GateFinding(
                    gate="G3",
                    severity="ERROR",
                    code="RULE_NO_ACTION",
                    target_id=rule.rule_id,
                    message="规则未绑定任何 action_id",
                )
            )
        for aid in rule.action_ids:
            if aid not in behavior_map:
                findings.append(
                    GateFinding(
                        gate="G3",
                        severity="ERROR",
                        code="DANGLING_ACTION_REF",
                        target_id=rule.rule_id,
                        message=f"引用了不存在的 action_id: {aid}",
                    )
                )
            else:
                rules_by_action[aid].append(rule)

        for cid in rule.shared_context_refs:
            if cid not in ctx_ids:
                findings.append(
                    GateFinding(
                        gate="G3",
                        severity="ERROR",
                        code="DANGLING_CTX_REF",
                        target_id=rule.rule_id,
                        message=f"引用了不存在的 shared_context: {cid}",
                    )
                )
                _mark_rule_reflow(rule)

        rule_valid_anchors = 0
        rule_unobserved_aids: Set[str] = set()
        valid_rule_aids = [aid for aid in rule.action_ids if aid in behavior_map]

        for anc in rule.anchors:
            total_anchors += 1
            if anc.start_line < 1 or anc.end_line < anc.start_line:
                findings.append(
                    GateFinding(
                        gate="G1",
                        severity="ERROR",
                        code="INVALID_LINE_RANGE",
                        target_id=rule.rule_id,
                        message=f"非法行区间: {anc.file_path}:{anc.start_line}-{anc.end_line}",
                    )
                )
                _mark_rule_reflow(rule)
                continue
            lines = get_lines(anc.file_path)
            if lines is None:
                findings.append(
                    GateFinding(
                        gate="G1",
                        severity="ERROR",
                        code="ANCHOR_FILE_NOT_FOUND",
                        target_id=rule.rule_id,
                        message=f"锚点文件不存在: {anc.file_path}",
                    )
                )
                _mark_rule_reflow(rule)
                continue
            if anc.end_line > len(lines):
                findings.append(
                    GateFinding(
                        gate="G1",
                        severity="ERROR",
                        code="ANCHOR_LINE_OUT_OF_BOUNDS",
                        target_id=rule.rule_id,
                        message=(
                            f"行号越界: {anc.file_path}:{anc.start_line}-{anc.end_line} "
                            f"(总行数 {len(lines)})"
                        ),
                    )
                )
                _mark_rule_reflow(rule)
                continue
            if enforce_observed and has_observed_trace:
                norm_fp = anc.file_path.replace("\\", "/").lstrip("./")
                anc_ck = get_canon_key(anc.file_path)
                if has_per_action_observed and valid_rule_aids:
                    unobserved_aids = [
                        aid
                        for aid in valid_rule_aids
                        if not is_range_covered(
                            canon_observed_by_action.get(aid, {}).get(anc_ck, []),
                            anc.start_line,
                            anc.end_line,
                        )
                    ]
                    if unobserved_aids:
                        findings.append(
                            GateFinding(
                                gate="G1",
                                severity="ERROR",
                                code="ANCHOR_LINE_UNOBSERVED",
                                target_id=rule.rule_id,
                                message=(
                                    f"锚点区间未经动作 {', '.join(unobserved_aids)} 实际读取: "
                                    f"{norm_fp}:{anc.start_line}-{anc.end_line}"
                                ),
                            )
                        )
                        for aid in unobserved_aids:
                            reflow_action_ids.add(aid)
                            rule_unobserved_aids.add(aid)
                        continue
                else:
                    obs = canon_observed.get(anc_ck, [])
                    if not is_range_covered(obs, anc.start_line, anc.end_line):
                        findings.append(
                            GateFinding(
                                gate="G1",
                                severity="ERROR",
                                code="ANCHOR_LINE_UNOBSERVED",
                                target_id=rule.rule_id,
                                message=(
                                    f"锚点区间未经工具实际读取: "
                                    f"{norm_fp}:{anc.start_line}-{anc.end_line}"
                                ),
                            )
                        )
                        _mark_rule_reflow(rule)
                        continue
            if anc.tier != "frontend" and endpoint_entry_spans and valid_rule_aids:
                allowed_eps: Set[str] = set()
                for aid in valid_rule_aids:
                    allowed_eps.update(behavior_map[aid].api_endpoints)
                if allowed_eps:
                    anc_ck = get_canon_key(anc.file_path)
                    hit_own_ep = False
                    hit_other_eps: List[str] = []
                    for ef_ck, est, een, ep_key in endpoint_entry_spans:
                        if ef_ck == anc_ck and not (anc.end_line < est or anc.start_line > een):
                            if ep_key in allowed_eps:
                                hit_own_ep = True
                            else:
                                hit_other_eps.append(ep_key)
                    if hit_other_eps and not hit_own_ep:
                        other_str = ", ".join(dict.fromkeys(hit_other_eps))
                        findings.append(
                            GateFinding(
                                gate="G2",
                                severity="ERROR",
                                code="CROSS_ENDPOINT_ANCHOR",
                                target_id=rule.rule_id,
                                message=(
                                    f"后端规则锚点跨接口越界：{anc.file_path}:{anc.start_line}-{anc.end_line} "
                                    f"落在其他接口 [{other_str}] 入口区间内，不属于当前动作允许接口 {sorted(allowed_eps)}"
                                ),
                            )
                        )
                        _mark_rule_reflow(rule)
                        continue
            if anc.symbol and anc.symbol.strip():
                if not _anchor_matches_symbol(
                    anc,
                    lines,
                    roots=roots,
                    repo_root=repo_root,
                    client_root=client_root,
                    graph_store=active_graph,
                    file_symbols_cache=file_symbols_cache,
                ):
                    sym = anc.symbol.strip().split(".")[-1]
                    findings.append(
                        GateFinding(
                            gate="G1",
                            severity="WARNING",
                            code="ANCHOR_SYMBOL_MISMATCH",
                            target_id=rule.rule_id,
                            message=(
                                f"锚点区间及所属外层方法均未匹配到符号 {sym}: "
                                f"{anc.file_path}:{anc.start_line}-{anc.end_line}"
                            ),
                        )
                    )
            rule_valid_anchors += 1
            valid_anchors += 1

        if rule_valid_anchors == 0:
            # When per-action observation check already isolated the failing action(s),
            # avoid blaming sibling actions that DID observe the anchor.
            if rule_unobserved_aids and valid_rule_aids and len(rule_unobserved_aids) < len(valid_rule_aids):
                pass
            else:
                findings.append(
                    GateFinding(
                        gate="G1",
                        severity="ERROR",
                        code="MISSING_VALID_EVIDENCE",
                        target_id=rule.rule_id,
                        message="规则缺少任何有效的源码证据锚点",
                    )
                )
                patch_targets.append(
                    {"target_id": rule.rule_id, "reason": "补齐有效文件与行号锚点"}
                )
                if rule_unobserved_aids:
                    reflow_action_ids.update(rule_unobserved_aids)
                else:
                    _mark_rule_reflow(rule)

    covered_labels: Set[str] = set()
    for b in ledger.behaviors:
        if b.ui_label and b.ui_label.strip():
            covered_labels.add(b.ui_label.strip())
        for lbl in b.covered_ui_labels:
            if lbl and lbl.strip():
                covered_labels.add(lbl.strip())
    for fa in fact_index.frontend_actions:
        label = fa.get("ui_label", "").strip()
        if label and label not in covered_labels:
            findings.append(
                GateFinding(
                    gate="G2",
                    severity="ERROR",
                    code="UNCOVERED_FRONTEND_ACTION",
                    target_id=label,
                    message=f"前端交互动作未映射到 BehaviorUnit (ui_label/covered_ui_labels): {label} ({fa.get('site', '')})",
                )
            )
            patch_targets.append(
                {
                    "target_id": label,
                    "reason": f"在 S1a 规划期将前端动作 {label} 映射到对应 BehaviorUnit.covered_ui_labels",
                }
            )

    covered_apis = {ep for b in ledger.behaviors for ep in b.api_endpoints}
    for ep in fact_index.endpoints:
        key = f"{ep.method} {ep.path}"
        if key not in covered_apis:
            findings.append(
                GateFinding(
                    gate="G2",
                    severity="ERROR",
                    code="UNASSIGNED_API",
                    target_id=key,
                    message=f"已匹配后端接口未归属任何动作: {key}",
                )
            )
            patch_targets.append(
                {
                    "target_id": key,
                    "reason": f"将接口 {key} 归属到对应动作并补读核心规则",
                }
            )

    write_actions = [b for b in ledger.behaviors if b.is_write_op]
    write_covered = 0
    for b in write_actions:
        if not rules_by_action.get(b.action_id):
            findings.append(
                GateFinding(
                    gate="G2",
                    severity="ERROR",
                    code="WRITE_ACTION_NO_RULE",
                    target_id=b.action_id,
                    message=f"写操作动作缺少规则: {b.name} ({b.api_endpoints})",
                )
            )
            patch_targets.append(
                {
                    "target_id": b.action_id,
                    "reason": f"深挖写操作 {b.name} 的校验/状态/结果规则",
                }
            )
            reflow_action_ids.add(b.action_id)
        else:
            write_covered += 1

    # G4 duplicate rule detection: compare FULL normalized condition (no prefix truncation)
    # or overlapping anchors with identical normalized outcome within the same action/category/branch.
    bucket_rules: Dict[Tuple[Tuple[str, ...], str, bool], List[RuleAtom]] = {}
    for rule in ledger.rules:
        bucket_key = (
            tuple(sorted(rule.action_ids)),
            rule.category,
            rule.is_negative_branch,
        )
        prior_list = bucket_rules.setdefault(bucket_key, [])
        norm_cond = _normalize_text(rule.condition)
        norm_out = _normalize_text(rule.outcome)
        dup_of: Optional[str] = None
        for prev in prior_list:
            if norm_cond and norm_cond == _normalize_text(prev.condition):
                dup_of = prev.rule_id
                break
            if (
                norm_out
                and norm_out == _normalize_text(prev.outcome)
                and _anchors_overlap(rule.anchors, prev.anchors, canon_fn=get_canon_key)
            ):
                dup_of = prev.rule_id
                break
        if dup_of is not None:
            findings.append(
                GateFinding(
                    gate="G4",
                    severity="WARNING",
                    code="POTENTIAL_DUPLICATE_RULE",
                    target_id=rule.rule_id,
                    message=f"与 {dup_of} 在动作/类别及条件或锚点结果高度重合，建议合并",
                )
            )
        else:
            prior_list.append(rule)

    neg_count = sum(1 for r in ledger.rules if r.is_negative_branch)
    if write_actions and neg_count == 0:
        findings.append(
            GateFinding(
                gate="G5",
                severity="WARNING",
                code="ZERO_NEGATIVE_BRANCHES",
                target_id="LEDGER",
                message="存在写操作但异常/拦截分支规则数为 0，建议检查是否漏读校验逻辑",
            )
        )

    # --- Page-level UI Surfaces verification (strictly isolated canon_ui_observed) ---
    reflow_ui = False
    seen_surface_ids: Set[str] = set()
    total_ui_anchors = 0
    valid_ui_anchors = 0
    total_ui_items = 0

    def _validate_ui_anchor(anc: EvidenceAnchor, target_id: str) -> bool:
        nonlocal reflow_ui
        if anc.start_line < 1 or anc.end_line < anc.start_line:
            findings.append(
                GateFinding(
                    gate="G1",
                    severity="ERROR",
                    code="INVALID_LINE_RANGE",
                    target_id=target_id,
                    message=f"UI 锚点非法行区间: {anc.file_path}:{anc.start_line}-{anc.end_line}",
                )
            )
            reflow_ui = True
            return False
        lines = get_lines(anc.file_path)
        if lines is None:
            findings.append(
                GateFinding(
                    gate="G1",
                    severity="ERROR",
                    code="ANCHOR_FILE_NOT_FOUND",
                    target_id=target_id,
                    message=f"UI 锚点文件不存在: {anc.file_path}",
                )
            )
            reflow_ui = True
            return False
        if anc.end_line > len(lines):
            findings.append(
                GateFinding(
                    gate="G1",
                    severity="ERROR",
                    code="ANCHOR_LINE_OUT_OF_BOUNDS",
                    target_id=target_id,
                    message=(
                        f"UI 锚点行号越界: {anc.file_path}:{anc.start_line}-{anc.end_line} "
                        f"(总行数 {len(lines)})"
                    ),
                )
            )
            reflow_ui = True
            return False
        if enforce_observed:
            norm_fp = anc.file_path.replace("\\", "/").lstrip("./")
            anc_ck = get_canon_key(anc.file_path)
            if not is_range_covered(
                canon_ui_observed.get(anc_ck, []),
                anc.start_line,
                anc.end_line,
            ):
                findings.append(
                    GateFinding(
                        gate="G1",
                        severity="ERROR",
                        code="ANCHOR_LINE_UNOBSERVED",
                        target_id=target_id,
                        message=(
                            f"UI 锚点区间未经 S1c 实际读取: "
                            f"{norm_fp}:{anc.start_line}-{anc.end_line}"
                        ),
                    )
                )
                reflow_ui = True
                return False
        if anc.symbol and anc.symbol.strip():
            if not _anchor_matches_symbol(
                anc,
                lines,
                roots=roots,
                repo_root=repo_root,
                client_root=client_root,
                graph_store=active_graph,
                file_symbols_cache=file_symbols_cache,
            ):
                sym = anc.symbol.strip().split(".")[-1]
                findings.append(
                    GateFinding(
                        gate="G1",
                        severity="WARNING",
                        code="ANCHOR_SYMBOL_MISMATCH",
                        target_id=target_id,
                        message=(
                            f"UI 锚点区间及所属外层方法均未匹配到符号 {sym}: "
                            f"{anc.file_path}:{anc.start_line}-{anc.end_line}"
                        ),
                    )
                )
        return True

    for surface in ledger.ui_surfaces:
        sid = surface.surface_id
        if sid in seen_surface_ids:
            findings.append(
                GateFinding(
                    gate="G4",
                    severity="ERROR",
                    code="DUPLICATE_SURFACE_ID",
                    target_id=sid,
                    message=f"重复的 surface_id: {sid}",
                )
            )
            reflow_ui = True
        seen_surface_ids.add(sid)

        if _is_blank_or_placeholder(surface.name):
            findings.append(
                GateFinding(
                    gate="G3",
                    severity="ERROR",
                    code="INCOMPLETE_UI_FIELD",
                    target_id=sid,
                    message="界面结构缺少有效名称 name",
                )
            )
            patch_targets.append({"target_id": sid, "reason": "补全界面区域名称 name"})
            reflow_ui = True

        for aid in surface.action_ids:
            if aid not in behavior_map:
                findings.append(
                    GateFinding(
                        gate="G3",
                        severity="ERROR",
                        code="DANGLING_ACTION_REF",
                        target_id=sid,
                        message=f"界面结构引用了不存在的 action_id: {aid}",
                    )
                )
                patch_targets.append({"target_id": sid, "reason": f"移除或修正不存在的 action_id {aid}"})
                reflow_ui = True

        surface_valid_anchors = 0
        for anc in surface.anchors:
            total_ui_anchors += 1
            if _validate_ui_anchor(anc, sid):
                surface_valid_anchors += 1
                valid_ui_anchors += 1

        if surface_valid_anchors == 0:
            findings.append(
                GateFinding(
                    gate="G1",
                    severity="ERROR",
                    code="MISSING_VALID_EVIDENCE",
                    target_id=sid,
                    message="界面结构缺少有效的源码/配置证据锚点（surface.anchors 不能为空）",
                )
            )
            patch_targets.append({"target_id": sid, "reason": "为界面结构补齐有效文件与行号锚点"})
            reflow_ui = True

        for idx_it, item in enumerate(surface.items, start=1):
            total_ui_items += 1
            item_tid = f"{sid}#{item.label.strip() or idx_it}"
            if _is_blank_or_placeholder(item.label):
                findings.append(
                    GateFinding(
                        gate="G3",
                        severity="ERROR",
                        code="INCOMPLETE_UI_FIELD",
                        target_id=item_tid,
                        message="界面子项缺少有效显示文案 label",
                    )
                )
                reflow_ui = True
            for anc in item.anchors:
                total_ui_anchors += 1
                if _validate_ui_anchor(anc, item_tid):
                    valid_ui_anchors += 1

    has_error = any(f.severity == "ERROR" for f in findings)
    metrics = {
        "behavior_count": float(len(ledger.behaviors)),
        "rule_count": float(len(ledger.rules)),
        "negative_branch_ratio": round(neg_count / max(len(ledger.rules), 1), 3),
        "valid_anchor_ratio": round(valid_anchors / max(total_anchors, 1), 3),
        "write_action_rule_coverage": round(
            write_covered / max(len(write_actions), 1), 3
        ),
        "ui_surface_count": float(len(ledger.ui_surfaces)),
        "ui_item_count": float(total_ui_items),
        "valid_ui_anchor_ratio": (
            round(valid_ui_anchors / max(total_ui_anchors, 1), 3)
            if ledger.ui_surfaces
            else 1.0
        ),
    }

    return GateReport(
        passed=not has_error,
        findings=findings,
        metrics=metrics,
        reflow_action_ids=sorted(reflow_action_ids),
        reflow_ui=reflow_ui,
        patch_targets=patch_targets,
    )
