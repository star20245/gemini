"""AST-first, RepoIndex-backed Vue 2/3 client adapter (zero hand-rolled JS lexers)."""
from __future__ import annotations

import fnmatch
import logging
import os
import re
import threading
from typing import Any, Dict, List, Optional, Set, Tuple

from ..workspace.repo_index import RepoIndex
from ..utils import allocate_fair_budget, render_numbered_lines
from . import js_ast, ui_markup
from .models import ClientEntry, IClientAdapter, NetworkCall, SourceBlockSpec, UIActionSpec, UIRules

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
        self._widget_cache: Dict[Tuple[str, str], Tuple[str, int, Dict[str, Any]]] = {}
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

    def _get_permission_directives(self) -> List[str]:
        ui_d = self._get_ui_dialect()
        return list(getattr(ui_d, "permission_directives", None) or []) if ui_d else []

    @staticmethod
    def _camel_to_kebab(name: str) -> str:
        s1 = re.sub(r"(.)([A-Z][a-z]+)", r"\1-\2", name or "")
        return re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", s1).lower()

    @classmethod
    def _is_imported_vue_comp_active(cls, alias: str, active_tpl: str, script_src: str) -> bool:
        """Return False when a static `.vue` import is only registered/imported but commented out or unused in template."""
        if not alias or not active_tpl:
            return True
        names: Set[str] = {alias, cls._camel_to_kebab(alias)}
        # Include renamed keys in `components: { customTag: alias }`
        for km in re.finditer(rf"""['"]?([A-Za-z0-9_-]+)['"]?\s*:\s*{re.escape(alias)}\b""", script_src):
            k = km.group(1).strip()
            if k:
                names.add(k)
                names.add(cls._camel_to_kebab(k))
        for nm in names:
            if not nm:
                continue
            esc = re.escape(nm)
            if re.search(rf"<{esc}(?=[\s/>])", active_tpl, re.IGNORECASE):
                return True
            if re.search(rf"""\b:?is\s*=\s*(?:"'?{esc}'?"|'"?{esc}"?')""", active_tpl, re.IGNORECASE):
                return True
        # Also keep if referenced in executable script outside `import` and `components: { ... }`
        cleaned = re.sub(r"//[^\n]*|/\*[\s\S]*?\*/", "", script_src)
        cleaned = re.sub(r"^\s*import\b[^;\n]*;?", "", cleaned, flags=re.M)
        cleaned = re.sub(r"\bcomponents\s*:\s*\{[^{}]*\}", "", cleaned, flags=re.S)
        return bool(re.search(rf"(?<![\w$]){re.escape(alias)}(?![\w$])", cleaned))

    def _get_widget_meta(self, client_root: str, widget_rel: str) -> Tuple[str, int, Dict[str, Any]]:
        key = (os.path.abspath(client_root), widget_rel)
        with self._cache_lock:
            cached = self._widget_cache.get(key)
        if cached is not None:
            return cached
        full = os.path.join(client_root, widget_rel)
        text = self._read_text(client_root, full) if os.path.isfile(full) else ""
        tpl_blocks = self._extract_tag_blocks_with_lines(text, "template")
        if tpl_blocks:
            t_start, t_lines = tpl_blocks[0]
            tpl_str = "\n".join(t_lines)
        else:
            t_start, tpl_str = 1, ""
        prop_defaults = ui_markup.extract_script_prop_defaults(self._extract_script_block(text))
        res = (tpl_str, t_start, prop_defaults)
        with self._cache_lock:
            self._widget_cache[key] = res
        return res

    def _extract_global_widget_actions(
        self,
        client_root: str,
        active_tpl: str,
        *,
        local_tag_names: Set[str],
        seen_widget_keys: Set[Tuple[str, str]],
        rules: UIRules,
    ) -> None:
        """Resolve globally registered custom tags used in active template into lightweight widget pointers & actions."""
        if not active_tpl or "<" not in active_tpl:
            return
        gidx = self._get_global_component_index(client_root)
        if not gidx:
            return
        perm_dirs = self._get_permission_directives()
        idx = self._index_for(client_root)
        seen_ref_paths = {r.get("rel_path", "") for r in rules.widget_refs}
        for tag, attr_str, caller_container in ui_markup.iter_custom_tag_mounts(active_tpl):
            if tag.startswith(_UI_LIB_PREFIXES) or tag in local_tag_names or tag.replace("-", "") in local_tag_names:
                continue
            w_rel = gidx.get(tag) or gidx.get(tag.replace("-", ""))
            if not w_rel or w_rel in rules.aggregated_components:
                continue
            call_props = ui_markup.parse_tag_static_props(attr_str)
            sig = (tag, f"{caller_container}|" + ",".join(f"{k}={call_props[k]!r}" for k in sorted(call_props)))
            if sig in seen_widget_keys:
                continue
            seen_widget_keys.add(sig)
            if w_rel not in seen_ref_paths:
                seen_ref_paths.add(w_rel)
                lc = idx.line_count(w_rel)
                rules.widget_refs.append({"tag": tag, "rel_path": w_rel, "lines": str(lc or "")})
            tpl_str, t_start, prop_defaults = self._get_widget_meta(client_root, w_rel)
            if not tpl_str:
                continue
            merged_env = {**prop_defaults, **call_props}
            w_actions = ui_markup.extract_markup_actions(
                tpl_str,
                rel_path=w_rel,
                line_offset=t_start,
                permission_directives=perm_dirs,
                origin="widget",
                widget_tag=tag,
                prop_env=merged_env,
            )
            if caller_container:
                for wa in w_actions:
                    if not wa.container:
                        wa.container = caller_container
            rules.actions.extend(w_actions)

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
            tpl_blocks = self._extract_tag_blocks_with_lines(content, "template")
            active_tpl = ui_markup.strip_html_comments("\n".join(tpl_blocks[0][1])) if tpl_blocks else ""
            ast_imp = js_ast.extract_es_imports_ast(script_src)

            raw_candidates: List[str] = []
            for alias, spec in ast_imp["default_or_ns"]:
                s = (spec or "").strip()
                if not s.startswith((".", "@/")) or "components/layouts" in s or "/mixins/" in s or s.startswith("@/mixins/"):
                    continue
                resolved = self._resolve_vue_module_path(client_root, cur_dir, s)
                if resolved:
                    if active_tpl and not self._is_imported_vue_comp_active(alias, active_tpl, script_src):
                        continue
                    raw_candidates.append(os.path.relpath(resolved, client_root).replace("\\", "/"))
            for spec in [m for m, _ in ast_imp["named"]] + ast_imp["dynamic"]:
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
                tpl_src = active_tpl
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
        for pc in ui_markup.extract_permission_codes_from_markup(text, permission_directives=self._get_permission_directives()):
            if pc not in rules.permissions:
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
        seen: Set[str] = set()
        extra_cfgs = list(dict.fromkeys(["custom.js", "custom.ts", "config.js", "rules.js", *(getattr(ui_d, "field_config_files", None) or [])]))

        # Pre-collect valid components and allocate template budgets fairly (no single file starves siblings)
        comp_items: List[Tuple[str, str, str, List[Tuple[int, List[str]]]]] = []
        for vrel in [component_path] + child_rels:
            vfull = os.path.join(client_root, vrel)
            if not os.path.isfile(vfull) or vfull in seen:
                continue
            seen.add(vfull)
            comp_content = self._read_text(client_root, vfull)
            tpl_blocks = self._extract_tag_blocks_with_lines(comp_content, "template")
            comp_items.append((vrel, vfull, comp_content, tpl_blocks))

        tpl_comps = [(vrel, tb[0][1]) for vrel, _, _, tb in comp_items if tb]
        tpl_budgets: Dict[str, int] = {}
        if len(tpl_comps) == 1:
            vrel, t_lines = tpl_comps[0]
            tpl_budgets[vrel] = min(sum(len(ln) + 1 for ln in t_lines), 4000)
        elif tpl_comps:
            total_tpl_cap = min(8000, max(4000, len(tpl_comps) * 1600))
            needs = {vrel: sum(len(ln) + 1 for ln in t_lines) for vrel, t_lines in tpl_comps}
            tpl_budgets = allocate_fair_budget(needs, total_tpl_cap)

        perm_dirs = self._get_permission_directives()
        local_tag_names: Set[str] = set()
        for c_rel in [component_path, *child_rels]:
            stem = os.path.splitext(os.path.basename(c_rel))[0]
            if stem.lower() == "index":
                stem = os.path.basename(os.path.dirname(c_rel))
            if stem:
                local_tag_names.add(stem.lower())
                local_tag_names.add(self._camel_to_kebab(stem))
        seen_widget_keys: Set[Tuple[str, str]] = set()

        for vrel, vfull, comp_content, tpl_blocks in comp_items:
            vdir = os.path.dirname(vfull)
            self._extract_dict_and_permission_refs(comp_content, rules)
            for ename in extra_cfgs:
                ep = os.path.join(vdir, ename)
                if os.path.isfile(ep) and ep not in seen:
                    seen.add(ep)
                    self._extract_dict_and_permission_refs(self._read_text(client_root, ep), rules)

            limit = 8000 if (vrel == component_path or vrel in promoted) else 4000
            norm_vrel = vrel.replace("\\", "/")

            if tpl_blocks:
                full_t_start, full_t_lines = tpl_blocks[0]
                full_tpl_text = "\n".join(full_t_lines)
                rules.actions.extend(ui_markup.extract_markup_actions(
                    full_tpl_text,
                    rel_path=norm_vrel,
                    line_offset=full_t_start,
                    permission_directives=perm_dirs,
                    origin="local",
                ))
                self._extract_global_widget_actions(
                    client_root,
                    ui_markup.strip_html_comments(full_tpl_text),
                    local_tag_names=local_tag_names,
                    seen_widget_keys=seen_widget_keys,
                    rules=rules,
                )

            if tpl_blocks and tpl_budgets.get(vrel, 0) > 0:
                t_start, t_lines = tpl_blocks[0]
                t_budget = tpl_budgets[vrel]
                t_ex, t_end, t_trunc = render_numbered_lines(t_lines, start_line=1, display_start_line=t_start, char_budget=t_budget)
                if t_ex:
                    tpl_snippet = f"### 组件模板 ({vrel})\n```html\n{t_ex}\n```"
                    rules.raw_snippets.append(tpl_snippet)
                    rules.source_blocks.append(SourceBlockSpec(
                        rel_path=norm_vrel, title="组件模板", lang="html",
                        start_line=t_start, end_line=t_end, truncated=t_trunc,
                        rendered_snippet=tpl_snippet,
                    ))

            scr_blocks = self._extract_tag_blocks_with_lines(comp_content, "script")
            if scr_blocks:
                rem_scr, scr_ex, any_trunc = limit, [], False
                scr_specs: List[SourceBlockSpec] = []
                for s_start, s_lines in scr_blocks:
                    if rem_scr <= 0:
                        any_trunc = True
                        break
                    ex, a_end, trunc = render_numbered_lines(s_lines, start_line=1, display_start_line=s_start, char_budget=rem_scr)
                    if ex:
                        scr_ex.append(ex)
                        spec = SourceBlockSpec(
                            rel_path=norm_vrel, title="组件脚本", lang="javascript",
                            start_line=s_start, end_line=a_end, truncated=trunc,
                        )
                        scr_specs.append(spec)
                        rules.source_blocks.append(spec)
                        rem_scr = max(0, rem_scr - sum(len(s_lines[i]) + 1 for i in range(min(len(s_lines), max(0, a_end - s_start + 1)))))
                        any_trunc = any_trunc or trunc
                if scr_ex:
                    joined = "\n".join(scr_ex)
                    if any_trunc and "... (源码已截断" not in joined:
                        joined += "\n... (源码已截断，可按文件补查)"
                    scr_snippet = f"### 组件脚本 ({vrel})\n```javascript\n{joined}\n```"
                    rules.raw_snippets.append(scr_snippet)
                    if scr_specs:
                        scr_specs[0].rendered_snippet = scr_snippet

            for ename in ("custom.js", "custom.ts"):
                ep = os.path.join(vdir, ename)
                if os.path.isfile(ep):
                    erel = os.path.relpath(ep, client_root).replace("\\", "/")
                    tag = f"### 配置文件 ({erel})"
                    if any(tag in s for s in rules.raw_snippets):
                        continue
                    clines = self._read_text(client_root, ep).splitlines()
                    c_start = 1
                    while clines and not clines[0].strip():
                        clines.pop(0)
                        c_start += 1
                    while clines and not clines[-1].strip():
                        clines.pop()
                    if clines:
                        cex, cend, ctrunc = render_numbered_lines(
                            clines, start_line=1, display_start_line=c_start, char_budget=5000,
                            truncation_hint="// ... (custom.js 已截断)",
                        )
                        cfg_snippet = f"{tag}\n```javascript\n{cex}\n```"
                        rules.raw_snippets.append(cfg_snippet)
                        rules.source_blocks.append(SourceBlockSpec(
                            rel_path=erel, title="配置文件", lang="javascript",
                            start_line=c_start, end_line=cend, truncated=ctrunc,
                            rendered_snippet=cfg_snippet,
                        ))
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
            script_src = self._extract_script_block(src_text)
            script_body = re.sub(r"^\s*import\b[^;\n]*;?", "", script_src, flags=re.M)
            script_body = re.sub(r"//[^\n]*|/\*.*?\*/", "", script_body, flags=re.S)
            tpl_blocks = self._extract_tag_blocks_with_lines(src_text, "template")
            template_src = "\n".join(ln for _, lines in tpl_blocks for ln in lines) if tpl_blocks else ""
            usage_corpus = f"{script_body}\n{template_src}"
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
                if any(k in ml for k in ("/api", "/service", "/services", "/request", "/requests", "/http")) or any(k in os.path.basename(ml) for k in ("api", "service", "request", "http")) or mod.startswith("."):
                    used_fns = [
                        orig for orig, local in specs
                        if orig and re.search(rf"(?<![A-Za-z0-9_$]){re.escape(local or orig)}(?![A-Za-z0-9_$])", usage_corpus)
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
                ml = mod.lower()
                if not mod.endswith(".vue") and (any(k in ml for k in ("/api", "/service", "/services", "/request", "/requests", "/http")) or any(k in os.path.basename(ml) for k in ("api", "service", "request", "http")) or mod.startswith(".")):
                    used = list(dict.fromkeys(re.findall(rf"\b{re.escape(alias)}\.([A-Za-z_$][\w$]*)\s*\(", src_text)))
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

    _VUE_OUTLINE_SKIP = frozenset({
        "if", "for", "while", "switch", "catch", "else", "return", "try", "finally",
        "data", "props", "computed", "watch", "methods", "components", "created",
        "mounted", "beforeDestroy", "destroyed", "activated", "deactivated", "setup",
    })
    _VUE_TITLE_RE = re.compile(
        r"""(?:(?<![:\w-])title\s*=\s*["']([^"'<>{}]{2,60})["']|(?:v-bind)?:title\s*=\s*(?:"'([^"'<>{}]{2,60})'"|'"([^"'<>{}]{2,60})"'))"""
    )
    _VUE_METHOD_RE = re.compile(
        r"""^\s*(?:(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]{2,})\s*\(|"""
        r"""(?:async\s+)?([A-Za-z_$][\w$]{2,})\s*\([^)]*\)\s*\{|"""
        r"""(?:const|let|var)\s+([A-Za-z_$][\w$]{2,})\s*=\s*(?:async\s*)?\([^)]*\)\s*=>)"""
    )

    def extract_component_outline(self, client_root: str, rel_path: str) -> str:
        full = os.path.join(client_root, rel_path)
        if not os.path.isfile(full):
            return ""
        text = self._read_text(client_root, full)
        if not text:
            return ""
        titles: List[str] = []
        seen_t: Set[str] = set()
        methods: List[str] = []
        seen_m: Set[str] = set()
        for t_start, t_lines in self._extract_tag_blocks_with_lines(text, "template"):
            for offset, raw in enumerate(t_lines):
                if len(titles) >= 8:
                    break
                for tm in self._VUE_TITLE_RE.finditer(raw):
                    tval = next((g for g in tm.groups() if g), "").strip()
                    if tval and tval not in seen_t and not tval.startswith(":"):
                        seen_t.add(tval)
                        titles.append(f"{tval}(L{t_start + offset})")
        scr_blocks = self._extract_tag_blocks_with_lines(text, "script")
        if not scr_blocks and not rel_path.lower().endswith(".vue"):
            scr_blocks = [(1, text.splitlines())]
        for s_start, s_lines in scr_blocks:
            for offset, raw in enumerate(s_lines):
                if len(methods) >= 18:
                    break
                st = raw.strip()
                if not st or st.startswith(("//", "/*", "*")):
                    continue
                if mm := self._VUE_METHOD_RE.match(raw):
                    mname = mm.group(1) or mm.group(2) or mm.group(3) or ""
                    if mname and mname not in self._VUE_OUTLINE_SKIP and mname not in seen_m:
                        seen_m.add(mname)
                        methods.append(f"{mname}(L{s_start + offset})")
        parts: List[str] = []
        if titles:
            parts.append("弹窗/标题: " + ", ".join(titles))
        if methods:
            parts.append("方法: " + ", ".join(methods))
        return " | ".join(parts)
