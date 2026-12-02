import fnmatch
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
from typing import List, Dict, Any, Optional, Set, Tuple
from pydantic import BaseModel, Field

from ..languages import fence_language_for_path, language_family
from ..model.entities import TableSchemaEntity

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
    matched: bool = True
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


class GraphSlicer:
    """
    基于 CodeGraph 拓扑图谱的后端调用链路切片器
    支持：
    - 自动检查并触发 CodeGraph 索引
    - 同语言域过滤 (阻断 Java->angular.js 等跨语言同名误连噪声)
    - 接口->实现类 (Interface <-implements- ServiceImpl) 反向补全
    - Spring 继承型 Controller (如 ExtendController + @RequestMapping 子类) 跨层路由对齐与切片
    - MyBatis XML SQL 映射切片关联
    """

    BACKEND_LANG_GROUPS: Dict[str, tuple] = {
        "java": ("java", "kotlin"),
        "kotlin": ("java", "kotlin"),
        "go": ("go",),
        "python": ("python",),
        "csharp": ("csharp",),
        "rust": ("rust",),
        "php": ("php",),
        "ruby": ("ruby",),
        "swift": ("swift",),
        "dart": ("dart",),
        "scala": ("scala",),
        "c": ("c", "cpp"),
        "cpp": ("c", "cpp"),
        "typescript": ("typescript", "javascript"),
        "javascript": ("javascript", "typescript"),
    }
    BACKEND_LANGS = tuple(BACKEND_LANG_GROUPS.keys())
    EXPLORE_LANG_GROUPS: Dict[str, tuple] = {
        "java": ("java", "kotlin"),
        "kotlin": ("java", "kotlin"),
        "go": ("go",),
        "python": ("python",),
        "csharp": ("csharp",),
        "rust": ("rust",),
        "php": ("php",),
        "ruby": ("ruby",),
        "swift": ("swift",),
        "c": ("c", "cpp"),
        "cpp": ("c", "cpp"),
        "typescript": ("javascript", "typescript", "tsx", "jsx", "vue"),
        "javascript": ("javascript", "typescript", "tsx", "jsx", "vue"),
        "tsx": ("javascript", "typescript", "tsx", "jsx", "vue"),
        "jsx": ("javascript", "typescript", "tsx", "jsx", "vue"),
        "vue": ("javascript", "typescript", "tsx", "jsx", "vue"),
    }
    DEFAULT_IGNORE_PATH_SEGMENTS = frozenset({
        "node_modules", ".git", ".codegraph", "dist", "target", "__pycache__", ".venv", "venv"
    })

    CTE_NOISE_METHODS = (
        "success", "fail", "ok", "error", "toString", "equals", "hashCode", "getId", "setId", "builder", "build"
    )
    MAX_SLICE_NODES = 35
    CROSS_TIER_CLIENT_TO_SERVER = "client→server"
    FRONTEND_TRAVERSAL_LANGS = ("typescript", "javascript", "tsx", "jsx", "vue", "svelte", "astro")
    _TEST_FILE_RE = re.compile(
        r"(?:^|/)(?:__tests__|tests|test)/|\.(?:test|spec)\.[^/]+$|_tests?\.[a-z0-9]+$",
        re.IGNORECASE,
    )
    DB_VENDOR_SUFFIX_RE = re.compile(r"(?:_mysql|_oracle|_pg|_postgres|_postgresql|_sqlserver|_dm|_kingbase|mapper|dao)$", re.IGNORECASE)

    def __init__(
        self,
        project_root: str,
        auto_index: bool = True,
        dialect_profile: Optional[Any] = None,
        ignore_path_patterns: Optional[List[str]] = None,
    ):
        self.project_root = os.path.abspath(project_root)
        self.db_path = os.path.join(self.project_root, ".codegraph", "codegraph.db")
        self.dialect_profile = dialect_profile
        proj_d = getattr(dialect_profile, "project", None) if dialect_profile else None
        raw_ignore_pats = list(getattr(proj_d, "ignore_path_patterns", None) or []) + list(ignore_path_patterns or [])
        self._ignore_path_patterns: Tuple[str, ...] = tuple(
            dict.fromkeys(p.strip() for p in raw_ignore_pats if p and p.strip())
        )
        bs_d = getattr(dialect_profile, "backend_slicing", None) if dialect_profile else None
        extra_noise = [m.strip() for m in (getattr(bs_d, "noise_methods", None) or []) if m and m.strip()]
        self._cte_noise_methods = tuple(dict.fromkeys(list(self.CTE_NOISE_METHODS) + extra_noise))
        custom_max_nodes = getattr(bs_d, "max_slice_nodes", None) if bs_d else None
        self._max_slice_nodes = int(custom_max_nodes) if custom_max_nodes and int(custom_max_nodes) > 0 else self.MAX_SLICE_NODES
        extra_vendors = [
            s.strip().lower() for s in (getattr(bs_d, "xml_vendor_suffixes", None) or [])
            if s and s.strip()
        ]
        self._extra_xml_vendors = [s if s.startswith("_") else f"_{s}" for s in extra_vendors]
        if self._extra_xml_vendors:
            vendor_pat = "|".join(re.escape(v) for v in self._extra_xml_vendors)
            self._vendor_suffix_re = re.compile(
                rf"(?:{vendor_pat}|_mysql|_oracle|_pg|_postgres|_postgresql|_sqlserver|_dm|_kingbase|mapper|dao)$",
                re.IGNORECASE,
            )
        else:
            self._vendor_suffix_re = self.DB_VENDOR_SUFFIX_RE

        self._file_cache: Dict[str, List[str]] = {}
        self._controller_prefixes: Optional[List[Dict[str, Any]]] = None
        self._xml_index: Optional[Dict[str, List[str]]] = None
        self._xml_by_ns: Optional[Dict[str, List[str]]] = None
        self._xml_by_stem: Optional[Dict[str, List[str]]] = None
        self._entity_file_index: Optional[Dict[str, str]] = None
        self._route_slice_cache: Dict[Any, BackendSlice] = {}
        self._symbol_slice_cache: Dict[Any, BackendSlice] = {}
        self._inherited_slice_cache: Dict[Any, Optional[BackendSlice]] = {}
        self._edge_metadata_supported: Optional[bool] = None
        self._lock = threading.Lock()
        if auto_index and not self.is_indexed():
            self.ensure_indexed()

    def is_indexed(self) -> bool:
        return os.path.isfile(self.db_path)

    def get_file_symbols(self, rel_path: str, limit: int = 16) -> List[Dict[str, Any]]:
        """从 CodeGraph 索引读取指定文件的核心符号起止行号（按代码行序返回）。"""
        norm = (rel_path or "").replace("\\", "/").lstrip("./")
        if not norm or not self.is_indexed():
            return []
        conn = None
        try:
            conn = sqlite3.connect(self.db_path)
            rows = conn.execute(
                """
                SELECT name, kind, start_line, end_line
                FROM nodes
                WHERE file_path = ?
                  AND kind IN ('function', 'method', 'component', 'class', 'struct', 'interface')
                  AND start_line IS NOT NULL AND end_line IS NOT NULL
                  AND (end_line - start_line) >= 3
                ORDER BY (end_line - start_line) DESC, start_line ASC
                LIMIT ?
                """,
                (norm, max(1, int(limit))),
            ).fetchall()
            syms = [
                {
                    "name": r[0],
                    "kind": r[1],
                    "start_line": int(r[2]),
                    "end_line": int(r[3]),
                }
                for r in rows
            ]
            syms.sort(key=lambda s: (s["start_line"], -s["end_line"]))
            return syms
        except Exception:
            return []
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _has_edge_metadata(self, conn: sqlite3.Connection) -> bool:
        """检查 CodeGraph edges 表是否包含 metadata 列且当前 SQLite 支持 json_extract。"""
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

    def get_covering_symbol_names(self, rel_path: str, lines: Set[int]) -> Set[str]:
        """返回指定文件内起止行号区间覆盖给定行号集合的全部符号名（如导出对象容器 apiKeyApi）。"""
        norm = (rel_path or "").replace("\\", "/").lstrip("./")
        if not norm or not lines or not self.is_indexed():
            return set()
        conn = None
        try:
            conn = sqlite3.connect(self.db_path)
            rows = conn.execute(
                """
                SELECT name, start_line, end_line
                FROM nodes
                WHERE file_path = ?
                  AND kind != 'file'
                  AND start_line IS NOT NULL AND end_line IS NOT NULL
                """,
                (norm,),
            ).fetchall()
            matched: Set[str] = set()
            for name, sl, el in rows:
                if not name:
                    continue
                s_i, e_i = int(sl), int(el)
                if any(s_i <= ln <= e_i for ln in lines):
                    matched.add(name)
            return matched
        except Exception:
            return set()
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def get_non_callable_symbol_names(self, rel_path: str) -> Set[str]:
        """返回指定文件内纯类型定义符号名（interface / type_alias / enum），用于过滤非调用类导入。"""
        norm = (rel_path or "").replace("\\", "/").lstrip("./")
        if not norm or not self.is_indexed():
            return set()
        conn = None
        try:
            conn = sqlite3.connect(self.db_path)
            rows = conn.execute(
                """
                SELECT name
                FROM nodes
                WHERE file_path = ?
                  AND kind IN ('interface', 'type_alias', 'enum')
                """,
                (norm,),
            ).fetchall()
            return {r[0] for r in rows if r and r[0]}
        except Exception:
            return set()
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    @staticmethod
    def _parse_cross_tier_endpoint(
        target_kind: str,
        target_name: str,
        meta: Dict[str, Any],
    ) -> Tuple[str, str]:
        """将 CodeGraph 跨层边元数据归一化为 (method/channel, endpoint_path/command)。"""
        channel = str(meta.get("channel") or "").strip().lower()
        if target_kind == "route" or channel == "http":
            raw_method = str(meta.get("method") or "").strip().upper()
            raw_href = str(meta.get("href") or "").strip()
            if (not raw_method or not raw_href) and target_name:
                m = re.match(r"^(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS|ALL|ANY)\s+(.+)$", target_name.strip(), re.I)
                if m:
                    raw_method = raw_method or m.group(1).upper()
                    raw_href = raw_href or m.group(2).strip()
            return raw_method or "POST", raw_href or target_name
        cmd = str(meta.get("command") or "").strip()
        if cmd:
            return "IPC", cmd
        ev = str(meta.get("event") or "").strip()
        if ev:
            return (channel.upper() if channel else "EVENT"), ev
        return (channel.upper() if channel else "RPC"), target_name

    def discover_cross_tier_targets(
        self,
        entry_files: List[str],
        max_fe_depth: int = 4,
    ) -> List[Dict[str, Any]]:
        """
        沿 CodeGraph 已合成的跨层调用边 (`metadata.tier = 'client→server'`)，
        从前端入口及子组件出发，框架无关地发现后端目标节点（支持 Tauri IPC / HTTP / Socket / Event 等）。
        """
        norm_files = list(dict.fromkeys(
            (f or "").replace("\\", "/").lstrip("./")
            for f in (entry_files or [])
            if f and (f or "").strip()
        ))
        if not norm_files or not self.is_indexed():
            return []

        conn = None
        try:
            conn = sqlite3.connect(self.db_path)
            if not self._has_edge_metadata(conn):
                return []

            file_ph = ",".join(["?"] * len(norm_files))
            seed_langs = {
                str(r[0]).lower()
                for r in conn.execute(
                    f"SELECT DISTINCT language FROM nodes WHERE file_path IN ({file_ph}) AND language IS NOT NULL",
                    tuple(norm_files),
                ).fetchall()
                if r and r[0]
            }
            fe_langs = tuple(dict.fromkeys((*self.FRONTEND_TRAVERSAL_LANGS, *sorted(seed_langs))))
            lang_ph = ",".join(["?"] * len(fe_langs))

            sql = f"""
            WITH RECURSIVE fe(node_id, depth) AS (
                SELECT id, 0
                FROM nodes
                WHERE file_path IN ({file_ph})

                UNION

                SELECT e.target, fe.depth + 1
                FROM edges e
                JOIN fe ON e.source = fe.node_id
                JOIN nodes t ON e.target = t.id
                WHERE fe.depth < ?
                  AND e.kind IN ('calls', 'references')
                  AND t.kind NOT IN ('file', 'route')
                  AND (e.metadata IS NULL OR COALESCE(json_extract(e.metadata, '$.tier'), '') != ?)
                  AND LOWER(COALESCE(t.language, '')) IN ({lang_ph})
            )
            SELECT
                fe.depth,
                s.file_path,
                s.name,
                s.start_line,
                t.id,
                t.kind,
                t.name,
                t.file_path,
                t.start_line,
                t.end_line,
                t.language,
                e.metadata
            FROM fe
            JOIN edges e ON e.source = fe.node_id
            JOIN nodes s ON e.source = s.id
            JOIN nodes t ON e.target = t.id
            WHERE json_extract(e.metadata, '$.tier') = ?
            ORDER BY fe.depth ASC, t.file_path ASC, t.start_line ASC
            """
            params: List[Any] = [
                *norm_files,
                max(0, int(max_fe_depth)),
                self.CROSS_TIER_CLIENT_TO_SERVER,
                *fe_langs,
                self.CROSS_TIER_CLIENT_TO_SERVER,
            ]
            rows = conn.execute(sql, tuple(params)).fetchall()

            results: List[Dict[str, Any]] = []
            seen_targets: Set[str] = set()
            for (
                fe_depth,
                src_file,
                src_name,
                src_line,
                tgt_id,
                tgt_kind,
                tgt_name,
                tgt_file,
                tgt_sline,
                tgt_eline,
                tgt_lang,
                raw_meta,
            ) in rows:
                if not tgt_id or tgt_id in seen_targets:
                    continue
                norm_tgt_file = (tgt_file or "").replace("\\", "/")
                if not norm_tgt_file or self.is_ignored_path(norm_tgt_file):
                    continue
                if self._TEST_FILE_RE.search(norm_tgt_file):
                    continue
                try:
                    meta = json.loads(raw_meta) if isinstance(raw_meta, str) and raw_meta.strip() else {}
                except Exception:
                    meta = {}
                if not isinstance(meta, dict):
                    meta = {}

                method, path = self._parse_cross_tier_endpoint(str(tgt_kind or ""), str(tgt_name or ""), meta)
                seen_targets.add(tgt_id)
                results.append({
                    "target_id": tgt_id,
                    "target_kind": str(tgt_kind or ""),
                    "target_name": str(tgt_name or ""),
                    "target_file": norm_tgt_file,
                    "target_start_line": int(tgt_sline or 1),
                    "target_end_line": int(tgt_eline or tgt_sline or 1),
                    "target_language": str(tgt_lang or "").lower(),
                    "source_file": (src_file or "").replace("\\", "/"),
                    "source_symbol": str(src_name or ""),
                    "source_line": int(src_line or 0),
                    "channel": str(meta.get("channel") or "rpc").strip().lower(),
                    "synthesized_by": str(meta.get("synthesizedBy") or "cross-tier").strip(),
                    "registered_at": str(meta.get("registeredAt") or "").strip(),
                    "method": method,
                    "path": path,
                    "fe_depth": int(fe_depth or 0),
                })
            return results
        except Exception as exc:
            logger.debug("[GraphSlicer] 跨层边发现失败: %s", exc)
            return []
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def ensure_indexed(self) -> bool:
        if self.is_indexed():
            return True
        logger.info("[GraphSlicer] 未检测到图谱索引，正在对 %s 执行 codegraph init ...", self.project_root)
        try:
            proc = subprocess.run(
                ["codegraph", "init", self.project_root],
                capture_output=True,
                text=True,
                timeout=180,
                shell=(os.name == "nt")
            )
            if proc.returncode == 0 and self.is_indexed():
                logger.info("[GraphSlicer] CodeGraph 索引构建完成: %s", self.db_path)
                return True
            logger.warning(
                "[GraphSlicer] codegraph init 执行未生成数据库 (code=%s): %s",
                proc.returncode,
                proc.stderr or proc.stdout,
            )
        except Exception as e:
            logger.warning("[GraphSlicer] 无法自动运行 codegraph init: %s", e)
        return False

    @classmethod
    def get_allowed_languages(cls, language: Optional[str], for_explore: bool = True) -> Optional[Tuple[str, ...]]:
        """返回与指定语言同属一个语言域的集合，避免跨语言同名误连（如 Java -> angular.js）"""
        lang = (language or "").strip().lower()
        if not lang:
            return None
        groups = cls.EXPLORE_LANG_GROUPS if for_explore else cls.BACKEND_LANG_GROUPS
        return groups.get(lang) or language_family(lang)

    @classmethod
    def matches_ignore_patterns(cls, file_path: str, patterns: Tuple[str, ...] = ()) -> bool:
        """
        统一路径忽略判定（通用于 GraphSlicer / LocalCodeGraphToolkit）：
        - 内置通用依赖/构建目录（node_modules / dist / target / .git 等）；
        - 项目级声明式忽略规则（.casebuilder.yml 中 project.ignore_path_patterns），
          同时支持路径片段（如 'libs/angular'）与 glob 通配（如 '**/vendor/**'、'*.min.js'）。
        """
        if not file_path:
            return False
        norm = file_path.replace("\\", "/").lstrip("./").lower()
        if not norm:
            return False
        parts = [p for p in norm.split("/") if p]
        if any(seg in cls.DEFAULT_IGNORE_PATH_SEGMENTS for seg in parts):
            return True
        if not patterns:
            return False
        base = parts[-1] if parts else norm
        for raw_pat in patterns:
            pat = (raw_pat or "").strip().replace("\\", "/").lower()
            if not pat:
                continue
            if any(ch in pat for ch in ("*", "?", "[")):
                anchored = pat.startswith("/")
                clean_pat = pat.lstrip("/")
                candidates = [clean_pat]
                if clean_pat.startswith("**/"):
                    candidates.append(clean_pat[3:])
                for cp in candidates:
                    if (
                        fnmatch.fnmatch(norm, cp)
                        or fnmatch.fnmatch(f"/{norm}", f"/{cp}")
                        or (not anchored and fnmatch.fnmatch(norm, f"*/{cp}"))
                        or ("/" not in cp and fnmatch.fnmatch(base, cp))
                    ):
                        return True
            else:
                clean_pat = pat.strip("/")
                if clean_pat and clean_pat in norm:
                    return True
        return False

    def is_ignored_path(self, file_path: str, extra_patterns: Tuple[str, ...] = ()) -> bool:
        if extra_patterns:
            merged = self._ignore_path_patterns + tuple(p for p in extra_patterns if p not in self._ignore_path_patterns)
            return self.matches_ignore_patterns(file_path, merged)
        return self.matches_ignore_patterns(file_path, self._ignore_path_patterns)

    @staticmethod
    def _has_fts_index(conn: sqlite3.Connection) -> bool:
        try:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'nodes_fts' LIMIT 1"
            ).fetchone()
            return row is not None
        except Exception:
            return False

    @staticmethod
    def _tokenize_explore_query(query: str) -> Tuple[List[str], List[str]]:
        """返回 (原始词项列表, 安全 FTS5 标识符词项列表)"""
        raw_tokens: List[str] = []
        seen_raw: Set[str] = set()
        for part in re.split(r"[\s,;()]+", query or ""):
            tok = part.strip("'\"`")
            if len(tok) >= 2 and tok.lower() not in seen_raw:
                seen_raw.add(tok.lower())
                raw_tokens.append(tok)

        ident_tokens: List[str] = []
        seen_ident: Set[str] = set()
        for tok in re.findall(r"[A-Za-z0-9_]{2,}|[\u4e00-\u9fff]{2,}", query or ""):
            tl = tok.lower()
            if tl not in seen_ident:
                seen_ident.add(tl)
                ident_tokens.append(tok)

        return raw_tokens[:6], ident_tokens[:8]

    def search_nodes(
        self,
        query: str,
        limit: int = 6,
        extra_ignore_patterns: Tuple[str, ...] = (),
        conn: Optional[sqlite3.Connection] = None,
    ) -> Tuple[List[Dict[str, Any]], bool]:
        """
        优先使用 CodeGraph 原生 FTS5 (nodes_fts + BM25) 检索节点；
        当图谱无 FTS5 表（如黄金集/旧索引）、查询含路径片段或命中不足时自动补充/回退到 nodes 检索。
        返回 (ranked_nodes, used_fts5)。
        """
        if not self.is_indexed():
            return [], False

        raw_tokens, ident_tokens = self._tokenize_explore_query(query)
        if not raw_tokens and not ident_tokens:
            return [], False

        owns_conn = conn is None
        db_conn = conn if conn is not None else sqlite3.connect(self.db_path)
        try:
            c = db_conn.cursor()
            candidates: Dict[str, Dict[str, Any]] = {}
            used_fts5 = False

            def _upsert_candidate(
                nid: str,
                kind: str,
                name: str,
                qname: str,
                fpath: str,
                sline: int,
                eline: int,
                lang: str,
                fts_bm25: Optional[float] = None,
            ) -> None:
                if self.is_ignored_path(fpath, extra_patterns=extra_ignore_patterns):
                    return
                entry = candidates.get(nid)
                if entry is None:
                    candidates[nid] = {
                        "id": nid,
                        "kind": kind,
                        "name": name or "",
                        "qualified_name": qname or name or "",
                        "file_path": fpath or "",
                        "start_line": int(sline or 1),
                        "end_line": int(eline or sline or 1),
                        "language": (lang or "").lower(),
                        "fts_bm25": fts_bm25,
                    }
                elif fts_bm25 is not None and (entry["fts_bm25"] is None or fts_bm25 < entry["fts_bm25"]):
                    entry["fts_bm25"] = fts_bm25

            # 1. 优先走 SQLite FTS5 BM25 全文索引
            if ident_tokens and self._has_fts_index(db_conn):
                fts_expr = " OR ".join(f'"{tok}"*' for tok in ident_tokens)
                fts_limit = max(40, limit * 8)
                try:
                    c.execute(
                        """
                        SELECT n.id, n.kind, n.name, COALESCE(n.qualified_name, n.name),
                               n.file_path, n.start_line, n.end_line, n.language,
                               bm25(nodes_fts) AS rank_score
                        FROM nodes_fts
                        JOIN nodes n ON n.id = nodes_fts.id
                        WHERE nodes_fts MATCH ?
                        ORDER BY rank_score ASC
                        LIMIT ?
                        """,
                        (fts_expr, fts_limit),
                    )
                    used_fts5 = True
                    for nid, kind, name, qname, fpath, sline, eline, lang, bm25_val in c.fetchall():
                        _upsert_candidate(nid, kind, name, qname, fpath, sline, eline, lang, fts_bm25=float(bm25_val or 0.0))
                except sqlite3.OperationalError as exc:
                    logger.debug("[GraphSlicer] FTS5 检索降级至 LIKE (%s)", exc)
                    used_fts5 = False

            # 2. 路径查询补充或无 FTS5 / 命中不足时的确定性回退（覆盖 camelCase 子串与文件路径）
            has_path_hint = any(("/" in t or "\\" in t or "." in t) for t in raw_tokens)
            need_fallback = (not used_fts5) or has_path_hint or (len(candidates) < limit)
            if need_fallback:
                fallback_tokens = list(dict.fromkeys(raw_tokens + ident_tokens))[:5]
                for tok in fallback_tokens:
                    like_tok = f"%{tok.lower()}%"
                    c.execute(
                        """
                        SELECT id, kind, name, COALESCE(qualified_name, name),
                               file_path, start_line, end_line, language
                        FROM nodes
                        WHERE LOWER(name) LIKE ?
                           OR LOWER(COALESCE(qualified_name, '')) LIKE ?
                           OR LOWER(file_path) LIKE ?
                        LIMIT 30
                        """,
                        (like_tok, like_tok, like_tok),
                    )
                    for nid, kind, name, qname, fpath, sline, eline, lang in c.fetchall():
                        _upsert_candidate(nid, kind, name, qname, fpath, sline, eline, lang)

            if not candidates:
                return [], used_fts5

            # 3. 统一打分排序：融合 BM25 + 精确命名/限定名/路径匹配 + 符号类型权重
            score_tokens = list(dict.fromkeys([t.lower() for t in (raw_tokens + ident_tokens)]))
            ranked: List[Dict[str, Any]] = []
            for item in candidates.values():
                score = 0.0
                if item["fts_bm25"] is not None:
                    score += 1.5 + min(3.5, abs(item["fts_bm25"]) * 0.5)

                name_l = item["name"].lower()
                qname_l = item["qualified_name"].lower()
                fpath_l = item["file_path"].replace("\\", "/").lower()
                for tl in score_tokens:
                    if qname_l == tl:
                        score += 8.0
                    elif name_l == tl:
                        score += 6.0
                    elif tl in name_l:
                        score += 2.5
                    elif tl in qname_l:
                        score += 1.5
                    if tl in fpath_l:
                        score += 2.0

                kind = (item["kind"] or "").lower()
                if kind in ("route", "method", "function", "class", "interface"):
                    score += 1.0
                elif kind == "component":
                    score += 0.8

                item["score"] = round(score, 3)
                ranked.append(item)

            ranked.sort(key=lambda x: (-x["score"], x["file_path"], x["start_line"]))
            return ranked[:limit], used_fts5
        finally:
            if owns_conn:
                db_conn.close()

    def explore_node_graph(
        self,
        node: Dict[str, Any],
        max_depth: int = 2,
        max_outgoing: int = 12,
        max_incoming: int = 4,
        extra_ignore_patterns: Tuple[str, ...] = (),
        conn: Optional[sqlite3.Connection] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """
        复用 GraphSlicer 的同语言域递归 CTE、噪声方法过滤与接口->实现类反向补全能力，
        为运行期 codegraph_explore 提供高质量邻接与 2 跳调用图。
        """
        empty = {"outgoing": [], "implementations": [], "incoming": []}
        if not self.is_indexed() or not node or not node.get("id"):
            return empty

        node_id = str(node["id"])
        allowed_langs = self.get_allowed_languages(node.get("language"), for_explore=True)
        noise_methods = getattr(self, "_cte_noise_methods", self.CTE_NOISE_METHODS)

        lang_clause = ""
        lang_params: Tuple[str, ...] = ()
        if allowed_langs:
            l_ph = ",".join(["?"] * len(allowed_langs))
            lang_clause = f"AND n.language IN ({l_ph})"
            lang_params = tuple(allowed_langs)

        noise_clause = ""
        noise_params: Tuple[str, ...] = ()
        if noise_methods:
            n_ph = ",".join(["?"] * len(noise_methods))
            noise_clause = f"AND n.name NOT IN ({n_ph})"
            noise_params = tuple(noise_methods)

        owns_conn = conn is None
        db_conn = conn if conn is not None else sqlite3.connect(self.db_path)
        try:
            c = db_conn.cursor()

            # 1. 同语言域多跳出边（calls / references / implements）
            out_query = f"""
            WITH RECURSIVE hop_tree(node_id, edge_kind, depth) AS (
                SELECT e.target, e.kind, 1
                FROM edges e
                JOIN nodes n ON e.target = n.id
                WHERE e.source = ?
                  AND e.kind IN ('calls', 'references', 'implements')
                  {lang_clause}
                  {noise_clause}
                  AND NOT (n.kind = 'method' AND (LOWER(n.file_path) LIKE '%dto%' OR LOWER(n.file_path) LIKE '%vo.java' OR LOWER(n.file_path) LIKE '%vos.java'))

                UNION

                SELECT e.target, e.kind, ht.depth + 1
                FROM edges e
                JOIN hop_tree ht ON e.source = ht.node_id
                JOIN nodes n ON e.target = n.id
                WHERE e.kind IN ('calls', 'references', 'implements')
                  AND ht.depth < ?
                  {lang_clause}
                  {noise_clause}
                  AND NOT (n.kind = 'method' AND (LOWER(n.file_path) LIKE '%dto%' OR LOWER(n.file_path) LIKE '%vo.java' OR LOWER(n.file_path) LIKE '%vos.java'))
            )
            SELECT n.id, n.kind, n.name, n.file_path, n.start_line, n.end_line, n.language,
                   MIN(ht.depth) AS min_depth, MIN(ht.edge_kind) AS edge_kind
            FROM hop_tree ht
            JOIN nodes n ON ht.node_id = n.id
            WHERE n.id != ?
            GROUP BY n.id
            ORDER BY min_depth ASC, n.file_path ASC, n.start_line ASC
            LIMIT ?
            """
            out_params = (
                (node_id,)
                + lang_params
                + noise_params
                + (max(1, int(max_depth)),)
                + lang_params
                + noise_params
                + (node_id, max_outgoing * 3)
            )
            c.execute(out_query, out_params)
            outgoing: List[Dict[str, Any]] = []
            seen_out: Set[str] = set()
            for nid, kind, name, fpath, sline, eline, lang, depth, ekind in c.fetchall():
                if nid in seen_out or self.is_ignored_path(fpath, extra_patterns=extra_ignore_patterns):
                    continue
                seen_out.add(nid)
                outgoing.append({
                    "id": nid,
                    "kind": kind,
                    "name": name,
                    "file_path": fpath,
                    "start_line": int(sline or 1),
                    "end_line": int(eline or sline or 1),
                    "language": (lang or "").lower(),
                    "depth": int(depth or 1),
                    "edge_kind": ekind or "calls",
                })
                if len(outgoing) >= max_outgoing:
                    break

            # 2. 接口 -> 实现类反向补全 (Impl <-implements- Interface)
            interface_ids: Set[str] = set()
            if (node.get("kind") or "").lower() == "interface":
                interface_ids.add(node_id)
            for item in outgoing:
                if (item.get("kind") or "").lower() == "interface":
                    interface_ids.add(item["id"])

            method_files: Set[str] = set()
            if (node.get("kind") or "").lower() == "method" and node.get("file_path"):
                method_files.add(node["file_path"])
            for item in outgoing:
                if item.get("depth", 1) <= 2 and (item.get("kind") or "").lower() == "method" and item.get("file_path"):
                    method_files.add(item["file_path"])
            if method_files:
                mf_list = sorted(method_files)
                f_ph = ",".join(["?"] * len(mf_list))
                c.execute(f"SELECT id FROM nodes WHERE kind = 'interface' AND file_path IN ({f_ph})", tuple(mf_list))
                for (iid,) in c.fetchall():
                    interface_ids.add(iid)

            implementations: List[Dict[str, Any]] = []
            if interface_ids:
                iid_list = sorted(interface_ids)
                i_ph = ",".join(["?"] * len(iid_list))
                impl_lang_clause = lang_clause.replace("n.", "impl.")
                c.execute(
                    f"""
                    SELECT DISTINCT impl.id, impl.kind, impl.name, impl.file_path,
                                    impl.start_line, impl.end_line, impl.language
                    FROM edges e
                    JOIN nodes impl ON e.source = impl.id
                    WHERE e.target IN ({i_ph})
                      AND e.kind = 'implements'
                      AND impl.id != ?
                      {impl_lang_clause}
                    ORDER BY impl.file_path ASC, impl.start_line ASC
                    LIMIT 6
                    """,
                    tuple(iid_list) + (node_id,) + lang_params,
                )
                seen_impl: Set[str] = set()
                for nid, kind, name, fpath, sline, eline, lang in c.fetchall():
                    if nid in seen_impl or self.is_ignored_path(fpath, extra_patterns=extra_ignore_patterns):
                        continue
                    seen_impl.add(nid)
                    implementations.append({
                        "id": nid,
                        "kind": kind,
                        "name": name,
                        "file_path": fpath,
                        "start_line": int(sline or 1),
                        "end_line": int(eline or sline or 1),
                        "language": (lang or "").lower(),
                    })

            # 3. 同语言域 1 跳入边调用方（向上溯源）
            incoming: List[Dict[str, Any]] = []
            if max_incoming > 0:
                src_lang_clause = lang_clause.replace("n.", "src.")
                src_noise_clause = noise_clause.replace("n.", "src.")
                c.execute(
                    f"""
                    SELECT DISTINCT src.id, src.kind, src.name, src.file_path,
                                    src.start_line, src.end_line, src.language, e.kind
                    FROM edges e
                    JOIN nodes src ON e.source = src.id
                    WHERE e.target = ?
                      AND e.kind IN ('calls', 'references')
                      AND src.id != ?
                      {src_lang_clause}
                      {src_noise_clause}
                    ORDER BY src.file_path ASC, src.start_line ASC
                    LIMIT ?
                    """,
                    (node_id, node_id) + lang_params + noise_params + (max_incoming * 3,),
                )
                seen_in: Set[str] = set()
                for nid, kind, name, fpath, sline, eline, lang, ekind in c.fetchall():
                    if nid in seen_in or self.is_ignored_path(fpath, extra_patterns=extra_ignore_patterns):
                        continue
                    seen_in.add(nid)
                    incoming.append({
                        "id": nid,
                        "kind": kind,
                        "name": name,
                        "file_path": fpath,
                        "start_line": int(sline or 1),
                        "end_line": int(eline or sline or 1),
                        "language": (lang or "").lower(),
                        "edge_kind": ekind or "calls",
                    })
                    if len(incoming) >= max_incoming:
                        break

            return {
                "outgoing": outgoing,
                "implementations": implementations,
                "incoming": incoming,
            }
        finally:
            if owns_conn:
                db_conn.close()

    @staticmethod
    def _is_test_route_file(file_path: str) -> bool:
        """过滤 src/test 测试目录与 Probe/Mock/Stub 探针路由，防止测试桩抢占生产 Controller 切片"""
        fp = (file_path or "").replace("\\", "/").lower().strip()
        if not fp:
            return False
        padded = "/" + fp.lstrip("/")
        if "/src/test/" in padded or "/__tests__/" in padded:
            return True
        if re.search(r'(?:probe|mock|stub|test)controller\.(?:java|kt|ts|js|py|go|cs)$', fp):
            return True
        return False

    def get_all_routes(self) -> List[Dict[str, Any]]:
        """获取图数据库中索引的所有生产 Route 节点（自动过滤 src/test 测试探针路由）"""
        if not self.is_indexed():
            logger.info("[GraphSlicer] %s 不存在，无法读取后端路由。", self.db_path)
            return []

        routes = []
        try:
            conn = sqlite3.connect(self.db_path)
            c = conn.cursor()
            c.execute("SELECT id, name, file_path, start_line, language FROM nodes WHERE kind = 'route'")
            for row in c.fetchall():
                node_id, name, file_path, start_line, language = row
                if self._is_test_route_file(file_path) or self.is_ignored_path(file_path):
                    continue
                parts = name.split(" ", 1)
                method = parts[0] if len(parts) > 1 else "GET"
                path = parts[1] if len(parts) > 1 else parts[0]
                routes.append({
                    "id": node_id,
                    "name": name,
                    "method": method,
                    "path": path,
                    "file_path": file_path,
                    "start_line": start_line,
                    "language": language
                })
            conn.close()
            if len(routes) <= 2:
                self._warn_if_index_stale(len(routes))
        except Exception as e:
            logger.warning("[GraphSlicer] 查询 Route 节点失败: %s", e)

        return routes

    def _warn_if_index_stale(self, route_count: int) -> None:
        """若图谱存在但路由数极少且仓库内存在大量后端 Controller，提示可能索引陈旧或作用域过窄"""
        ctrl_hits = 0
        ignore_dirs = {"node_modules", "dist", "target", "build", ".git", ".codegraph"}
        for root, dirs, files in os.walk(self.project_root):
            dirs[:] = [d for d in dirs if d not in ignore_dirs]
            for f in files:
                if f.endswith(("Controller.java", "Controller.kt", "Router.go", "Handler.go")):
                    ctrl_hits += 1
                    if ctrl_hits >= 5:
                        logger.warning(
                            "[GraphSlicer] 图谱 %s 仅索引到 %s 条后端路由，但工程内检测到 >= %s 个后端控制器文件；"
                            "索引可能不完整或已陈旧，建议重新执行 `codegraph index`。",
                            self.db_path,
                            route_count,
                            ctrl_hits,
                        )
                        return

    def _get_controller_prefixes(self) -> List[Dict[str, Any]]:
        """扫描所有 Java Controller 类的 @RequestMapping 类级前缀与继承关系"""
        with self._lock:
            if self._controller_prefixes is not None:
                return self._controller_prefixes

            result = []
            if not self.is_indexed():
                self._controller_prefixes = result
                return result

            try:
                conn = sqlite3.connect(self.db_path)
                c = conn.cursor()
                c.execute(
                    "SELECT id, name, file_path, start_line, end_line FROM nodes WHERE kind = 'class' AND name LIKE '%Controller'"
                )
                rows = c.fetchall()
                conn.close()

                for cid, cname, fpath, sline, eline in rows:
                    abs_path = os.path.join(self.project_root, fpath)
                    if not os.path.isfile(abs_path):
                        continue
                    with open(abs_path, "r", encoding="utf-8", errors="ignore") as f:
                        src = f.read()
                    # 类级 @RequestMapping("/xxx")
                    req_m = re.search(
                        r'@RequestMapping\s*\(\s*(?:value\s*=\s*)?[\'"]([^\'"]+)[\'"]\s*\)\s*(?:@\w+[^;{}]*)*public\s+(?:abstract\s+)?class\s+' + re.escape(cname),
                        src
                    )
                    ext_m = re.search(
                        r'class\s+' + re.escape(cname) + r'\s+extends\s+([A-Za-z_]\w*)',
                        src
                    )
                    if req_m:
                        prefix = "/" + req_m.group(1).strip().strip("/")
                        result.append({
                            "class_id": cid,
                            "class_name": cname,
                            "file_path": fpath,
                            "start_line": sline,
                            "end_line": eline,
                            "prefix": prefix,
                            "superclass": ext_m.group(1) if ext_m else None
                        })
            except Exception as e:
                logger.warning("[GraphSlicer] 扫描 Controller 前缀失败: %s", e)

            # 按前缀长度降序，优先匹配更具体的 Controller
            result.sort(key=lambda x: len(x["prefix"]), reverse=True)
            self._controller_prefixes = result
            return result

    def match_inherited_controller_route(
        self,
        raw_path: str,
        http_method: str,
        normalizer: Any,
        registered_routes: List[Dict[str, Any]]
    ) -> Optional[BackendSlice]:
        """
        处理 Spring MVC 继承型 Controller 路由:
        例如前端请求 /pzgl/pzglXmlx/save.do -> PzglXmlxController (@RequestMapping("/pzgl/pzglXmlx") extends ExtendController)
        -> 匹配 ExtendController 上的 POST /save，并串联子类注入的 AppService/AuthBuilder/ServiceImpl/MyBatis XML
        """
        candidates = normalizer.generate_candidate_paths(raw_path)
        ctrl_prefixes = self._get_controller_prefixes()
        if not ctrl_prefixes or not candidates:
            return None

        matched_ctrl = None
        sub_path = ""
        for cand in candidates:
            cand_norm = "/" + cand.strip().strip("/")
            for ctrl in ctrl_prefixes:
                p = ctrl["prefix"]
                if cand_norm.lower().startswith(p.lower() + "/"):
                    rem = cand_norm[len(p):]
                    if rem.endswith(".do"):
                        rem = rem[:-3]
                    matched_ctrl = ctrl
                    sub_path = rem
                    break
            if matched_ctrl:
                break

        if not matched_ctrl or not matched_ctrl.get("superclass"):
            return None

        super_name = matched_ctrl["superclass"]
        # 在已注册路由中查找属于父类 (如 ExtendController.java) 的匹配路由
        super_route = None
        for r in registered_routes:
            if super_name in r.get("file_path", "") and r.get("path", "").lower() == sub_path.lower():
                if r.get("method", "").upper() == http_method.upper():
                    super_route = r
                    break
        if not super_route:
            for r in registered_routes:
                if super_name in r.get("file_path", "") and r.get("path", "").lower() == sub_path.lower():
                    super_route = r
                    break

        if not super_route:
            return None

        full_route_name = f"{http_method.upper()} {matched_ctrl['prefix']}{sub_path}"
        inh_key = (full_route_name, matched_ctrl["class_name"])
        with self._lock:
            cached_inh = self._inherited_slice_cache.get(inh_key)
        if cached_inh is not None:
            return cached_inh.model_copy(deep=True)

        bslice = BackendSlice(
            matched=True,
            route_id=f"inherited:{matched_ctrl['class_name']}:{sub_path}",
            route_name=full_route_name,
            route_method=http_method.upper(),
            route_path=f"{matched_ctrl['prefix']}{sub_path}",
            controller_file=matched_ctrl["file_path"],
            controller_line=matched_ctrl["start_line"],
            notes=f"继承路由对齐: `{matched_ctrl['class_name']}` 继承自 `{super_name}`"
        )

        # 1. 父类处理方法切片 (如 ExtendController.save / load / delete / edit / update)
        super_slice = self.slice_by_route(super_route, max_depth=1)
        bslice.call_tree.extend(super_slice.call_tree)

        # 2. 子类 Controller 全貌（包含 getBaseAppService 与 buildQueryInfo 权限构建）
        ctrl_snippet = self._read_source_snippet(matched_ctrl["file_path"], matched_ctrl["start_line"], matched_ctrl["end_line"])
        bslice.call_tree.append(CallTreeNode(
            node_id=matched_ctrl["class_id"],
            kind="class",
            name=matched_ctrl["class_name"],
            file_path=matched_ctrl["file_path"],
            start_line=matched_ctrl["start_line"],
            end_line=matched_ctrl["end_line"],
            depth=0,
            code_snippet=ctrl_snippet
        ))

        # 3. 串联子类直接调用/注入的模块组件 (AppService, AuthBuilder, ServiceImpl, Dao)
        self._append_subclass_module_chain(matched_ctrl, sub_path, bslice)
        bslice.markdown_context = self._format_markdown_context(bslice)
        with self._lock:
            self._inherited_slice_cache[inh_key] = bslice.model_copy(deep=True)
        return bslice

    def _append_subclass_module_chain(self, ctrl_info: Dict[str, Any], sub_path: str, bslice: BackendSlice):
        """追踪子类 Controller 对应的 AppService / AuthBuilder / ServiceImpl / MyBatis XML"""
        if not self.is_indexed():
            return
        seen_ids: Set[str] = {n.node_id for n in bslice.call_tree}
        # 推导模块前缀: PzglXmlxController -> PzglXmlx
        prefix = ctrl_info["class_name"].replace("Controller", "")
        if not prefix:
            return

        # 映射动作名 -> AppService 常见方法
        action_name = sub_path.strip("/").lower()
        method_hints = {
            "save": ["add", "save"],
            "update": ["update"],
            "delete": ["delete"],
            "deletebatch": ["delete"],
            "load": ["findPage", "queryPage", "queryList", "build"],
            "edit": ["findById", "getDics"],
        }.get(action_name, [action_name])

        try:
            conn = sqlite3.connect(self.db_path)
            c = conn.cursor()
            # 寻找同名业务模块的 AppService / AuthBuilder / ServiceImpl / Dao
            c.execute("""
                SELECT id, kind, name, file_path, start_line, end_line
                FROM nodes
                WHERE language = 'java'
                  AND kind IN ('class', 'method')
                  AND (file_path LIKE ? OR name LIKE ?)
                ORDER BY file_path ASC, start_line ASC
            """, (f"%/{prefix}%", f"{prefix}%"))
            rows = c.fetchall()
            conn.close()

            for nid, kind, name, fpath, sline, eline in rows:
                if nid in seen_ids:
                    continue
                # 避免一次性塞入太多不相关 DTO getter/setter
                if "Dto" in fpath or "/dto/" in fpath.lower() or "/model/" in fpath.lower():
                    if kind == "method":
                        continue
                if kind == "method" and name not in method_hints and "AuthBuilder" not in fpath:
                    continue
                if kind == "class" and not any(k in name for k in ("AppService", "AuthBuilder", "ServiceImpl")):
                    continue

                seen_ids.add(nid)
                snippet = self._read_source_snippet(fpath, sline, eline)
                bslice.call_tree.append(CallTreeNode(
                    node_id=nid,
                    kind=kind,
                    name=name,
                    file_path=fpath,
                    start_line=sline,
                    end_line=eline,
                    depth=1 if "AppService" in fpath or "AuthBuilder" in fpath else 2,
                    code_snippet=snippet
                ))
        except Exception as e:
            logger.warning("[GraphSlicer] 追踪模块链路失败: %s", e)

        # 查找对应 MyBatis XML 文件中的 SQL 定义摘要
        self._append_mybatis_xml(prefix, bslice)

    def _normalize_mapper_stem(self, raw_name: str) -> str:
        s = re.sub(r"\.xml$", "", (raw_name or "").strip(), flags=re.IGNORECASE)
        prev = None
        regex = getattr(self, "_vendor_suffix_re", self.DB_VENDOR_SUFFIX_RE)
        while s and s != prev:
            prev = s
            s = regex.sub("", s)
        return re.sub(r"[^a-z0-9]", "", s.lower())

    def _ensure_xml_catalog(self) -> None:
        """懒加载并缓存全工程 MyBatis XML 索引（按文件名、规范化词干、以及 <mapper namespace> 三维建索引）"""
        with self._lock:
            if self._xml_index is not None:
                return
            by_name: Dict[str, List[str]] = {}
            by_ns: Dict[str, List[str]] = {}
            by_stem: Dict[str, List[str]] = {}
            entity_idx: Dict[str, str] = {}
            ignore_dirs = {"node_modules", "target", "dist", "build", ".git", ".codegraph"}
            ns_re = re.compile(r'<mapper\b[^>]*\bnamespace\s*=\s*[\'"]([^\'"]+)[\'"]', re.IGNORECASE)
            table_anno_re = re.compile(r'@(?:Table|TableName)\s*\(')

            for root, dirs, files in os.walk(self.project_root):
                dirs[:] = [d for d in dirs if d not in ignore_dirs]
                for f in files:
                    fl = f.lower()
                    full = os.path.join(root, f)
                    if fl.endswith(".xml"):
                        by_name.setdefault(fl, []).append(full)
                        stem_norm = self._normalize_mapper_stem(fl)
                        if stem_norm:
                            by_stem.setdefault(stem_norm, []).append(full)
                        try:
                            with open(full, "r", encoding="utf-8", errors="ignore") as xf:
                                head = xf.read(1024)
                            nm = ns_re.search(head)
                            if nm:
                                fqn = nm.group(1).strip()
                                simple = fqn.split(".")[-1]
                                by_ns.setdefault(fqn.lower(), []).append(full)
                                by_ns.setdefault(simple.lower(), []).append(full)
                                ns_stem = self._normalize_mapper_stem(simple)
                                if ns_stem:
                                    by_stem.setdefault(ns_stem, []).append(full)
                        except Exception:
                            pass
                    elif fl.endswith((".java", ".kt")) and (
                        any(k in root.lower() for k in ("entity", "model", "domain", "po", "bean"))
                        or bool(re.search(r'(?:entity|po|do|model|domain)\.(?:java|kt)$', fl))
                    ):
                        cls_stem = os.path.splitext(f)[0]
                        try:
                            with open(full, "r", encoding="utf-8", errors="ignore") as ef:
                                head = ef.read(1024)
                            if table_anno_re.search(head):
                                entity_idx[cls_stem.lower()] = full
                        except Exception:
                            pass

            self._xml_index = by_name
            self._xml_by_ns = by_ns
            self._xml_by_stem = by_stem
            self._entity_file_index = entity_idx

    def _append_mybatis_xml(self, module_prefix: str, bslice: BackendSlice, max_xmls: int = 3) -> int:
        self._ensure_xml_catalog()
        xml_index = self._xml_index or {}
        xml_by_ns = self._xml_by_ns or {}
        xml_by_stem = self._xml_by_stem or {}

        pl = (module_prefix or "").strip().lower()
        if not pl:
            return 0
        norm_stem = self._normalize_mapper_stem(pl)

        matched_paths: List[str] = []
        for cname in (f"{pl}.xml", f"{pl}mapper.xml", f"{pl}dao.xml", f"{pl}_mysql.xml"):
            matched_paths.extend(xml_index.get(cname, []))
        matched_paths.extend(xml_by_ns.get(pl, []))
        if norm_stem and len(norm_stem) >= 4:
            matched_paths.extend(xml_by_stem.get(norm_stem, []))

        # 去重保序
        dedup_paths = list(dict.fromkeys(matched_paths))
        seen_xml_nodes = {n.node_id for n in bslice.call_tree}
        added = 0
        for full in dedup_paths:
            if added >= max_xmls:
                break
            rel = os.path.relpath(full, self.project_root).replace("\\", "/")
            nid = f"xml:{rel}"
            if nid in seen_xml_nodes:
                continue
            seen_xml_nodes.add(nid)
            try:
                with open(full, "r", encoding="utf-8", errors="ignore") as xf:
                    xml_text = xf.read().strip()
            except Exception:
                continue
            orig_lines = xml_text.count("\n") + 1
            if len(xml_text) > 8500:
                xml_text = (
                    xml_text[:4000]
                    + "\n<!-- ... (中间通用批量 CRUD 已省略) ... -->\n"
                    + xml_text[-4000:]
                )
            bslice.call_tree.append(CallTreeNode(
                node_id=nid,
                kind="sql_mapper",
                name=os.path.basename(full),
                file_path=rel,
                start_line=1,
                end_line=orig_lines,
                depth=3,
                code_snippet=xml_text
            ))
            added += 1
        if added:
            self._extract_table_schemas(bslice)
        return added

    def _append_related_xml_and_entities(self, bslice: BackendSlice, controller_file: str) -> None:
        """从调用树涉及的所有 DAO/Mapper/Service/Controller 符号与 BaseMapper<Entity> 关联匹配 MyBatis XML 与实体表"""
        self._ensure_xml_catalog()
        candidate_keys: List[str] = []
        seen_keys: Set[str] = set()

        def _add_key(k: str):
            kl = (k or "").strip()
            if kl and len(kl) >= 3 and kl.lower() not in seen_keys:
                seen_keys.add(kl.lower())
                candidate_keys.append(kl)

        for item in list(bslice.call_tree):
            if item.kind in ("class", "interface") and item.name:
                _add_key(item.name)
            if item.file_path:
                fstem = os.path.splitext(os.path.basename(item.file_path))[0]
                _add_key(fstem)
                m = re.match(r'^([A-Z][A-Za-z0-9]+?)(?:Controller|AppService|QueryService|TxService|ServiceImpl|Service|Mapper|Dao|Repository)$', fstem)
                if m:
                    _add_key(m.group(1))
                # 方法级切片往往不含类/接口头部声明，对 Mapper/Dao/Repository/ServiceImpl 补读文件前 30 行提取 BaseMapper<Entity> 泛型
                if re.search(r'(?:Mapper|Dao|Repository|ServiceImpl|Service)\.(?:java|kt)$', item.file_path, re.IGNORECASE):
                    header_snip = self._read_source_snippet(item.file_path, 1, 30)
                    for gm in re.finditer(r'(?:BaseMapper|JpaRepository|CrudRepository|IService)\s*<\s*([A-Z][A-Za-z0-9_]+)', header_snip):
                        _add_key(gm.group(1))
                    for sm in re.finditer(r'ServiceImpl\s*<\s*[A-Z][A-Za-z0-9_]+\s*,\s*([A-Z][A-Za-z0-9_]+)', header_snip):
                        _add_key(sm.group(1))
            # 识别代码中出现的 BaseMapper<Entity> / JpaRepository<Entity, ID> 或 Table/Entity 引用
            if item.code_snippet:
                for gm in re.finditer(r'(?:BaseMapper|JpaRepository|CrudRepository|IService|ServiceImpl)\s*<\s*([A-Z][A-Za-z0-9_]+)', item.code_snippet):
                    _add_key(gm.group(1))
                # MyBatis sqlMapClient / mapper 名称引用: "KbEvalTask.selectList"
                for sm in re.finditer(r'[\'"]([A-Za-z_][A-Za-z0-9_]+)\.[A-Za-z_][A-Za-z0-9_]+[\'"]', item.code_snippet):
                    _add_key(sm.group(1))

        if controller_file:
            ctrl_base = os.path.splitext(os.path.basename(controller_file))[0]
            m = re.match(r'^([A-Z][A-Za-z0-9]+?)(?:Controller)$', ctrl_base)
            if m:
                _add_key(m.group(1))

        total_added = 0
        for key in candidate_keys:
            if total_added >= 4:
                break
            total_added += self._append_mybatis_xml(key, bslice, max_xmls=4 - total_added)

        # 若仍未提取到表，从实体索引补充 @Table/@TableName 定义
        entity_idx = self._entity_file_index or {}
        seen_ids = {n.node_id for n in bslice.call_tree}
        ent_added = 0
        for key in candidate_keys:
            kl = key.lower()
            ent_path = (
                entity_idx.get(kl)
                or entity_idx.get(f"{kl}entity")
                or entity_idx.get(f"{kl}po")
                or entity_idx.get(f"{kl}do")
            )
            if ent_path:
                rel = os.path.relpath(ent_path, self.project_root).replace("\\", "/")
                nid = f"entity:{rel}"
                if nid not in seen_ids:
                    seen_ids.add(nid)
                    snippet = self._read_source_snippet(rel, 1, 80)
                    bslice.call_tree.append(CallTreeNode(
                        node_id=nid,
                        kind="class",
                        name=os.path.splitext(os.path.basename(ent_path))[0],
                        file_path=rel,
                        start_line=1,
                        end_line=80,
                        depth=3,
                        code_snippet=snippet
                    ))
                    ent_added += 1
        if ent_added:
            self._extract_table_schemas(bslice)

    def _populate_slice_from_cte(
        self,
        bslice: BackendSlice,
        *,
        seed_sql: str,
        seed_id: str,
        lang: str,
        max_depth: int,
        skip_test_files: bool = False,
    ) -> BackendSlice:
        """执行同语言域递归 CTE、接口实现类反查、MyBatis/实体表补全并渲染切片上下文。"""
        lang_filter_sql = ""
        noise_methods = getattr(self, "_cte_noise_methods", self.CTE_NOISE_METHODS)
        max_nodes = getattr(self, "_max_slice_nodes", self.MAX_SLICE_NODES)
        noise_ph = ",".join(["?"] * len(noise_methods))
        params: List[Any] = [seed_id, max_depth]
        allowed_langs = self.BACKEND_LANG_GROUPS.get(lang) or language_family(lang)
        if allowed_langs:
            ph = ",".join(["?"] * len(allowed_langs))
            lang_filter_sql = f"AND n.language IN ({ph})"
            params.extend(allowed_langs)
        params.extend(noise_methods)
        params.append(max_nodes)

        query = f"""
        WITH RECURSIVE call_tree(node_id, depth) AS (
            {seed_sql}

            UNION

            SELECT e.target, ct.depth + 1
            FROM edges e
            JOIN call_tree ct ON e.source = ct.node_id
            JOIN nodes n ON e.target = n.id
            WHERE e.kind IN ('calls', 'references')
              AND ct.depth < ?
              {lang_filter_sql}
              AND n.name NOT IN ({noise_ph})
              AND NOT (n.kind = 'method' AND (LOWER(n.file_path) LIKE '%dto%' OR LOWER(n.file_path) LIKE '%vo.java' OR LOWER(n.file_path) LIKE '%vos.java'))
        )
        SELECT DISTINCT
            n.id,
            n.kind,
            n.name,
            n.file_path,
            n.start_line,
            n.end_line,
            MIN(ct.depth) as min_depth
        FROM call_tree ct
        JOIN nodes n ON ct.node_id = n.id
        GROUP BY n.id
        ORDER BY min_depth ASC, n.start_line ASC
        LIMIT ?;
        """

        conn = None
        try:
            conn = sqlite3.connect(self.db_path)
            c = conn.cursor()
            c.execute(query, tuple(params))
            rows = c.fetchall()

            seen_ids: Set[str] = set()
            for r in rows:
                nid, kind, name, fpath, sline, eline, depth = r
                if nid in seen_ids or self.is_ignored_path(fpath):
                    continue
                if skip_test_files and fpath and self._TEST_FILE_RE.search(fpath.replace("\\", "/")):
                    continue
                seen_ids.add(nid)
                snippet = self._read_source_snippet(fpath, sline, eline)
                bslice.call_tree.append(CallTreeNode(
                    node_id=nid,
                    kind=kind,
                    name=name,
                    file_path=fpath,
                    start_line=sline,
                    end_line=eline,
                    depth=depth,
                    code_snippet=snippet
                ))

            # 反向补全: 若链路到达了接口 (interface) 或接口文件内方法，追踪实现类 (Impl <-implements- Interface) 并继续向下钻取 1~2 层
            interface_ids = {item.node_id for item in bslice.call_tree if item.kind == "interface"}
            method_files = list({item.file_path for item in bslice.call_tree if item.kind == "method" and item.file_path})
            if method_files:
                f_ph = ",".join(["?"] * len(method_files))
                c.execute(f"SELECT id FROM nodes WHERE kind = 'interface' AND file_path IN ({f_ph})", tuple(method_files))
                for (iid,) in c.fetchall():
                    interface_ids.add(iid)

            if interface_ids:
                placeholders = ",".join(["?"] * len(interface_ids))
                c.execute(f"""
                    SELECT DISTINCT impl.id, impl.kind, impl.name, impl.file_path, impl.start_line, impl.end_line
                    FROM edges e
                    JOIN nodes impl ON e.source = impl.id
                    WHERE e.target IN ({placeholders}) AND e.kind = 'implements'
                """, tuple(interface_ids))
                impl_files: List[str] = []
                for nid, kind, name, fpath, sline, eline in c.fetchall():
                    if nid not in seen_ids and not self.is_ignored_path(fpath):
                        if skip_test_files and fpath and self._TEST_FILE_RE.search(fpath.replace("\\", "/")):
                            continue
                        seen_ids.add(nid)
                        impl_files.append(fpath)
                        snippet = self._read_source_snippet(fpath, sline, eline)
                        bslice.call_tree.append(CallTreeNode(
                            node_id=nid,
                            kind=kind,
                            name=name,
                            file_path=fpath,
                            start_line=sline,
                            end_line=eline,
                            depth=2,
                            code_snippet=snippet
                        ))
                # 继续从实现类下钻 1 层调用到的 DAO / Repository / Mapper
                if impl_files:
                    called_method_names = {item.name for item in bslice.call_tree if item.kind == "method"}
                    if_ph = ",".join(["?"] * len(impl_files))
                    c.execute(f"""
                        SELECT DISTINCT tgt.id, tgt.kind, tgt.name, tgt.file_path, tgt.start_line, tgt.end_line
                        FROM nodes src
                        JOIN edges e ON e.source = src.id
                        JOIN nodes tgt ON e.target = tgt.id
                        WHERE src.file_path IN ({if_ph})
                          AND e.kind IN ('calls', 'references')
                          {lang_filter_sql.replace('n.', 'tgt.')}
                        LIMIT 20
                    """, tuple(impl_files) + (tuple(allowed_langs) if allowed_langs else ()))
                    for nid, kind, name, fpath, sline, eline in c.fetchall():
                        if skip_test_files and fpath and self._TEST_FILE_RE.search(fpath.replace("\\", "/")):
                            continue
                        if nid not in seen_ids and not self.is_ignored_path(fpath) and (not called_method_names or kind in ("class", "interface") or name in called_method_names or "dao" in fpath.lower() or "mapper" in fpath.lower() or "repo" in fpath.lower()):
                            seen_ids.add(nid)
                            snippet = self._read_source_snippet(fpath, sline, eline)
                            bslice.call_tree.append(CallTreeNode(
                                node_id=nid,
                                kind=kind,
                                name=name,
                                file_path=fpath,
                                start_line=sline,
                                end_line=eline,
                                depth=3,
                                code_snippet=snippet
                            ))

            # 关联所有涉及的 MyBatis XML (namespace / *_mysql.xml / 词干) 与 JPA/MyBatis-Plus 实体表
            self._append_related_xml_and_entities(bslice, bslice.controller_file)
            self._extract_table_schemas(bslice)
            bslice.markdown_context = self._format_markdown_context(bslice)
        except Exception as e:
            bslice.notes = f"切片过程发生异常: {str(e)}"
            logger.warning("[GraphSlicer] 切片失败: %s", e)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        return bslice

    def slice_by_route(self, route_dict: Dict[str, Any], max_depth: int = 4) -> BackendSlice:
        """根据 Route 节点执行深度调用链路切片（内置噪声方法/DTO 过滤与节点上限防扇出爆炸）"""
        route_id = route_dict["id"]
        route_name = route_dict.get("name", "")
        route_method = route_dict.get("method", "GET")
        route_path = route_dict.get("path", "")
        controller_file = route_dict.get("file_path", "")
        controller_line = route_dict.get("start_line", 0)
        route_lang = (route_dict.get("language") or "").lower()

        cache_key = (route_id, max_depth)
        with self._lock:
            cached = self._route_slice_cache.get(cache_key)
        if cached is not None:
            return cached.model_copy(deep=True)

        bslice = BackendSlice(
            matched=True,
            route_id=route_id,
            route_name=route_name,
            route_method=route_method,
            route_path=route_path,
            controller_file=controller_file,
            controller_line=controller_line,
        )
        self._populate_slice_from_cte(
            bslice,
            seed_sql="SELECT target, 0 FROM edges WHERE source = ? AND kind = 'references'",
            seed_id=route_id,
            lang=route_lang,
            max_depth=max_depth,
            skip_test_files=False,
        )
        if not bslice.notes.startswith("切片过程发生异常"):
            with self._lock:
                self._route_slice_cache[cache_key] = bslice.model_copy(deep=True)
        return bslice

    def slice_by_symbol(self, target_dict: Dict[str, Any], max_depth: int = 3) -> BackendSlice:
        """根据 CodeGraph 跨层边命中的后端符号节点（如 Tauri 命令/Socket/Event/RPC 处理函数）执行调用链路切片。"""
        target_id = target_dict["target_id"]
        method = (target_dict.get("method") or "RPC").upper()
        path = target_dict.get("path") or target_dict.get("target_name") or ""
        route_name = f"{method} {path}".strip()
        controller_file = target_dict.get("target_file", "")
        controller_line = int(target_dict.get("target_start_line") or 0)
        lang = (target_dict.get("target_language") or "").lower()
        synthesized_by = (target_dict.get("synthesized_by") or "cross-tier").strip()
        registered_at = (target_dict.get("registered_at") or "").strip()

        cache_key = (target_id, max_depth)
        with self._lock:
            cached = self._symbol_slice_cache.get(cache_key)
        if cached is not None:
            return cached.model_copy(deep=True)

        note = (
            f"CodeGraph 跨层边直连 ({synthesized_by}, 注册点: {registered_at})"
            if registered_at
            else f"CodeGraph 跨层边直连 ({synthesized_by})"
        )
        bslice = BackendSlice(
            matched=True,
            route_id=target_id,
            route_name=route_name,
            route_method=method,
            route_path=path,
            controller_file=controller_file,
            controller_line=controller_line,
            notes=note,
        )
        self._populate_slice_from_cte(
            bslice,
            seed_sql="SELECT ?, 0",
            seed_id=target_id,
            lang=lang,
            max_depth=max_depth,
            skip_test_files=True,
        )
        if not bslice.notes.startswith("切片过程发生异常"):
            with self._lock:
                self._symbol_slice_cache[cache_key] = bslice.model_copy(deep=True)
        return bslice

    def create_external_slice(self, raw_path: str, method: str) -> BackendSlice:
        """当后端端点未在本地代码库索引时 (例如位于外部 Jar 包或公共服务平台)，生成后备切片"""
        bslice = BackendSlice(
            matched=False,
            route_name=f"{method} {raw_path}",
            route_method=method,
            route_path=raw_path,
            notes="本地代码库中未检索到该接口的 Controller 源码（可能属于外部 Jar 包、公共脚手架或微服务平台）。"
        )
        bslice.markdown_context = f"""- 接口: {method} {raw_path}
- 状态: 属于外部依赖/二进制 Jar 库端点或独立微服务（无本地源码切片，后端规则需基于契约推演并标注）
"""
        return bslice

    def _read_source_snippet(self, rel_path: str, start_line: int, end_line: int) -> str:
        """从源码文件中提取 [start_line, end_line] 范围的代码片段"""
        abs_path = os.path.join(self.project_root, rel_path)
        if not os.path.isfile(abs_path):
            return f"// [文件未在磁盘找到: {rel_path}]"

        with self._lock:
            if rel_path not in self._file_cache:
                try:
                    with open(abs_path, "r", encoding="utf-8", errors="ignore") as f:
                        self._file_cache[rel_path] = f.readlines()
                except Exception as e:
                    return f"// [读取文件失败: {e}]"
            lines = self._file_cache[rel_path]
        total_lines = len(lines)
        s = max(1, start_line)
        e = min(total_lines, end_line)
        snippet = "".join(lines[s - 1:e]).strip()
        if len(snippet) > 3500:
            snippet = snippet[:3500] + "\n// ... (代码片段过长已截断)"
        return snippet

    def _format_markdown_context(self, bslice: BackendSlice) -> str:
        md = []
        md.append(f"- 接口端点: `{bslice.route_name}`")
        md.append(f"- 触发入口: `{bslice.controller_file}` (第 {bslice.controller_line} 行)")
        if bslice.notes:
            md.append(f"- 对齐说明: {bslice.notes}")
        md.append("- 调用链深度追踪:")

        for item in bslice.call_tree:
            indent = "  " * (item.depth + 1)
            lang = fence_language_for_path(item.file_path)
            md.append(f"{indent}* [深度 {item.depth}] `{item.kind}` **{item.name}** (`{item.file_path}:{item.start_line}-{item.end_line}`)")
            if item.code_snippet:
                md.append(f"```{lang}\n{item.code_snippet}\n```")

        return "\n".join(md)

    @staticmethod
    def _extract_table_schemas(bslice: BackendSlice):
        """从 MyBatis XML / SQL / JPA 注解中确定性提取关联库表与核心字段"""
        tables: Dict[str, Dict[str, Any]] = {}

        def _ensure_table(tname: str, anchor: str, entity: str = "") -> Dict[str, Any]:
            key = tname.lower()
            if key not in tables:
                tables[key] = {
                    "table_name": tname,
                    "entity_name": entity,
                    "primary_key": "",
                    "key_columns": [],
                    "constraints": "",
                    "source_anchor": anchor,
                }
            elif entity and not tables[key]["entity_name"]:
                tables[key]["entity_name"] = entity
            return tables[key]

        for item in bslice.call_tree:
            code = item.code_snippet or ""
            if not code:
                continue

            if item.file_path.endswith(".xml") or item.kind == "sql_mapper":
                clean_xml = re.sub(r'<!--[\s\S]*?-->', '', code)
                entity_name = ""
                rm_m = re.search(r'<resultMap[^>]+type\s*=\s*[\'"]([^\'"]+)[\'"]', clean_xml)
                if rm_m:
                    entity_name = rm_m.group(1).split(".")[-1]

                # 提取 SQL 中的表名 (FROM / INTO / UPDATE，兼容反引号与 `schema`.`table`)
                found_tables: List[str] = []
                for tm in re.finditer(
                    r'\b(?:FROM|INTO|UPDATE)\s+[`"\']?(?:[A-Za-z_][A-Za-z0-9_]*[`"\']?\.[`"\']?)?([A-Za-z_][A-Za-z0-9_]*)[`"\']?',
                    clean_xml,
                    re.IGNORECASE
                ):
                    t = tm.group(1)
                    if t.upper() in ("SELECT", "SET", "WHERE", "VALUES", "DUAL", "ID", "AND", "OR"):
                        continue
                    if t.lower() not in {x.lower() for x in found_tables}:
                        found_tables.append(t)

                # 提取 resultMap 中的主键与列 (兼容 column 与 property 任意属性顺序)
                pk_col = ""
                id_m = re.search(r'<id\b[^>]*column\s*=\s*[\'"]([^\'"]+)[\'"]', code)
                if id_m:
                    pk_col = id_m.group(1)
                cols: List[str] = []
                for tag_m in re.finditer(r'<(?:id|result)\b([^>]+)>', code):
                    attrs = tag_m.group(1)
                    cm = re.search(r'\bcolumn\s*=\s*[\'"]([^\'"]+)[\'"]', attrs)
                    pm = re.search(r'\bproperty\s*=\s*[\'"]([^\'"]+)[\'"]', attrs)
                    if cm and pm:
                        col_name, prop_name = cm.group(1), pm.group(1)
                        entry_str = f"{col_name}({prop_name})" if col_name != prop_name else col_name
                        if entry_str not in cols:
                            cols.append(entry_str)

                for t in found_tables[:5]:
                    tb = _ensure_table(t, item.file_path, entity_name)
                    if pk_col and not tb["primary_key"]:
                        tb["primary_key"] = pk_col
                    for c in cols[:20]:
                        if c not in tb["key_columns"]:
                            tb["key_columns"].append(c)

            elif item.file_path.endswith((".java", ".kt")):
                t_m = re.search(r'@(?:Table|TableName)\s*\(\s*(?:name\s*=\s*)?[\'"]([^\'"]+)[\'"]', code)
                if t_m:
                    _ensure_table(t_m.group(1), item.file_path, item.name)

        bslice.table_schemas = [TableSchemaEntity.model_validate(v) for v in tables.values()]
