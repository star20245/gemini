import datetime
import hashlib
import json
import logging
import os
import re
import threading
from typing import Dict, Iterable, List, Optional, Set, Tuple, get_args

from ..client.base import ClientEntry, NetworkCall, UIRules
from ..utils import atomic_write_text, safe_resolve_within
from .models import ApiMappingFact, FactKind, FactLedger, FeedbackLesson, VerifiedFact

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


class VerifiedFactStore:
    DEFAULT_REL_PATH = os.path.join(".casebuilder", "facts.json")
    HUMAN_FEEDBACK_REL_PATH = os.path.join(".casebuilder", "human_feedback.md")

    def __init__(
        self, project_root: str, client_root: Optional[str] = None, facts_path: Optional[str] = None,
        human_feedback_path: Optional[str] = None, clear: bool = False, load_existing: bool = True,
    ):
        self.project_root = os.path.abspath(project_root)
        self.client_root = os.path.abspath(client_root) if client_root else self.project_root
        self.facts_path = os.path.abspath(facts_path or os.path.join(self.project_root, self.DEFAULT_REL_PATH))
        self.human_feedback_path = os.path.abspath(human_feedback_path or os.path.join(self.project_root, self.HUMAN_FEEDBACK_REL_PATH))
        self._lock = threading.RLock()
        self._ledger = FactLedger()
        self._stat_hash_cache: Dict[str, Tuple[int, int, str]] = {}
        self._human_lessons: List[FeedbackLesson] = []
        if clear and os.path.isfile(self.facts_path):
            try:
                os.remove(self.facts_path)
            except OSError:
                pass
        if load_existing:
            self._load()
        self._load_human_feedback()

    @staticmethod
    def composite_key(kind: str, key: str) -> str:
        return f"{kind}:{key}"

    def _load(self) -> None:
        with self._lock:
            if not os.path.isfile(self.facts_path):
                self._ledger = FactLedger()
                return
            try:
                with open(self.facts_path, "r", encoding="utf-8") as f:
                    raw = f.read()
                if raw.strip():
                    data = json.loads(raw)
                    if isinstance(data, dict) and isinstance(data.get("facts"), dict):
                        valid = set(get_args(FactKind))
                        data["facts"] = {k: v for k, v in data["facts"].items() if not (isinstance(v, dict) and v.get("kind") not in valid)}
                    self._ledger = FactLedger.model_validate(data)
            except Exception as exc:
                logger.warning("[Facts] 加载事实库失败，将从空白重建 (%s)", exc)
                self._ledger = FactLedger()

    def save(self) -> None:
        with self._lock:
            atomic_write_text(self.facts_path, self._ledger.model_dump_json(indent=2))

    def clear(self) -> None:
        with self._lock:
            self._ledger = FactLedger()
            if os.path.isfile(self.facts_path):
                try:
                    os.remove(self.facts_path)
                except OSError:
                    pass

    def resolve_existing_file(self, rel_path: str) -> Optional[Tuple[str, str]]:
        raw = (rel_path or "").strip().replace("\\", "/")
        if not raw:
            return None
        if os.path.isabs(raw):
            hit = safe_resolve_within((self.client_root, self.project_root), raw, require_file=True)
            return (os.path.relpath(hit[2], self.project_root).replace("\\", "/"), hit[2]) if hit else None
        clean = raw.lstrip("./")
        if ".." in clean.split("/"):
            return None
        cands = [clean]
        cname = os.path.basename(self.client_root).strip("/\\")
        if cname and clean.startswith(cname + "/"):
            cands.append(clean[len(cname) + 1:])
        for c_rel in cands:
            if hit := safe_resolve_within((self.client_root, self.project_root), c_rel, require_file=True):
                return os.path.relpath(hit[2], self.project_root).replace("\\", "/"), hit[2]
        return None

    def file_sha12(self, abs_path: str) -> str:
        try:
            st = os.stat(abs_path)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return ""
        with self._lock:
            if (cached := self._stat_hash_cache.get(abs_path)) and cached[0] == sig[0] and cached[1] == sig[1]:
                return cached[2]
        try:
            h = hashlib.sha256()
            with open(abs_path, "rb") as f:
                while chunk := f.read(65536):
                    h.update(chunk)
            digest = h.hexdigest()[:12]
        except Exception:
            return ""
        with self._lock:
            self._stat_hash_cache[abs_path] = (sig[0], sig[1], digest)
        return digest

    def compute_file_hashes(self, rel_paths: Iterable[str]) -> Dict[str, str]:
        hashes, seen = {}, set()
        for raw in rel_paths:
            if raw and (res := self.resolve_existing_file(raw)) and res[1] not in seen:
                seen.add(res[1])
                if d := self.file_sha12(res[1]):
                    hashes[res[0]] = d
        return hashes

    def is_fresh(self, evidence_hashes: Dict[str, str]) -> bool:
        if not evidence_hashes:
            return False
        for rel_p, sh in evidence_hashes.items():
            if not rel_p or not sh or not (res := self.resolve_existing_file(rel_p)) or self.file_sha12(res[1]) != sh:
                return False
        return True

    def _is_fact_valid(self, fact: VerifiedFact, *, verifier_version: Optional[str] = None) -> bool:
        return (verifier_version is None or fact.verifier_version == verifier_version) and self.is_fresh(fact.evidence_hashes)

    def get_fresh(self, kind: FactKind, key: str, *, verifier_version: Optional[str] = None) -> Optional[VerifiedFact]:
        ck = self.composite_key(kind, key)
        with self._lock:
            fact = self._ledger.facts.get(ck)
            if fact is None:
                return None
            if not self._is_fact_valid(fact, verifier_version=verifier_version):
                del self._ledger.facts[ck]
                self.save()
                return None
            return fact.model_copy(deep=True)

    def list_fresh(self, kind: FactKind, *, verifier_version: Optional[str] = None) -> List[VerifiedFact]:
        out, stale = [], []
        with self._lock:
            for ck, fact in self._ledger.facts.items():
                if fact.kind != kind:
                    continue
                if not self._is_fact_valid(fact, verifier_version=verifier_version):
                    stale.append(ck)
                else:
                    out.append(fact.model_copy(deep=True))
            if stale:
                for ck in stale:
                    self._ledger.facts.pop(ck, None)
                self.save()
        return out

    def put(self, fact: VerifiedFact, *, require_evidence: bool = True, persist: bool = True) -> bool:
        if require_evidence and not self.is_fresh(fact.evidence_hashes):
            return False
        ck = self.composite_key(fact.kind, fact.key)
        with self._lock:
            stored = fact.model_copy(deep=True)
            stored.updated_at = stored.updated_at or _now_iso()
            self._ledger.facts[ck] = stored
            if persist:
                self.save()
        return True

    def delete(self, kind: FactKind, key: str, *, persist: bool = True) -> bool:
        with self._lock:
            removed = self._ledger.facts.pop(self.composite_key(kind, key), None) is not None
            if removed and persist:
                self.save()
            return removed

    def prune_stale(self) -> int:
        with self._lock:
            stale = [ck for ck, f in self._ledger.facts.items() if not self._is_fact_valid(f)]
            for ck in stale:
                self._ledger.facts.pop(ck, None)
            if stale:
                self.save()
            return len(stale)

    def _load_human_feedback(self) -> None:
        lessons: List[FeedbackLesson] = []
        if os.path.isfile(self.human_feedback_path):
            try:
                with open(self.human_feedback_path, "r", encoding="utf-8", errors="ignore") as f:
                    raw = f.read()
                cleaned = re.sub(r"<!--[\s\S]*?-->", "", raw)
                for raw_line in cleaned.splitlines():
                    line = raw_line.strip()
                    if not line or line.startswith(("#", ">")):
                        continue
                    line = line[2:].strip() if line.startswith(("- ", "* ")) else line
                    scope = "*"
                    if sm := re.search(r"\[scope:\s*([^\]]+)\]", line, re.I):
                        scope = sm.group(1).strip() or "*"
                        line = (line[:sm.start()] + line[sm.end():]).strip()
                    if line:
                        lessons.append(FeedbackLesson(lesson_id=f"HUMAN_{len(lessons) + 1:03d}", source="HUMAN_OVERRIDE", scope=scope, rule_text=line[:400], hit_count=99, updated_at=_now_iso()))
            except Exception:
                pass
        with self._lock:
            self._human_lessons = lessons

    def get_human_lessons(self) -> List[FeedbackLesson]:
        with self._lock:
            return list(self._human_lessons)

    def lookup_api_mappings(self, api_file_rel: str, func_names: List[str]) -> List[NetworkCall]:
        res = self.resolve_existing_file(api_file_rel)
        if not res:
            return []
        norm_rel, norm_l = res[0], res[0].lower()
        raw_l = (api_file_rel or "").replace("\\", "/").lstrip("./").lower()
        wanted = {fn.strip() for fn in (func_names or []) if fn and fn.strip()}
        calls, seen = [], set()
        for fact in self.list_fresh("api_mapping"):
            try:
                am = ApiMappingFact.model_validate(fact.payload)
            except Exception:
                continue
            fl = am.api_file.replace("\\", "/").lstrip("./").lower()
            if fl not in (norm_l, raw_l) and not norm_l.endswith("/" + fl) and not fl.endswith("/" + norm_l):
                continue
            if am.func_name == "*" or (wanted and am.func_name in wanted):
                key = f"{am.method.upper()}:{am.path}"
                if key not in seen:
                    seen.add(key)
                    calls.append(NetworkCall(method=am.method.upper(), path=am.path, callee_name=am.func_name if am.func_name != "*" else next(iter(wanted), "memory_api"), api_file=norm_rel, source="memory"))
        return calls

    def upsert_api_mapping(self, api_rel: str, func_name: str, method: str, path: str, file_hash: str, backend_route: str = "", *, persist: bool = True) -> bool:
        nm, np = (method or "POST").strip().upper(), (path or "").strip()
        if not np.startswith("/") or np.lstrip("/").startswith("{param}"):
            return False
        fn = (func_name or "*").strip() or "*"
        fkey = f"{api_rel.lower()}#{fn}#{nm}#{np}"
        existing, now = self.get_fresh("api_mapping", fkey), _now_iso()
        if existing:
            am = ApiMappingFact.model_validate(existing.payload)
            am.file_hash, am.hit_count, am.updated_at = file_hash, am.hit_count + 1, now
            if backend_route:
                am.backend_route = backend_route
            self.put(VerifiedFact(kind="api_mapping", key=fkey, payload=am.model_dump(), evidence_hashes={api_rel: file_hash}, hit_count=am.hit_count, updated_at=now), persist=persist)
            return False
        am = ApiMappingFact(api_file=api_rel, func_name=fn, method=nm, path=np, file_hash=file_hash, backend_route=backend_route, updated_at=now)
        return self.put(VerifiedFact(kind="api_mapping", key=fkey, payload=am.model_dump(), evidence_hashes={api_rel: file_hash}, hit_count=1, updated_at=now), persist=persist)

    @staticmethod
    def _route_domain_tokens(route_path: str, component_path: str) -> Set[str]:
        tokens: Set[str] = set()
        for src in (route_path or "", component_path or ""):
            for seg in src.replace("\\", "/").split("/"):
                if seg and seg not in ("src", "views", "components") and os.path.splitext(seg)[0].lower() != "index":
                    tokens.add(seg.lower())
                    tokens.update(p.lower() for p in re.split(r"[^A-Za-z0-9]+", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", seg)) if len(p) >= 2)
        return {t for t in tokens if len(t) >= 3}

    def format_context_for_prompt(
        self, entry: ClientEntry, ui_rules: UIRules, network_calls: List[NetworkCall],
        unresolved_api_imports: Optional[Dict[str, List[str]]] = None, max_chars: int = 2500,
    ) -> str:
        route_l, title_l = (entry.route_path or "").lower(), (entry.entry_title or "").lower()
        dtokens = self._route_domain_tokens(entry.route_path, entry.component_path)
        rel_files: Set[str] = set()
        for p in [entry.component_path, *ui_rules.aggregated_components, *(nc.api_file for nc in network_calls if nc.api_file), *(unresolved_api_imports or {}).keys()]:
            if p:
                np = p.replace("\\", "/").lower()
                rel_files.update((np, os.path.basename(np)))

        human_items = [l for l in self.get_human_lessons() if (sc := (l.scope or "*").strip().lower()) in ("*", "all", "global", "") or sc in route_l or sc in title_l]
        api_facts: List[ApiMappingFact] = []
        for f in self.list_fresh("api_mapping"):
            try:
                api_facts.append(ApiMappingFact.model_validate(f.payload))
            except Exception:
                continue
        api_items = sorted(
            [am for am in api_facts if am.api_file.replace("\\", "/").lower() in rel_files or os.path.basename(am.api_file).lower() in rel_files or (dtokens and any(t in am.api_file.lower() or t in am.path.lower() for t in dtokens))],
            key=lambda x: -x.hit_count,
        )[:10]

        sections, used = [], 0
        for hdr, lines in (
            ("#### 1. 人工审阅与强制约束 (HUMAN_OVERRIDE)", [f"- {h.rule_text}" for h in human_items]),
            ("#### 2. 已实证同域 API 封装映射", [f"- `{a.api_file}` `{a.func_name}` -> `{a.method} {a.path}`" for a in api_items]),
        ):
            if not lines:
                continue
            blk = hdr + "\n" + "\n".join(lines)
            if used + len(blk) + 2 <= max_chars:
                sections.append(blk)
                used += len(blk) + 2
            elif (avail := max_chars - used - len(hdr) - 4) >= 60:
                kept, cur = [], 0
                for ln in lines:
                    if cur + len(ln) + 1 > avail:
                        break
                    kept.append(ln)
                    cur += len(ln) + 1
                if kept:
                    blk2 = hdr + "\n" + "\n".join(kept)
                    sections.append(blk2)
                    used += len(blk2) + 2
        if not sections:
            return ""
        note = "> 以上记忆条目均已通过源码指纹与确定性校验；如核心逻辑已清晰，请直接输出最终结果，避免重复分页补读已掌握文件。"
        body = "\n\n".join(sections)
        return (body + "\n\n" + note) if len(body) + len(note) + 2 <= max_chars else body[:max_chars]
