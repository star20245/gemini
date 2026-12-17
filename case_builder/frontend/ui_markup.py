"""Framework-agnostic declarative UI markup action extractor (Vue/HTML/Svelte/FXML/XAML/WXML/UI)."""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .models import UIActionSpec

DEFAULT_PERMISSION_DIRECTIVES: Tuple[str, ...] = (
    "v-permission", "v-hasPermi", "v-has-permi", "v-auth", "v-perm",
)
_HTML_COMMENT_RE = re.compile(r"<!--([\s\S]*?)-->")
_TAG_TOKEN_RE = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9_.:-]*)((?:[^<>\"']|\"[^\"]*\"|'[^']*')*?)(/?)>")
_ATTR_RE = re.compile(r"""([:@#]?[A-Za-z_][\w.:-]*)\s*(?:=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?""")
_EXCLUDED_BTN_SUFFIXES = (
    "button-group", "buttongroup", "radio-button", "radiobutton",
    "button-bar", "buttonbar", "button-box", "buttonbox",
)
_POPUP_VIS_ATTRS = frozenset({":show", ":show.sync", ":visible", ":visible.sync", "v-model:visible", "v-model:open"})
_HANDLER_ATTRS = ("@click", "v-on:click", "onClick", "onAction", "bindtap", "Command")
_CONTAINER_TAGS_SKIP = frozenset({
    "template", "div", "span", "p", "a", "i", "b", "em", "strong", "label", "img", "input",
    "select", "option", "table", "tr", "td", "th", "ul", "ol", "li", "br", "hr", "slot",
})
_VOID_HTML_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr",
})
_SIMPLE_IDENT_RE = re.compile(r"^[A-Za-z_$][\w$]*$")
_TERNARY_RE = re.compile(r"""^(.+?)\?\s*(['"])([^'"]*)\2\s*:\s*(['"])([^'"]*)\4$""")
_BOOL_EXPR_RE = re.compile(r"""^(!?)\s*([A-Za-z_$][\w$]*)(?:\s*(&&|\|\|)\s*(!?)\s*([A-Za-z_$][\w$]*))?$""")
_STATIC_TITLE_RE = re.compile(r"""^['"]([^'"<>{}]{1,60})['"]$""")


def strip_html_comments(text: str) -> str:
    """Replace HTML/XML comments with same-line-count whitespace so line numbers stay exact."""
    if not text or "<!--" not in text:
        return text or ""
    return _HTML_COMMENT_RE.sub(lambda m: "".join("\n" if ch == "\n" else " " for ch in m.group(0)), text)


def _is_button_tag(tag_name: str) -> bool:
    low = (tag_name or "").strip().lower()
    if not low or low.endswith(_EXCLUDED_BTN_SUFFIXES):
        return False
    local = low.split(":")[-1].split(".")[-1]
    return local == "button" or local.endswith("-button") or local.endswith("button")


def _parse_attrs(attr_str: str) -> Dict[str, Optional[str]]:
    return {
        m.group(1): (m.group(2) if m.group(2) is not None else (m.group(3) if m.group(3) is not None else m.group(4)))
        for m in _ATTR_RE.finditer(attr_str or "")
    }


def _unquote_literal(val: str) -> str:
    s = (val or "").strip()
    return s[1:-1].strip() if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"') else s


def _parse_scalar_literal(raw: str) -> Tuple[bool, Any]:
    s = (raw or "").strip()
    if s in ("true", "false"):
        return True, s == "true"
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return True, s[1:-1]
    if re.fullmatch(r"-?\d+(?:\.\d+)?", s):
        return True, (float(s) if "." in s else int(s))
    return False, None


def _find_brace_end(text: str, start: int) -> int:
    depth, n = 0, len(text)
    in_str: Optional[str] = None
    esc = False
    for i in range(start, n):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1
    return n


