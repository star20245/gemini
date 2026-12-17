"""Unified Tree-sitter JS/TS/TSX AST extractor replacing hand-rolled JS lexers and regex fallbacks."""
from __future__ import annotations

import re
import threading
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import tree_sitter
import tree_sitter_typescript as tsts

_TS_LANGUAGE = tree_sitter.Language(tsts.language_typescript())
_TSX_LANGUAGE = tree_sitter.Language(tsts.language_tsx())
_THREAD_LOCAL = threading.local()

_HTTP_CLIENT_NAMES = frozenset({"request", "axios", "http", "service"})
_HTTP_CLIENT_HINTS = ("http", "req", "fetch", "ajax", "api", "client")
_HTTP_METHOD_PROPS = frozenset({"send", "request", "post", "get", "put", "delete", "patch"})
_DIRECT_HTTP_METHODS = frozenset({"get", "post", "put", "delete", "patch"})
_PERM_CALL_NAMES = frozenset({"$hasperm", "haspermission"})


def _get_parser(is_tsx: bool = False) -> tree_sitter.Parser:
    slot = "tsx_parser" if is_tsx else "ts_parser"
    parser = getattr(_THREAD_LOCAL, slot, None)
    if parser is None:
        parser = tree_sitter.Parser(_TSX_LANGUAGE if is_tsx else _TS_LANGUAGE)
        setattr(_THREAD_LOCAL, slot, parser)
    return parser


def _parse_tree(js_code: str, is_tsx: bool = False) -> tree_sitter.Tree:
    return _get_parser(is_tsx).parse((js_code or "").encode("utf-8", errors="replace"))


def _unwrap_ts_expr(node: Any) -> Any:
    while node is not None:
        nt = node.type
        if nt in ("parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression"):
            node = node.named_children[0] if node.named_children else None
        elif nt == "type_assertion":
            node = node.named_children[-1] if node.named_children else None
        else:
            break
    return node


def _node_text(node: Any) -> str:
    return "" if (node is None or node.text is None) else node.text.decode("utf-8", errors="ignore")


def _unquote(node: Any) -> str:
    raw = _node_text(node).strip()
    return raw[1:-1] if len(raw) >= 2 and raw[0] in ("'", '"', "`") and raw[-1] == raw[0] else raw


def _pair_key(knode: Any) -> str:
    return (_unquote(knode) if knode.type == "string" else _node_text(knode)).strip()


def _get_decl_name_val(node: Any) -> Tuple[Any, Any]:
    name_node = node.child_by_field_name("name") if hasattr(node, "child_by_field_name") else None
    val_node = node.child_by_field_name("value") if hasattr(node, "child_by_field_name") else None
    if name_node is None and getattr(node, "named_children", None):
        name_node = node.named_children[0]
    if val_node is None and len(getattr(node, "named_children", None) or []) >= 2:
        val_node = node.named_children[-1]
    return name_node, _unwrap_ts_expr(val_node)


def _walk(node: Any):
    stack = [node]
    while stack:
        cur = stack.pop()
        yield cur
        for ch in reversed(getattr(cur, "children", None) or []):
            stack.append(ch)


def _eval_string_expr(node: Any, const_map: Dict[str, str], allow_dynamic: bool = False) -> Optional[str]:
    node = _unwrap_ts_expr(node)
    if node is None:
        return None
    nt = node.type
    if nt == "string":
        return _unquote(node)
    if nt in ("identifier", "member_expression"):
        full = _node_text(node).strip()
        if full in const_map:
            return const_map[full]
        if nt == "member_expression":
            prop = _node_text(node.named_children[-1]).strip() if node.named_children else ""
            if prop in const_map:
                return const_map[prop]
        return "{param}" if allow_dynamic else None
    if nt == "template_string":
        parts: List[str] = []
        for ch in node.children:
            if ch.type in ("string_fragment", "escape_sequence"):
                parts.append(_node_text(ch))
            elif ch.type == "template_substitution":
                inner = ch.named_children[0] if ch.named_children else None
                val = _eval_string_expr(inner, const_map, allow_dynamic=allow_dynamic)
                if val is None:
                    if not allow_dynamic:
                        return None
                    parts.append("{param}")
                else:
                    parts.append(val)
        return "".join(parts)
    if nt == "binary_expression" and any(c.type == "+" for c in node.children) and len(node.named_children) >= 2:
        lv = _eval_string_expr(node.named_children[0], const_map, allow_dynamic=allow_dynamic)
        rv = _eval_string_expr(node.named_children[1], const_map, allow_dynamic=allow_dynamic)
        return (lv + rv) if (lv is not None and rv is not None) else None
    return "{param}" if allow_dynamic else None


