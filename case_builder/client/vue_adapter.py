import os
import re
from typing import List, Dict, Any, Optional, Tuple
from .base import IClientAdapter, ClientEntry, UIRules, NetworkCall


class VueAdapter(IClientAdapter):
    """
    通用 Vue 2 / Vue 3 客户端适配器
    支持：
    - 递归路由树扫描与父子菜单标题拼接
    - 平衡括号解析 JS/TS 嵌套字段配置 (支持 form/tableList/searchList/formCols/radio/select/showIf)
    - 权限指令 (v-permission)、确认框 ($confirm)、提示文案 ($message) 与脚本上下文切片提取
    - API 导入解析 (支持 `as` 别名、箭头函数、普通函数、Vuex store.dispatch 间接追踪)
    """

    def __init__(self):
        pass

    # ------------------------------------------------------------------
    # 通用平衡符号工具 (忽略字符串字面量)
    # ------------------------------------------------------------------
    @staticmethod
    def _find_matching_delimiter(text: str, start_idx: int, open_ch: str, close_ch: str) -> int:
        depth = 0
        in_str: Optional[str] = None
        escaped = False
        n = len(text)
        for i in range(start_idx, n):
            ch = text[i]
            if escaped:
                escaped = False
                continue
            if ch == "\\":
                if in_str:
                    escaped = True
                continue
            if in_str:
                if ch == in_str:
                    in_str = None
                continue
            if ch in ("'", '"', "`"):
                in_str = ch
                continue
            if ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    return i
        return -1

    @staticmethod
    def _strip_js_comments(text: str) -> str:
        # 移除块注释 /* ... */（保留 webpackChunkName 不影响后续正则）与行注释 // ...
        text = re.sub(r'/\*[\s\S]*?\*/', '', text)
        text = re.sub(r'(?<!:)//[^\n]*', '', text)
        return text

    def _extract_top_level_objects_in_array(self, array_text: str) -> List[str]:
        """从 [ { ... }, { ... } ] 中提取第一层级的每个完整对象 (支持任意深度嵌套)"""
        objs = []
        i = 0
        n = len(array_text)
        in_str: Optional[str] = None
        escaped = False
        while i < n:
            ch = array_text[i]
            if escaped:
                escaped = False
                i += 1
                continue
            if ch == "\\":
                if in_str:
                    escaped = True
                i += 1
                continue
            if in_str:
                if ch == in_str:
                    in_str = None
                i += 1
                continue
            if ch in ("'", '"', "`"):
                in_str = ch
                i += 1
                continue
            if ch == "{":
                end_i = self._find_matching_delimiter(array_text, i, "{", "}")
                if end_i != -1:
                    objs.append(array_text[i:end_i + 1])
                    i = end_i + 1
                    continue
            i += 1
        return objs

    # ------------------------------------------------------------------
    # 1. 业务入口 / 菜单发现
    # ------------------------------------------------------------------
    def discover_entries(self, client_root: str) -> List[ClientEntry]:
        entries: List[ClientEntry] = []
        seen_components = set()

        router_dir = os.path.join(client_root, "src", "router")
        router_files = []
        if os.path.isdir(router_dir):
            for root, _, files in os.walk(router_dir):
                for f in files:
                    if f.endswith((".js", ".ts")):
                        router_files.append(os.path.join(root, f))

        for rf in router_files:
            try:
                with open(rf, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read()
                entries.extend(self._parse_router_content(content, rf, client_root, seen_components))
            except Exception as e:
                print(f"[VueAdapter] 警告: 读取路由文件 {rf} 失败: {e}")

        # 扫描 views 目录补充未被路由直接引用的独立组件
        views_dir = os.path.join(client_root, "src", "views")
        if os.path.isdir(views_dir):
            for root, _, files in os.walk(views_dir):
                for f in files:
                    if f.endswith(".vue"):
                        full_path = os.path.join(root, f)
                        rel_path = os.path.relpath(full_path, client_root).replace("\\", "/")
                        if rel_path not in seen_components:
                            seen_components.add(rel_path)
                            name = os.path.basename(os.path.dirname(full_path))
                            if name in ["index", "views", "src"] or f != "index.vue":
                                name = os.path.splitext(f)[0]
                            entries.append(ClientEntry(
                                entry_id=f"view_{rel_path}",
                                entry_title=f"视图: {name}",
                                route_path=f"/{name}",
                                component_path=rel_path,
                                module="views_standalone"
                            ))

        return entries

    def _parse_router_content(self, content: str, router_file: str, client_root: str, seen: set) -> List[ClientEntry]:
        entries: List[ClientEntry] = []
        cleaned = self._strip_js_comments(content)

        # 找到顶层数组中的路由树并递归遍历
        # 如果文件直接导出数组或定义了 const xxx = [ ... ]
        for arr_m in re.finditer(r'=\s*\[', cleaned):
            bracket_idx = arr_m.end() - 1
            end_idx = self._find_matching_delimiter(cleaned, bracket_idx, "[", "]")
            if end_idx != -1:
                arr_body = cleaned[bracket_idx:end_idx + 1]
                self._walk_route_array(arr_body, [], router_file, client_root, seen, entries)

        return entries

    def _walk_route_array(
        self,
        array_text: str,
        parent_titles: List[str],
        router_file: str,
        client_root: str,
        seen: set,
        entries: List[ClientEntry]
    ):
        for obj_text in self._extract_top_level_objects_in_array(array_text):
            # 将 children 剥离出来避免正则误抓子路由字段
            children_match = re.search(r'\bchildren\s*:\s*\[', obj_text)
            children_body = ""
            header_text = obj_text
            if children_match:
                c_start = children_match.end() - 1
                c_end = self._find_matching_delimiter(obj_text, c_start, "[", "]")
                if c_end != -1:
                    children_body = obj_text[c_start:c_end + 1]
                    header_text = obj_text[:c_start] + "[]" + obj_text[c_end + 1:]

            p_match = re.search(r'\bpath\s*:\s*[\'"`]([^\'"`]+)[\'"`]', header_text)
            t_match = re.search(r'\btitle\s*:\s*[\'"`]([^\'"`]+)[\'"`]', header_text)
            n_match = re.search(r'\bname\s*:\s*[\'"`]([^\'"`]+)[\'"`]', header_text)
            code_match = re.search(r'\bcode\s*:\s*[\'"`]([^\'"`]+)[\'"`]', header_text)
            c_match = re.search(r'import\s*\(\s*[\'"`](@/[^\'"`]+)[\'"`]\s*\)', header_text)

            title = ""
            if t_match:
                title = t_match.group(1).strip()
            elif n_match:
                title = n_match.group(1).strip()

            next_titles = parent_titles + ([title] if title else [])

            if p_match and c_match:
                route_path = p_match.group(1).strip()
                comp_raw = c_match.group(1).strip()
                comp_rel = comp_raw.replace("@/", "src/").replace("\\", "/")

                # 跳过纯布局壳组件 (如 components/layouts/index.vue)
                is_layout = "components/layouts" in comp_rel and children_body != ""
                if not is_layout:
                    if not comp_rel.endswith(".vue") and not comp_rel.endswith(".js"):
                        if os.path.exists(os.path.join(client_root, comp_rel + ".vue")):
                            comp_rel = comp_rel + ".vue"
                        elif os.path.exists(os.path.join(client_root, comp_rel, "index.vue")):
                            comp_rel = comp_rel + "/index.vue"

                    display_title = " -> ".join(next_titles) if next_titles else (route_path.strip("/").split("/")[-1] or "未命名入口")
                    if comp_rel not in seen:
                        seen.add(comp_rel)
                        entries.append(ClientEntry(
                            entry_id=f"route_{route_path}",
                            entry_title=display_title,
                            route_path=route_path,
                            component_path=comp_rel,
                            module=os.path.basename(router_file),
                            meta={"menu_code": code_match.group(1)} if code_match else {}
                        ))

            if children_body:
                self._walk_route_array(children_body, next_titles, router_file, client_root, seen, entries)

    # ------------------------------------------------------------------
    # 2. UI 规则与上下文提取
    # ------------------------------------------------------------------
    def extract_ui_rules(self, client_root: str, component_path: str) -> UIRules:
        rules = UIRules()
        full_comp_path = os.path.join(client_root, component_path)
        if not os.path.isfile(full_comp_path):
            return rules

        with open(full_comp_path, "r", encoding="utf-8", errors="ignore") as f:
            comp_content = f.read()

        comp_dir = os.path.dirname(full_comp_path)
        related_files = [full_comp_path]
        for extra_name in ["custom.js", "custom.ts", "config.js", "rules.js"]:
            extra_path = os.path.join(comp_dir, extra_name)
            if os.path.isfile(extra_path):
                related_files.append(extra_path)

        for fpath in related_files:
            try:
                with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                    c = f.read()
                self._extract_rules_from_text(c, os.path.basename(fpath), rules)
            except Exception as e:
                print(f"[VueAdapter] 读取规则文件 {fpath} 失败: {e}")

        # 收集高价值源码切片 (template 摘要 + script 核心逻辑 + custom.js)，消除语义误解
        script_m = re.search(r'<script[^>]*>([\s\S]*?)</script>', comp_content)
        if script_m:
            script_body = script_m.group(1).strip()
            if len(script_body) > 8000:
                script_body = script_body[:8000] + "\n// ... (script 已截断)"
            rules.raw_snippets.append(f"### 组件脚本 ({os.path.basename(component_path)})\n```javascript\n{script_body}\n```")

        for extra_name in ["custom.js", "custom.ts"]:
            extra_path = os.path.join(comp_dir, extra_name)
            if os.path.isfile(extra_path):
                with open(extra_path, "r", encoding="utf-8", errors="ignore") as f:
                    custom_body = f.read().strip()
                if len(custom_body) > 5000:
                    custom_body = custom_body[:5000] + "\n// ... (custom.js 已截断)"
                rules.raw_snippets.append(f"### 配置文件 ({extra_name})\n```javascript\n{custom_body}\n```")

        return rules

    def _extract_rules_from_text(self, text: str, source_name: str, rules: UIRules):
        # 1. 解析导出的或组件内的列/表单数组配置 (支持任意嵌套对象)
        # 常见变量名: searchCols, tableCols, formCols, searchList, tableList, form, formList, folderFormCols, columns
        arr_pattern = re.compile(
            r'(?:export\s+const\s+|^\s*)(\w*(?:Cols|List|form|Form|columns)\w*)\s*[:=]\s*\[',
            re.MULTILINE
        )
        for m in arr_pattern.finditer(text):
            var_name = m.group(1)
            bracket_idx = m.end() - 1
            end_idx = self._find_matching_delimiter(text, bracket_idx, "[", "]")
            if end_idx == -1:
                continue
            arr_text = text[bracket_idx:end_idx + 1]
            col_objs = self._extract_top_level_objects_in_array(arr_text)
            if not col_objs:
                continue

            labels = []
            for obj in col_objs:
                lbl_m = re.search(r'\blabel\s*:\s*[\'"`]([^\'"`]+)[\'"`]', obj)
                prop_m = re.search(r'\bprop\s*:\s*[\'"`]([^\'"`]+)[\'"`]', obj)
                type_m = re.search(r'\btype\s*:\s*[\'"`]([^\'"`]+)[\'"`]', obj)
                lbl = lbl_m.group(1) if lbl_m else ""
                prop = prop_m.group(1) if prop_m else ""
                ftype = type_m.group(1) if type_m else ""
                if lbl:
                    labels.append(f"{lbl}({prop})" if prop else lbl)

                field_desc = f"'{lbl}' ({prop})" if lbl and prop else (lbl or prop)
                if not field_desc:
                    continue

                # 必填校验
                if re.search(r'\brequired\s*:\s*true\b', obj):
                    rules.validation_rules.append(f"[{source_name}] 字段 {field_desc} 为必填项 (required: true)")

                # 长度/数值范围约束
                maxlen_m = re.search(r'\bmaxlength\s*:\s*(\d+)', obj)
                min_m = re.search(r'\bmin\s*:\s*(-?\d+)', obj)
                max_m = re.search(r'\bmax\s*:\s*(-?\d+)', obj)
                placeholder_m = re.search(r'\b(?:placeholder|place)\s*:\s*[\'"`]([^\'"`]+)[\'"`]', obj)
                constraints = []
                if maxlen_m:
                    constraints.append(f"最大长度={maxlen_m.group(1)}")
                if min_m or max_m:
                    constraints.append(f"范围=[{min_m.group(1) if min_m else '-∞'}, {max_m.group(1) if max_m else '+∞'}]")
                if placeholder_m and any(k in placeholder_m.group(1) for k in ("仅支持", "最大", "格式", "不能", "必须")):
                    constraints.append(f"提示={placeholder_m.group(1)}")
                if constraints:
                    rules.validation_rules.append(f"[{source_name}] 字段 {field_desc} 约束: {', '.join(constraints)}")

                # 自定义校验函数绑定
                val_m = re.search(r'\bvalidate\s*:\s*([A-Za-z_]\w*)', obj)
                if val_m:
                    rules.validation_rules.append(f"[{source_name}] 字段 {field_desc} 绑定自定义校验器 `{val_m.group(1)}`")

                # JS 内静态 disabled / showIf 条件显隐
                if re.search(r'\bdisabled\s*:\s*true\b', obj):
                    rules.state_controls.append(f"[{source_name}] 字段 {field_desc} 为只读禁用状态 (disabled: true)")
                showif_m = re.search(r'\bshowIf\s*:\s*([^\n,}]+)', obj)
                if showif_m:
                    rules.state_controls.append(f"[{source_name}] 字段 {field_desc} 动态显隐条件: showIf={showif_m.group(1).strip()}")

                # 字典与选项枚举
                dic_m = re.search(r'\bdicCode\s*:\s*[\'"`]([^\'"`]+)[\'"`]', obj)
                if dic_m:
                    rules.data_mappings.append(f"[{source_name}] 字段 {field_desc} 关联系统字典 `{dic_m.group(1)}`")
                opt_m = re.search(r'\b(radio|select)\s*:\s*\[', obj)
                if opt_m:
                    opt_start = opt_m.end() - 1
                    opt_end = self._find_matching_delimiter(obj, opt_start, "[", "]")
                    if opt_end != -1:
                        opt_items = self._extract_top_level_objects_in_array(obj[opt_start:opt_end + 1])
                        pairs = []
                        for oi in opt_items:
                            ol = re.search(r'\blabel\s*:\s*[\'"`]([^\'"`]+)[\'"`]', oi)
                            ov = re.search(r'\bvalue\s*:\s*[\'"`]([^\'"`]+)[\'"`]', oi)
                            if ol and ov:
                                pairs.append(f"{ol.group(1)}={ov.group(1)}")
                        if pairs:
                            rules.data_mappings.append(f"[{source_name}] 字段 {field_desc} 枚举选项: [{', '.join(pairs)}]")

            if labels:
                rules.data_mappings.append(f"[{source_name}] `{var_name}` 定义包含字段: {', '.join(labels[:15])}")

        # 2. 自定义校验函数回调 callBack('...')
        for m in re.finditer(r'callBack\s*\(\s*[\'"`]([^\'"`]+)[\'"`]\s*\)', text):
            rules.validation_rules.append(f"[{source_name}] 自定义校验提示: '{m.group(1)}'")

        # 3. 交互提示与二次确认 ($message / $confirm)
        for m in re.finditer(r'this\.\$message\.(?:error|warning|success)\s*\(\s*[\'"`]([^\'"`]+)[\'"`]\s*\)', text):
            rules.validation_rules.append(f"[{source_name}] 页面提示文案: '{m.group(1)}'")

        for m in re.finditer(r'this\.\$confirm\s*\(\s*[\'"`]([^\'"`]+)[\'"`]', text):
            rules.state_controls.append(f"[{source_name}] 危险/删除操作二次确认弹窗: '{m.group(1)}'")

        # 4. 模板权限指令 v-permission & 动态禁用 :disabled & 文件上传限制
        for m in re.finditer(r'v-permission\s*=\s*"\'([^\']+)\'"|v-permission\s*=\s*\'([^\']+)\'', text):
            perm_code = m.group(1) or m.group(2)
            rules.state_controls.append(f"[{source_name}] 前端按钮权限标识: `{perm_code}`")

        for m in re.finditer(r':disabled\s*=\s*[\'"`]([^\'"`]+)[\'"`]', text):
            rules.state_controls.append(f"[{source_name}] 控件动态禁用条件: `:disabled=\"{m.group(1)}\"`")

        for m in re.finditer(r'\baccept\s*=\s*[\'"`]([^\'"`]+)[\'"`]', text):
            rules.validation_rules.append(f"[{source_name}] 上传文件格式限制: `accept=\"{m.group(1)}\"`")

    # ------------------------------------------------------------------
    # 3. 网络请求提取 (支持别名、标准函数、Vuex store.dispatch)
    # ------------------------------------------------------------------
    def extract_network_calls(self, client_root: str, component_path: str) -> List[NetworkCall]:
        calls: List[NetworkCall] = []
        full_comp_path = os.path.join(client_root, component_path)
        if not os.path.isfile(full_comp_path):
            return calls

        with open(full_comp_path, "r", encoding="utf-8", errors="ignore") as f:
            comp_content = f.read()

        # 1. 模板直接写的 url="/..." 或 action="/..."
        for m in re.finditer(r'(?:url|action)\s*=\s*[\'"`]([^\'"`]+)[\'"`]', comp_content):
            path = m.group(1).strip()
            if path.startswith("/"):
                calls.append(NetworkCall(
                    method="POST",
                    path=path,
                    callee_name="template_url",
                    api_file=component_path
                ))

        # 2. 解析组件脚本中的 API 导入 (支持别名 `add as addFolderApi` 与相对路径)
        self._collect_api_imports_from_source(comp_content, os.path.dirname(full_comp_path), client_root, calls)

        # 3. 追踪 Vuex store.dispatch('user/Login', ...)
        for m in re.finditer(r'store\.dispatch\s*\(\s*[\'"`]([A-Za-z_]\w*)/([A-Za-z_]\w*)[\'"`]', comp_content):
            mod_name, action_name = m.group(1), m.group(2)
            store_file = self._resolve_module_path(client_root, os.path.join(client_root, "src", "store", "modules"), mod_name)
            if store_file and os.path.isfile(store_file):
                try:
                    with open(store_file, "r", encoding="utf-8", errors="ignore") as sf:
                        store_content = sf.read()
                    # 在 action_name 块中查找调用的函数名并解析其 API 导入
                    self._collect_api_imports_from_source(store_content, os.path.dirname(store_file), client_root, calls)
                except Exception as e:
                    print(f"[VueAdapter] 追踪 store {store_file} 失败: {e}")

        # 去重
        unique_calls = []
        seen_calls = set()
        for c in calls:
            key = f"{c.method}:{c.path}"
            if key not in seen_calls:
                seen_calls.add(key)
                unique_calls.append(c)

        return unique_calls

    def _resolve_module_path(self, client_root: str, current_dir: str, import_spec: str) -> Optional[str]:
        if import_spec.startswith("@/"):
            base = os.path.join(client_root, import_spec.replace("@/", "src/").replace("/", os.sep))
        elif import_spec.startswith("."):
            base = os.path.normpath(os.path.join(current_dir, import_spec))
        else:
            base = os.path.join(current_dir, import_spec)

        for candidate in [base, base + ".js", base + ".ts", os.path.join(base, "index.js"), os.path.join(base, "index.ts")]:
            if os.path.isfile(candidate):
                return candidate
        return None

    def _collect_api_imports_from_source(self, source_text: str, current_dir: str, client_root: str, calls: List[NetworkCall]):
        api_import_regex = re.compile(r'import\s+\{([^}]+)\}\s+from\s+[\'"`]([^\'"`]+)[\'"`]')
        for imp in api_import_regex.finditer(source_text):
            funcs_str = imp.group(1)
            api_module = imp.group(2)
            # 跳过明显非 API 的配置/工具模块 (除非路径含 api)
            if "/api" not in api_module and "api" not in os.path.basename(api_module).lower():
                if not api_module.startswith("."):
                    continue

            # 解析别名: "add as addFolderApi" -> 导出原名 "add"
            orig_funcs: List[str] = []
            for raw_item in funcs_str.split(","):
                item = raw_item.strip()
                if not item:
                    continue
                if " as " in item:
                    orig_name = item.split(" as ", 1)[0].strip()
                else:
                    orig_name = item
                if orig_name:
                    orig_funcs.append(orig_name)

            api_full = self._resolve_module_path(client_root, current_dir, api_module)
            if api_full:
                api_rel = os.path.relpath(api_full, client_root).replace("\\", "/")
                calls.extend(self._parse_api_file_functions(api_full, api_rel, orig_funcs))

    def _parse_api_file_functions(self, api_file_path: str, api_rel_path: str, target_funcs: List[str]) -> List[NetworkCall]:
        results: List[NetworkCall] = []
        try:
            with open(api_file_path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()

            for func in target_funcs:
                # 1. export const fn = (...) => request({ ... }) 或 export const fn = (...) => { return request({ ... }) }
                p1 = re.compile(
                    rf'export\s+(?:const|let|var)\s+{re.escape(func)}\s*=\s*(?:async\s*)?\([^)]*\)\s*=>[\s\S]{{0,80}}?request\s*\(\s*\{{([^}}]+)\}}',
                    re.DOTALL
                )
                # 2. export function fn(...) { return request({ ... }) }
                p2 = re.compile(
                    rf'export\s+(?:async\s+)?function\s+{re.escape(func)}\s*\([^)]*\)\s*\{{[\s\S]{{0,120}}?request\s*\(\s*\{{([^}}]+)\}}',
                    re.DOTALL
                )
                # 3. request.post('/url', ...) / axios.get('/url', ...)
                p3 = re.compile(
                    rf'export\s+(?:const|let|var|function)\s+{re.escape(func)}\b[\s\S]{{0,120}}?(?:request|axios)\.(get|post|put|delete|patch)\s*\(\s*[\'"`]([^\'"`]+)[\'"`]',
                    re.DOTALL
                )

                m = p1.search(content) or p2.search(content)
                if m:
                    body = m.group(1)
                    url_m = re.search(r'url\s*:\s*[\'"`]([^\'"`]+)[\'"`]', body)
                    method_m = re.search(r'method\s*:\s*[\'"`]([^\'"`]+)[\'"`]', body)
                    url = url_m.group(1).strip() if url_m else ""
                    method = method_m.group(1).upper() if method_m else "POST"
                    if url:
                        results.append(NetworkCall(method=method, path=url, callee_name=func, api_file=api_rel_path))
                else:
                    m3 = p3.search(content)
                    if m3:
                        method = m3.group(1).upper()
                        url = m3.group(2).strip()
                        if url:
                            results.append(NetworkCall(method=method, path=url, callee_name=func, api_file=api_rel_path))
                    else:
                        # 4. 通用客户端模式: export const fn = (...) => client.send({ path: '...', type: '...' })
                        # 匹配: export const fn = ... => someClient.send/request/post/get({ ... })
                        p4 = re.compile(
                            rf'export\s+(?:const|let|var)\s+{re.escape(func)}\s*=\s*(?:async\s*)?\([^)]*\)\s*=>\s*\w+\.(?:send|request|post|get|put|delete|patch)\s*\(\s*\{{([^}}]+)\}}',
                            re.DOTALL
                        )
                        m4 = p4.search(content)
                        if m4:
                            body = m4.group(1)
                            # 支持 path 或 url
                            url_m = re.search(r'(?:path|url)\s*:\s*[\'"`]([^\'"`]+)[\'"`]', body)
                            # 支持 type 或 method
                            method_m = re.search(r'(?:type|method)\s*:\s*[\'"`]([^\'"`]+)[\'"`]', body)
                            url = url_m.group(1).strip() if url_m else ""
                            method = method_m.group(1).upper() if method_m else "POST"
                            if url:
                                results.append(NetworkCall(method=method, path=url, callee_name=func, api_file=api_rel_path))
        except Exception as e:
            print(f"[VueAdapter] 解析 API 文件 {api_file_path} 出错: {e}")

        return results
