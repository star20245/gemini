"""Generic framework-agnostic client adapter backed by Tree-sitter AST and RepoIndex."""
from __future__ import annotations

import json
import os
import re
import threading
from typing import Any, Dict, List, Optional, Set, Tuple

from ..utils import is_path_within, render_numbered_lines
from ..workspace.repo_index import RepoIndex
from . import js_ast, ui_markup
from .models import ClientEntry, IClientAdapter, NetworkCall, SourceBlockSpec, UIActionSpec, UIRules

_JSONC_TOKEN_RE = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*[\s\S]*?\*/')
_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")


class GenericClientAdapter(IClientAdapter):
    PAGE_EXTS = (".vue", ".tsx", ".jsx", ".ts", ".js", ".svelte", ".astro", ".html")
    MAX_SNIPPET_CHARS = 4000
    _PAGE_ROOT_DIRS = frozenset({"views", "pages", "screens"})
    _EXCLUDED_SUBDIRS = frozenset({"components", "hooks", "utils", "__tests__", "__mocks__"})
    _SCRIPT_CAPABLE_EXTS = (".tsx", ".ts", ".jsx", ".js", ".mjs", ".cjs", ".vue", ".svelte", ".astro")
    _RESOLVE_EXTS = ("", ".tsx", ".ts", ".jsx", ".js", ".vue", ".svelte", ".astro", "/index.tsx", "/index.ts", "/index.jsx", "/index.js")
    _STYLE_EXTS = (".css", ".scss", ".less", ".sass", ".json", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp")

    def __init__(self, dialect_profile: Optional[Any] = None, repo_index: Optional[RepoIndex] = None):
        self.dialect_profile = dialect_profile
        self._injected_index = repo_index
        self._alias_lock = threading.Lock()
        self._ts_alias_cache: Dict[str, Tuple[str, int, str, List[Tuple[str, List[str]]]]] = {}

    def with_dialect_profile(self, dialect_profile: Optional[Any]) -> "IClientAdapter":
        return type(self)(dialect_profile=dialect_profile, repo_index=self._injected_index)

    def with_repo_index(self, repo_index: Optional[Any]) -> "IClientAdapter":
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

    @staticmethod
    def _strip_jsonc(raw: str) -> str:
        no_comments = _JSONC_TOKEN_RE.sub(lambda m: m.group(0) if m.group(0).startswith('"') else "", raw)
        return _TRAILING_COMMA_RE.sub(r"\1", no_comments)

    @classmethod
    def _load_ts_path_aliases(
        cls,
        client_root: str,
        cache: Optional[Dict[str, Tuple[str, int, str, List[Tuple[str, List[str]]]]]] = None,
        lock: Optional[threading.Lock] = None,
    ) -> Tuple[str, List[Tuple[str, List[str]]]]:
        client_abs = os.path.abspath(client_root)
        cfg_path = ""
        mtime_ns = 0
        for name in ("tsconfig.json", "jsconfig.json"):
            cand = os.path.join(client_abs, name)
            if os.path.isfile(cand):
                try:
                    mtime_ns = os.stat(cand).st_mtime_ns
                except OSError:
                    mtime_ns = 0
                cfg_path = cand
                break
        if cache is not None:
            if lock is not None:
                with lock:
                    cached = cache.get(client_abs)
            else:
                cached = cache.get(client_abs)
            if cached is not None:
                c_path, c_mtime, c_base, c_aliases = cached
                if c_path == cfg_path and c_mtime == mtime_ns:
                    return c_base, c_aliases
        base_url = "."
        aliases: List[Tuple[str, List[str]]] = []
        if cfg_path:
            try:
                with open(cfg_path, "r", encoding="utf-8", errors="ignore") as f:
                    raw = f.read()
                data = json.loads(cls._strip_jsonc(raw))
                co = data.get("compilerOptions") if isinstance(data, dict) else None
                if isinstance(co, dict):
                    if isinstance(co.get("baseUrl"), str) and co["baseUrl"].strip():
                        base_url = co["baseUrl"].strip()
                    paths = co.get("paths")
                    if isinstance(paths, dict):
                        for pat, targets in paths.items():
                            if isinstance(pat, str) and isinstance(targets, list):
                                clean_tgts = [t.strip() for t in targets if isinstance(t, str) and t.strip()]
                                if clean_tgts:
                                    aliases.append((pat.strip(), clean_tgts))
            except Exception:
                pass
        if cache is not None:
            if lock is not None:
                with lock:
                    cache[client_abs] = (cfg_path, mtime_ns, base_url, aliases)
            else:
                cache[client_abs] = (cfg_path, mtime_ns, base_url, aliases)
        return base_url, aliases

    @classmethod
    def _resolve_import_path(
        cls,
        client_root: str,
        component_path: str,
        mod_path: str,
        *,
        alias_cache: Optional[Dict[str, Tuple[str, int, str, List[Tuple[str, List[str]]]]]] = None,
        alias_lock: Optional[threading.Lock] = None,
    ) -> Optional[str]:
        if not mod_path:
            return None
        norm_mod = mod_path.strip()
        client_abs = os.path.abspath(client_root)
        candidate_bases: List[str] = []

        if norm_mod.startswith(("./", "../")):
            base_dir = os.path.dirname(os.path.join(client_abs, component_path))
            candidate_bases.append(os.path.normpath(os.path.join(base_dir, norm_mod)))
        else:
            base_url, aliases = cls._load_ts_path_aliases(client_abs, cache=alias_cache, lock=alias_lock)
            alias_root = os.path.normpath(os.path.join(client_abs, base_url))
            for pat, targets in aliases:
                if "*" in pat:
                    prefix, suffix = pat.split("*", 1)
                    if (
                        len(norm_mod) >= len(prefix) + len(suffix)
                        and norm_mod.startswith(prefix)
                        and (not suffix or norm_mod.endswith(suffix))
                    ):
                        mid = norm_mod[len(prefix): len(norm_mod) - len(suffix) if suffix else None]
                        for tgt in targets:
                            mapped = tgt.replace("*", mid, 1)
                            candidate_bases.append(os.path.normpath(os.path.join(alias_root, mapped)))
                elif norm_mod == pat:
                    for tgt in targets:
                        candidate_bases.append(os.path.normpath(os.path.join(alias_root, tgt)))
            if norm_mod.startswith("@/"):
                candidate_bases.append(os.path.normpath(os.path.join(client_abs, "src", norm_mod[2:])))

        for raw_abs in candidate_bases:
            if not is_path_within(client_abs, raw_abs):
                continue
            for ext in cls._RESOLVE_EXTS:
                cand = raw_abs + ext
                if os.path.isfile(cand) and is_path_within(client_abs, cand):
                    rel = os.path.relpath(cand, client_abs).replace("\\", "/")
                    return None if rel.lower().endswith(cls._STYLE_EXTS) else rel
        return None

    @classmethod
    def _resolve_local_imports(
        cls,
        client_root: str,
        component_path: str,
        text: str,
        *,
        alias_cache: Optional[Dict[str, Tuple[str, int, str, List[Tuple[str, List[str]]]]]] = None,
        alias_lock: Optional[threading.Lock] = None,
    ) -> Tuple[List[str], Dict[str, List[str]]]:
        if not component_path.lower().endswith(cls._SCRIPT_CAPABLE_EXTS):
            return [], {}
        script_text = js_ast.extract_sfc_script_text(text, component_path)
        is_tsx = component_path.lower().endswith((".tsx", ".jsx"))
        try:
            imp_info = js_ast.extract_es_imports_ast(script_text, is_tsx=is_tsx)
            active_idents = js_ast.extract_non_import_identifiers_ast(script_text, is_tsx=is_tsx)
        except Exception:
            return [], {}
        if component_path.lower().endswith((".vue", ".svelte", ".astro")):
            markup_only = ui_markup.strip_html_comments(re.sub(r"<script[^>]*>[\s\S]*?</script>", "", text, flags=re.I))
            for tok in re.findall(r"[A-Za-z_$][\w$-]*", markup_only):
                active_idents.add(tok)
                if "-" in tok:
                    parts = [p for p in tok.split("-") if p]
                    if parts:
                        active_idents.add("".join(p[:1].upper() + p[1:] for p in parts))
                        active_idents.add(parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:]))
        mod_symbols: Dict[str, List[str]] = {}
        for mod_path, pairs in imp_info.get("named") or []:
            kept: List[str] = []
            for orig, alias in pairs:
                local_name = alias or orig
                if active_idents and local_name and local_name not in active_idents:
                    continue
                sym = orig or alias
                if sym and sym not in kept:
                    kept.append(sym)
            if kept:
                syms = mod_symbols.setdefault(mod_path, [])
                for sym in kept:
                    if sym not in syms:
                        syms.append(sym)
        for ident, mod_path in imp_info.get("default_or_ns") or []:
            if active_idents and ident and ident not in active_idents:
                continue
            syms = mod_symbols.setdefault(mod_path, [])
            if ident and ident not in syms:
                syms.append(ident)
        for mod_path in imp_info.get("dynamic") or []:
            mod_symbols.setdefault(mod_path, [])

        components, apis = [], {}
        norm_self = component_path.replace("\\", "/")
        for mod_path, syms in mod_symbols.items():
            rel = cls._resolve_import_path(client_root, component_path, mod_path, alias_cache=alias_cache, alias_lock=alias_lock)
            if not rel or rel == norm_self or ".test." in rel.lower() or ".spec." in rel.lower():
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

    def _get_routing_hints(self) -> Tuple[List[str], List[str]]:
        rd = getattr(self.dialect_profile, "routing", None) if self.dialect_profile else None
        if not rd:
            return [], []
        return (
            list(getattr(rd, "api_prefix_var_names", None) or []),
            list(getattr(rd, "ignore_unmatched_prefixes", None) or []),
        )

    def discover_entries(self, client_root: str) -> List[ClientEntry]:
        idx = self._injected_index if (self._injected_index and os.path.abspath(self._injected_index.root) == os.path.abspath(client_root)) else RepoIndex(client_root)
        subdir = "src" if os.path.isdir(os.path.join(client_root, "src")) else None
        entries: List[ClientEntry] = []
        seen_routes: Set[str] = set()
        for item in idx.all_files(subdir=subdir, exts=self.PAGE_EXTS):
            rel_norm = item.rel_path.replace("\\", "/")
            segs = rel_norm.split("/")
            low_segs = [s.lower() for s in segs]
            anchor_idx = next((i for i, s in enumerate(low_segs[:-1]) if s in self._PAGE_ROOT_DIRS), -1)
            if anchor_idx < 0:
                continue
            sub_dirs = low_segs[anchor_idx + 1:-1]
            if any(sd in self._EXCLUDED_SUBDIRS for sd in sub_dirs):
                continue
            rel_segs = list(segs[anchor_idx + 1:])
            stem = os.path.splitext(rel_segs[-1])[0]
            if stem.lower() == "index" and len(rel_segs) > 1:
                route_segs = rel_segs[:-1]
                title = route_segs[-1]
            else:
                route_segs = [*rel_segs[:-1], stem]
                title = os.path.basename(os.path.dirname(item.abs_path)) if stem.lower() == "index" else stem
            route_path = "/" + "/".join(route_segs)
            if route_path in seen_routes:
                route_path = "/" + os.path.splitext(rel_norm)[0]
            seen_routes.add(route_path)
            entries.append(ClientEntry(
                entry_id=f"generic_{rel_norm}", entry_title=title,
                route_path=route_path, component_path=rel_norm, module="generic",
            ))
        return entries

    def extract_ui_rules(self, client_root: str, component_path: str) -> UIRules:
        rules = UIRules()
        full = os.path.join(client_root, component_path)
        if not os.path.isfile(full):
            return rules
        text = self._read(full)
        if re.search(r"\brequired\s*[:=]\s*true\b", text):
            rules.validation_rules.append(f"[{os.path.basename(component_path)}] 存在必填约束 (required=true)")
        rules.aggregated_components, _ = self._resolve_local_imports(
            client_root, component_path, text, alias_cache=self._ts_alias_cache, alias_lock=self._alias_lock
        )
        norm_comp = component_path.replace("\\", "/")
        perm_dirs = list(getattr(getattr(self.dialect_profile, "ui_extraction", None), "permission_directives", None) or [])
        for rel_src in [norm_comp, *rules.aggregated_components[:6]]:
            src_full = os.path.join(client_root, rel_src)
            src_txt = text if rel_src == norm_comp else (self._read(src_full) if os.path.isfile(src_full) else "")
            if not src_txt:
                continue
            low_rel = rel_src.lower()
            if low_rel.endswith((".tsx", ".jsx")):
                for act in js_ast.extract_jsx_actions_ast(src_txt, rel_path=rel_src):
                    rules.actions.append(UIActionSpec(**act, origin="local", status="active"))
            elif low_rel.endswith((".vue", ".svelte", ".astro", ".html")):
                rules.actions.extend(ui_markup.extract_markup_actions(
                    src_txt, rel_path=rel_src, line_offset=1, permission_directives=perm_dirs, origin="local",
                ))
        lines = text.splitlines()
        snippet, actual_end, truncated = render_numbered_lines(
            lines, start_line=1, char_budget=self.MAX_SNIPPET_CHARS,
            truncation_hint="// ... (已截断，可按证据地图符号行号定向补读)",
        )
        rendered = f"### 源码片段 ({os.path.basename(component_path)})\n```\n{snippet}\n```"
        rules.raw_snippets.append(rendered)
        if lines:
            rules.source_blocks.append(SourceBlockSpec(
                rel_path=component_path.replace("\\", "/"),
                title="源码片段",
                start_line=1,
                end_line=actual_end,
                truncated=truncated,
                rendered_snippet=rendered,
            ))
        return rules

    _GENERIC_OUTLINE_SKIP = frozenset({"if", "for", "while", "switch", "catch", "else", "return", "try", "finally", "constructor"})
    _GENERIC_FUNC_RE = re.compile(
        r"""^\s*(?:(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]{2,})\s*\(|"""
        r"""(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]{2,})\s*=\s*(?:async\s*)?\([^)]*\)\s*=>)"""
    )

    def extract_component_outline(self, client_root: str, rel_path: str) -> str:
        full = os.path.join(client_root, rel_path)
        text = self._read(full) if os.path.isfile(full) else ""
        if not text:
            return ""
        funcs: List[str] = []
        seen: Set[str] = set()
        for ln, raw in enumerate(text.splitlines(), 1):
            st = raw.strip()
            if not st or st.startswith(("//", "/*", "*")):
                continue
            if mm := self._GENERIC_FUNC_RE.match(raw):
                name = mm.group(1) or mm.group(2) or ""
                if name and name not in self._GENERIC_OUTLINE_SKIP and name not in seen:
                    seen.add(name)
                    funcs.append(f"{name}(L{ln})")
                    if len(funcs) >= 18:
                        break
        return ("函数: " + ", ".join(funcs)) if funcs else ""

    def extract_network_calls(self, client_root: str, component_path: str) -> List[NetworkCall]:
        return self.extract_network_calls_with_unresolved(client_root, component_path)[0]

    def extract_network_calls_with_unresolved(self, client_root: str, component_path: str) -> Tuple[List[NetworkCall], Dict[str, List[str]]]:
        full = os.path.join(client_root, component_path)
        if not os.path.isfile(full):
            return [], {}
        prefix_vars, ignored_pfxs = self._get_routing_hints()
        entry_text = self._read(full)
        components, _ = self._resolve_local_imports(
            client_root, component_path, entry_text, alias_cache=self._ts_alias_cache, alias_lock=self._alias_lock
        )

        calls: List[NetworkCall] = []
        unresolved: Dict[str, List[str]] = {}
        seen_files: Set[str] = set()

        for cur_rel in [component_path.replace("\\", "/"), *components]:
            if not cur_rel or cur_rel in seen_files:
                continue
            seen_files.add(cur_rel)
            cur_full = os.path.join(client_root, cur_rel)
            if not os.path.isfile(cur_full):
                continue
            text = entry_text if cur_rel == component_path.replace("\\", "/") else self._read(cur_full)
            script_text = js_ast.extract_sfc_script_text(text, cur_rel)
            if cur_rel.lower().endswith(self._SCRIPT_CAPABLE_EXTS):
                consts = js_ast.extract_js_string_constants_ast(script_text, extra_prefix_vars=prefix_vars)
                for m, u, tag in js_ast.extract_inline_http_calls_ast(script_text, consts):
                    calls.append(NetworkCall(method=m, path=u, callee_name=tag, api_file=cur_rel))
            else:
                for m in re.finditer(r'(?:(fetch)|axios\.(get|post|put|delete|patch))\s*\(\s*[\'"`]([^\'"`]+)[\'"`]', text, re.I):
                    calls.append(NetworkCall(method="GET" if m.group(1) else m.group(2).upper(), path=m.group(3), callee_name="http_call", api_file=cur_rel))

            _, apis = self._resolve_local_imports(
                client_root, cur_rel, text, alias_cache=self._ts_alias_cache, alias_lock=self._alias_lock
            )
            for api_rel, syms in apis.items():
                api_full = os.path.join(client_root, api_rel)
                if not os.path.isfile(api_full):
                    continue
                api_content = self._read(api_full)
                member_calls: Dict[str, List[str]] = {}
                for sym in syms:
                    used_members = list(dict.fromkeys(re.findall(rf"\b{re.escape(sym)}\.([A-Za-z_$][\w$]*)\s*\(", script_text)))
                    if used_members:
                        member_calls[sym] = used_members
                parsed_map, missing = js_ast.resolve_api_module_calls(
                    api_content,
                    syms,
                    member_calls=member_calls,
                    extra_prefix_vars=prefix_vars,
                    ignored_prefixes=ignored_pfxs,
                    require_http_hint_for_unresolved=False,
                )
                for fn, (method, url) in parsed_map.items():
                    calls.append(NetworkCall(method=method, path=url, callee_name=fn, api_file=api_rel))
                if missing:
                    bucket = unresolved.setdefault(api_rel, [])
                    for fn in missing:
                        if fn not in bucket:
                            bucket.append(fn)

        unique: List[NetworkCall] = []
        seen_k: Set[str] = set()
        for c in calls:
            k = f"{c.method}:{c.path}:{c.api_file}:{c.callee_name}"
            if k not in seen_k:
                seen_k.add(k)
                unique.append(c)
        return unique, unresolved
