"""Pure, dependency-free SQL lexical helpers shared by sql_mapping and dict_providers."""
from __future__ import annotations

import re
from typing import Dict, List, Optional


def _step_quote(text: str, i: int, in_quote: Optional[str]) -> tuple[Optional[str], int, str]:
    """Consume one quoted char or escaped quote sequence; returns (next_quote, next_idx, decoded_char)."""
    ch = text[i]
    if ch == "\\" and i + 1 < len(text):
        return in_quote, i + 2, text[i + 1]
    if ch == in_quote:
        if i + 1 < len(text) and text[i + 1] == in_quote:
            return in_quote, i + 2, ch
        return None, i + 1, ""
    return in_quote, i + 1, ch


def iter_sql_statements(content: str) -> List[str]:
    """Split SQL script by semicolons outside quotes and comments."""
    stmts: List[str] = []
    buf: List[str] = []
    in_quote: Optional[str] = None
    i, n = 0, len(content)
    while i < n:
        ch = content[i]
        if in_quote:
            nxt_q, nxt_i, _ = _step_quote(content, i, in_quote)
            buf.append(content[i:nxt_i])
            in_quote, i = nxt_q, nxt_i
            continue
        if (ch == "-" and i + 1 < n and content[i + 1] == "-") or ch == "#":
            nl = content.find("\n", i)
            if nl == -1:
                break
            buf.append("\n")
            i = nl + 1
            continue
        if ch == "/" and i + 1 < n and content[i + 1] == "*":
            end_c = content.find("*/", i + 2)
            if end_c == -1:
                break
            buf.append(" ")
            i = end_c + 2
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch == ";":
            if stmt := "".join(buf).strip():
                stmts.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if tail := "".join(buf).strip():
        stmts.append(tail)
    return stmts


def split_sql_values(tuple_text: str, *, preserve_literals: bool = False) -> List[str]:
    """Split SQL value/column items outside quotes and nested parentheses."""
    vals: List[str] = []
    buf: List[str] = []
    in_quote: Optional[str] = None
    depth, tok_start, i, n = 0, 0, 0, len(tuple_text)
    while i < n:
        ch = tuple_text[i]
        if in_quote:
            in_quote, i, dec = _step_quote(tuple_text, i, in_quote)
            if dec:
                buf.append(dec)
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")" and depth > 0:
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            vals.append((tuple_text[tok_start:i] if preserve_literals else "".join(buf)).strip())
            tok_start, buf = i + 1, []
        else:
            buf.append(ch)
        i += 1
    if preserve_literals:
        vals.append(tuple_text[tok_start:].strip())
        return vals
    if buf or tuple_text.endswith(","):
        vals.append("".join(buf).strip())
    return [v.strip("'\"` ") for v in vals]


def extract_sql_value_tuples(values_blob: str) -> List[str]:
    """Extract top-level (...) tuples from SQL VALUES payload, quote-aware."""
    tuples: List[str] = []
    in_quote: Optional[str] = None
    depth, start_idx, i, n = 0, -1, 0, len(values_blob)
    while i < n:
        ch = values_blob[i]
        if in_quote:
            in_quote, i, _ = _step_quote(values_blob, i, in_quote)
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch == "(":
            if depth == 0:
                start_idx = i + 1
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
            if depth == 0 and start_idx != -1:
                tuples.append(values_blob[start_idx:i])
                start_idx = -1
        i += 1
    return tuples


def collect_create_table_schemas(content: str, schemas: Dict[str, List[str]]) -> None:
    """Extract lowercase physical column lists from CREATE TABLE statements."""
    _skip = ("PRIMARY ", "KEY ", "INDEX ", "UNIQUE ", "CONSTRAINT ", "FULLTEXT ", "FOREIGN ", "CHECK ")
    for stmt in iter_sql_statements(content):
        m = re.match(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"']?(?:[A-Za-z0-9_]+\.)?([A-Za-z0-9_]+)[`\"']?\s*\(", stmt, re.I)
        if not m:
            continue
        body_tuples = extract_sql_value_tuples(stmt[m.end() - 1:])
        if not body_tuples:
            continue
        cols: List[str] = []
        for raw_item in split_sql_values(body_tuples[0]):
            line = raw_item.strip()
            if not line or line.upper().startswith(_skip):
                continue
            if cm := re.match(r"^[`\"']?([A-Za-z_][A-Za-z0-9_]*)[`\"']?\s+[A-Za-z]", line):
                cols.append(cm.group(1).lower())
        if cols:
            schemas[m.group(1).lower()] = cols
