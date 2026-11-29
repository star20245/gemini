import threading
from typing import Any, Dict, List, Optional, Tuple

try:
    import tree_sitter  # type: ignore
except Exception:
    tree_sitter = None  # type: ignore

try:
    import tree_sitter_typescript as tsts  # type: ignore
except Exception:
    tsts = None  # type: ignore

try:
    import tree_sitter_javascript as tsjs  # type: ignore
except Exception:
    tsjs = None  # type: ignore

_TS_LANGUAGE = None
_TSX_LANGUAGE = None
_JS_LANGUAGE = None
if tree_sitter is not None:
    if tsts is not None:
        try:
            _TS_LANGUAGE = tree_sitter.Language(tsts.language_typescript())
            _TSX_LANGUAGE = tree_sitter.Language(tsts.language_tsx())
        except Exception:
            _TS_LANGUAGE = None
            _TSX_LANGUAGE = None
    if tsjs is not None:
        try:
            _JS_LANGUAGE = tree_sitter.Language(tsjs.language())
        except Exception:
            _JS_LANGUAGE = None

AST_AVAILABLE = bool(_TS_LANGUAGE or _JS_LANGUAGE)

_THREAD_LOCAL = threading.local()

_HTTP_CLIENT_NAMES = frozenset({"request", "axios", "http", "service"})
_HTTP_CLIENT_HINTS = ("http", "req", "fetch", "ajax", "api", "client")
_HTTP_METHOD_PROPS = frozenset({"send", "request", "post", "get", "put", "delete", "patch"})
_DIRECT_HTTP_METHODS = frozenset({"get", "post", "put", "delete", "patch"})


def _get_parser(is_tsx: bool = False) -> Optional[Any]:
    if not AST_AVAILABLE or tree_sitter is None:
        return None
    if is_tsx and _TSX_LANGUAGE is not None:
        parser = getattr(_THREAD_LOCAL, "tsx_parser", None)
        if parser is None:
            parser = tree_sitter.Parser(_TSX_LANGUAGE)
            _THREAD_LOCAL.tsx_parser = parser
        return parser
    if _TS_LANGUAGE is not None:
        parser = getattr(_THREAD_LOCAL, "ts_parser", None)
        if parser is None:
            parser = tree_sitter.Parser(_TS_LANGUAGE)
            _THREAD_LOCAL.ts_parser = parser
        return parser
    if _JS_LANGUAGE is not None:
        parser = getattr(_THREAD_LOCAL, "js_parser", None)
        if parser is None:
            parser = tree_sitter.Parser(_JS_LANGUAGE)
            _THREAD_LOCAL.js_parser = parser
        return parser
    return None


def _parse_tree(js_code: str, is_tsx: bool = False) -> Optional[Any]:
    parser = _get_parser(is_tsx=is_tsx)
    if parser is None or not js_code:
        return None
    try:
        return parser.parse(js_code.encode("utf-8", errors="ignore"))
    except Exception:
        return None


def _unwrap_ts_expr(node: Any) -> Any:
    """递归剥离 TS/JS 外层包装表达式 (as / satisfies / 非空断言 / 尖括号类型断言 / 括号)"""
    while node is not None:
        ntype = node.type
        if ntype in ("parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression"):
            node = node.named_children[0] if node.named_children else None
        elif ntype == "type_assertion":
            node = node.named_children[-1] if node.named_children else None
        else:
            break
    return node


def _get_decl_name_val(node: Any) -> Tuple[Any, Any]:
    """从 variable_declarator 精确提取变量名节点与值表达式节点 (跳过 TS type_annotation)"""
    name_node = node.child_by_field_name("name") if hasattr(node, "child_by_field_name") else None
    val_node = node.child_by_field_name("value") if hasattr(node, "child_by_field_name") else None
    if name_node is None and getattr(node, "named_children", None):
        name_node = node.named_children[0]
    if val_node is None and len(getattr(node, "named_children", None) or []) >= 2:
        val_node = node.named_children[-1]
    return name_node, _unwrap_ts_expr(val_node)


def _node_text(node: Any) -> str:
    if node is None or node.text is None:
        return ""
    return node.text.decode("utf-8", errors="ignore")


def _unquote_string_node(node: Any) -> str:
    raw = _node_text(node).strip()
    if len(raw) >= 2 and raw[0] in ("'", '"', "`") and raw[-1] == raw[0]:
        return raw[1:-1]
    return raw


