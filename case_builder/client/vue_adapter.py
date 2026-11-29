import fnmatch
import logging
import os
import re
import threading
from typing import List, Dict, Any, Optional, Tuple, Set
from .base import IClientAdapter, ClientEntry, UIRules, NetworkCall, FieldSpec, UIActionSpec, BaselineSourceBundle
from . import js_ast

logger = logging.getLogger(__name__)


class VueAdapter(IClientAdapter):
    """
    通用 Vue 2 / Vue 3 客户端适配器
    支持：
    - 递归路由树扫描与父子菜单标题/相对路径拼接（支持静态/动态/相对组件导入）
    - 平衡括号解析 JS/TS 嵌套字段配置 (formCols/tableCols 等) 与标准 <el-form-item>/<el-table-column>/rules:{}
    - 权限指令 (v-permission)、确认框 ($confirm)、提示文案 ($message) 与脚本上下文切片提取
    - API 导入解析 (支持命名/默认/命名空间导入、`as` 别名、对象导出、嵌套配置块、组件直调与 Vuex store.dispatch)
    """

    def __init__(self, dialect_profile: Optional[Any] = None):
        self._global_comp_cache: Dict[str, Dict[str, str]] = {}
        self._cache_lock = threading.Lock()
        self.dialect_profile = dialect_profile

    def _get_ui_dialect(self) -> Any:
        return getattr(self.dialect_profile, "ui_extraction", None) if self.dialect_profile else None

    def _get_routing_dialect(self) -> Any:
        return getattr(self.dialect_profile, "routing", None) if self.dialect_profile else None

    def _get_api_prefix_vars(self) -> List[str]:
        rd = self._get_routing_dialect()
        return list(getattr(rd, "api_prefix_var_names", None) or []) if rd else []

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
        """字符串字面量感知的 JS/TS 注释剥离，避免破坏字符串中的 '//' 或 'http://'"""
        out: List[str] = []
        i = 0
        n = len(text)
        in_str: Optional[str] = None
        escaped = False
        while i < n:
            ch = text[i]
            if in_str:
                out.append(ch)
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == in_str:
                    in_str = None
                i += 1
                continue
            if ch in ("'", '"', "`"):
                in_str = ch
                out.append(ch)
                i += 1
                continue
            if ch == "/" and i + 1 < n and text[i + 1] == "*":
                end_c = text.find("*/", i + 2)
                if end_c == -1:
                    break
                out.append(" ")
                i = end_c + 2
                continue
            if ch == "/" and i + 1 < n and text[i + 1] == "/":
                nl = text.find("\n", i + 2)
                if nl == -1:
                    break
                out.append("\n")
                i = nl + 1
                continue
            out.append(ch)
            i += 1
        return "".join(out)

    @staticmethod
    def _iter_html_open_tags(text: str, tag_names: Tuple[str, ...]):
        """引号感知的 HTML 起始标签扫描器，正确处理属性值内含 '>' (如 v-if='list.length > 0' 或 :formatter='(r) => r')"""
        pat = re.compile(r'<(' + "|".join(re.escape(t) for t in tag_names) + r')(?=\s|/|>)', re.IGNORECASE)
        n = len(text)
        for m in pat.finditer(text):
            tag = m.group(1).lower()
            i = m.end()
            in_q: Optional[str] = None
            while i < n:
                ch = text[i]
                if in_q:
                    if ch == in_q:
                        in_q = None
                else:
                    if ch in ('"', "'"):
                        in_q = ch
                    elif ch == ">":
                        attrs = text[m.end():i]
                        self_closing = attrs.rstrip().endswith("/")
                        if self_closing:
                            attrs = attrs.rstrip()[:-1]
                        yield tag, attrs, m.start(), i + 1, self_closing
                        break
                i += 1

    @staticmethod
    def _extract_js_string_constants(clean_code: str, extra_prefix_vars: Optional[List[str]] = None) -> Dict[str, str]:
        """提取文件内顶层/局部字符串常量映射（优先使用 tree-sitter TS/JS AST，失败或声明式前缀变量时平滑回退正则）"""
        consts: Dict[str, str] = {}
        ast_consts = js_ast.extract_js_string_constants_ast(clean_code)
        if ast_consts is not None:
            consts.update(ast_consts)
        for cm in re.finditer(
            r'\b(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)(?:\s*:\s*[^=\r\n]+?)?\s*=\s*[\'"`]([^\'"`\r\n]+)[\'"`]',
            clean_code
        ):
            name, val = cm.group(1), cm.group(2).strip()
            if name and val and "${" not in val and name not in consts:
                consts[name] = val
        for raw_var in (extra_prefix_vars or []):
            vname = (raw_var or "").strip()
            if not vname or not re.match(r'^[A-Za-z_$][\w$.]*$', vname):
                continue
            vm = re.search(
                rf'(?:^|[,;\s{{])(?:this\.|[A-Za-z_$][\w$]*\.)?{re.escape(vname)}\s*[:=]\s*[\'"`]([^\'"`\r\n]+)[\'"`]',
                clean_code,
                re.MULTILINE,
            )
            if vm and vm.group(1).strip() and vname not in consts:
                consts[vname] = vm.group(1).strip()
        return consts

    @staticmethod
    def _extract_script_block(content: str) -> str:
        """从 .vue 文件提取全部 <script> / <script setup> 内容；纯 JS/TS 内容原样返回"""
        blocks = re.findall(r'<script[^>]*>([\s\S]*?)</script>', content or "", re.IGNORECASE)
        return "\n\n".join(b for b in blocks if b is not None) if blocks else (content or "")

    @staticmethod
    def _extract_template_block(content: str) -> str:
        """从 .vue 文件提取 <template> 区块"""
        m = re.search(r'<template[^>]*>([\s\S]*)</template>', content or "", re.IGNORECASE)
        return m.group(1) if m else ""

    @staticmethod
    def _resolve_template_url(raw_url: str, const_map: Optional[Dict[str, str]] = None) -> str:
        """先展开模板字符串中可静态解析的文件级常量 (如 ${PREFIX}/detail -> /kb/detail)，再归一化动态参数为 {param}"""
        url = (raw_url or "").strip()
        if not url:
            return ""
        if const_map and "${" in url:
            def _sub_const(m):
                expr = m.group(1).strip()
                if expr in const_map:
                    return const_map[expr]
                return m.group(0)
            url = re.sub(r'\$\{\s*([A-Za-z_$][\w$.]*)\s*\}', _sub_const, url)
        if "${" in url:
            url = re.sub(r'\$\{[^}]*\}?', '{param}', url)
        return url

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
    # 1. 业务入口 / 菜单发现 (Menu-First + 子组件聚合 + 孤立视图收敛)
    # ------------------------------------------------------------------
    def _get_global_component_index(self, client_root: str) -> Dict[str, str]:
        """
        懒加载构建全局/命名 Vue 组件索引 (component_name_lower -> rel_path)，用于穿透 <component is='xxx'> 壳组件。
        采用显式优先级消歧，避免公共设计系统组件覆盖真实业务组件：
        0 = Vue.component 显式注册 (含 import X; Vue.component('name', X) 与异步注册)
        1 = views/business* 等业务视图目录
        2 = 其他 views/ 目录
        3 = components/ 等公共组件目录
        """
        with self._cache_lock:
            if client_root in self._global_comp_cache:
                return self._global_comp_cache[client_root]

        ranked: Dict[str, Tuple[int, str]] = {}

        def _put(key: str, rel: str, rank: int) -> None:
            k = (key or "").strip().lower()
            if not k:
                return
            prev = ranked.get(k)
            if prev is None or rank < prev[0]:
                ranked[k] = (rank, rel)

        def _path_rank(rel_path: str) -> int:
            rl = rel_path.lower()
            if "views/business" in rl or "views/pages" in rl:
                return 1
            if "/views/" in rl or rl.startswith("src/views/"):
                return 2
            return 3

        src_dir = os.path.join(client_root, "src")
        scan_root = src_dir if os.path.isdir(src_dir) else client_root
        ignore_dirs = {"node_modules", "dist", "build", ".git", ".codegraph", "assets"}
        if os.path.isdir(scan_root):
            for root, dirs, files in os.walk(scan_root):
                dirs[:] = [d for d in dirs if d not in ignore_dirs]
                for fname in sorted(files):
                    full = os.path.join(root, fname)
                    rel = os.path.relpath(full, client_root).replace("\\", "/")
                    if fname.endswith(".vue"):
                        if "/mixins/" in rel.lower():
                            continue
                        try:
                            with open(full, "r", encoding="utf-8", errors="ignore") as f:
                                txt = f.read(65536)
                        except Exception:
                            continue
                        # 跳过仅含 <component is=...> 的薄壳自身，优先索引真实业务实现组件
                        if "<component" in txt and "is=" in txt and len(txt) < 1200:
                            continue
                        rk = _path_rank(rel)
                        script_m = re.search(r'<script[^>]*>([\s\S]*?)</script>', txt)
                        name_src = script_m.group(1) if script_m else txt
                        nm = re.search(r'\bname\s*:\s*[\'"`]([A-Za-z0-9_-]+)[\'"`]', name_src)
                        if nm:
                            _put(nm.group(1), rel, rk)
                        stem = os.path.splitext(fname)[0].lower()
                        if stem != "index":
                            _put(stem, rel, rk)
                        else:
                            parent_dir = os.path.basename(root).lower()
                            if parent_dir:
                                _put(parent_dir, rel, rk)
                    elif fname.endswith((".js", ".ts")) and (
                        "main" in fname.lower()
                        or "component" in rel.lower()
                        or "plugin" in rel.lower()
                        or "global" in fname.lower()
                        or any(
                            fnmatch.fnmatch(rel, pat)
                            for pat in (getattr(self._get_ui_dialect(), "component_barrel_globs", None) or [])
                            if pat
                        )
                    ):
                        try:
                            with open(full, "r", encoding="utf-8", errors="ignore") as f:
                                txt = f.read()
                        except Exception:
                            continue
                        # 收集文件内 import VarName from '...' 映射，支持 import X from '...'; Vue.component('x', X) 及批量对象注册
                        var_to_rel: Dict[str, str] = {}
                        for im in re.finditer(r'import\s+([A-Za-z_$][\w$]*)\s+from\s+[\'"`]([^\'"`]+)[\'"`]', txt):
                            spec = im.group(2).strip()
                            if spec.startswith(".") or spec.startswith("@/"):
                                res = self._resolve_vue_module_path(client_root, root, spec)
                                if res:
                                    var_to_rel[im.group(1)] = os.path.relpath(res, client_root).replace("\\", "/")

                        # 1) Vue.component('auditLog', () => import('@/views/...')) / app.component(...)
                        for vm in re.finditer(
                            r'(?:Vue|app)\.component\s*\(\s*[\'"`]([A-Za-z0-9_-]+)[\'"`]\s*,\s*[^)]*[\'"`](@?/[^\'"`]+)[\'"`]',
                            txt
                        ):
                            resolved = self._resolve_vue_module_path(client_root, root, vm.group(2).strip())
                            if resolved:
                                _put(vm.group(1), os.path.relpath(resolved, client_root).replace("\\", "/"), 0)

                        # 2) Vue.component('auditLog', AuditLogComp) / app.component(...)
                        for vm in re.finditer(
                            r'(?:Vue|app)\.component\s*\(\s*[\'"`]([A-Za-z0-9_-]+)[\'"`]\s*,\s*([A-Za-z_$][\w$]*)\s*\)',
                            txt
                        ):
                            target = var_to_rel.get(vm.group(2))
                            if target:
                                _put(vm.group(1), target, 0)

                        # 3) 桶文件批量全局注册 (如 components/system/index.js 中 const comps = { retrievalDetail, ... }; Vue.component(...))
                        if var_to_rel and ("Vue.component" in txt or "app.component" in txt or "install" in txt):
                            for var_name, target_rel in var_to_rel.items():
                                # 业务视图目录赋予最高优先级 0，公共 design_system 目录保持较低优先级 2 避免覆盖业务组件
                                batch_rank = 0 if "/views/" in target_rel.lower() else 2
                                _put(var_name, target_rel, batch_rank)
                            # 若对象映射中显式重命名了组件键 (如 'myAlias': RealComp)
                            for km in re.finditer(r'[\'"`]?([A-Za-z0-9_-]+)[\'"`]?\s*:\s*([A-Za-z_$][\w$]*)\b', txt):
                                target_rel = var_to_rel.get(km.group(2))
                                if target_rel:
                                    batch_rank = 0 if "/views/" in target_rel.lower() else 2
                                    _put(km.group(1), target_rel, batch_rank)

        index = {k: v[1] for k, v in ranked.items()}
        with self._cache_lock:
            self._global_comp_cache[client_root] = index
        return index

    def _collect_child_vue_components(self, client_root: str, comp_rel: str, max_depth: int = 2) -> List[str]:
        """沿着 import 链及动态壳组件 <component is='...'> 追踪当前视图引用的真实业务子组件 (.vue)"""
        visited: Set[str] = {comp_rel}
        result: List[str] = []
        queue: List[Tuple[str, int]] = [(comp_rel, 0)]

        while queue:
            cur_rel, depth = queue.pop(0)
            if depth >= max_depth:
                continue
            cur_full = os.path.join(client_root, cur_rel)
            if not os.path.isfile(cur_full):
                continue
            try:
                with open(cur_full, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read()
            except Exception:
                continue

            cur_dir = os.path.dirname(cur_full)
            script_src = self._extract_script_block(content)
            import_specs: List[str] = []
            ast_imp = js_ast.extract_es_imports_ast(script_src)
            has_ast_imp = bool(
                ast_imp and (ast_imp.get("named") or ast_imp.get("default_or_ns") or ast_imp.get("dynamic"))
            )
            if has_ast_imp:
                for _alias, mod in ast_imp.get("default_or_ns", []):
                    import_specs.append(mod)
                for mod, _specs in ast_imp.get("named", []):
                    import_specs.append(mod)
                for mod in ast_imp.get("dynamic", []):
                    import_specs.append(mod)
            else:
                for m in re.finditer(r'(?:from\s+|import\s*\(\s*)[\'"`]([^\'"`]+)[\'"`]', content):
                    import_specs.append(m.group(1).strip())

            # 1. 匹配静态 import X from '...' 与异步 () => import('...')
            for spec in import_specs:
                spec = (spec or "").strip()
                if not (spec.startswith(".") or spec.startswith("@/")):
                    continue
                if "components/layouts" in spec or "/mixins/" in spec or spec.startswith("@/mixins/"):
                    continue
                resolved = self._resolve_vue_module_path(client_root, cur_dir, spec)
                if not resolved:
                    continue
                child_rel = os.path.relpath(resolved, client_root).replace("\\", "/")
                if child_rel not in visited:
                    visited.add(child_rel)
                    result.append(child_rel)
                    queue.append((child_rel, depth + 1))

            # 2. 穿透低代码/动态壳组件: <component is="auditLog">、:is="'homeIndex'"、:is="varName" 或方言自定义壳标签
            dyn_names: List[str] = []
            ui_d = self._get_ui_dialect()
            extra_shells = [
                re.escape(t.strip())
                for t in (getattr(ui_d, "shell_component_tags", None) or [])
                if t and re.match(r'^[A-Za-z][A-Za-z0-9_-]*$', t.strip())
            ]
            shell_tag_alt = "|".join(["component"] + extra_shells)
            for dm in re.finditer(rf'<(?:{shell_tag_alt})\b[^>]*?\b(?:is|component|page)\s*=\s*["\']([A-Za-z0-9_-]+)["\']', content, re.IGNORECASE):
                dyn_names.append(dm.group(1).strip())
            for dm in re.finditer(rf'<(?:{shell_tag_alt})\b[^>]*?:(?:is|component|page)\s*=\s*"\'([A-Za-z0-9_-]+)\'"', content, re.IGNORECASE):
                dyn_names.append(dm.group(1).strip())

            # 解析变量绑定形式 :is="componentName" -> lookup data()/ref() 中的字符串常量
            var_refs = re.findall(
                rf'<(?:{shell_tag_alt})\b[^>]*?:(?:is|component|page)\s*=\s*["\']([A-Za-z_$][\w$]*)["\']',
                content,
                re.IGNORECASE,
            )
            if var_refs:
                str_bindings = js_ast.extract_component_string_bindings_ast(script_src)
                if str_bindings is None:
                    str_bindings = {}
                for vname in var_refs:
                    val = str_bindings.get(vname)
                    if not val:
                        vm = re.search(
                            rf'\b{re.escape(vname)}\s*[:=]\s*(?:ref\s*\(\s*)?[\'"`]([A-Za-z0-9_-]+)[\'"`]',
                            script_src,
                        )
                        val = vm.group(1).strip() if vm else ""
                    if val:
                        dyn_names.append(val)

            gidx = self._get_global_component_index(client_root) if (dyn_names or len(content) < 1800) else {}
            for dname in dyn_names:
                target_rel = gidx.get(dname.lower())
                if target_rel and target_rel not in visited:
                    visited.add(target_rel)
                    result.append(target_rel)
                    queue.append((target_rel, depth + 1))

            # 3. 薄壳自定义全局 kebab-case 标签穿透 (如 <preview-file ...> 未显式 import 时按全局组件索引解析)
            if len(content) < 1800 and len(visited) == 1:
                tpl_src = self._extract_template_block(content)
                ui_lib_prefixes = ("x-", "el-", "a-", "n-", "t-", "van-", "vxe-", "router-", "keep-alive", "transition")
                for tm in re.finditer(r'<([a-z][a-z0-9]*(?:-[a-z0-9]+)+)(?=\s|/|>)', tpl_src):
                    tag_name = tm.group(1).lower()
                    if tag_name.startswith(ui_lib_prefixes):
                        continue
                    target_rel = gidx.get(tag_name) or gidx.get(tag_name.replace("-", ""))
                    if target_rel and target_rel not in visited:
                        visited.add(target_rel)
                        result.append(target_rel)
                        queue.append((target_rel, depth + 1))

        return result

    @staticmethod
    def _resolve_vue_module_path(client_root: str, current_dir: str, import_spec: str) -> Optional[str]:
        if import_spec.startswith("@/"):
            base = os.path.join(client_root, import_spec.replace("@/", "src/").replace("/", os.sep))
        elif import_spec.startswith("."):
            base = os.path.normpath(os.path.join(current_dir, import_spec))
        else:
            return None

        for candidate in [base, base + ".vue", os.path.join(base, "index.vue")]:
            if os.path.isfile(candidate) and candidate.endswith(".vue"):
                return candidate
        return None

    def discover_entries(self, client_root: str, include_standalone: bool = False) -> List[ClientEntry]:
        entries: List[ClientEntry] = []
        seen_components: Set[str] = set()
        consumed_components: Set[str] = set()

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
                logger.warning("[VueAdapter] 读取路由文件 %s 失败: %s", rf, e)

        # 追踪路由入口所引用的子组件，避免重复作为孤立视图扫描
        for e in entries:
            children = self._collect_child_vue_components(client_root, e.component_path, max_depth=2)
            e.consumed_components = children
            consumed_components.update(children)

        # 仅当显式开启 include_standalone 时才扫描未被路由引用的独立顶层视图
        if include_standalone:
            views_dir = os.path.join(client_root, "src", "views")
            if os.path.isdir(views_dir):
                for root, _, files in os.walk(views_dir):
                    for f in files:
                        if not f.endswith(".vue"):
                            continue
                        full_path = os.path.join(root, f)
                        rel_path = os.path.relpath(full_path, client_root).replace("\\", "/")
                        lower_rel = rel_path.lower()
                        if rel_path in seen_components or rel_path in consumed_components:
                            continue
                        if any(skip in lower_rel for skip in ("/components/", "demo", "/test/")):
                            continue
                        seen_components.add(rel_path)
                        name = os.path.basename(os.path.dirname(full_path))
                        if name in ["index", "views", "src"] or f != "index.vue":
                            name = os.path.splitext(f)[0]
                        entries.append(ClientEntry(
                            entry_id=f"view_{rel_path}",
                            entry_title=f"视图: {name}",
                            route_path=f"/{name}",
                            component_path=rel_path,
                            module="views_standalone",
                            is_standalone=True
                        ))

        return entries

    def _parse_router_content(self, content: str, router_file: str, client_root: str, seen: set) -> List[ClientEntry]:
        entries: List[ClientEntry] = []
        cleaned = self._strip_js_comments(content)
        router_dir = os.path.dirname(router_file)

        # 收集路由文件顶层静态导入映射: import UserView from '@/views/user/index.vue' 或 '../views/user.vue'
        static_imports: Dict[str, str] = {}
        for im in re.finditer(r'import\s+([A-Za-z_$][\w$]*)\s+from\s+[\'"`]([^\'"`]+)[\'"`]', cleaned):
            spec = im.group(2).strip()
            if spec.startswith("@/") or spec.startswith("."):
                resolved = self._resolve_vue_module_path(client_root, router_dir, spec)
                if resolved:
                    static_imports[im.group(1)] = os.path.relpath(resolved, client_root).replace("\\", "/")

        seen_route_keys: Set[Tuple[str, str]] = set()
        # 找到顶层数组中的路由树并递归遍历 (兼容 const routes = [...] 与 export default [...])
        for arr_m in re.finditer(r'(?:=|export\s+default)\s*\[', cleaned):
            bracket_idx = arr_m.end() - 1
            end_idx = self._find_matching_delimiter(cleaned, bracket_idx, "[", "]")
            if end_idx != -1:
                arr_body = cleaned[bracket_idx:end_idx + 1]
                self._walk_route_array(
                    arr_body, [], "", router_file, client_root, seen, entries,
                    static_imports=static_imports, seen_route_keys=seen_route_keys
                )

        return entries

    @staticmethod
    def _join_route_path(parent_path: str, child_path: str) -> str:
        c = (child_path or "").strip()
        if not c:
            return parent_path or "/"
        if c.startswith("/"):
            return c
        p = (parent_path or "").rstrip("/")
        return f"{p}/{c}" if p else f"/{c}"

    def _walk_route_array(
        self,
        array_text: str,
        parent_titles: List[str],
        parent_path: str,
        router_file: str,
        client_root: str,
        seen: set,
        entries: List[ClientEntry],
        static_imports: Optional[Dict[str, str]] = None,
        seen_route_keys: Optional[Set[Tuple[str, str]]] = None
    ):
        router_dir = os.path.dirname(router_file)
        static_imports = static_imports or {}
        if seen_route_keys is None:
            seen_route_keys = set()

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

            p_match = re.search(r'\bpath\s*:\s*[\'"`]([^\'"`]*)[\'"`]', header_text)
            t_match = re.search(r'\btitle\s*:\s*[\'"`]([^\'"`]+)[\'"`]', header_text)
            n_match = re.search(r'\bname\s*:\s*[\'"`]([^\'"`]+)[\'"`]', header_text)
            code_match = re.search(r'\bcode\s*:\s*[\'"`]([^\'"`]+)[\'"`]', header_text)
            c_dyn = re.search(r'import\s*\(\s*[\'"`]((?:\.|@/)[^\'"`]+)[\'"`]\s*\)', header_text)
            c_ref = re.search(r'\bcomponent\s*:\s*([A-Za-z_$][\w$]*)\b', header_text) if not c_dyn else None

            title = ""
            if t_match:
                title = t_match.group(1).strip()
            elif n_match:
                title = n_match.group(1).strip()

            next_titles = parent_titles + ([title] if title else [])
            raw_path = p_match.group(1).strip() if p_match else ""
            full_route_path = self._join_route_path(parent_path, raw_path) if p_match else parent_path

            comp_rel = ""
            if c_dyn:
                comp_raw = c_dyn.group(1).strip()
                if comp_raw.startswith("@/"):
                    comp_rel = comp_raw.replace("@/", "src/").replace("\\", "/")
                else:
                    resolved = self._resolve_vue_module_path(client_root, router_dir, comp_raw)
                    if resolved:
                        comp_rel = os.path.relpath(resolved, client_root).replace("\\", "/")
            elif c_ref and c_ref.group(1) in static_imports:
                comp_rel = static_imports[c_ref.group(1)]

            if p_match and comp_rel:
                # 跳过纯布局壳组件 (如 components/layouts/index.vue)
                is_layout = ("components/layouts" in comp_rel or "/layout/" in comp_rel.lower()) and children_body != ""
                if not is_layout:
                    if not comp_rel.endswith(".vue") and not comp_rel.endswith(".js"):
                        if os.path.exists(os.path.join(client_root, comp_rel + ".vue")):
                            comp_rel = comp_rel + ".vue"
                        elif os.path.exists(os.path.join(client_root, comp_rel, "index.vue")):
                            comp_rel = comp_rel + "/index.vue"

                    display_title = " -> ".join(next_titles) if next_titles else (full_route_path.strip("/").split("/")[-1] or "未命名入口")
                    rkey = (full_route_path, comp_rel)
                    if rkey not in seen_route_keys:
                        seen_route_keys.add(rkey)
                        seen.add(comp_rel)
                        entries.append(ClientEntry(
                            entry_id=f"route_{full_route_path}",
                            entry_title=display_title,
                            route_path=full_route_path,
                            component_path=comp_rel,
                            module=os.path.basename(router_file),
                            meta={"menu_code": code_match.group(1)} if code_match else {}
                        ))

            if children_body:
                self._walk_route_array(
                    children_body, next_titles, full_route_path, router_file, client_root, seen, entries,
                    static_imports=static_imports, seen_route_keys=seen_route_keys
                )

    # ------------------------------------------------------------------
    # 2. UI 规则、字段字典与交互动作聚合提取
    # ------------------------------------------------------------------
    def extract_ui_rules(self, client_root: str, component_path: str) -> UIRules:
        rules = UIRules()
        full_comp_path = os.path.join(client_root, component_path)
        if not os.path.isfile(full_comp_path):
            return rules

        child_rels = self._collect_child_vue_components(client_root, component_path, max_depth=2)
        rules.aggregated_components = child_rels
        all_vue_rels = [component_path] + child_rels

        seen_files: Set[str] = set()
        seen_field_keys: Set[Tuple[str, str]] = set()
        seen_action_keys: Set[Tuple[str, str]] = set()

        entry_is_thin_shell = False
        try:
            with open(full_comp_path, "r", encoding="utf-8", errors="ignore") as ef:
                entry_raw = ef.read(2048)
            entry_is_thin_shell = len(entry_raw) < 1200 and bool(child_rels)
        except Exception:
            entry_is_thin_shell = False
        promoted_children = set(child_rels[:2]) if entry_is_thin_shell else set()

        for vrel in all_vue_rels:
            vfull = os.path.join(client_root, vrel)
            if not os.path.isfile(vfull) or vfull in seen_files:
                continue
            seen_files.add(vfull)

            with open(vfull, "r", encoding="utf-8", errors="ignore") as f:
                comp_content = f.read()

            vdir = os.path.dirname(vfull)
            related_files = [vfull]
            extra_cfg_names = ["custom.js", "custom.ts", "config.js", "rules.js"]
            ui_d = self._get_ui_dialect()
            if ui_d and getattr(ui_d, "field_config_files", None):
                for fn in ui_d.field_config_files:
                    if fn and fn not in extra_cfg_names:
                        extra_cfg_names.append(fn)
            for extra_name in extra_cfg_names:
                extra_path = os.path.join(vdir, extra_name)
                if os.path.isfile(extra_path) and extra_path not in seen_files:
                    seen_files.add(extra_path)
                    related_files.append(extra_path)

            for fpath in related_files:
                try:
                    with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                        c = f.read()
                    self._extract_rules_from_text(
                        c, os.path.basename(fpath), rules, seen_field_keys, seen_action_keys
                    )
                except Exception as e:
                    logger.warning("[VueAdapter] 读取规则文件 %s 失败: %s", fpath, e)

            # 收集高价值源码切片 (主组件及薄壳穿透后的主业务子组件保留 8000 字符，其余子组件保留 4000 字符)
            limit = 8000 if (vrel == component_path or vrel in promoted_children) else 4000
            script_m = re.search(r'<script[^>]*>([\s\S]*?)</script>', comp_content)
            if script_m:
                script_body = script_m.group(1).strip()
                if len(script_body) > limit:
                    script_body = script_body[:limit] + "\n// ... (script 已截断)"
                rules.raw_snippets.append(f"### 组件脚本 ({vrel})\n```javascript\n{script_body}\n```")

            for extra_name in ["custom.js", "custom.ts"]:
                extra_path = os.path.join(vdir, extra_name)
                if os.path.isfile(extra_path):
                    extra_rel = os.path.relpath(extra_path, client_root).replace("\\", "/")
                    tag = f"### 配置文件 ({extra_rel})"
                    if any(tag in s for s in rules.raw_snippets):
                        continue
                    with open(extra_path, "r", encoding="utf-8", errors="ignore") as f:
                        custom_body = f.read().strip()
                    if len(custom_body) > 5000:
                        custom_body = custom_body[:5000] + "\n// ... (custom.js 已截断)"
                    rules.raw_snippets.append(f"{tag}\n```javascript\n{custom_body}\n```")

        return rules

    @staticmethod
    def _classify_section(var_name: str) -> str:
        vl = var_name.lower()
        if "search" in vl or "filter" in vl:
            return "查询区"
        if "form" in vl:
            return "表单"
        if "table" in vl or "cols" in vl or "column" in vl:
            return "列表"
        return var_name

    def _extract_rules_from_text(
        self,
        text: str,
        source_name: str,
        rules: UIRules,
        seen_field_keys: Optional[Set[Tuple[str, str]]] = None,
        seen_action_keys: Optional[Set[Tuple[str, str]]] = None,
    ):
        if seen_field_keys is None:
            seen_field_keys = set()
        if seen_action_keys is None:
            seen_action_keys = set()

        # 1. 解析导出的或组件内的列/表单数组配置 (优先通过 tree-sitter AST 提取，失败平滑回退括号匹配)
        ui_d = self._get_ui_dialect()
        extra_arr_names = [
            re.escape(n.strip())
            for n in (getattr(ui_d, "form_config_array_names", None) or [])
            if n and re.match(r'^[A-Za-z_$][\w$]*$', n.strip())
        ]
        js_part = self._extract_script_block(text) if ("<template" in text or "<script" in text) else text
        ast_arrays = js_ast.extract_object_arrays_ast(js_part)
        extracted_arrays: List[Tuple[str, List[str]]] = []
        if ast_arrays:
            extracted_arrays.extend(ast_arrays)
        else:
            arr_name_group = r'[A-Za-z_$][\w$]*'
            if extra_arr_names:
                arr_name_group = rf'(?:{arr_name_group}|{"|".join(extra_arr_names)})'
            arr_pattern = re.compile(
                rf'(?:export\s+(?:const|let|var)\s+|(?:const|let|var)\s+|this\.|^\s*)({arr_name_group})(?:\s*:\s*[^=:\r\n]+?)?\s*[:=]\s*\[',
                re.MULTILINE
            )
            for m in arr_pattern.finditer(text):
                bracket_idx = m.end() - 1
                end_idx = self._find_matching_delimiter(text, bracket_idx, "[", "]")
                if end_idx == -1:
                    continue
                objs = self._extract_top_level_objects_in_array(text[bracket_idx:end_idx + 1])
                if objs:
                    extracted_arrays.append((m.group(1), objs))

        for var_name, col_objs in extracted_arrays:
            section_name = self._classify_section(var_name)
            # 内容门禁：仅当数组元素具备字段配置特征 (label + prop/type，或 required 约束)
            # 时才认定为字段配置数组，避免把普通数据数组误当作字段定义。
            field_like_cnt = sum(
                1 for obj in col_objs
                if re.search(r'\brequired\s*:', obj)
                or (
                    re.search(r'\blabel\s*:\s*[\'"`]', obj)
                    and re.search(r'\b(?:prop|type)\s*:\s*[\'"`]', obj)
                )
            )
            if field_like_cnt == 0:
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
                is_required = bool(re.search(r'\brequired\s*:\s*true\b', obj))
                if is_required:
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
                    constraints.append(f"校验器={val_m.group(1)}")

                # JS 内静态 disabled / showIf 条件显隐
                disabled_str = ""
                if re.search(r'\bdisabled\s*:\s*true\b', obj):
                    disabled_str = "disabled: true"
                    rules.state_controls.append(f"[{source_name}] 字段 {field_desc} 为只读禁用状态 (disabled: true)")
                showif_m = re.search(r'\bshowIf\s*:\s*([^\n,}]+)', obj)
                showif_str = ""
                if showif_m:
                    showif_str = showif_m.group(1).strip()
                    rules.state_controls.append(f"[{source_name}] 字段 {field_desc} 动态显隐条件: showIf={showif_str}")

                # 字典与选项枚举 (兼容 dicCode / dictCode / dictType / dict_code / dict_type 及方言自定义键)
                obj_dict_keys = ["dicCode", "dictCode", "dictType", "dict_code", "dict_type"]
                for ek in (getattr(ui_d, "dict_code_arg_keys", None) or []):
                    if ek and re.match(r'^[A-Za-z_$][\w$]*$', ek.strip()) and ek.strip() not in obj_dict_keys:
                        obj_dict_keys.append(ek.strip())
                obj_dk_alt = "|".join(re.escape(k) for k in obj_dict_keys)
                dic_m = re.search(rf'\b(?:{obj_dk_alt})\s*:\s*[\'"`]([^\'"`]+)[\'"`]', obj)
                dict_code = dic_m.group(1) if dic_m else ""
                if dict_code:
                    rules.data_mappings.append(f"[{source_name}] 字段 {field_desc} 关联系统字典 `{dict_code}`")

                opt_pairs = []
                opt_m = re.search(r'\b(radio|select)\s*:\s*\[', obj)
                if opt_m:
                    opt_start = opt_m.end() - 1
                    opt_end = self._find_matching_delimiter(obj, opt_start, "[", "]")
                    if opt_end != -1:
                        opt_items = self._extract_top_level_objects_in_array(obj[opt_start:opt_end + 1])
                        for oi in opt_items:
                            ol = re.search(r'\blabel\s*:\s*[\'"`]([^\'"`]+)[\'"`]', oi)
                            ov = re.search(r'\bvalue\s*:\s*[\'"`]([^\'"`]+)[\'"`]', oi)
                            if ol and ov:
                                opt_pairs.append(f"{ol.group(1)}={ov.group(1)}")
                        if opt_pairs:
                            rules.data_mappings.append(f"[{source_name}] 字段 {field_desc} 枚举选项: [{', '.join(opt_pairs)}]")

                # 结构化记录 FieldSpec
                fkey = (prop or lbl, section_name)
                if fkey not in seen_field_keys:
                    seen_field_keys.add(fkey)
                    rules.fields.append(FieldSpec(
                        label=lbl or prop,
                        prop=prop,
                        widget_type=ftype,
                        source_section=section_name,
                        required=is_required,
                        constraints=", ".join(constraints),
                        options=opt_pairs,
                        dict_code=dict_code,
                        show_if=showif_str,
                        disabled=disabled_str,
                    ))

            if labels:
                rules.data_mappings.append(f"[{source_name}] `{var_name}` 定义包含字段: {', '.join(labels[:15])}")

        html_dict_keys = ["dictName", "dictCode", "dicCode", "dictType", "dict-name", "dict-code", "dict-type"]
        for ek in (getattr(ui_d, "dict_code_arg_keys", None) or []):
            if ek and re.match(r'^[A-Za-z_$-][\w$-]*$', ek.strip()) and ek.strip() not in html_dict_keys:
                html_dict_keys.append(ek.strip())
        html_dk_alt = "|".join(re.escape(k) for k in html_dict_keys)
        html_dict_re = re.compile(rf'(?<!:)\b(?:{html_dk_alt})\s*=\s*[\'"]([A-Za-z0-9_$.:-]{{2,}})[\'"]')
        attr_dict_codes: List[str] = []

        # 1.5 多 UI 组件库模板表单项 (<el/a/x/n/t-form-item>)、列表列 (*-table-column) 与无包装 v-model 控件
        for tag, attrs, _s, end_open, self_closing in self._iter_html_open_tags(
            text, ("el-form-item", "a-form-item", "x-form-item", "n-form-item", "t-form-item")
        ):
            close_tag = f"</{tag}>"
            body = ""
            if not self_closing:
                close_pos = text.lower().find(close_tag, end_open, min(len(text), end_open + 2500))
                if close_pos != -1:
                    body = text[end_open:close_pos]
            lbl_m = re.search(r'(?<!:)\blabel\s*=\s*[\'"]([^\'"]+)[\'"]', attrs)
            prop_m = re.search(r'(?<!:)\b(?:prop|name)\s*=\s*[\'"]([^\'"]+)[\'"]', attrs)
            lbl = lbl_m.group(1).strip().rstrip("：:") if lbl_m else ""
            prop = prop_m.group(1).strip() if prop_m else ""
            if not lbl and not prop:
                continue
            is_req = bool(re.search(r'(?:^|\s):?required(?:\s*=\s*[\'"]true[\'"]|\s|$)', attrs))
            widget = "input"
            if re.search(r'<(?:el|a|x|n|t)-select\b', body, re.IGNORECASE):
                widget = "select"
            elif re.search(r'<(?:el|a|x|n|t)-date-picker\b', body, re.IGNORECASE):
                widget = "date"
            elif re.search(r'<(?:el|a|x|n|t)-radio(?:-group)?\b', body, re.IGNORECASE):
                widget = "radio"
            elif re.search(r'<(?:el|a|x|n|t)-switch\b', body, re.IGNORECASE):
                widget = "switch"
            elif re.search(r'<(?:el|a|x|n|t)-upload\b', body, re.IGNORECASE):
                widget = "upload"
            elif re.search(r'<(?:el|a|x|n|t)-text-area\b|type\s*=\s*[\'"]textarea[\'"]', body, re.IGNORECASE):
                widget = "textarea"
            ml_m = re.search(r'\bmaxlength\s*=\s*[\'"]?(\d+)', body)
            c_str = f"最大长度={ml_m.group(1)}" if ml_m else ""
            d_m = html_dict_re.search(attrs + " " + body)
            d_code = d_m.group(1).strip() if d_m else ""
            if d_code and (d_code.startswith(("/", "http://", "https://")) or " " in d_code):
                d_code = ""
            if d_code:
                attr_dict_codes.append(d_code)
                rules.data_mappings.append(f"[{source_name}] 字段 '{lbl or prop}' ({prop}) 关联系统字典 `{d_code}`")
            fkey = (prop or lbl, "表单")
            if fkey not in seen_field_keys:
                seen_field_keys.add(fkey)
                rules.fields.append(FieldSpec(
                    label=lbl or prop,
                    prop=prop,
                    widget_type=widget,
                    source_section="表单",
                    required=is_req,
                    constraints=c_str,
                    dict_code=d_code,
                ))
            if is_req:
                rules.validation_rules.append(f"[{source_name}] 字段 '{lbl or prop}' ({prop}) 为必填项 (required)")

        for _tag, attrs, _s, _e, _sc in self._iter_html_open_tags(
            text, ("el-table-column", "a-table-column", "x-table-column", "vxe-column", "vxe-table-column")
        ):
            lbl_m = re.search(r'(?<!:)\blabel\s*=\s*[\'"]([^\'"]+)[\'"]', attrs)
            prop_m = re.search(r'(?<!:)\bprop\s*=\s*[\'"]([^\'"]+)[\'"]', attrs)
            lbl = lbl_m.group(1).strip() if lbl_m else ""
            prop = prop_m.group(1).strip() if prop_m else ""
            if not lbl or lbl in ("操作", "序号"):
                continue
            d_m = html_dict_re.search(attrs)
            d_code = d_m.group(1).strip() if d_m else ""
            if d_code and (d_code.startswith(("/", "http://", "https://")) or " " in d_code):
                d_code = ""
            if d_code:
                attr_dict_codes.append(d_code)
                rules.data_mappings.append(f"[{source_name}] 列 '{lbl}' ({prop}) 关联系统字典 `{d_code}`")
            fkey = (prop or lbl, "列表")
            if fkey not in seen_field_keys:
                seen_field_keys.add(fkey)
                rules.fields.append(FieldSpec(
                    label=lbl,
                    prop=prop,
                    widget_type="column",
                    source_section="列表",
                    dict_code=d_code,
                ))

        # 1.55 自定义布局页面中未包裹 form-item 的显式表单控件 (v-model="form.xxx" / "query.xxx")
        standalone_widgets = (
            "el-input", "el-select", "el-date-picker", "el-switch", "el-radio-group",
            "el-checkbox", "el-input-number", "a-input", "a-select", "a-date-picker", "a-switch",
            "x-input", "x-select", "x-text-area", "x-date-picker", "x-switch", "x-radio-group", "x-checkbox",
        )
        form_obj_prefixes = ("form.", "model.", "formdata.", "ruleform.", "dataform.", "editform.", "draft.")
        query_obj_prefixes = ("query.", "queryparams.", "searchform.", "filterform.", "filters.", "search.")
        for tag, attrs, _s, _e, _sc in self._iter_html_open_tags(text, standalone_widgets):
            vm_m = re.search(r'\bv-model(?:\.\w+)?\s*=\s*[\'"]([^\'"]+)[\'"]', attrs)
            if not vm_m:
                continue
            vexpr = vm_m.group(1).strip()
            vl = vexpr.lower()
            ph_m = re.search(r'(?<!:)\bplaceholder\s*=\s*[\'"]([^\'"]+)[\'"]', attrs)
            ph = ph_m.group(1).strip() if ph_m else ""
            if vl.startswith(form_obj_prefixes):
                section = "表单"
            elif vl.startswith(query_obj_prefixes):
                section = "查询区"
            elif ph and any(k in ph for k in ("请输入", "请选择", "请填写")):
                section = "表单"
            else:
                continue
            prop = vexpr.split(".")[-1].strip()
            if not prop or prop.lower() in ("visible", "dialogvisible", "loading", "show", "open", "active"):
                continue
            lbl = re.sub(r'^(?:请输入|请选择|请填写|搜索|按)\s*', '', ph).split("（")[0].split("(")[0].strip("，,。 ") if ph else ""
            if not lbl or len(lbl) > 24:
                lbl = prop
            wtype = tag.split("-", 1)[1] if "-" in tag else tag
            if re.search(r'type\s*=\s*[\'"]textarea[\'"]', attrs, re.IGNORECASE):
                wtype = "textarea"
            ml_m = re.search(r'\bmaxlength\s*=\s*[\'"]?(\d+)', attrs)
            c_str = f"最大长度={ml_m.group(1)}" if ml_m else ""
            fkey = (prop, section)
            if fkey not in seen_field_keys:
                seen_field_keys.add(fkey)
                rules.fields.append(FieldSpec(
                    label=lbl,
                    prop=prop,
                    widget_type=wtype,
                    source_section=section,
                    constraints=c_str,
                ))

        # 1.6 ElementUI / AntD 对象式表单校验规则 (兼容 Options API / computed rules() / Vue 3 reactive/ref，仅扫顶层键防 trigger 误判)
        clean_for_rules = self._strip_js_comments(text)
        field_by_prop = {f.prop: f for f in rules.fields if f.prop and f.source_section == "表单"}
        rules_open_pat = re.compile(
            r'(?:\b(?:formRules|rules)\s*[:=]\s*(?:(?:reactive|ref)\s*\(\s*)?\{|\b(?:formRules|rules)\s*\(\s*\)\s*\{\s*return\s*\{)'
        )
        for rm in rules_open_pat.finditer(clean_for_rules):
            open_b = rm.end() - 1
            close_b = self._find_matching_delimiter(clean_for_rules, open_b, "{", "}")
            if close_b == -1:
                continue
            rules_body = clean_for_rules[open_b + 1:close_b]
            # 逐顶层属性扫描，跳过嵌套 [...] 与 {...}
            pos = 0
            rlen = len(rules_body)
            key_re = re.compile(r'[\'"]?([A-Za-z_]\w*)[\'"]?\s*:\s*\[')
            while pos < rlen:
                km = key_re.search(rules_body, pos)
                if not km:
                    break
                # 确保 key 前面不在深层括号内
                prop_name = km.group(1)
                arr_s = km.end() - 1
                arr_e = self._find_matching_delimiter(rules_body, arr_s, "[", "]")
                if arr_e == -1:
                    break
                pos = arr_e + 1
                if prop_name in ("trigger", "type", "enum"):
                    continue
                arr_slice = rules_body[arr_s:arr_e + 1]
                is_req = bool(re.search(r'\brequired\s*:\s*true\b', arr_slice))
                msgs = re.findall(r'\bmessage\s*:\s*[\'"`]([^\'"`]+)[\'"`]', arr_slice)
                min_m = re.search(r'\bmin\s*:\s*(\d+)', arr_slice)
                max_m = re.search(r'\bmax\s*:\s*(\d+)', arr_slice)
                val_m = re.search(r'\bvalidator\s*:\s*([A-Za-z_]\w*)', arr_slice)
                cparts = []
                if min_m or max_m:
                    cparts.append(f"长度=[{min_m.group(1) if min_m else '0'}, {max_m.group(1) if max_m else '+∞'}]")
                if val_m:
                    cparts.append(f"校验器={val_m.group(1)}")
                if msgs:
                    cparts.append(f"提示={msgs[0]}")
                if is_req:
                    rules.validation_rules.append(
                        f"[{source_name}] 字段 '{prop_name}' 表单规则为必填项" + (f" ({msgs[0]})" if msgs else "")
                    )
                elif cparts:
                    rules.validation_rules.append(f"[{source_name}] 字段 '{prop_name}' 规则约束: {', '.join(cparts)}")

                if prop_name in field_by_prop:
                    ff = field_by_prop[prop_name]
                    if is_req:
                        ff.required = True
                    if cparts:
                        extra_c = ", ".join(cparts)
                        ff.constraints = f"{ff.constraints}; {extra_c}" if ff.constraints else extra_c
                elif is_req or cparts:
                    fkey = (prop_name, "表单")
                    if fkey not in seen_field_keys:
                        seen_field_keys.add(fkey)
                        new_f = FieldSpec(
                            label=prop_name,
                            prop=prop_name,
                            widget_type="",
                            source_section="表单",
                            required=is_req,
                            constraints=", ".join(cparts),
                        )
                        rules.fields.append(new_f)
                        field_by_prop[prop_name] = new_f

        # 1.65 低代码规则列表数组格式 (如 custom.js 中 XForm_QeT_RulesList = [{ name: "issueTitle", rules: "required", msg: "..." }])
        for _r_var_name, r_objs in extracted_arrays:
            rule_items = [
                obj for obj in r_objs
                if re.search(r'\bname\s*:\s*[\'"`][A-Za-z_]\w*[\'"`]', obj)
                and re.search(r'\brules\s*:\s*[\'"`][^\'"`]+[\'"`]', obj)
            ]
            if not rule_items:
                continue
            for r_obj in rule_items:
                nm_m = re.search(r'\bname\s*:\s*[\'"`]([A-Za-z_]\w*)[\'"`]', r_obj)
                rl_m = re.search(r'\brules\s*:\s*[\'"`]([^\'"`]+)[\'"`]', r_obj)
                if not nm_m or not rl_m:
                    continue
                prop_name = nm_m.group(1).strip()
                rule_str = rl_m.group(1).strip()
                msg_m = re.search(r'\b(?:msg|message)\s*:\s*[\'"`]([^\'"`]+)[\'"`]', r_obj)
                msg_str = msg_m.group(1).strip() if msg_m else ""
                is_req = "required" in rule_str.lower()
                if is_req:
                    rules.validation_rules.append(
                        f"[{source_name}] 字段 '{prop_name}' 低代码规则为必填项" + (f" ({msg_str})" if msg_str else "")
                    )
                elif msg_str:
                    rules.validation_rules.append(f"[{source_name}] 字段 '{prop_name}' 规则 ({rule_str}): {msg_str}")

                if prop_name in field_by_prop:
                    ff = field_by_prop[prop_name]
                    if is_req:
                        ff.required = True
                    if msg_str and msg_str not in (ff.constraints or ""):
                        ff.constraints = f"{ff.constraints}; 提示={msg_str}" if ff.constraints else f"提示={msg_str}"
                elif is_req or msg_str:
                    fkey = (prop_name, "表单")
                    if fkey not in seen_field_keys:
                        seen_field_keys.add(fkey)
                        new_f = FieldSpec(
                            label=prop_name,
                            prop=prop_name,
                            widget_type="",
                            source_section="表单",
                            required=is_req,
                            constraints=f"提示={msg_str}" if msg_str else "",
                        )
                        rules.fields.append(new_f)
                        field_by_prop[prop_name] = new_f

        # 2. 提取模板中的按钮与交互动作 (使用引号感知标签扫描，兼容 v-if="len > 0" 与 <x-button text="提交">)
        for tag, attrs, _s, end_open, self_closing in self._iter_html_open_tags(
            text, ("el-button", "a-button", "x-button", "n-button", "t-button", "van-button", "button")
        ):
            if self_closing:
                title_m = re.search(r'(?<!:)\b(?:text|title)\s*=\s*[\'"]([^\'"]+)[\'"]', attrs)
                label = title_m.group(1).strip() if title_m else ""
            else:
                close_pos = text.lower().find(f"</{tag}>", end_open, min(len(text), end_open + 160))
                if close_pos == -1:
                    continue
                inner = text[end_open:close_pos]
                label = re.sub(r'<[^>]+>', '', inner).strip()
                label = re.sub(r'\s+', ' ', label)
                if not label:
                    title_m = re.search(r'(?<!:)\b(?:text|title)\s*=\s*[\'"]([^\'"]+)[\'"]', attrs)
                    label = title_m.group(1).strip() if title_m else ""
            if not label or len(label) > 24 or "{{" in label:
                continue
            click_m = re.search(r'@click(?:\.\w+)?\s*=\s*[\'"`]([^\'"`]+)[\'"`]', attrs)
            handler = click_m.group(1).strip() if click_m else ""
            perm_m = re.search(r'v-permission\s*=\s*"\'([^\']+)\'"|v-permission\s*=\s*\'([^\']+)\'', attrs)
            perm = (perm_m.group(1) or perm_m.group(2)) if perm_m else ""
            dis_m = re.search(r':disabled\s*=\s*[\'"`]([^\'"`]+)[\'"`]', attrs)
            vif_m = re.search(r'v-if\s*=\s*[\'"`]([^\'"`]+)[\'"`]', attrs)
            guards = []
            if dis_m:
                guards.append(f"disabled={dis_m.group(1)}")
            if vif_m:
                guards.append(f"v-if={vif_m.group(1)}")
            akey = (label, handler)
            if akey not in seen_action_keys:
                seen_action_keys.add(akey)
                rules.actions.append(UIActionSpec(
                    name=label,
                    handler=handler,
                    permission=perm,
                    trigger_condition="; ".join(guards),
                ))

        # 3. 自定义校验函数回调 callBack('...')
        for m in re.finditer(r'callBack\s*\(\s*[\'"`]([^\'"`]+)[\'"`]\s*\)', text):
            rules.validation_rules.append(f"[{source_name}] 自定义校验提示: '{m.group(1)}'")

        # 4. 交互提示与二次确认 ($message / $confirm)
        for m in re.finditer(r'this\.\$message\.(?:error|warning|success)\s*\(\s*[\'"`]([^\'"`]+)[\'"`]\s*\)', text):
            rules.validation_rules.append(f"[{source_name}] 页面提示文案: '{m.group(1)}'")

        for m in re.finditer(r'this\.\$confirm\s*\(\s*[\'"`]([^\'"`]+)[\'"`]', text):
            rules.state_controls.append(f"[{source_name}] 危险/删除操作二次确认弹窗: '{m.group(1)}'")

        # 5. 模板权限指令 v-permission & 动态禁用 :disabled & 文件上传限制
        for m in re.finditer(r'v-permission\s*=\s*"\'([^\']+)\'"|v-permission\s*=\s*\'([^\']+)\'', text):
            perm_code = m.group(1) or m.group(2)
            rules.state_controls.append(f"[{source_name}] 前端按钮权限标识: `{perm_code}`")
            if perm_code not in rules.permissions:
                rules.permissions.append(perm_code)

        for m in re.finditer(r':disabled\s*=\s*[\'"`]([^\'"`]+)[\'"`]', text):
            rules.state_controls.append(f"[{source_name}] 控件动态禁用条件: `:disabled=\"{m.group(1)}\"`")

        for m in re.finditer(r'\baccept\s*=\s*[\'"`]([^\'"`]+)[\'"`]', text):
            rules.validation_rules.append(f"[{source_name}] 上传文件格式限制: `accept=\"{m.group(1)}\"`")

        # 6. 动态字典函数调用与对象参数识别 (支持含 $/./: 的编码、codeList 数组、文件内常量变量及 .casebuilder.yml 方言扩展)
        clean_text = self._strip_js_comments(text)
        local_consts = self._extract_js_string_constants(clean_text, extra_prefix_vars=self._get_api_prefix_vars())
        dict_code_pat = r'[A-Za-z0-9_$.:-]{2,}'
        dict_candidates: List[str] = list(attr_dict_codes)

        base_dict_fns = ["loadDict", "queryDictByCode", "queryDict", "getDict", "getDicts", "fetchDict"]
        extra_dict_fns = [
            fn.strip() for fn in (getattr(ui_d, "dict_call_functions", None) or [])
            if fn and re.match(r'^[A-Za-z_$][\w$.]*$', fn.strip())
        ]
        all_dict_fns = list(dict.fromkeys(base_dict_fns + extra_dict_fns))
        fn_alt = "|".join(re.escape(fn) for fn in all_dict_fns)

        base_dict_keys = ["dicCode", "dictCode", "dictType", "dict_code", "dict_type"]
        base_list_keys = ["codeList", "dictCodes", "dictCodeList", "dicCodes"]
        extra_dict_keys = [
            k.strip() for k in (getattr(ui_d, "dict_code_arg_keys", None) or [])
            if k and re.match(r'^[A-Za-z_$][\w$]*$', k.strip())
        ]
        key_alt = "|".join(re.escape(k) for k in dict.fromkeys(base_dict_keys + extra_dict_keys))
        list_key_alt = "|".join(re.escape(k) for k in dict.fromkeys(base_list_keys + extra_dict_keys))

        def _push_dict(val: str):
            v = (val or "").strip()
            if not v or v.startswith(("/", "http://", "https://")) or " " in v:
                return
            dict_candidates.append(v)

        # 6a) loadDict('CODE') / $enum.load('Module$Enum') / queryDictByCode('CODE') / 自定义方言函数('CODE')
        for dm in re.finditer(
            rf'(?:(?<![A-Za-z0-9_])(?:{fn_alt})|\$enum\.load)\s*\(\s*[\'"`]({dict_code_pat})[\'"`]',
            clean_text
        ):
            _push_dict(dm.group(1))
        # 6a2) loadDict(CONST_VAR) 解析同文件常量
        for dm in re.finditer(
            rf'(?:(?<![A-Za-z0-9_])(?:{fn_alt})|\$enum\.load)\s*\(\s*([A-Za-z_$][\w$]*)\s*\)',
            clean_text
        ):
            resolved_c = local_consts.get(dm.group(1))
            if resolved_c:
                _push_dict(resolved_c)
        # 6b) loadDict(['CODE1', 'CODE2'])
        for dm in re.finditer(
            rf'(?:(?<![A-Za-z0-9_])(?:{fn_alt})|\$enum\.load)\s*\(\s*\[([^\]]+)\]',
            clean_text
        ):
            for sm in re.finditer(rf'[\'"`]({dict_code_pat})[\'"`]', dm.group(1)):
                _push_dict(sm.group(1))
        # 6c) { dictCode: 'CODE' } / { dicCode: 'CODE' } / { dictType: 'CODE' }
        for dm in re.finditer(
            rf'\b(?:{key_alt})\s*:\s*[\'"`]({dict_code_pat})[\'"`]',
            clean_text
        ):
            _push_dict(dm.group(1))
        # 6d) { codeList: ['Module$Enum1', ...] } / { dictCodes: [...] }
        for dm in re.finditer(
            rf'\b(?:{list_key_alt})\s*:\s*\[([^\]]+)\]',
            clean_text
        ):
            for sm in re.finditer(rf'[\'"`]({dict_code_pat})[\'"`]', dm.group(1)):
                _push_dict(sm.group(1))

        existing_upper = {c.upper() for c in rules.referenced_dict_codes}
        for dc in dict_candidates:
            if dc and dc.upper() not in existing_upper:
                existing_upper.add(dc.upper())
                rules.referenced_dict_codes.append(dc)

    # ------------------------------------------------------------------
    # 3. 网络请求提取 (支持别名、标准函数、Vuex store.dispatch、子组件聚合)
    # ------------------------------------------------------------------
    def extract_network_calls(self, client_root: str, component_path: str) -> List[NetworkCall]:
        calls, _unresolved = self.extract_network_calls_with_unresolved(client_root, component_path)
        return calls

    def extract_network_calls_with_unresolved(
        self, client_root: str, component_path: str
    ) -> Tuple[List[NetworkCall], Dict[str, List[str]]]:
        calls: List[NetworkCall] = []
        unresolved: Dict[str, List[str]] = {}
        child_rels = self._collect_child_vue_components(client_root, component_path, max_depth=2)
        for vrel in [component_path] + child_rels:
            full_comp_path = os.path.join(client_root, vrel)
            if not os.path.isfile(full_comp_path):
                continue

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
                        api_file=vrel
                    ))

            # 1.5 组件内直接发起的 HTTP 调用 (this.$http / axios / request / fetch)
            clean_comp = self._strip_js_comments(comp_content)
            for dm in re.finditer(
                r'(?:this\.\$http|this\.\$axios|axios|request)\.(get|post|put|delete|patch)\s*\(\s*[\'"`]([^\'"`]+)[\'"`]',
                clean_comp,
                re.IGNORECASE
            ):
                u = dm.group(2).strip()
                if u.startswith("/") or u.startswith("http"):
                    if "${" in u:
                        u = re.sub(r'\$\{[^}]*\}?', '{param}', u)
                    calls.append(NetworkCall(
                        method=dm.group(1).upper(),
                        path=u,
                        callee_name="inline_http",
                        api_file=vrel
                    ))
            for fm in re.finditer(r'\bfetch\s*\(\s*[\'"`]([^\'"`]+)[\'"`]', clean_comp):
                u = fm.group(1).strip()
                if u.startswith("/") or u.startswith("http"):
                    if "${" in u:
                        u = re.sub(r'\$\{[^}]*\}?', '{param}', u)
                    calls.append(NetworkCall(method="GET", path=u, callee_name="fetch", api_file=vrel))
            for rm in re.finditer(r'(?:this\.\$http|request|axios)\s*\(\s*\{', clean_comp):
                b_end = self._find_matching_delimiter(clean_comp, rm.end() - 1, "{", "}")
                if b_end != -1:
                    body = clean_comp[rm.end():b_end]
                    url_m = re.search(r'\burl\s*:\s*[\'"`]([^\'"`]+)[\'"`]', body)
                    if url_m:
                        u = url_m.group(1).strip()
                        if "${" in u:
                            u = re.sub(r'\$\{[^}]*\}?', '{param}', u)
                        meth_m = re.search(r'\bmethod\s*:\s*[\'"`]([^\'"`]+)[\'"`]', body)
                        calls.append(NetworkCall(
                            method=meth_m.group(1).upper() if meth_m else "POST",
                            path=u,
                            callee_name="inline_request",
                            api_file=vrel
                        ))

            # 2. 解析组件脚本中的 API 导入 (支持命名/默认/命名空间导入与相对路径)
            self._collect_api_imports_from_source(
                comp_content, os.path.dirname(full_comp_path), client_root, calls, unresolved_out=unresolved
            )

            # 3. 追踪 Vuex store.dispatch('user/Login', ...)
            for m in re.finditer(r'store\.dispatch\s*\(\s*[\'"`]([A-Za-z_]\w*)/([A-Za-z_]\w*)[\'"`]', comp_content):
                mod_name, action_name = m.group(1), m.group(2)
                store_file = self._resolve_module_path(client_root, os.path.join(client_root, "src", "store", "modules"), mod_name)
                if store_file and os.path.isfile(store_file):
                    try:
                        with open(store_file, "r", encoding="utf-8", errors="ignore") as sf:
                            store_content = sf.read()
                        self._collect_api_imports_from_source(
                            store_content, os.path.dirname(store_file), client_root, calls, unresolved_out=unresolved
                        )
                    except Exception as e:
                        logger.warning("[VueAdapter] 追踪 store %s 失败: %s", store_file, e)

        # 去重
        unique_calls = []
        seen_calls = set()
        for c in calls:
            key = f"{c.method}:{c.path}"
            if key not in seen_calls:
                seen_calls.add(key)
                unique_calls.append(c)

        return unique_calls, unresolved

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

    @staticmethod
    def _is_probable_api_module(api_module: str) -> bool:
        ml = api_module.lower()
        if any(k in ml for k in ("/api", "/service", "/services", "/request", "/requests", "/http")):
            return True
        bname = os.path.basename(ml)
        return any(k in bname for k in ("api", "service", "request", "http")) or api_module.startswith(".")

    def _record_unresolved_api_funcs(
        self,
        api_full: str,
        api_rel: str,
        target_funcs: List[str],
        parsed: List[NetworkCall],
        unresolved_out: Optional[Dict[str, List[str]]],
    ) -> None:
        """零误报守恒核对：记录确实由 HTTP API 模块导出、但未能静态解析出 URL 的导入函数"""
        if unresolved_out is None or not target_funcs:
            return
        parsed_names = {c.callee_name for c in parsed if c.callee_name}
        missing = [fn for fn in target_funcs if fn and fn not in parsed_names]
        if not missing:
            return

        rd = self._get_routing_dialect()
        ignored_prefixes = [
            "/" + p.strip().strip("/").lower()
            for p in (getattr(rd, "ignore_unmatched_prefixes", None) or [])
            if p and p.strip()
        ]
        if parsed and ignored_prefixes:
            if all(
                any(
                    ("/" + (c.path or "").strip().lstrip("/").lower()) == ip
                    or ("/" + (c.path or "").strip().lstrip("/").lower()).startswith(ip + "/")
                    for ip in ignored_prefixes
                )
                for c in parsed
            ):
                return

        try:
            with open(api_full, "r", encoding="utf-8", errors="ignore") as af:
                clean_api = self._strip_js_comments(af.read())
        except Exception:
            return

        if not re.search(r'(?:\$http|\b(?:request|axios|http|fetch|defHttp|service)\b)', clean_api, re.IGNORECASE):
            return

        bucket = unresolved_out.setdefault(api_rel, [])
        seen = set(bucket)
        for fn in missing:
            if fn in seen:
                continue
            if re.search(rf'\bexport\s+(?:type|interface)\s+{re.escape(fn)}\b', clean_api):
                continue
            is_value_export = bool(
                re.search(rf'\bexport\s+(?:const|let|var|async\s+function|function)\s+{re.escape(fn)}\b', clean_api)
                or re.search(rf'(?:^|[,;\n])\s*{re.escape(fn)}\s*:\s*(?:async\s*)?\(', clean_api, re.MULTILINE)
                or re.search(rf'(?:^|[,;\n])\s*(?:async\s+)?{re.escape(fn)}\s*\([^)]*\)\s*\{{', clean_api, re.MULTILINE)
            )
            if is_value_export:
                seen.add(fn)
                bucket.append(fn)
        if not bucket:
            unresolved_out.pop(api_rel, None)

    def _collect_api_imports_from_source(
        self,
        source_text: str,
        current_dir: str,
        client_root: str,
        calls: List[NetworkCall],
        unresolved_out: Optional[Dict[str, List[str]]] = None,
    ):
        clean_src = self._strip_js_comments(source_text)
        script_src = self._extract_script_block(clean_src)
        ast_imp = js_ast.extract_es_imports_ast(script_src)
        has_ast_imp = bool(
            ast_imp and (ast_imp.get("named") or ast_imp.get("default_or_ns"))
        )

        if has_ast_imp:
            for api_module, specs in ast_imp.get("named", []):
                if not self._is_probable_api_module(api_module):
                    continue
                orig_funcs = [orig for orig, _local in specs if orig]
                if not orig_funcs:
                    continue
                api_full = self._resolve_module_path(client_root, current_dir, api_module)
                if api_full:
                    api_rel = os.path.relpath(api_full, client_root).replace("\\", "/")
                    parsed = self._parse_api_file_functions(api_full, api_rel, orig_funcs)
                    calls.extend(parsed)
                    self._record_unresolved_api_funcs(api_full, api_rel, orig_funcs, parsed, unresolved_out)

            for alias, api_module in ast_imp.get("default_or_ns", []):
                if not self._is_probable_api_module(api_module) or api_module.endswith(".vue"):
                    continue
                api_full = self._resolve_module_path(client_root, current_dir, api_module)
                if not api_full:
                    continue
                used_methods = list(dict.fromkeys(
                    re.findall(rf'\b{re.escape(alias)}\.([A-Za-z_$][\w$]*)\s*\(', clean_src)
                ))
                if used_methods:
                    api_rel = os.path.relpath(api_full, client_root).replace("\\", "/")
                    parsed = self._parse_api_file_functions(api_full, api_rel, used_methods)
                    calls.extend(parsed)
                    self._record_unresolved_api_funcs(api_full, api_rel, used_methods, parsed, unresolved_out)
            return

        # 1. 命名导入回退正则: import { add as addApi, update } from '@/api/dept'
        api_import_regex = re.compile(r'import\s+\{([^}]+)\}\s+from\s+[\'"`]([^\'"`]+)[\'"`]')
        for imp in api_import_regex.finditer(clean_src):
            funcs_str = imp.group(1)
            api_module = imp.group(2)
            if not self._is_probable_api_module(api_module):
                continue

            orig_funcs: List[str] = []
            for raw_item in funcs_str.split(","):
                item = raw_item.strip()
                if not item:
                    continue
                orig_name = item.split(" as ", 1)[0].strip() if " as " in item else item
                if orig_name:
                    orig_funcs.append(orig_name)

            api_full = self._resolve_module_path(client_root, current_dir, api_module)
            if api_full:
                api_rel = os.path.relpath(api_full, client_root).replace("\\", "/")
                parsed = self._parse_api_file_functions(api_full, api_rel, orig_funcs)
                calls.extend(parsed)
                self._record_unresolved_api_funcs(api_full, api_rel, orig_funcs, parsed, unresolved_out)

        # 2. 默认导入或命名空间导入: import userApi from '@/api/user' | import * as userApi from '@/api/user'
        ns_import_regex = re.compile(r'import\s+(?:\*\s+as\s+)?([A-Za-z_$][\w$]*)\s+from\s+[\'"`]([^\'"`]+)[\'"`]')
        for imp in ns_import_regex.finditer(clean_src):
            alias = imp.group(1)
            api_module = imp.group(2)
            if not self._is_probable_api_module(api_module) or api_module.endswith(".vue"):
                continue
            api_full = self._resolve_module_path(client_root, current_dir, api_module)
            if not api_full:
                continue
            # 查找当前组件中实际调用的 alias.methodName(...)
            used_methods = list(dict.fromkeys(
                re.findall(rf'\b{re.escape(alias)}\.([A-Za-z_$][\w$]*)\s*\(', clean_src)
            ))
            if used_methods:
                api_rel = os.path.relpath(api_full, client_root).replace("\\", "/")
                parsed = self._parse_api_file_functions(api_full, api_rel, used_methods)
                calls.extend(parsed)
                self._record_unresolved_api_funcs(api_full, api_rel, used_methods, parsed, unresolved_out)

    def _extract_request_object_call(
        self,
        text_from_fn: str,
        func: str,
        api_rel_path: str,
        const_map: Optional[Dict[str, str]] = None
    ) -> Optional[NetworkCall]:
        """在当前函数体边界内通过平衡花括号提取 request({...}) / client.send({...})，并展开文件级常量前缀 (${PREFIX}/detail)"""
        # 将搜索窗口严格限定在当前函数体内，避免简短工具函数跨界误抓下一个 export 的 URL
        next_export = re.search(r'\n\s*export\s+(?:const|let|var|async|function|default)\b', text_from_fn[10:])
        limit = (next_export.start() + 10) if next_export else 900
        window = text_from_fn[:min(limit, 1200)]

        # 模式 A: request({ ... }) / axios({ ... }) / someClient.send/request/post/get({ ... })
        req_m = re.search(
            r'(?:\b(?:request|axios|http|service)\s*\(|\b\w+\.(?:send|request|post|get|put|delete|patch)\s*\()\s*\{',
            window
        )
        if req_m:
            open_b = req_m.end() - 1
            close_b = self._find_matching_delimiter(window, open_b, "{", "}")
            if close_b != -1:
                body = window[open_b + 1:close_b]
                url_m = re.search(r'\b(?:url|path)\s*:\s*[\'"`]([^\'"`]+)[\'"`]', body)
                url = ""
                if url_m:
                    url = self._resolve_template_url(url_m.group(1), const_map)
                else:
                    # 兼容拼接写法: url: PREFIX + '/detail'
                    cat_m = re.search(r'\b(?:url|path)\s*:\s*([A-Za-z_$][\w$]*)\s*\+\s*[\'"`]([^\'"`]+)[\'"`]', body)
                    if cat_m and const_map and cat_m.group(1) in const_map:
                        url = self._resolve_template_url(const_map[cat_m.group(1)] + cat_m.group(2), const_map)
                method_m = re.search(r'\b(?:method|type)\s*:\s*[\'"`]([^\'"`]+)[\'"`]', body)
                method = method_m.group(1).upper() if method_m else "POST"
                if url:
                    return NetworkCall(method=method, path=url, callee_name=func, api_file=api_rel_path)

        # 模式 B: request.post('/url', ...) / axios.get(`${PREFIX}/url`, ...)
        m3 = re.search(
            r'(?:request|axios|http|service|\w+)\.(get|post|put|delete|patch)\s*\(\s*[\'"`]([^\'"`]+)[\'"`]',
            window,
            re.IGNORECASE
        )
        if m3:
            method = m3.group(1).upper()
            url = self._resolve_template_url(m3.group(2), const_map)
            if url:
                return NetworkCall(method=method, path=url, callee_name=func, api_file=api_rel_path)
        return None

    def _parse_api_file_functions(self, api_file_path: str, api_rel_path: str, target_funcs: List[str]) -> List[NetworkCall]:
        results: List[NetworkCall] = []
        try:
            with open(api_file_path, "r", encoding="utf-8", errors="ignore") as f:
                content = self._strip_js_comments(f.read())

            const_map = self._extract_js_string_constants(content, extra_prefix_vars=self._get_api_prefix_vars())
            ast_calls = js_ast.extract_api_function_calls_ast(content, target_funcs, const_map=const_map) or {}

            for func in target_funcs:
                if func in ast_calls:
                    method, url = ast_calls[func]
                    results.append(NetworkCall(method=method, path=url, callee_name=func, api_file=api_rel_path))
                    continue

                # AST 未命中时平滑回退正则（如复杂 TypeScript 类型注解或特殊导出形态）
                fn_patterns = [
                    rf'export\s+(?:const|let|var)\s+{re.escape(func)}\s*=',
                    rf'export\s+(?:async\s+)?function\s+{re.escape(func)}\s*\(',
                    rf'(?:^|[,;\n])\s*{re.escape(func)}\s*:\s*(?:async\s*)?\([^)]*\)\s*=>',
                    rf'(?:^|[,;\n])\s*(?:async\s+)?{re.escape(func)}\s*\([^)]*\)\s*\{{',
                ]
                fn_match = None
                for fp in fn_patterns:
                    fn_match = re.search(fp, content, re.MULTILINE)
                    if fn_match:
                        break
                if not fn_match:
                    continue
                nc = self._extract_request_object_call(content[fn_match.start():], func, api_rel_path, const_map=const_map)
                if nc:
                    results.append(nc)
        except Exception as e:
            logger.warning("[VueAdapter] 解析 API 文件 %s 出错: %s", api_file_path, e)

        return results

    # ------------------------------------------------------------------
    # 4. 工程级静态全局基座源文件定位与状态动作索引提取 (Phase 0)
    # ------------------------------------------------------------------
    def discover_baseline_sources(self, client_root: str) -> BaselineSourceBundle:
        bundle = BaselineSourceBundle()
        src_dir = os.path.join(client_root, "src")
        scan_root = src_dir if os.path.isdir(src_dir) else client_root
        if not os.path.isdir(scan_root):
            return bundle

        ignore_dirs = {"node_modules", "dist", "build", ".git", ".codegraph", "assets", "views", "pages"}

        for root, dirs, files in os.walk(scan_root):
            dirs[:] = [d for d in dirs if d not in ignore_dirs]
            rel_dir = os.path.relpath(root, client_root).replace("\\", "/").lower()

            for fname in sorted(files):
                full = os.path.join(root, fname)
                rel = os.path.relpath(full, client_root).replace("\\", "/")
                fl = fname.lower()

                # 1. 路由守卫 / 权限拦截器
                if fl in ("permission.js", "permission.ts", "auth.js", "auth.ts") and (
                    "plugin" in rel_dir or "router" in rel_dir or rel_dir == "src"
                ):
                    bundle.guard_and_router_files.append(rel)
                    continue

                # 2. 全局状态 Store 模块 (Vuex / Pinia)
                if ("store/modules" in rel_dir or "stores" in rel_dir) and fl.endswith((".js", ".ts")) and fl != "index.js" and fl != "index.ts":
                    bundle.store_files.append(rel)
                    self._index_store_actions(full, rel, bundle.state_action_index)
                    continue

                # 3. 全局 HTTP 请求拦截器
                if fl in ("request.js", "request.ts", "http.js", "http.ts") and (
                    "utils" in rel_dir or "api" in rel_dir or "plugin" in rel_dir
                ):
                    bundle.http_interceptor_files.append(rel)
                    continue

                # 4. 全局配置
                if ("config" in rel_dir and fl in ("index.js", "index.ts")) or fl in ("settings.js", "settings.ts"):
                    bundle.global_config_files.append(rel)
                    continue

                # 5. 公共基础组件文档/默认契约 (优先 README.md，体积小且语义清晰)
                if "components" in rel_dir and fl == "readme.md":
                    if len(bundle.shared_component_files) < 8:
                        bundle.shared_component_files.append(rel)

        return bundle

    @staticmethod
    def _index_store_actions(store_abs_path: str, store_rel_path: str, index: dict) -> None:
        """从 Vuex/Pinia 模块中确定性提取 action 名称 -> 源码路径索引"""
        module_name = os.path.splitext(os.path.basename(store_abs_path))[0]
        try:
            with open(store_abs_path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
        except Exception:
            return

        # 提取 actions 块内的方法名 (如 async Login({ commit }, ...){ 或 GenerateRoutes({ commit }, ...) {)
        act_m = re.search(r"\bactions\s*[:=]\s*\{([\s\S]+)", content)
        search_body = act_m.group(1) if act_m else content
        for fm in re.finditer(r"(?:async\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*\([^)]*\)\s*\{", search_body):
            act_name = fm.group(1)
            if act_name in ("if", "for", "while", "switch", "catch", "function", "constructor"):
                continue
            qualified = f"{module_name}/{act_name}"
            if qualified not in index:
                index[qualified] = store_rel_path
