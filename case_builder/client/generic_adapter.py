import os
import re
from typing import Any, Dict, List, Optional, Tuple
from .base import IClientAdapter, ClientEntry, UIRules, NetworkCall
from . import js_ast


class GenericClientAdapter(IClientAdapter):
    """
    通用前端/客户端兜底适配器
    用于未针对特定框架编写专用插件时，基于常规页面文件、ES 导入线索与网络请求特征进行扫描
    """

    PAGE_EXTS = (".vue", ".tsx", ".jsx", ".ts", ".js", ".html")
    MAX_SNIPPET_CHARS = 4000
    _JS_TS_EXTS = (".tsx", ".ts", ".jsx", ".js", ".mjs", ".cjs")
    _RESOLVE_EXTS = ("", ".tsx", ".ts", ".jsx", ".js", ".vue", ".svelte", "/index.tsx", "/index.ts", "/index.jsx", "/index.js")
    _STYLE_ASSET_EXTS = (".css", ".scss", ".less", ".sass", ".json", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp")

    def __init__(self, dialect_profile: Optional[Any] = None):
        self.dialect_profile = dialect_profile

    def with_dialect_profile(self, dialect_profile: Optional[Any]) -> "IClientAdapter":
        return type(self)(dialect_profile=dialect_profile)

    @classmethod
    def _resolve_import_path(cls, client_root: str, component_path: str, mod_path: str) -> Optional[str]:
        if not mod_path:
            return None
        norm_mod = mod_path.strip()
        if norm_mod.startswith("@/"):
            base_dir = os.path.join(client_root, "src")
            rel_target = norm_mod[2:]
        elif norm_mod.startswith(("./", "../")):
            comp_dir = os.path.dirname(os.path.join(client_root, component_path))
            base_dir = comp_dir
            rel_target = norm_mod
        else:
            return None

        raw_abs = os.path.normpath(os.path.join(base_dir, rel_target))
        client_abs = os.path.abspath(client_root)
        if not os.path.abspath(raw_abs).startswith(client_abs):
            return None

        for ext in cls._RESOLVE_EXTS:
            cand = raw_abs + ext
            if os.path.isfile(cand):
                rel = os.path.relpath(cand, client_abs).replace("\\", "/")
                if rel.lower().endswith(cls._STYLE_ASSET_EXTS):
                    return None
                return rel
        return None

    @classmethod
    def _resolve_local_imports(
        cls, client_root: str, component_path: str, text: str
    ) -> Tuple[List[str], Dict[str, List[str]]]:
        """复用 js_ast 提取本地导入的子组件与 API 模块线索（零框架特化正则）。"""
        if not component_path.lower().endswith(cls._JS_TS_EXTS):
            return [], {}
        try:
            imp_info = js_ast.extract_es_imports_ast(
                text, is_tsx=component_path.lower().endswith((".tsx", ".jsx"))
            )
        except Exception:
            return [], {}

        mod_symbols: Dict[str, List[str]] = {}
        for mod_path, pairs in (imp_info.get("named") or []):
            syms = mod_symbols.setdefault(mod_path, [])
            for orig, alias in pairs:
                name = orig or alias
                if name and name not in syms:
                    syms.append(name)
        for ident, mod_path in (imp_info.get("default_or_ns") or []):
            syms = mod_symbols.setdefault(mod_path, [])
            if ident and ident not in syms:
                syms.append(ident)
        for mod_path in (imp_info.get("dynamic") or []):
            mod_symbols.setdefault(mod_path, [])

        component_imports: List[str] = []
        api_imports: Dict[str, List[str]] = {}
        seen_comps = set()

        for mod_path, syms in mod_symbols.items():
            rel = cls._resolve_import_path(client_root, component_path, mod_path)
            if not rel or rel == component_path.replace("\\", "/"):
                continue
            low = rel.lower()
            if ".test." in low or ".spec." in low:
                continue
            is_api_mod = (
                any(seg in low for seg in ("/api/", "/apis/", "/service/", "/services/", "/ipc/"))
                or any(tok in os.path.basename(low) for tok in ("api", "client", "ipc", "request"))
            )
            if is_api_mod:
                if len(api_imports) < 10:
                    api_imports[rel] = list(syms[:12])
            elif rel not in seen_comps and len(component_imports) < 12:
                seen_comps.add(rel)
                component_imports.append(rel)

        return component_imports, api_imports

    def discover_entries(self, client_root: str) -> List[ClientEntry]:
        entries: List[ClientEntry] = []
        src_dir = os.path.join(client_root, "src")
        scan_root = src_dir if os.path.isdir(src_dir) else client_root
        for root, dirs, files in os.walk(scan_root):
            dirs[:] = [d for d in dirs if d not in ("node_modules", "dist", ".git", ".codegraph")]
            for f in files:
                if f.endswith(self.PAGE_EXTS) and any(k in root.lower() for k in ("views", "pages", "screens")):
                    full = os.path.join(root, f)
                    rel = os.path.relpath(full, client_root).replace("\\", "/")
                    name = os.path.basename(root) if f.startswith("index.") else os.path.splitext(f)[0]
                    entries.append(ClientEntry(
                        entry_id=f"generic_{rel}",
                        entry_title=name,
                        route_path=f"/{name}",
                        component_path=rel,
                        module="generic"
                    ))
        return entries

    def extract_ui_rules(self, client_root: str, component_path: str) -> UIRules:
        rules = UIRules()
        full = os.path.join(client_root, component_path)
        if not os.path.isfile(full):
            return rules
        with open(full, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
        for _ in re.finditer(r'\brequired\s*[:=]\s*true\b', text):
            rules.validation_rules.append(f"[{os.path.basename(component_path)}] 存在必填约束 (required=true)")
        component_imports, _ = self._resolve_local_imports(client_root, component_path, text)
        rules.aggregated_components = component_imports

        out_lines: List[str] = []
        total_chars = 0
        truncated = False
        for idx, line in enumerate(text.splitlines(), 1):
            numbered = f"{idx}: {line}"
            if total_chars + len(numbered) + 1 > self.MAX_SNIPPET_CHARS:
                truncated = True
                break
            out_lines.append(numbered)
            total_chars += len(numbered) + 1
        snippet = "\n".join(out_lines)
        if truncated:
            snippet += "\n// ... (已截断，可按证据地图符号行号定向补读)"
        rules.raw_snippets.append(f"### 源码片段 ({os.path.basename(component_path)})\n```\n{snippet}\n```")
        return rules

    def extract_network_calls(self, client_root: str, component_path: str) -> List[NetworkCall]:
        calls: List[NetworkCall] = []
        full = os.path.join(client_root, component_path)
        if not os.path.isfile(full):
            return calls
        with open(full, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
        for m in re.finditer(r'(?:(fetch)|axios\.(get|post|put|delete|patch))\s*\(\s*[\'"`]([^\'"`]+)[\'"`]', text, re.IGNORECASE):
            method = "GET" if m.group(1) else m.group(2).upper()
            calls.append(NetworkCall(method=method, path=m.group(3), callee_name="http_call", api_file=component_path))
        return calls

    def extract_network_calls_with_unresolved(
        self, client_root: str, component_path: str
    ) -> Tuple[List[NetworkCall], Dict[str, List[str]]]:
        calls = self.extract_network_calls(client_root, component_path)
        full = os.path.join(client_root, component_path)
        if not os.path.isfile(full):
            return calls, {}
        with open(full, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
        _, api_imports = self._resolve_local_imports(client_root, component_path, text)
        return calls, api_imports
