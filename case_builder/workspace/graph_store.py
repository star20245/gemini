"""Language-agnostic CodeGraph SQLite topology store with pooled connections and RepoIndex."""
from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

from ..config import ProjectConfig
from ..languages import language_family
from ..utils import DEFAULT_IGNORE_DIRS, norm_rel_path
from .models import (
    BackendSlice,
    CallTreeMeta,
    CallTreeNode,
    FileSpanSpec,
    NodeSpanMeta,
    ScopeSeedSpec,
)
from .repo_index import RepoIndex
from .schema_extractor import ISchemaExtractor, JavaOrmSchemaExtractor

logger = logging.getLogger(__name__)


class GraphStore:
    """Queries `.codegraph/codegraph.db` for routes, call trees, cross-tier edges, FTS5 search, and enclosing symbols."""

    CTE_NOISE_METHODS = ("success", "fail", "ok", "error", "toString", "equals", "hashCode", "getId", "setId", "builder", "build")
    MAX_SLICE_NODES = 40
    CROSS_TIER_CLIENT_TO_SERVER = "client→server"
    FRONTEND_TRAVERSAL_LANGS = ("typescript", "javascript", "tsx", "jsx", "vue", "svelte", "astro")
    _TEST_FILE_RE = re.compile(r"(?:^|/)(?:__tests__|tests|test)/|\.(?:test|spec)\.[^/]+$|_tests?\.[a-z0-9]+$", re.I)

    def __init__(
        self,
        project_root: str,
        *,
        auto_index: bool = True,
        project_config: Optional[ProjectConfig] = None,
        ignore_path_patterns: Optional[List[str]] = None,
        repo_index: Optional[RepoIndex] = None,
        schema_extractors: Optional[Sequence[ISchemaExtractor]] = None,
    ) -> None:
        self.project_root = os.path.abspath(project_root)
        self.db_path = os.path.join(self.project_root, ".codegraph", "codegraph.db")
        self.project_config = project_config or ProjectConfig()
        self._repo_index = repo_index

        raw_ign = list(self.project_config.project.ignore_path_patterns) + list(ignore_path_patterns or [])
        self._ignore_path_patterns: Tuple[str, ...] = tuple(dict.fromkeys(p.strip() for p in raw_ign if p and p.strip()))
        extra_noise = [m.strip() for m in self.project_config.backend_slicing.noise_methods if m and m.strip()]
        self._cte_noise_methods = tuple(dict.fromkeys(list(self.CTE_NOISE_METHODS) + extra_noise))
        custom_max = self.project_config.backend_slicing.max_slice_nodes
        self._max_slice_nodes = int(custom_max) if custom_max and int(custom_max) > 0 else self.MAX_SLICE_NODES
        self._schema_extractors: Tuple[ISchemaExtractor, ...] = (
            tuple(schema_extractors)
            if schema_extractors is not None
            else (JavaOrmSchemaExtractor(project_config=self.project_config),)
        )

        self._routes_cache: Optional[List[Dict[str, Any]]] = None
        self._route_slice_cache: Dict[Any, BackendSlice] = {}
        self._symbol_slice_cache: Dict[Any, BackendSlice] = {}
        self._meta_cache: Dict[Tuple[str, str, str, int], CallTreeMeta] = {}
        self._node_lang_cache: Dict[str, str] = {}
        self._enclosing_cache: Dict[Tuple[str, int], Optional[Tuple[int, int]]] = {}
        self._edge_metadata_supported: Optional[bool] = None
        self._fts_supported: Optional[bool] = None
        self._lock = threading.Lock()
        self._tlocal = threading.local()

        if auto_index and not self.is_indexed():
            self.ensure_indexed()

    @property
    def repo_index(self) -> RepoIndex:
        if self._repo_index is None:
            self._repo_index = RepoIndex(self.project_root)
        return self._repo_index

    def is_indexed(self) -> bool:
        return os.path.isfile(self.db_path)

    @contextlib.contextmanager
    def db_session(self) -> Iterator[Optional[sqlite3.Connection]]:
        """Reuse one thread-local SQLite connection across nested calls and close cleanly on exit."""
        existing = getattr(self._tlocal, "conn", None)
        if existing is not None:
            yield existing
            return
        if not self.is_indexed():
            yield None
            return
        db_uri = f"{Path(self.db_path).resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(db_uri, uri=True)
        try:
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("PRAGMA cache_size = -16384")
            self._tlocal.conn = conn
            yield conn
        finally:
            self._tlocal.conn = None
            try:
                conn.close()
            except Exception:
                pass

    @contextlib.contextmanager
    def _use_conn(self, conn: Optional[sqlite3.Connection] = None) -> Iterator[Optional[sqlite3.Connection]]:
        if conn is not None:
            yield conn
            return
        with self.db_session() as c:
            yield c

    def _sql_clauses(self, allowed_langs: Optional[Tuple[str, ...]], alias: str = "n") -> Tuple[str, Tuple[str, ...], str, Tuple[str, ...]]:
        lc, lp = "", ()
        if allowed_langs:
            lc = f"AND LOWER(COALESCE({alias}.language, '')) IN ({','.join(['?'] * len(allowed_langs))})"
            lp = tuple(l.lower() for l in allowed_langs)
        nc, np = "", ()
        if self._cte_noise_methods:
            nc = f"AND {alias}.name NOT IN ({','.join(['?'] * len(self._cte_noise_methods))})"
            np = tuple(self._cte_noise_methods)
        return lc, lp, nc, np

    @staticmethod
    def _build_node_filter_sql(alias: str = "n") -> str:
        """Build language-agnostic SQL predicates pruning DTO/VO boilerplate and leaf-only accessors."""
        fp = f"REPLACE(LOWER(COALESCE({alias}.file_path, '')), '\\', '/')"
        return (
            f"AND NOT ({alias}.kind IN ('method', 'function') AND ("
            f"{fp} LIKE '%/dto/%' OR {fp} LIKE 'dto/%' OR {fp} LIKE '%/dtos/%' OR {fp} LIKE 'dtos/%' "
            f"OR {fp} LIKE '%dto.%' OR {fp} LIKE '%dtos.%' "
            f"OR {fp} LIKE '%/vo/%' OR {fp} LIKE '%/vos/%' OR {fp} LIKE 'vo/%' OR {fp} LIKE 'vos/%'"
            f")) "
            f"AND NOT ({alias}.kind IN ('method', 'function') "
            f"AND {alias}.start_line IS NOT NULL AND {alias}.end_line IS NOT NULL "
            f"AND ({alias}.end_line - {alias}.start_line) <= 3 "
            f"AND ("
            f"{alias}.name GLOB 'get[A-Z]*' OR {alias}.name GLOB 'set[A-Z]*' OR {alias}.name GLOB 'is[A-Z]*' "
            f"OR {alias}.name GLOB 'get_[A-Za-z0-9]*' OR {alias}.name GLOB 'set_[A-Za-z0-9]*' OR {alias}.name GLOB 'is_[A-Za-z0-9]*'"
            f") "
            f"AND NOT EXISTS (SELECT 1 FROM edges e_out WHERE e_out.source = {alias}.id AND e_out.kind = 'calls'))"
        )

    def find_enclosing_node(self, rel_path: str, line_no: int) -> Optional[Tuple[int, int]]:
        """Return tightest enclosing function/method/class/component line span for `rel_path:line_no`."""
        norm = norm_rel_path(rel_path)
        if not norm or not self.is_indexed():
            return None
        key = (norm, int(line_no))
        with self._lock:
            if key in self._enclosing_cache:
                return self._enclosing_cache[key]
        span: Optional[Tuple[int, int]] = None
        try:
            with self._use_conn() as conn:
                if conn is not None:
                    row = conn.execute(
                        "SELECT start_line, end_line FROM nodes "
                        "WHERE REPLACE(LOWER(COALESCE(file_path, '')), '\\', '/') = ? "
                        "AND kind IN ('method', 'function', 'component', 'class', 'struct', 'interface') "
                        "AND start_line IS NOT NULL AND end_line IS NOT NULL "
                        "AND start_line <= ? AND end_line >= ? "
                        "ORDER BY (end_line - start_line) ASC LIMIT 1",
                        (norm.lower(), int(line_no), int(line_no)),
                    ).fetchone()
                    if row and row[0] and row[1] and int(row[1]) >= int(row[0]):
                        span = (int(row[0]), int(row[1]))
        except Exception:
            span = None
        with self._lock:
            self._enclosing_cache[key] = span
        return span

    def get_file_symbols(self, rel_path: str, limit: int = 16) -> List[Dict[str, Any]]:
        norm = norm_rel_path(rel_path)
        if not norm or not self.is_indexed():
            return []
        try:
            with self._use_conn() as conn:
                if conn is None:
                    return []
                rows = conn.execute(
                    "SELECT name, kind, start_line, end_line FROM nodes "
                    "WHERE file_path = ? AND kind IN ('function', 'method', 'component', 'class', 'struct', 'interface') "
                    "AND start_line IS NOT NULL AND end_line IS NOT NULL AND (end_line - start_line) >= 3 "
                    "ORDER BY (end_line - start_line) DESC, start_line ASC LIMIT ?",
                    (norm, max(1, int(limit))),
                ).fetchall()
            syms = [{"name": r[0], "kind": r[1], "start_line": int(r[2]), "end_line": int(r[3])} for r in rows]
            syms.sort(key=lambda s: (s["start_line"], -s["end_line"]))
            return syms
        except Exception:
            return []

    def _has_edge_metadata(self, conn: sqlite3.Connection) -> bool:
        if self._edge_metadata_supported is not None:
            return self._edge_metadata_supported
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(edges)").fetchall()}
            if "metadata" not in cols:
                self._edge_metadata_supported = False
                return False
            conn.execute("SELECT json_extract('{}', '$.tier')").fetchone()
            self._edge_metadata_supported = True
            return True
        except Exception:
            self._edge_metadata_supported = False
            return False

    def _has_fts_index(self, conn: sqlite3.Connection) -> bool:
        if self._fts_supported is not None:
            return self._fts_supported
        try:
            self._fts_supported = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'nodes_fts' LIMIT 1"
            ).fetchone() is not None
        except Exception:
            self._fts_supported = False
        return self._fts_supported

    def get_covering_symbol_names(self, rel_path: str, lines: Set[int]) -> Set[str]:
        norm = norm_rel_path(rel_path)
        if not norm or not lines or not self.is_indexed():
            return set()
        try:
            with self._use_conn() as conn:
                if conn is None:
                    return set()
                rows = conn.execute(
                    "SELECT name, start_line, end_line FROM nodes WHERE file_path = ? AND kind != 'file' AND start_line IS NOT NULL AND end_line IS NOT NULL",
                    (norm,),
                ).fetchall()
            return {name for name, sl, el in rows if name and any(int(sl) <= ln <= int(el) for ln in lines)}
        except Exception:
            return set()

    def get_non_callable_symbol_names(self, rel_path: str) -> Set[str]:
        norm = norm_rel_path(rel_path)
        if not norm or not self.is_indexed():
            return set()
        try:
            with self._use_conn() as conn:
                if conn is None:
                    return set()
                rows = conn.execute(
                    "SELECT name FROM nodes WHERE file_path = ? AND kind IN ('interface', 'type_alias', 'enum')",
                    (norm,),
                ).fetchall()
            return {r[0] for r in rows if r and r[0]}
        except Exception:
            return set()

    @staticmethod
    def _parse_cross_tier_endpoint(target_kind: str, target_name: str, meta: Dict[str, Any]) -> Tuple[str, str]:
        channel = str(meta.get("channel") or "").strip().lower()
        if target_kind == "route" or channel == "http":
            rm, rh = str(meta.get("method") or "").strip().upper(), str(meta.get("href") or "").strip()
            if (not rm or not rh) and target_name:
                m = re.match(r"^(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS|ALL|ANY)\s+(.+)$", target_name.strip(), re.I)
                if m:
                    rm, rh = rm or m.group(1).upper(), rh or m.group(2).strip()
            return rm or "POST", rh or target_name
        if cmd := str(meta.get("command") or "").strip():
            return "IPC", cmd
        if ev := str(meta.get("event") or "").strip():
            return (channel.upper() or "EVENT"), ev
        return (channel.upper() or "RPC"), target_name

    @staticmethod
    def _line_span_where(conn: sqlite3.Connection, fpath: str, s_ln: int, e_ln: int) -> Tuple[str, Tuple[Any, ...]]:
        base = "file_path = ? AND kind NOT IN ('file', 'route') AND start_line IS NOT NULL AND end_line IS NOT NULL"
        for cond, q_args in (
            ("start_line >= ? AND end_line <= ?", (fpath, s_ln, e_ln)),
            ("start_line >= ? AND start_line <= ?", (fpath, s_ln, e_ln)),
            ("start_line <= ? AND end_line >= ?", (fpath, e_ln, s_ln)),
        ):
            clause = f"{base} AND {cond}"
            if cond.startswith("start_line <=") or conn.execute(f"SELECT 1 FROM nodes WHERE {clause} LIMIT 1", q_args).fetchone() is not None:
                return clause, q_args
        return f"{base} AND start_line <= ? AND end_line >= ?", (fpath, e_ln, s_ln)

    def _build_scope_seed_cte(
        self,
        conn: sqlite3.Connection,
        scope_seeds: Sequence[ScopeSeedSpec],
    ) -> Tuple[List[str], List[Any], Set[str]]:
        """Build 4-tier per-file SQL seed arms: explicit symbols (0) -> handler_symbols (1) -> line spans (2) -> whole file (3)."""
        arms: List[str] = []
        params: List[Any] = []
        all_files: Set[str] = set()

        prepared: List[Tuple[str, Dict[str, List[FileSpanSpec]], List[str], List[str]]] = []
        file_scopes: Dict[str, Set[str]] = {}
        for idx, raw_seed in enumerate(scope_seeds):
            sid = (raw_seed.scope_id or "").strip()
            spans_by_file: Dict[str, List[FileSpanSpec]] = {}
            for fs in raw_seed.files or ():
                if (fs.path or "").strip():
                    nfs = fs.normalized()
                    if nfs.path:
                        spans_by_file.setdefault(nfs.path, []).append(nfs)
                        all_files.add(nfs.path)
                        file_scopes.setdefault(nfs.path, set()).add(sid or f"#{idx}")
            if not spans_by_file:
                continue
            syms = list(dict.fromkeys(s.strip() for s in (raw_seed.symbols or ()) if s and s.strip()))
            hsyms = list(dict.fromkeys(s.strip() for s in (raw_seed.handler_symbols or ()) if s and s.strip()))
            prepared.append((sid, spans_by_file, syms, hsyms))

        shared_files = {fp for fp, sids in file_scopes.items() if len(sids) > 1}

        for sid, spans_by_file, syms, hsyms in prepared:
            file_paths = list(spans_by_file.keys())
            matched_sym_files: Set[str] = set()
            if syms:
                f_ph, s_ph = ",".join(["?"] * len(file_paths)), ",".join(["?"] * len(syms))
                matched_sym_files = {
                    str(r[0])
                    for r in conn.execute(
                        f"SELECT DISTINCT file_path FROM nodes WHERE file_path IN ({f_ph}) AND name IN ({s_ph})",
                        (*file_paths, *syms),
                    ).fetchall()
                    if r and r[0]
                }
                if matched_sym_files:
                    mf = sorted(matched_sym_files)
                    mf_ph = ",".join(["?"] * len(mf))
                    arms.append(f"SELECT id, 0, ?, file_path, 0 FROM nodes WHERE file_path IN ({mf_ph}) AND name IN ({s_ph})")
                    params.extend((sid, *mf, *syms))

            whole_files: List[str] = []
            h_ph = ",".join(["?"] * len(hsyms)) if hsyms else ""
            for fp in file_paths:
                if fp in matched_sym_files:
                    continue
                f_spans = spans_by_file[fp]
                ranged = [fs for fs in f_spans if fs.start_line is not None and fs.end_line is not None]
                has_whole = any(fs.start_line is None or fs.end_line is None for fs in f_spans)
                if ranged:
                    for fs in ranged:
                        clause, q_args = self._line_span_where(conn, fp, fs.start_line, fs.end_line)  # type: ignore[arg-type]
                        arms.append(f"SELECT id, 0, ?, file_path, 2 FROM nodes WHERE {clause}")
                        params.extend((sid, *q_args))
                    if hsyms:
                        arms.append(f"SELECT id, 0, ?, file_path, 1 FROM nodes WHERE file_path = ? AND name IN ({h_ph})")
                        params.extend((sid, fp, *hsyms))
                    if not has_whole:
                        continue
                if fp in shared_files and hsyms:
                    hit = conn.execute(
                        f"SELECT 1 FROM nodes WHERE file_path = ? AND name IN ({h_ph}) LIMIT 1",
                        (fp, *hsyms),
                    ).fetchone()
                    if hit is not None:
                        arms.append(f"SELECT id, 0, ?, file_path, 1 FROM nodes WHERE file_path = ? AND name IN ({h_ph})")
                        params.extend((sid, fp, *hsyms))
                        continue
                whole_files.append(fp)

            if whole_files:
                wf = list(dict.fromkeys(whole_files))
                w_ph = ",".join(["?"] * len(wf))
                arms.append(f"SELECT id, 0, ?, file_path, 3 FROM nodes WHERE file_path IN ({w_ph})")
                params.extend((sid, *wf))

        seed_langs: Set[str] = set()
        if all_files:
            af = sorted(all_files)
            seed_langs = {
                str(r[0]).lower()
                for r in conn.execute(
                    f"SELECT DISTINCT language FROM nodes WHERE file_path IN ({','.join(['?'] * len(af))}) AND language IS NOT NULL",
                    tuple(af),
                ).fetchall()
                if r and r[0]
            }
        return arms, params, seed_langs

    def discover_cross_tier_targets(
        self,
        entry_files: Optional[Sequence[str]] = None,
        max_fe_depth: int = 4,
        *,
        scope_seeds: Optional[Sequence[ScopeSeedSpec]] = None,
    ) -> List[Dict[str, Any]]:
        if not self.is_indexed():
            return []
        eff_seeds = list(scope_seeds) if scope_seeds else [
            ScopeSeedSpec(scope_id="", files=tuple(FileSpanSpec(path=f) for f in dict.fromkeys(norm_rel_path(x) for x in (entry_files or ()) if x and x.strip())))
        ]
        eff_seeds = [s for s in eff_seeds if s.files]
        if not eff_seeds:
            return []
        try:
            with self._use_conn() as conn:
                if conn is None or not self._has_edge_metadata(conn):
                    return []
                seed_arms, seed_params, seed_langs = self._build_scope_seed_cte(conn, eff_seeds)
                if not seed_arms:
                    return []
                fe_langs = tuple(dict.fromkeys((*self.FRONTEND_TRAVERSAL_LANGS, *sorted(seed_langs))))
                l_ph = ",".join(["?"] * len(fe_langs))
                seed_sql = "\n                    UNION\n                    ".join(seed_arms)
                sql = f"""
                WITH RECURSIVE
                seeds(node_id, depth, origin_scope_id, origin_file, seed_priority) AS (
                    {seed_sql}
                ),
                fe(node_id, depth, origin_scope_id, origin_file, seed_priority) AS (
                    SELECT node_id, depth, origin_scope_id, origin_file, seed_priority FROM seeds
                    UNION
                    SELECT e.target, fe.depth + 1, fe.origin_scope_id, fe.origin_file, fe.seed_priority
                    FROM edges e JOIN fe ON e.source = fe.node_id JOIN nodes t ON e.target = t.id
                    WHERE fe.depth < ? AND e.kind IN ('calls', 'references') AND t.kind NOT IN ('file', 'route')
                      AND (e.metadata IS NULL OR NOT json_valid(e.metadata) OR COALESCE(json_extract(e.metadata, '$.tier'), '') != ?)
                      AND LOWER(COALESCE(t.language, '')) IN ({l_ph})
                      AND NOT EXISTS (
                          SELECT 1 FROM seeds sib
                          WHERE sib.node_id = e.target
                            AND sib.seed_priority <= 1
                            AND sib.origin_scope_id != ''
                            AND sib.origin_scope_id != fe.origin_scope_id
                      )
                )
                SELECT fe.depth, fe.seed_priority, fe.origin_scope_id, fe.origin_file, s.file_path, s.name, s.start_line, t.id, t.kind, t.name, t.file_path, t.start_line, t.end_line, t.language, e.metadata
                FROM fe JOIN edges e ON e.source = fe.node_id JOIN nodes s ON e.source = s.id JOIN nodes t ON e.target = t.id
                WHERE json_valid(e.metadata) AND json_extract(e.metadata, '$.tier') = ?
                ORDER BY fe.seed_priority ASC, fe.depth ASC, fe.origin_scope_id ASC, t.file_path ASC, t.start_line ASC
                """
                rows = conn.execute(
                    sql,
                    (*seed_params, max(0, int(max_fe_depth)), self.CROSS_TIER_CLIENT_TO_SERVER, *fe_langs, self.CROSS_TIER_CLIENT_TO_SERVER),
                ).fetchall()

            results, seen = [], set()
            precise_claimed: Dict[str, Set[str]] = {}
            for fd, sprio, oscope, ofile, sf, sn, sl, tid, tk, tn, tf, ts, te, tl, rmeta in rows:
                scope_key = str(oscope or "")
                dedup_key = (scope_key, str(tid or ""))
                if not tid or dedup_key in seen:
                    continue
                ntf = (tf or "").replace("\\", "/")
                if not ntf or self.is_ignored_path(ntf) or self._TEST_FILE_RE.search(ntf):
                    continue
                norm_ofile = norm_rel_path(ofile or "")
                prio = int(sprio or 0)
                if prio <= 2 and norm_ofile:
                    precise_claimed.setdefault(norm_ofile, set()).add(str(tid))
                elif prio >= 3 and norm_ofile and str(tid) in precise_claimed.get(norm_ofile, ()):
                    continue
                try:
                    meta = json.loads(rmeta) if isinstance(rmeta, str) and rmeta.strip() else {}
                except Exception:
                    meta = {}
                if not isinstance(meta, dict):
                    meta = {}
                method, path = self._parse_cross_tier_endpoint(str(tk or ""), str(tn or ""), meta)
                seen.add(dedup_key)
                results.append({
                    "target_id": tid, "target_kind": str(tk or ""), "target_name": str(tn or ""),
                    "target_file": ntf, "target_start_line": int(ts or 1), "target_end_line": int(te or ts or 1),
                    "target_language": str(tl or "").lower(), "source_file": (sf or "").replace("\\", "/"),
                    "origin_file": norm_ofile, "origin_scope_id": scope_key,
                    "seed_priority": prio, "source_symbol": str(sn or ""), "source_line": int(sl or 0),
                    "channel": str(meta.get("channel") or "rpc").strip().lower(),
                    "synthesized_by": str(meta.get("synthesizedBy") or "cross-tier").strip(),
                    "registered_at": str(meta.get("registeredAt") or "").strip(),
                    "method": method, "path": path, "fe_depth": int(fd or 0),
                })
            return results
        except Exception as exc:
            logger.debug("[GraphStore] 跨层边发现失败: %s", exc)
            return []

    def ensure_indexed(self) -> bool:
        if self.is_indexed():
            return True
        logger.info("[GraphStore] 未检测到图谱索引，正在对 %s 执行 codegraph init ...", self.project_root)
        try:
            proc = subprocess.run(["codegraph", "init", self.project_root], capture_output=True, text=True, timeout=180, shell=(os.name == "nt"))
            if proc.returncode == 0 and self.is_indexed():
                return True
            logger.warning("[GraphStore] codegraph init 未生成数据库 (code=%s): %s", proc.returncode, proc.stderr or proc.stdout)
        except Exception as e:
            logger.warning("[GraphStore] 无法自动运行 codegraph init: %s", e)
        return False

    @classmethod
    def get_allowed_languages(cls, language: Optional[str], for_explore: bool = True) -> Optional[Tuple[str, ...]]:
        lang = (language or "").strip().lower()
        if not lang:
            return None
        if not for_explore and lang in ("typescript", "javascript"):
            return ("typescript", "javascript")
        return language_family(lang)

    @staticmethod
    @functools.lru_cache(maxsize=256)
    def _compile_glob_pattern(pat: str) -> Optional[re.Pattern[str]]:
        anchored, clean = pat.startswith("/"), pat.lstrip("/")
        if not clean:
            return None
        parts_rx: List[str] = []
        i, n = 0, len(clean)
        while i < n:
            if clean[i : i + 3] == "**/":
                parts_rx.append("(?:.+/)?")
                i += 3
            elif clean[i : i + 2] == "**":
                parts_rx.append(".*")
                i += 2
            elif clean[i] == "*":
                parts_rx.append("[^/]*")
                i += 1
            elif clean[i] == "?":
                parts_rx.append("[^/]")
                i += 1
            elif clean[i] == "[":
                j = clean.find("]", i + 1)
                if j == -1:
                    parts_rx.append(r"\[")
                    i += 1
                else:
                    body = clean[i + 1 : j]
                    if body.startswith("!"):
                        body = "^" + body[1:]
                    parts_rx.append(f"[{body}]")
                    i = j + 1
            else:
                parts_rx.append(re.escape(clean[i]))
                i += 1
        rx = "".join(parts_rx)
        return re.compile(rf"^{rx}$" if anchored else rf"(?:^|/){rx}$")

    @classmethod
    def matches_ignore_patterns(cls, file_path: str, patterns: Tuple[str, ...] = ()) -> bool:
        if not file_path:
            return False
        norm = norm_rel_path(file_path).lower()
        if not norm:
            return False
        parts = [p for p in norm.split("/") if p]
        if any(seg in DEFAULT_IGNORE_DIRS for seg in parts):
            return True
        for raw_pat in patterns:
            pat = (raw_pat or "").strip().replace("\\", "/").lower()
            if not pat:
                continue
            if any(ch in pat for ch in ("*", "?", "[")):
                rx = cls._compile_glob_pattern(pat)
                if rx is not None and rx.search(norm):
                    return True
            else:
                anchored = pat.startswith("/")
                clean = pat.strip("/")
                if not clean:
                    continue
                if anchored:
                    if norm == clean or norm.startswith(clean + "/"):
                        return True
                elif "/" in clean:
                    if norm == clean or norm.startswith(clean + "/") or f"/{clean}/" in f"/{norm}/" or norm.endswith("/" + clean):
                        return True
                elif clean in parts:
                    return True
        return False

    def is_ignored_path(self, file_path: str, extra_patterns: Tuple[str, ...] = ()) -> bool:
        if extra_patterns:
            return self.matches_ignore_patterns(
                file_path, self._ignore_path_patterns + tuple(p for p in extra_patterns if p not in self._ignore_path_patterns)
            )
        return self.matches_ignore_patterns(file_path, self._ignore_path_patterns)

    @staticmethod
    def _tokenize_query(query: str) -> Tuple[List[str], List[str]]:
        raw, seen_r = [], set()
        for part in re.split(r"[\s,;()]+", query or ""):
            tok = part.strip("'\"`")
            if len(tok) >= 2 and tok.lower() not in seen_r:
                seen_r.add(tok.lower())
                raw.append(tok)
        ident, seen_i = [], set()
        for tok in re.findall(r"[A-Za-z0-9_]{2,}|[\u4e00-\u9fff]{2,}", query or ""):
            if tok.lower() not in seen_i:
                seen_i.add(tok.lower())
                ident.append(tok)
        return raw[:6], ident[:8]

    def search_nodes(
        self, query: str, limit: int = 6, extra_ignore_patterns: Tuple[str, ...] = (), conn: Optional[sqlite3.Connection] = None,
    ) -> Tuple[List[Dict[str, Any]], bool]:
        if not self.is_indexed():
            return [], False
        raw_tokens, ident_tokens = self._tokenize_query(query)
        if not raw_tokens and not ident_tokens:
            return [], False
        with self._use_conn(conn) as db_conn:
            if db_conn is None:
                return [], False
            c = db_conn.cursor()
            candidates: Dict[str, Dict[str, Any]] = {}
            used_fts5 = False

            def _upsert(nid, kind, name, qname, fpath, sline, eline, lang, bm25=None):
                if self.is_ignored_path(fpath, extra_patterns=extra_ignore_patterns):
                    return
                entry = candidates.get(nid)
                if entry is None:
                    candidates[nid] = {
                        "id": nid, "kind": kind, "name": name or "", "qualified_name": qname or name or "",
                        "file_path": fpath or "", "start_line": int(sline or 1), "end_line": int(eline or sline or 1),
                        "language": (lang or "").lower(), "fts_bm25": bm25,
                    }
                elif bm25 is not None and (entry["fts_bm25"] is None or bm25 < entry["fts_bm25"]):
                    entry["fts_bm25"] = bm25

            if ident_tokens and self._has_fts_index(db_conn):
                fts_expr = " OR ".join(f'"{t}"*' for t in ident_tokens)
                fts_budget = max(40, limit * 8)
                try:
                    c.execute(
                        "SELECT n.id, n.kind, n.name, COALESCE(n.qualified_name, n.name), n.file_path, n.start_line, n.end_line, n.language, bm25(nodes_fts) "
                        "FROM nodes_fts JOIN nodes n ON n.id = nodes_fts.id WHERE nodes_fts MATCH ? ORDER BY 9 ASC",
                        (fts_expr,),
                    )
                    used_fts5 = True
                    kept_fts = 0
                    for nid, kind, name, qname, fpath, sline, eline, lang, bm25 in c:
                        before = len(candidates)
                        _upsert(nid, kind, name, qname, fpath, sline, eline, lang, float(bm25 or 0.0))
                        if len(candidates) > before:
                            kept_fts += 1
                            if kept_fts >= fts_budget:
                                break
                except sqlite3.OperationalError:
                    used_fts5 = False

            if not used_fts5 or any(("/" in t or "\\" in t or "." in t) for t in raw_tokens) or len(candidates) < limit:
                for tok in list(dict.fromkeys(raw_tokens + ident_tokens))[:5]:
                    lt = f"%{tok.lower()}%"
                    c.execute(
                        "SELECT id, kind, name, COALESCE(qualified_name, name), file_path, start_line, end_line, language "
                        "FROM nodes WHERE LOWER(name) LIKE ? OR LOWER(COALESCE(qualified_name, '')) LIKE ? OR LOWER(file_path) LIKE ?",
                        (lt, lt, lt),
                    )
                    kept_like = 0
                    for row in c:
                        before = len(candidates)
                        _upsert(*row)
                        if len(candidates) > before:
                            kept_like += 1
                            if kept_like >= 30:
                                break

            if not candidates:
                return [], used_fts5

            score_tokens = list(dict.fromkeys(t.lower() for t in (raw_tokens + ident_tokens)))
            ranked = []
            for item in candidates.values():
                score = (1.5 + min(3.5, abs(item["fts_bm25"]) * 0.5)) if item["fts_bm25"] is not None else 0.0
                nl, ql, fl = item["name"].lower(), item["qualified_name"].lower(), item["file_path"].replace("\\", "/").lower()
                for tl in score_tokens:
                    score += 8.0 if ql == tl else (6.0 if nl == tl else (2.5 if tl in nl else (1.5 if tl in ql else 0.0)))
                    if tl in fl:
                        score += 2.0
                kl = (item["kind"] or "").lower()
                score += 1.0 if kl in ("route", "method", "function", "class", "interface") else (0.8 if kl == "component" else 0.0)
                item["score"] = round(score, 3)
                ranked.append(item)
            ranked.sort(key=lambda x: (-x["score"], x["file_path"], x["start_line"]))
            return ranked[:limit], used_fts5

    def explore_node_graph(
        self, node: Dict[str, Any], max_depth: int = 2, max_outgoing: int = 12, max_incoming: int = 4,
        extra_ignore_patterns: Tuple[str, ...] = (), conn: Optional[sqlite3.Connection] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        empty = {"outgoing": [], "implementations": [], "incoming": []}
        if not self.is_indexed() or not node or not node.get("id"):
            return empty
        nid = str(node["id"])
        lc, lp, nc, np = self._sql_clauses(self.get_allowed_languages(node.get("language"), for_explore=True), "n")
        node_filter = self._build_node_filter_sql("n")

        with self._use_conn(conn) as db_conn:
            if db_conn is None:
                return empty
            c = db_conn.cursor()
            out_q = f"""
            WITH RECURSIVE hop_tree(node_id, edge_kind, depth) AS (
                SELECT e.target, e.kind, 1 FROM edges e JOIN nodes n ON e.target = n.id
                WHERE e.source = ? AND e.kind IN ('calls', 'references', 'implements') {lc} {nc} {node_filter}
                UNION
                SELECT e.target, e.kind, ht.depth + 1 FROM edges e JOIN hop_tree ht ON e.source = ht.node_id JOIN nodes n ON e.target = n.id
                WHERE e.kind IN ('calls', 'references', 'implements') AND ht.depth < ? {lc} {nc} {node_filter}
            )
            SELECT n.id, n.kind, n.name, n.file_path, n.start_line, n.end_line, n.language, MIN(ht.depth), MIN(ht.edge_kind)
            FROM hop_tree ht JOIN nodes n ON ht.node_id = n.id WHERE n.id != ? GROUP BY n.id ORDER BY 8 ASC, n.file_path ASC, n.start_line ASC, n.id ASC
            """
            c.execute(out_q, (nid,) + lp + np + (max(1, int(max_depth)),) + lp + np + (nid,))
            outgoing, seen_out = [], set()
            for r in c:
                if r[0] not in seen_out and not self.is_ignored_path(r[3], extra_patterns=extra_ignore_patterns):
                    seen_out.add(r[0])
                    outgoing.append({"id": r[0], "kind": r[1], "name": r[2], "file_path": r[3], "start_line": int(r[4] or 1), "end_line": int(r[5] or r[4] or 1), "language": (r[6] or "").lower(), "depth": int(r[7] or 1), "edge_kind": r[8] or "calls"})
                    if len(outgoing) >= max_outgoing:
                        break

            iface_ids: Set[str] = {nid} if (node.get("kind") or "").lower() == "interface" else set()
            iface_ids.update(x["id"] for x in outgoing if (x.get("kind") or "").lower() == "interface")
            mfiles_set = {x["file_path"] for x in outgoing if x.get("depth", 1) <= 2 and (x.get("kind") or "").lower() == "method" and x.get("file_path")}
            if (node.get("kind") or "").lower() == "method" and node.get("file_path"):
                mfiles_set.add(node["file_path"])
            if mfiles_set:
                mfiles = sorted(mfiles_set)
                c.execute(f"SELECT id FROM nodes WHERE kind = 'interface' AND file_path IN ({','.join(['?'] * len(mfiles))})", tuple(mfiles))
                iface_ids.update(r[0] for r in c.fetchall())

            implementations = []
            if iface_ids:
                iids = sorted(iface_ids)
                c.execute(
                    f"SELECT DISTINCT impl.id, impl.kind, impl.name, impl.file_path, impl.start_line, impl.end_line, impl.language "
                    f"FROM edges e JOIN nodes impl ON e.source = impl.id WHERE e.target IN ({','.join(['?'] * len(iids))}) AND e.kind = 'implements' AND impl.id != ? {lc.replace('n.', 'impl.')} ORDER BY impl.file_path ASC, impl.start_line ASC",
                    tuple(iids) + (nid,) + lp,
                )
                seen_im = set()
                for r in c:
                    if r[0] not in seen_im and not self.is_ignored_path(r[3], extra_patterns=extra_ignore_patterns):
                        seen_im.add(r[0])
                        implementations.append({"id": r[0], "kind": r[1], "name": r[2], "file_path": r[3], "start_line": int(r[4] or 1), "end_line": int(r[5] or r[4] or 1), "language": (r[6] or "").lower()})
                        if len(implementations) >= 6:
                            break

            incoming = []
            if max_incoming > 0:
                c.execute(
                    f"SELECT DISTINCT src.id, src.kind, src.name, src.file_path, src.start_line, src.end_line, src.language, e.kind "
                    f"FROM edges e JOIN nodes src ON e.source = src.id WHERE e.target = ? AND e.kind IN ('calls', 'references') AND src.id != ? {lc.replace('n.', 'src.')} {nc.replace('n.', 'src.')} ORDER BY src.file_path ASC, src.start_line ASC",
                    (nid, nid) + lp + np,
                )
                seen_in = set()
                for r in c:
                    if r[0] not in seen_in and not self.is_ignored_path(r[3], extra_patterns=extra_ignore_patterns):
                        seen_in.add(r[0])
                        incoming.append({"id": r[0], "kind": r[1], "name": r[2], "file_path": r[3], "start_line": int(r[4] or 1), "end_line": int(r[5] or r[4] or 1), "language": (r[6] or "").lower(), "edge_kind": r[7] or "calls"})
                        if len(incoming) >= max_incoming:
                            break
            return {"outgoing": outgoing, "implementations": implementations, "incoming": incoming}

    @staticmethod
    def _is_test_route_file(file_path: str) -> bool:
        fp = (file_path or "").replace("\\", "/").lower().strip()
        if not fp:
            return False
        padded = "/" + fp.lstrip("/")
        return "/src/test/" in padded or "/__tests__/" in padded or bool(re.search(r"(?:mock|stub|test)controller\.(?:java|kt|ts|js|py|go|cs)$", fp))

    def get_all_routes(self) -> List[Dict[str, Any]]:
        if self._routes_cache is not None:
            return list(self._routes_cache)
        if not self.is_indexed():
            return []
        routes: List[Dict[str, Any]] = []
        try:
            with self._use_conn() as conn:
                if conn is None:
                    return []
                for nid, name, fpath, sline, lang in conn.execute("SELECT id, name, file_path, start_line, language FROM nodes WHERE kind = 'route'").fetchall():
                    if self._is_test_route_file(fpath) or self.is_ignored_path(fpath):
                        continue
                    raw_name = (name or "").strip()
                    if not raw_name:
                        continue
                    parts = raw_name.split(None, 1)
                    routes.append({
                        "id": nid, "name": raw_name, "method": parts[0] if len(parts) > 1 else "GET",
                        "path": parts[1].strip() if len(parts) > 1 else parts[0], "file_path": fpath or "", "start_line": int(sline or 0), "language": lang,
                    })
            self._routes_cache = routes
        except Exception as e:
            logger.warning("[GraphStore] 查询 Route 节点失败: %s", e)
        return list(routes)

    def _is_excluded_slice_node(self, nid: str, fpath: str, seen_ids: Set[str]) -> bool:
        return nid in seen_ids or self.is_ignored_path(fpath) or bool(fpath and self._TEST_FILE_RE.search(fpath.replace("\\", "/")))

    def _query_call_tree_rows(self, *, seed_sql: str, seed_id: str, lang: str, max_depth: int) -> List[NodeSpanMeta]:
        """Pure SQLite topology query (CTE + implements expansion) with ZERO disk source reads."""
        allowed_langs = self.get_allowed_languages(lang, for_explore=False)
        lc, lp, nc, np = self._sql_clauses(allowed_langs, "n")
        node_filter = self._build_node_filter_sql("n")
        query = f"""
        WITH RECURSIVE call_tree(node_id, depth) AS (
            {seed_sql}
            UNION
            SELECT e.target, ct.depth + 1 FROM edges e JOIN call_tree ct ON e.source = ct.node_id JOIN nodes n ON e.target = n.id
            WHERE e.kind IN ('calls', 'references') AND ct.depth < ? {lc} {nc} {node_filter}
        )
        SELECT DISTINCT n.id, n.kind, n.name, n.file_path, n.start_line, n.end_line, MIN(ct.depth)
        FROM call_tree ct JOIN nodes n ON ct.node_id = n.id GROUP BY n.id ORDER BY 7 ASC, n.file_path ASC, n.start_line ASC, n.id ASC;
        """
        meta_nodes: List[NodeSpanMeta] = []
        with self._use_conn() as conn:
            if conn is None:
                return meta_nodes
            c = conn.cursor()
            seen_ids: Set[str] = set()
            for nid, kind, name, fpath, sline, eline, depth in c.execute(query, (seed_id, max_depth) + lp + np):
                if self._is_excluded_slice_node(nid, fpath, seen_ids):
                    continue
                seen_ids.add(nid)
                meta_nodes.append(NodeSpanMeta(str(nid), str(kind or ""), str(name or ""), str(fpath or ""), int(sline or 0), int(eline or 0), int(depth or 0)))
                if len(meta_nodes) >= self._max_slice_nodes:
                    break

            iface_ids = {item.node_id for item in meta_nodes if item.kind == "interface"}
            mfiles = sorted({item.file_path for item in meta_nodes if item.kind == "method" and item.file_path})
            if mfiles:
                iface_ids.update(r[0] for r in c.execute(f"SELECT id FROM nodes WHERE kind = 'interface' AND file_path IN ({','.join(['?'] * len(mfiles))})", tuple(mfiles)).fetchall())

            if iface_ids:
                iids = sorted(iface_ids)
                impl_files: List[str] = []
                for nid, kind, name, fpath, sline, eline in c.execute(
                    f"SELECT DISTINCT impl.id, impl.kind, impl.name, impl.file_path, impl.start_line, impl.end_line "
                    f"FROM edges e JOIN nodes impl ON e.source = impl.id "
                    f"WHERE e.target IN ({','.join(['?'] * len(iids))}) AND e.kind = 'implements' "
                    f"ORDER BY impl.file_path ASC, impl.start_line ASC, impl.id ASC",
                    tuple(iids),
                ).fetchall():
                    if not self._is_excluded_slice_node(nid, fpath, seen_ids):
                        seen_ids.add(nid)
                        impl_files.append(fpath)
                        meta_nodes.append(NodeSpanMeta(str(nid), str(kind or ""), str(name or ""), str(fpath or ""), int(sline or 0), int(eline or 0), 2))
                if impl_files:
                    called = sorted({it.name for it in meta_nodes if it.kind == "method" and it.name})
                    src_cond = f"src.file_path IN ({','.join(['?'] * len(impl_files))})" + (f" AND src.name IN ({','.join(['?'] * len(called))})" if called else "")
                    src_params = tuple(impl_files) + (tuple(called) if called else ())
                    tgt_filter = self._build_node_filter_sql("tgt")
                    added_impl_calls = 0
                    for nid, kind, name, fpath, sline, eline in c.execute(
                        f"SELECT DISTINCT tgt.id, tgt.kind, tgt.name, tgt.file_path, tgt.start_line, tgt.end_line "
                        f"FROM nodes src JOIN edges e ON e.source = src.id JOIN nodes tgt ON e.target = tgt.id "
                        f"WHERE {src_cond} AND e.kind IN ('calls', 'references') {lc.replace('n.', 'tgt.')} {nc.replace('n.', 'tgt.')} {tgt_filter} "
                        f"ORDER BY tgt.file_path ASC, tgt.start_line ASC, tgt.id ASC",
                        src_params + lp + np,
                    ):
                        if not self._is_excluded_slice_node(nid, fpath, seen_ids):
                            seen_ids.add(nid)
                            meta_nodes.append(NodeSpanMeta(str(nid), str(kind or ""), str(name or ""), str(fpath or ""), int(sline or 0), int(eline or 0), 3))
                            added_impl_calls += 1
                            if added_impl_calls >= 15:
                                break
        return meta_nodes

    def query_call_tree_meta(
        self,
        target_id: str,
        *,
        target_kind: str = "route",
        lang: str = "",
        max_depth: Optional[int] = None,
    ) -> CallTreeMeta:
        """Zero-disk-IO Plan-stage topology query returning deduplicatable `CallTreeMeta`."""
        tid = (target_id or "").strip()
        tkind = (target_kind or "route").strip().lower() or "route"
        eff_depth = int(max_depth) if max_depth is not None else (6 if tkind == "route" else 4)
        if not tid or not self.is_indexed():
            return CallTreeMeta(target_id=tid, target_kind=tkind, nodes=())

        eff_lang = (lang or "").strip().lower()
        if not eff_lang:
            with self._lock:
                cached_lang = self._node_lang_cache.get(tid)
            if cached_lang is not None:
                eff_lang = cached_lang
            else:
                try:
                    with self._use_conn() as conn:
                        if conn is not None:
                            row = conn.execute("SELECT language FROM nodes WHERE id = ? LIMIT 1", (tid,)).fetchone()
                            if row and row[0]:
                                eff_lang = str(row[0]).lower()
                except Exception:
                    eff_lang = ""
                with self._lock:
                    self._node_lang_cache[tid] = eff_lang

        cache_key = (tid, tkind, eff_lang, eff_depth)
        with self._lock:
            if (cached := self._meta_cache.get(cache_key)) is not None:
                return cached

        seed_sql = "SELECT target, 0 FROM edges WHERE source = ? AND kind = 'references'" if tkind == "route" else "SELECT ?, 0"
        try:
            nodes = tuple(self._query_call_tree_rows(seed_sql=seed_sql, seed_id=tid, lang=eff_lang, max_depth=eff_depth))
            meta = CallTreeMeta(target_id=tid, target_kind=tkind, nodes=nodes)
            with self._lock:
                self._meta_cache[cache_key] = meta
            return meta
        except Exception as exc:
            logger.debug("[GraphStore] query_call_tree_meta 失败 (%s): %s", tid, exc)
            return CallTreeMeta(target_id=tid, target_kind=tkind, nodes=())

    def _populate_slice_from_cte(self, bslice: BackendSlice, *, seed_sql: str, seed_id: str, lang: str, max_depth: int) -> BackendSlice:
        try:
            for nd in self._query_call_tree_rows(seed_sql=seed_sql, seed_id=seed_id, lang=lang, max_depth=max_depth):
                bslice.call_tree.append(CallTreeNode(
                    node_id=nd.node_id, kind=nd.kind, name=nd.name, file_path=nd.file_path,
                    start_line=nd.start_line, end_line=nd.end_line, depth=nd.depth,
                    code_snippet=self._read_source_snippet(nd.file_path, nd.start_line, nd.end_line),
                ))
            for extractor in self._schema_extractors:
                extractor.enrich_slice(
                    bslice, project_root=self.project_root, repo_index=self.repo_index,
                    project_config=self.project_config, controller_file=bslice.controller_file,
                )
        except Exception as e:
            bslice.notes = f"切片过程发生异常: {e}"
            logger.warning("[GraphStore] 切片失败: %s", e)
        return bslice

    def slice_by_route(self, route_dict: Dict[str, Any], max_depth: int = 6) -> BackendSlice:
        rid = route_dict["id"]
        with self._lock:
            if (rid, max_depth) in self._route_slice_cache:
                return self._route_slice_cache[(rid, max_depth)].model_copy(deep=True)
        bslice = BackendSlice(
            matched=True, route_id=rid, route_name=route_dict.get("name") or "", route_method=route_dict.get("method") or "GET",
            route_path=route_dict.get("path") or "", controller_file=route_dict.get("file_path") or "", controller_line=int(route_dict.get("start_line") or 0),
        )
        self._populate_slice_from_cte(bslice, seed_sql="SELECT target, 0 FROM edges WHERE source = ? AND kind = 'references'", seed_id=rid, lang=(route_dict.get("language") or "").lower(), max_depth=max_depth)
        if not bslice.notes.startswith("切片过程发生异常"):
            with self._lock:
                self._route_slice_cache[(rid, max_depth)] = bslice.model_copy(deep=True)
        return bslice

    def slice_by_symbol(self, target_dict: Dict[str, Any], max_depth: int = 3) -> BackendSlice:
        tid = target_dict["target_id"]
        with self._lock:
            if (tid, max_depth) in self._symbol_slice_cache:
                return self._symbol_slice_cache[(tid, max_depth)].model_copy(deep=True)
        method = (target_dict.get("method") or "RPC").upper()
        path = target_dict.get("path") or target_dict.get("target_name") or ""
        syn, reg = (target_dict.get("synthesized_by") or "cross-tier").strip(), (target_dict.get("registered_at") or "").strip()
        note = f"CodeGraph 跨层边直连 ({syn}, 注册点: {reg})" if reg else f"CodeGraph 跨层边直连 ({syn})"
        bslice = BackendSlice(
            matched=True, route_id=tid, route_name=f"{method} {path}".strip(), route_method=method, route_path=path,
            controller_file=target_dict.get("target_file") or "", controller_line=int(target_dict.get("target_start_line") or 0), notes=note,
        )
        self._populate_slice_from_cte(bslice, seed_sql="SELECT ?, 0", seed_id=tid, lang=(target_dict.get("target_language") or "").lower(), max_depth=max_depth)
        if not bslice.notes.startswith("切片过程发生异常"):
            with self._lock:
                self._symbol_slice_cache[(tid, max_depth)] = bslice.model_copy(deep=True)
        return bslice

    @staticmethod
    def create_external_slice(raw_path: str, method: str) -> BackendSlice:
        return BackendSlice(
            matched=False, route_name=f"{method} {raw_path}", route_method=method, route_path=raw_path,
            notes="本地代码库中未检索到该接口的 Controller 源码（可能属于外部依赖或独立微服务）。",
            markdown_context=f"- 接口: {method} {raw_path}\n- 状态: 属于外部依赖或独立微服务（无本地源码切片，后端规则需基于契约推演并标注）\n",
        )

    def _read_source_snippet(self, rel_path: str, start_line: int, end_line: int) -> str:
        lines = self.repo_index.read_lines(rel_path)
        if lines is None:
            return f"// [文件未在磁盘找到: {rel_path}]"
        s, e = max(1, start_line), min(len(lines), end_line)
        if s > len(lines) or e < s:
            return ""
        return "\n".join(lines[s - 1:e])