def extract_js_string_constants_ast(js_code: str, extra_prefix_vars: Iterable[str] = ()) -> Dict[str, str]:
    tree = _parse_tree(js_code)
    consts: Dict[str, str] = {}
    wanted_props = {v.strip() for v in extra_prefix_vars if v and v.strip()}
    for node in _walk(tree.root_node):
        if node.type == "variable_declarator" and len(node.named_children) >= 2:
            nnode, vnode = _get_decl_name_val(node)
            if nnode is None or vnode is None or nnode.type != "identifier":
                continue
            vname = _node_text(nnode).strip()
            if not vname:
                continue
            if vnode.type == "object":
                for prop in vnode.named_children:
                    if prop.type == "pair" and len(prop.named_children) >= 2:
                        kname = _pair_key(prop.named_children[0])
                        res = _eval_string_expr(_unwrap_ts_expr(prop.named_children[1]), consts, allow_dynamic=False)
                        if kname and res is not None:
                            consts[f"{vname}.{kname}"] = res
                            if kname in wanted_props and kname not in consts:
                                consts[kname] = res
            else:
                res = _eval_string_expr(vnode, consts, allow_dynamic=False)
                if res:
                    consts[vname] = res
        elif wanted_props and node.type == "pair" and len(node.named_children) >= 2:
            kname = _pair_key(node.named_children[0])
            if kname in wanted_props and kname not in consts:
                res = _eval_string_expr(_unwrap_ts_expr(node.named_children[1]), consts, allow_dynamic=False)
                if res:
                    consts[kname] = res
    return consts


def extract_component_string_bindings_ast(js_code: str) -> Dict[str, str]:
    tree = _parse_tree(js_code)
    bindings: Dict[str, str] = {}
    for node in _walk(tree.root_node):
        if node.type == "variable_declarator" and len(node.named_children) >= 2:
            nnode, vnode = _get_decl_name_val(node)
            k = _node_text(nnode).strip() if nnode else ""
            if not k or vnode is None:
                continue
            if vnode.type == "string":
                val = _unquote(vnode).strip()
                if val:
                    bindings[k] = val
            elif vnode.type == "call_expression" and vnode.named_children:
                if _node_text(vnode.named_children[0]).strip() in ("ref", "shallowRef"):
                    args = next((c for c in vnode.named_children if c.type == "arguments"), None)
                    arg0 = _unwrap_ts_expr(args.named_children[0]) if (args and args.named_children) else None
                    if arg0 is not None and arg0.type == "string" and _unquote(arg0).strip():
                        bindings[k] = _unquote(arg0).strip()
        elif node.type == "pair" and len(node.named_children) >= 2:
            vnode = _unwrap_ts_expr(node.named_children[1])
            if vnode is not None and vnode.type == "string":
                k, val = _pair_key(node.named_children[0]), _unquote(vnode).strip()
                if k and val:
                    bindings[k] = val
        elif node.type == "assignment_expression" and len(node.named_children) >= 2:
            rnode = _unwrap_ts_expr(node.named_children[1])
            if rnode is not None and rnode.type == "string":
                k = _node_text(node.named_children[0]).split(".")[-1].strip()
                val = _unquote(rnode).strip()
                if k and val:
                    bindings[k] = val
    return bindings


