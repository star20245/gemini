import datetime
import hashlib
import logging
import os
import threading
from typing import Dict, Iterable, List, Optional, Tuple

from ..utils import atomic_write_text, safe_resolve_within
from .models import FactKind, FactLedger, VerifiedFact

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


class VerifiedFactStore:
    """
    Unified evidence-backed fact store persisted under <project_root>/.casebuilder/facts.json.
    All facts (except feedback_lesson) are bound to source file SHA256[:12] hashes and
    automatically evicted when any evidence file changes or disappears.
    """

    DEFAULT_REL_PATH = os.path.join(".casebuilder", "facts.json")
    HUMAN_FEEDBACK_REL_PATH = os.path.join(".casebuilder", "human_feedback.md")

    def __init__(
        self,
        project_root: str,
        client_root: Optional[str] = None,
        facts_path: Optional[str] = None,
        human_feedback_path: Optional[str] = None,
        clear: bool = False,
        load_existing: bool = True,
    ):
        self.project_root = os.path.abspath(project_root)
        self.client_root = os.path.abspath(client_root) if client_root else self.project_root
        self.facts_path = os.path.abspath(
            facts_path or os.path.join(self.project_root, self.DEFAULT_REL_PATH)
        )
        self.human_feedback_path = os.path.abspath(
            human_feedback_path or os.path.join(self.project_root, self.HUMAN_FEEDBACK_REL_PATH)
        )
        self._lock = threading.RLock()
        self._ledger = FactLedger()
        self._stat_hash_cache: Dict[str, Tuple[int, int, str]] = {}

        if clear and os.path.isfile(self.facts_path):
            try:
                os.remove(self.facts_path)
            except OSError:
                pass

        if load_existing:
            self._load()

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
                    self._ledger = FactLedger.model_validate_json(raw)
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
        """Safely resolve a project/client relative path to (canonical_rel, abs_path) without basename guessing."""
        raw = (rel_path or "").strip().replace("\\", "/")
        if not raw:
            return None
        if os.path.isabs(raw):
            hit = safe_resolve_within((self.client_root, self.project_root), raw, require_file=True)
            if not hit:
                return None
            abs_p = hit[2]
            rel_proj = os.path.relpath(abs_p, self.project_root).replace("\\", "/")
            return (rel_proj, abs_p)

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
                abs_p = hit[2]
                rel_proj = os.path.relpath(abs_p, self.project_root).replace("\\", "/")
                return (rel_proj, abs_p)
        return None

    def file_sha12(self, abs_path: str) -> str:
        """Compute SHA256[:12] with (mtime_ns, size) in-memory cache."""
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

    def compute_file_hashes(self, rel_paths: Iterable[str]) -> Dict[str, str]:
        """Hash all resolvable on-disk files, keyed by project-relative POSIX path."""
        hashes: Dict[str, str] = {}
        seen_abs: set[str] = set()
        for raw in rel_paths:
            if not raw:
                continue
            resolved = self.resolve_existing_file(raw)
            if not resolved:
                continue
            canon_rel, abs_p = resolved
            if abs_p in seen_abs:
                continue
            seen_abs.add(abs_p)
            digest = self.file_sha12(abs_p)
            if digest:
                hashes[canon_rel] = digest
        return hashes

    def is_fresh(self, evidence_hashes: Dict[str, str]) -> bool:
        """Return True iff evidence_hashes is non-empty and every file matches its stored SHA256[:12]."""
        if not evidence_hashes:
            return False
        for rel_path, stored_hash in evidence_hashes.items():
            if not rel_path or not stored_hash:
                return False
            resolved = self.resolve_existing_file(rel_path)
            if not resolved:
                return False
            _canon, abs_p = resolved
            if self.file_sha12(abs_p) != stored_hash:
                return False
        return True

    def _is_fact_valid(self, fact: VerifiedFact, *, verifier_version: Optional[str] = None) -> bool:
        if verifier_version is not None and fact.verifier_version != verifier_version:
            return False
        if fact.kind == "feedback_lesson":
            return True
        return self.is_fresh(fact.evidence_hashes)

    def get_fresh(
        self,
        kind: FactKind,
        key: str,
        *,
        verifier_version: Optional[str] = None,
    ) -> Optional[VerifiedFact]:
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

    def list_fresh(
        self,
        kind: FactKind,
        *,
        verifier_version: Optional[str] = None,
    ) -> List[VerifiedFact]:
        out: List[VerifiedFact] = []
        stale_keys: List[str] = []
        with self._lock:
            for ck, fact in self._ledger.facts.items():
                if fact.kind != kind:
                    continue
                if not self._is_fact_valid(fact, verifier_version=verifier_version):
                    stale_keys.append(ck)
                    continue
                out.append(fact.model_copy(deep=True))
            if stale_keys:
                for ck in stale_keys:
                    self._ledger.facts.pop(ck, None)
                self.save()
        return out

    def put(self, fact: VerifiedFact, *, require_evidence: bool = True, persist: bool = True) -> bool:
        if require_evidence and fact.kind != "feedback_lesson":
            if not self.is_fresh(fact.evidence_hashes):
                return False
        ck = self.composite_key(fact.kind, fact.key)
        with self._lock:
            stored = fact.model_copy(deep=True)
            if not stored.updated_at:
                stored.updated_at = _now_iso()
            self._ledger.facts[ck] = stored
            if persist:
                self.save()
        return True

    def delete(self, kind: FactKind, key: str, *, persist: bool = True) -> bool:
        ck = self.composite_key(kind, key)
        with self._lock:
            removed = self._ledger.facts.pop(ck, None) is not None
            if removed and persist:
                self.save()
            return removed

    def prune_stale(self) -> int:
        with self._lock:
            stale_keys = [
                ck for ck, fact in self._ledger.facts.items()
                if not self._is_fact_valid(fact)
            ]
            if not stale_keys:
                return 0
            for ck in stale_keys:
                self._ledger.facts.pop(ck, None)
            self.save()
            return len(stale_keys)
