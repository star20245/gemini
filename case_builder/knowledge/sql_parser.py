"""Pure, dependency-free SQL lexical helpers shared by sql_mapping and dict_providers."""
from __future__ import annotations

import re
from typing import Dict, List, Optional


def iter_sql_statements(content: str) -> List[str]:
    """按引号外、注释外的分号切分 SQL 语句，避免字符串内的 ';' 截断 INSERT"""
    stmts: List[str] = []
    buf: List[str] = []
    in_quote: Optional[str] = None
    i = 0
    n = len(content)
    while i < n:
        ch = content[i]
        if in_quote:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(content[i + 1])
                i += 2
                continue
            if ch == in_quote:
                if i + 1 < n and content[i + 1] == in_quote:
                    buf.append(content[i + 1])
                    i += 2
                    continue
                in_quote = None
            i += 1
            continue

        # 行注释 -- ... 或 MySQL # ...
        if (ch == "-" and i + 1 < n and content[i + 1] == "-") or ch == "#":
            nl = content.find("\n", i)
            if nl == -1:
                break
            buf.append("\n")
            i = nl + 1
            continue
        # 块注释 /* ... */
        if ch == "/" and i + 1 < n and content[i + 1] == "*":
            end_c = content.find("*/", i + 2)
            if end_c == -1:
                break
            buf.append(" ")
            i = end_c + 2
            continue

        if ch in ("'", '"'):
            in_quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                stmts.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        stmts.append(tail)
    return stmts


def split_sql_values(tuple_text: str, *, preserve_literals: bool = False) -> List[str]:
    """切分 SQL VALUES 括号内的字面量列表，兼容引号内逗号、函数括号、'' 与 \\' 转义"""
    vals: List[str] = []
    buf: List[str] = []
    in_quote: Optional[str] = None
    paren_depth = 0
    token_start = 0
    i = 0
    n = len(tuple_text)
    while i < n:
        ch = tuple_text[i]
        if in_quote:
            if ch == "\\" and i + 1 < n:
                buf.append(tuple_text[i + 1])
                i += 2
                continue
            if ch == in_quote:
                if i + 1 < n and tuple_text[i + 1] == in_quote:
                    buf.append(ch)
                    i += 2
                    continue
                in_quote = None
            else:
                buf.append(ch)
        else:
            if ch in ("'", '"'):
                in_quote = ch
            elif ch == "(":
                paren_depth += 1
                buf.append(ch)
            elif ch == ")" and paren_depth > 0:
                paren_depth -= 1
                buf.append(ch)
            elif ch == "," and paren_depth == 0:
                token = tuple_text[token_start:i] if preserve_literals else "".join(buf)
                vals.append(token.strip())
                token_start = i + 1
                buf = []
            else:
                buf.append(ch)
        i += 1
    if preserve_literals:
        vals.append(tuple_text[token_start:].strip())
        return vals
    if buf or tuple_text.endswith(","):
        vals.append("".join(buf).strip())
    return [v.strip("'\"` ") for v in vals]


def extract_sql_value_tuples(values_blob: str) -> List[str]:
    """提取 SQL VALUES 后的每个顶层 (...) 元组，兼容 NOW()/CONCAT(...) 嵌套括号、'' 与 \\' 转义"""
    tuples: List[str] = []
    in_quote: Optional[str] = None
    depth = 0
    start_idx = -1
    i = 0
    n = len(values_blob)
    while i < n:
        ch = values_blob[i]
        if in_quote:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == in_quote:
                if i + 1 < n and values_blob[i + 1] == in_quote:
                    i += 2
                    continue
                in_quote = None
        else:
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
    """从 CREATE TABLE 语句提取表列顺序（平衡括号提取，兼容 COMMENT 内含括号与 mysqldump）"""
    for stmt in iter_sql_statements(content):
        m = re.match(
            r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"']?(?:[A-Za-z0-9_]+\.)?([A-Za-z0-9_]+)[`\"']?\s*\(",
            stmt,
            re.IGNORECASE,
        )
        if not m:
            continue
        tname = m.group(1).lower()
        open_pos = m.end() - 1
        depth = 0
        in_q: Optional[str] = None
        close_pos = -1
        idx = open_pos
        while idx < len(stmt):
            ch = stmt[idx]
            if in_q:
                if ch == "\\" and idx + 1 < len(stmt):
                    idx += 2
                    continue
                if ch == in_q:
                    if idx + 1 < len(stmt) and stmt[idx + 1] == in_q:
                        idx += 2
                        continue
                    in_q = None
            else:
                if ch in ("'", '"'):
                    in_q = ch
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        close_pos = idx
                        break
            idx += 1
        if close_pos == -1:
            continue
        body = stmt[open_pos + 1:close_pos]
        cols: List[str] = []
        for raw_item in split_sql_values(body):
            line = raw_item.strip()
            if not line:
                continue
            upper = line.upper()
            if upper.startswith(("PRIMARY ", "KEY ", "INDEX ", "UNIQUE ", "CONSTRAINT ", "FULLTEXT ", "FOREIGN ", "CHECK ")):
                continue
            cm = re.match(r"^[`\"']?([A-Za-z_][A-Za-z0-9_]*)[`\"']?\s+[A-Za-z]", line)
            if cm:
                cols.append(cm.group(1).lower())
        if cols:
            schemas[tname] = cols