def extract_es_imports_ast(js_code: str, is_tsx: bool = False) -> Dict[str, Any]:
    tree = _parse_tree(js_code, is_tsx=is_tsx)
    named: List[Tuple[str, List[Tuple[str, str]]]] = []
    default_or_ns: List[Tuple[str, str]] = []
    dynamic: List[str] = []

    for node in _walk(tree.root_node):
        if node.type == "import_statement":
            if any(c.type == "type" for c in (getattr(node, "children", None) or [])):
                continue
            src_node = next((c for c in node.named_children if c.type == "string"), None)
            if src_node is None:
                continue
            mod_path = _unquote(src_node).strip()
            clause = next((c for c in node.named_children if c.type == "import_clause"), None)
            if clause is None:
                dynamic.append(mod_path)
                continue
            for ch in clause.named_children:
                if ch.type == "identifier":
                    default_or_ns.append((_node_text(ch).strip(), mod_path))
                elif ch.type == "namespace_import":
                    ident = next((gc for gc in ch.named_children if gc.type == "identifier"), None)
                    if ident is not None:
                        default_or_ns.append((_node_text(ident).strip(), mod_path))
                elif ch.type == "named_imports":
                    specs: List[Tuple[str, str]] = []
                    for sp in ch.named_children:
                        if sp.type == "import_specifier" and not any(gc.type == "type" for gc in (getattr(sp, "children", None) or [])):
                            idents = [gc for gc in sp.named_children if gc.type == "identifier"]
                            if idents:
                                specs.append((_node_text(idents[0]).strip(), _node_text(idents[-1]).strip()))
                    if specs:
                        named.append((mod_path, specs))
        elif node.type == "call_expression":
            fn_node = node.children[0] if node.children else None
            if fn_node is not None and fn_node.type == "import":
                args = next((c for c in node.named_children if c.type == "arguments"), None)
                if args and args.named_children and args.named_children[0].type == "string":
                    dynamic.append(_unquote(args.named_children[0]).strip())
    return {"named": named, "default_or_ns": default_or_ns, "dynamic": dynamic}


def _extract_http_from_call(call: Any, const_map: Dict[str, str]) -> Optional[Tuple[str, str, str]]:
    if call.type != "call_expression" or not call.named_children:
        return None
    callee_node = call.named_children[0]
    args_node = next((c for c in call.named_children if c.type == "arguments"), None)
    if args_node is None or not args_node.named_children:
        return None
    first_arg = _unwrap_ts_expr(args_node.named_children[0])
    if first_arg is None:
        return None

    callee_name = _node_text(callee_node).strip() if callee_node.type == "identifier" else (
        _node_text(callee_node.named_children[-1]).strip() if callee_node.type == "member_expression" and len(callee_node.named_children) >= 2 else ""
    )
    callee_low = callee_name.lower()
    prop_name = callee_low if callee_node.type == "member_expression" else ""
    is_http_ident = callee_node.type == "identifier" and (
        callee_low in _HTTP_CLIENT_NAMES or any(tok in callee_low for tok in _HTTP_CLIENT_HINTS)
    )

    if first_arg.type == "object" and (is_http_ident or (callee_node.type == "member_expression" and prop_name in _HTTP_METHOD_PROPS)):
        url_val, method_val = None, (prop_name.upper() if prop_name in _DIRECT_HTTP_METHODS else "POST")
        for pair in first_arg.named_children:
            if pair.type != "pair" or len(pair.named_children) < 2:
                continue
            k, vnode = _pair_key(pair.named_children[0]).lower(), _unwrap_ts_expr(pair.named_children[1])
            if k in ("url", "path"):
                cand = _eval_string_expr(vnode, const_map, allow_dynamic=True)
                if cand and cand != "{param}" and ("/" in cand or not cand.startswith("{")):
                    url_val = cand
            elif k in ("method", "type"):
                m_res = _eval_string_expr(vnode, const_map, allow_dynamic=False)
                if m_res:
                    method_val = m_res.strip().upper()
        if url_val:
            return method_val, url_val, "inline_request"

    if callee_node.type == "member_expression" and prop_name in _DIRECT_HTTP_METHODS and first_arg.type != "object":
        cand = _eval_string_expr(first_arg, const_map, allow_dynamic=True)
        if cand and cand != "{param}" and ("/" in cand or not cand.startswith("{")):
            return prop_name.upper(), cand, "inline_http"

    if callee_node.type == "identifier" and callee_low == "fetch" and first_arg.type != "object":
        cand = _eval_string_expr(first_arg, const_map, allow_dynamic=True)
        if cand and (cand.startswith("/") or cand.startswith("http")):
            return "GET", cand, "fetch"
    return None


