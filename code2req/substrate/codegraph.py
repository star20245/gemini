"""Read-only CodeGraph SQLite substrate: routes, cross-tier edges, CTE call slicing, and FTS5 search."""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .workspace import RepoIndex, language_family

logger = logging.getLogger(__name__)

_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS", "ANY"})
_ROUTE_SPLIT_RE = re.compile(r"^(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS|ANY)\s+(.+)$", re.I)
_TEST_FILE_RE = re.compile(r"(?:^|/)(?:__tests__|tests|test)/|\.(?:test|spec)\.[^/]+$|_tests?\.[a-z0-9]+$", re.I)
_NOISE_METHODS = frozenset({
    "success", "fail", "ok", "error", "tostring", "equals", "hashcode",
    "getid", "setid", "builder", "build", "valueof",
})
_CROSS_TIER_VALUES = frozenset({"client→server", "client->server"})


@dataclass(frozen=True)
class RouteInfo:
    node_id: str
    method: str
    path: str
    name: str
    file_path: str
    language: str
    start_line: int
    end_line: int


@dataclass(frozen=True)
class CrossTierTarget:
    source_file: str
    target_id: str
    target_name: str
    target_file: str
    target_language: str
    protocol: str = "IPC"
    channel: str = ""


@dataclass
class CallNode:
    node_id: str
    depth: int
    kind: str
    name: str
    file_path: str
    language: str
    start_line: int
    end_line: int
    code_snippet: str = ""


@dataclass
class BackendSlice:
    matched: bool = True
    route_id: str = ""
    route_name: str = ""
    route_method: str = ""
    route_path: str = ""
    controller_file: str = ""
    controller_line: int = 0
    call_tree: List[CallNode] = field(default_factory=list)
    notes: str = ""


