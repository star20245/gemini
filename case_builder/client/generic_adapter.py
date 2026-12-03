"""Generic framework-agnostic client adapter backed by Tree-sitter AST and RepoIndex."""
from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional, Tuple

from ..repo_index import RepoIndex
from ..utils import render_numbered_lines
from . import js_ast
from .base import ClientEntry, IClientAdapter, NetworkCall, SourceBlockSpec, UIRules


class GenericClientAdapter(IClientAdapter):
    PAGE_EXTS = (".vue", ".tsx", ".jsx", ".ts", ".js", ".html")
    MAX_SNIPPET_CHARS = 4000
    _JS_TS_EXTS = (".tsx", ".ts", ".jsx", ".js", ".mjs", ".cjs")
    _RESOLVE_EXTS = ("", ".tsx", ".ts", ".jsx", ".js", ".vue", ".svelte", "/index.tsx", "/index.ts", "/index.jsx", "/index.js")
    _STYLE_EXTS = (".css", ".scss", ".less", ".sass", ".json", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp")

    def __init__(self, dialect_profile: Optional[Any] = None, repo_index: Optional[RepoIndex] = None):
        self.dialect_profile = dialect_profile
        self._injected_index = repo_index

    def with_dialect_profile(self, dialect_profile: Optional[Any]) -> "IClientAdapter":
        return type(self)(dialect_profile=dialect_profile, repo_index=self._injected_index)

    def with_repo_index(self, repo_index: Optional[RepoIndex]) -> "IClientAdapter":
        return type(self)(dialect_profile=self.dialect_profile, repo_index=repo_index)

    def _read(self, full_path: str) -> str:
        if self._injected_index is not None:
            txt = self._injected_index.read_text(full_path)
            if txt is not None:
                return txt
        try:
            with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
                return f.read()
        except OSError:
            return ""

    @classmethod
    def _resolve_import_path(cls, client_root: str, component_path: str, mod_path: str) -> Optional[str]:
        if not mod_path:
            return None
        norm_mod = mod_path.strip()
        if norm_mod.startswith("@/"):
            base_dir, rel_target = os.path.join(client_root, "src"), norm_mod[2:]
        elif norm_mod.startswith(("./", "../")):
            base_dir, rel_target = os.path.dirname(os.path.join(client_root, component_path)), norm_mod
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
                return None if rel.lower().endswith(cls._STYLE_EXTS) else rel
        return None

    @classmethod
    def _resolve_local_imports(cls, client_root: str, component_path: str, text: str) -> Tuple[List[str], Dict[str, List[str]]]:
        if not component_path.lower().endswith(cls._JS_TS_EXTS):
            return [], {}
        try:
            imp_info = js_ast.extract_es_imports_ast(text, is_tsx=component_path.lower().endswith((".tsx", ".jsx")))
        except Exception:
            return [], {}
        mod_symbols: Dict[str, List[str]] = {}
        for mod_path, pairs in imp_info.get("named") or []:
            syms = mod_symbols.setdefault(mod_path, [])
            for orig, alias in pairs:
                if (orig or alias) and (orig or alias) not in syms:
                    syms.append(orig or alias)
        for ident, mod_path in imp_info.get("default_or_ns") or []:
            syms = mod_symbols.setdefault(mod_path, [])
            if ident and ident not in syms:
                syms.append(ident)
        for mod_path in imp_info.get("dynamic") or []:
            mod_symbols.setdefault(mod_path, [])

        components, apis = [], {}
        for mod_path, syms in mod_symbols.items():
            rel = cls._resolve_import_path(client_root, component_path, mod_path)
            if not rel or rel == component_path.replace("\\", "/") or ".test." in rel.lower() or ".spec." in rel.lower():
                continue
            low = rel.lower()
            is_api = any(s in low for s in ("/api/", "/apis/", "/service/", "/services/", "/ipc/")) or any(
                t in os.path.basename(low) for t in ("api", "client", "ipc", "request")
            )
            if is_api:
                if len(apis) < 10:
                    apis[rel] = list(syms[:12])
            elif rel not in components and len(components) < 12:
                components.append(rel)
        return components, apis

    def discover_entries(self, client_root: str) -> List[ClientEntry]:
        idx = self._injected_index if (self._injected_index and os.path.abspath(self._injected_index.root) == os.path.abspath(client_root)) else RepoIndex(client_root)
        subdir = "src" if os.path.isdir(os.path.join(client_root, "src")) else None
        entries: List[ClientEntry] = []
        for item in idx.all_files(subdir=subdir, exts=self.PAGE_EXTS):
            if any(k in os.path.dirname(item.rel_path).lower() for k in ("views", "pages", "screens")):
                fname = os.path.basename(item.rel_path)
                name = os.path.basename(os.path.dirname(item.abs_path)) if fname.startswith("index.") else os.path.splitext(fname)[0]
                entries.append(ClientEntry(
                    entry_id=f"generic_{item.rel_path}", entry_title=name,
                    route_path=f"/{name}", component_path=item.rel_path, module="generic",
                ))
        return entries

    def extract_ui_rules(self, client_root: str, component_path: str) -> UIRules:
        rules = UIRules()
        full = os.path.join(client_root, component_path)
        if not os.path.isfile(full):
            return rules
        text = self._read(full)
        for _ in re.finditer(r"\brequired\s*[:=]\s*true\b", text):
            rules.validation_rules.append(f"[{os.path.basename(component_path)}] 存在必填约束 (required=true)")
        rules.aggregated_components, _ = self._resolve_local_imports(client_root, component_path, text)
        lines = text.splitlines()
        snippet, actual_end, truncated = render_numbered_lines(
            lines, start_line=1, char_budget=self.MAX_SNIPPET_CHARS,
            truncation_hint="// ... (已截断，可按证据地图符号行号定向补读)",
        )
        rules.raw_snippets.append(f"### 源码片段 ({os.path.basename(component_path)})\n```\n{snippet}\n```")
        if lines:
            rules.source_blocks.append(SourceBlockSpec(rel_path=component_path.replace("\\", "/"), title="源码片段", start_line=1, end_line=actual_end, truncated=truncated))
        return rules

    def extract_network_calls(self, client_root: str, component_path: str) -> List[NetworkCall]:
        full = os.path.join(client_root, component_path)
        if not os.path.isfile(full):
            return []
        text = self._read(full)
        if component_path.lower().endswith(self._JS_TS_EXTS):
            return [NetworkCall(method=m, path=u, callee_name=tag, api_file=component_path) for m, u, tag in js_ast.extract_inline_http_calls_ast(text)]
        return [
            NetworkCall(method="GET" if m.group(1) else m.group(2).upper(), path=m.group(3), callee_name="http_call", api_file=component_path)
            for m in re.finditer(r'(?:(fetch)|axios\.(get|post|put|delete|patch))\s*\(\s*[\'"`]([^\'"`]+)[\'"`]', text, re.I)
        ]

    def extract_network_calls_with_unresolved(self, client_root: str, component_path: str) -> Tuple[List[NetworkCall], Dict[str, List[str]]]:
        full = os.path.join(client_root, component_path)
        if not os.path.isfile(full):
            return [], {}
        text = self._read(full)
        _, apis = self._resolve_local_imports(client_root, component_path, text)
        return self.extract_network_calls(client_root, component_path), apis