def _extract_http_from_fn_subtree(fn_node: Any, const_map: Dict[str, str]) -> Optional[Tuple[str, str]]:
    for call in _walk(fn_node):
        res = _extract_http_from_call(call, const_map)
        if res:
            return res[0], res[1]
    return None


def _iter_named_functions_ast(tree: Any):
    for node in _walk(tree.root_node):
        fn_name, fn_body = "", None
        if node.type == "variable_declarator" and len(node.named_children) >= 2:
            nnode, vnode = _get_decl_name_val(node)
            if nnode is not None and vnode is not None and nnode.type == "identifier" and vnode.type in ("arrow_function", "function_expression", "function"):
                fn_name, fn_body = _node_text(nnode).strip(), vnode
        elif node.type == "function_declaration" and node.named_children:
            nnode = next((c for c in node.named_children if c.type == "identifier"), None)
            if nnode is not None:
                fn_name, fn_body = _node_text(nnode).strip(), node
        elif node.type == "method_definition" and node.named_children:
            fn_name, fn_body = _pair_key(node.named_children[0]), node
        elif node.type == "pair" and len(node.named_children) >= 2:
            vnode = _unwrap_ts_expr(node.named_children[1])
            if vnode is not None and vnode.type in ("arrow_function", "function_expression", "function"):
                fn_name, fn_body = _pair_key(node.named_children[0]), vnode
        if fn_name and fn_body is not None:
            yield fn_name, fn_body


def get_function_body_text_ast(js_code: str, func_name: str) -> Optional[str]:
    if not func_name:
        return None
    tree = _parse_tree(js_code)
    for fn_name, fn_body in _iter_named_functions_ast(tree):
        if fn_name == func_name:
            return _node_text(fn_body)
    return None


def extract_api_function_calls_ast(js_code: str, target_funcs: List[str], const_map: Optional[Dict[str, str]] = None) -> Dict[str, Tuple[str, str]]:
    targets = set(target_funcs)
    if not targets:
        return {}
    tree = _parse_tree(js_code)
    consts = dict(const_map) if const_map is not None else extract_js_string_constants_ast(js_code)
    found: Dict[str, Tuple[str, str]] = {}
    for fn_name, fn_body in _iter_named_functions_ast(tree):
        if fn_name in targets and fn_name not in found:
            res = _extract_http_from_fn_subtree(fn_body, consts)
            if res:
                found[fn_name] = res
    return found


def extract_inline_http_calls_ast(js_code: str, const_map: Optional[Dict[str, str]] = None) -> List[Tuple[str, str, str]]:
    tree = _parse_tree(js_code)
    consts = dict(const_map) if const_map is not None else extract_js_string_constants_ast(js_code)
    out: List[Tuple[str, str, str]] = []
    for node in _walk(tree.root_node):
        if node.type == "call_expression":
            res = _extract_http_from_call(node, consts)
            if res:
                method, url, tag = res
                if tag != "inline_http" or url.startswith("/") or url.startswith("http"):
                    out.append((method, url, tag))
    return out