def _eval_string_expr(node: Any, const_map: Dict[str, str], allow_dynamic: bool = False) -> Optional[str]:
    """求值 JS/TS AST 字符串表达式（字符串字面量、模板字符串、+ 二元拼接及已知常量引用）"""
    node = _unwrap_ts_expr(node)
    if node is None:
        return None
    ntype = node.type

    if ntype == "string":
        return _unquote_string_node(node)

    if ntype == "identifier":
        name = _node_text(node).strip()
        if name in const_map:
            return const_map[name]
        return "{param}" if allow_dynamic else None

    if ntype == "member_expression":
        full = _node_text(node).strip()
        if full in const_map:
            return const_map[full]
        return "{param}" if allow_dynamic else None

    if ntype == "template_string":
        parts: List[str] = []
        for ch in node.children:
            if ch.type == "string_fragment":
                parts.append(_node_text(ch))
            elif ch.type == "escape_sequence":
                parts.append(_node_text(ch))
            elif ch.type == "template_substitution":
                inner_expr = ch.named_children[0] if ch.named_children else None
                val = _eval_string_expr(inner_expr, const_map, allow_dynamic=allow_dynamic)
                if val is None:
                    if not allow_dynamic:
                        return None
                    parts.append("{param}")
                else:
                    parts.append(val)
        return "".join(parts)

    if ntype == "binary_expression":
        has_plus = any(c.type == "+" for c in node.children)
        if not has_plus or len(node.named_children) < 2:
            return "{param}" if allow_dynamic else None
        left_val = _eval_string_expr(node.named_children[0], const_map, allow_dynamic=allow_dynamic)
        right_val = _eval_string_expr(node.named_children[1], const_map, allow_dynamic=allow_dynamic)
        if left_val is None or right_val is None:
            return None
        return left_val + right_val

    return "{param}" if allow_dynamic else None


def _walk(node: Any):
    stack = [node]
    while stack:
        cur = stack.pop()
        yield cur
        children = getattr(cur, "children", None) or []
        for ch in reversed(children):
            stack.append(ch)


def extract_js_string_constants_ast(js_code: str) -> Optional[Dict[str, str]]:
    """通过 tree-sitter AST 提取并逐级求值 JS/TS 字符串常量与简单常量对象属性 (`const OBJ = { BASE: '/x' } as const`)"""
    tree = _parse_tree(js_code)
    if tree is None:
        return None

    consts: Dict[str, str] = {}
    for node in _walk(tree.root_node):
        if node.type != "variable_declarator" or len(node.named_children) < 2:
            continue
        name_node, val_node = _get_decl_name_val(node)
        if name_node is None or val_node is None or name_node.type != "identifier":
            continue
        vname = _node_text(name_node).strip()
        if not vname:
            continue

        if val_node.type == "object":
            for prop in val_node.named_children:
                if prop.type == "pair" and len(prop.named_children) >= 2:
                    knode, pval = prop.named_children[0], _unwrap_ts_expr(prop.named_children[1])
                    kname = _unquote_string_node(knode) if knode.type == "string" else _node_text(knode).strip()
                    resolved = _eval_string_expr(pval, consts, allow_dynamic=False)
                    if kname and resolved is not None:
                        consts[f"{vname}.{kname}"] = resolved
        else:
            resolved = _eval_string_expr(val_node, consts, allow_dynamic=False)
            if resolved is not None and resolved:
                consts[vname] = resolved
    return consts