def extract_script_prop_defaults(script_text: str) -> Dict[str, Any]:
    """Extract simple literal default values from component `props: { name: { default: ... } }` blocks."""
    if not script_text or "props" not in script_text:
        return {}
    pm = re.search(r"\bprops\s*:\s*\{", script_text)
    if not pm:
        return {}
    start = pm.end() - 1
    props_block = script_text[start + 1 : _find_brace_end(script_text, start) - 1]
    defaults: Dict[str, Any] = {}
    i, n = 0, len(props_block)
    while i < n:
        km = re.search(r"([A-Za-z_$][\w$]*)\s*:\s*\{", props_block[i:])
        if not km:
            break
        key = km.group(1)
        b_start = i + km.end() - 1
        b_end = _find_brace_end(props_block, b_start)
        body = props_block[b_start + 1 : b_end - 1]
        dm = re.search(r"""\bdefault\s*:\s*(true|false|-?\d+(?:\.\d+)?|'[^']*'|"[^"]*")""", body)
        if dm:
            ok, val = _parse_scalar_literal(dm.group(1))
            if ok:
                defaults[key] = val
        elif re.search(r"\btype\s*:\s*Boolean\b", body) and key not in defaults:
            defaults[key] = False
        i = b_end
    return defaults


def parse_tag_static_props(attr_str: str) -> Dict[str, Any]:
    """Parse static literal prop bindings passed on a custom component tag."""
    parsed: Dict[str, Any] = {}
    for k, v in _parse_attrs(attr_str).items():
        if k.startswith(("@", "#", "v-")):
            continue
        is_bound = k.startswith(":")
        name = k[1:] if is_bound else k
        if not name or name in ("ref", "class", "style", "key", "id"):
            continue
        if v is None:
            parsed[name] = True
        elif not is_bound:
            parsed[name] = v.strip()
        else:
            ok, val = _parse_scalar_literal(v)
            if ok:
                parsed[name] = val
    return parsed


def _eval_static_bool(expr: str, env: Dict[str, Any]) -> Optional[bool]:
    if not expr or not env:
        return None
    m = _BOOL_EXPR_RE.match(expr.strip())
    if not m:
        return None
    neg1, var1, op, neg2, var2 = m.groups()
    if var1 not in env or not isinstance(env[var1], bool):
        return None
    v1 = (not env[var1]) if neg1 else env[var1]
    if not op:
        return v1
    if var2 not in env or not isinstance(env[var2], bool):
        return None
    v2 = (not env[var2]) if neg2 else env[var2]
    return (v1 and v2) if op == "&&" else (v1 or v2)


def _resolve_button_label(raw_inner: str, attrs: Dict[str, Optional[str]], env: Dict[str, Any]) -> Tuple[str, str]:
    """Return `(resolved_label, extra_condition)` from button body or label attributes."""
    no_comments = _HTML_COMMENT_RE.sub("", raw_inner or "")
    plain = re.sub(r"<[^>]+>", " ", no_comments)
    plain = re.sub(r"\s+", " ", plain).strip()
    extra_cond = ""

    if "{{" in plain and "}}" in plain:
        def _repl_interp(m: re.Match[str]) -> str:
            nonlocal extra_cond
            expr = m.group(1).strip()
            if _SIMPLE_IDENT_RE.match(expr) and expr in env and isinstance(env[expr], str):
                return env[expr].strip()
            tm = _TERNARY_RE.match(expr)
            if tm:
                cond_s, _, t_val, _, f_val = tm.groups()
                t_clean, f_clean = t_val.strip(), f_val.strip()
                ev = _eval_static_bool(cond_s, env)
                if ev is not None:
                    return t_clean if ev else f_clean
                if t_clean and f_clean:
                    return f"{t_clean}/{f_clean}"
                chosen = t_clean or f_clean
                if chosen:
                    extra_cond = f"{cond_s.strip()}"
                    return chosen
            return ""

        plain = re.sub(r"\{\{([\s\S]*?)\}\}", _repl_interp, plain)
        plain = re.sub(r"\s+", " ", plain).strip()

    if not plain:
        for attr_k in ("text", "content", "Content", "label", "title", "aria-label"):
            av = (attrs.get(attr_k) or "").strip()
            if av and not av.startswith(("{", "$")):
                plain = av
                break
    return plain, extra_cond


def _extract_attr_value(attrs: Dict[str, Optional[str]], keys: Sequence[str]) -> str:
    for k in keys:
        if k in attrs and attrs[k]:
            return str(attrs[k]).strip()
    return ""


