import json
import os
import re
from typing import Dict, List, Optional, Tuple

from .base import (
    DictCatalog,
    DictDefinition,
    DictItem,
    IDictProvider,
    RuntimeConfigSpec,
)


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

        for root, dirs, files in os.walk(project_root):
            dirs[:] = [
                d for d in dirs
                if d not in self.IGNORE_DIRS and not d.startswith("output_cases")
            ]
            for fname in files:
                fpath = os.path.join(root, fname)
                lower = fname.lower()
                if lower.endswith(".sql"):
                    self._scan_sql_file(fpath, catalog)
                elif lower.endswith((".java", ".kt")) and ("enum" in lower or "dict" in lower):
                    self._scan_jvm_enum_file(fpath, catalog)
                elif lower.endswith((".js", ".ts")) and any(k in lower for k in ("dict", "enum", "constant")):
                    self._scan_js_dict_file(fpath, catalog)

        # 全仓库扫描完毕后再清理没有 items 的字典主表空占位 (避免跨 SQL 文件丢失 dict_name)
        catalog.dictionaries = {
            k: v for k, v in catalog.dictionaries.items() if v.items
        }
        return catalog

    @staticmethod
    def _split_sql_values(tuple_text: str) -> List[str]:
        """切分 SQL VALUES 括号内的字面量列表，保留引号内逗号"""
        vals: List[str] = []
        buf: List[str] = []
        in_quote: Optional[str] = None
        i = 0
        while i < len(tuple_text):
            ch = tuple_text[i]
            if in_quote:
                if ch == in_quote:
                    if i + 1 < len(tuple_text) and tuple_text[i + 1] == in_quote:
                        buf.append(ch)
                        i += 2
                        continue
                    in_quote = None
                else:
                    buf.append(ch)
            else:
                if ch in ("'", '"'):
                    in_quote = ch
                elif ch == ",":
                    vals.append("".join(buf).strip())
                    buf = []
                else:
                    buf.append(ch)
            i += 1
        if buf or tuple_text.endswith(","):
            vals.append("".join(buf).strip())
        return [v.strip("'\"` ") for v in vals]

    def _scan_sql_file(self, fpath: str, catalog: DictCatalog) -> None:
        try:
            with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
        except Exception:
            return

        # 匹配 INSERT INTO <包含 dict 的表名> (col1, col2, ...) VALUES (...), (...);
        insert_pat = re.compile(
            r"INSERT\s+INTO\s+[`\"']?([A-Za-z0-9_]*dict[A-Za-z0-9_]*)[`\"']?\s*"
            r"\(([^)]+)\)\s*VALUES\s*([\s\S]*?);",
            re.IGNORECASE
        )
        for m in insert_pat.finditer(content):
            cols = [c.strip(" `\"'\r\n\t").lower() for c in m.group(2).split(",")]
            values_blob = m.group(3)

            code_idx = self._find_col_index(cols, ("dict_code", "dict_type", "type_code", "dic_code", "dict_eng"))
            val_idx = self._find_col_index(cols, ("item_value", "dict_value", "code_value", "val", "value", "item_code"))
            lbl_idx = self._find_col_index(cols, ("item_name", "dict_label", "item_label", "code_name", "label", "name"))
            dname_idx = self._find_col_index(cols, ("dict_name", "dict_chn", "type_name"))

            # 若是字典主表 (只有 dict_code 和 dict_name，无 item_value)
            if code_idx is not None and val_idx is None and dname_idx is not None:
                for row_m in re.finditer(r"\(([^()]+)\)", values_blob):
                    vals = self._split_sql_values(row_m.group(1))
                    if max(code_idx, dname_idx) < len(vals):
                        dcode = vals[code_idx]
                        dname = vals[dname_idx]
                        if dcode and dcode.upper() != "NULL":
                            existing = catalog.get(dcode)
                            if existing:
                                if not existing.dict_name:
                                    existing.dict_name = dname
                            else:
                                catalog.dictionaries[dcode] = DictDefinition(
                                    dict_code=dcode, dict_name=dname, items=[], source="REPO_STATIC"
                                )
                continue

            if code_idx is None or val_idx is None or lbl_idx is None:
                continue

            for row_m in re.finditer(r"\(([^()]+)\)", values_blob):
                vals = self._split_sql_values(row_m.group(1))
                if max(code_idx, val_idx, lbl_idx) >= len(vals):
                    continue
                dcode = vals[code_idx]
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
            print(f"[DictProvider] 警告: 指定的快照文件不存在，已跳过: {path}")
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            print(f"[DictProvider] 警告: 解析快照文件失败 ({path}): {e}")
            return

        if is_context and isinstance(data, dict):
            dicts_payload = data.get("dictionaries")
            if dicts_payload is not None:
                self._ingest_dict_payload(dicts_payload, catalog)
            for cfg in data.get("runtime_configs") or []:
                if isinstance(cfg, dict) and cfg.get("key"):
                    catalog.runtime_configs.append(RuntimeConfigSpec.model_validate(cfg))
        else:
            # 即使传给 --dict-file 的文件包含顶层 dictionaries 包装，也兼容解析
            if isinstance(data, dict) and "dictionaries" in data and isinstance(data["dictionaries"], (dict, list)):
                self._ingest_dict_payload(data["dictionaries"], catalog)
                for cfg in data.get("runtime_configs") or []:
                    if isinstance(cfg, dict) and cfg.get("key"):
                        catalog.runtime_configs.append(RuntimeConfigSpec.model_validate(cfg))
            else:
                self._ingest_dict_payload(data, catalog)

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
