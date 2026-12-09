"""Thin framework-agnostic client discovery, Tree-sitter JS/TS API tracing, and PathNormalizer."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .codegraph import RouteInfo
from .workspace import ProjectConfig, RepoIndex, is_path_within, render_numbered_lines

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------

@dataclass
class ClientEntry:
    entry_id: str
    entry_title: str
    route_path: str
    component_path: str
    module: str = "generic"
    is_standalone: bool = False
    consumed_components: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class SourceSpan:
    rel_path: str
    title: str
    start_line: int
    end_line: int
    truncated: bool = False


@dataclass(frozen=True)
class NetworkCall:
    method: str
    path: str
    callee_name: str = ""
    api_file: str = ""
    source: str = "static"


@dataclass
class EntryEvidence:
    entry: ClientEntry
    raw_snippets: List[str] = field(default_factory=list)
    source_spans: List[SourceSpan] = field(default_factory=list)
    network_calls: List[NetworkCall] = field(default_factory=list)
    unresolved_api_imports: Dict[str, List[str]] = field(default_factory=dict)
    aggregated_components: List[str] = field(default_factory=list)
    child_entry_refs: List[Dict[str, str]] = field(default_factory=list)
    permissions: List[str] = field(default_factory=list)
    dict_codes: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# PathNormalizer — Gateway / ContextPath / Param Alignment
# ---------------------------------------------------------------------------

PROXY_CONFIG_FILES = (
    "vite.config.ts", "vite.config.js", "vue.config.ts", "vue.config.js",
    "webpack.config.js", "next.config.js", "next.config.mjs",
)
_PARAM_SEG_RE = re.compile(r"^(?::[A-Za-z_]\w*|\{[^}]+\}|\[[^\]]+\]|\$\{[^}]+\})$")
_INLINE_PARAM_RE = re.compile(r"\$\{[^}]*\}|\{[^}]+\}|:[A-Za-z_]\w*")
_CTX_PATH_YAML_RE = re.compile(r"context-path\s*:\s*['\"]?(/[^'\"\s#]+)", re.I)
_CTX_PATH_PROP_RE = re.compile(r"server\.servlet\.context-path\s*=\s*(/[^\s#]+)", re.I)
_PROXY_KEY_RE = re.compile(r"['\"](/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)?)['\"]\s*:\s*\{")


class PathNormalizer:
    """Normalize client URLs and align them against CodeGraph registered backend routes."""

    def __init__(
        self,
        *,
        strip_prefixes: Sequence[str] = (),
        ignore_prefixes: Sequence[str] = (),
    ) -> None:
        self.strip_prefixes = self._clean_prefixes(strip_prefixes)
        self.ignore_prefixes = self._clean_prefixes(ignore_prefixes)

    @staticmethod
    def _clean_prefixes(prefixes: Sequence[str]) -> List[str]:
        cleaned: List[str] = []
        for p in prefixes:
            norm = "/" + (p or "").strip().strip("/")
            if norm != "/" and norm.lower() not in {c.lower() for c in cleaned}:
                cleaned.append(norm)
        cleaned.sort(key=len, reverse=True)
        return cleaned

    @classmethod
    def auto_detect(
        cls,
        project_root: str,
        client_root: Optional[str] = None,
        *,
        config: Optional[ProjectConfig] = None,
        repo_index: Optional[RepoIndex] = None,
    ) -> "PathNormalizer":
        strips: List[str] = list(config.routing.strip_prefixes) if config else []
        ignores: List[str] = list(config.routing.ignore_prefixes) if config else []

        idx = repo_index or RepoIndex(project_root)
        for item in idx.all_files(exts=(".yml", ".yaml", ".properties")):
            if "application" not in item.name_lower:
                continue
            txt = idx.read_text(item.abs_path) or ""
            for rx in (_CTX_PATH_YAML_RE, _CTX_PATH_PROP_RE):
                for m in rx.finditer(txt):
                    strips.append(m.group(1))

        for base in filter(None, {os.path.abspath(project_root), os.path.abspath(client_root) if client_root else None}):
            for cfg_name in PROXY_CONFIG_FILES:
                fp = os.path.join(base, cfg_name)
                if not os.path.isfile(fp):
                    continue
                try:
                    with open(fp, "r", encoding="utf-8", errors="ignore") as fh:
                        txt = fh.read()
                except OSError:
                    continue
                if "proxy" in txt:
                    for m in _PROXY_KEY_RE.finditer(txt):
                        strips.append(m.group(1))

        return cls(strip_prefixes=strips, ignore_prefixes=ignores)

    def is_ignored(self, raw_path: str) -> bool:
        norm = "/" + (raw_path or "").strip().lstrip("/").lower()
        return any(norm == p.lower() or norm.startswith(p.lower() + "/") for p in self.ignore_prefixes)

    def normalize(self, raw_path: str) -> str:
        p = (raw_path or "").strip()
        if not p:
            return ""
        p = re.sub(r"^https?://[^/]+", "", p, flags=re.I)
        p = p.split("?", 1)[0].split("#", 1)[0].strip()
        if not p.startswith("/"):
            p = "/" + p
        p = re.sub(r"/{2,}", "/", p)
        if p.lower().endswith(".do"):
            p = p[:-3]
        elif p.lower().endswith(".action"):
            p = p[:-7]

        for pfx in self.strip_prefixes:
            pl = pfx.lower()
            if p.lower() == pl:
                p = "/"
                break
            if p.lower().startswith(pl + "/"):
                p = p[len(pfx):]
                break

        segs: List[str] = []
        for seg in p.strip("/").split("/"):
            if not seg:
                continue
            if _PARAM_SEG_RE.match(seg):
                segs.append("{param}")
            else:
                segs.append(_INLINE_PARAM_RE.sub("{param}", seg))
        return "/" + "/".join(segs)

    def match_route(self, method: str, raw_path: str, routes: Sequence[RouteInfo]) -> Optional[RouteInfo]:
        if not raw_path or self.is_ignored(raw_path):
            return None
        want_m = (method or "ANY").strip().upper()
        want_p = self.normalize(raw_path).lower()
        if not want_p or want_p == "/":
            return None

        exact: List[RouteInfo] = []
        suffix_hits: List[RouteInfo] = []
        want_segs = [s for s in want_p.strip("/").split("/") if s]
        non_param_want = [s for s in want_segs if s != "{param}"]

        for r in routes:
            rm = (r.method or "ANY").upper()
            method_ok = (rm == "ANY" or want_m == "ANY" or rm == want_m)
            if not method_ok:
                continue
            rp = self.normalize(r.path).lower()
            if rp == want_p:
                exact.append(r)
                continue
            r_segs = [s for s in rp.strip("/").split("/") if s]
            if len(non_param_want) >= 2 and len(r_segs) >= 2:
                if (len(want_segs) > len(r_segs) and want_segs[-len(r_segs):] == r_segs) or (
                    len(r_segs) > len(want_segs) and r_segs[-len(want_segs):] == want_segs
                ):
                    suffix_hits.append(r)

        if exact:
            return exact[0]
        if len(suffix_hits) == 1:
            return suffix_hits[0]
        return None


# ---------------------------------------------------------------------------
# Lightweight Tree-sitter JS/TS AST Helpers (with Safe Regex Fallback)
# ---------------------------------------------------------------------------

_THREAD_LOCAL = threading.local()
_SFC_EXTS = (".vue", ".svelte", ".astro")
_JSONC_TOKEN_RE = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*[\s\S]*?\*/')
_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")
_HTTP_CLIENT_NAMES = frozenset({"request", "axios", "http", "service", "defhttp"})
_DIRECT_METHODS = frozenset({"get", "post", "put", "delete", "patch"})
_DYN_COMP_RE = re.compile(
    r"""<component\b[^>]*?(?::is\s*=\s*["']'([A-Za-z0-9_-]+)'["']|(?<!:)\bis\s*=\s*["']([A-Za-z0-9_-]+)["'])""",
    re.I,
)
_GLOBAL_COMP_REG_RE = re.compile(
    r"""\.component\s*\(\s*['"]([A-Za-z0-9_-]+)['"]\s*,\s*([A-Za-z_$][\w$]*)"""
)

try:
    import tree_sitter
    import tree_sitter_typescript as tsts

    _TS_LANG = tree_sitter.Language(tsts.language_typescript())
    _TSX_LANG = tree_sitter.Language(tsts.language_tsx())
    _HAS_TS_AST = True
except Exception:
    _TS_LANG = None
    _TSX_LANG = None
    _HAS_TS_AST = False


def _get_ts_parser(is_tsx: bool = False):
    if not _HAS_TS_AST:
        return None
    attr = "tsx_parser" if is_tsx else "ts_parser"
    parser = getattr(_THREAD_LOCAL, attr, None)
    if parser is None:
        parser = tree_sitter.Parser(_TSX_LANG if is_tsx else _TS_LANG)
        setattr(_THREAD_LOCAL, attr, parser)
    return parser


def _ntext(node: Any) -> str:
    return "" if (node is None or node.text is None) else node.text.decode("utf-8", errors="ignore")


def _unquote(node: Any) -> str:
    raw = _ntext(node).strip()
    return raw[1:-1] if len(raw) >= 2 and raw[0] in ("'", '"', "`") and raw[-1] == raw[0] else raw


def _unwrap_ts(node: Any) -> Any:
    while node is not None and node.type in (
        "parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression", "type_assertion"
    ):
        node = node.named_children[-1] if node.type == "type_assertion" else (node.named_children[0] if node.named_children else None)
    return node


def _walk_ast(root: Any):
    stack = [root]
    while stack:
        cur = stack.pop()
        yield cur
        for ch in reversed(getattr(cur, "children", None) or ()):
            stack.append(ch)


def extract_sfc_script(content: str, rel_path: str = "") -> str:
    text = content or ""
    if not rel_path or rel_path.lower().endswith(_SFC_EXTS):
        blocks = re.findall(r"<script[^>]*>([\s\S]*?)</script>", text, re.I)
        if blocks:
            return "\n\n".join(blocks)
    return text


def _eval_js_str(node: Any, consts: Dict[str, str], *, allow_dynamic: bool = False) -> Optional[str]:
    node = _unwrap_ts(node)
    if node is None:
        return None
    if node.type == "string":
        return _unquote(node)
    if node.type in ("identifier", "member_expression"):
        full = _ntext(node).strip()
        if full in consts:
            return consts[full]
        if node.type == "member_expression" and node.named_children:
            prop = _ntext(node.named_children[-1]).strip()
            if prop in consts:
                return consts[prop]
        return "{param}" if allow_dynamic else None
    if node.type == "template_string":
        parts: List[str] = []
        for ch in node.children:
            if ch.type in ("string_fragment", "escape_sequence"):
                parts.append(_ntext(ch))
            elif ch.type == "template_substitution":
                inner = ch.named_children[0] if ch.named_children else None
                val = _eval_js_str(inner, consts, allow_dynamic=allow_dynamic)
                if val is None:
                    if not allow_dynamic:
                        return None
                    parts.append("{param}")
                else:
                    parts.append(val)
        return "".join(parts)
    if node.type == "binary_expression" and any(c.type == "+" for c in node.children) and len(node.named_children) >= 2:
        lv = _eval_js_str(node.named_children[0], consts, allow_dynamic=allow_dynamic)
        rv = _eval_js_str(node.named_children[1], consts, allow_dynamic=allow_dynamic)
        return (lv + rv) if (lv is not None and rv is not None) else None
    return "{param}" if allow_dynamic else None


def extract_es_imports(script_text: str, *, is_tsx: bool = False) -> Dict[str, Any]:
    parser = _get_ts_parser(is_tsx=is_tsx)
    named: List[Tuple[str, List[Tuple[str, str]]]] = []
    default_or_ns: List[Tuple[str, str]] = []
    dynamic: List[str] = []
    if parser is None:
        for m in re.finditer(r"import\s+\{([^}]+)\}\s+from\s+['\"]([^'\"]+)['\"]", script_text):
            specs = []
            for seg in m.group(1).split(","):
                toks = [t.strip() for t in seg.strip().split(" as ") if t.strip()]
                if toks:
                    specs.append((toks[0], toks[-1]))
            if specs:
                named.append((m.group(2).strip(), specs))
        for m in re.finditer(r"import\s+([A-Za-z_$][\w$]*)\s+from\s+['\"]([^'\"]+)['\"]", script_text):
            default_or_ns.append((m.group(1).strip(), m.group(2).strip()))
        return {"named": named, "default_or_ns": default_or_ns, "dynamic": dynamic}

    tree = parser.parse((script_text or "").encode("utf-8", errors="replace"))
    for node in _walk_ast(tree.root_node):
        if node.type == "import_statement":
            if any(c.type == "type" for c in node.children):
                continue
            src = next((c for c in node.named_children if c.type == "string"), None)
            if src is None:
                continue
            mod_path = _unquote(src).strip()
            clause = next((c for c in node.named_children if c.type == "import_clause"), None)
            if clause is None:
                dynamic.append(mod_path)
                continue
            for ch in clause.named_children:
                if ch.type == "identifier":
                    default_or_ns.append((_ntext(ch).strip(), mod_path))
                elif ch.type == "namespace_import":
                    ident = next((gc for gc in ch.named_children if gc.type == "identifier"), None)
                    if ident is not None:
                        default_or_ns.append((_ntext(ident).strip(), mod_path))
                elif ch.type == "named_imports":
                    specs = []
                    for sp in ch.named_children:
                        if sp.type == "import_specifier" and not any(gc.type == "type" for gc in sp.children):
                            idents = [gc for gc in sp.named_children if gc.type == "identifier"]
                            if idents:
                                specs.append((_ntext(idents[0]).strip(), _ntext(idents[-1]).strip()))
                    if specs:
                        named.append((mod_path, specs))
        elif node.type == "call_expression" and node.children and node.children[0].type == "import":
            args = next((c for c in node.named_children if c.type == "arguments"), None)
            if args and args.named_children and args.named_children[0].type == "string":
                dynamic.append(_unquote(args.named_children[0]).strip())
    return {"named": named, "default_or_ns": default_or_ns, "dynamic": dynamic}


def _extract_consts_and_http(
    script_text: str,
    *,
    extra_prefix_vars: Sequence[str] = (),
    target_funcs: Optional[Set[str]] = None,
) -> Tuple[Dict[str, Tuple[str, str]], List[Tuple[str, str, str]], Set[str]]:
    """Extract function-scoped API calls, inline HTTP calls, and non-type value exports."""
    parser = _get_ts_parser(is_tsx=False)
    consts: Dict[str, str] = {}
    func_calls: Dict[str, Tuple[str, str]] = {}
    inline_calls: List[Tuple[str, str, str]] = []
    value_exports: Set[str] = set()
    wanted_vars = {v.strip() for v in extra_prefix_vars if v and v.strip()}

    if parser is None:
        for m in re.finditer(r"(?:(fetch)|axios\.(get|post|put|delete|patch))\s*\(\s*['\"`]([^'\"`]+)['\"`]", script_text, re.I):
            inline_calls.append(("GET" if m.group(1) else m.group(2).upper(), m.group(3), "inline_http"))
        return func_calls, inline_calls, value_exports

    tree = parser.parse((script_text or "").encode("utf-8", errors="replace"))

    def _pair_key(kn: Any) -> str:
        return (_unquote(kn) if kn.type == "string" else _ntext(kn)).strip()

    def _http_from_call(call: Any) -> Optional[Tuple[str, str, str]]:
        if call.type != "call_expression" or not call.named_children:
            return None
        callee = call.named_children[0]
        args = next((c for c in call.named_children if c.type == "arguments"), None)
        if args is None or not args.named_children:
            return None
        arg0 = _unwrap_ts(args.named_children[0])
        if arg0 is None:
            return None
        prop = _ntext(callee.named_children[-1]).strip().lower() if (callee.type == "member_expression" and callee.named_children) else ""
        ident = _ntext(callee).strip().lower() if callee.type == "identifier" else prop
        if arg0.type == "object" and (ident in _HTTP_CLIENT_NAMES or prop in (*_DIRECT_METHODS, "request", "send")):
            url_val, method_val = None, (prop.upper() if prop in _DIRECT_METHODS else "POST")
            for pair in arg0.named_children:
                if pair.type != "pair" or len(pair.named_children) < 2:
                    continue
                k = _pair_key(pair.named_children[0]).lower()
                v = _unwrap_ts(pair.named_children[1])
                if k in ("url", "path"):
                    cand = _eval_js_str(v, consts, allow_dynamic=True)
                    if cand and cand != "{param}" and ("/" in cand or not cand.startswith("{")):
                        url_val = cand
                elif k in ("method", "type"):
                    mv = _eval_js_str(v, consts, allow_dynamic=False)
                    if mv:
                        method_val = mv.strip().upper()
            if url_val:
                return method_val, url_val, "inline_request"
        if callee.type == "member_expression" and prop in _DIRECT_METHODS and arg0.type != "object":
            cand = _eval_js_str(arg0, consts, allow_dynamic=True)
            if cand and cand != "{param}" and (cand.startswith("/") or cand.startswith("http")):
                return prop.upper(), cand, "inline_http"
        if callee.type == "identifier" and ident == "fetch" and arg0.type != "object":
            cand = _eval_js_str(arg0, consts, allow_dynamic=True)
            if cand and (cand.startswith("/") or cand.startswith("http")):
                return "GET", cand, "fetch"
        return None

    # Pass 1: constants and value exports
    for node in _walk_ast(tree.root_node):
        if node.type == "variable_declarator" and len(node.named_children) >= 2:
            nn = node.child_by_field_name("name") or node.named_children[0]
            vn = _unwrap_ts(node.child_by_field_name("value") or node.named_children[-1])
            if nn is not None and nn.type == "identifier" and vn is not None:
                vname = _ntext(nn).strip()
                if vn.type == "object":
                    for pair in vn.named_children:
                        if pair.type == "pair" and len(pair.named_children) >= 2:
                            k = _pair_key(pair.named_children[0])
                            val = _eval_js_str(pair.named_children[1], consts, allow_dynamic=False)
                            if k and val is not None:
                                consts[f"{vname}.{k}"] = val
                                if k in wanted_vars and k not in consts:
                                    consts[k] = val
                else:
                    val = _eval_js_str(vn, consts, allow_dynamic=False)
                    if val:
                        consts[vname] = val
        elif node.type == "export_statement" and not any(c.type == "type" for c in node.children):
            for ch in node.named_children:
                if ch.type == "lexical_declaration":
                    for vd in ch.named_children:
                        if vd.type == "variable_declarator":
                            nn = vd.child_by_field_name("name") or (vd.named_children[0] if vd.named_children else None)
                            if nn is not None and nn.type == "identifier":
                                value_exports.add(_ntext(nn).strip())
                elif ch.type == "function_declaration":
                    nn = next((c for c in ch.named_children if c.type == "identifier"), None)
                    if nn is not None:
                        value_exports.add(_ntext(nn).strip())

    # Pass 2: named functions & inline calls
    for node in _walk_ast(tree.root_node):
        fn_name, fn_body = "", None
        if node.type == "variable_declarator" and len(node.named_children) >= 2:
            nn = node.child_by_field_name("name") or node.named_children[0]
            vn = _unwrap_ts(node.child_by_field_name("value") or node.named_children[-1])
            if nn is not None and nn.type == "identifier" and vn is not None and vn.type in ("arrow_function", "function_expression", "function"):
                fn_name, fn_body = _ntext(nn).strip(), vn
        elif node.type == "function_declaration":
            nn = next((c for c in node.named_children if c.type == "identifier"), None)
            if nn is not None:
                fn_name, fn_body = _ntext(nn).strip(), node
        elif node.type == "pair" and len(node.named_children) >= 2:
            vn = _unwrap_ts(node.named_children[1])
            if vn is not None and vn.type in ("arrow_function", "function_expression", "function"):
                fn_name, fn_body = _pair_key(node.named_children[0]), vn
        elif node.type == "method_definition" and node.named_children:
            fn_name, fn_body = _pair_key(node.named_children[0]), node

        if fn_name and fn_body is not None:
            value_exports.add(fn_name)
            if target_funcs is not None and fn_name in target_funcs and fn_name not in func_calls:
                for sub in _walk_ast(fn_body):
                    hit = _http_from_call(sub)
                    if hit:
                        func_calls[fn_name] = (hit[0], hit[1])
                        break

        if target_funcs is None and node.type == "call_expression":
            hit = _http_from_call(node)
            if hit:
                inline_calls.append(hit)

    return func_calls, inline_calls, value_exports


def _extract_vue_routes(router_text: str) -> List[Dict[str, Any]]:
    parser = _get_ts_parser(is_tsx=False)
    if parser is None:
        return []
    tree = parser.parse((router_text or "").encode("utf-8", errors="replace"))

    def _pair_key(kn: Any) -> str:
        return (_unquote(kn) if kn.type == "string" else _ntext(kn)).strip()

    def _parse_obj(obj: Any) -> Optional[Dict[str, Any]]:
        if obj.type != "object":
            return None
        info: Dict[str, Any] = {"path": None, "title": "", "dyn_comp": "", "ref_comp": "", "children": []}
        meta_title = ""
        for ch in obj.named_children:
            if ch.type != "pair" or len(ch.named_children) < 2:
                continue
            k, v = _pair_key(ch.named_children[0]), _unwrap_ts(ch.named_children[1])
            if v is None:
                continue
            if k == "path" and v.type == "string":
                info["path"] = _unquote(v).strip()
            elif k in ("title", "name") and v.type == "string" and not info["title"]:
                info["title"] = _unquote(v).strip()
            elif k == "meta" and v.type == "object":
                for mp in v.named_children:
                    if mp.type == "pair" and len(mp.named_children) >= 2 and _pair_key(mp.named_children[0]) == "title":
                        mv = _unwrap_ts(mp.named_children[1])
                        if mv is not None and mv.type == "string":
                            meta_title = _unquote(mv).strip()
            elif k == "component":
                if v.type == "identifier":
                    info["ref_comp"] = _ntext(v).strip()
                else:
                    for sub in _walk_ast(v):
                        if sub.type == "call_expression" and sub.children and sub.children[0].type == "import":
                            args = next((a for a in sub.named_children if a.type == "arguments"), None)
                            if args and args.named_children and args.named_children[0].type == "string":
                                info["dyn_comp"] = _unquote(args.named_children[0]).strip()
                                break
            elif k == "children" and v.type == "array":
                info["children"] = [r for el in v.named_children if el.type == "object" and (r := _parse_obj(el))]
        if meta_title:
            info["title"] = meta_title
        return info if (info["path"] is not None or info["children"]) else None

    routes: List[Dict[str, Any]] = []
    seen: Set[Tuple[int, int]] = set()
    for node in _walk_ast(tree.root_node):
        arr = None
        if node.type == "export_statement":
            arr = next((_unwrap_ts(c) for c in node.named_children if (_unwrap_ts(c) is not None and _unwrap_ts(c).type == "array")), None)
        elif node.type == "variable_declarator" and len(node.named_children) >= 2:
            vn = _unwrap_ts(node.child_by_field_name("value") or node.named_children[-1])
            if vn is not None and vn.type == "array":
                arr = vn
        elif node.type == "pair" and len(node.named_children) >= 2 and _pair_key(node.named_children[0]) == "routes":
            vn = _unwrap_ts(node.named_children[1])
            if vn is not None and vn.type == "array":
                arr = vn
        if arr is not None:
            rng = (arr.start_byte, arr.end_byte)
            if rng not in seen:
                parsed = [r for el in arr.named_children if el.type == "object" and (r := _parse_obj(el))]
                if parsed:
                    seen.add(rng)
                    routes.extend(parsed)
    return routes


# ---------------------------------------------------------------------------
# Unified Thin ClientDiscoverer (Generic-First + Lightweight Vue Router Plugin)
# ---------------------------------------------------------------------------

class ClientDiscoverer:
    """Thread-safe thin framework-agnostic client entry & API call discoverer."""

    PAGE_EXTS = (".vue", ".tsx", ".jsx", ".ts", ".js", ".svelte", ".astro", ".html")
    SCRIPT_EXTS = (".tsx", ".ts", ".jsx", ".js", ".mjs", ".cjs", ".vue", ".svelte", ".astro")
    RESOLVE_EXTS = ("", ".tsx", ".ts", ".jsx", ".js", ".vue", ".svelte", ".astro", "/index.tsx", "/index.ts", "/index.jsx", "/index.js", "/index.vue")
    ASSET_EXTS = (".css", ".scss", ".less", ".sass", ".json", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp")
    PAGE_ROOT_DIRS = frozenset({"views", "pages", "screens"})
    EXCLUDED_SUBDIRS = frozenset({"components", "hooks", "utils", "__tests__", "__mocks__"})
    MAX_SNIPPET_CHARS = 5000

    def __init__(
        self,
        project_root: str,
        *,
        client_root: Optional[str] = None,
        framework: str = "auto",
        config: Optional[ProjectConfig] = None,
        repo_index: Optional[RepoIndex] = None,
    ) -> None:
        self.project_root = os.path.realpath(os.path.abspath(project_root))
        self.config = config or ProjectConfig()
        self.client_root = self._detect_client_root(client_root or self.config.client_dir)
        self.repo_index = repo_index if (repo_index and os.path.realpath(repo_index.root) == self.client_root) else RepoIndex(self.client_root)
        req_fw = (framework or self.config.framework or "auto").strip().lower()
        self.framework = self._detect_framework() if req_fw == "auto" else req_fw
        # Reentrant lock: _get_global_component_map() calls resolve_import_path() -> _load_ts_aliases().
        self._cache_lock = threading.RLock()
        self._alias_cache: Optional[Tuple[str, Tuple[Tuple[str, Tuple[str, ...]], ...]]] = None
        self._global_comp_cache: Optional[Dict[str, str]] = None

    def _detect_client_root(self, explicit: Optional[str]) -> str:
        if explicit:
            cand = os.path.realpath(os.path.abspath(explicit if os.path.isabs(explicit) else os.path.join(self.project_root, explicit)))
            if os.path.isdir(cand):
                return cand
        for sub in ("web", "frontend", "client", "ui"):
            cand = os.path.join(self.project_root, sub)
            if os.path.isdir(cand) and (os.path.isfile(os.path.join(cand, "package.json")) or os.path.isdir(os.path.join(cand, "src"))):
                return os.path.realpath(cand)
        return self.project_root

    def _detect_framework(self) -> str:
        pkg = Path(self.client_root) / "package.json"
        if pkg.is_file():
            try:
                data = json.loads(pkg.read_text(encoding="utf-8", errors="ignore"))
                deps = {**(data.get("dependencies") or {}), **(data.get("devDependencies") or {})}
                if any(k == "vue" or k == "nuxt" or k.startswith("@vue/") for k in deps):
                    return "vue"
            except Exception:
                pass
        if os.path.isdir(os.path.join(self.client_root, "src", "router")):
            if self.repo_index.all_files(subdir="src", exts=(".vue",)):
                return "vue"
        return "generic"

    @staticmethod
    def _strip_jsonc(raw: str) -> str:
        no_comments = _JSONC_TOKEN_RE.sub(lambda m: m.group(0) if m.group(0).startswith('"') else "", raw)
        return _TRAILING_COMMA_RE.sub(r"\1", no_comments)

    def _load_ts_aliases(self) -> Tuple[str, Tuple[Tuple[str, Tuple[str, ...]], ...]]:
        cached = self._alias_cache
        if cached is not None:
            return cached
        with self._cache_lock:
            if self._alias_cache is not None:
                return self._alias_cache
            base_url = "."
            aliases: List[Tuple[str, Tuple[str, ...]]] = []
            for name in ("tsconfig.json", "jsconfig.json"):
                cand = os.path.join(self.client_root, name)
                if not os.path.isfile(cand):
                    continue
                try:
                    with open(cand, "r", encoding="utf-8", errors="ignore") as fh:
                        data = json.loads(self._strip_jsonc(fh.read()))
                    co = data.get("compilerOptions") if isinstance(data, dict) else None
                    if isinstance(co, dict):
                        if isinstance(co.get("baseUrl"), str) and co["baseUrl"].strip():
                            base_url = co["baseUrl"].strip()
                        paths = co.get("paths")
                        if isinstance(paths, dict):
                            for pat, targets in paths.items():
                                if isinstance(pat, str) and isinstance(targets, list):
                                    tgts = tuple(t.strip() for t in targets if isinstance(t, str) and t.strip())
                                    if tgts:
                                        aliases.append((pat.strip(), tgts))
                except Exception:
                    pass
                break
            self._alias_cache = (base_url, tuple(aliases))
            return self._alias_cache

    @staticmethod
    def _norm_comp_key(name: str) -> str:
        return re.sub(r"[^a-z0-9]", "", (name or "").lower())

    def _get_global_component_map(self) -> Dict[str, str]:
        """Lazily index standard Vue.component / app.component global registrations (thread-safe)."""
        cached = self._global_comp_cache
        if cached is not None:
            return cached
        with self._cache_lock:
            if self._global_comp_cache is not None:
                return self._global_comp_cache
            mapping: Dict[str, str] = {}
            subdir = "src" if os.path.isdir(os.path.join(self.client_root, "src")) else None
            for item in self.repo_index.all_files(subdir=subdir, exts=(".js", ".ts")):
                txt = self.repo_index.read_text(item.abs_path) or ""
                if ".component(" not in txt:
                    continue
                imp = extract_es_imports(txt)
                local_map: Dict[str, str] = {}
                for ident, mod in imp["default_or_ns"]:
                    resolved = self.resolve_import_path(item.rel_path, mod)
                    if resolved:
                        local_map[ident] = resolved
                for mod, pairs in imp["named"]:
                    resolved = self.resolve_import_path(item.rel_path, mod)
                    if resolved:
                        for orig, alias in pairs:
                            local_map[alias or orig] = resolved
                for m in _GLOBAL_COMP_REG_RE.finditer(txt):
                    reg_name, ident = m.group(1), m.group(2)
                    if ident in local_map:
                        mapping[self._norm_comp_key(reg_name)] = local_map[ident]
                for ident, resolved in local_map.items():
                    if resolved.lower().endswith(_SFC_EXTS):
                        mapping.setdefault(self._norm_comp_key(ident), resolved)
            self._global_comp_cache = mapping
            return mapping

    def resolve_import_path(self, from_rel: str, mod_spec: str) -> Optional[str]:
        """Resolve relative or tsconfig/jsconfig alias import within client_root sandbox."""
        norm_mod = (mod_spec or "").strip()
        if not norm_mod:
            return None

        candidate_bases: List[str] = []
        if norm_mod.startswith(("./", "../")):
            base_dir = os.path.dirname(os.path.join(self.client_root, from_rel))
            candidate_bases.append(os.path.normpath(os.path.join(base_dir, norm_mod)))
        else:
            base_url, aliases = self._load_ts_aliases()
            alias_root = os.path.normpath(os.path.join(self.client_root, base_url))
            for pat, targets in aliases:
                if "*" in pat:
                    prefix, suffix = pat.split("*", 1)
                    if (
                        len(prefix) + len(suffix) <= len(norm_mod)
                        and norm_mod.startswith(prefix)
                        and (not suffix or norm_mod.endswith(suffix))
                    ):
                        mid = norm_mod[len(prefix): len(norm_mod) - len(suffix) if suffix else None]
                        for tgt in targets:
                            candidate_bases.append(os.path.normpath(os.path.join(alias_root, tgt.replace("*", mid, 1))))
                elif norm_mod == pat:
                    for tgt in targets:
                        candidate_bases.append(os.path.normpath(os.path.join(alias_root, tgt)))
            if norm_mod.startswith("@/"):
                candidate_bases.append(os.path.normpath(os.path.join(self.client_root, "src", norm_mod[2:])))

        for raw_abs in candidate_bases:
            if not is_path_within(self.client_root, raw_abs):
                continue
            for ext in self.RESOLVE_EXTS:
                cand = raw_abs + ext
                if os.path.isfile(cand) and is_path_within(self.client_root, cand):
                    rel = os.path.relpath(cand, self.client_root).replace("\\", "/")
                    return None if rel.lower().endswith(self.ASSET_EXTS) else rel
        return None

    def discover_entries(self, *, include_standalone: bool = False) -> List[ClientEntry]:
        if self.framework == "vue":
            vue_entries = self._discover_vue_router_entries(include_standalone=include_standalone)
            if vue_entries:
                return vue_entries
        return self._discover_generic_entries()

    def _discover_generic_entries(self) -> List[ClientEntry]:
        subdir = "src" if os.path.isdir(os.path.join(self.client_root, "src")) else None
        entries: List[ClientEntry] = []
        seen_routes: Set[str] = set()
        for item in self.repo_index.all_files(subdir=subdir, exts=self.PAGE_EXTS):
            rel = item.rel_path.replace("\\", "/")
            segs = rel.split("/")
            low = [s.lower() for s in segs]
            anchor = next((i for i, s in enumerate(low[:-1]) if s in self.PAGE_ROOT_DIRS), -1)
            if anchor < 0 or any(sd in self.EXCLUDED_SUBDIRS for sd in low[anchor + 1: -1]):
                continue
            rel_segs = segs[anchor + 1:]
            stem = os.path.splitext(rel_segs[-1])[0]
            if stem.lower() == "index" and len(rel_segs) > 1:
                route_segs, title = rel_segs[:-1], rel_segs[-2]
            else:
                route_segs, title = [*rel_segs[:-1], stem], (os.path.basename(os.path.dirname(item.abs_path)) if stem.lower() == "index" else stem)
            route_path = "/" + "/".join(route_segs)
            if route_path in seen_routes:
                route_path = "/" + os.path.splitext(rel)[0]
            seen_routes.add(route_path)
            entries.append(ClientEntry(
                entry_id=f"generic_{rel}",
                entry_title=title,
                route_path=route_path,
                component_path=rel,
                module="generic",
            ))
        return entries

    def _discover_vue_router_entries(self, *, include_standalone: bool = False) -> List[ClientEntry]:
        router_dir = os.path.join(self.client_root, "src", "router")
        if os.path.isdir(router_dir):
            rfiles = self.repo_index.all_files(subdir="src/router", exts=(".js", ".ts"))
        else:
            rfiles = [f for f in self.repo_index.all_files(exts=(".js", ".ts")) if "router" in f.rel_path.lower()]

        entries: List[ClientEntry] = []
        seen_keys: Set[Tuple[str, str]] = set()
        seen_comps: Set[str] = set()

        for rf in rfiles:
            content = self.repo_index.read_text(rf.abs_path) or ""
            if not content:
                continue
            imp = extract_es_imports(content)
            static_map: Dict[str, str] = {}
            for alias, spec in imp["default_or_ns"]:
                resolved = self.resolve_import_path(rf.rel_path, spec)
                if resolved:
                    static_map[alias] = resolved

            def _walk(nodes: List[Dict[str, Any]], parent_titles: List[str], parent_path: str) -> None:
                for nd in nodes:
                    title = nd.get("title") or ""
                    titles = parent_titles + ([title] if title else [])
                    rp = nd.get("path")
                    if rp is None:
                        full_path = parent_path
                    elif rp.startswith("/"):
                        full_path = rp
                    elif rp:
                        full_path = f"{parent_path.rstrip('/')}/{rp}" if parent_path else f"/{rp}"
                    else:
                        full_path = parent_path or "/"

                    comp_rel = ""
                    if nd.get("dyn_comp"):
                        comp_rel = self.resolve_import_path(rf.rel_path, nd["dyn_comp"]) or ""
                    elif nd.get("ref_comp") in static_map:
                        comp_rel = static_map[nd["ref_comp"]]

                    children = nd.get("children") or []
                    is_layout = ("layout" in comp_rel.lower()) and bool(children)
                    if rp is not None and comp_rel and not is_layout:
                        key = (full_path, comp_rel)
                        if key not in seen_keys:
                            seen_keys.add(key)
                            seen_comps.add(comp_rel)
                            disp = " -> ".join(titles) if titles else (full_path.strip("/").split("/")[-1] or "entry")
                            entries.append(ClientEntry(
                                entry_id=f"route_{full_path}",
                                entry_title=disp,
                                route_path=full_path,
                                component_path=comp_rel,
                                module=os.path.basename(rf.rel_path),
                            ))
                    if children:
                        _walk(children, titles, full_path)

            _walk(_extract_vue_routes(content), [], "")

        if include_standalone:
            for item in self.repo_index.all_files(subdir="src/views", exts=(".vue",)):
                rel = item.rel_path
                low = rel.lower()
                if rel in seen_comps or any(s in low for s in ("/components/", "/demo/", "/test/")):
                    continue
                seen_comps.add(rel)
                stem = os.path.splitext(os.path.basename(rel))[0]
                name = os.path.basename(os.path.dirname(rel)) if stem.lower() == "index" else stem
                entries.append(ClientEntry(
                    entry_id=f"view_{rel}",
                    entry_title=f"视图: {name}",
                    route_path=f"/{name}",
                    component_path=rel,
                    module="views_standalone",
                    is_standalone=True,
                ))
        return entries

    def _resolve_local_imports(self, rel_path: str, text: str) -> Tuple[List[str], Dict[str, List[str]]]:
        if not rel_path.lower().endswith(self.SCRIPT_EXTS):
            return [], {}
        script = extract_sfc_script(text, rel_path)
        imp = extract_es_imports(script, is_tsx=rel_path.lower().endswith((".tsx", ".jsx")))
        mod_syms: Dict[str, List[str]] = {}
        for mod, pairs in imp["named"]:
            bucket = mod_syms.setdefault(mod, [])
            for orig, alias in pairs:
                name = orig or alias
                if name and name not in bucket:
                    bucket.append(name)
        for ident, mod in imp["default_or_ns"]:
            bucket = mod_syms.setdefault(mod, [])
            if ident and ident not in bucket:
                bucket.append(ident)
        for mod in imp["dynamic"]:
            mod_syms.setdefault(mod, [])

        comps: List[str] = []
        apis: Dict[str, List[str]] = {}
        norm_self = rel_path.replace("\\", "/")
        for mod, syms in mod_syms.items():
            resolved = self.resolve_import_path(norm_self, mod)
            if not resolved or resolved == norm_self or ".test." in resolved.lower() or ".spec." in resolved.lower():
                continue
            low = resolved.lower()
            is_api = any(s in low for s in ("/api/", "/apis/", "/service/", "/services/", "/ipc/")) or any(
                t in os.path.basename(low) for t in ("api", "client", "ipc", "request")
            )
            if is_api:
                if len(apis) < 12:
                    apis[resolved] = list(syms[:16])
            elif resolved not in comps and len(comps) < 12:
                comps.append(resolved)
        return comps, apis

    def extract_entry_evidence(
        self,
        entry: ClientEntry,
        *,
        routed_components: Optional[Dict[str, Tuple[str, str]]] = None,
    ) -> EntryEvidence:
        ev = EntryEvidence(entry=entry)
        comp_rel = entry.component_path.replace("\\", "/")
        entry_text = self.repo_index.read_text(comp_rel)
        if entry_text is None:
            return ev

        routed = routed_components or {}
        raw_children, _ = self._resolve_local_imports(comp_rel, entry_text)
        shell_targets: List[str] = []
        if comp_rel.lower().endswith(_SFC_EXTS):
            dyn_names = [next(g for g in m.groups() if g) for m in _DYN_COMP_RE.finditer(entry_text)]
            if dyn_names:
                gmap = self._get_global_component_map()
                for cname in dyn_names:
                    tgt = gmap.get(self._norm_comp_key(cname))
                    if tgt and tgt != comp_rel and tgt not in raw_children:
                        raw_children.append(tgt)
                        shell_targets.append(tgt)

        for child in raw_children:
            if child != comp_rel and child in routed:
                ctitle, croute = routed[child]
                ev.child_entry_refs.append({"entry_title": ctitle, "route_path": croute, "component_path": child})
            else:
                ev.aggregated_components.append(child)

        lines = entry_text.splitlines()
        rendered, end_ln, trunc = render_numbered_lines(lines, start_line=1, char_budget=self.MAX_SNIPPET_CHARS)
        if rendered:
            ev.raw_snippets.append(f"### 入口源码 ({comp_rel})\n```\n{rendered}\n```")
            ev.source_spans.append(SourceSpan(rel_path=comp_rel, title="入口源码", start_line=1, end_line=end_ln, truncated=trunc))

        for stgt in shell_targets[:2]:
            if stgt in ev.aggregated_components and (stxt := self.repo_index.read_text(stgt)):
                s_rend, s_end, s_trunc = render_numbered_lines(stxt.splitlines(), start_line=1, char_budget=3000)
                if s_rend:
                    ev.raw_snippets.append(f"### 动态挂载目标源码 ({stgt})\n```\n{s_rend}\n```")
                    ev.source_spans.append(SourceSpan(rel_path=stgt, title="动态挂载目标源码", start_line=1, end_line=s_end, truncated=s_trunc))

        calls: List[NetworkCall] = []
        seen_calls: Set[Tuple[str, str, str, str]] = set()
        seen_files: Set[str] = set()
        prefix_vars = self.config.routing.api_prefix_vars

        def _add_call(call: NetworkCall) -> None:
            key = (call.method.upper(), call.path, call.api_file, call.callee_name)
            if key not in seen_calls:
                seen_calls.add(key)
                calls.append(call)

        for cur_rel in [comp_rel, *ev.aggregated_components]:
            if cur_rel in seen_files:
                continue
            seen_files.add(cur_rel)
            txt = entry_text if cur_rel == comp_rel else (self.repo_index.read_text(cur_rel) or "")
            if not txt:
                continue
            script = extract_sfc_script(txt, cur_rel)
            _, inline_hits, _ = _extract_consts_and_http(script, extra_prefix_vars=prefix_vars)
            for method, url, tag in inline_hits:
                _add_call(NetworkCall(method=method, path=url, callee_name=tag, api_file=cur_rel))

            _, apis = self._resolve_local_imports(cur_rel, txt)
            for api_rel, syms in apis.items():
                api_text = self.repo_index.read_text(api_rel) or ""
                if not api_text or not syms:
                    continue
                target_set = set(syms)
                member_map: Dict[str, List[str]] = {}
                for sym in syms:
                    used_m = list(dict.fromkeys(re.findall(rf"\b{re.escape(sym)}\.([A-Za-z_$][\w$]*)\s*\(", script)))
                    if used_m:
                        member_map[sym] = used_m
                        target_set.update(used_m)
                parsed_map, _, val_exports = _extract_consts_and_http(
                    api_text, extra_prefix_vars=prefix_vars, target_funcs=target_set
                )
                resolved_syms: Set[str] = set()
                for sym in syms:
                    if sym in parsed_map:
                        m, u = parsed_map[sym]
                        _add_call(NetworkCall(method=m, path=u, callee_name=sym, api_file=api_rel))
                        resolved_syms.add(sym)
                    elif sym in member_map:
                        hits = 0
                        for m_name in member_map[sym]:
                            if m_name in parsed_map:
                                m, u = parsed_map[m_name]
                                _add_call(NetworkCall(method=m, path=u, callee_name=f"{sym}.{m_name}", api_file=api_rel))
                                hits += 1
                        if hits == len(member_map[sym]):
                            resolved_syms.add(sym)
                for sym in syms:
                    if sym not in resolved_syms and sym in val_exports:
                        bucket = ev.unresolved_api_imports.setdefault(api_rel, [])
                        if sym not in bucket:
                            bucket.append(sym)

            for pm in re.finditer(r"""(?:v-permission|v-hasPermi)\s*=\s*(?:"'([^']+)'"|'([^']+)'|"([^"]+)")""", txt):
                code = next((g for g in pm.groups() if g), "").strip()
                if code and code not in ev.permissions:
                    ev.permissions.append(code)

        ev.network_calls = calls
        return ev