def _extract_permission(attrs: Dict[str, Optional[str]], perm_directives: Sequence[str]) -> str:
    lower_map = {k.lower(): (v or "") for k, v in attrs.items()}
    for d in perm_directives:
        dl = d.strip().lower()
        if dl in lower_map and lower_map[dl].strip():
            return _unquote_literal(lower_map[dl])
    return ""


def _container_label_from_tag(tag_name: str, attrs: Dict[str, Optional[str]]) -> str:
    low = tag_name.lower()
    if low == "template":
        for k in attrs:
            if k.startswith("#") and len(k) > 1:
                return f"插槽:{k[1:]}"
            if k.startswith("v-slot:") and len(k) > 7:
                return f"插槽:{k[7:]}"
        if sv := (attrs.get("slot") or "").strip():
            return f"插槽:{sv}"
        return ""
    if low in _CONTAINER_TAGS_SKIP:
        return ""
    title = (attrs.get("title") or "").strip()
    if not title:
        bt = (attrs.get(":title") or attrs.get("v-bind:title") or "").strip()
        if m := _STATIC_TITLE_RE.match(bt):
            title = m.group(1).strip()
        elif bt and _SIMPLE_IDENT_RE.match(bt):
            title = bt
    if title:
        return title
    if sv := (attrs.get("slot") or "").strip():
        return f"插槽:{sv}"
    return ""


def _make_action(
    raw_inner: str, attrs: Dict[str, Optional[str]], rel_path: str, line_no: int,
    container: str, status: str, origin: str, widget_tag: str,
    perm_directives: Sequence[str], env: Dict[str, Any],
) -> Optional[UIActionSpec]:
    label, extra_cond = _resolve_button_label(raw_inner, attrs, env)
    if not label:
        return None
    cond_parts = [c for c in (_extract_attr_value(attrs, ("v-if", "v-show")), extra_cond) if c]
    return UIActionSpec(
        name=label, handler=_extract_attr_value(attrs, _HANDLER_ATTRS),
        permission=_extract_permission(attrs, perm_directives), trigger_condition="; ".join(cond_parts),
        source_file=rel_path, source_line=line_no, container=container,
        status=status, origin=origin, widget_tag=widget_tag,
    )


def _scan_region_actions(
    region_text: str, *, rel_path: str, base_line: int, status: str,
    origin: str, widget_tag: str, perm_directives: Sequence[str], env: Dict[str, Any],
) -> List[UIActionSpec]:
    actions: List[UIActionSpec] = []
    stack: List[Tuple[str, str, bool]] = []
    open_btn: Optional[Tuple[str, Dict[str, Optional[str]], int, int, str, bool]] = None

    for m in _TAG_TOKEN_RE.finditer(region_text):
        is_close, tag_name, attr_str, is_self_close = bool(m.group(1)), m.group(2), m.group(3) or "", bool(m.group(4))
        tag_low = tag_name.lower()

        if open_btn is not None:
            if is_close and tag_low == open_btn[0]:
                _, b_attrs, b_line, b_body_start, b_container, b_hidden = open_btn
                open_btn = None
                if not b_hidden:
                    act = _make_action(region_text[b_body_start : m.start()], b_attrs, rel_path, b_line, b_container, status, origin, widget_tag, perm_directives, env)
                    if act:
                        actions.append(act)
            continue

        if is_close:
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx][0] == tag_low:
                    del stack[idx:]
                    break
            continue

        attrs = _parse_attrs(attr_str)
        vif_expr = _extract_attr_value(attrs, ("v-if",))
        static_vif = _eval_static_bool(vif_expr, env) if (origin == "widget" and vif_expr) else None
        parent_hidden = any(item[2] for item in stack)
        widget_private = origin == "widget" and (
            any(k.lower() in _POPUP_VIS_ATTRS for k in attrs)
            or "v-for" in attrs
            or (bool(vif_expr) and static_vif is None and ("==" in vif_expr or "!=" in vif_expr))
        )
        this_hidden = parent_hidden or (static_vif is False) or widget_private
        outer_title = next((item[1] for item in reversed(stack) if item[1] and not item[1].startswith("插槽:")), "")
        inner_slot = next((item[1] for item in reversed(stack) if item[1] and item[1].startswith("插槽:")), "")
        cur_container = f"{outer_title} > {inner_slot[3:]}" if (outer_title and inner_slot) else (outer_title or inner_slot)

        if _is_button_tag(tag_name):
            line_no = base_line + region_text[: m.start()].count("\n")
            if static_vif is True and "v-if" in attrs:
                attrs = {k: v for k, v in attrs.items() if k != "v-if"}
            if is_self_close:
                if not this_hidden:
                    act = _make_action("", attrs, rel_path, line_no, cur_container, status, origin, widget_tag, perm_directives, env)
                    if act:
                        actions.append(act)
            else:
                open_btn = (tag_low, attrs, line_no, m.end(), cur_container, this_hidden)
            continue

        if not is_self_close and tag_low not in _VOID_HTML_TAGS:
            stack.append((tag_low, _container_label_from_tag(tag_name, attrs), this_hidden))

    return actions


