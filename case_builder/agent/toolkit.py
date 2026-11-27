import os
import re
import sqlite3
from abc import ABC, abstractmethod
from typing import List, Set, Optional


class IInvestigationToolkit(ABC):
    """运行期按需取证只读工具箱接口"""

    @abstractmethod
    def codegraph_explore(self, query: str) -> str:
        """在 CodeGraph 知识图谱中按符号名或关键字检索节点、调用边与源码片段"""
        pass

    @abstractmethod
    def read_code_lines(self, file_path: str, start: int = 1, end: int = 120) -> str:
        """按行号范围安全读取工程内指定源码文件内容"""
        pass

    @abstractmethod
    def search_code(self, keyword: str, scope: str = "all") -> str:
        """在工程源码中按关键字检索匹配行 (用于补充 Store、权限码、字典、XML SQL 等)"""
        pass

    @abstractmethod
    def get_observed_files(self) -> Set[str]:
        """返回本轮调查已实际查证过的文件路径集合"""
        pass


class LocalCodeGraphToolkit(IInvestigationToolkit):
    """
    基于本地 .codegraph/codegraph.db 与沙箱文件读取的只读调查工具箱
    内置路径越权防护与 vendor 噪声过滤
    """

    IGNORE_DIRS = {"node_modules", "dist", "target", ".git", ".codegraph", "__pycache__", ".venv", "venv"}
    ALLOWED_EXTS = (
        ".vue", ".js", ".ts", ".jsx", ".tsx",
        ".java", ".kt", ".py", ".go",
        ".xml", ".yml", ".yaml", ".properties", ".sql", ".json", ".md"
    )

    def __init__(self, project_root: str, client_root: Optional[str] = None):
        self.project_root = os.path.abspath(project_root)
        self.client_root = os.path.abspath(client_root) if client_root else self.project_root
        self.db_path = os.path.join(self.project_root, ".codegraph", "codegraph.db")
        self.observed_files: Set[str] = set()

    def register_observed_file(self, path: str):
        if path:
            norm = path.replace("\\", "/").lstrip("/")
            self.observed_files.add(norm)
            self.observed_files.add(os.path.basename(norm))

    def get_observed_files(self) -> Set[str]:
        return set(self.observed_files)

    def _safe_resolve(self, file_path: str) -> Optional[str]:
        clean = file_path.strip().replace("/", os.sep).replace("\\", os.sep)
        if os.path.isabs(clean):
            cand = os.path.abspath(clean)
            if self._is_within_sandbox(cand) and os.path.isfile(cand):
                return cand
            return None

        # 优先按 project_root 解析，其次 client_root
        for base in (self.project_root, self.client_root):
            cand = os.path.abspath(os.path.join(base, clean))
            if self._is_within_sandbox(cand) and os.path.isfile(cand):
                return cand
        return None

    def _is_within_sandbox(self, abs_path: str) -> bool:
        try:
            common_proj = os.path.commonpath([self.project_root, abs_path])
            if common_proj == self.project_root:
                return True
        except ValueError:
            pass
        try:
            common_cli = os.path.commonpath([self.client_root, abs_path])
            if common_cli == self.client_root:
                return True
        except ValueError:
            pass
        return False

    def read_code_lines(self, file_path: str, start: int = 1, end: int = 120) -> str:
        abs_path = self._safe_resolve(file_path)
        if not abs_path:
            return f"[read_code_lines] 未找到工程内文件或路径受限: {file_path}"

        rel = os.path.relpath(abs_path, self.project_root).replace("\\", "/")
        self.register_observed_file(rel)
        self.register_observed_file(file_path)

        try:
            with open(abs_path, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
        except Exception as e:
            return f"[read_code_lines] 读取失败: {e}"

        total = len(lines)
        s = max(1, int(start))
        # 单次最多读取 200 行，减少长组件分页浪费轮次
        e = min(total, max(s, int(end)), s + 199)

        numbered = [f"{idx}: {lines[idx - 1].rstrip()}" for idx in range(s, e + 1)]
        return f"=== {rel} (L{s}-L{e} / total {total}) ===\n" + "\n".join(numbered)

    def codegraph_explore(self, query: str, max_chars: int = 8000) -> str:
        if not os.path.isfile(self.db_path):
            # 回退到文本搜索
            return self.search_code(query)

        tokens = [t.strip() for t in re.split(r'[\s/.,:;()]+', query) if len(t.strip()) >= 2]
        if not tokens:
            return "[codegraph_explore] 请提供有效的符号或路径关键字。"

        try:
            conn = sqlite3.connect(self.db_path)
            c = conn.cursor()

            scored_nodes = {}
            for tok in tokens[:5]:
                like_tok = f"%{tok.lower()}%"
                c.execute("""
                    SELECT id, kind, name, file_path, start_line, end_line, language
                    FROM nodes
                    WHERE (LOWER(name) LIKE ? OR LOWER(file_path) LIKE ?)
                      AND file_path NOT LIKE '%/node_modules/%'
                      AND file_path NOT LIKE '%/libs/angular%'
                    LIMIT 30
                """, (like_tok, like_tok))
                for nid, kind, name, fpath, sline, eline, lang in c.fetchall():
                    if nid not in scored_nodes:
                        scored_nodes[nid] = {
                            "id": nid, "kind": kind, "name": name,
                            "file_path": fpath, "start_line": sline, "end_line": eline,
                            "lang": lang, "score": 0
                        }
                    # 精确命名权重更高
                    if name.lower() == tok.lower():
                        scored_nodes[nid]["score"] += 5
                    elif tok.lower() in name.lower():
                        scored_nodes[nid]["score"] += 2
                    else:
                        scored_nodes[nid]["score"] += 1
                    if kind in ("route", "method", "function", "class"):
                        scored_nodes[nid]["score"] += 1

            ranked = sorted(scored_nodes.values(), key=lambda x: x["score"], reverse=True)[:6]
            if not ranked:
                conn.close()
                return f"[codegraph_explore] 图谱中未找到与 '{query}' 匹配的节点，改用源码文本搜索结果:\n" + self.search_code(tokens[0])

            out = [f"=== CodeGraph 探索结果: '{query}' (命中 {len(ranked)} 个核心符号) ==="]
            cur_len = len(out[0])
            for node in ranked:
                # 在预算耗尽前才读取并登记 observed_files，避免未送入模型的文件被误记为已查证
                if cur_len >= max_chars:
                    out.append("\n... (后续命中符号因预算限制已省略，请缩小查询关键字或按行读取)")
                    break

                node_parts = [f"\n[{node['kind']}] {node['name']} ({node['file_path']}:{node['start_line']}-{node['end_line']})"]

                # 查邻接调用关系
                c.execute("""
                    SELECT e.kind, n2.kind, n2.name, n2.file_path, n2.start_line
                    FROM edges e
                    JOIN nodes n2 ON e.target = n2.id
                    WHERE e.source = ? AND e.kind IN ('calls', 'references', 'implements')
                      AND n2.file_path NOT LIKE '%/libs/angular%'
                    LIMIT 8
                """, (node["id"],))
                edges = c.fetchall()
                if edges:
                    node_parts.append("  -> 出边关系: " + "; ".join([f"{ek} {tk} {tn}({tf}:{tl})" for ek, tk, tn, tf, tl in edges]))

                # 附带精简源码
                s = node["start_line"]
                e = min(node["end_line"], s + 45)
                snippet = self.read_code_lines(node["file_path"], s, e)
                node_parts.append(snippet)
                block = "\n".join(node_parts)
                self.register_observed_file(node["file_path"])
                out.append(block)
                cur_len += len(block) + 1

            conn.close()
            return "\n".join(out)
        except Exception as e:
            return f"[codegraph_explore] 查询异常: {e}"

    def search_code(self, keyword: str, scope: str = "all") -> str:
        kw = keyword.strip()
        if not kw:
            return "[search_code] 关键字为空。"

        matches: List[str] = []
        kw_lower = kw.lower()
        search_root = self.client_root if scope == "client" else self.project_root

        for root, dirs, files in os.walk(search_root):
            dirs[:] = [
                d for d in dirs
                if d not in self.IGNORE_DIRS and "angular" not in d.lower()
            ]
            for f in files:
                if not f.endswith(self.ALLOWED_EXTS):
                    continue
                if scope == "backend" and not f.endswith((".java", ".kt", ".py", ".go", ".cs", ".xml", ".sql", ".yml", ".yaml", ".properties")):
                    continue
                if scope == "client" and not f.endswith((".vue", ".js", ".ts", ".jsx", ".tsx")):
                    continue
                full = os.path.join(root, f)
                rel = os.path.relpath(full, self.project_root).replace("\\", "/")
                try:
                    with open(full, "r", encoding="utf-8", errors="ignore") as fp:
                        for lineno, line in enumerate(fp, 1):
                            if kw_lower in line.lower():
                                self.register_observed_file(rel)
                                matches.append(f"{rel}:{lineno}: {line.strip()[:160]}")
                                if len(matches) >= 20:
                                    return f"=== 搜索 '{kw}' 命中前 20 条 ===\n" + "\n".join(matches)
                except Exception:
                    continue

        if not matches:
            return f"[search_code] 未在工程内搜到 '{kw}'。"
        return f"=== 搜索 '{kw}' 命中 {len(matches)} 条 ===\n" + "\n".join(matches)
