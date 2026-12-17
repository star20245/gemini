"""AST-first, RepoIndex-backed Vue 2/3 client adapter (zero hand-rolled JS lexers)."""
from __future__ import annotations

import fnmatch
import logging
import os
import re
import threading
from typing import Any, Dict, List, Optional, Set, Tuple

from ..workspace.repo_index import RepoIndex
from ..utils import render_numbered_lines
from . import js_ast
from .models import ClientEntry, IClientAdapter, NetworkCall, SourceBlockSpec, UIRules

logger = logging.getLogger(__name__)

_BASE_DICT_FNS = {"loadDict", "queryDictByCode", "queryDict", "getDict", "getDicts", "fetchDict"}
_BASE_DICT_KEYS = {"dicCode", "dictCode", "dictType", "dictName", "dict_code", "dict_type", "dict_name"}
_BASE_LIST_KEYS = {"codeList", "dictCodes", "dictCodeList", "dicCodes", "dicts"}
_UI_LIB_PREFIXES = ("x-", "el-", "a-", "n-", "t-", "van-", "vxe-", "router-", "keep-alive", "transition")


class VueAdapter(IClientAdapter):
    """Unified Vue 2/3 adapter powered by Tree-sitter AST and shared RepoIndex caching."""

    def __init__(
        self,
        dialect_profile: Optional[Any] = None,
        repo_index: Optional[RepoIndex] = None,
        routed_components_by_root: Optional[Dict[str, Dict[str, Tuple[str, str]]]] = None,
    ):
        self._global_comp_cache: Dict[str, Dict[str, str]] = {}
        self._child_comp_cache: Dict[Tuple[str, str, int, bool, bool], Tuple[List[str], List[Dict[str, str]]]] = {}
        self._routed_components_by_root: Dict[str, Dict[str, Tuple[str, str]]] = dict(routed_components_by_root or {})
        self._cache_lock = threading.Lock()
        self.dialect_profile = dialect_profile
        self._injected_index = repo_index

    def with_dialect_profile(self, dialect_profile: Optional[Any]) -> "IClientAdapter":
        return type(self)(
            dialect_profile=dialect_profile,
            repo_index=self._injected_index,
            routed_components_by_root=self._routed_components_by_root,
        )

    def extract_verification_context(self, source_corpus: str, max_chars: int = 3000) -> str:
        """为 Tier-2 盲审补充 Vue 组件模板与计算属性/禁用绑定摘要。"""
        corpus = source_corpus or ""
        if not corpus:
            return ""
        parts: List[str] = []
        used = 0
        for m in re.finditer(r"###\s*组件模板[^\n]*\n```[^\n]*\n([\s\S]*?)```", corpus):
            block = m.group(0).strip()
            if len(block) > 1400:
                block = block[:1400] + "\n..."
            if used + len(block) > max_chars and parts:
                break
            parts.append(block)
            used += len(block) + 2
        comp_hits = [
            ln for ln in corpus.splitlines()
            if re.search(r"\bcomputed\s*:|Disabled\s*\(|unavailable\s*\(|:disabled\s*=", ln)
        ]
        if comp_hits and used < max_chars:
            snippet = "### 关键计算属性与禁用绑定摘要\n" + "\n".join(comp_hits[:20])
            parts.append(snippet[: max(200, max_chars - used)])
        return "\n\n".join(parts)

    def with_repo_index(self, repo_index: Optional[Any]) -> "IClientAdapter":
        return type(self)(
            dialect_profile=self.dialect_profile,
            repo_index=repo_index,
            routed_components_by_root=self._routed_components_by_root,
        )

    def with_routed_components(self, routed_components: Optional[Dict[str, Tuple[str, str]]]) -> "IClientAdapter":
        merged = dict(self._routed_components_by_root)
        if routed_components is not None:
            merged["*"] = dict(routed_components)
        return type(self)(
            dialect_profile=self.dialect_profile,
            repo_index=self._injected_index,
            routed_components_by_root=merged,
        )

    def _index_for(self, client_root: str) -> RepoIndex:
        if self._injected_index is not None and os.path.abspath(self._injected_index.root) == os.path.abspath(client_root):
            return self._injected_index
        return RepoIndex(client_root)

    def _read_text(self, client_root: str, full_path: str) -> str:
        if self._injected_index is not None:
            txt = self._injected_index.read_text(full_path)
            if txt is not None:
                return txt
        try:
            with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
                return f.read()
        except OSError:
            return ""

    def _get_ui_dialect(self) -> Any:
        return getattr(self.dialect_profile, "ui_extraction", None) if self.dialect_profile else None

    def _get_api_prefix_vars(self) -> List[str]:
        rd = getattr(self.dialect_profile, "routing", None) if self.dialect_profile else None
        return list(getattr(rd, "api_prefix_var_names", None) or []) if rd else []

    @staticmethod
    def _extract_script_block(content: str, *, component: bool = False) -> str:
        blocks = re.findall(r"<script[^>]*>([\s\S]*?)</script>", content or "", re.IGNORECASE)
        if blocks or component:
            return "\n\n".join(blocks)
        return content or ""

    @staticmethod
    def _extract_tag_blocks_with_lines(content: str, tag: str) -> List[Tuple[int, List[str]]]:
        if not content:
            return []
        if tag.lower() == "template":
            m = re.search(r"<template[^>]*>([\s\S]*)</template>", content, re.IGNORECASE)
            matches = [m] if m else []
        else:
            matches = list(re.finditer(r"<script[^>]*>([\s\S]*?)</script>", content, re.IGNORECASE))
            if not matches:
                lines = content.splitlines()
                while lines and not lines[0].strip():
                    lines.pop(0)
                while lines and not lines[-1].strip():
                    lines.pop()
                if not lines:
                    return []
                lead = len(content.splitlines()) - len(content.lstrip("\r\n").splitlines())
                return [(max(1, 1 + lead), lines)]
        blocks: List[Tuple[int, List[str]]] = []
        for m in matches:
            inner = m.group(1)
            if not inner or not inner.strip():
                continue
            raw_start = content[:m.start(1)].count("\n") + 1
            raw_lines = inner.splitlines()
            while raw_lines and not raw_lines[0].strip():
                raw_lines.pop(0)
                raw_start += 1
            while raw_lines and not raw_lines[-1].strip():
                raw_lines.pop()
            if raw_lines:
                blocks.append((raw_start, raw_lines))
        return blocks

    @staticmethod
    def _resolve_file(client_root: str, current_dir: str, import_spec: str, exts: Tuple[str, ...]) -> Optional[str]:
        if import_spec.startswith("@/"):
            base = os.path.join(client_root, import_spec.replace("@/", "src/").replace("/", os.sep))
        elif import_spec.startswith("."):
            base = os.path.normpath(os.path.join(current_dir, import_spec))
        else:
            base = os.path.join(current_dir, import_spec)
        for cand in [base, *(base + e for e in exts)]:
            if os.path.isfile(cand):
                return cand
        return None

    def _resolve_vue_module_path(self, client_root: str, current_dir: str, import_spec: str) -> Optional[str]:
        if not (import_spec.startswith("@/") or import_spec.startswith(".")):
            return None
        hit = self._resolve_file(client_root, current_dir, import_spec, (".vue", f"{os.sep}index.vue"))
        return hit if (hit and hit.endswith(".vue")) else None

    _IMPORT_STMT_RE = re.compile(
        r"^\s*import\s+(?:type\s+)?(?:[^{;\n]*\{[^}]*\}|[^{;\n]*?)\s+from\s+['\"`][^'\"`]+['\"`]\s*;?"
        r"|^\s*import\s+['\"`][^'\"`]+['\"`]\s*;?",
        re.M,
    )
    _API_DIR_TOKENS = frozenset({"api", "apis", "http"})
    _API_STEM_RE = re.compile(r"(?:^|[._-])(?:api|apis|http)$|[a-z0-9](?:Api|Apis|Http)$")
    _VUE_OPTIONS_RE = re.compile(r"\b(?:methods|computed|watch|props|data)\s*[:(]")

    def _build_usage_corpus(self, src_text: str) -> Tuple[str, str, str, str]:
        """Return (script_src, script_body, template_src, usage_corpus) with imports and comments stripped."""
        script_src = self._extract_script_block(src_text)
        script_body = self._IMPORT_STMT_RE.sub("", script_src)
        script_body = re.sub(r"//[^\n]*|/\*.*?\*/", "", script_body, flags=re.S)
        tpl_blocks = self._extract_tag_blocks_with_lines(src_text, "template")
        template_src = (
            re.sub(r"<!--.*?-->", "", "\n".join(ln for _, lines in tpl_blocks for ln in lines), flags=re.S)
            if tpl_blocks
            else ""
        )
        return script_src, script_body, template_src, f"{script_body}\n{template_src}"

    @staticmethod
    def _is_api_module_spec(mod: str) -> bool:
        """Broad positive candidate check used only when scanning imports for HTTP calls."""
        ml = (mod or "").lower()
        return (
            any(k in ml for k in ("/api", "/service", "/services", "/request", "/requests", "/http"))
            or any(k in os.path.basename(ml) for k in ("api", "service", "request", "http"))
        )

    def _is_pure_api_companion(self, mod: str, content: str) -> bool:
        """Precise negative filter for local companion UI scripts (avoids dropping serviceColumns/capitalConfig)."""
        parts = [p for p in (mod or "").replace("\\", "/").split("/") if p and p != "."]
        if any(p.lower() in self._API_DIR_TOKENS for p in parts[:-1]):
            return True
        if parts and self._API_STEM_RE.search(os.path.splitext(parts[-1])[0]):
            return True
        if not content or not js_ast._HTTP_CLIENT_HINT_RE.search(content):
            return False
        if js_ast.extract_object_arrays_ast(content) or self._VUE_OPTIONS_RE.search(content):
            return False
        val_exports = js_ast.extract_value_exports_ast(content)
        if not val_exports:
            return False
        resolved, _ = js_ast.resolve_api_module_calls(
            content,
            sorted(val_exports),
            extra_prefix_vars=self._get_api_prefix_vars(),
        )
        return bool(resolved) and len(resolved) * 2 >= len(val_exports)

    def _collect_local_script_imports(self, client_root: str, current_dir: str, comp_content: str) -> List[str]:
        """Resolve live same-directory / nested relative `./*.js|ts` non-API companion modules via ES import AST."""
        script_src, _, _, usage_corpus = self._build_usage_corpus(comp_content)
        if not script_src:
            return []
        imp = js_ast.extract_es_imports_ast(script_src)
        live_specs: List[str] = []
        for mod, specs in imp["named"]:
            if any(
                orig and re.search(rf"(?<![A-Za-z0-9_$.]){re.escape(local or orig)}(?![A-Za-z0-9_$])", usage_corpus)
                for orig, local in specs
            ):
                live_specs.append(mod)
        for alias, mod in imp["default_or_ns"]:
            if alias and re.search(rf"(?<![A-Za-z0-9_$.]){re.escape(alias)}(?![A-Za-z0-9_$])", usage_corpus):
                live_specs.append(mod)
        live_specs.extend(imp["dynamic"])

        base_real = os.path.realpath(current_dir)
        resolved: List[str] = []
        seen: Set[str] = set()
        for mod in dict.fromkeys(live_specs):
            if not mod or not mod.startswith("./"):
                continue
            hit = self._resolve_file(
                client_root,
                current_dir,
                mod,
                (".js", ".ts", f"{os.sep}index.js", f"{os.sep}index.ts"),
            )
            if not hit or not hit.lower().endswith((".js", ".ts")):
                continue
            hit_real = os.path.realpath(hit)
            try:
                if os.path.commonpath([base_real, hit_real]) != base_real:
                    continue
            except ValueError:
                continue
            norm_hit = os.path.normpath(hit)
            if norm_hit in seen:
                continue
            if self._is_pure_api_companion(mod, self._read_text(client_root, norm_hit)):
                continue
            seen.add(norm_hit)
            resolved.append(norm_hit)
        return resolved

    def _get_global_component_index(self, client_root: str) -> Dict[str, str]:
        with self._cache_lock:
            if client_root in self._global_comp_cache:
                return self._global_comp_cache[client_root]

        ranked: Dict[str, Tuple[int, str]] = {}
        barrel_globs = [p for p in (getattr(self._get_ui_dialect(), "component_barrel_globs", None) or []) if p]

        def _put(key: str, rel: str, rank: int) -> None:
            k = (key or "").strip().lower()
            if k and (k not in ranked or rank < ranked[k][0]):
                ranked[k] = (rank, rel)

        idx = self._index_for(client_root)
        subdir = "src" if os.path.isdir(os.path.join(client_root, "src")) else None
        for item in idx.all_files(subdir=subdir, exts=(".vue", ".js", ".ts")):
            rel, full, fl = item.rel_path, item.abs_path, item.name_lower
            if "/assets/" in rel.lower() or rel.lower().startswith("assets/"):
                continue
            if fl.endswith(".vue"):
                if "/mixins/" in rel.lower():
                    continue
                txt = self._read_text(client_root, full)
                if "<component" in txt and "is=" in txt and len(txt) < 1200:
                    continue
                rk = 1 if ("views/business" in rel.lower() or "views/pages" in rel.lower()) else (
                    2 if ("/views/" in rel.lower() or rel.lower().startswith("src/views/")) else 3
                )
                scr = self._extract_script_block(txt)
                nm = re.search(r"\bname\s*:\s*['\"`]([A-Za-z0-9_-]+)['\"`]", scr)
                if nm:
                    _put(nm.group(1), rel, rk)
                stem = os.path.splitext(os.path.basename(rel))[0].lower()
                _put(os.path.basename(os.path.dirname(rel)).lower() if stem == "index" else stem, rel, rk)
            elif fl.endswith((".js", ".ts")) and (
                "main" in fl or "component" in rel.lower() or "plugin" in rel.lower() or "global" in fl
                or any(fnmatch.fnmatch(rel, pat) for pat in barrel_globs)
            ):
                txt = self._read_text(client_root, full)
                cur_dir = os.path.dirname(full)
                var_to_rel: Dict[str, str] = {}
                for alias, mod in js_ast.extract_es_imports_ast(txt)["default_or_ns"]:
                    if mod.startswith((".", "@/")):
                        res = self._resolve_vue_module_path(client_root, cur_dir, mod)
                        if res:
                            var_to_rel[alias] = os.path.relpath(res, client_root).replace("\\", "/")
                calls, pairs = js_ast.extract_component_regs_ast(txt)
                for cname, target in calls:
                    if target in var_to_rel:
                        _put(cname, var_to_rel[target], 0)
                    else:
                        res = self._resolve_vue_module_path(client_root, cur_dir, target)
                        if res:
                            _put(cname, os.path.relpath(res, client_root).replace("\\", "/"), 0)
                if var_to_rel and ("Vue.component" in txt or "app.component" in txt or "install" in txt):
                    for key_name, var_name in pairs:
                        if var_name in var_to_rel:
                            t_rel = var_to_rel[var_name]
                            _put(key_name, t_rel, 0 if "/views/" in t_rel.lower() else 2)

        index = {k: v[1] for k, v in ranked.items()}
        with self._cache_lock:
            self._global_comp_cache[client_root] = index
        return index

    def _get_routed_map(self, client_root: str) -> Dict[str, Tuple[str, str]]:
        abs_root = os.path.abspath(client_root)
        with self._cache_lock:
            return dict(self._routed_components_by_root.get(abs_root) or self._routed_components_by_root.get("*") or {})

    def _collect_child_vue_components(self, client_root: str, comp_rel: str, max_depth: int = 2) -> List[str]:
        children, _refs = self._collect_child_vue_components_scoped(
            client_root, comp_rel, max_depth=max_depth, stop_at_routed=False,
        )
        return children

    def _collect_child_vue_components_scoped(
        self,
        client_root: str,
        comp_rel: str,
        max_depth: int = 2,
        *,
        stop_at_routed: bool = False,
    ) -> Tuple[List[str], List[Dict[str, str]]]:
        routed_map = self._get_routed_map(client_root) if stop_at_routed else {}
        norm_root_comp = (comp_rel or "").replace("\\", "/")
        cache_key = (os.path.abspath(client_root), norm_root_comp, max_depth, bool(stop_at_routed), bool(routed_map))
        if self._injected_index is not None:
            with self._cache_lock:
                cached = self._child_comp_cache.get(cache_key)
            if cached is not None:
                return list(cached[0]), [dict(x) for x in cached[1]]

        visited: Set[str] = {norm_root_comp}
        result: List[str] = []
        child_entry_refs: List[Dict[str, str]] = []
        seen_ref_paths: Set[str] = set()
        queue: List[Tuple[str, int]] = [(norm_root_comp, 0)]
        ui_d = self._get_ui_dialect()
        extra_shells = [re.escape(t.strip()) for t in (getattr(ui_d, "shell_component_tags", None) or [])
                        if t and re.match(r"^[A-Za-z][A-Za-z0-9_-]*$", t.strip())]
        shell_alt = "|".join(["component"] + extra_shells)

        def _is_shared_widget(rel_path: str) -> bool:
            low_p = f"/{rel_path.strip('/').lower()}/"
            return any(seg in low_p for seg in ("/common/", "/components/", "/shared/", "/widgets/"))

        while queue:
            cur_rel, depth = queue.pop(0)
            if depth >= max_depth:
                continue
            cur_full = os.path.join(client_root, cur_rel)
            if not os.path.isfile(cur_full):
                continue
            content = self._read_text(client_root, cur_full)
            cur_dir = os.path.dirname(cur_full)
            script_src = self._extract_script_block(content)
            ast_imp = js_ast.extract_es_imports_ast(script_src)
            specs = [m for _, m in ast_imp["default_or_ns"]] + [m for m, _ in ast_imp["named"]] + ast_imp["dynamic"]

            raw_candidates: List[str] = []
            for spec in specs:
                s = (spec or "").strip()
                if not s.startswith((".", "@/")) or "components/layouts" in s or "/mixins/" in s or s.startswith("@/mixins/"):
                    continue
                resolved = self._resolve_vue_module_path(client_root, cur_dir, s)
                if resolved:
                    raw_candidates.append(os.path.relpath(resolved, client_root).replace("\\", "/"))

            dyn_names: List[str] = []
            for pat in (
                rf'<(?:{shell_alt})\b[^>]*?\b(?:is|component|page)\s*=\s*["\']([A-Za-z0-9_-]+)["\']',
                rf'<(?:{shell_alt})\b[^>]*?:(?:is|component|page)\s*=\s*"\'([A-Za-z0-9_-]+)\'"',
            ):
                dyn_names.extend(m.group(1).strip() for m in re.finditer(pat, content, re.IGNORECASE))

            var_refs = re.findall(rf'<(?:{shell_alt})\b[^>]*?:(?:is|component|page)\s*=\s*["\']([A-Za-z_$][\w$]*)["\']', content, re.IGNORECASE)
            if var_refs:
                str_bindings = js_ast.extract_component_string_bindings_ast(script_src) or {}
                for vname in var_refs:
                    val = str_bindings.get(vname)
                    if not val:
                        vm = re.search(rf"\b{re.escape(vname)}\s*[:=]\s*(?:ref\s*\(\s*)?['\"`]([A-Za-z0-9_-]+)['\"`]", script_src)
                        val = vm.group(1).strip() if vm else ""
                    if val:
                        dyn_names.append(val)

            gidx = self._get_global_component_index(client_root) if (dyn_names or len(content) < 1800) else {}
            for dname in dyn_names:
                t_rel = gidx.get(dname.lower())
                if t_rel:
                    raw_candidates.append(t_rel)

            if len(content) < 1800 and len(visited) == 1 and not raw_candidates:
                tpl_m = re.search(r"<template[^>]*>([\s\S]*)</template>", content, re.IGNORECASE)
                tpl_src = tpl_m.group(1) if tpl_m else ""
                for tm in re.finditer(r"<([a-z][a-z0-9]*(?:-[a-z0-9]+)+)(?=\s|/|>)", tpl_src):
                    tag_name = tm.group(1).lower()
                    if tag_name.startswith(_UI_LIB_PREFIXES):
                        continue
                    t_rel = gidx.get(tag_name) or gidx.get(tag_name.replace("-", ""))
                    if t_rel:
                        raw_candidates.append(t_rel)

            dedup_cands = list(dict.fromkeys(c.replace("\\", "/") for c in raw_candidates if c))
            is_tiny_wrapper = (depth == 0 and len(content) < 600 and len(dedup_cands) <= 1)

            for child_rel in dedup_cands:
                if child_rel in visited:
                    continue
                if stop_at_routed and routed_map and child_rel != norm_root_comp and child_rel in routed_map and not _is_shared_widget(child_rel) and not is_tiny_wrapper:
                    if child_rel not in seen_ref_paths:
                        seen_ref_paths.add(child_rel)
                        etitle, eroute = routed_map[child_rel]
                        child_entry_refs.append({
                            "entry_title": etitle,
                            "route_path": eroute,
                            "component_path": child_rel,
                        })
                    continue
                visited.add(child_rel)
                result.append(child_rel)
                queue.append((child_rel, depth + 1))

        if self._injected_index is not None:
            with self._cache_lock:
                self._child_comp_cache[cache_key] = (list(result), [dict(x) for x in child_entry_refs])
        return result, child_entry_refs

    def discover_entries(self, client_root: str, include_standalone: bool = False) -> List[ClientEntry]:
        entries: List[ClientEntry] = []
        seen_components: Set[str] = set()
        seen_route_keys: Set[Tuple[str, str]] = set()
        idx = self._index_for(client_root)

        router_dir = os.path.join(client_root, "src", "router")
        if os.path.isdir(router_dir):
            router_files = [f.abs_path for f in idx.all_files(subdir="src/router", exts=(".js", ".ts"))]
        else:
            router_files = [f.abs_path for f in idx.all_files(exts=(".js", ".ts")) if "router" in f.rel_path.lower()]

        for rf in router_files:
            content = self._read_text(client_root, rf)
            if not content:
                continue
            rdir = os.path.dirname(rf)
            static_imports: Dict[str, str] = {}
            for alias, spec in js_ast.extract_es_imports_ast(content)["default_or_ns"]:
                if spec.startswith(("@/", ".")):
                    res = self._resolve_vue_module_path(client_root, rdir, spec)
                    if res:
                        static_imports[alias] = os.path.relpath(res, client_root).replace("\\", "/")

            def _walk_nodes(nodes: List[Dict[str, Any]], parent_titles: List[str], parent_path: str) -> None:
                for node in nodes:
                    title = node["title"]
                    next_titles = parent_titles + ([title] if title else [])
                    raw_path = node["path"]
                    if raw_path is None:
                        full_path = parent_path
                    elif raw_path.startswith("/"):
                        full_path = raw_path
                    elif raw_path:
                        p = (parent_path or "").rstrip("/")
                        full_path = f"{p}/{raw_path}" if p else f"/{raw_path}"
                    else:
                        full_path = parent_path or "/"

                    comp_rel = ""
                    if node["dyn_comp"]:
                        craw = node["dyn_comp"]
                        if craw.startswith("@/"):
                            comp_rel = craw.replace("@/", "src/").replace("\\", "/")
                        else:
                            res = self._resolve_vue_module_path(client_root, rdir, craw)
                            if res:
                                comp_rel = os.path.relpath(res, client_root).replace("\\", "/")
                    elif node["ref_comp"] in static_imports:
                        comp_rel = static_imports[node["ref_comp"]]

                    children = node["children"]
                    if raw_path is not None and comp_rel:
                        is_layout = ("components/layouts" in comp_rel or "/layout/" in comp_rel.lower()) and bool(children)
                        if not is_layout:
                            if not comp_rel.endswith((".vue", ".js")):
                                if os.path.exists(os.path.join(client_root, comp_rel + ".vue")):
                                    comp_rel += ".vue"
                                elif os.path.exists(os.path.join(client_root, comp_rel, "index.vue")):
                                    comp_rel += "/index.vue"
                            disp = " -> ".join(next_titles) if next_titles else (full_path.strip("/").split("/")[-1] or "未命名入口")
                            rkey = (full_path, comp_rel)
                            if rkey not in seen_route_keys:
                                seen_route_keys.add(rkey)
                                seen_components.add(comp_rel)
                                entries.append(ClientEntry(
                                    entry_id=f"route_{full_path}", entry_title=disp, route_path=full_path,
                                    component_path=comp_rel, module=os.path.basename(rf),
                                    meta={"menu_code": node["code"]} if node["code"] else {},
                                ))
                    if children:
                        _walk_nodes(children, next_titles, full_path)

            _walk_nodes(js_ast.extract_routes_ast(content), [], "")

        consumed: Set[str] = set()
        for e in entries:
            children = self._collect_child_vue_components(client_root, e.component_path, max_depth=2)
            e.consumed_components = children
            consumed.update(children)

        if not include_standalone and consumed:
            shared_segs = ("/common/", "/components/", "/shared/", "/widgets/")
            entries = [
                e for e in entries
                if not (
                    e.component_path in consumed
                    and any(
                        seg in f"/{(e.route_path or '').strip('/').lower()}/"
                        or seg in f"/{(e.component_path or '').strip('/').lower()}/"
                        for seg in shared_segs
                    )
                )
            ]

        routed_map = {
            e.component_path.replace("\\", "/"): (e.entry_title, e.route_path)
            for e in entries
            if e.component_path and not e.is_standalone
        }
        with self._cache_lock:
            self._routed_components_by_root[os.path.abspath(client_root)] = routed_map

        if include_standalone:
            for item in idx.all_files(subdir="src/views", exts=(".vue",)):
                rel = item.rel_path
                low = rel.lower()
                if rel in seen_components or rel in consumed or any(s in low for s in ("/components/", "demo", "/test/")):
                    continue
                seen_components.add(rel)
                bname = os.path.basename(item.abs_path)
                pdir = os.path.basename(os.path.dirname(item.abs_path))
                name = os.path.splitext(bname)[0] if (pdir in ("index", "views", "src") or bname != "index.vue") else pdir
                entries.append(ClientEntry(
                    entry_id=f"view_{rel}", entry_title=f"视图: {name}", route_path=f"/{name}",
                    component_path=rel, module="views_standalone", is_standalone=True,
                ))
        return entries

    def _extract_dict_and_permission_refs(self, text: str, rules: UIRules) -> None:
        ui_d = self._get_ui_dialect()
        js_part = self._extract_script_block(text) if ("<template" in text or "<script" in text) else text
        consts = js_ast.extract_js_string_constants_ast(js_part, extra_prefix_vars=self._get_api_prefix_vars())
        dict_fns = set(_BASE_DICT_FNS) | {f.strip() for f in (getattr(ui_d, "dict_call_functions", None) or []) if f and f.strip()}
        extra_keys = {k.strip() for k in (getattr(ui_d, "dict_code_arg_keys", None) or []) if k and k.strip()}
        ast_dicts, ast_perms = js_ast.extract_dict_and_perm_ast(js_part, consts, dict_fns, _BASE_DICT_KEYS | extra_keys, _BASE_LIST_KEYS)

        for p in ast_perms:
            if p not in rules.permissions:
                rules.permissions.append(p)
        for m in re.finditer(r"""(?:v-permission|v-hasPermi)\s*=\s*(?:"'([^']+)'"|'([^']+)'|"([^"]+)")""", text):
            pc = next((g for g in m.groups() if g), "").strip()
            if pc and pc not in rules.permissions:
                rules.permissions.append(pc)

        existing_upper = {c.upper() for c in rules.referenced_dict_codes}
        tpl_dicts = [
            m.group(1).strip()
            for m in re.finditer(r"""(?<!:)\b(?:dicCode|dictCode|dictType|dictName|dict-type|dict-code|dict-name)\s*=\s*['"]([A-Za-z0-9_$.:-]{2,})['"]""", text)
        ]
        for dc in [*ast_dicts, *tpl_dicts]:
            if dc and dc.upper() not in existing_upper:
                existing_upper.add(dc.upper())
                rules.referenced_dict_codes.append(dc)

    def extract_ui_rules(self, client_root: str, component_path: str) -> UIRules:
        rules = UIRules()
        full_comp = os.path.join(client_root, component_path)
        if not os.path.isfile(full_comp):
            return rules

        child_rels, child_entry_refs = self._collect_child_vue_components_scoped(
            client_root, component_path, max_depth=2, stop_at_routed=True,
        )
        rules.aggregated_components = child_rels
        rules.child_entry_refs = child_entry_refs
        entry_full_text = self._read_text(client_root, full_comp)
        entry_raw = entry_full_text[:2048]
        ui_d = self._get_ui_dialect()
        if not child_rels and not child_entry_refs and len(entry_full_text) < 1800:
            shell_tags = [
                t.strip() for t in (getattr(ui_d, "shell_component_tags", None) or [])
                if t and re.match(r"^[A-Za-z][A-Za-z0-9_-]*$", t.strip())
            ]
            shell_pats = [r"<component\b[^>]*\b:?is\s*="] + [rf"<{re.escape(t)}\b" for t in shell_tags]
            is_shell = bool(re.search("|".join(shell_pats), entry_full_text, re.I))
            min_script = (
                bool(re.search(r"methods\s*:\s*\{\s*\}", entry_full_text))
                or not re.search(r"\b(?:methods|computed|watch|setup)\s*[:(]", entry_full_text)
                or (bool(re.search(r"<script\s+setup\b", entry_full_text)) and len(entry_full_text) < 600)
            )
            if is_shell and min_script:
                rules.unresolved_shells.append(component_path.replace("\\", "/"))
        promoted = set(child_rels[:2]) if (len(entry_raw) < 1200 and child_rels) else set()
        rem_tpl = 4000
        rem_cfg = 15000
        seen: Set[str] = set()
        configured_cfgs = list(dict.fromkeys(f for f in (getattr(ui_d, "field_config_files", None) or []) if f))

        for vrel in [component_path] + child_rels:
            vfull = os.path.join(client_root, vrel)
            if not os.path.isfile(vfull) or vfull in seen:
                continue
            seen.add(vfull)
            comp_content = self._read_text(client_root, vfull)
            vdir = os.path.dirname(vfull)
            self._extract_dict_and_permission_refs(comp_content, rules)
            companion_scripts = list(
                dict.fromkeys(
                    [
                        *self._collect_local_script_imports(client_root, vdir, comp_content),
                        *(
                            os.path.normpath(os.path.join(vdir, ename))
                            for ename in configured_cfgs
                            if os.path.isfile(os.path.join(vdir, ename))
                        ),
                    ]
                )
            )
            for ep in companion_scripts:
                if ep not in seen:
                    seen.add(ep)
                    self._extract_dict_and_permission_refs(self._read_text(client_root, ep), rules)

            limit = 8000 if (vrel == component_path or vrel in promoted) else 4000
            norm_vrel = vrel.replace("\\", "/")

            tpl_blocks = self._extract_tag_blocks_with_lines(comp_content, "template")
            if tpl_blocks and rem_tpl > 0:
                t_start, t_lines = tpl_blocks[0]
                t_budget = min(sum(len(ln) + 1 for ln in t_lines), rem_tpl)
                if t_budget > 0:
                    rem_tpl -= t_budget
                    t_ex, t_end, t_trunc = render_numbered_lines(t_lines, start_line=1, display_start_line=t_start, char_budget=t_budget)
                    if t_ex:
                        rules.raw_snippets.append(f"### 组件模板 ({vrel})\n```html\n{t_ex}\n```")
                        rules.source_blocks.append(SourceBlockSpec(rel_path=norm_vrel, title="组件模板", lang="html", start_line=t_start, end_line=t_end, truncated=t_trunc))

            scr_blocks = self._extract_tag_blocks_with_lines(comp_content, "script")
            if scr_blocks:
                rem_scr, scr_ex, any_trunc = limit, [], False
                for s_start, s_lines in scr_blocks:
                    if rem_scr <= 0:
                        any_trunc = True
                        break
                    ex, a_end, trunc = render_numbered_lines(s_lines, start_line=1, display_start_line=s_start, char_budget=rem_scr)
                    if ex:
                        scr_ex.append(ex)
                        rules.source_blocks.append(SourceBlockSpec(rel_path=norm_vrel, title="组件脚本", lang="javascript", start_line=s_start, end_line=a_end, truncated=trunc))
                        rem_scr = max(0, rem_scr - sum(len(s_lines[i]) + 1 for i in range(min(len(s_lines), max(0, a_end - s_start + 1)))))
                        any_trunc = any_trunc or trunc
                if scr_ex:
                    joined = "\n".join(scr_ex)
                    if any_trunc and "... (源码已截断" not in joined:
                        joined += "\n... (源码已截断，可按文件补查)"
                    rules.raw_snippets.append(f"### 组件脚本 ({vrel})\n```javascript\n{joined}\n```")

            for ep in companion_scripts:
                if rem_cfg < 200:
                    break
                erel = os.path.relpath(ep, client_root).replace("\\", "/")
                tag = f"### 配置文件 ({erel})"
                if any(tag in s for s in rules.raw_snippets):
                    continue
                clines = self._read_text(client_root, ep).splitlines()
                cstart = 1
                while clines and not clines[0].strip():
                    clines.pop(0)
                    cstart += 1
                while clines and not clines[-1].strip():
                    clines.pop()
                if clines:
                    c_budget = min(5000, rem_cfg)
                    clang = "typescript" if erel.lower().endswith(".ts") else "javascript"
                    cex, cend, ctrunc = render_numbered_lines(
                        clines,
                        start_line=1,
                        display_start_line=cstart,
                        char_budget=c_budget,
                        truncation_hint=f"// ... ({os.path.basename(erel)} 已截断)",
                    )
                    if cex:
                        rem_cfg = max(0, rem_cfg - len(cex))
                        rules.raw_snippets.append(f"{tag}\n```{clang}\n{cex}\n```")
                        rules.source_blocks.append(SourceBlockSpec(rel_path=erel, title="配置文件", lang=clang, start_line=cstart, end_line=cend, truncated=ctrunc))
        return rules

    def extract_network_calls(self, client_root: str, component_path: str) -> List[NetworkCall]:
        return self.extract_network_calls_with_unresolved(client_root, component_path)[0]

    def extract_network_calls_with_unresolved(self, client_root: str, component_path: str) -> Tuple[List[NetworkCall], Dict[str, List[str]]]:
        calls: List[NetworkCall] = []
        unresolved: Dict[str, List[str]] = {}
        rd = getattr(self.dialect_profile, "routing", None) if self.dialect_profile else None
        ignored_pfxs = ["/" + p.strip().strip("/").lower() for p in (getattr(rd, "ignore_unmatched_prefixes", None) or []) if p and p.strip()]
        child_rels, _refs = self._collect_child_vue_components_scoped(
            client_root, component_path, max_depth=2, stop_at_routed=True,
        )

        def _scan_api_imports(src_text: str, cur_dir: str) -> None:
            script_src, script_body, template_src, usage_corpus = self._build_usage_corpus(src_text)
            clean_body = re.sub(
                r"\b(?:methods|watch|props|components)\s*:\s*\{\s*\}|data\s*\(\)\s*\{\s*return\s*\{\s*\}\s*;?\s*\}|(?:created|mounted)\s*\(\)\s*\{\s*\}",
                "",
                script_body,
            )
            has_real_body = bool(
                re.search(r"[A-Za-z_$][\w$]*\s*\(", clean_body)
                or re.search(r"@[\w.-]+\s*=", template_src)
            )
            imp = js_ast.extract_es_imports_ast(script_src)
            targets: List[Tuple[str, List[str]]] = []
            for mod, specs in imp["named"]:
                ml = mod.lower()
                if self._is_api_module_spec(mod) or mod.startswith("."):
                    used_fns = [
                        orig for orig, local in specs
                        if orig and re.search(rf"(?<![A-Za-z0-9_$.]){re.escape(local or orig)}(?![A-Za-z0-9_$])", usage_corpus)
                    ]
                    base_mod = os.path.basename(ml).split(".")[0]
                    is_shared_helper_mod = base_mod in ("common", "workflow", "base")
                    if used_fns:
                        fns = used_fns
                    elif has_real_body and is_shared_helper_mod:
                        fns = []
                    else:
                        fns = [orig for orig, _ in specs if orig]
                    if fns:
                        targets.append((mod, fns))
            for alias, mod in imp["default_or_ns"]:
                if not mod.endswith(".vue") and (self._is_api_module_spec(mod) or mod.startswith(".")):
                    used = list(
                        dict.fromkeys(
                            re.findall(
                                rf"(?<![A-Za-z0-9_$.]){re.escape(alias)}\.([A-Za-z_$][\w$]*)(?![A-Za-z0-9_$])",
                                usage_corpus,
                            )
                        )
                    )
                    if used:
                        targets.append((mod, used))
            for mod, fns in targets:
                afull = self._resolve_file(client_root, cur_dir, mod, (".js", ".ts", f"{os.sep}index.js", f"{os.sep}index.ts"))
                if not afull:
                    continue
                arel = os.path.relpath(afull, client_root).replace("\\", "/")
                acontent = self._read_text(client_root, afull)
                parsed_map, missing_exports = js_ast.resolve_api_module_calls(
                    acontent,
                    fns,
                    extra_prefix_vars=self._get_api_prefix_vars(),
                    ignored_prefixes=ignored_pfxs,
                    require_http_hint_for_unresolved=True,
                )
                calls.extend(NetworkCall(method=m, path=u, callee_name=fn, api_file=arel) for fn, (m, u) in parsed_map.items())
                if missing_exports:
                    bucket = unresolved.setdefault(arel, [])
                    for fn in missing_exports:
                        if fn not in bucket:
                            bucket.append(fn)

        for vrel in [component_path] + child_rels:
            vfull = os.path.join(client_root, vrel)
            if not os.path.isfile(vfull):
                continue
            comp = self._read_text(client_root, vfull)
            for m in re.finditer(r'(?:url|action)\s*=\s*[\'"`]([^\'"`]+)[\'"`]', comp):
                if m.group(1).strip().startswith("/"):
                    calls.append(NetworkCall(method="POST", path=m.group(1).strip(), callee_name="template_url", api_file=vrel))
            scr = self._extract_script_block(comp)
            consts = js_ast.extract_js_string_constants_ast(scr, extra_prefix_vars=self._get_api_prefix_vars())
            for method, url, tag in js_ast.extract_inline_http_calls_ast(scr, consts):
                calls.append(NetworkCall(method=method, path=url, callee_name=tag, api_file=vrel))
            _scan_api_imports(comp, os.path.dirname(vfull))
            for sm in re.finditer(r"store\.dispatch\s*\(\s*['\"`]([A-Za-z_]\w*)/([A-Za-z_]\w*)['\"`]", comp):
                sfile = self._resolve_file(client_root, os.path.join(client_root, "src", "store", "modules"), sm.group(1), (".js", ".ts", f"{os.sep}index.js", f"{os.sep}index.ts"))
                if sfile:
                    _scan_api_imports(self._read_text(client_root, sfile), os.path.dirname(sfile))

        unique: List[NetworkCall] = []
        seen_k: Set[str] = set()
        for c in calls:
            k = f"{c.method}:{c.path}"
            if k not in seen_k:
                seen_k.add(k)
                unique.append(c)
        return unique, unresolved
