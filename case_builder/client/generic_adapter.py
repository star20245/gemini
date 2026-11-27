import os
import re
from typing import List
from .base import IClientAdapter, ClientEntry, UIRules, NetworkCall


class GenericClientAdapter(IClientAdapter):
    """
    通用前端/客户端兜底适配器
    用于未针对特定框架编写专用插件时，基于常规页面文件与网络请求特征进行扫描
    """

    PAGE_EXTS = (".vue", ".tsx", ".jsx", ".ts", ".js", ".html")

    def discover_entries(self, client_root: str) -> List[ClientEntry]:
        entries: List[ClientEntry] = []
        src_dir = os.path.join(client_root, "src")
        scan_root = src_dir if os.path.isdir(src_dir) else client_root
        for root, dirs, files in os.walk(scan_root):
            dirs[:] = [d for d in dirs if d not in ("node_modules", "dist", ".git", ".codegraph")]
            for f in files:
                if f.endswith(self.PAGE_EXTS) and any(k in root.lower() for k in ("views", "pages", "screens")):
                    full = os.path.join(root, f)
                    rel = os.path.relpath(full, client_root).replace("\\", "/")
                    name = os.path.basename(root) if f.startswith("index.") else os.path.splitext(f)[0]
                    entries.append(ClientEntry(
                        entry_id=f"generic_{rel}",
                        entry_title=name,
                        route_path=f"/{name}",
                        component_path=rel,
                        module="generic"
                    ))
        return entries

    def extract_ui_rules(self, client_root: str, component_path: str) -> UIRules:
        rules = UIRules()
        full = os.path.join(client_root, component_path)
        if not os.path.isfile(full):
            return rules
        with open(full, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
        for m in re.finditer(r'\brequired\s*[:=]\s*true\b', text):
            rules.validation_rules.append(f"[{os.path.basename(component_path)}] 存在必填约束 (required=true)")
        snippet = text[:3000] + ("\n// ... (已截断)" if len(text) > 3000 else "")
        rules.raw_snippets.append(f"### 源码片段 ({os.path.basename(component_path)})\n```\n{snippet}\n```")
        return rules

    def extract_network_calls(self, client_root: str, component_path: str) -> List[NetworkCall]:
        calls: List[NetworkCall] = []
        full = os.path.join(client_root, component_path)
        if not os.path.isfile(full):
            return calls
        with open(full, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
        for m in re.finditer(r'(?:(fetch)|axios\.(get|post|put|delete|patch))\s*\(\s*[\'"`]([^\'"`]+)[\'"`]', text, re.IGNORECASE):
            method = "GET" if m.group(1) else m.group(2).upper()
            calls.append(NetworkCall(method=method, path=m.group(3), callee_name="http_call", api_file=component_path))
        return calls
