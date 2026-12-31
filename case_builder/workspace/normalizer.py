"""Gateway/reverse-proxy/context-path URL normalizer backed by RepoIndex."""
from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from .repo_index import RepoIndex


FRONTEND_PROXY_CONFIG_FILES = (
    "vite.config.ts",
    "vite.config.js",
    "vue.config.ts",
    "vue.config.js",
    "webpack.config.js",
    "next.config.js",
    "next.config.mjs",
)


class PathNormalizer:
    GENERIC_TAIL_SEGMENTS = frozenset({"api", "v1", "v2", "common", "form", "list", "detail", "index", "public"})
    ROUTE_SPEC_RE = re.compile(
        r"^(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS|IPC|RPC|EVENT|WS|GRPC|ALL|ANY)\s+(.+)$",
        re.IGNORECASE,
    )
    WILDCARD_METHODS = frozenset({"ANY", "ALL"})

    def __init__(
        self,
        global_prefixes: Optional[List[str]] = None,
        context_paths: Optional[List[str]] = None,
        strip_suffixes: Optional[List[str]] = None,
    ):
        self.prefixes = list(global_prefixes) if global_prefixes is not None else ["/api/v1", "/api/v2", "/api", "/gateway", "/service"]
        self.context_paths = list(context_paths) if context_paths is not None else ["/backend"]
        self.strip_suffixes = list(strip_suffixes) if strip_suffixes is not None else []

    @classmethod
    def from_project(
        cls,
        project_root: str,
        client_root: Optional[str] = None,
        extra_prefixes: Optional[List[str]] = None,
        extra_context_paths: Optional[List[str]] = None,
        extra_strip_suffixes: Optional[List[str]] = None,
        repo_index: Optional[RepoIndex] = None,
    ) -> "PathNormalizer":
        norm = cls()
        ctx_set: Set[str] = set(norm.context_paths)
        pfx_set: Set[str] = set(norm.prefixes)
        suf_set: Set[str] = set(norm.strip_suffixes)

        def _add(target: Set[str], raw: str) -> None:
            p = (raw or "").strip().strip("'\"^")
            if p and p.startswith("/") and len(p) > 1 and "${" not in p:
                target.add("/" + p.strip("/"))

        for ep in (extra_prefixes or []):
            _add(pfx_set, ep)
        for ec in (extra_context_paths or []):
            _add(ctx_set, ec)
        for es in (extra_strip_suffixes or []):
            if s := (es or "").strip():
                suf_set.add(s if s.startswith(".") else f".{s}")

        idx = repo_index or (RepoIndex(project_root) if project_root and os.path.isdir(project_root) else None)
        if idx is not None:
            for item in idx.all_files(exts=(".yml", ".yaml", ".properties")):
                if item.name_lower.startswith(("application", "bootstrap")):
                    txt = (idx.read_text(item.abs_path) or "")[:16384]
                    for m in re.finditer(r"context-path\s*[:=]\s*['\"]?(/[^\s'\"]+)", txt):
                        _add(ctx_set, m.group(1))

        for base_dir in filter(None, {project_root, client_root}):
            for cfg in FRONTEND_PROXY_CONFIG_FILES:
                cpath = os.path.join(base_dir, cfg)
                if not os.path.isfile(cpath):
                    continue
                txt = idx.read_text(cpath) if idx else None
                if txt is None:
                    with open(cpath, "r", encoding="utf-8", errors="ignore") as f:
                        txt = f.read(24576)
                for m in re.finditer(r"['\"]\^?((?:/[A-Za-z0-9_-]+)+)['\"]\s*:\s*\{(?:[^{}]|\{[^{}]*\})*?target\s*:", txt[:24576], re.S):
                    _add(pfx_set, m.group(1))

        norm.prefixes = sorted(pfx_set, key=len, reverse=True)
        norm.context_paths = sorted(ctx_set, key=len, reverse=True)
        norm.strip_suffixes = sorted(suf_set, key=len, reverse=True)
        return norm

    @classmethod
    def split_route_spec(cls, raw: str) -> Tuple[str, str]:
        """Split 'METHOD /path' or 'IPC cmd' into (UPPER_METHOD, path); returns ('', raw) when method is absent."""
        txt = (raw or "").strip()
        if not txt:
            return "", ""
        if m := cls.ROUTE_SPEC_RE.match(txt):
            return m.group(1).strip().upper(), m.group(2).strip()
        return "", txt

    @classmethod
    def methods_compatible(cls, m1: str, m2: str) -> bool:
        u1, u2 = (m1 or "").strip().upper(), (m2 or "").strip().upper()
        if not u1 or not u2 or u1 in cls.WILDCARD_METHODS or u2 in cls.WILDCARD_METHODS:
            return True
        return u1 == u2

    @staticmethod
    def _normalize_path_params(path: str) -> str:
        path = re.sub(r"\$\{[^}]+\}", "{param}", path)
        path = re.sub(r"\{(?:[^{}]|\{[^{}]*\})+\}", "{param}", path)
        return re.sub(r"/:([A-Za-z_]\w*)", "/{param}", path)

    @staticmethod
    def _clean_path(raw_path: str) -> str:
        p = raw_path.split("?", 1)[0].strip()
        return "/" if not p else "/" + p.strip("/")

    def generate_candidate_paths(self, raw_path: str) -> List[str]:
        if not raw_path or not raw_path.strip():
            return []
        cleaned = self._clean_path(raw_path)
        cands: Set[str] = {cleaned, self._normalize_path_params(cleaned)}
        all_prefixes = self.prefixes + self.context_paths
        changed = True
        while changed:
            changed = False
            for p in all_prefixes:
                pl = p.lower()
                for base in list(cands):
                    bl = base.lower()
                    if bl.startswith(pl + "/"):
                        nxt = "/" + base[len(p):].lstrip("/")
                    elif bl == pl:
                        nxt = "/"
                    else:
                        continue
                    if nxt not in cands:
                        cands.add(nxt)
                        changed = True
        for p in self.context_paths:
            for base in list(cands):
                if base != "/":
                    cands.add(f"{p}{base}")
        ext_cands = set(cands)
        for c in cands:
            if c == "/":
                continue
            stripped = False
            for suf in self.strip_suffixes:
                if suf and c.endswith(suf) and len(c) > len(suf):
                    ext_cands.add(c[:-len(suf)])
                    stripped = True
            if not stripped:
                for suf in self.strip_suffixes:
                    if suf:
                        ext_cands.add(f"{c}{suf}")
        return sorted(ext_cands, key=len, reverse=True)

    def routes_match(self, raw_a: str, raw_b: str, *, method_a: str = "", method_b: str = "") -> bool:
        """Single source of truth for route equivalence across S0 clustering, S1 reconciliation, and S2 isolation."""
        parsed_ma, path_a = self.split_route_spec(raw_a)
        parsed_mb, path_b = self.split_route_spec(raw_b)
        eff_ma = (method_a or "").strip().upper() or parsed_ma
        eff_mb = (method_b or "").strip().upper() or parsed_mb
        if not path_a or not path_b or not self.methods_compatible(eff_ma, eff_mb):
            return False
        cands_a = {c.lower() for c in self.generate_candidate_paths(path_a)}
        cands_a.add(path_a.lower())
        cands_b = {c.lower() for c in self.generate_candidate_paths(path_b)}
        cands_b.add(path_b.lower())
        return bool(cands_a & cands_b)

    @staticmethod
    def _segments(path: str) -> List[str]:
        return [s for s in path.strip("/").lower().split("/") if s]

    def find_best_route_match(self, raw_path: str, http_method: str, registered_routes: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        candidates = self.generate_candidate_paths(raw_path)
        if not candidates:
            return None
        http_method = (http_method or "GET").upper()
        norm_routes = [
            (r, (r.get("method") or "").upper(), self._normalize_path_params(self._clean_path(r["path"])))
            for r in registered_routes if r.get("path")
        ]
        cand_lower = {c.lower() for c in candidates}
        for r, rm, rc in norm_routes:
            if rm == http_method and rc.lower() in cand_lower:
                return r
        for r, rm, _ in norm_routes:
            if rm == http_method and self.routes_match(raw_path, r["path"], method_a=http_method, method_b=rm):
                return r
        for r, rm, rc in norm_routes:
            if self.methods_compatible(rm, http_method) and rc.lower() in cand_lower:
                return r
        for r, rm, _ in norm_routes:
            if self.methods_compatible(rm, http_method) and self.routes_match(raw_path, r["path"], method_a=http_method, method_b=rm):
                return r
        for r, _, rc in norm_routes:
            if rc.lower() in cand_lower:
                return r

        def _safe_overlap(ov: List[str], fc: List[str], fr: List[str]) -> bool:
            if len(ov) < 2 or all(seg == "{param}" for seg in ov):
                return False
            if (len(fc) > len(ov) or len(fr) > len(ov)) and not any(
                seg != "{param}" and seg not in self.GENERIC_TAIL_SEGMENTS for seg in ov
            ):
                return False
            return not (len(ov) == 2 and (len(fc) > 2 or len(fr) > 2) and ov[0] in self.GENERIC_TAIL_SEGMENTS)

        for req_m in (True, False):
            for cand in candidates:
                cs = self._segments(cand)
                if len(cs) < 2:
                    continue
                for r, rm, rc in norm_routes:
                    if req_m and rm not in (http_method, "ANY", "ALL", ""):
                        continue
                    rs = self._segments(rc)
                    if len(rs) < 2:
                        continue
                    if len(cs) >= len(rs) and cs[-len(rs):] == rs and _safe_overlap(rs, cs, rs):
                        return r
                    if len(rs) > len(cs) and rs[-len(cs):] == cs and _safe_overlap(cs, cs, rs):
                        return r
        return None
