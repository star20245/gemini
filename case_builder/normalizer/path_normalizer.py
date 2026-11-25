import re
from typing import List, Dict, Any, Optional, Set


class PathNormalizer:
    """
    通用网络路径归一化器
    抹平客户端请求、网关反向代理 (vue proxy) 以及后端 Spring ContextPath / Controller 路由之间的差异
    """

    def __init__(self, global_prefixes: Optional[List[str]] = None, context_paths: Optional[List[str]] = None):
        self.prefixes = global_prefixes or [
            "/api/v1", "/api/v2", "/api", "/prod-api", "/dev-api", "/gateway", "/service"
        ]
        self.context_paths = context_paths or [
            "/demo_new-facade", "/bw-config-manage-facade", "/facade", "/backend"
        ]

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

        # 3. 处理 .do, .action 等传统 Java Web 扩展名
        extended_candidates = set(candidates)
        for c in candidates:
            if c == "/":
                continue
            if c.endswith(".do"):
                extended_candidates.add(c[:-3])
            elif c.endswith(".action"):
                extended_candidates.add(c[:-7])
            else:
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

        # 3. 段边界后缀匹配 (必须至少包含 2 个路径段且绝不匹配空路径或根路径 "/")
        for cand in candidates:
            cand_segs = self._segments(cand)
            if len(cand_segs) < 2:
                continue
            for r, r_method, r_clean in norm_routes:
                r_segs = self._segments(r_clean)
                if len(r_segs) < 2:
                    continue
                # 仅当完整段序列为另一方的尾部后缀时才匹配 (防止 /a/save 误匹配 /save 或 "/")
                if len(cand_segs) >= len(r_segs) and cand_segs[-len(r_segs):] == r_segs:
                    return r
                if len(r_segs) > len(cand_segs) and r_segs[-len(cand_segs):] == cand_segs:
                    return r

        return None