def extract_routes_ast(js_code: str) -> List[Dict[str, Any]]:
    """Parse Vue Router route objects directly from Tree-sitter AST."""
    tree = _parse_tree(js_code)

    def _parse_route_obj(obj_node: Any) -> Optional[Dict[str, Any]]:
        if obj_node.type != "object":
            return None
        info: Dict[str, Any] = {
            "path": None, "title": "", "code": "", "dyn_comp": "", "ref_comp": "", "children": []
        }
        meta_title, meta_code = "", ""
        for ch in obj_node.named_children:
            if ch.type != "pair" or len(ch.named_children) < 2:
                continue
            k = _pair_key(ch.named_children[0])
            v = _unwrap_ts_expr(ch.named_children[1])
            if v is None:
                continue
            if k == "path" and v.type == "string":
                info["path"] = _unquote(v).strip()
            elif k == "title" and v.type == "string" and not info["title"]:
                info["title"] = _unquote(v).strip()
            elif k == "name" and v.type == "string" and not info["title"]:
                info["title"] = _unquote(v).strip()
            elif k == "code" and v.type == "string" and not info["code"]:
                info["code"] = _unquote(v).strip()
            elif k == "meta" and v.type == "object":
                for mp in v.named_children:
                    if mp.type == "pair" and len(mp.named_children) >= 2:
                        mk, mv = _pair_key(mp.named_children[0]), _unwrap_ts_expr(mp.named_children[1])
                        if mv is not None and mv.type == "string":
                            if mk == "title":
                                meta_title = _unquote(mv).strip()
                            elif mk == "code":
                                meta_code = _unquote(mv).strip()
            elif k == "component":
                if v.type == "identifier":
                    info["ref_comp"] = _node_text(v).strip()
                else:
                    for sub in _walk(v):
                        if sub.type == "call_expression" and sub.children and sub.children[0].type == "import":
                            args = next((a for a in sub.named_children if a.type == "arguments"), None)
                            if args and args.named_children and args.named_children[0].type == "string":
                                info["dyn_comp"] = _unquote(args.named_children[0]).strip()
                                break
            elif k == "children" and v.type == "array":
                info["children"] = [_parse_route_obj(el) for el in v.named_children if el.type == "object"]
                info["children"] = [c for c in info["children"] if c is not None]
        if meta_title:
            info["title"] = meta_title
        if meta_code:
            info["code"] = meta_code
        return info if (info["path"] is not None or info["children"]) else None

    routes: List[Dict[str, Any]] = []
    seen_arrays: Set[Tuple[int, int]] = set()
    for node in _walk(tree.root_node):
        arr = None
        if node.type == "export_statement":
            for ch in node.named_children:
                u = _unwrap_ts_expr(ch)
                if u is not None and u.type == "array":
                    arr = u
                    break
        elif node.type == "variable_declarator" and len(node.named_children) >= 2:
            _, v = _get_decl_name_val(node)
            if v is not None and v.type == "array":
                arr = v
        elif node.type == "pair" and len(node.named_children) >= 2 and _pair_key(node.named_children[0]) == "routes":
            v = _unwrap_ts_expr(node.named_children[1])
            if v is not None and v.type == "array":
                arr = v
        if arr is not None:
            rng = (arr.start_byte, arr.end_byte)
            if rng in seen_arrays:
                continue
            parsed = [r for el in arr.named_children if el.type == "object" and (r := _parse_route_obj(el)) is not None]
            if parsed:
                seen_arrays.add(rng)
                routes.extend(parsed)
    return routes


