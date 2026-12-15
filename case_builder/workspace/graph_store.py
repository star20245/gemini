"""Language-agnostic CodeGraph SQLite topology store with pooled connections and RepoIndex."""
from __future__ import annotations

import contextlib
import fnmatch
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from pydantic import BaseModel, Field

from ..config import ProjectConfig
from ..languages import fence_language_for_path, language_family
from ..llm.entities import TableSchemaEntity
from .repo_index import RepoIndex

logger = logging.getLogger(__name__)


class CallTreeNode(BaseModel):
    node_id: str
    kind: str
    name: str
    file_path: str
    start_line: int
    end_line: int
    depth: int
    code_snippet: str = ""


class BackendSlice(BaseModel):
    matched: bool = False
    route_id: str = ""
    route_name: str = ""
    route_method: str = ""
    route_path: str = ""
    controller_file: str = ""
    controller_line: int = 0
    call_tree: List[CallTreeNode] = Field(default_factory=list)
    table_schemas: List[TableSchemaEntity] = Field(default_factory=list)
    markdown_context: str = ""
    notes: str = ""


class GraphStore:
    """Queries `.codegraph/codegraph.db` for routes, call trees, cross-tier edges, FTS5 search, and enclosing symbols."""

    BACKEND_LANG_GROUPS: Dict[str, Tuple[str, ...]] = {
        "java": ("java", "kotlin"), "kotlin": ("java", "kotlin"), "go": ("go",), "python": ("python",),
        "csharp": ("csharp",), "rust": ("rust",), "php": ("php",), "ruby": ("ruby",),
        "swift": ("swift",), "dart": ("dart",), "scala": ("scala",), "c": ("c", "cpp"), "cpp": ("c", "cpp"),
        "typescript": ("typescript", "javascript"), "javascript": ("javascript", "typescript"),
    }
    EXPLORE_LANG_GROUPS: Dict[str, Tuple[str, ...]] = {
        **{k: v for k, v in BACKEND_LANG_GROUPS.items() if k not in ("typescript", "javascript")},
        **{k: ("javascript", "typescript", "tsx", "jsx", "vue") for k in ("typescript", "javascript", "tsx", "jsx", "vue")},
    }
    DEFAULT_IGNORE_SEGMENTS = frozenset({"node_modules", ".git", ".codegraph", "dist", "target", "__pycache__", ".venv", "venv"})
    CTE_NOISE_METHODS = ("success", "fail", "ok", "error", "toString", "equals", "hashCode", "getId", "setId", "builder", "build")
    MAX_SLICE_NODES = 40
    CROSS_TIER_CLIENT_TO_SERVER = "client→server"
    FRONTEND_TRAVERSAL_LANGS = ("typescript", "javascript", "tsx", "jsx", "vue", "svelte", "astro")
    _TEST_FILE_RE = re.compile(r"(?:^|/)(?:__tests__|tests|test)/|\.(?:test|spec)\.[^/]+$|_tests?\.[a-z0-9]+$", re.I)
    _DB_VENDOR_RE = re.compile(r"(?:_mysql|_oracle|_pg|_postgres|_postgresql|_sqlserver|_dm|_kingbase|mapper|dao)$", re.I)

    def __init__(
        self,
        project_root: str,
        *,
        auto_index: bool = True,
        project_config: Optional[ProjectConfig] = None,
        ignore_path_patterns: Optional[List[str]] = None,
        repo_index: Optional[RepoIndex] = None,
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

        extra_v = [
            s if s.startswith("_") else f"_{s}"
            for s in (s.strip().lower() for s in self.project_config.backend_slicing.xml_vendor_suffixes if s and s.strip())
        ]
        self._vendor_suffix_re = (
            re.compile(rf"(?:{'|'.join(re.escape(v) for v in extra_v)}|_mysql|_oracle|_pg|_postgres|_postgresql|_sqlserver|_dm|_kingbase|mapper|dao)$", re.I)
            if extra_v else self._DB_VENDOR_RE
        )

        self._routes_cache: Optional[List[Dict[str, Any]]] = None
        self._xml_catalog: Optional[Tuple[Dict[str, List[str]], Dict[str, List[str]], Dict[str, List[str]], Dict[str, str]]] = None
        self._route_slice_cache: Dict[Any, BackendSlice] = {}
        self._symbol_slice_cache: Dict[Any, BackendSlice] = {}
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
        conn = sqlite3.connect(self.db_path)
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
            lc = f"AND {alias}.language IN ({','.join(['?'] * len(allowed_langs))})"
            lp = tuple(allowed_langs)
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
            f"{fp} LIKE '%dto%' OR {fp} LIKE '%vo.%' OR {fp} LIKE '%vos.%' "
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
        norm = (rel_path or "").replace("\\", "/").lstrip("./")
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
                        "WHERE (file_path = ? OR LOWER(file_path) LIKE ?) "
                        "AND kind IN ('method', 'function', 'component', 'class', 'struct', 'interface') "
                        "AND start_line IS NOT NULL AND end_line IS NOT NULL "
                        "AND start_line <= ? AND end_line >= ? "
                        "ORDER BY (end_line - start_line) ASC LIMIT 1",
                        (norm, f"%/{os.path.basename(norm).lower()}", int(line_no), int(line_no)),
                    ).fetchone()
                    if row and row[0] and row[1] and int(row[1]) >= int(row[0]):
                        span = (int(row[0]), int(row[1]))
        except Exception:
            span = None
        with self._lock:
            self._enclosing_cache[key] = span
        return span

    def get_file_symbols(self, rel_path: str, limit: int = 16) -> List[Dict[str, Any]]:
        norm = (rel_path or "").replace("\\", "/").lstrip("./")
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
        norm = (rel_path or "").replace("\\", "/").lstrip("./")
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
        norm = (rel_path or "").replace("\\", "/").lstrip("./")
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

    def discover_cross_tier_targets(self, entry_files: List[str], max_fe_depth: int = 4) -> List[Dict[str, Any]]:
        norm_files = list(dict.fromkeys((f or "").replace("\\", "/").lstrip("./") for f in (entry_files or []) if f and f.strip()))
        if not norm_files or not self.is_indexed():
            return []
        try:
            with self._use_conn() as conn:
                if conn is None or not self._has_edge_metadata(conn):
                    return []
                f_ph = ",".join(["?"] * len(norm_files))
                seed_langs = {
                    str(r[0]).lower()
                    for r in conn.execute(f"SELECT DISTINCT language FROM nodes WHERE file_path IN ({f_ph}) AND language IS NOT NULL", tuple(norm_files)).fetchall()
                    if r and r[0]
                }
                fe_langs = tuple(dict.fromkeys((*self.FRONTEND_TRAVERSAL_LANGS, *sorted(seed_langs))))
                l_ph = ",".join(["?"] * len(fe_langs))
                sql = f"""
                WITH RECURSIVE fe(node_id, depth) AS (
                    SELECT id, 0 FROM nodes WHERE file_path IN ({f_ph})
                    UNION
                    SELECT e.target, fe.depth + 1 FROM edges e JOIN fe ON e.source = fe.node_id JOIN nodes t ON e.target = t.id
                    WHERE fe.depth < ? AND e.kind IN ('calls', 'references') AND t.kind NOT IN ('file', 'route')
                      AND (e.metadata IS NULL OR COALESCE(json_extract(e.metadata, '$.tier'), '') != ?)
                      AND LOWER(COALESCE(t.language, '')) IN ({l_ph})
                )
                SELECT fe.depth, s.file_path, s.name, s.start_line, t.id, t.kind, t.name, t.file_path, t.start_line, t.end_line, t.language, e.metadata
                FROM fe JOIN edges e ON e.source = fe.node_id JOIN nodes s ON e.source = s.id JOIN nodes t ON e.target = t.id
                WHERE json_extract(e.metadata, '$.tier') = ? ORDER BY fe.depth ASC, t.file_path ASC, t.start_line ASC
                """
                rows = conn.execute(
                    sql,
                    (*norm_files, max(0, int(max_fe_depth)), self.CROSS_TIER_CLIENT_TO_SERVER, *fe_langs, self.CROSS_TIER_CLIENT_TO_SERVER),
                ).fetchall()

            results, seen = [], set()
            for fd, sf, sn, sl, tid, tk, tn, tf, ts, te, tl, rmeta in rows:
                if not tid or tid in seen:
                    continue
                ntf = (tf or "").replace("\\", "/")
                if not ntf or self.is_ignored_path(ntf) or self._TEST_FILE_RE.search(ntf):
                    continue
                try:
                    meta = json.loads(rmeta) if isinstance(rmeta, str) and rmeta.strip() else {}
                except Exception:
                    meta = {}
                if not isinstance(meta, dict):
                    meta = {}
                method, path = self._parse_cross_tier_endpoint(str(tk or ""), str(tn or ""), meta)
                seen.add(tid)
                results.append({
                    "target_id": tid, "target_kind": str(tk or ""), "target_name": str(tn or ""),
                    "target_file": ntf, "target_start_line": int(ts or 1), "target_end_line": int(te or ts or 1),
                    "target_language": str(tl or "").lower(), "source_file": (sf or "").replace("\\", "/"),
                    "source_symbol": str(sn or ""), "source_line": int(sl or 0),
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
        return (cls.EXPLORE_LANG_GROUPS if for_explore else cls.BACKEND_LANG_GROUPS).get(lang) or language_family(lang)

    @classmethod
    def matches_ignore_patterns(cls, file_path: str, patterns: Tuple[str, ...] = ()) -> bool:
        if not file_path:
            return False
        norm = file_path.replace("\\", "/").lstrip("./").lower()
        if not norm:
            return False
        parts = [p for p in norm.split("/") if p]
        if any(seg in cls.DEFAULT_IGNORE_SEGMENTS for seg in parts):
            return True
        base = parts[-1] if parts else norm
        for raw_pat in patterns:
            pat = (raw_pat or "").strip().replace("\\", "/").lower()
            if not pat:
                continue
            if any(ch in pat for ch in ("*", "?", "[")):
                anchored, clean = pat.startswith("/"), pat.lstrip("/")
                cands = [clean, clean[3:]] if clean.startswith("**/") else [clean]
                if any(
                    fnmatch.fnmatch(norm, cp) or fnmatch.fnmatch(f"/{norm}", f"/{cp}")
                    or (not anchored and fnmatch.fnmatch(norm, f"*/{cp}")) or ("/" not in cp and fnmatch.fnmatch(base, cp))
                    for cp in cands
                ):
                    return True
            elif pat.strip("/") and pat.strip("/") in norm:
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
                try:
                    c.execute(
                        "SELECT n.id, n.kind, n.name, COALESCE(n.qualified_name, n.name), n.file_path, n.start_line, n.end_line, n.language, bm25(nodes_fts) "
                        "FROM nodes_fts JOIN nodes n ON n.id = nodes_fts.id WHERE nodes_fts MATCH ? ORDER BY 9 ASC LIMIT ?",
                        (fts_expr, max(40, limit * 8)),
                    )
                    used_fts5 = True
                    for nid, kind, name, qname, fpath, sline, eline, lang, bm25 in c.fetchall():
                        _upsert(nid, kind, name, qname, fpath, sline, eline, lang, float(bm25 or 0.0))
                except sqlite3.OperationalError:
                    used_fts5 = False

            if not used_fts5 or any(("/" in t or "\\" in t or "." in t) for t in raw_tokens) or len(candidates) < limit:
                for tok in list(dict.fromkeys(raw_tokens + ident_tokens))[:5]:
                    lt = f"%{tok.lower()}%"
                    c.execute(
                        "SELECT id, kind, name, COALESCE(qualified_name, name), file_path, start_line, end_line, language "
                        "FROM nodes WHERE LOWER(name) LIKE ? OR LOWER(COALESCE(qualified_name, '')) LIKE ? OR LOWER(file_path) LIKE ? LIMIT 30",
                        (lt, lt, lt),
                    )
                    for row in c.fetchall():
                        _upsert(*row)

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
            FROM hop_tree ht JOIN nodes n ON ht.node_id = n.id WHERE n.id != ? GROUP BY n.id ORDER BY 8 ASC, n.file_path ASC, n.start_line ASC, n.id ASC LIMIT ?
            """
            c.execute(out_q, (nid,) + lp + np + (max(1, int(max_depth)),) + lp + np + (nid, max_outgoing * 3))
            outgoing, seen_out = [], set()
            for r in c.fetchall():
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
                    f"FROM edges e JOIN nodes impl ON e.source = impl.id WHERE e.target IN ({','.join(['?'] * len(iids))}) AND e.kind = 'implements' AND impl.id != ? {lc.replace('n.', 'impl.')} ORDER BY impl.file_path ASC, impl.start_line ASC LIMIT 6",
                    tuple(iids) + (nid,) + lp,
                )
                seen_im = set()
                for r in c.fetchall():
                    if r[0] not in seen_im and not self.is_ignored_path(r[3], extra_patterns=extra_ignore_patterns):
                        seen_im.add(r[0])
                        implementations.append({"id": r[0], "kind": r[1], "name": r[2], "file_path": r[3], "start_line": int(r[4] or 1), "end_line": int(r[5] or r[4] or 1), "language": (r[6] or "").lower()})

            incoming = []
            if max_incoming > 0:
                c.execute(
                    f"SELECT DISTINCT src.id, src.kind, src.name, src.file_path, src.start_line, src.end_line, src.language, e.kind "
                    f"FROM edges e JOIN nodes src ON e.source = src.id WHERE e.target = ? AND e.kind IN ('calls', 'references') AND src.id != ? {lc.replace('n.', 'src.')} {nc.replace('n.', 'src.')} ORDER BY src.file_path ASC, src.start_line ASC LIMIT ?",
                    (nid, nid) + lp + np + (max_incoming * 3,),
                )
                seen_in = set()
                for r in c.fetchall():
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
        return "/src/test/" in padded or "/__tests__/" in padded or bool(re.search(r"(?:probe|mock|stub|test)controller\.(?:java|kt|ts|js|py|go|cs)$", fp))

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
                    parts = name.split(" ", 1)
                    routes.append({
                        "id": nid, "name": name, "method": parts[0] if len(parts) > 1 else "GET",
                        "path": parts[1] if len(parts) > 1 else parts[0], "file_path": fpath, "start_line": sline, "language": lang,
                    })
            self._routes_cache = routes
        except Exception as e:
            logger.warning("[GraphStore] 查询 Route 节点失败: %s", e)
        return list(routes)

    def _normalize_mapper_stem(self, raw_name: str) -> str:
        s, prev = re.sub(r"\.xml$", "", (raw_name or "").strip(), flags=re.I), None
        while s and s != prev:
            prev, s = s, self._vendor_suffix_re.sub("", s)
        return re.sub(r"[^a-z0-9]", "", s.lower())

    def _ensure_xml_catalog(self) -> Tuple[Dict[str, List[str]], Dict[str, List[str]], Dict[str, List[str]], Dict[str, str]]:
        with self._lock:
            if self._xml_catalog is not None:
                return self._xml_catalog
            by_name, by_ns, by_stem, entity_idx = {}, {}, {}, {}
            ns_re = re.compile(r'<mapper\b[^>]*\bnamespace\s*=\s*[\'"]([^\'"]+)[\'"]', re.I)
            tbl_re = re.compile(r"@(?:Table|TableName)\s*\(")
            for item in self.repo_index.all_files(exts=(".xml", ".java", ".kt")):
                fl, full = item.name_lower, item.abs_path
                if fl.endswith(".xml"):
                    by_name.setdefault(os.path.basename(fl), []).append(full)
                    if stem := self._normalize_mapper_stem(os.path.basename(fl)):
                        by_stem.setdefault(stem, []).append(full)
                    head = (self.repo_index.read_text(full) or "")[:1024]
                    if nm := ns_re.search(head):
                        fqn = nm.group(1).strip()
                        simple = fqn.split(".")[-1]
                        by_ns.setdefault(fqn.lower(), []).append(full)
                        by_ns.setdefault(simple.lower(), []).append(full)
                        if ns_stem := self._normalize_mapper_stem(simple):
                            by_stem.setdefault(ns_stem, []).append(full)
                elif any(k in item.rel_path.lower() for k in ("entity", "model", "domain", "po", "bean")) or re.search(r"(?:entity|po|do|model|domain)\.(?:java|kt)$", fl):
                    head = (self.repo_index.read_text(full) or "")[:1024]
                    if tbl_re.search(head):
                        entity_idx[os.path.splitext(os.path.basename(fl))[0].lower()] = full
            self._xml_catalog = (by_name, by_ns, by_stem, entity_idx)
            return self._xml_catalog

    def _append_related_xml_and_entities(self, bslice: BackendSlice, controller_file: str) -> None:
        by_name, by_ns, by_stem, entity_idx = self._ensure_xml_catalog()
        keys, seen_k = [], set()

        def _add_k(k: str) -> None:
            kl = (k or "").strip()
            if kl and len(kl) >= 3 and kl.lower() not in seen_k:
                seen_k.add(kl.lower())
                keys.append(kl)

        for item in list(bslice.call_tree):
            if item.kind in ("class", "interface") and item.name:
                _add_k(item.name)
            if item.file_path:
                fstem = os.path.splitext(os.path.basename(item.file_path))[0]
                _add_k(fstem)
                if m := re.match(r"^([A-Z][A-Za-z0-9]+?)(?:Controller|AppService|QueryService|TxService|ServiceImpl|Service|Mapper|Dao|Repository)$", fstem):
                    _add_k(m.group(1))
                if re.search(r"(?:Mapper|Dao|Repository|ServiceImpl|Service)\.(?:java|kt)$", item.file_path, re.I):
                    hdr = self._read_source_snippet(item.file_path, 1, 30)
                    for gm in re.finditer(r"(?:BaseMapper|JpaRepository|CrudRepository|IService|ServiceImpl)\s*<\s*(?:[A-Z]\w*\s*,\s*)?([A-Z][A-Za-z0-9_]+)", hdr):
                        _add_k(gm.group(1))
            if item.code_snippet:
                for gm in re.finditer(r"(?:BaseMapper|JpaRepository|CrudRepository|IService|ServiceImpl)\s*<\s*([A-Z][A-Za-z0-9_]+)", item.code_snippet):
                    _add_k(gm.group(1))
                for sm in re.finditer(r"['\"]([A-Za-z_]\w+)\.[A-Za-z_]\w+['\"]", item.code_snippet):
                    _add_k(sm.group(1))
        if controller_file:
            if m := re.match(r"^([A-Z][A-Za-z0-9]+?)Controller$", os.path.splitext(os.path.basename(controller_file))[0]):
                _add_k(m.group(1))

        seen_ids = {n.node_id for n in bslice.call_tree}
        added = 0
        for key in keys:
            if added >= 4:
                break
            pl = key.lower()
            ns_stem = self._normalize_mapper_stem(pl)
            cands = [*by_name.get(f"{pl}.xml", []), *by_name.get(f"{pl}mapper.xml", []), *by_name.get(f"{pl}dao.xml", []), *by_name.get(f"{pl}_mysql.xml", []), *by_ns.get(pl, [])]
            if ns_stem and len(ns_stem) >= 4:
                cands.extend(by_stem.get(ns_stem, []))
            for full in dict.fromkeys(cands):
                if added >= 4:
                    break
                rel = os.path.relpath(full, self.project_root).replace("\\", "/")
                nid = f"xml:{rel}"
                if nid in seen_ids:
                    continue
                seen_ids.add(nid)
                txt = (self.repo_index.read_text(full) or "").strip()
                if not txt:
                    continue
                ol = txt.count("\n") + 1
                if len(txt) > 8500:
                    txt = txt[:4000] + "\n<!-- ... (中间通用批量 CRUD 已省略) ... -->\n" + txt[-4000:]
                bslice.call_tree.append(CallTreeNode(node_id=nid, kind="sql_mapper", name=os.path.basename(full), file_path=rel, start_line=1, end_line=ol, depth=3, code_snippet=txt))
                added += 1

        for key in keys:
            kl = key.lower()
            ent_p = entity_idx.get(kl) or entity_idx.get(f"{kl}entity") or entity_idx.get(f"{kl}po") or entity_idx.get(f"{kl}do")
            if ent_p:
                rel = os.path.relpath(ent_p, self.project_root).replace("\\", "/")
                nid = f"entity:{rel}"
                if nid not in seen_ids:
                    seen_ids.add(nid)
                    bslice.call_tree.append(CallTreeNode(
                        node_id=nid, kind="class", name=os.path.splitext(os.path.basename(ent_p))[0],
                        file_path=rel, start_line=1, end_line=80, depth=3, code_snippet=self._read_source_snippet(rel, 1, 80),
                    ))

    @staticmethod
    def _extract_table_schemas(bslice: BackendSlice) -> None:
        tables: Dict[str, Dict[str, Any]] = {}

        def _ensure(tname: str, anchor: str, entity: str = "") -> Dict[str, Any]:
            k = tname.lower()
            if k not in tables:
                tables[k] = {"table_name": tname, "entity_name": entity, "primary_key": "", "key_columns": [], "constraints": "", "source_anchor": anchor}
            elif entity and not tables[k]["entity_name"]:
                tables[k]["entity_name"] = entity
            return tables[k]

        for item in bslice.call_tree:
            code = item.code_snippet or ""
            if not code:
                continue
            if item.file_path.endswith(".xml") or item.kind == "sql_mapper":
                clean = re.sub(r"<!--[\s\S]*?-->", "", code)
                rm = re.search(r'<resultMap[^>]+type\s*=\s*[\'"]([^\'"]+)[\'"]', clean)
                ent = rm.group(1).split(".")[-1] if rm else ""
                found = []
                for tm in re.finditer(r'\b(?:FROM|INTO|UPDATE)\s+[`"\']?(?:[A-Za-z_]\w*[`"\']?\.[`"\']?)?([A-Za-z_]\w*)[`"\']?', clean, re.I):
                    t = tm.group(1)
                    if t.upper() not in ("SELECT", "SET", "WHERE", "VALUES", "DUAL", "ID", "AND", "OR") and t.lower() not in {x.lower() for x in found}:
                        found.append(t)
                id_m = re.search(r'<id\b[^>]*column\s*=\s*[\'"]([^\'"]+)[\'"]', code)
                pk_col = id_m.group(1) if id_m else ""
                cols = []
                for gm in re.finditer(r"<(?:id|result)\b([^>]+)>", code):
                    cm = re.search(r'\bcolumn\s*=\s*[\'"]([^\'"]+)[\'"]', gm.group(1))
                    pm = re.search(r'\bproperty\s*=\s*[\'"]([^\'"]+)[\'"]', gm.group(1))
                    if cm and pm:
                        es = f"{cm.group(1)}({pm.group(1)})" if cm.group(1) != pm.group(1) else cm.group(1)
                        if es not in cols:
                            cols.append(es)
                for t in found[:5]:
                    tb = _ensure(t, item.file_path, ent)
                    tb["primary_key"] = tb["primary_key"] or pk_col
                    for c in cols[:20]:
                        if c not in tb["key_columns"]:
                            tb["key_columns"].append(c)
            elif item.file_path.endswith((".java", ".kt")):
                if tm := re.search(r'@(?:Table|TableName)\s*\(\s*(?:name\s*=\s*)?[\'"]([^\'"]+)[\'"]', code):
                    _ensure(tm.group(1), item.file_path, item.name)
        bslice.table_schemas = [TableSchemaEntity.model_validate(v) for v in tables.values()]

    def _populate_slice_from_cte(self, bslice: BackendSlice, *, seed_sql: str, seed_id: str, lang: str, max_depth: int, skip_test_files: bool = False) -> BackendSlice:
        allowed_langs = self.BACKEND_LANG_GROUPS.get(lang) or language_family(lang)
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
        FROM call_tree ct JOIN nodes n ON ct.node_id = n.id GROUP BY n.id ORDER BY 7 ASC, n.file_path ASC, n.start_line ASC, n.id ASC LIMIT ?;
        """
        try:
            with self._use_conn() as conn:
                if conn is None:
                    return bslice
                c = conn.cursor()
                rows = c.execute(query, (seed_id, max_depth) + lp + np + (self._max_slice_nodes,)).fetchall()
                seen_ids: Set[str] = set()
                for nid, kind, name, fpath, sline, eline, depth in rows:
                    if nid in seen_ids or self.is_ignored_path(fpath) or (skip_test_files and fpath and self._TEST_FILE_RE.search(fpath.replace("\\", "/"))):
                        continue
                    seen_ids.add(nid)
                    bslice.call_tree.append(CallTreeNode(node_id=nid, kind=kind, name=name, file_path=fpath, start_line=sline, end_line=eline, depth=depth, code_snippet=self._read_source_snippet(fpath, sline, eline)))

                iface_ids = {item.node_id for item in bslice.call_tree if item.kind == "interface"}
                mfiles = sorted({item.file_path for item in bslice.call_tree if item.kind == "method" and item.file_path})
                if mfiles:
                    iface_ids.update(r[0] for r in c.execute(f"SELECT id FROM nodes WHERE kind = 'interface' AND file_path IN ({','.join(['?'] * len(mfiles))})", tuple(mfiles)).fetchall())

                if iface_ids:
                    iids = sorted(iface_ids)
                    impl_files = []
                    for nid, kind, name, fpath, sline, eline in c.execute(
                        f"SELECT DISTINCT impl.id, impl.kind, impl.name, impl.file_path, impl.start_line, impl.end_line "
                        f"FROM edges e JOIN nodes impl ON e.source = impl.id "
                        f"WHERE e.target IN ({','.join(['?'] * len(iids))}) AND e.kind = 'implements' "
                        f"ORDER BY impl.file_path ASC, impl.start_line ASC, impl.id ASC",
                        tuple(iids),
                    ).fetchall():
                        if nid not in seen_ids and not self.is_ignored_path(fpath) and not (skip_test_files and fpath and self._TEST_FILE_RE.search(fpath.replace("\\", "/"))):
                            seen_ids.add(nid)
                            impl_files.append(fpath)
                            bslice.call_tree.append(CallTreeNode(node_id=nid, kind=kind, name=name, file_path=fpath, start_line=sline, end_line=eline, depth=2, code_snippet=self._read_source_snippet(fpath, sline, eline)))
                    if impl_files:
                        called = sorted({it.name for it in bslice.call_tree if it.kind == "method" and it.name})
                        if called:
                            c_ph = ",".join(["?"] * len(called))
                            src_cond = f"src.file_path IN ({','.join(['?'] * len(impl_files))}) AND src.name IN ({c_ph})"
                            src_params = tuple(impl_files) + tuple(called)
                        else:
                            src_cond = f"src.file_path IN ({','.join(['?'] * len(impl_files))})"
                            src_params = tuple(impl_files)
                        tgt_filter = self._build_node_filter_sql("tgt")
                        for nid, kind, name, fpath, sline, eline in c.execute(
                            f"SELECT DISTINCT tgt.id, tgt.kind, tgt.name, tgt.file_path, tgt.start_line, tgt.end_line "
                            f"FROM nodes src JOIN edges e ON e.source = src.id JOIN nodes tgt ON e.target = tgt.id "
                            f"WHERE {src_cond} AND e.kind IN ('calls', 'references') {lc.replace('n.', 'tgt.')} {nc.replace('n.', 'tgt.')} {tgt_filter} "
                            f"ORDER BY tgt.file_path ASC, tgt.start_line ASC, tgt.id ASC LIMIT 15",
                            src_params + lp + np,
                        ).fetchall():
                            if nid not in seen_ids and not self.is_ignored_path(fpath) and not (skip_test_files and fpath and self._TEST_FILE_RE.search(fpath.replace("\\", "/"))):
                                seen_ids.add(nid)
                                bslice.call_tree.append(CallTreeNode(node_id=nid, kind=kind, name=name, file_path=fpath, start_line=sline, end_line=eline, depth=3, code_snippet=self._read_source_snippet(fpath, sline, eline)))

                self._append_related_xml_and_entities(bslice, bslice.controller_file)
                self._extract_table_schemas(bslice)
                bslice.markdown_context = self._format_markdown_context(bslice)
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
            matched=True, route_id=rid, route_name=route_dict.get("name", ""), route_method=route_dict.get("method", "GET"),
            route_path=route_dict.get("path", ""), controller_file=route_dict.get("file_path", ""), controller_line=route_dict.get("start_line", 0),
        )
        self._populate_slice_from_cte(bslice, seed_sql="SELECT target, 0 FROM edges WHERE source = ? AND kind = 'references'", seed_id=rid, lang=(route_dict.get("language") or "").lower(), max_depth=max_depth, skip_test_files=True)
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
            controller_file=target_dict.get("target_file", ""), controller_line=int(target_dict.get("target_start_line") or 0), notes=note,
        )
        self._populate_slice_from_cte(bslice, seed_sql="SELECT ?, 0", seed_id=tid, lang=(target_dict.get("target_language") or "").lower(), max_depth=max_depth, skip_test_files=True)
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
        snippet = "\n".join(lines[s - 1:e]).strip()
        return (snippet[:3500] + "\n// ... (代码片段过长已截断)") if len(snippet) > 3500 else snippet

    @staticmethod
    def _format_markdown_context(bslice: BackendSlice) -> str:
        md = [f"- 接口端点: `{bslice.route_name}`", f"- 触发入口: `{bslice.controller_file}` (第 {bslice.controller_line} 行)"]
        if bslice.notes:
            md.append(f"- 对齐说明: {bslice.notes}")
        md.append("- 调用链深度追踪:")
        for item in bslice.call_tree:
            md.append(f"{'  ' * (item.depth + 1)}* [深度 {item.depth}] `{item.kind}` **{item.name}** (`{item.file_path}:{item.start_line}-{item.end_line}`)")
            if item.code_snippet:
                md.append(f"```{fence_language_for_path(item.file_path)}\n{item.code_snippet}\n```")
        return "\n".join(md)