def extract_component_string_bindings_ast(js_code: str) -> Optional[Dict[str, str]]:
    """提取 Vue 组件脚本中的动态组件名变量绑定 (`data(){ return { componentName: 'foo' } }` / `const x = ref<string>('foo')`)"""
    tree = _parse_tree(js_code)
    if tree is None:
        return None

    bindings: Dict[str, str] = {}
    for node in _walk(tree.root_node):
        if node.type == "variable_declarator" and len(node.named_children) >= 2:
            name_node, vnode = _get_decl_name_val(node)
            if name_node is None or vnode is None:
                continue
            k = _node_text(name_node).strip()
            if not k:
                continue
            if vnode.type == "string":
                val = _unquote_string_node(vnode).strip()
                if val:
                    bindings[k] = val
            elif vnode.type == "call_expression":
                callee = _node_text(vnode.named_children[0]).strip() if vnode.named_children else ""
                if callee in ("ref", "shallowRef"):
                    args = next((c for c in vnode.named_children if c.type == "arguments"), None)
                    if args and args.named_children:
                        arg0 = _unwrap_ts_expr(args.named_children[0])
                        if arg0 is not None and arg0.type == "string":
                            val = _unquote_string_node(arg0).strip()
                            if val:
                                bindings[k] = val
        elif node.type == "pair" and len(node.named_children) >= 2:
            knode, vnode = node.named_children[0], _unwrap_ts_expr(node.named_children[1])
            if vnode is not None and vnode.type == "string":
                k = _unquote_string_node(knode) if knode.type == "string" else _node_text(knode).strip()
                val = _unquote_string_node(vnode).strip()
                if k and val:
                    bindings[k] = val
        elif node.type == "assignment_expression" and len(node.named_children) >= 2:
            lnode, rnode = node.named_children[0], _unwrap_ts_expr(node.named_children[1])
            if rnode is not None and rnode.type == "string":
                k = _node_text(lnode).split(".")[-1].strip()
                val = _unquote_string_node(rnode).strip()
                if k and val:
                    bindings[k] = val
    return bindings


def extract_es_imports_ast(js_code: str) -> Optional[Dict[str, Any]]:
    """提取 ES Module 静态 named / default / namespace 导入与动态 `import('...')` 路径（自动忽略 TS `import type`）"""
    tree = _parse_tree(js_code)
    if tree is None:
        return None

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
            mod_path = _unquote_string_node(src_node).strip()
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
                        if sp.type == "import_specifier":
                            if any(gc.type == "type" for gc in (getattr(sp, "children", None) or [])):
                                continue
                            idents = [gc for gc in sp.named_children if gc.type == "identifier"]
                            if idents:
                                orig = _node_text(idents[0]).strip()
                                local = _node_text(idents[-1]).strip()
                                specs.append((orig, local))
                    if specs:
                        named.append((mod_path, specs))
        elif node.type == "call_expression":
            fn_node = node.children[0] if node.children else None
            if fn_node is not None and fn_node.type == "import":
                args = next((c for c in node.named_children if c.type == "arguments"), None)
                if args and args.named_children and args.named_children[0].type == "string":
                    dynamic.append(_unquote_string_node(args.named_children[0]).strip())

    return {"named": named, "default_or_ns": default_or_ns, "dynamic": dynamic}


def _extract_http_from_fn_subtree(fn_node: Any, const_map: Dict[str, str]) -> Optional[Tuple[str, str]]:
    for call in _walk(fn_node):
        if call.type != "call_expression" or not call.named_children:
            continue
        callee_node = call.named_children[0]
        args_node = next((c for c in call.named_children if c.type == "arguments"), None)
        if args_node is None or not args_node.named_children:
            continue

        callee_name = ""
        prop_name = ""
        if callee_node.type == "identifier":
            callee_name = _node_text(callee_node).strip()
        elif callee_node.type == "member_expression" and len(callee_node.named_children) >= 2:
            callee_name = _node_text(callee_node.named_children[-1]).strip()
            prop_name = callee_name.lower()

        first_arg = _unwrap_ts_expr(args_node.named_children[0])
        if first_arg is None:
            continue
        callee_low = callee_name.lower()
        is_http_ident = callee_node.type == "identifier" and (
            callee_low in _HTTP_CLIENT_NAMES
            or any(tok in callee_low for tok in _HTTP_CLIENT_HINTS)
        )
        # 模式 A: request({...}) / defHttp({...}) / client.send({...}) / http.post({...})
        if first_arg.type == "object" and (
            is_http_ident
            or (callee_node.type == "member_expression" and prop_name in _HTTP_METHOD_PROPS)
        ):
            url_val = None
            method_val = prop_name.upper() if prop_name in _DIRECT_HTTP_METHODS else "POST"
            for pair in first_arg.named_children:
                if pair.type != "pair" or len(pair.named_children) < 2:
                    continue
                knode, vnode = pair.named_children[0], _unwrap_ts_expr(pair.named_children[1])
                k = (_unquote_string_node(knode) if knode.type == "string" else _node_text(knode)).strip().lower()
                if k in ("url", "path"):
                    cand = _eval_string_expr(vnode, const_map, allow_dynamic=True)
                    if cand and cand != "{param}" and ("/" in cand or not cand.startswith("{")):
                        url_val = cand
                elif k in ("method", "type"):
                    m_res = _eval_string_expr(vnode, const_map, allow_dynamic=False)
                    if m_res:
                        method_val = m_res.strip().upper()
            if url_val:
                return method_val, url_val

        # 模式 B: request.get(url, ...) / axios.post(`${PREFIX}/save`, data)
        if callee_node.type == "member_expression" and prop_name in _DIRECT_HTTP_METHODS and first_arg.type != "object":
            cand = _eval_string_expr(first_arg, const_map, allow_dynamic=True)
            if cand and cand != "{param}" and ("/" in cand or not cand.startswith("{")):
                return prop_name.upper(), cand

    return None