class CodeGraphStore:
    """Thread-safe, per-thread nested-context read-only SQLite wrapper over .codegraph/codegraph.db."""

    MAX_SLICE_NODES = 35
    MAX_SNIPPET_LINES = 80

    def __init__(
        self,
        project_root: str | Path,
        *,
        repo_index: Optional[RepoIndex] = None,
        db_path: Optional[str | Path] = None,
    ) -> None:
        self.project_root = Path(project_root).resolve()
        self.db_path = Path(db_path).resolve() if db_path else (self.project_root / ".codegraph" / "codegraph.db")
        self.repo_index = repo_index or RepoIndex(self.project_root)
        # SQLite connections are thread-affine; isolate connection & nesting depth per thread.
        self._local = threading.local()
        self._meta_lock = threading.Lock()
        self._fts_supported: Optional[bool] = None
        self._edge_metadata_supported: Optional[bool] = None
        self._enclosing_cache: Dict[Tuple[str, int], Optional[Tuple[int, int]]] = {}

    @property
    def _conn(self) -> Optional[sqlite3.Connection]:
        return getattr(self._local, "conn", None)

    @property
    def _context_depth(self) -> int:
        return int(getattr(self._local, "depth", 0))

    def is_indexed(self) -> bool:
        return self.db_path.is_file()

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            finally:
                self._local.conn = None

    def __enter__(self) -> "CodeGraphStore":
        self._local.depth = self._context_depth + 1
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        depth = max(0, self._context_depth - 1)
        self._local.depth = depth
        if depth == 0:
            self.close()
        return False

    @staticmethod
    def _open_readonly(db_path: Path) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        except sqlite3.Error:
            conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _connect(self) -> Optional[sqlite3.Connection]:
        if not self.is_indexed():
            return None
        if self._context_depth > 0:
            conn = getattr(self._local, "conn", None)
            if conn is None:
                conn = self._open_readonly(self.db_path)
                self._local.conn = conn
            return conn
        return self._open_readonly(self.db_path)

    def _run_query(self, fn):
        conn = self._connect()
        if conn is None:
            return None
        persistent = self._context_depth > 0
        try:
            return fn(conn)
        finally:
            if not persistent:
                try:
                    conn.close()
                except Exception:
                    pass

    def has_fts5(self) -> bool:
        with self._meta_lock:
            if self._fts_supported is not None:
                return self._fts_supported

        def _check(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'nodes_fts' LIMIT 1"
            ).fetchone()
            return row is not None

        supported = bool(self._run_query(_check))
        with self._meta_lock:
            self._fts_supported = supported
        return supported

    def has_edge_metadata(self) -> bool:
        with self._meta_lock:
            if self._edge_metadata_supported is not None:
                return self._edge_metadata_supported

        def _check(conn: sqlite3.Connection) -> bool:
            cols = {row[1].lower() for row in conn.execute("PRAGMA table_info(edges)").fetchall()}
            return "metadata" in cols

        supported = bool(self._run_query(_check))
        with self._meta_lock:
            self._edge_metadata_supported = supported
        return supported

    @staticmethod
    def _parse_route_name(name: str) -> Tuple[str, str]:
        raw = (name or "").strip()
        m = _ROUTE_SPLIT_RE.match(raw)
        if m:
            return m.group(1).upper(), m.group(2).strip()
        parts = raw.split(None, 1)
        if len(parts) == 2 and parts[0].upper() in _HTTP_METHODS:
            return parts[0].upper(), parts[1].strip()
        return "ANY", raw

    def list_routes(self) -> List[RouteInfo]:
        """List all indexed route nodes from .codegraph/codegraph.db."""
        def _query(conn: sqlite3.Connection) -> List[RouteInfo]:
            rows = conn.execute(
                "SELECT id, name, qualified_name, file_path, language, start_line, end_line "
                "FROM nodes WHERE kind = 'route' ORDER BY file_path, start_line"
            ).fetchall()
            routes: List[RouteInfo] = []
            for r in rows:
                fp = (r["file_path"] or "").replace("\\", "/")
                if _TEST_FILE_RE.search(fp):
                    continue
                raw_name = (r["name"] or r["qualified_name"] or "").strip()
                method, path = self._parse_route_name(raw_name)
                if not path:
                    continue
                routes.append(RouteInfo(
                    node_id=str(r["id"]),
                    method=method,
                    path=path,
                    name=raw_name,
                    file_path=fp,
                    language=(r["language"] or "").lower(),
                    start_line=int(r["start_line"] or 1),
                    end_line=int(r["end_line"] or r["start_line"] or 1),
                ))
            return routes

        return self._run_query(_query) or []

    def discover_cross_tier_targets(self, source_files: Sequence[str]) -> List[CrossTierTarget]:
        """Discover CodeGraph client->server cross-tier edges originating from source_files."""
        norm_files = sorted({f.replace("\\", "/").lstrip("./") for f in source_files if f})
        if not norm_files or not self.has_edge_metadata():
            return []

        def _query(conn: sqlite3.Connection) -> List[CrossTierTarget]:
            placeholders = ",".join("?" for _ in norm_files)
            rows = conn.execute(
                f"SELECT src.file_path AS src_file, tgt.id AS tgt_id, tgt.name AS tgt_name, "
                f"tgt.file_path AS tgt_file, tgt.language AS tgt_lang, e.metadata AS meta "
                f"FROM edges e "
                f"JOIN nodes src ON e.source = src.id "
                f"JOIN nodes tgt ON e.target = tgt.id "
                f"WHERE e.metadata IS NOT NULL AND replace(src.file_path, '\\', '/') IN ({placeholders})",
                norm_files,
            ).fetchall()
            targets: List[CrossTierTarget] = []
            seen: Set[Tuple[str, str]] = set()
            for r in rows:
                try:
                    meta = json.loads(r["meta"]) if isinstance(r["meta"], str) else {}
                except ValueError:
                    continue
                if not isinstance(meta, dict) or str(meta.get("tier") or "") not in _CROSS_TIER_VALUES:
                    continue
                tid = str(r["tgt_id"])
                sfile = (r["src_file"] or "").replace("\\", "/")
                if (sfile, tid) in seen:
                    continue
                seen.add((sfile, tid))
                targets.append(CrossTierTarget(
                    source_file=sfile,
                    target_id=tid,
                    target_name=str(r["tgt_name"] or ""),
                    target_file=(r["tgt_file"] or "").replace("\\", "/"),
                    target_language=(r["tgt_lang"] or "").lower(),
                    protocol=str(meta.get("protocol") or "IPC").upper(),
                    channel=str(meta.get("channel") or meta.get("command") or meta.get("path") or r["tgt_name"] or ""),
                ))
            return targets

        return self._run_query(_query) or []

    def _read_snippet(self, rel_path: str, start_line: int, end_line: int) -> str:
        lines = self.repo_index.read_lines(rel_path)
        if not lines:
            return ""
        total = len(lines)
        s = max(1, int(start_line or 1))
        e = min(total, max(s, int(end_line or s)), s + self.MAX_SNIPPET_LINES - 1)
        if s > total:
            return ""
        return "\n".join(f"{ln}: {lines[ln - 1].rstrip()}" for ln in range(s, e + 1))

    def _slice_from_seed(
        self,
        seed_id: str,
        seed_lang: str,
        *,
        max_depth: int = 4,
        max_nodes: int = MAX_SLICE_NODES,
    ) -> List[CallNode]:
        seed_family = language_family(seed_lang)

        def _query(conn: sqlite3.Connection) -> List[CallNode]:
            rows = conn.execute(
                """
                WITH RECURSIVE hop_tree(node_id, depth) AS (
                    SELECT ?, 0
                    UNION
                    SELECT e.target, ht.depth + 1
                    FROM edges e
                    JOIN hop_tree ht ON e.source = ht.node_id
                    WHERE e.kind IN ('calls', 'references', 'implements')
                      AND ht.depth < ?
                )
                SELECT n.id, MIN(ht.depth) AS depth, n.kind, n.name, n.file_path, n.language, n.start_line, n.end_line
                FROM hop_tree ht
                JOIN nodes n ON ht.node_id = n.id
                GROUP BY n.id
                ORDER BY depth ASC, n.file_path ASC, n.start_line ASC
                LIMIT ?
                """,
                (seed_id, max(0, int(max_depth)), max(1, int(max_nodes) * 2)),
            ).fetchall()

            nodes: List[CallNode] = []
            for r in rows:
                fp = (r["file_path"] or "").replace("\\", "/")
                name = str(r["name"] or "")
                depth = int(r["depth"] or 0)
                lang = (r["language"] or "").lower()
                if depth > 0:
                    if _TEST_FILE_RE.search(fp):
                        continue
                    if name.lower() in _NOISE_METHODS:
                        continue
                    if seed_family and lang and language_family(lang) != seed_family and not fp.endswith((".sql", ".xml")):
                        continue
                sline = int(r["start_line"] or 1)
                eline = max(sline, int(r["end_line"] or sline))
                nodes.append(CallNode(
                    node_id=str(r["id"]),
                    depth=depth,
                    kind=str(r["kind"] or "symbol"),
                    name=name,
                    file_path=fp,
                    language=lang,
                    start_line=sline,
                    end_line=eline,
                    code_snippet=self._read_snippet(fp, sline, eline),
                ))
                if len(nodes) >= max_nodes:
                    break
            return nodes

        return self._run_query(_query) or []

    def slice_by_route(self, route: RouteInfo, *, max_depth: int = 4, max_nodes: int = MAX_SLICE_NODES) -> BackendSlice:
        tree = self._slice_from_seed(route.node_id, route.language, max_depth=max_depth, max_nodes=max_nodes)
        return BackendSlice(
            matched=True,
            route_id=route.node_id,
            route_name=route.name,
            route_method=route.method,
            route_path=route.path,
            controller_file=route.file_path,
            controller_line=route.start_line,
            call_tree=tree,
        )

    def slice_by_symbol(
        self,
        target: CrossTierTarget,
        *,
        max_depth: int = 4,
        max_nodes: int = MAX_SLICE_NODES,
    ) -> BackendSlice:
        tree = self._slice_from_seed(target.target_id, target.target_language, max_depth=max_depth, max_nodes=max_nodes)
        start_ln = tree[0].start_line if tree else 1
        return BackendSlice(
            matched=True,
            route_id=target.target_id,
            route_name=f"{target.protocol} {target.channel}",
            route_method=target.protocol,
            route_path=target.channel,
            controller_file=target.target_file,
            controller_line=start_ln,
            call_tree=tree,
            notes=f"CodeGraph cross-tier edge ({target.source_file} -> {target.target_name})",
        )

    def search_nodes(self, query: str, *, limit: int = 6) -> Tuple[List[Dict[str, Any]], bool]:
        q = (query or "").strip()
        if not q:
            return [], False
        use_fts = self.has_fts5()

        def _query(conn: sqlite3.Connection) -> Tuple[List[Dict[str, Any]], bool]:
            if use_fts:
                tokens = [t for t in re.findall(r"[A-Za-z0-9_]+", q) if len(t) >= 2]
                if tokens:
                    fts_expr = " OR ".join(f'"{t}"' for t in tokens[:6])
                    try:
                        rows = conn.execute(
                            "SELECT n.id, n.kind, n.name, n.qualified_name, n.file_path, n.language, n.start_line, n.end_line "
                            "FROM nodes_fts f JOIN nodes n ON f.rowid = n.rowid "
                            "WHERE nodes_fts MATCH ? ORDER BY bm25(nodes_fts) LIMIT ?",
                            (fts_expr, max(1, int(limit))),
                        ).fetchall()
                        if rows:
                            return [dict(r) for r in rows], True
                    except sqlite3.Error:
                        pass
            like_pat = f"%{q}%"
            rows = conn.execute(
                "SELECT id, kind, name, qualified_name, file_path, language, start_line, end_line "
                "FROM nodes WHERE name LIKE ? OR qualified_name LIKE ? OR file_path LIKE ? "
                "ORDER BY start_line ASC LIMIT ?",
                (like_pat, like_pat, like_pat, max(1, int(limit))),
            ).fetchall()
            return [dict(r) for r in rows], False

        return self._run_query(_query) or ([], False)

    def get_file_symbols(self, rel_path: str, *, limit: int = 40) -> List[Dict[str, Any]]:
        norm = (rel_path or "").replace("\\", "/").lstrip("./")
        if not norm:
            return []

        def _query(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
            rows = conn.execute(
                "SELECT id, kind, name, start_line, end_line FROM nodes "
                "WHERE replace(file_path, '\\', '/') = ? ORDER BY start_line ASC LIMIT ?",
                (norm, max(1, int(limit))),
            ).fetchall()
            return [dict(r) for r in rows]

        return self._run_query(_query) or []

    def find_enclosing_node(self, rel_path: str, line_no: int) -> Optional[Tuple[int, int]]:
        norm = (rel_path or "").replace("\\", "/").lstrip("./")
        key = (norm, int(line_no))
        with self._meta_lock:
            if key in self._enclosing_cache:
                return self._enclosing_cache[key]

        def _query(conn: sqlite3.Connection) -> Optional[Tuple[int, int]]:
            bname = os.path.basename(norm)
            row = conn.execute(
                "SELECT start_line, end_line FROM nodes "
                "WHERE kind IN ('method','function','constructor','route') "
                "AND start_line <= ? AND end_line >= ? "
                "AND (replace(file_path,'\\','/') = ? OR replace(file_path,'\\','/') LIKE ?) "
                "ORDER BY (end_line - start_line) ASC LIMIT 1",
                (line_no, line_no, norm, f"%/{bname}"),
            ).fetchone()
            if row and row[0] and row[1] and int(row[1]) >= int(row[0]):
                return int(row[0]), int(row[1])
            return None

        res = self._run_query(_query)
        with self._meta_lock:
            self._enclosing_cache[key] = res
        return res
