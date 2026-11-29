import json
import logging
import os
import re
from typing import Dict, List, Optional, Tuple

from .base import (
    DictCatalog,
    DictDefinition,
    DictItem,
    IDictProvider,
    MenuNode,
    RoleBinding,
    RuntimeConfigSpec,
    WorkflowSpec,
)

logger = logging.getLogger(__name__)


class StaticRepoDictProvider(IDictProvider):
    """
    零配置仓库静态字典扫描器 (兜底层)
    通用扫描工程内的潜在静态枚举来源:
    1. SQL 初始化/迁移脚本中的字典表 INSERT 语句
    2. Java / Kotlin Enum 类中的 (code, label) 常量
    3. 前端 *dict*/*enum*/*constant* 文件中的静态数组或键值映射
    """

    IGNORE_DIRS = {
        "node_modules", "dist", "build", "target", ".git",
        ".codegraph", "__pycache__", ".venv", "venv"
    }

    def load(self, project_root: str) -> DictCatalog:
        catalog = DictCatalog()
        if not project_root or not os.path.isdir(project_root):
            return catalog

        sql_files: List[str] = []
        for root, dirs, files in os.walk(project_root):
            dirs[:] = [
                d for d in dirs
                if d not in self.IGNORE_DIRS and not d.startswith("output_cases")
            ]
            for fname in sorted(files):
                fpath = os.path.join(root, fname)
                lower = fname.lower()
                if lower.endswith(".sql"):
                    sql_files.append(fpath)
                elif lower.endswith((".java", ".kt")) and ("enum" in lower or "dict" in lower):
                    self._scan_jvm_enum_file(fpath, catalog)
                elif lower.endswith((".js", ".ts")) and any(k in lower for k in ("dict", "enum", "constant")):
                    self._scan_js_dict_file(fpath, catalog)

        # 三阶段跨文件 SQL 解析: 1) CREATE TABLE 列顺序 (兼容 mysqldump) -> 2) INSERT 字典/菜单/角色/角色菜单关联 -> 3) UPDATE 回放与角色绑定聚合
        if sql_files:
            table_schemas: Dict[str, List[str]] = {}
            role_id_map: Dict[str, RoleBinding] = {}
            role_menu_pairs: List[Tuple[str, str]] = []
            pending_updates: List[Tuple[str, str, str, str, str]] = []
            menu_table_names: set = set()
            dict_id_to_code: Dict[str, str] = {}

            sql_contents: List[str] = []
            for fpath in sql_files:
                try:
                    with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                        content = f.read()
                    sql_contents.append(content)
                    self._collect_create_table_schemas(content, table_schemas)
                except Exception:
                    continue

            for content in sql_contents:
                self._scan_sql_content(
                    content, catalog, table_schemas, role_id_map, role_menu_pairs,
                    pending_updates, menu_table_names=menu_table_names, dict_id_to_code=dict_id_to_code
                )

            # 回放 UPDATE 菜单显隐/停用语句 (仅限已识别为菜单表的表名，避免误伤 sys_user 等业务表)
            if pending_updates and catalog.menus and menu_table_names:
                self._apply_menu_updates(catalog, pending_updates, menu_table_names=menu_table_names)

            # 将 (role_id, menu_id) 关联表解析为 RoleBinding.target_menus
            if role_menu_pairs and role_id_map and catalog.menus:
                menu_by_id = {m.menu_id: m for m in catalog.menus if m.menu_id}
                for rid, mid in role_menu_pairs:
                    rb = role_id_map.get(rid)
                    mn = menu_by_id.get(mid)
                    if not rb or not mn:
                        continue
                    target = (mn.url if mn.url and mn.url != "#" else "") or mn.menu_code or mn.menu_name
                    if target and target not in rb.target_menus:
                        rb.target_menus.append(target)

        # 全仓库扫描完毕后再清理没有 items 的字典主表空占位 (避免跨 SQL 文件丢失 dict_name)
        catalog.dictionaries = {
            k: v for k, v in catalog.dictionaries.items() if v.items
        }
        return catalog

    @staticmethod
    def _iter_sql_statements(content: str) -> List[str]:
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

    @classmethod
    def _collect_create_table_schemas(cls, content: str, schemas: Dict[str, List[str]]) -> None:
        """从 CREATE TABLE 语句提取表列顺序（平衡括号提取，兼容 COMMENT 内含括号与 mysqldump）"""
        for stmt in cls._iter_sql_statements(content):
            m = re.match(
                r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"']?(?:[A-Za-z0-9_]+\.)?([A-Za-z0-9_]+)[`\"']?\s*\(",
                stmt,
                re.IGNORECASE
            )
            if not m:
                continue
            tname = m.group(1).lower()
            open_pos = m.end() - 1
            # 平衡括号定位表体结束位置，忽略字符串字面量内的括号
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
            for raw_item in cls._split_sql_values(body):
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

    @staticmethod
    def _extract_sql_value_tuples(values_blob: str) -> List[str]:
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

    @staticmethod
    def _split_sql_values(tuple_text: str) -> List[str]:
        """切分 SQL VALUES 括号内的字面量列表，兼容引号内逗号、函数括号、'' 与 \\' 转义"""
        vals: List[str] = []
        buf: List[str] = []
        in_quote: Optional[str] = None
        paren_depth = 0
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
                    vals.append("".join(buf).strip())
                    buf = []
                else:
                    buf.append(ch)
            i += 1
        if buf or tuple_text.endswith(","):
            vals.append("".join(buf).strip())
        return [v.strip("'\"` ") for v in vals]

    def _scan_sql_content(
        self,
        content: str,
        catalog: DictCatalog,
        table_schemas: Dict[str, List[str]],
        role_id_map: Dict[str, RoleBinding],
        role_menu_pairs: List[Tuple[str, str]],
        pending_updates: List[Tuple[str, str, str, str, str]],
        menu_table_names: Optional[set] = None,
        dict_id_to_code: Optional[Dict[str, str]] = None,
    ) -> None:
        insert_with_cols = re.compile(
            r"INSERT\s+(?:IGNORE\s+)?INTO\s+[`\"']?(?:[A-Za-z0-9_]+\.)?([A-Za-z0-9_]+)[`\"']?\s*"
            r"\(([^)]+)\)\s*VALUES\s*([\s\S]+)$",
            re.IGNORECASE
        )
        insert_no_cols = re.compile(
            r"INSERT\s+(?:IGNORE\s+)?INTO\s+[`\"']?(?:[A-Za-z0-9_]+\.)?([A-Za-z0-9_]+)[`\"']?\s*"
            r"VALUES\s*([\s\S]+)$",
            re.IGNORECASE
        )
        update_pat = re.compile(
            r"UPDATE\s+[`\"']?(?:[A-Za-z0-9_]+\.)?([A-Za-z0-9_]+)[`\"']?\s+SET\s+"
            r"([\s\S]+?)\s+WHERE\s+([\s\S]+)$",
            re.IGNORECASE
        )

        for stmt in self._iter_sql_statements(content):
            up_m = update_pat.match(stmt)
            if up_m:
                tname_u = up_m.group(1).lower()
                set_clause = up_m.group(2)
                where_clause = up_m.group(3)
                where_m = re.search(r"[`\"']?([A-Za-z0-9_]+)[`\"']?\s*=\s*['\"]?([^'\"\s;]+)['\"]?", where_clause)
                if where_m:
                    wcol, wval = where_m.group(1).lower(), where_m.group(2).strip()
                    for assign in re.finditer(r"[`\"']?([A-Za-z0-9_]+)[`\"']?\s*=\s*['\"]?([^'\"\s,;]+)['\"]?", set_clause):
                        pending_updates.append((tname_u, assign.group(1).lower(), assign.group(2).strip(), wcol, wval))
                continue

            m = insert_with_cols.match(stmt)
            if m:
                table_name = (m.group(1) or "").lower()
                cols = [c.strip(" `\"'\r\n\t").lower() for c in m.group(2).split(",")]
                values_blob = m.group(3)
            else:
                m2 = insert_no_cols.match(stmt)
                if not m2:
                    continue
                table_name = (m2.group(1) or "").lower()
                cols = table_schemas.get(table_name, [])
                if not cols:
                    continue
                values_blob = m2.group(2)

            tuples = self._extract_sql_value_tuples(values_blob)
            if not tuples:
                continue

            # 1. 字典语义识别 (兼容单表 dict_code 与 主子表 dict_id 外键关联)
            if "dict" in table_name or any(c in cols for c in ("dict_code", "dict_type", "dic_code", "dict_eng", "dict_id")):
                self._ingest_sql_dict_rows(cols, tuples, catalog, dict_id_to_code=dict_id_to_code)

            # 2. 菜单树语义识别 (不绑表名，但记录表名以隔离 UPDATE 回放)
            before_menus = len(catalog.menus)
            is_menu_tbl = self._ingest_sql_menu_rows(cols, tuples, catalog)
            if (is_menu_tbl or len(catalog.menus) > before_menus) and menu_table_names is not None and table_name:
                menu_table_names.add(table_name)

            # 3. 角色语义识别 (含 role_id 记录以便与角色-菜单关联表对齐)
            self._ingest_sql_role_rows(cols, tuples, catalog, role_id_map)

            # 4. 角色-菜单关联表语义识别 (不绑表名: 同时含 role_id 与 menu_id/res_id)
            self._ingest_sql_role_menu_rows(cols, tuples, role_menu_pairs)

    @staticmethod
    def _apply_menu_updates(
        catalog: DictCatalog,
        updates: List[Tuple[str, str, str, str, str]],
        menu_table_names: Optional[set] = None
    ) -> None:
        """回放 SQL 中的 UPDATE 菜单显隐/删除语句 (仅限已识别为菜单表的 UPDATE，防跨表误删)"""
        for tname, set_col, set_val, where_col, where_val in updates:
            if menu_table_names is not None and tname not in menu_table_names:
                continue
            if set_col not in ("display_flag", "visible", "is_visible", "del_flag", "status"):
                continue
            wv = where_val.strip().lower()
            sv = set_val.strip().lower()
            kept: List[MenuNode] = []
            for mn in catalog.menus:
                matched = (
                    (where_col in ("menu_code", "code") and (mn.menu_code or "").lower() == wv)
                    or (where_col in ("menu_id", "id") and (mn.menu_id or "").lower() == wv)
                    or (where_col in ("menu_name", "title", "name") and (mn.menu_name or "").lower() == wv)
                    or (where_col in ("url", "path") and (mn.url or "").lower() == wv)
                )
                if matched:
                    if set_col == "del_flag" and sv in ("1", "2", "true"):
                        continue
                    if set_col == "visible":
                        mn.visible = sv not in ("1", "false", "n", "no")
                    elif set_col in ("display_flag", "is_visible"):
                        mn.visible = sv not in ("0", "false", "n", "no")
                    elif set_col == "status" and sv in ("disabled", "inactive", "deleted"):
                        mn.visible = False
                kept.append(mn)
            catalog.menus = kept

    def _ingest_sql_dict_rows(
        self,
        cols: List[str],
        tuples: List[str],
        catalog: DictCatalog,
        dict_id_to_code: Optional[Dict[str, str]] = None
    ) -> None:
        code_idx = self._find_col_index(cols, ("dict_code", "dict_type", "type_code", "dic_code", "dict_eng"))
        fk_idx = self._find_col_index(cols, ("dict_id", "type_id"))
        id_idx = self._find_col_index(cols, ("id", "dict_id"))
        val_idx = self._find_col_index(cols, ("item_value", "dict_value", "code_value", "val", "value", "item_code"))
        lbl_idx = self._find_col_index(cols, ("item_name", "dict_label", "item_label", "code_name", "label", "name"))
        dname_idx = self._find_col_index(cols, ("dict_name", "dict_chn", "type_name"))
        del_idx = self._find_col_index(cols, ("del_flag", "is_deleted", "deleted"))
        status_idx = self._find_col_index(cols, ("status",))

        def _is_inactive(vals: List[str]) -> bool:
            if del_idx is not None and del_idx < len(vals) and vals[del_idx].strip().lower() in ("1", "2", "true"):
                return True
            if status_idx is not None and status_idx < len(vals) and vals[status_idx].strip().lower() in ("disabled", "inactive", "deleted"):
                return True
            return False

        # 若是字典主表 (只有 dict_code 和 dict_name，无 item_value)
        if code_idx is not None and val_idx is None and dname_idx is not None:
            for t in tuples:
                vals = self._split_sql_values(t)
                if max(code_idx, dname_idx) < len(vals) and not _is_inactive(vals):
                    dcode = vals[code_idx]
                    dname = vals[dname_idx]
                    if dcode and dcode.upper() != "NULL":
                        if dict_id_to_code is not None and id_idx is not None and id_idx < len(vals):
                            did = vals[id_idx]
                            if did and did.upper() != "NULL":
                                dict_id_to_code[did] = dcode
                        existing = catalog.get(dcode)
                        if existing:
                            if not existing.dict_name:
                                existing.dict_name = dname
                        else:
                            catalog.dictionaries[dcode] = DictDefinition(
                                dict_code=dcode, dict_name=dname, items=[], source="REPO_STATIC"
                            )
            return

        if val_idx is None or lbl_idx is None:
            return
        if code_idx is None and (fk_idx is None or not dict_id_to_code):
            return

        for t in tuples:
            vals = self._split_sql_values(t)
            req_idx = max(i for i in (code_idx, fk_idx if code_idx is None else None, val_idx, lbl_idx) if i is not None)
            if req_idx >= len(vals) or _is_inactive(vals):
                continue
            dcode = vals[code_idx] if code_idx is not None else (dict_id_to_code or {}).get(vals[fk_idx], "")
            ival = vals[val_idx]
            ilbl = vals[lbl_idx]
            if not dcode or dcode.upper() == "NULL" or not ival or ival.upper() == "NULL":
                continue
            defn = catalog.get(dcode)
            if not defn:
                defn = DictDefinition(dict_code=dcode, items=[], source="REPO_STATIC")
                catalog.dictionaries[dcode] = defn
            if not any(it.value == ival for it in defn.items):
                defn.items.append(DictItem(value=ival, label=ilbl or ival))

    def _ingest_sql_menu_rows(self, cols: List[str], tuples: List[str], catalog: DictCatalog) -> bool:
        id_idx = self._find_col_index(cols, ("menu_id", "res_id", "resource_id", "nav_id", "id"))
        parent_idx = self._find_col_index(cols, ("parent_id", "pid", "parent_menu_id", "p_id"))
        name_idx = self._find_col_index(cols, ("menu_name", "res_name", "resource_name", "nav_name", "title", "label", "name"))
        url_idx = self._find_col_index(cols, ("url", "route_path", "menu_url", "path", "component"))
        code_idx = self._find_col_index(cols, ("menu_code", "res_code", "perms", "menu_key", "code"))
        if id_idx is None or parent_idx is None or name_idx is None or (url_idx is None and code_idx is None):
            return False
        # 避免把普通分类树表误判为系统菜单 (至少需具备菜单特征列之一)
        if not any(c in cols for c in ("menu_id", "menu_name", "menu_code", "menu_url", "route_path", "component", "url", "perms")):
            return False

        order_idx = self._find_col_index(cols, ("menu_order", "order_num", "sort_order", "sort", "seq"))
        vis_idx = self._find_col_index(cols, ("display_flag", "is_visible", "visible"))
        type_idx = self._find_col_index(cols, ("menu_type", "res_type"))
        del_idx = self._find_col_index(cols, ("del_flag", "is_deleted", "deleted"))
        status_idx = self._find_col_index(cols, ("status",))

        existing_ids = {m.menu_id for m in catalog.menus if m.menu_id}
        for t in tuples:
            vals = self._split_sql_values(t)
            req_max = max(idx for idx in (id_idx, parent_idx, name_idx, url_idx, code_idx) if idx is not None)
            if req_max >= len(vals):
                continue
            mid = vals[id_idx]
            mname = vals[name_idx]
            if not mid or mid.upper() == "NULL" or not mname or mname.upper() == "NULL":
                continue
            if mid in existing_ids:
                continue
            # 跳过逻辑删除行与纯按钮权限行 (如若依 menu_type = 'F')
            if del_idx is not None and del_idx < len(vals):
                if vals[del_idx].strip().lower() in ("1", "2", "true"):
                    continue
            if status_idx is not None and status_idx < len(vals):
                if vals[status_idx].strip().lower() in ("disabled", "inactive", "deleted"):
                    continue
            if type_idx is not None and type_idx < len(vals):
                if vals[type_idx].upper() in ("F", "BUTTON", "BTN"):
                    continue

            pid = vals[parent_idx] if vals[parent_idx].upper() != "NULL" else ""
            murl = vals[url_idx] if (url_idx is not None and vals[url_idx].upper() != "NULL") else ""
            mcode = vals[code_idx] if (code_idx is not None and vals[code_idx].upper() != "NULL") else ""

            order_val = 0
            if order_idx is not None and order_idx < len(vals):
                try:
                    order_val = int(vals[order_idx])
                except ValueError:
                    order_val = 0

            visible = True
            if vis_idx is not None and vis_idx < len(vals):
                vraw = vals[vis_idx].strip().lower()
                # display_flag='0' 表示隐藏，'1' 表示可见；若依 visible='0' 表示显示、'1' 表示隐藏
                vis_col = cols[vis_idx]
                if vis_col == "visible":
                    visible = vraw not in ("1", "false", "n", "no")
                else:
                    visible = vraw not in ("0", "false", "n", "no")

            existing_ids.add(mid)
            catalog.menus.append(MenuNode(
                menu_id=mid,
                parent_id=pid,
                menu_name=mname,
                menu_code=mcode,
                url=murl,
                order=order_val,
                visible=visible,
                source="REPO_STATIC"
            ))
        return True

    def _ingest_sql_role_rows(
        self,
        cols: List[str],
        tuples: List[str],
        catalog: DictCatalog,
        role_id_map: Optional[Dict[str, RoleBinding]] = None
    ) -> None:
        rname_idx = self._find_col_index(cols, ("role_name", "rolename"))
        if rname_idx is None:
            return
        rid_idx = self._find_col_index(cols, ("role_id", "roleid", "id"))
        rcode_idx = self._find_col_index(cols, ("role_code", "role_key", "code"))
        del_idx = self._find_col_index(cols, ("del_flag", "is_deleted", "deleted"))
        status_idx = self._find_col_index(cols, ("status",))
        existing = {r.role_name.lower(): r for r in catalog.roles}
        for t in tuples:
            vals = self._split_sql_values(t)
            if rname_idx >= len(vals):
                continue
            if del_idx is not None and del_idx < len(vals) and vals[del_idx].strip().lower() in ("1", "2", "true"):
                continue
            if status_idx is not None and status_idx < len(vals) and vals[status_idx].strip().lower() in ("disabled", "inactive", "deleted"):
                continue
            rname = vals[rname_idx]
            if not rname or rname.upper() == "NULL":
                continue
            rid = vals[rid_idx] if (rid_idx is not None and rid_idx < len(vals) and vals[rid_idx].upper() != "NULL") else ""
            if rname.lower() in existing:
                if role_id_map is not None and rid:
                    role_id_map[rid] = existing[rname.lower()]
                continue
            rcode = vals[rcode_idx] if (rcode_idx is not None and rcode_idx < len(vals) and vals[rcode_idx].upper() != "NULL") else ""
            rb = RoleBinding(
                role_name=rname,
                role_code=rcode,
                source="REPO_STATIC"
            )
            existing[rname.lower()] = rb
            catalog.roles.append(rb)
            if role_id_map is not None and rid:
                role_id_map[rid] = rb

    def _ingest_sql_role_menu_rows(
        self,
        cols: List[str],
        tuples: List[str],
        role_menu_pairs: List[Tuple[str, str]]
    ) -> None:
        """语义识别角色-菜单关联表 (同时含 role_id 与 menu_id/res_id 列，且不含 role_name/menu_name)"""
        if any(c in cols for c in ("role_name", "menu_name", "title")):
            return
        rid_idx = self._find_col_index(cols, ("role_id", "roleid"))
        mid_idx = self._find_col_index(cols, ("menu_id", "menuid", "res_id", "resource_id", "permission_id"))
        if rid_idx is None or mid_idx is None:
            return
        for t in tuples:
            vals = self._split_sql_values(t)
            if max(rid_idx, mid_idx) >= len(vals):
                continue
            rid = vals[rid_idx]
            mid = vals[mid_idx]
            if rid and rid.upper() != "NULL" and mid and mid.upper() != "NULL":
                role_menu_pairs.append((rid, mid))

    @staticmethod
    def _find_col_index(cols: List[str], candidates: Tuple[str, ...]) -> Optional[int]:
        for cand in candidates:
            if cand in cols:
                return cols.index(cand)
        return None

    def _scan_jvm_enum_file(self, fpath: str, catalog: DictCatalog) -> None:
        try:
            with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
        except Exception:
            return

        enum_m = re.search(r"\benum\s+([A-Za-z_][A-Za-z0-9_]*)\s*\{([\s\S]*?);", content)
        if not enum_m:
            return
        enum_name = enum_m.group(1)
        body = enum_m.group(2)

        items: List[DictItem] = []
        # 匹配 CONST_NAME("1", "送审版") 或 CONST_NAME(1, "送审版")
        for cm in re.finditer(
            r'\b([A-Z][A-Z0-9_]*)\s*\(\s*["\']?([^"\',)\s]+)["\']?\s*,\s*["\']([^"\']+)["\']',
            body
        ):
            items.append(DictItem(value=cm.group(2).strip(), label=cm.group(3).strip()))

        if not items:
            return

        # 转为 UPPER_SNAKE_CASE，例如 VersionTypeEnum -> VERSION_TYPE
        stem = re.sub(r"(?:Enum|Dict)$", "", enum_name)
        snake = re.sub(r"(?<!^)(?=[A-Z])", "_", stem).upper()
        if snake and snake not in catalog.dictionaries:
            catalog.dictionaries[snake] = DictDefinition(
                dict_code=snake,
                dict_name=enum_name,
                items=items,
                source="REPO_STATIC"
            )

    def _scan_js_dict_file(self, fpath: str, catalog: DictCatalog) -> None:
        try:
            with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
        except Exception:
            return

        # 1. export const VERSION_TYPE = [{ value: '1', label: '送审版' }, ...]
        arr_pat = re.compile(
            r"(?:export\s+)?(?:const|let|var)\s+([A-Z][A-Z0-9_]{2,})\s*=\s*\[([\s\S]*?)\]",
            re.MULTILINE
        )
        for m in arr_pat.finditer(content):
            code = m.group(1)
            body = m.group(2)
            items: List[DictItem] = []
            for om in re.finditer(r"\{([^{}]+)\}", body):
                obj = om.group(1)
                vm = re.search(r"\bvalue\s*:\s*['\"`]([^'\"`]+)['\"`]", obj)
                lm = re.search(r"\b(?:label|text|name)\s*:\s*['\"`]([^'\"`]+)['\"`]", obj)
                if vm and lm:
                    items.append(DictItem(value=vm.group(1).strip(), label=lm.group(1).strip()))
            if items and code not in catalog.dictionaries:
                catalog.dictionaries[code] = DictDefinition(
                    dict_code=code, items=items, source="REPO_STATIC"
                )