def extract_dict_and_perm_ast(
    js_code: str,
    const_map: Dict[str, str],
    dict_fns: Set[str],
    dict_keys: Set[str],
    list_keys: Set[str],
) -> Tuple[List[str], List[str]]:
    tree = _parse_tree(js_code)
    dict_codes: List[str] = []
    perms: List[str] = []

    def _add_dict(raw: str) -> None:
        v = (raw or "").strip()
        if v and not v.startswith(("/", "http://", "https://")) and " " not in v:
            dict_codes.append(v)

    for node in _walk(tree.root_node):
        if node.type == "call_expression" and node.named_children:
            full_callee = _node_text(node.named_children[0]).strip()
            short_callee = full_callee.split(".")[-1]
            args = next((c for c in node.named_children if c.type == "arguments"), None)
            if not args:
                continue
            if short_callee.lower() in _PERM_CALL_NAMES and args.named_children:
                a0 = _unwrap_ts_expr(args.named_children[0])
                if a0 is not None and a0.type == "string" and _unquote(a0).strip():
                    perms.append(_unquote(a0).strip())
            elif short_callee in dict_fns or full_callee == "$enum.load" or full_callee.endswith(".$enum.load"):
                for arg in args.named_children:
                    u = _unwrap_ts_expr(arg)
                    if u is None:
                        continue
                    if u.type in ("string", "identifier", "member_expression"):
                        val = _eval_string_expr(u, const_map, allow_dynamic=False)
                        if val:
                            _add_dict(val)
                    elif u.type == "array":
                        for el in u.named_children:
                            val = _eval_string_expr(el, const_map, allow_dynamic=False)
                            if val:
                                _add_dict(val)
        elif node.type == "pair" and len(node.named_children) >= 2:
            k = _pair_key(node.named_children[0])
            v = _unwrap_ts_expr(node.named_children[1])
            if v is None:
                continue
            if k in dict_keys and v.type == "string":
                _add_dict(_unquote(v))
            elif k in list_keys and v.type == "array":
                for el in v.named_children:
                    val = _eval_string_expr(el, const_map, allow_dynamic=False)
                    if val:
                        _add_dict(val)
        elif node.type == "member_expression":
            txt = _node_text(node).strip()
            if txt.startswith("dict.type.") and len(txt) > 10:
                _add_dict(txt[10:].split(".", 1)[0])
    return dict_codes, perms


def extract_component_regs_ast(js_code: str) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]:
    """Return ([(reg_name, arg_str_or_ident)], [(alias_or_key, ident)]) for Vue.component / barrel objects."""
    tree = _parse_tree(js_code)
    calls: List[Tuple[str, str]] = []
    pairs: List[Tuple[str, str]] = []
    for node in _walk(tree.root_node):
        if node.type == "call_expression" and node.named_children:
            callee = _node_text(node.named_children[0]).strip()
            if callee in ("Vue.component", "app.component"):
                args = next((c for c in node.named_children if c.type == "arguments"), None)
                if args and len(args.named_children) >= 2:
                    n0 = _unwrap_ts_expr(args.named_children[0])
                    n1 = _unwrap_ts_expr(args.named_children[1])
                    if n0 is not None and n0.type == "string" and n1 is not None:
                        cname = _unquote(n0).strip()
                        if n1.type == "identifier":
                            calls.append((cname, _node_text(n1).strip()))
                        else:
                            for sub in _walk(n1):
                                if sub.type == "string":
                                    calls.append((cname, _unquote(sub).strip()))
                                    break
        elif node.type == "pair" and len(node.named_children) >= 2:
            v = _unwrap_ts_expr(node.named_children[1])
            if v is not None and v.type == "identifier":
                pairs.append((_pair_key(node.named_children[0]), _node_text(v).strip()))
        elif node.type == "shorthand_property_identifier":
            ident = _node_text(node).strip()
            if ident:
                pairs.append((ident, ident))
    return calls, pairs


def extract_value_exports_ast(js_code: str) -> Set[str]:
    tree = _parse_tree(js_code)
    names: Set[str] = {fn_name for fn_name, _ in _iter_named_functions_ast(tree)}
    for node in _walk(tree.root_node):
        if node.type == "export_statement" and not any(c.type == "type" for c in (getattr(node, "children", None) or [])):
            for ch in node.named_children:
                if ch.type == "lexical_declaration":
                    for vd in ch.named_children:
                        if vd.type == "variable_declarator":
                            nnode, _ = _get_decl_name_val(vd)
                            if nnode is not None and nnode.type == "identifier":
                                names.add(_node_text(nnode).strip())
    return names