def extract_markup_actions(
    markup_text: str, *, rel_path: str, line_offset: int = 1,
    permission_directives: Optional[Iterable[str]] = None,
    origin: str = "local", widget_tag: str = "", prop_env: Optional[Dict[str, Any]] = None,
) -> List[UIActionSpec]:
    """Extract active and commented UI buttons from HTML/Vue/Svelte/FXML/XAML/WXML markup."""
    if not markup_text:
        return []
    perm_dirs = tuple(dict.fromkeys([*DEFAULT_PERMISSION_DIRECTIVES, *(d.strip() for d in (permission_directives or ()) if d and d.strip())]))
    env = dict(prop_env or {})
    actions = _scan_region_actions(
        strip_html_comments(markup_text), rel_path=rel_path, base_line=line_offset,
        status="active", origin=origin, widget_tag=widget_tag, perm_directives=perm_dirs, env=env,
    )
    if origin == "local" and "<!--" in markup_text:
        for cm in _HTML_COMMENT_RE.finditer(markup_text):
            c_body = cm.group(1)
            if "<" not in c_body or "button" not in c_body.lower():
                continue
            c_line = line_offset + markup_text[: cm.start(1)].count("\n")
            actions.extend(_scan_region_actions(
                c_body, rel_path=rel_path, base_line=c_line, status="commented",
                origin="local", widget_tag="", perm_directives=perm_dirs, env={},
            ))
    return actions


def iter_custom_tag_mounts(active_tpl: str) -> List[Tuple[str, str, str]]:
    """Yield `(tag_lower, attr_str, enclosing_container)` for hyphenated custom component tags."""
    if not active_tpl or "<" not in active_tpl:
        return []
    mounts: List[Tuple[str, str, str]] = []
    stack: List[Tuple[str, str]] = []
    for m in _TAG_TOKEN_RE.finditer(active_tpl):
        is_close, tag_name, attr_str, is_self_close = bool(m.group(1)), m.group(2), m.group(3) or "", bool(m.group(4))
        tag_low = tag_name.lower()
        if is_close:
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx][0] == tag_low:
                    del stack[idx:]
                    break
            continue
        outer = next((lbl for _, lbl in reversed(stack) if lbl and not lbl.startswith("插槽:")), "")
        if "-" in tag_low:
            mounts.append((tag_low, attr_str, outer))
        if not is_self_close and tag_low not in _VOID_HTML_TAGS:
            stack.append((tag_low, _container_label_from_tag(tag_name, _parse_attrs(attr_str))))
    return mounts


def extract_permission_codes_from_markup(
    markup_text: str,
    permission_directives: Optional[Iterable[str]] = None,
) -> List[str]:
    """Extract permission codes from active markup (excluding HTML comments)."""
    active = strip_html_comments(markup_text)
    if not active:
        return []
    dirs = tuple(dict.fromkeys([*DEFAULT_PERMISSION_DIRECTIVES, *(d.strip() for d in (permission_directives or ()) if d and d.strip())]))
    alt = "|".join(re.escape(d) for d in dirs)
    pat = re.compile(rf"""\b(?:{alt})\s*=\s*(?:"'([^']+)'"|'([^']+)'|"([^"]+)")""", re.IGNORECASE)
    out: List[str] = []
    seen: Set[str] = set()
    for m in pat.finditer(active):
        pc = _unquote_literal(next((g for g in m.groups() if g), "").strip())
        if pc and pc not in seen:
            seen.add(pc)
            out.append(pc)
    return out
