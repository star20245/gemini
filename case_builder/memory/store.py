import datetime
import logging
import os
import re
from typing import Any, Dict, List, Optional, Set

from ..agent.critic import CriticReport
from ..client import js_ast
from ..client.base import ClientEntry, NetworkCall, UIRules
from ..facts import VerifiedFact, VerifiedFactStore
from ..graph.graph_slicer import BackendSlice
from ..model.entities import FeatureAsset
from .models import ApiMappingFact, FeedbackLesson, ProjectMemoryData

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def _split_ident_tokens(text: str) -> Set[str]:
    """拆分 camelCase / snake_case / $ / 路径段为小写词元集合"""
    if not text:
        return set()
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    parts = re.split(r"[^A-Za-z0-9]+", s)
    return {p.lower() for p in parts if len(p) >= 2}


class ProjectMemoryStore:
    """
    精简版实证项目记忆视图（基于 VerifiedFactStore）：
    1. 只读加载 .casebuilder/human_feedback.md 中的人工强制约束；
    2. 维护经源码 SHA256 指纹与 Critic 双重核验的确定性 API 封装映射（api_mapping），
       供后续页面免重复工具补查直接复用。
    """

    ENDPOINT_RE = re.compile(r"^\s*(GET|POST|PUT|DELETE|PATCH)\s+(/\S+)", re.IGNORECASE)

    def __init__(
        self,
        project_root: str,
        client_root: str,
        memory_path: Optional[str] = None,
        human_feedback_path: Optional[str] = None,
        clear: bool = False,
        fact_store: Optional[VerifiedFactStore] = None,
    ):
        self.project_root = os.path.abspath(project_root)
        self.client_root = os.path.abspath(client_root) if client_root else self.project_root
        self.fact_store = fact_store or VerifiedFactStore(
            self.project_root,
            self.client_root,
            facts_path=memory_path,
            human_feedback_path=human_feedback_path,
            clear=clear,
        )
        if clear and fact_store is not None:
            self.fact_store.clear()
        self.memory_path = self.fact_store.facts_path
        self.human_feedback_path = os.path.abspath(
            human_feedback_path or self.fact_store.human_feedback_path
        )
        self._human_lessons: List[FeedbackLesson] = []
        self.prune_stale()
        self._load_human_feedback()

    def _load_human_feedback(self) -> None:
        """只读解析 .casebuilder/human_feedback.md，绝不覆写用户手写反馈"""
        self._human_lessons = []
        if not os.path.isfile(self.human_feedback_path):
            return
        try:
            with open(self.human_feedback_path, "r", encoding="utf-8", errors="ignore") as f:
                raw = f.read()
        except Exception:
            return

        cleaned = re.sub(r"<!--[\s\S]*?-->", "", raw)
        idx = 0
        for raw_line in cleaned.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or line.startswith(">"):
                continue
            if line.startswith(("- ", "* ")):
                line = line[2:].strip()
            if not line:
                continue
            scope = "*"
            sm = re.search(r"\[scope:\s*([^\]]+)\]", line, re.IGNORECASE)
            if sm:
                scope = sm.group(1).strip() or "*"
                line = (line[:sm.start()] + line[sm.end():]).strip()
            if not line:
                continue
            idx += 1
            self._human_lessons.append(
                FeedbackLesson(
                    lesson_id=f"HUMAN_{idx:03d}",
                    source="HUMAN_OVERRIDE",
                    scope=scope,
                    rule_text=line[:400],
                    hit_count=99,
                    updated_at=_now_iso(),
                )
            )

    def save(self) -> None:
        self.fact_store.save()

    def prune_stale(self) -> int:
        return self.fact_store.prune_stale()

    def get_snapshot(self) -> ProjectMemoryData:
        return ProjectMemoryData(
            api_mappings=[ApiMappingFact.model_validate(f.payload) for f in self.fact_store.list_fresh("api_mapping")],
            human_lessons=list(self._human_lessons),
        )

    def lookup_api_mappings(self, api_file_rel: str, func_names: List[str]) -> List[NetworkCall]:
        """纯只读快路径检索：基于已实证且指纹未变的 ApiMappingFact 直接还原 NetworkCall"""
        resolved = self.fact_store.resolve_existing_file(api_file_rel)
        if not resolved:
            return []
        norm_rel, _abs_p = resolved
        wanted = {fn.strip() for fn in (func_names or []) if fn and fn.strip()}
        raw_norm = (api_file_rel or "").replace("\\", "/").lstrip("./").lower()
        norm_rel_l = norm_rel.lower()

        matched_calls: List[NetworkCall] = []
        seen: Set[str] = set()
        for fact_rec in self.fact_store.list_fresh("api_mapping"):
            am = ApiMappingFact.model_validate(fact_rec.payload)
            f_norm = am.api_file.replace("\\", "/").lstrip("./").lower()
            same_file = (
                f_norm == norm_rel_l
                or f_norm == raw_norm
                or norm_rel_l.endswith("/" + f_norm)
                or f_norm.endswith("/" + norm_rel_l)
            )
            if not same_file:
                continue
            if am.func_name == "*" or (wanted and am.func_name in wanted):
                key = f"{am.method.upper()}:{am.path}"
                if key not in seen:
                    seen.add(key)
                    matched_calls.append(
                        NetworkCall(
                            method=am.method.upper(),
                            path=am.path,
                            callee_name=am.func_name if am.func_name != "*" else (next(iter(wanted), "memory_api")),
                            api_file=norm_rel,
                            source="memory",
                        )
                    )
        return matched_calls

    @staticmethod
    def _route_domain_tokens(route_path: str, component_path: str) -> Set[str]:
        tokens: Set[str] = set()
        for src in (route_path or "", component_path or ""):
            for seg in src.replace("\\", "/").split("/"):
                seg = seg.strip()
                if not seg or seg in ("src", "views", "components", "index.vue", "web"):
                    continue
                tokens.add(seg.lower())
                tokens.update(_split_ident_tokens(seg))
        return {t for t in tokens if len(t) >= 3}

    def format_context_for_prompt(
        self,
        entry: ClientEntry,
        ui_rules: UIRules,
        network_calls: List[NetworkCall],
        backend_slices: List[BackendSlice],
        unresolved_api_imports: Optional[Dict[str, List[str]]] = None,
        max_chars: int = 2500,
    ) -> str:
        """按严格相关性与字符上限注入人工约束与已实证 API 映射，避免稀释主切片上下文"""
        route_l = (entry.route_path or "").lower()
        title_l = (entry.entry_title or "").lower()
        domain_tokens = self._route_domain_tokens(entry.route_path, entry.component_path)

        rel_files: Set[str] = set()
        for p in (
            [entry.component_path]
            + list(ui_rules.aggregated_components)
            + [nc.api_file for nc in network_calls if nc.api_file]
            + list((unresolved_api_imports or {}).keys())
        ):
            if p:
                norm_p = p.replace("\\", "/").lower()
                rel_files.add(norm_p)
                rel_files.add(os.path.basename(norm_p))

        def _scope_matches(scope: str) -> bool:
            sc = (scope or "*").strip().lower()
            if sc in ("*", "all", "global", ""):
                return True
            return sc in route_l or sc in title_l

        human_items = [l for l in self._human_lessons if _scope_matches(l.scope)]
        api_facts = [ApiMappingFact.model_validate(f.payload) for f in self.fact_store.list_fresh("api_mapping")]
        api_items = sorted(
            [
                am for am in api_facts
                if (
                    am.api_file.replace("\\", "/").lower() in rel_files
                    or os.path.basename(am.api_file).lower() in rel_files
                    or (domain_tokens and any(tok in am.api_file.lower() or tok in am.path.lower() for tok in domain_tokens))
                )
            ],
            key=lambda x: -x.hit_count,
        )[:10]

        sections: List[str] = []
        used = 0

        def _append_section(header: str, lines: List[str]) -> None:
            nonlocal used
            if not lines:
                return
            block = header + "\n" + "\n".join(lines)
            if used + len(block) + 2 <= max_chars:
                sections.append(block)
                used += len(block) + 2
                return
            avail = max_chars - used - len(header) - 4
            if avail < 60:
                return
            kept: List[str] = []
            cur = 0
            for ln in lines:
                if cur + len(ln) + 1 > avail:
                    break
                kept.append(ln)
                cur += len(ln) + 1
            if kept:
                blk = header + "\n" + "\n".join(kept)
                sections.append(blk)
                used += len(blk) + 2

        if human_items:
            _append_section("#### 1. 人工审阅与强制约束 (HUMAN_OVERRIDE)", [f"- {h.rule_text}" for h in human_items])
        if api_items:
            _append_section("#### 2. 已实证同域 API 封装映射", [f"- `{a.api_file}` `{a.func_name}` -> `{a.method} {a.path}`" for a in api_items])

        if not sections:
            return ""
        note = "> 以上记忆条目均已通过源码指纹与 Critic 实证校验；如核心逻辑已清晰，请直接输出最终结果，避免重复分页补读已掌握文件。"
        body = "\n\n".join(sections)
        return (body + "\n\n" + note) if len(body) + len(note) + 2 <= max_chars else body[:max_chars]

    @staticmethod
    def _verify_api_mapping_in_source(api_text: str, func_name: str, path: str) -> bool:
        """确认目标路径字面量确实出现在 API 函数体内，防止错误路由污染记忆"""
        if not api_text or not path:
            return False
        raw_path_l = path.strip().lower().rstrip("/")
        clean_segs = [
            re.sub(r"\.(?:do|action)$", "", s.lower())
            for s in path.strip("/").split("/")
            if s and not s.startswith("{")
        ]
        if not clean_segs:
            return False

        if not func_name or func_name == "*":
            body = api_text.lower()
        else:
            ast_body = js_ast.get_function_body_text_ast(api_text, func_name)
            if ast_body:
                body = ast_body.lower()
            else:
                def_re = re.compile(
                    rf"(?:export\s+(?:default\s+)?)?(?:(?:const|let|var|async\s+function|function)\s+)?"
                    rf"(?<![A-Za-z0-9_$]){re.escape(func_name)}(?![A-Za-z0-9_$])\s*(?:=|\(|:)"
                )
                m = def_re.search(api_text)
                if not m:
                    return False
                body = api_text[m.start():m.start() + 650].lower()

        if raw_path_l and raw_path_l in body:
            return True
        if len(clean_segs) >= 2 and f"{clean_segs[-2]}/{clean_segs[-1]}" in body:
            return True
        tail = clean_segs[-1]
        return len(tail) >= 2 and bool(
            re.search(rf"""['"`/]{re.escape(tail)}(?:\.(?:do|action))?(?:['"`/?$]|$)""", body)
        )

    def _upsert_api_fact(
        self,
        api_rel: str,
        func_name: str,
        method: str,
        path: str,
        file_hash: str,
        backend_route: str = "",
    ) -> bool:
        norm_method = (method or "POST").strip().upper()
        norm_path = (path or "").strip()
        if not norm_path.startswith("/") or norm_path.lstrip("/").startswith("{param}"):
            return False
        fn = (func_name or "*").strip() or "*"
        fkey = f"{api_rel.lower()}#{fn}#{norm_method}#{norm_path}"
        existing = self.fact_store.get_fresh("api_mapping", fkey)
        now = _now_iso()
        if existing:
            am = ApiMappingFact.model_validate(existing.payload)
            am.file_hash = file_hash
            if backend_route:
                am.backend_route = backend_route
            am.hit_count += 1
            am.updated_at = now
            self.fact_store.put(
                VerifiedFact(
                    kind="api_mapping", key=fkey, payload=am.model_dump(),
                    evidence_hashes={api_rel: file_hash}, hit_count=am.hit_count, updated_at=now,
                ),
                persist=False,
            )
            return False
        am = ApiMappingFact(
            api_file=api_rel, func_name=fn, method=norm_method, path=norm_path,
            file_hash=file_hash, backend_route=backend_route, updated_at=now,
        )
        return self.fact_store.put(
            VerifiedFact(
                kind="api_mapping", key=fkey, payload=am.model_dump(),
                evidence_hashes={api_rel: file_hash}, hit_count=1, updated_at=now,
            ),
            persist=False,
        )

    def record_from_run(
        self,
        entry: ClientEntry,
        asset: FeatureAsset,
        critic_report: CriticReport,
        observed_files: Set[str],
        tool_queried_files: Set[str],
        unresolved_api_imports: Dict[str, List[str]],
        backend_slices: List[BackendSlice],
        registered_routes: List[Dict[str, Any]],
        normalizer: Any = None,
        raw_discoveries: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, int]:
        """确定性实证门禁写入：仅在 Critic PASS 且 memory_safe=True 后将未解析 API 映射绑定文件指纹入库。"""
        counts = {"api_mappings": 0}
        if not critic_report.passed or not getattr(critic_report, "memory_safe", True):
            return counts
        if not unresolved_api_imports or not asset.api_contracts:
            return counts

        observed_lower = {p.replace("\\", "/").lower() for p in (observed_files or set()) if p}
        observed_base = {os.path.basename(p) for p in observed_lower}
        queried_lower = {p.replace("\\", "/").lower() for p in (tool_queried_files or set()) if p}
        queried_base = {os.path.basename(p) for p in queried_lower}

        def _in_set(rel_or_abs: str, full_set: Set[str], base_set: Set[str]) -> bool:
            n = rel_or_abs.replace("\\", "/").lstrip("./").lower()
            return n in full_set or os.path.basename(n) in base_set

        dirty = False
        for api_rel, funcs in unresolved_api_imports.items():
            resolved = self.fact_store.resolve_existing_file(api_rel)
            if not resolved:
                continue
            norm_af, abs_af = resolved
            if not (_in_set(norm_af, queried_lower, queried_base) or _in_set(norm_af, observed_lower, observed_base)):
                continue
            try:
                with open(abs_af, "r", encoding="utf-8", errors="ignore") as f:
                    api_text = f.read()
            except Exception:
                continue
            fhash = self.fact_store.file_sha12(abs_af)
            exported_funcs = list(dict.fromkeys(
                list(funcs or [])
                + re.findall(r"export\s+(?:const|let|var|async\s+function|function)\s+([A-Za-z_$][\w$]*)", api_text)
            ))
            for contract in asset.api_contracts:
                ep_m = self.ENDPOINT_RE.match(contract.endpoint or "")
                if not ep_m:
                    continue
                cmethod, cpath = ep_m.group(1).upper(), ep_m.group(2).strip()
                if cpath.lstrip("/").startswith("{param}"):
                    continue
                mr = normalizer.find_best_route_match(cpath, cmethod, registered_routes) if (normalizer and registered_routes) else None
                if mr is None and contract.grounding_type == "契约推演":
                    continue
                if normalizer and registered_routes and mr is None:
                    continue
                be_name = (mr.get("name") or mr.get("path") or "") if mr else ""
                path_tokens = _split_ident_tokens(cpath)
                best_fn = ""
                best_score = 0
                for fn in exported_funcs:
                    fn_tokens = _split_ident_tokens(fn)
                    if not fn_tokens:
                        continue
                    overlap = len(fn_tokens & path_tokens)
                    tail_seg = cpath.strip("/").split("/")[-1].lower()
                    if tail_seg and tail_seg in fn_tokens:
                        overlap += 2
                    if overlap > best_score:
                        best_score = overlap
                        best_fn = fn
                if best_score >= 2 and best_fn and self._verify_api_mapping_in_source(api_text, best_fn, cpath):
                    dirty = True
                    if self._upsert_api_fact(norm_af, best_fn, cmethod, cpath, fhash, backend_route=be_name):
                        counts["api_mappings"] += 1

        if dirty:
            self.save()
        return counts