def extract_api_function_calls_ast(
    js_code: str,
    target_funcs: List[str],
    const_map: Optional[Dict[str, str]] = None,
) -> Optional[Dict[str, Tuple[str, str]]]:
    """在 AST 函数作用域边界内精确定位目标 API 函数内部的 HTTP 调用，彻底避免跨函数误抓"""
    tree = _parse_tree(js_code)
    if tree is None:
        return None

    targets = set(target_funcs)
    if not targets:
        return {}

    consts = dict(const_map) if const_map is not None else (extract_js_string_constants_ast(js_code) or {})
    found: Dict[str, Tuple[str, str]] = {}

    for node in _walk(tree.root_node):
        fn_name = ""
        fn_body = None
        if node.type == "variable_declarator" and len(node.named_children) >= 2:
            nnode, vnode = _get_decl_name_val(node)
            if nnode is not None and vnode is not None and nnode.type == "identifier" and vnode.type in ("arrow_function", "function_expression", "function"):
                fn_name = _node_text(nnode).strip()
                fn_body = vnode
        elif node.type == "function_declaration" and node.named_children:
            nnode = next((c for c in node.named_children if c.type == "identifier"), None)
            if nnode is not None:
                fn_name = _node_text(nnode).strip()
                fn_body = node
        elif node.type == "method_definition" and node.named_children:
            nnode = node.named_children[0]
            fn_name = (_unquote_string_node(nnode) if nnode.type == "string" else _node_text(nnode)).strip()
            fn_body = node
        elif node.type == "pair" and len(node.named_children) >= 2:
            knode, vnode = node.named_children[0], _unwrap_ts_expr(node.named_children[1])
            if vnode is not None and vnode.type in ("arrow_function", "function_expression", "function"):
                fn_name = (_unquote_string_node(knode) if knode.type == "string" else _node_text(knode)).strip()
                fn_body = vnode

        if fn_name and fn_name in targets and fn_name not in found and fn_body is not None:
            res = _extract_http_from_fn_subtree(fn_body, consts)
            if res:
                found[fn_name] = res
    return found


def extract_object_arrays_ast(js_code: str) -> Optional[List[Tuple[str, List[str]]]]:
    """通过 AST 精确提取所有 `[{...}, ...]` 对象数组（支持 TS 类型注解与 `as const`）"""
    tree = _parse_tree(js_code)
    if tree is None:
        return None

    arrays: List[Tuple[str, List[str]]] = []
    seen_ranges = set()
    for node in _walk(tree.root_node):
        vname = ""
        arr_node = None
        if node.type == "variable_declarator" and len(node.named_children) >= 2:
            knode, vnode = _get_decl_name_val(node)
            if knode is not None and vnode is not None and vnode.type == "array" and knode.type == "identifier":
                vname = _node_text(knode).strip()
                arr_node = vnode
        elif node.type == "assignment_expression" and len(node.named_children) >= 2:
            lnode, rnode = node.named_children[0], _unwrap_ts_expr(node.named_children[1])
            if rnode is not None and rnode.type == "array":
                vname = _node_text(lnode).split(".")[-1].strip()
                arr_node = rnode
        elif node.type == "pair" and len(node.named_children) >= 2:
            knode, vnode = node.named_children[0], _unwrap_ts_expr(node.named_children[1])
            if vnode is not None and vnode.type == "array":
                vname = (_unquote_string_node(knode) if knode.type == "string" else _node_text(knode)).strip()
                arr_node = vnode

        if not vname or arr_node is None:
            continue
        rng = (arr_node.start_byte, arr_node.end_byte)
        if rng in seen_ranges:
            continue
        objs = [_node_text(ch) for ch in arr_node.named_children if ch.type == "object"]
        if objs:
            seen_ranges.add(rng)
            arrays.append((vname, objs))
    return arrays
