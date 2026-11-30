import datetime
import hashlib
import logging
import os
import re
import threading
from typing import Any, Dict, List, Optional, Set, Tuple

from ..agent.critic import CriticReport
from ..client import js_ast
from ..client.base import ClientEntry, NetworkCall, UIRules
from ..graph.graph_slicer import BackendSlice
from ..model.entities import FeatureAsset
from ..utils import DEFAULT_IGNORE_DIRS, atomic_write_text, safe_resolve_within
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
    Verified Project Memory Store（实证项目记忆底座）：
    - 快环（秒级）：同次运行/跨页面复用已实证 API 封装映射、物理表、共享服务摘要；
    - 中环（分钟级）：沉淀 Critic 高频教训与 .codegraph/human_feedback.md 人工反馈；
    - 四大防线：实证准入（Critic PASS + 源码真实存在）、SHA256 指纹自动淘汰、受控检索预算（<= 2500 字）、绝不替代裁判。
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
    ):
        self.project_root = os.path.abspath(project_root)
        self.client_root = os.path.abspath(client_root) if client_root else self.project_root
        self.memory_path = os.path.abspath(
            memory_path or os.path.join(self.project_root, ".codegraph", "project_memory.json")
        )
        self.human_feedback_path = os.path.abspath(
            human_feedback_path or os.path.join(self.project_root, ".codegraph", "human_feedback.md")
        )
        self._lock = threading.RLock()
        self._data = ProjectMemoryData()
        self._human_lessons: List[FeedbackLesson] = []
        self._basename_index: Optional[Dict[str, Tuple[str, str]]] = None
        self._stat_hash_cache: Dict[str, Tuple[int, int, str]] = {}

        if clear and os.path.isfile(self.memory_path):
            try:
                os.remove(self.memory_path)
            except OSError:
                pass

        self._load()
        self.prune_stale()
        self._load_human_feedback()

    def _load(self) -> None:
        with self._lock:
            if not os.path.isfile(self.memory_path):
                self._data = ProjectMemoryData()
                return
            try:
                with open(self.memory_path, "r", encoding="utf-8") as f:
                    raw = f.read()
                if raw.strip():
                    self._data = ProjectMemoryData.model_validate_json(raw)
            except Exception as exc:
                logger.warning("[Memory] 加载记忆文件失败，将从空白记忆重建 (%s)", exc)
                self._data = ProjectMemoryData()

    def _load_human_feedback(self) -> None:
        """只读解析 .codegraph/human_feedback.md，绝不覆写用户手写反馈"""
        with self._lock:
            self._human_lessons = []
            if not os.path.isfile(self.human_feedback_path):
                return
            try:
                with open(self.human_feedback_path, "r", encoding="utf-8", errors="ignore") as f:
                    raw = f.read()
            except Exception:
                return

            # 剥离 HTML 注释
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
        with self._lock:
            atomic_write_text(self.memory_path, self._data.model_dump_json(indent=2))

    def _resolve_existing_file(self, rel_path: str) -> Optional[Tuple[str, str]]:
        """将相对路径安全解析为 (规范化相对路径, 绝对路径)；防越界并兼容 web/ 前缀"""
        raw = (rel_path or "").strip().replace("\\", "/")
        if not raw:
            return None
        if os.path.isabs(raw):
            hit = safe_resolve_within((self.client_root, self.project_root), raw, require_file=True)
            return (hit[1], hit[2]) if hit else None

        clean = raw.lstrip("./")
        if ".." in clean.split("/"):
            return None

        candidates_rel = [clean]
        client_base_name = os.path.basename(self.client_root).strip("/\\")
        if client_base_name and clean.startswith(client_base_name + "/"):
            candidates_rel.append(clean[len(client_base_name) + 1:])
        if clean.startswith("web/"):
            candidates_rel.append(clean[4:])

        for c_rel in candidates_rel:
            hit = safe_resolve_within((self.client_root, self.project_root), c_rel, require_file=True)
            if hit:
                return hit[1], hit[2]

        if "/" not in clean:
            bidx = self._get_basename_index()
            hit_b = bidx.get(clean.lower())
            if hit_b and os.path.isfile(hit_b[1]):
                return hit_b
        return None

    def _get_basename_index(self) -> Dict[str, Tuple[str, str]]:
        with self._lock:
            if self._basename_index is not None:
                return self._basename_index
            idx: Dict[str, Tuple[str, str]] = {}
            for base in (self.client_root, self.project_root):
                if not os.path.isdir(base):
                    continue
                for root, dirs, files in os.walk(base):
                    dirs[:] = [d for d in dirs if d not in DEFAULT_IGNORE_DIRS]
                    for fn in files:
                        fl = fn.lower()
                        if fl not in idx:
                            abs_p = os.path.abspath(os.path.join(root, fn))
                            idx[fl] = (os.path.relpath(abs_p, base).replace("\\", "/"), abs_p)
            self._basename_index = idx
            return idx

    def _file_sha12(self, abs_path: str) -> str:
        """带 (mtime_ns, size) 内存缓存的 SHA256[:12] 计算，避免同一轮批量运行反复全量读盘"""
        try:
            st = os.stat(abs_path)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return ""
        with self._lock:
            cached = self._stat_hash_cache.get(abs_path)
            if cached and cached[0] == sig[0] and cached[1] == sig[1]:
                return cached[2]
        try:
            h = hashlib.sha256()
            with open(abs_path, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    h.update(chunk)
            digest = h.hexdigest()[:12]
            with self._lock:
                self._stat_hash_cache[abs_path] = (sig[0], sig[1], digest)
            return digest
        except Exception:
            return ""

    def _is_fact_fresh(self, rel_path: str, stored_hash: str) -> bool:
        if not rel_path:
            return False
        resolved = self._resolve_existing_file(rel_path)
        if not resolved:
            return False
        _norm, abs_p = resolved
        if not stored_hash:
            return True
        return self._file_sha12(abs_p) == stored_hash

    def prune_stale(self) -> int:
        """校验所有绑定源码文件的 SHA256 指纹，变动或缺失时自动淘汰对应记忆"""
        with self._lock:
            pruned = 0
            fresh_apis: List[ApiMappingFact] = []
            for item in self._data.api_mappings:
                if self._is_fact_fresh(item.api_file, item.file_hash):
                    fresh_apis.append(item)
                else:
                    pruned += 1

            fresh_tables: List[TableFact] = []
            for item in self._data.table_facts:
                if not item.mapper_file or self._is_fact_fresh(item.mapper_file, item.file_hash):
                    fresh_tables.append(item)
                else:
                    pruned += 1

            fresh_summaries: List[ModuleSummaryFact] = []
            for item in self._data.module_summaries:
                if self._is_fact_fresh(item.file_path, item.file_hash):
                    fresh_summaries.append(item)
                else:
                    pruned += 1

            if pruned > 0:
                self._data.api_mappings = fresh_apis
                self._data.table_facts = fresh_tables
                self._data.module_summaries = fresh_summaries
                self.save()
            return pruned

    def get_snapshot(self) -> ProjectMemoryData:
        with self._lock:
            return self._data.model_copy(deep=True)

    def lookup_api_mappings(self, api_file_rel: str, func_names: List[str]) -> List[NetworkCall]:
        """快路径检索：基于已实证且指纹未变的 ApiMappingFact 直接还原 NetworkCall"""
        resolved = self._resolve_existing_file(api_file_rel)
        if not resolved:
            return []
        norm_rel, abs_p = resolved
        cur_hash = self._file_sha12(abs_p)
        wanted = {fn.strip() for fn in (func_names or []) if fn and fn.strip()}
        raw_norm = (api_file_rel or "").replace("\\", "/").lstrip("./").lower()
        norm_rel_l = norm_rel.lower()

        matched_calls: List[NetworkCall] = []
        seen = set()
        with self._lock:
            stale_found = False
            kept: List[ApiMappingFact] = []
            for fact in self._data.api_mappings:
                f_norm = fact.api_file.replace("\\", "/").lstrip("./").lower()
                # 按规范相对路径精确/后缀匹配，禁止不同目录下的同名文件（如 order/index.js 与 user/index.js）按 basename 串台
                if "/" in f_norm:
                    same_file = (
                        f_norm == norm_rel_l
                        or f_norm == raw_norm
                        or norm_rel_l.endswith("/" + f_norm)
                        or f_norm.endswith("/" + norm_rel_l)
                    )
                else:
                    same_file = (f_norm == norm_rel_l) or (f_norm == raw_norm)
                if same_file:
                    if fact.file_hash and fact.file_hash != cur_hash:
                        stale_found = True
                        continue
                    kept.append(fact)
                    if fact.func_name == "*" or (wanted and fact.func_name in wanted):
                        key = f"{fact.method.upper()}:{fact.path}"
                        if key not in seen:
                            seen.add(key)
                            fact.hit_count += 1
                            matched_calls.append(
                                NetworkCall(
                                    method=fact.method.upper(),
                                    path=fact.path,
                                    callee_name=fact.func_name if fact.func_name != "*" else (next(iter(wanted), "memory_api")),
                                    api_file=norm_rel,
                                    source="memory",
                                )
                            )
                else:
                    kept.append(fact)

            if stale_found:
                self._data.api_mappings = kept
                self.save()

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
        """按严格相关性与 2500 字符上限召回实证记忆，仅对命中候选惰性校验指纹，避免稀释主切片上下文"""
        route_l = (entry.route_path or "").lower()
        title_l = (entry.entry_title or "").lower()
        domain_tokens = self._route_domain_tokens(entry.route_path, entry.component_path)
        parent_prefix = "/" + "/".join([s for s in (entry.route_path or "").strip("/").split("/")[:3]]) if entry.route_path else ""

        rel_files: Set[str] = {
            (entry.component_path or "").replace("\\", "/").lower(),
            os.path.basename(entry.component_path or "").lower(),
        }
        for ac in ui_rules.aggregated_components:
            rel_files.add(ac.replace("\\", "/").lower())
            rel_files.add(os.path.basename(ac).lower())
        for nc in network_calls:
            if nc.api_file:
                rel_files.add(nc.api_file.replace("\\", "/").lower())
                rel_files.add(os.path.basename(nc.api_file).lower())
        for af in (unresolved_api_imports or {}):
            rel_files.add(af.replace("\\", "/").lower())
            rel_files.add(os.path.basename(af).lower())
        for bs in backend_slices:
            if bs.controller_file:
                rel_files.add(bs.controller_file.replace("\\", "/").lower())
                rel_files.add(os.path.basename(bs.controller_file).lower())
            for node in bs.call_tree:
                if node.file_path:
                    rel_files.add(node.file_path.replace("\\", "/").lower())
                    rel_files.add(os.path.basename(node.file_path).lower())

        def _scope_matches(scope: str) -> bool:
            sc = (scope or "*").strip().lower()
            if sc in ("*", "all", "global", ""):
                return True
            return sc in route_l or sc in title_l

        with self._lock:
            human_items = [l for l in self._human_lessons if _scope_matches(l.scope)]
            critic_items = sorted(
                [
                    l for l in self._data.feedback_lessons
                    if l.source != "HUMAN_OVERRIDE"
                    and (l.hit_count >= 2 or (l.scope != "*" and _scope_matches(l.scope)))
                    and _scope_matches(l.scope)
                ],
                key=lambda x: -x.hit_count,
            )[:5]

            api_items: List[ApiMappingFact] = []
            for am in self._data.api_mappings:
                af_l = am.api_file.replace("\\", "/").lower()
                if (
                    af_l in rel_files
                    or os.path.basename(af_l) in rel_files
                    or (domain_tokens and any(tok in af_l or tok in am.path.lower() for tok in domain_tokens))
                ):
                    if self._is_fact_fresh(am.api_file, am.file_hash):
                        api_items.append(am)
            api_items = sorted(api_items, key=lambda x: -x.hit_count)[:10]

            summary_items: List[ModuleSummaryFact] = []
            for ms in self._data.module_summaries:
                fp_l = ms.file_path.replace("\\", "/").lower()
                bn_l = os.path.basename(fp_l)
                if (
                    fp_l in rel_files
                    or bn_l in rel_files
                    or (domain_tokens and any(tok in fp_l for tok in domain_tokens))
                ):
                    if self._is_fact_fresh(ms.file_path, ms.file_hash):
                        summary_items.append(ms)
            summary_items = sorted(summary_items, key=lambda x: (-int(os.path.basename(x.file_path).lower() in rel_files), -x.hit_count))[:4]

            table_items: List[TableFact] = []
            for tf in self._data.table_facts:
                mf_l = (tf.mapper_file or "").replace("\\", "/").lower()
                if (
                    (mf_l and (mf_l in rel_files or os.path.basename(mf_l) in rel_files))
                    or (domain_tokens and any(tok in tf.table_name.lower() or tok in tf.entity_name.lower() or tok in mf_l for tok in domain_tokens))
                ):
                    if not tf.mapper_file or self._is_fact_fresh(tf.mapper_file, tf.file_hash):
                        table_items.append(tf)
            table_items = sorted(table_items, key=lambda x: -x.hit_count)[:8]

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
            # 预算不足时逐行裁剪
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
            _append_section(
                "#### 1. 人工审阅与强制约束 (HUMAN_OVERRIDE)",
                [f"- {h.rule_text}" for h in human_items],
            )
        if critic_items:
            _append_section(
                "#### 2. 高频实证避坑经验 (Critic 反馈沉淀)",
                [f"- ({c.hit_count}次触发) {c.rule_text}" for c in critic_items],
            )
        if api_items:
            _append_section(
                "#### 3. 已实证同域 API 封装映射",
                [f"- `{a.api_file}` `{a.func_name}` -> `{a.method} {a.path}`" for a in api_items],
            )
        if summary_items:
            sum_lines = []
            for ms in summary_items:
                extra = f"（规则: {'；'.join(ms.key_rules[:3])}）" if ms.key_rules else ""
                sum_lines.append(f"- `{ms.file_path}`: {ms.summary[:220]}{extra}")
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
        if len(body) + len(note) + 2 <= max_chars:
            return body + "\n\n" + note
        return body[:max_chars]

    @staticmethod
    def _extract_lessons_from_critic(critic_report: CriticReport) -> List[Tuple[str, str]]:
        """将 Critic 具体的单页 findings/issues/warnings 归一化为可复用的通用避坑教训（优先走结构化 code）"""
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
        }

        out: List[Tuple[str, str]] = []
        seen_ids: Set[str] = set()
        structured = getattr(critic_report, "findings", None) or []
        if structured:
            for f in structured:
                mapped = code_to_lesson.get(getattr(f, "code", ""))
                if mapped and mapped[0] not in seen_ids:
                    seen_ids.add(mapped[0])
                    out.append(mapped)
            if out:
                return out

        all_msgs = list(critic_report.issues or []) + list(critic_report.warnings or [])
        for msg in all_msgs:
            if not msg:
                continue
            if "关键变更/认证接口未在用例描述中显式体现" in msg:
                lid = "CRITIC_MISSING_WRITE_ENDPOINT"
                rule = code_to_lesson["MISSING_WRITE_ENDPOINT"][1]
            elif "静态源码已识别以下操作按钮" in msg or "静态源码已实证存在以下关键字段" in msg:
                lid = "CRITIC_RECALL_STATIC_UI"
                rule = code_to_lesson["MISSING_STATIC_FIELDS"][1]
            elif "具体岗位称谓" in msg:
                lid = "CRITIC_ACTOR_GROUNDING"
                rule = code_to_lesson["UNGROUNDED_ACTOR"][1]
            elif "未在本轮切片或工具读取中出现的源码文件" in msg:
                lid = "CRITIC_NO_FABRICATED_ANCHOR"
                rule = code_to_lesson["UNOBSERVED_ANCHOR"][1]
            elif "前端内部 UI/Loading 状态变量" in msg:
                lid = "CRITIC_NO_PSEUDO_INPUT"
                rule = code_to_lesson["PSEUDO_UI_INPUT"][1]
            else:
                continue
            if lid not in seen_ids:
                seen_ids.add(lid)
                out.append((lid, rule))
        return out

    @staticmethod
    def _verify_api_mapping_in_source(api_text: str, func_name: str, path: str) -> bool:
        """
        低成本静态实证核验：确认目标路径字面量（或末段路径特征）确实出现在该 API 函数体内，
        防止 LLM 上报或词元重叠兜底将错误路由写入快环记忆并污染后续页面。
        """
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
                window = api_text[m.start():m.start() + 650]
                # 截断到下一个顶层导出/函数声明或同级对象属性定义，避免串读相邻函数体
                next_decl = re.search(
                    r"\n\s*(?:export\s+|(?:async\s+)?function\s+|(?:const|let|var)\s+[A-Za-z_$][\w$]*\s*=)",
                    window[10:],
                )
                if next_decl:
                    window = window[:10 + next_decl.start()]
                else:
                    next_prop = re.search(r",\s*\n\s*[A-Za-z_$][\w$]*\s*(?::|\()", window[10:])
                    if next_prop:
                        window = window[:10 + next_prop.start() + 1]
                body = window.lower()

        if raw_path_l and raw_path_l in body:
            return True
        if len(clean_segs) >= 2 and f"{clean_segs[-2]}/{clean_segs[-1]}" in body:
            return True
        tail = clean_segs[-1]
        if len(tail) >= 2 and re.search(
            rf"""['"`/]{re.escape(tail)}(?:\.(?:do|action))?(?:['"`/?$]|$)""",
            body,
        ):
            return True
        return False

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
        for existing in self._data.api_mappings:
            if (
                existing.api_file.lower() == api_rel.lower()
                and existing.func_name == fn
                and existing.method == norm_method
                and existing.path == norm_path
            ):
                existing.file_hash = file_hash
                if backend_route:
                    existing.backend_route = backend_route
                existing.hit_count += 1
                existing.updated_at = _now_iso()
                return False
        self._data.api_mappings.append(
            ApiMappingFact(
                api_file=api_rel,
                func_name=fn,
                method=norm_method,
                path=norm_path,
                file_hash=file_hash,
                backend_route=backend_route,
                updated_at=_now_iso(),
            )
        )
        return True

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
        """
        实证门禁写入：
        - Gate 1: Critic 教训无论通过与否都会累计记录（允许从错误中学习）；
        - Gate 2: 事实性记忆（API 映射 / 物理表 / 模块摘要）仅在 Critic PASS 且绑定磁盘真实源码时入库。
        """
        counts = {"api_mappings": 0, "table_facts": 0, "module_summaries": 0, "feedback_lessons": 0}
        now = _now_iso()
        observed_lower = {p.replace("\\", "/").lower() for p in (observed_files or set()) if p}
        observed_base = {os.path.basename(p) for p in observed_lower}
        queried_lower = {p.replace("\\", "/").lower() for p in (tool_queried_files or set()) if p}
        queried_base = {os.path.basename(p) for p in queried_lower}

        def _in_set(rel_or_abs: str, full_set: Set[str], base_set: Set[str]) -> bool:
            n = rel_or_abs.replace("\\", "/").lstrip("./").lower()
            return n in full_set or os.path.basename(n) in base_set

        with self._lock:
            # ── Gate 1: Critic 教训沉淀（失败亦学） ──
            for lid, rule_txt in self._extract_lessons_from_critic(critic_report):
                existing_l = next((l for l in self._data.feedback_lessons if l.lesson_id == lid), None)
                if existing_l:
                    existing_l.hit_count += 1
                    existing_l.updated_at = now
                    if entry.route_path and entry.route_path not in existing_l.evidence_entries:
                        existing_l.evidence_entries.append(entry.route_path)
                        existing_l.evidence_entries = existing_l.evidence_entries[-20:]
                else:
                    self._data.feedback_lessons.append(
                        FeedbackLesson(
                            lesson_id=lid,
                            source="CRITIC_AUTO",
                            scope="*",
                            rule_text=rule_txt,
                            evidence_entries=[entry.route_path] if entry.route_path else [],
                            hit_count=1,
                            updated_at=now,
                        )
                    )
                counts["feedback_lessons"] += 1

            # ── Gate 2: 事实性记忆仅在 Critic PASS 且无阻断级幻觉告警 (memory_safe=True) 后写入 ──
            if not critic_report.passed or not getattr(critic_report, "memory_safe", True):
                if counts["feedback_lessons"] > 0:
                    self.save()
                return counts

            # A. ApiMappingFact（1: LLM 上报的 memory_discoveries；2: 确定性配对兜底）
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
                resolved = self._resolve_existing_file(raw_af)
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
                fhash = self._file_sha12(abs_af)
                if self._upsert_api_fact(norm_af, raw_fn, raw_m, raw_p, fhash, backend_route=matched_be):
                    counts["api_mappings"] += 1

            # 确定性配对兜底：将未解析 API 文件 + 实证读过的工具文件 + 已匹配后端路由的 api_contracts 绑定
            if unresolved_api_imports and asset.api_contracts:
                for api_rel, funcs in unresolved_api_imports.items():
                    resolved = self._resolve_existing_file(api_rel)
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
                    fhash = self._file_sha12(abs_af)

                    # 也收集 API 文件内导出的全部符号，便于同文件多接口一并配对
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
                            # 末端动作名强匹配（如 list/save/delete/start）
                            tail_seg = cpath.strip("/").split("/")[-1].lower()
                            if tail_seg and tail_seg in fn_tokens:
                                overlap += 2
                            if overlap > best_score:
                                best_score = overlap
                                best_fn = fn
                        if best_score >= 2 and best_fn and self._verify_api_mapping_in_source(api_text, best_fn, cpath):
                            if self._upsert_api_fact(norm_af, best_fn, cmethod, cpath, fhash, backend_route=be_name):
                                counts["api_mappings"] += 1

            # B. TableFact（确定性切片表 + 带真实源码锚点的 LLM 表）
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
                anchor_file = ""
                am = self.FILE_REF_RE.search(ts.source_anchor or "")
                if am:
                    cand_f = am.group(1)
                    if _in_set(cand_f, observed_lower, observed_base):
                        res_f = self._resolve_existing_file(cand_f)
                        if res_f:
                            anchor_file = res_f[0]
                if not anchor_file:
                    continue
                table_candidates.append((
                    tname,
                    ts.entity_name or "",
                    anchor_file,
                    ts.primary_key or "",
                    list(ts.key_columns or [])[:12],
                ))

            for tname, ename, mfile, pk, cols in table_candidates:
                res_m = self._resolve_existing_file(mfile) if mfile else None
                norm_m = res_m[0] if res_m else mfile.replace("\\", "/")
                fhash = self._file_sha12(res_m[1]) if res_m else ""
                existing_t = next((t for t in self._data.table_facts if t.table_name.lower() == tname.lower()), None)
                if existing_t:
                    existing_t.hit_count += 1
                    existing_t.updated_at = now
                    if ename and not existing_t.entity_name:
                        existing_t.entity_name = ename
                    if norm_m and not existing_t.mapper_file:
                        existing_t.mapper_file = norm_m
                        existing_t.file_hash = fhash
                    if pk and not existing_t.primary_key:
                        existing_t.primary_key = pk
                    if cols and len(cols) > len(existing_t.key_columns):
                        existing_t.key_columns = cols
                else:
                    self._data.table_facts.append(
                        TableFact(
                            table_name=tname,
                            entity_name=ename,
                            mapper_file=norm_m,
                            primary_key=pk,
                            key_columns=cols,
                            file_hash=fhash,
                            updated_at=now,
                        )
                    )
                    counts["table_facts"] += 1

            # C. ModuleSummaryFact（来自 LLM 上报的已观测模块摘要，最多 3 条/次）
            for ms in (disc.get("module_summaries") or [])[:3]:
                if not isinstance(ms, dict):
                    continue
                raw_fp = str(ms.get("file_path") or "").strip()
                raw_sum = str(ms.get("summary") or "").strip()
                if not raw_fp or not raw_sum:
                    continue
                resolved = self._resolve_existing_file(raw_fp)
                if not resolved:
                    continue
                norm_fp, abs_fp = resolved
                if not (_in_set(norm_fp, observed_lower, observed_base) or _in_set(raw_fp, queried_lower, queried_base)):
                    continue
                fhash = self._file_sha12(abs_fp)
                krules = [str(x).strip()[:120] for x in (ms.get("key_rules") or []) if str(x).strip()][:5]
                trimmed_sum = raw_sum[:300]
                existing_m = next((m for m in self._data.module_summaries if m.file_path.lower() == norm_fp.lower()), None)
                if existing_m:
                    existing_m.summary = trimmed_sum
                    if krules:
                        existing_m.key_rules = krules
                    existing_m.file_hash = fhash
                    existing_m.hit_count += 1
                    existing_m.updated_at = now
                else:
                    self._data.module_summaries.append(
                        ModuleSummaryFact(
                            file_path=norm_fp,
                            summary=trimmed_sum,
                            key_rules=krules,
                            file_hash=fhash,
                            updated_at=now,
                        )
                    )
                    counts["module_summaries"] += 1

            self.save()
            return counts