def extract_object_arrays_ast(js_code: str) -> List[Tuple[str, List[str]]]:
    tree = _parse_tree(js_code)
    arrays: List[Tuple[str, List[str]]] = []
    seen: Set[Tuple[int, int]] = set()
    for node in _walk(tree.root_node):
        vname, arr_node = "", None
        if node.type == "variable_declarator" and len(node.named_children) >= 2:
            kn, vn = _get_decl_name_val(node)
            if kn is not None and vn is not None and vn.type == "array" and kn.type == "identifier":
                vname, arr_node = _node_text(kn).strip(), vn
        elif node.type == "assignment_expression" and len(node.named_children) >= 2:
            vn = _unwrap_ts_expr(node.named_children[1])
            if vn is not None and vn.type == "array":
                vname, arr_node = _node_text(node.named_children[0]).split(".")[-1].strip(), vn
        elif node.type == "pair" and len(node.named_children) >= 2:
            vn = _unwrap_ts_expr(node.named_children[1])
            if vn is not None and vn.type == "array":
                vname, arr_node = _pair_key(node.named_children[0]), vn
        if vname and arr_node is not None:
            rng = (arr_node.start_byte, arr_node.end_byte)
            if rng not in seen:
                objs = [_node_text(ch) for ch in arr_node.named_children if ch.type == "object"]
                if objs:
                    seen.add(rng)
                    arrays.append((vname, objs))
    return arrays


_SFC_SCRIPT_EXTS = (".vue", ".svelte", ".astro")
_HTTP_CLIENT_HINT_RE = re.compile(r"(?:\$http|\b(?:request|axios|http|fetch|defHttp|service)\b)", re.I)


def extract_sfc_script_text(content: str, file_path: str = "") -> str:
    """Extract concatenated <script> blocks for SFC files (.vue/.svelte/.astro); return JS/TS as-is."""
    text = content or ""
    if not file_path or file_path.lower().endswith(_SFC_SCRIPT_EXTS):
        blocks = re.findall(r"<script[^>]*>([\s\S]*?)</script>", text, re.IGNORECASE)
        if blocks:
            return "\n\n".join(blocks)
    return text


def resolve_api_module_calls(
    api_content: str,
    target_funcs: Sequence[str],
    *,
    member_calls: Optional[Dict[str, Sequence[str]]] = None,
    extra_prefix_vars: Optional[Sequence[str]] = None,
    ignored_prefixes: Optional[Sequence[str]] = None,
    require_http_hint_for_unresolved: bool = False,
) -> Tuple[Dict[str, Tuple[str, str]], List[str]]:
    """Resolve imported API functions or namespace methods to (METHOD, URL) and return unresolved non-type exports."""
    fns = list(dict.fromkeys(fn for fn in target_funcs if fn))
    if not fns or not api_content:
        return {}, []
    consts = extract_js_string_constants_ast(api_content, extra_prefix_vars=list(extra_prefix_vars or ()))
    parsed_map = extract_api_function_calls_ast(api_content, fns, const_map=consts)
    resolved_symbols: Set[str] = set(parsed_map.keys())

    if member_calls:
        for sym, methods in member_calls.items():
            if sym in resolved_symbols or not methods:
                continue
            m_list = list(dict.fromkeys(m for m in methods if m))
            m_parsed = extract_api_function_calls_ast(api_content, m_list, const_map=consts)
            if m_parsed:
                for m_name, pair in m_parsed.items():
                    parsed_map[f"{sym}.{m_name}"] = pair
                if len(m_parsed) == len(m_list):
                    resolved_symbols.add(sym)

    missing = [fn for fn in fns if fn not in resolved_symbols]
    if not missing:
        return parsed_map, []
    norm_ignored = ["/" + p.strip().strip("/").lower() for p in (ignored_prefixes or ()) if p and p.strip()]
    if parsed_map and norm_ignored and all(
        any(("/" + u.lstrip("/").lower()) == ip or ("/" + u.lstrip("/").lower()).startswith(ip + "/") for ip in norm_ignored)
        for _, u in parsed_map.values()
    ):
        return parsed_map, []
    if require_http_hint_for_unresolved and not _HTTP_CLIENT_HINT_RE.search(api_content):
        return parsed_map, []
    val_exports = extract_value_exports_ast(api_content)
    unresolved = [fn for fn in missing if fn in val_exports]
    return parsed_map, unresolved


