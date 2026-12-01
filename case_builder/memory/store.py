import datetime
import logging
import os
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from ..agent.critic import CriticReport
from ..client import js_ast
from ..client.base import ClientEntry, NetworkCall, UIRules
from ..facts import VerifiedFact, VerifiedFactStore
from ..graph.graph_slicer import BackendSlice
from ..model.entities import FeatureAsset
from .models import (
    ApiMappingFact,
    FeedbackLesson,
    ModuleSummaryFact,
    ProjectMemoryData,
    TableFact,
)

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
    Verified Project Memory Store（基于 VerifiedFactStore 的领域记忆适配器）：
    - 统一持久化至 .casebuilder/facts.json，人工规则只读来自 .casebuilder/human_feedback.md；
    - 严格遵循实证准入（Critic PASS + memory_safe + 磁盘源码存在）与 SHA256 指纹自动淘汰。
    """

    FILE_REF_RE = re.compile(
        r"([A-Za-z0-9_./\\-]+\.(?:xml|java|kt|py|go|cs|vue|js|ts|jsx|tsx))",
        re.IGNORECASE,
    )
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
            table_facts=[TableFact.model_validate(f.payload) for f in self.fact_store.list_fresh("table_fact")],
            module_summaries=[ModuleSummaryFact.model_validate(f.payload) for f in self.fact_store.list_fresh("module_summary")],
            feedback_lessons=[FeedbackLesson.model_validate(f.payload) for f in self.fact_store.list_fresh("feedback_lesson")],
        )

    def lookup_api_mappings(self, api_file_rel: str, func_names: List[str]) -> List[NetworkCall]:
        """快路径检索：基于已实证且指纹未变的 ApiMappingFact 直接还原 NetworkCall"""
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
                    am.hit_count += 1
                    fact_rec.hit_count = am.hit_count
                    fact_rec.payload = am.model_dump()
                    self.fact_store.put(fact_rec, require_evidence=False, persist=False)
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
        """按严格相关性与 2500 字符上限召回实证记忆，避免稀释主切片上下文"""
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
        for bs in backend_slices:
            if bs.controller_file:
                cf = bs.controller_file.replace("\\", "/").lower()
                rel_files.add(cf)
                rel_files.add(os.path.basename(cf))
            for node in bs.call_tree:
                if node.file_path:
                    nf = node.file_path.replace("\\", "/").lower()
                    rel_files.add(nf)
                    rel_files.add(os.path.basename(nf))

        def _scope_matches(scope: str) -> bool:
            sc = (scope or "*").strip().lower()
            if sc in ("*", "all", "global", ""):
                return True
            return sc in route_l or sc in title_l

        snap = self.get_snapshot()
        human_items = [l for l in self._human_lessons if _scope_matches(l.scope)]
        critic_items = sorted(
            [
                l for l in snap.feedback_lessons
                if l.source != "HUMAN_OVERRIDE"
                and (l.hit_count >= 2 or (l.scope != "*" and _scope_matches(l.scope)))
                and _scope_matches(l.scope)
            ],
            key=lambda x: -x.hit_count,
        )[:5]

        api_items = sorted(
            [
                am for am in snap.api_mappings
                if (
                    am.api_file.replace("\\", "/").lower() in rel_files
                    or os.path.basename(am.api_file).lower() in rel_files
                    or (domain_tokens and any(tok in am.api_file.lower() or tok in am.path.lower() for tok in domain_tokens))
                )
            ],
            key=lambda x: -x.hit_count,
        )[:10]

        summary_items = sorted(
            [
                ms for ms in snap.module_summaries
                if (
                    ms.file_path.replace("\\", "/").lower() in rel_files
                    or os.path.basename(ms.file_path).lower() in rel_files
                    or (domain_tokens and any(tok in ms.file_path.lower() for tok in domain_tokens))
                )
            ],
            key=lambda x: (-int(os.path.basename(x.file_path).lower() in rel_files), -x.hit_count),
        )[:4]

        table_items = sorted(
            [
                tf for tf in snap.table_facts
                if (
                    (tf.mapper_file and (
                        tf.mapper_file.replace("\\", "/").lower() in rel_files
                        or os.path.basename(tf.mapper_file).lower() in rel_files
                    ))
                    or (domain_tokens and any(tok in tf.table_name.lower() or tok in tf.entity_name.lower() or tok in tf.mapper_file.lower() for tok in domain_tokens))
                )
            ],
            key=lambda x: -x.hit_count,
        )[:8]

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
        if critic_items:
            _append_section("#### 2. 高频实证避坑经验 (Critic 反馈沉淀)", [f"- ({c.hit_count}次触发) {c.rule_text}" for c in critic_items])
        if api_items:
            _append_section("#### 3. 已实证同域 API 封装映射", [f"- `{a.api_file}` `{a.func_name}` -> `{a.method} {a.path}`" for a in api_items])
        if summary_items:
            sum_lines = [
                f"- `{ms.file_path}`: {ms.summary[:220]}" + (f"（规则: {'；'.join(ms.key_rules[:3])}）" if ms.key_rules else "")
                for ms in summary_items
            ]
            _append_section("#### 4. 相关共享模块已实证摘要", sum_lines)
        if table_items:
            tbl_lines = [
                f"- `{t.table_name}`"
                + (f" ({t.entity_name})" if t.entity_name else "")
                + (f" [PK={t.primary_key}]" if t.primary_key else "")
                + (f" 列: {', '.join(t.key_columns[:8])}" if t.key_columns else "")
                for t in table_items
            ]
            _append_section("#### 5. 同域已实证物理库表", tbl_lines)

        if not sections:
            return ""
        note = "> 以上记忆条目均已通过源码指纹与 Critic 实证校验；如核心逻辑已清晰，请直接输出 READY，避免重复分页补读已掌握文件。"
        body = "\n\n".join(sections)
        return (body + "\n\n" + note) if len(body) + len(note) + 2 <= max_chars else body[:max_chars]

    @staticmethod
    def _extract_lessons_from_critic(critic_report: CriticReport) -> List[Tuple[str, str]]:
        code_to_lesson = {
            "MISSING_WRITE_ENDPOINT": (
                "CRITIC_MISSING_WRITE_ENDPOINT",
                "每个核心写接口（create/save/update/delete/publish/offline）必须在对应子用例流程或测试用例步骤中显式体现，不可省略。",
            ),
            "MISSING_STATIC_FIELDS": (
                "CRITIC_RECALL_STATIC_UI",
                "静态提取出的关键按钮与必填字段必须全部映射至子用例的按钮说明或表单/列表字段表中。",
            ),
            "MISSING_STATIC_FIELD_SINGLE": (
                "CRITIC_RECALL_STATIC_UI",
                "静态提取出的关键按钮与必填字段必须全部映射至子用例的按钮说明或表单/列表字段表中。",
            ),
            "MISSING_STATIC_ACTIONS": (
                "CRITIC_RECALL_STATIC_UI",
                "静态提取出的关键按钮与必填字段必须全部映射至子用例的按钮说明或表单/列表字段表中。",
            ),
            "UNGROUNDED_ACTOR": (
                "CRITIC_ACTOR_GROUNDING",
                "无角色-菜单绑定快照时，参与者统一写「具备当前菜单访问权限的已登录用户」，严禁编造具体业务岗位名。",
            ),
            "UNOBSERVED_ANCHOR": (
                "CRITIC_NO_FABRICATED_ANCHOR",
                "code_anchor 只能引用本轮已展示或工具读取过的真实文件名，外部接口统一标为契约推演。",
            ),
            "ANCHOR_LINE_OUT_OF_RANGE": (
                "CRITIC_NO_FABRICATED_ANCHOR",
                "code_anchor 只能引用本轮已展示或工具读取过的真实文件名与有效行号，外部接口统一标为契约推演。",
            ),
            "PSEUDO_UI_INPUT": (
                "CRITIC_NO_PSEUDO_INPUT",
                "禁止将 width/show/loading/visible 等前端内部状态变量写成测试手动输入步骤。",
            ),
            "SEMANTIC_CONTRADICTION": (
                "CRITIC_SEMANTIC_FIDELITY",
                "规则中的数值边界（> 与 >=）、逻辑取反与条件必须与锚点源码严格一致，严禁 off-by-one 或取反。",
            ),
        }
        out: List[Tuple[str, str]] = []
        seen_ids: Set[str] = set()
        for f in (getattr(critic_report, "findings", None) or []):
            mapped = code_to_lesson.get(getattr(f, "code", ""))
            if mapped and mapped[0] not in seen_ids:
                seen_ids.add(mapped[0])
                out.append(mapped)
        if out:
            return out

        for msg in list(critic_report.issues or []) + list(critic_report.warnings or []):
            if not msg:
                continue
            if "关键变更/认证接口" in msg:
                lid, rule = code_to_lesson["MISSING_WRITE_ENDPOINT"]
            elif "静态源码已识别" in msg or "静态源码已实证存在以下关键字段" in msg:
                lid, rule = code_to_lesson["MISSING_STATIC_FIELDS"]
            elif "具体岗位称谓" in msg:
                lid, rule = code_to_lesson["UNGROUNDED_ACTOR"]
            elif "未能唯一对应" in msg or "未在本轮切片" in msg:
                lid, rule = code_to_lesson["UNOBSERVED_ANCHOR"]
            elif "内部 UI/Loading 状态变量" in msg:
                lid, rule = code_to_lesson["PSEUDO_UI_INPUT"]
            else:
                continue
            if lid not in seen_ids:
                seen_ids.add(lid)
                out.append((lid, rule))
        return out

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
        """实证门禁写入：Critic 教训失败亦学；事实性记忆仅在 Critic PASS 且 memory_safe 后绑定文件指纹入库。"""
        counts = {"api_mappings": 0, "table_facts": 0, "module_summaries": 0, "feedback_lessons": 0}
        now = _now_iso()
        observed_lower = {p.replace("\\", "/").lower() for p in (observed_files or set()) if p}
        observed_base = {os.path.basename(p) for p in observed_lower}
        queried_lower = {p.replace("\\", "/").lower() for p in (tool_queried_files or set()) if p}
        queried_base = {os.path.basename(p) for p in queried_lower}

        def _in_set(rel_or_abs: str, full_set: Set[str], base_set: Set[str]) -> bool:
            n = rel_or_abs.replace("\\", "/").lstrip("./").lower()
            return n in full_set or os.path.basename(n) in base_set

        # Gate 1: Critic 教训沉淀（失败亦学）
        for lid, rule_txt in self._extract_lessons_from_critic(critic_report):
            existing_f = self.fact_store.get_fresh("feedback_lesson", lid)
            if existing_f:
                lesson = FeedbackLesson.model_validate(existing_f.payload)
                lesson.hit_count += 1
                lesson.updated_at = now
                if entry.route_path and entry.route_path not in lesson.evidence_entries:
                    lesson.evidence_entries = (lesson.evidence_entries + [entry.route_path])[-20:]
            else:
                lesson = FeedbackLesson(
                    lesson_id=lid, source="CRITIC_AUTO", scope="*", rule_text=rule_txt,
                    evidence_entries=[entry.route_path] if entry.route_path else [],
                    hit_count=1, updated_at=now,
                )
            self.fact_store.put(
                VerifiedFact(
                    kind="feedback_lesson", key=lid, payload=lesson.model_dump(),
                    hit_count=lesson.hit_count, updated_at=now,
                ),
                require_evidence=False,
                persist=False,
            )
            counts["feedback_lessons"] += 1

        # Gate 2: 事实性记忆仅在 Critic PASS 且 memory_safe=True 后写入
        if not critic_report.passed or not getattr(critic_report, "memory_safe", True):
            if counts["feedback_lessons"] > 0:
                self.save()
            return counts

        # A. ApiMappingFact
        disc = raw_discoveries if isinstance(raw_discoveries, dict) else {}
        for item in (disc.get("api_mappings") or [])[:12]:
            if not isinstance(item, dict):
                continue
            raw_af = str(item.get("api_file") or "").strip()
            raw_fn = str(item.get("func_name") or "*").strip()
            raw_m = str(item.get("method") or "POST").strip().upper()
            raw_p = str(item.get("path") or "").strip()
            if not raw_af or not raw_p.startswith("/") or raw_p.lstrip("/").startswith("{param}"):
                continue
            resolved = self.fact_store.resolve_existing_file(raw_af)
            if not resolved:
                continue
            norm_af, abs_af = resolved
            if not (_in_set(norm_af, observed_lower, observed_base) or _in_set(raw_af, queried_lower, queried_base)):
                continue
            try:
                with open(abs_af, "r", encoding="utf-8", errors="ignore") as f:
                    ftext = f.read()
            except Exception:
                continue
            if raw_fn != "*" and raw_fn not in ftext:
                continue
            if not self._verify_api_mapping_in_source(ftext, raw_fn, raw_p):
                continue
            matched_be = ""
            if normalizer and registered_routes:
                mr = normalizer.find_best_route_match(raw_p, raw_m, registered_routes)
                if mr:
                    matched_be = mr.get("name") or mr.get("path") or ""
            fhash = self.fact_store.file_sha12(abs_af)
            if self._upsert_api_fact(norm_af, raw_fn, raw_m, raw_p, fhash, backend_route=matched_be):
                counts["api_mappings"] += 1

        # 确定性配对兜底：将未解析 API 文件 + 实证读过的工具文件 + 已匹配后端路由的 api_contracts 绑定
        if unresolved_api_imports and asset.api_contracts:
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
                        if self._upsert_api_fact(norm_af, best_fn, cmethod, cpath, fhash, backend_route=be_name):
                            counts["api_mappings"] += 1

        # B. TableFact
        table_candidates: List[Tuple[str, str, str, str, List[str]]] = []
        for bs in backend_slices:
            if not bs.matched:
                continue
            for ts in bs.table_schemas:
                if isinstance(ts, dict):
                    tname = (ts.get("table_name") or "").strip()
                    ename = str(ts.get("entity_name") or "")
                    sanchor = str(ts.get("source_anchor") or ts.get("source_file") or "")
                    pk_val = str(ts.get("primary_key") or "")
                    cols_val = list(ts.get("key_columns") or ts.get("columns") or [])[:12]
                else:
                    tname = (ts.table_name or "").strip()
                    ename = str(ts.entity_name or "")
                    sanchor = str(ts.source_anchor or "")
                    pk_val = str(ts.primary_key or "")
                    cols_val = list(ts.key_columns or [])[:12]
                if tname:
                    table_candidates.append((tname, ename, sanchor, pk_val, cols_val))
        for ts in asset.table_schemas:
            tname = (ts.table_name or "").strip()
            if not tname or "推演" in tname or "推断" in tname:
                continue
            am = self.FILE_REF_RE.search(ts.source_anchor or "")
            if not am:
                continue
            cand_f = am.group(1)
            if not _in_set(cand_f, observed_lower, observed_base):
                continue
            res_f = self.fact_store.resolve_existing_file(cand_f)
            if not res_f:
                continue
            table_candidates.append((
                tname, ts.entity_name or "", res_f[0], ts.primary_key or "", list(ts.key_columns or [])[:12],
            ))

        for tname, ename, mfile, pk, cols in table_candidates:
            res_m = self.fact_store.resolve_existing_file(mfile) if mfile else None
            if not res_m:
                continue
            norm_m, abs_m = res_m
            fhash = self.fact_store.file_sha12(abs_m)
            tkey = tname.lower()
            existing_t_fact = self.fact_store.get_fresh("table_fact", tkey)
            if existing_t_fact:
                tf = TableFact.model_validate(existing_t_fact.payload)
                tf.hit_count += 1
                tf.updated_at = now
                if ename and not tf.entity_name:
                    tf.entity_name = ename
                if pk and not tf.primary_key:
                    tf.primary_key = pk
                if cols and len(cols) > len(tf.key_columns):
                    tf.key_columns = cols
                self.fact_store.put(
                    VerifiedFact(
                        kind="table_fact", key=tkey, payload=tf.model_dump(),
                        evidence_hashes={norm_m: fhash}, hit_count=tf.hit_count, updated_at=now,
                    ),
                    persist=False,
                )
            else:
                tf = TableFact(
                    table_name=tname, entity_name=ename, mapper_file=norm_m,
                    primary_key=pk, key_columns=cols, file_hash=fhash, updated_at=now,
                )
                if self.fact_store.put(
                    VerifiedFact(
                        kind="table_fact", key=tkey, payload=tf.model_dump(),
                        evidence_hashes={norm_m: fhash}, hit_count=1, updated_at=now,
                    ),
                    persist=False,
                ):
                    counts["table_facts"] += 1

        # C. ModuleSummaryFact
        for ms in (disc.get("module_summaries") or [])[:3]:
            if not isinstance(ms, dict):
                continue
            raw_fp = str(ms.get("file_path") or "").strip()
            raw_sum = str(ms.get("summary") or "").strip()
            if not raw_fp or not raw_sum:
                continue
            resolved = self.fact_store.resolve_existing_file(raw_fp)
            if not resolved:
                continue
            norm_fp, abs_fp = resolved
            if not (_in_set(norm_fp, observed_lower, observed_base) or _in_set(raw_fp, queried_lower, queried_base)):
                continue
            fhash = self.fact_store.file_sha12(abs_fp)
            krules = [str(x).strip()[:120] for x in (ms.get("key_rules") or []) if str(x).strip()][:5]
            trimmed_sum = raw_sum[:300]
            mkey = norm_fp.lower()
            existing_m_fact = self.fact_store.get_fresh("module_summary", mkey)
            if existing_m_fact:
                mf = ModuleSummaryFact.model_validate(existing_m_fact.payload)
                mf.summary = trimmed_sum
                if krules:
                    mf.key_rules = krules
                mf.file_hash = fhash
                mf.hit_count += 1
                mf.updated_at = now
                self.fact_store.put(
                    VerifiedFact(
                        kind="module_summary", key=mkey, payload=mf.model_dump(),
                        evidence_hashes={norm_fp: fhash}, hit_count=mf.hit_count, updated_at=now,
                    ),
                    persist=False,
                )
            else:
                mf = ModuleSummaryFact(
                    file_path=norm_fp, summary=trimmed_sum, key_rules=krules,
                    file_hash=fhash, updated_at=now,
                )
                if self.fact_store.put(
                    VerifiedFact(
                        kind="module_summary", key=mkey, payload=mf.model_dump(),
                        evidence_hashes={norm_fp: fhash}, hit_count=1, updated_at=now,
                    ),
                    persist=False,
                ):
                    counts["module_summaries"] += 1

        self.save()
        return counts