class SnapshotDictProvider(IDictProvider):
    """
    外部标准 JSON 快照提供者 (主路径)
    支持 --dict-file (纯字典快照) 与 --context-file (扩展先验上下文包)
    """

    def __init__(self, dict_file: Optional[str] = None, context_file: Optional[str] = None):
        self.dict_file = dict_file
        self.context_file = context_file

    def load(self, project_root: str) -> DictCatalog:
        catalog = DictCatalog()
        if self.dict_file:
            self._load_json_path(self.dict_file, project_root, catalog, is_context=False)
        if self.context_file:
            self._load_json_path(self.context_file, project_root, catalog, is_context=True)
        return catalog

    def _load_json_path(
        self,
        raw_path: str,
        project_root: str,
        catalog: DictCatalog,
        is_context: bool
    ) -> None:
        path = raw_path if os.path.isabs(raw_path) else os.path.join(project_root, raw_path)
        if not os.path.isfile(path):
            logger.warning("[DictProvider] 指定的快照文件不存在，已跳过: %s", path)
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            logger.warning("[DictProvider] 解析快照文件失败 (%s): %s", path, e)
            return

        if is_context and isinstance(data, dict):
            dicts_payload = data.get("dictionaries")
            if dicts_payload is not None:
                self._ingest_dict_payload(dicts_payload, catalog)
            for cfg in data.get("runtime_configs") or []:
                if isinstance(cfg, dict) and cfg.get("key"):
                    catalog.runtime_configs.append(RuntimeConfigSpec.model_validate(cfg))
            if data.get("menus"):
                self._ingest_menus_payload(data["menus"], catalog)
            if data.get("roles"):
                self._ingest_roles_payload(data["roles"], catalog)
            if data.get("workflows"):
                self._ingest_workflows_payload(data["workflows"], catalog)
        else:
            # 即使传给 --dict-file 的文件包含顶层 dictionaries 包装，也兼容解析
            if isinstance(data, dict) and "dictionaries" in data and isinstance(data["dictionaries"], (dict, list)):
                self._ingest_dict_payload(data["dictionaries"], catalog)
                for cfg in data.get("runtime_configs") or []:
                    if isinstance(cfg, dict) and cfg.get("key"):
                        catalog.runtime_configs.append(RuntimeConfigSpec.model_validate(cfg))
                if data.get("menus"):
                    self._ingest_menus_payload(data["menus"], catalog)
                if data.get("roles"):
                    self._ingest_roles_payload(data["roles"], catalog)
                if data.get("workflows"):
                    self._ingest_workflows_payload(data["workflows"], catalog)
            else:
                self._ingest_dict_payload(data, catalog)

    def _ingest_menus_payload(self, payload, catalog: DictCatalog, parent_id: str = "") -> None:
        """支持扁平列表 [{id, parent_id, title, url, code}] 或嵌套树 [{title, url, children: [...]}]"""
        if not isinstance(payload, list):
            return
        for idx, item in enumerate(payload, 1):
            if not isinstance(item, dict):
                continue
            title = str(item.get("menu_name") or item.get("title") or item.get("name") or "").strip()
            if not title:
                continue
            mid = str(item.get("menu_id") or item.get("id") or f"ctx_{parent_id}_{idx}").strip()
            pid = str(item.get("parent_id") if item.get("parent_id") is not None else parent_id).strip()
            mcode = str(item.get("menu_code") or item.get("code") or "").strip()
            murl = str(item.get("url") or item.get("path") or "").strip()
            order_val = int(item.get("order", idx)) if str(item.get("order", "")).isdigit() else idx
            visible = bool(item.get("visible", True))
            catalog.menus.append(MenuNode(
                menu_id=mid,
                parent_id=pid,
                menu_name=title,
                menu_code=mcode,
                url=murl,
                order=order_val,
                visible=visible,
                source="CONTEXT_SNAPSHOT"
            ))
            if isinstance(item.get("children"), list) and item["children"]:
                self._ingest_menus_payload(item["children"], catalog, parent_id=mid)

    def _ingest_roles_payload(self, payload, catalog: DictCatalog) -> None:
        """支持 {'/path_or_code': ['角色A']} 或 [{'role_name': '角色A', 'menus': [...]}]"""
        if isinstance(payload, dict):
            role_to_menus: Dict[str, List[str]] = {}
            for target_menu, rlist in payload.items():
                if isinstance(rlist, str):
                    rlist = [rlist]
                if not isinstance(rlist, list):
                    continue
                for rname in rlist:
                    rn = str(rname).strip()
                    if rn:
                        role_to_menus.setdefault(rn, []).append(str(target_menu).strip())
            for rname, menus in role_to_menus.items():
                catalog.roles.append(RoleBinding(
                    role_name=rname,
                    target_menus=list(dict.fromkeys(menus)),
                    source="CONTEXT_SNAPSHOT"
                ))
        elif isinstance(payload, list):
            for item in payload:
                if not isinstance(item, dict):
                    continue
                rname = str(item.get("role_name") or item.get("name") or "").strip()
                if not rname:
                    continue
                rcode = str(item.get("role_code") or item.get("code") or "").strip()
                tmenus = [str(x).strip() for x in (item.get("target_menus") or item.get("menus") or []) if str(x).strip()]
                perms = [str(x).strip() for x in (item.get("permissions") or []) if str(x).strip()]
                catalog.roles.append(RoleBinding(
                    role_name=rname,
                    role_code=rcode,
                    target_menus=tmenus,
                    permissions=perms,
                    source="CONTEXT_SNAPSHOT"
                ))

    def _ingest_workflows_payload(self, payload, catalog: DictCatalog) -> None:
        """支持 [{workflow_code, workflow_name, trigger_menus, nodes, transitions, description}] 或 {code: {...}}"""
        items: List[dict] = []
        if isinstance(payload, dict):
            for code, entry in payload.items():
                if isinstance(entry, dict):
                    row = dict(entry)
                    row.setdefault("workflow_code", str(code).strip())
                    items.append(row)
        elif isinstance(payload, list):
            items = [x for x in payload if isinstance(x, dict)]

        for item in items:
            wcode = str(item.get("workflow_code") or item.get("code") or item.get("id") or "").strip()
            if not wcode:
                continue
            wname = str(item.get("workflow_name") or item.get("name") or item.get("title") or "").strip()
            tmenus = [
                str(x).strip()
                for x in (item.get("trigger_menus") or item.get("menus") or item.get("routes") or [])
                if str(x).strip()
            ]
            nodes = [
                str(x).strip()
                for x in (item.get("nodes") or item.get("steps") or [])
                if str(x).strip()
            ]
            transitions = [
                str(x).strip()
                for x in (item.get("transitions") or item.get("rules") or [])
                if str(x).strip()
            ]
            desc = str(item.get("description") or item.get("desc") or "").strip()
            catalog.workflows.append(WorkflowSpec(
                workflow_code=wcode,
                workflow_name=wname,
                trigger_menus=tmenus,
                nodes=nodes,
                transitions=transitions,
                description=desc,
                source="CONTEXT_SNAPSHOT",
            ))

    def _ingest_dict_payload(self, payload, catalog: DictCatalog) -> None:
        if isinstance(payload, dict):
            for code, entry in payload.items():
                dcode = str(code).strip()
                if not dcode:
                    continue
                if isinstance(entry, dict) and "items" in entry:
                    items = self._parse_items(entry.get("items") or [])
                    catalog.dictionaries[dcode] = DictDefinition(
                        dict_code=dcode,
                        dict_name=str(entry.get("dict_name") or entry.get("name") or ""),
                        items=items,
                        source="DICT_SNAPSHOT"
                    )
                elif isinstance(entry, list):
                    catalog.dictionaries[dcode] = DictDefinition(
                        dict_code=dcode,
                        items=self._parse_items(entry),
                        source="DICT_SNAPSHOT"
                    )
                elif isinstance(entry, dict):
                    # 简写键值映射: {"1": "送审版", "2": "审定版"}
                    items = [DictItem(value=str(k), label=str(v)) for k, v in entry.items()]
                    catalog.dictionaries[dcode] = DictDefinition(
                        dict_code=dcode,
                        items=items,
                        source="DICT_SNAPSHOT"
                    )
        elif isinstance(payload, list):
            # 扁平数据库行导出格式: [{"dict_code": "...", "dict_name": "...", "value": "...", "label": "..."}]
            grouped: Dict[str, DictDefinition] = {}
            for row in payload:
                if not isinstance(row, dict):
                    continue
                dcode = str(
                    row.get("dict_code") or row.get("dictCode") or row.get("dict_type") or row.get("dicCode") or ""
                ).strip()
                if not dcode:
                    continue
                dname = str(row.get("dict_name") or row.get("dictName") or "").strip()
                val = str(
                    row.get("value") if row.get("value") is not None
                    else (row.get("item_value") if row.get("item_value") is not None
                          else (row.get("itemValue") if row.get("itemValue") is not None
                                else row.get("dict_value", "")))
                ).strip()
                lbl = str(
                    row.get("label") or row.get("item_name") or row.get("itemName") or row.get("dict_label") or val
                ).strip()
                if not val:
                    continue
                if dcode not in grouped:
                    grouped[dcode] = DictDefinition(
                        dict_code=dcode, dict_name=dname, items=[], source="DICT_SNAPSHOT"
                    )
                elif dname and not grouped[dcode].dict_name:
                    grouped[dcode].dict_name = dname
                grouped[dcode].items.append(DictItem(value=val, label=lbl))
            for dcode, defn in grouped.items():
                catalog.dictionaries[dcode] = defn

    @staticmethod
    def _parse_items(raw_items: list) -> List[DictItem]:
        items: List[DictItem] = []
        for it in raw_items:
            if isinstance(it, dict):
                val = str(
                    it.get("value") if it.get("value") is not None
                    else (it.get("item_value") if it.get("item_value") is not None else it.get("code", ""))
                ).strip()
                lbl = str(
                    it.get("label") or it.get("item_name") or it.get("name") or it.get("text") or val
                ).strip()
                if val or lbl:
                    items.append(DictItem(value=val or lbl, label=lbl or val))
            elif isinstance(it, str) and it.strip():
                s = it.strip()
                items.append(DictItem(value=s, label=s))
        return items


class CompositeDictProvider(IDictProvider):
    """按优先级依次加载并合并多个 IDictProvider（后者覆盖前者）"""

    def __init__(self, providers: List[IDictProvider]):
        self.providers = providers

    def load(self, project_root: str) -> DictCatalog:
        catalog = DictCatalog()
        for provider in self.providers:
            part = provider.load(project_root)
            catalog.merge_from(part)
        return catalog