def extract_non_import_identifiers_ast(code: str, *, is_tsx: bool = False) -> Set[str]:
    """Collect all identifier tokens referenced outside import declarations and comments."""
    if not code or not code.strip():
        return set()
    tree = _parse_tree(code, is_tsx=is_tsx)
    used: Set[str] = set()
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type in ("import_statement", "comment"):
            continue
        if node.type in ("identifier", "shorthand_property_identifier", "jsx_identifier"):
            txt = _node_text(node).strip()
            if txt:
                used.add(txt)
            continue
        for ch in reversed(getattr(node, "children", None) or []):
            stack.append(ch)
    return used


def _is_jsx_button_name(name: str) -> bool:
    low = (name or "").strip().lower().split(".")[-1]
    if not low or low in ("buttongroup", "radiobutton", "togglebuttongroup"):
        return False
    if low.endswith(("buttongroup", "radiobutton", "buttonbar")):
        return False
    return low == "button" or low.endswith("button")


def extract_jsx_actions_ast(code: str, *, rel_path: str) -> List[Dict[str, Any]]:
    """Extract active JSX/TSX button elements (<button>, <*Button>) via Tree-sitter TSX AST."""
    if not code or "<" not in code:
        return []
    tree = _parse_tree(code, is_tsx=True)
    results: List[Dict[str, Any]] = []

    def _jsx_text(node: Any) -> str:
        parts: List[str] = []
        for ch in getattr(node, "children", None) or []:
            ct = ch.type
            if ct == "jsx_text":
                t = re.sub(r"\s+", " ", _node_text(ch)).strip()
                if t:
                    parts.append(t)
            elif ct == "jsx_expression":
                for sub in getattr(ch, "named_children", None) or []:
                    if sub.type == "string":
                        s = _unquote(sub).strip()
                        if s:
                            parts.append(s)
                    elif sub.type == "ternary_expression":
                        cons = sub.child_by_field_name("consequence")
                        alt = sub.child_by_field_name("alternative")
                        a = _unquote(cons).strip() if cons is not None and cons.type == "string" else ""
                        b = _unquote(alt).strip() if alt is not None and alt.type == "string" else ""
                        if a and b:
                            parts.append(f"{a}/{b}")
                        elif a or b:
                            parts.append(a or b)
            elif ct == "jsx_element":
                sub_t = _jsx_text(ch)
                if sub_t:
                    parts.append(sub_t)
        return re.sub(r"\s+", " ", " ".join(parts)).strip()

    def _jsx_attrs(opening: Any) -> Dict[str, str]:
        attrs: Dict[str, str] = {}
        for ch in getattr(opening, "named_children", None) or []:
            if ch.type != "jsx_attribute":
                continue
            ncs = getattr(ch, "named_children", None) or []
            if not ncs:
                continue
            k = _node_text(ncs[0]).strip()
            v = ""
            if len(ncs) >= 2:
                vn = ncs[1]
                v = _unquote(vn) if vn.type == "string" else _node_text(vn).strip("{}").strip()
            attrs[k] = v
        return attrs

    for node in _walk(tree.root_node):
        if node.type not in ("jsx_element", "jsx_self_closing_element"):
            continue
        opening = node.child_by_field_name("open_tag") if node.type == "jsx_element" else node
        if opening is None:
            continue
        name_node = opening.child_by_field_name("name")
        tag_name = _node_text(name_node).strip() if name_node is not None else ""
        if not _is_jsx_button_name(tag_name):
            continue
        attrs = _jsx_attrs(opening)
        label = _jsx_text(node) if node.type == "jsx_element" else ""
        if not label:
            for ak in ("title", "label", "aria-label", "text"):
                raw_av = (attrs.get(ak) or "").strip()
                if raw_av:
                    tm = re.match(r"""^.+?\?\s*['"]([^'"]+)['"]\s*:\s*['"]([^'"]+)['"]$""", raw_av)
                    label = f"{tm.group(1).strip()}/{tm.group(2).strip()}" if tm else raw_av
                    break
        if not label or len(label) > 60:
            continue
        handler = (attrs.get("onClick") or attrs.get("onPress") or "")[:80]
        results.append({
            "name": label,
            "handler": handler,
            "source_file": rel_path,
            "source_line": int(opening.start_point[0]) + 1,
        })
    return results

