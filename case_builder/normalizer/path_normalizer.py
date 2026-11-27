import os
import re
from typing import List, Dict, Any, Optional, Set


class PathNormalizer:
    """
    通用网络路径归一化器
    抹平客户端请求、网关反向代理 (vue/vite proxy) 以及后端 ContextPath / Controller 路由之间的差异
    """

    GENERIC_TAIL_SEGMENTS = frozenset({
        "api", "v1", "v2", "common", "tablelist", "form", "list", "detail", "index", "public"
    })

    def __init__(
        self,
        global_prefixes: Optional[List[str]] = None,
        context_paths: Optional[List[str]] = None,
        strip_suffixes: Optional[List[str]] = None,
    ):
        self.prefixes = list(global_prefixes) if global_prefixes is not None else [
            "/api/v1", "/api/v2", "/api", "/prod-api", "/dev-api", "/gateway", "/service"
        ]
        self.context_paths = list(context_paths) if context_paths is not None else [
            "/facade", "/backend"
        ]
        self.strip_suffixes = list(strip_suffixes) if strip_suffixes is not None else [".do", ".action"]

    @classmethod
    def from_project(
        cls,
        project_root: str,
        client_root: Optional[str] = None,
        extra_prefixes: Optional[List[str]] = None,
        extra_context_paths: Optional[List[str]] = None,
        extra_strip_suffixes: Optional[List[str]] = None,
    ) -> "PathNormalizer":
        """自动从目标工程的 application.yml/properties 与 vue.config.js/vite.config.ts 探测上下文前缀与代理前缀"""
        norm = cls()
        discovered_ctx: Set[str] = set(norm.context_paths)
        discovered_pfx: Set[str] = set(norm.prefixes)
        discovered_suf: Set[str] = set(norm.strip_suffixes)

        def _add_path(target: Set[str], raw: str):
            p = (raw or "").strip().strip("'\"^")
            if p and p.startswith("/") and len(p) > 1 and "${" not in p:
                target.add("/" + p.strip("/"))

        for ep in (extra_prefixes or []):
            _add_path(discovered_pfx, ep)
        for ec in (extra_context_paths or []):
            _add_path(discovered_ctx, ec)
        for es in (extra_strip_suffixes or []):
            s = (es or "").strip()
            if s:
                discovered_suf.add(s if s.startswith(".") else f".{s}")

        # 1. 扫描后端 Spring context-path (application*.yml / .properties)
        if project_root and os.path.isdir(project_root):
            ignore_dirs = {"node_modules", "dist", "target", "build", ".git", ".codegraph"}
            for root, dirs, files in os.walk(project_root):
                dirs[:] = [d for d in dirs if d not in ignore_dirs]
                for fname in files:
                    fl = fname.lower()
                    if fl.startswith(("application", "bootstrap")) and fl.endswith((".yml", ".yaml", ".properties")):
                        try:
                            with open(os.path.join(root, fname), "r", encoding="utf-8", errors="ignore") as f:
                                txt = f.read(16384)
                            for m in re.finditer(r"context-path\s*[:=]\s*['\"]?(/[^\s'\"]+)", txt):
                                _add_path(discovered_ctx, m.group(1))
                        except Exception:
                            pass

        # 2. 扫描前端代理前缀 (vue.config.js / vite.config.ts / vite.config.js)
        for base_dir in filter(None, {project_root, client_root}):
            for cfg in ("vue.config.js", "vue.config.ts", "vite.config.js", "vite.config.ts"):
                cpath = os.path.join(base_dir, cfg)
                if not os.path.isfile(cpath):
                    continue
                try:
                    with open(cpath, "r", encoding="utf-8", errors="ignore") as f:
                        txt = f.read(24576)
                    for m in re.finditer(r"['\"](/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)?)['\"]\s*:\s*\{[^}]{0,240}?target\s*:", txt, re.DOTALL):
                        _add_path(discovered_pfx, m.group(1))
                except Exception:
                    pass

        norm.prefixes = sorted(discovered_pfx, key=len, reverse=True)
        norm.context_paths = sorted(discovered_ctx, key=len, reverse=True)
        norm.strip_suffixes = sorted(discovered_suf, key=len, reverse=True)
        return norm

    @staticmethod
    def _normalize_path_params(path: str) -> str:
        """将 /users/${id}、/users/{userId}、/users/:id 统一规范化为 /users/{param}"""
        path = re.sub(r'\$\{[^}]+\}', '{param}', path)
        path = re.sub(r'\{[^}]+\}', '{param}', path)
        path = re.sub(r'/:([A-Za-z_]\w*)', '/{param}', path)
        return path

    @staticmethod
    def _clean_path(raw_path: str) -> str:
        # 去掉 query string
        p = raw_path.split("?", 1)[0].strip()
        if not p:
            return "/"
        p = "/" + p.strip("/")
        return p

    def generate_candidate_paths(self, raw_path: str) -> List[str]:
        if not raw_path or not raw_path.strip():
            return []

        cleaned = self._clean_path(raw_path)
        param_norm = self._normalize_path_params(cleaned)
        candidates: Set[str] = {cleaned, param_norm}

        # 1. 尝试去除已有的网关前缀或上下文前缀
        for p in self.prefixes + self.context_paths:
            for base in list(candidates):
                if base.startswith(p + "/"):
                    stripped = base[len(p):]
                    if not stripped.startswith("/"):
                        stripped = "/" + stripped
                    candidates.add(stripped)
                elif base == p:
                    candidates.add("/")

        # 2. 尝试添加常用上下文前缀 (仅对非根路径)
        for p in self.context_paths:
            for base in list(candidates):
                if base != "/":
                    candidates.add(f"{p}{base}")

        # 3. 处理 .do, .action 及项目方言配置的自定义扩展名
        extended_candidates = set(candidates)
        for c in candidates:
            if c == "/":
                continue
            stripped_any = False
            for suf in self.strip_suffixes:
                if suf and c.endswith(suf) and len(c) > len(suf):
                    extended_candidates.add(c[:-len(suf)])
                    stripped_any = True
            if not stripped_any:
                extended_candidates.add(f"{c}.do")

        return sorted(extended_candidates, key=len, reverse=True)

    @staticmethod
    def _segments(path: str) -> List[str]:
        return [s for s in path.strip("/").lower().split("/") if s]

    def find_best_route_match(self, raw_path: str, http_method: str, registered_routes: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """
        在后端已知 Route 节点列表中寻找最佳匹配
        """
        candidates = self.generate_candidate_paths(raw_path)
        if not candidates:
            return None
        http_method = (http_method or "GET").upper()

        # 预归一化注册路由
        norm_routes = []
        for r in registered_routes:
            r_raw = r.get("path", "")
            if not r_raw:
                continue
            r_clean = self._normalize_path_params(self._clean_path(r_raw))
            norm_routes.append((r, r.get("method", "").upper(), r_clean))

        cand_lower = [c.lower() for c in candidates]

        # 1. 精确匹配 (Method + Path)
        for r, r_method, r_clean in norm_routes:
            if r_method == http_method and r_clean.lower() in cand_lower:
                return r

        # 2. 忽略 Method 的精确 Path 匹配
        for r, _, r_clean in norm_routes:
            if r_clean.lower() in cand_lower:
                return r

        # 3. 段边界后缀匹配 (优先同 HTTP 方法；要求至少 2 段且避免仅靠通用模块段如 tableList/save 跨控制器串台)
        def _is_safe_suffix_overlap(overlap_segs: List[str], full_cand: List[str], full_route: List[str]) -> bool:
            if len(overlap_segs) < 2:
                return False
            # 若两侧都有更长前缀且重叠仅 2 段且首段属于高频通用段 (如 tableList/save)，拒绝跨模块误配
            if len(overlap_segs) == 2 and (len(full_cand) > 2 or len(full_route) > 2):
                if overlap_segs[0] in self.GENERIC_TAIL_SEGMENTS:
                    return False
            return True

        for require_method in (True, False):
            for cand in candidates:
                cand_segs = self._segments(cand)
                if len(cand_segs) < 2:
                    continue
                for r, r_method, r_clean in norm_routes:
                    if require_method and r_method not in (http_method, "ANY", "ALL", ""):
                        continue
                    r_segs = self._segments(r_clean)
                    if len(r_segs) < 2:
                        continue
                    # 仅当完整段序列为另一方的尾部后缀时才匹配 (防止 /a/save 误匹配 /save 或 "/")
                    if len(cand_segs) >= len(r_segs) and cand_segs[-len(r_segs):] == r_segs:
                        if _is_safe_suffix_overlap(r_segs, cand_segs, r_segs):
                            return r
                    if len(r_segs) > len(cand_segs) and r_segs[-len(cand_segs):] == cand_segs:
                        if _is_safe_suffix_overlap(cand_segs, cand_segs, r_segs):
                            return r

        return None
