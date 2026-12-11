from __future__ import annotations

import fnmatch
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from pydantic import BaseModel

from case_builder.agent.ledger import SourceLedger
from case_builder.agent.tools import LocalCodeGraphToolkit
from case_builder.languages import (
    ALL_CODEGRAPH_TEXT_EXTS,
    BACKEND_CODE_EXTS,
    CLIENT_CODE_EXTS,
)
from case_builder.llm.provider import IModelProvider, llm_call_stage
from case_builder.llm.schema import (
    format_validation_error,
    parse_model_list_resilient,
    render_pydantic_prompt_template,
)
from case_builder.workspace.graph_store import GraphStore
from case_builder.workspace.repo_index import RepoIndex

from .gate import is_range_covered, merge_ranges
from .schema import (
    ActionEvidenceResult,
    ActionExtractionOutput,
    ActionPullTrace,
    BehaviorPlan,
    BehaviorUnit,
    EndpointEntry,
    EvidenceAnchor,
    FrontendSourceRef,
    GateFinding,
    PageRuleLedger,
    RuleAtom,
    SharedContextAtom,
    ToolCallRecord,
)


# Literal enums (category / anchors[].tier / kind) are rendered natively from Pydantic.
_ACTION_OUTPUT_FIELD_EXAMPLES: Dict[str, Any] = {
    "rules[].rule_id": "R1",
    "rules[].action_ids": ["ACT_01"],
    "rules[].condition": "触发或判定条件（非空、业务口径、语义自包含，禁止引用 R1/R2 等编号）",
    "rules[].constraint_or_logic": "业务约束或核心处理逻辑（非空、面向业务表达、语义自包含）",
    "rules[].outcome": "执行结果或错误提示（非空）",
    "rules[].is_negative_branch": True,
    "rules[].shared_context_refs": ["CTX_01"],
    "rules[].anchors[].file_path": "相对路径/目标文件",
    "rules[].anchors[].start_line": 10,
    "rules[].anchors[].end_line": 20,
    "rules[].anchors[].symbol": "method_or_symbol",
    "updated_inputs": ["参数或字段名"],
    "updated_outputs": ["返回结构或业务反馈"],
    "affected_tables": ["table_name"],
    "new_shared_contexts[].context_id": "NEW_CTX_01",
    "new_shared_contexts[].name": "跨多个业务动作共享的上下文名称",
    "new_shared_contexts[].summary": "简要说明",
    "new_shared_contexts[].anchors[].file_path": "相对路径/目标文件",
}

_CALLSITE_RE = re.compile(
    r"`?(?P<path>[^`:\s][^`:]*?):(?P<line>\d+)`?(?:\s*\(`?(?P<sym>[^`)]+)`?\))?"
)
_IDENT_RE = re.compile(r"^[A-Za-z_$][\w$]{2,}$")
_TEST_DIR_SEGMENTS = frozenset({"test", "tests", "__tests__", "spec", "specs"})
_SKIP_WALK_DIRS = frozenset(
    {
        ".git",
        ".svn",
        ".hg",
        ".idea",
        ".vscode",
        ".codegraph",
        "node_modules",
        "target",
        "build",
        "dist",
        "out",
        "__pycache__",
        ".venv",
        "venv",
        ".pytest_cache",
    }
)
_RENDERED_LINE_RE = re.compile(r"^\s*(\d+)\s*[:|]")


def render_action_output_template() -> str:
    """Render exact ActionExtractionOutput JSON template with Literal enums from Pydantic."""
    return render_pydantic_prompt_template(
        ActionExtractionOutput,
        field_examples=_ACTION_OUTPUT_FIELD_EXAMPLES,
        indent=2,
    )


def _norm_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


def _norm_rel_path(fp: str) -> str:
    return (fp or "").replace("\\", "/").lstrip("./")


def _parse_frontend_callsite(raw: str) -> Optional[Tuple[str, int, str]]:
    """Parse a callsite pointer such as `` `src/views/Page.vue:120` (`onSubmit`) ``."""
    m = _CALLSITE_RE.search((raw or "").strip())
    if not m:
        return None
    fp = _norm_rel_path(m.group("path"))
    line = int(m.group("line"))
    sym = (m.group("sym") or "").strip()
    if not fp or line < 1:
        return None
    return fp, line, sym


def _extract_identifier_tokens(symbol_text: Optional[str]) -> List[str]:
    """Extract clean single code identifiers from a symbol label (splitting compound 'a / b' labels)."""
    if not symbol_text:
        return []
    tokens: List[str] = []
    for part in re.split(r"[\s/,;()]+", symbol_text.strip()):
        cleaned = part.strip("`'\"")
        if _IDENT_RE.fullmatch(cleaned) and cleaned not in tokens:
            tokens.append(cleaned)
    return tokens


def _find_symbol_reference_lines(
    lines: List[str],
    symbol: str,
    *,
    max_total_hits: int = 8,
) -> List[int]:
    """Locate non-import, non-comment word-boundary occurrences of a specific identifier.

    Uses a pure frequency cap (`max_total_hits`) instead of a hardcoded stoplist so pervasive
    generic variables are ignored while specific handler/API symbols are accurately pinpointed.
    """
    if not _IDENT_RE.fullmatch(symbol):
        return []
    pat = re.compile(rf"(?<![\w$]){re.escape(symbol)}(?![\w$])")
    hits: List[int] = []
    in_import = False
    for ln, raw in enumerate(lines, start=1):
        st = raw.strip()
        if in_import:
            if re.search(r"\bfrom\s*['\"]", st) or ";" in st or "}" in st:
                in_import = False
            continue
        if not st or st.startswith(("//", "/*", "*", "<!--")):
            continue
        if st.startswith("import ") or re.match(r"^export\s+(?:type\s+)?\{", st):
            if "{" in st and not re.search(r"\bfrom\s*['\"]", st) and ";" not in st:
                in_import = True
            continue
        if pat.search(raw):
            hits.append(ln)
            if len(hits) > max_total_hits:
                return []
    return hits


def _parse_rendered_line_span(rendered: str, fallback_start: int) -> Optional[Tuple[int, int]]:
    first_ln: Optional[int] = None
    last_ln: Optional[int] = None
    for row in (rendered or "").splitlines():
        m = _RENDERED_LINE_RE.match(row)
        if not m:
            continue
        ln = int(m.group(1))
        if first_ln is None:
            first_ln = ln
        last_ln = ln
    if first_ln is not None and last_ln is not None and last_ln >= first_ln:
        return first_ln, last_ln
    return None if not rendered or rendered.startswith("[ERROR]") else (fallback_start, fallback_start)


def _match_dual_root_glob(
    path_glob: str,
    rel_proj: str,
    rel_client: Optional[str] = None,
) -> bool:
    """Match a glob pattern against project-relative path, client-relative path, or basename."""
    g = _norm_rel_path(path_glob).strip()
    if not g:
        return True
    # Normalize `/**` to `/*` because Python fnmatch's `*` already matches `/`
    g_norm = g.replace("/**/", "/*/").replace("/**", "/*")
    candidates = [rel_proj, Path(rel_proj).name]
    if rel_client:
        candidates.append(rel_client)

    has_glob = any(ch in g_norm for ch in ("*", "?", "["))
    for cand in candidates:
        if fnmatch.fnmatch(cand, g_norm):
            return True
        if not g_norm.startswith("*") and fnmatch.fnmatch(cand, f"*/{g_norm}"):
            return True
        if not has_glob and g_norm.endswith("/") and cand.startswith(g_norm):
            return True
    return False


def _is_in_test_dir(rel_path: str) -> bool:
    parts = [p.lower() for p in Path(_norm_rel_path(rel_path)).parts[:-1]]
    return any(p in _TEST_DIR_SEGMENTS for p in parts)


def _glob_targets_tests(path_glob: str) -> bool:
    low = _norm_rel_path(path_glob).lower()
    return any(seg in low for seg in ("test", "spec"))


def _parse_action_output_resilient(
    raw_dict: Dict[str, Any],
) -> Tuple[Optional[ActionExtractionOutput], List[str]]:
    """Validate ActionExtractionOutput; on partial list error, salvage valid RuleAtoms via parse_model_list_resilient."""
    try:
        return ActionExtractionOutput.model_validate(raw_dict), []
    except Exception as exc:
        raw_rules = raw_dict.get("rules")
        if isinstance(raw_rules, list) and raw_rules:
            parsed_rules = parse_model_list_resilient(
                raw_rules, RuleAtom, field_name="rules", max_errors=5
            )
            if parsed_rules.valid_items:
                raw_ctxs = raw_dict.get("new_shared_contexts")
                valid_ctxs: List[SharedContextAtom] = []
                ctx_errors: List[str] = []
                if isinstance(raw_ctxs, list) and raw_ctxs:
                    parsed_ctxs = parse_model_list_resilient(
                        raw_ctxs,
                        SharedContextAtom,
                        field_name="new_shared_contexts",
                        max_errors=3,
                    )
                    valid_ctxs = parsed_ctxs.valid_items
                    ctx_errors = parsed_ctxs.errors

                def _str_list(val: Any) -> List[str]:
                    return [str(x).strip() for x in val if str(x).strip()] if isinstance(val, list) else []

                salvaged = ActionExtractionOutput(
                    rules=parsed_rules.valid_items,
                    updated_inputs=_str_list(raw_dict.get("updated_inputs")),
                    updated_outputs=_str_list(raw_dict.get("updated_outputs")),
                    affected_tables=_str_list(raw_dict.get("affected_tables")),
                    new_shared_contexts=valid_ctxs,
                )
                return salvaged, [*parsed_rules.errors, *ctx_errors]

        err = format_validation_error(
            exc,
            raw_data=raw_dict,
            root_model=ActionExtractionOutput,
            max_groups=5,
            max_chars=600,
        )
        return None, [err]


class ActionPullBudget(BaseModel):
    write_max_tool_turns: int = 8
    read_max_tool_turns: int = 4
    max_calls_per_turn: int = 4
    # Soft threshold: once cumulative chars_read reaches this threshold, broad search/explore
    # outputs tighten to soft_tool_output_chars; explicit read_code_lines is never post-truncated
    # after SourceLedger registration so observed spans stay 100% honest and re-reads aren't blocked.
    max_chars_per_action: int = 16_000
    soft_tool_output_chars: int = 3_000
    max_tool_output_chars: int = 6_000
    max_read_lines_output_chars: int = 24_000
    entry_preview_lines: int = 60
    frontend_seed_max_blocks: int = 3
    frontend_seed_window_lines: int = 80
    frontend_seed_max_chars: int = 7_500
    max_format_retries: int = 2
    max_reflow_rounds: int = 1


def export_observed_ranges(
    ledger: SourceLedger,
    project_root: Path,
    client_root: Optional[Path] = None,
) -> Dict[str, List[Tuple[int, int]]]:
    """Serialize SourceLedger observed spans into relative-path -> [(start, end)] dict."""
    proj = project_root.resolve()
    cli = client_root.resolve() if client_root else proj
    out: Dict[str, List[Tuple[int, int]]] = {}

    with ledger._lock:
        snapshot = dict(ledger._observed_ranges)

    for path_key, spans in snapshot.items():
        p_obj = Path(path_key)
        rel = p_obj.as_posix()
        for base in (proj, cli):
            try:
                rel = p_obj.resolve().relative_to(base).as_posix()
                break
            except ValueError:
                continue

        if spans is None:
            lines = ledger.read_lines(p_obj)
            end_ln = len(lines) if lines else 100_000
            merged = [(1, max(1, end_ln))]
        else:
            merged = SourceLedger.merge_spans(spans, gap=1)

        if merged:
            norm_rel = _norm_rel_path(rel)
            out[norm_rel] = merge_ranges([*out.get(norm_rel, []), *merged])
    return out


def _build_action_system_prompt(max_tool_turns: int, is_write_op: bool) -> str:
    depth_guidance = (
        "当前动作是【写操作/状态变更】：请**前后端双端并重**——"
        "后端顺着真实调用链追到核心业务校验、状态流转、写库、锁/事务或异步任务实现（不停留在薄层入口转发壳），"
        "前端同步核验该动作的表单校验规则（含配套规则/配置文件）、弹窗与二次确认、动态可见性/权限守卫、防重提交与失败回退交互；"
        "优先提取异常/拦截分支（is_negative_branch=true）。"
        if is_write_op
        else "当前动作是【只读查询】：请**前后端双端并重**——"
        "后端确认筛选条件、排序分页、权限过滤与返回口径，前端同步核验触发/联动事件、默认选中、本地过滤、轮询或空态展示规则；"
        "证据充分后尽早停止工具调用并输出结案 JSON。"
    )
    template = render_action_output_template()
    return (
        "你是代码取证与规则提炼专家，正在执行【阶段 S2：围绕单个 BehaviorUnit 的前后端双端按需渐进取证】。\n"
        f"{depth_guidance}\n\n"
        "可用只读工具（由本地 CodeGraph SQLite 图谱与 SourceLedger 驱动，支持单轮并行调用多个工具）：\n"
        "1. `codegraph_explore`（首选）：按类名/符号名/路径查 CodeGraph 节点，一次返回带行号源码片段及 2 跳调用与实现关系。\n"
        "2. `outline_file`：查看大文件的类字段/方法大纲与行号，避免盲读上百行无关代码。\n"
        "3. `read_code_lines`：按精确行号区间精读源码（单次最多 200 行）。\n"
        "4. `search_code`：按关键字或正则检索字段声明/调用点/前端事件处理函数（支持 `path_glob` 与 `context_lines`；"
        "**注意：若 keyword 含 `|` 等正则多词匹配语法，必须显式传 `regex=true`**；默认排除 test/tests 目录，`path_glob` 同时兼容仓库根与前端根相对路径）。\n\n"
        f"取证与止损纪律（最多 {max_tool_turns} 轮工具调用）：\n"
        "- 后端遇到通用接口或委托方法（如 `handler.execute(...)` / `service.process(...)`）时，优先用 `search_code(keyword='字段名', path_glob='*当前文件名*')` 或 `outline_file` 确定真实类型，再直接调用 `codegraph_explore('真实类名')` 一步直达目标实现，避免误入同名无关类。\n"
        "- 前端入口片段若仅展示了模板绑定或接口别名，请结合【页面关联前端文件清单】使用 `search_code` / `read_code_lines` 快速定位到对应的事件处理函数及配套表单校验脚本，前端规则锚点使用 `tier=\"frontend\"`。\n"
        "- 一旦前后端核心校验/分支/交互/副作用与源码锚点已齐备，立即停止工具调用并严格按下方 JSON 模板输出结案 JSON：\n"
        f"```json\n{template}\n```\n"
        "- 枚举取值必须严格使用模板中列出的值；每条 RuleAtom 必须具备非空的 condition / constraint_or_logic / outcome，且 anchors 的文件与行号必须严格落在你本轮已读到的真实源码行区间内。\n"
        "- 规则质量与口径纪律：\n"
        "  1) 每条 RuleAtom 必须**语义自包含**：严禁在 condition / constraint_or_logic / outcome 中引用 `R1`、`R2`、`BR_xxx` 等临时或交叉规则编号，须直接写明具体业务前提。\n"
        "  2) **排除纯框架样板**：不要为通用的入口异常包装（如统一的 try/catch 捕获异常并返回通用失败提示）或纯切面/审计日志注解单独产出业务规则，除非存在特定业务分支或差异化拦截。\n"
        "  3) **面向业务语言表述**：规则正文应聚焦业务条件、业务约束与用户可见结果（精确的文件路径、符号名和行号保留在 `anchors` 中即可，无需在正文堆砌内部实现标识）。\n"
        "- 共享上下文纪律：已知页面共享上下文请直接复用其 `CTX_xx` 编号填入 `shared_context_refs`；**仅当某状态、枚举字典、权限守卫或联动契约确实跨多个业务动作共享时**，才写入 `new_shared_contexts`（并使用 `NEW_CTX_01`、`NEW_CTX_02`... 命名），单一动作的局部实现细节直接写入规则，不要升格为共享上下文。\n"
        "- `affected_tables` 仅填写本动作实证源码中实际涉及的表名，严禁猜测或抄写无关表。"
    )


def _compact_assistant_msg(content: str, limit: int = 2400) -> Dict[str, Any]:
    txt = (content or "").strip()
    if len(txt) > limit:
        txt = txt[:limit] + "\n... [内容过长已折叠]"
    return {"role": "assistant", "content": txt or "[空响应]"}


class DemandDrivenActionRetriever:
    """S2: Per-BehaviorUnit native tool loop backed by CodeGraph (GraphStore + LocalCodeGraphToolkit + SourceLedger)."""

    def __init__(
        self,
        project_root: Path,
        *,
        client_root: Optional[Path] = None,
        repo_index: Optional[RepoIndex] = None,
        graph_store: Optional[GraphStore] = None,
        budget: Optional[ActionPullBudget] = None,
    ) -> None:
        self.project_root = project_root.resolve()
        self.client_root = client_root.resolve() if client_root else self.project_root
        self.repo_index = repo_index or RepoIndex(str(self.project_root))
        self.graph_store = graph_store or GraphStore(
            str(self.project_root), repo_index=self.repo_index
        )
        self.budget = budget or ActionPullBudget()
        self._client_subprefix: Optional[str] = None
        if self.client_root != self.project_root:
            try:
                self._client_subprefix = self.client_root.relative_to(
                    self.project_root
                ).as_posix()
            except ValueError:
                self._client_subprefix = None
        self._cached_search_files: Optional[List[Tuple[str, Optional[str], Path]]] = None

    def _list_workspace_files(self) -> List[Tuple[str, Optional[str], Path]]:
        """Collect deduplicated (rel_proj, rel_client, abs_path) entries across project_root & client_root."""
        if self._cached_search_files is not None:
            return self._cached_search_files

        items: List[Tuple[str, Optional[str], Path]] = []
        seen_real: Set[Path] = set()

        def _add_path(abs_p: Path) -> None:
            try:
                rp = abs_p.resolve()
            except OSError:
                return
            if rp in seen_real:
                return
            if rp.suffix.lower() not in ALL_CODEGRAPH_TEXT_EXTS:
                return
            rel_proj: Optional[str] = None
            rel_client: Optional[str] = None
            try:
                rel_proj = rp.relative_to(self.project_root).as_posix()
            except ValueError:
                pass
            if self.client_root != self.project_root:
                try:
                    rel_client = rp.relative_to(self.client_root).as_posix()
                except ValueError:
                    pass
            display_rel = rel_proj or rel_client
            if not display_rel:
                return
            if self.graph_store.is_ignored_path(display_rel):
                return
            seen_real.add(rp)
            items.append((display_rel, rel_client, rp))

        roots = [self.project_root]
        if self.client_root != self.project_root and self._client_subprefix is None:
            roots.append(self.client_root)

        for root in roots:
            if not root.exists():
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_WALK_DIRS)
                for fn in sorted(filenames):
                    _add_path(Path(dirpath) / fn)

        self._cached_search_files = items
        return items

    def _s2_search_code(
        self,
        ledger: SourceLedger,
        *,
        keyword: str,
        scope: str = "all",
        path_glob: str = "",
        regex: bool = False,
        context_lines: int = 3,
    ) -> str:
        """Dual-root-aware search_code excluding standard test directories unless targeted,
        with explicit regex=False pipe-alternation hint (no silent regex guessing)."""
        kw = (keyword or "").strip()
        if not kw:
            return "[ERROR] keyword 不能为空"

        if regex:
            try:
                pat = re.compile(kw)
            except re.error as exc:
                return f"[ERROR] 正则表达式非法: {exc}"
        else:
            pat = re.compile(re.escape(kw))

        scope_norm = (scope or "all").strip().lower()
        ctx_n = max(0, min(10, int(context_lines or 0)))
        include_tests = _glob_targets_tests(path_glob)

        hits: List[str] = []
        for rel_proj, rel_client, abs_p in self._list_workspace_files():
            if not include_tests and _is_in_test_dir(rel_proj):
                continue

            ext = abs_p.suffix.lower()
            is_under_client = rel_client is not None
            if scope_norm == "client":
                if not (ext in CLIENT_CODE_EXTS or is_under_client):
                    continue
            elif scope_norm == "backend":
                if is_under_client or (ext not in BACKEND_CODE_EXTS and ext not in (".xml", ".sql")):
                    continue

            if path_glob and not _match_dual_root_glob(path_glob, rel_proj, rel_client):
                continue

            lines = self.repo_index.read_lines(str(abs_p))
            if not lines:
                continue

            file_hits = 0
            for idx, ln in enumerate(lines, start=1):
                if pat.search(ln):
                    s_ln = max(1, idx - ctx_n)
                    e_ln = min(len(lines), idx + ctx_n)
                    ledger.register(rel_proj, start_line=s_ln, end_line=e_ln, origin="tool")
                    excerpt = "\n".join(
                        f"  {i}: {lines[i - 1].rstrip()[:200]}"
                        for i in range(s_ln, e_ln + 1)
                    )
                    hits.append(f"- `{rel_proj}:{idx}`\n{excerpt}")
                    file_hits += 1
                    if file_hits >= 3 or len(hits) >= 20:
                        break
            if len(hits) >= 20:
                break

        if not hits:
            if not regex and "|" in kw:
                return (
                    f"[未找到] 关键词 `{kw}` 未命中（当前 regex=false 按字面量匹配；"
                    "若需使用 `|` 进行多词或匹配，请显式传入 regex=true 重试）。"
                )
            return f"[未找到] 关键词 `{kw}` 在当前范围 (scope={scope_norm}, path_glob={path_glob or '*'}) 未命中。"

        return f"检索 `{kw}` 命中 {len(hits)} 处：\n" + "\n".join(hits)

    def _resolve_window_around_line(
        self,
        rel_path: str,
        target_line: int,
        total_lines: int,
        window_lines: int,
        ledger: SourceLedger,
    ) -> Tuple[int, int]:
        """Expand target_line to its enclosing AST node when compact; otherwise center a bounded window."""
        if self.graph_store.is_indexed():
            graph_fp = _norm_rel_path(rel_path)
            abs_p = ledger.safe_resolve(rel_path)
            if abs_p is not None:
                try:
                    graph_fp = Path(abs_p).resolve().relative_to(self.project_root).as_posix()
                except ValueError:
                    pass
            try:
                enc = self.graph_store.find_enclosing_node(graph_fp, target_line)
            except Exception:
                enc = None
            if enc:
                es = max(1, int(enc[0]))
                ee = min(total_lines, max(es, int(enc[1])))
                if es <= target_line <= ee and (ee - es + 1) <= window_lines:
                    return es, ee

        before = min(20, max(6, window_lines // 4))
        s = max(1, target_line - before)
        e = min(total_lines, s + window_lines - 1)
        return s, e

    def _seed_frontend_snippets(
        self,
        behavior: BehaviorUnit,
        endpoints_by_key: Dict[str, EndpointEntry],
        frontend_files: List[FrontendSourceRef],
        toolkit: LocalCodeGraphToolkit,
        ledger: SourceLedger,
        delivered_read_ranges: Dict[str, List[Tuple[int, int]]],
    ) -> Tuple[List[str], int, List[str]]:
        """Step 0 (Frontend): Seed bounded frontend handler/callsite windows via toolkit so
        SourceLedger records exact observed ranges and S2 sees real UI logic on Turn 0."""
        fe_file_paths: List[str] = []
        fe_file_roles: Dict[str, str] = {}
        fe_lines_cache: Dict[str, List[str]] = {}
        inventory_lines: List[str] = []

        for ref in frontend_files:
            fp = _norm_rel_path(ref.file_path)
            if not fp or fp in fe_file_roles:
                continue
            abs_p = ledger.safe_resolve(fp)
            if abs_p is None:
                continue
            lines = ledger.read_lines(Path(abs_p))
            if not lines:
                continue
            fe_file_paths.append(fp)
            fe_file_roles[fp] = ref.role or "view"
            fe_lines_cache[fp] = lines
            inventory_lines.append(f"- `{fp}` ({len(lines)} 行, role={fe_file_roles[fp]})")

        fe_file_set = set(fe_file_paths)

        def _get_lines(fp: str) -> Optional[List[str]]:
            norm = _norm_rel_path(fp)
            if norm in fe_lines_cache:
                return fe_lines_cache[norm]
            abs_p = ledger.safe_resolve(norm)
            if abs_p is None:
                return None
            lines = ledger.read_lines(Path(abs_p))
            if lines:
                fe_lines_cache[norm] = lines
            return lines or None

        candidates: List[Tuple[int, str, int, str]] = []
        callsite_syms: List[str] = []
        anchor_syms: List[str] = []

        for ep_key in behavior.api_endpoints:
            ep = endpoints_by_key.get(ep_key)
            if ep is None:
                continue
            for raw_cs in ep.frontend_call_sites:
                parsed = _parse_frontend_callsite(raw_cs)
                if parsed is None:
                    continue
                cs_fp, cs_ln, cs_sym = parsed
                prio = 0 if cs_fp in fe_file_set else 4
                lbl = f"callsite `{cs_sym}` -> `{ep_key}`" if cs_sym else f"callsite -> `{ep_key}`"
                candidates.append((prio, cs_fp, cs_ln, lbl))
                for tok in _extract_identifier_tokens(cs_sym):
                    if tok not in callsite_syms:
                        callsite_syms.append(tok)

        for anc in behavior.anchors:
            if anc.tier != "frontend":
                continue
            afp = _norm_rel_path(anc.file_path)
            if afp and anc.start_line >= 1:
                lbl = f"S1 anchor `{anc.symbol}`" if anc.symbol else "S1 anchor"
                candidates.append((3, afp, anc.start_line, lbl))
                for tok in _extract_identifier_tokens(anc.symbol):
                    if tok not in anchor_syms:
                        anchor_syms.append(tok)

        for sym in callsite_syms:
            for fe_fp in fe_file_paths:
                lines = fe_lines_cache.get(fe_fp) or []
                for ln in _find_symbol_reference_lines(lines, sym):
                    candidates.append((1, fe_fp, ln, f"callsite_ref `{sym}`"))

        for sym in anchor_syms:
            if sym in callsite_syms:
                continue
            for fe_fp in fe_file_paths:
                lines = fe_lines_cache.get(fe_fp) or []
                for ln in _find_symbol_reference_lines(lines, sym):
                    candidates.append((2, fe_fp, ln, f"handler_ref `{sym}`"))

        candidates.sort(key=lambda item: (item[0], -item[2] if item[0] in (0, 1, 2) else item[2]))

        window_lines = max(10, int(self.budget.frontend_seed_window_lines))
        max_blocks = max(0, int(self.budget.frontend_seed_max_blocks))
        max_chars = max(0, int(self.budget.frontend_seed_max_chars))

        selected: List[Tuple[str, int, int, str]] = []
        selected_ranges_by_file: Dict[str, List[Tuple[int, int]]] = {}

        for _, fp, target_ln, label in candidates:
            if len(selected) >= max_blocks:
                break
            lines = _get_lines(fp)
            if not lines or target_ln > len(lines):
                continue
            existing_spans = selected_ranges_by_file.get(fp, [])
            if any(es <= target_ln <= ee for es, ee in existing_spans):
                continue
            s, e = self._resolve_window_around_line(fp, target_ln, len(lines), window_lines, ledger)
            for es, ee in existing_spans:
                if s <= ee and e >= es:
                    if target_ln > ee:
                        s = ee + 1
                    elif target_ln < es:
                        e = es - 1
            if e < s:
                continue
            selected.append((fp, s, e, label))
            selected_ranges_by_file[fp] = merge_ranges([*existing_spans, (s, e)])

        snippets: List[str] = []
        chars = 0
        for fp, s, e, label in selected:
            if max_chars > 0 and chars >= max_chars:
                break
            code = toolkit.read_code_lines(fp, start=s, end=e)
            if not code or code.startswith("[ERROR]"):
                continue
            if abs_p := ledger.safe_resolve(fp):
                phys_key = str(Path(abs_p).resolve())
                if span := _parse_rendered_line_span(code, s):
                    delivered_read_ranges[phys_key] = merge_ranges(
                        [*delivered_read_ranges.get(phys_key, []), span]
                    )
            chars += len(code)
            snippets.append(
                f"### 前端入口 `{fp}:{s}-{e}` ({label})\n"
                f"```\n{code}\n```"
            )

        return snippets, chars, inventory_lines

    def _seed_entry_snippets(
        self,
        behavior: BehaviorUnit,
        endpoints_by_key: Dict[str, EndpointEntry],
        toolkit: LocalCodeGraphToolkit,
        ledger: SourceLedger,
        delivered_read_ranges: Dict[str, List[Tuple[int, int]]],
    ) -> Tuple[List[str], int]:
        """Step 0 (Backend): Read ONLY depth=0 entry method(s) via toolkit so SourceLedger records exact spans."""
        snippets: List[str] = []
        chars = 0
        for ep_key in behavior.api_endpoints:
            ep = endpoints_by_key.get(ep_key)
            if ep is None or not ep.entry_file:
                continue
            target_ln = max(1, ep.entry_start_line)
            s = target_ln
            e = ep.entry_end_line if ep.entry_end_line >= s else s + self.budget.entry_preview_lines - 1
            if self.graph_store.is_indexed():
                if enc := self.graph_store.find_enclosing_node(ep.entry_file, target_ln):
                    es = max(1, int(enc[0]))
                    ee = max(es, int(enc[1]))
                    if es <= target_ln <= ee and (ee - es + 1) <= self.budget.entry_preview_lines * 2:
                        s, e = es, ee
            e = min(e, s + self.budget.entry_preview_lines - 1)
            code = toolkit.read_code_lines(ep.entry_file, start=s, end=e)
            if abs_p := ledger.safe_resolve(ep.entry_file):
                phys_key = str(Path(abs_p).resolve())
                if span := _parse_rendered_line_span(code, s):
                    delivered_read_ranges[phys_key] = merge_ranges(
                        [*delivered_read_ranges.get(phys_key, []), span]
                    )
            chars += len(code)
            snippets.append(
                f"### 入口 `{ep_key}` ({ep.entry_symbol or 'entry'} @ {ep.entry_file}:{s}-{e})\n"
                f"```\n{code}\n```"
            )
        return snippets, chars

    def pull_action(
        self,
        behavior: BehaviorUnit,
        endpoints_by_key: Dict[str, EndpointEntry],
        shared_contexts: List[SharedContextAtom],
        provider: IModelProvider,
        *,
        frontend_files: Optional[List[FrontendSourceRef]] = None,
        reflow_findings: Optional[List[GateFinding]] = None,
        previous_rules: Optional[List[RuleAtom]] = None,
    ) -> ActionEvidenceResult:
        """Execute bounded EXPLORE (native CodeGraph tools) -> DRAFT (schema JSON) for ONE BehaviorUnit."""
        t0 = time.monotonic()
        ledger = SourceLedger(
            str(self.project_root),
            str(self.client_root),
            repo_index=self.repo_index,
            graph_store=self.graph_store,
        )
        toolkit = LocalCodeGraphToolkit(
            project_root=str(self.project_root),
            client_root=str(self.client_root),
            repo_index=self.repo_index,
            graph_store=self.graph_store,
            ledger=ledger,
        )
        registry = toolkit.build_registry(max_output_chars=self.budget.max_tool_output_chars)
        delivered_read_ranges: Dict[str, List[Tuple[int, int]]] = {}

        # Wrap read_code_lines: never post-truncate & guard exact duplicate re-reads of verbatim spans
        if read_spec := registry.get("read_code_lines"):
            read_spec.max_output_chars = max(
                read_spec.max_output_chars, self.budget.max_read_lines_output_chars
            )

            def _guarded_read_code_lines(args_obj: Any) -> str:
                fp = args_obj.file_path
                s = max(1, int(args_obj.start))
                e = max(s, int(args_obj.end))
                abs_p = ledger.safe_resolve(fp)
                phys_key = str(Path(abs_p).resolve()) if abs_p else None
                if phys_key and phys_key in delivered_read_ranges:
                    if is_range_covered(delivered_read_ranges[phys_key], s, e, tolerance=0):
                        return (
                            f"[已完整读取] `{fp}:{s}-{e}` 已在前文源码中完整返回，"
                            "请直接复用上文内容，无需重复读取。"
                        )
                out = toolkit.read_code_lines(fp, start=s, end=e)
                if phys_key and out and not out.startswith("[ERROR]"):
                    if span := _parse_rendered_line_span(out, s):
                        delivered_read_ranges[phys_key] = merge_ranges(
                            [*delivered_read_ranges.get(phys_key, []), span]
                        )
                return out

            read_spec.handler = _guarded_read_code_lines

        # Wrap search_code: dual-root path_glob, exclude test dirs by default, explicit regex=False | hint
        if search_spec := registry.get("search_code"):
            search_spec.description = (
                "按关键字或正则检索源码调用点与符号定义（默认排除 test/tests 目录；"
                "path_glob 同时兼容仓库根与前端根相对路径；若 keyword 含 `|` 等正则多词语法，必须显式设 regex=true）。"
            )

            def _dual_root_search(args_obj: Any) -> str:
                return self._s2_search_code(
                    ledger,
                    keyword=args_obj.keyword,
                    scope=getattr(args_obj, "scope", "all"),
                    path_glob=getattr(args_obj, "path_glob", ""),
                    regex=bool(getattr(args_obj, "regex", False)),
                    context_lines=int(getattr(args_obj, "context_lines", 3)),
                )

            search_spec.handler = _dual_root_search

        chars_state = {"read": 0}
        if cg_spec := registry.get("codegraph_explore"):
            def _bounded_cg_explore(args_obj: Any) -> str:
                over_soft = (
                    self.budget.max_chars_per_action > 0
                    and chars_state["read"] >= self.budget.max_chars_per_action
                )
                cap = (
                    min(self.budget.max_tool_output_chars, self.budget.soft_tool_output_chars)
                    if over_soft
                    else self.budget.max_tool_output_chars
                )
                return toolkit.codegraph_explore(args_obj.query, max_chars=cap)

            cg_spec.handler = _bounded_cg_explore

        openai_tools = registry.to_openai_tools()

        max_tool_turns = (
            self.budget.write_max_tool_turns
            if behavior.is_write_op
            else self.budget.read_max_tool_turns
        )
        if reflow_findings:
            max_tool_turns = min(max_tool_turns, 4)

        fe_snippets, fe_chars, fe_inventory = self._seed_frontend_snippets(
            behavior,
            endpoints_by_key,
            list(frontend_files or []),
            toolkit,
            ledger,
            delivered_read_ranges,
        )
        entry_snippets, be_chars = self._seed_entry_snippets(
            behavior, endpoints_by_key, toolkit, ledger, delivered_read_ranges
        )
        chars_read = fe_chars + be_chars
        chars_state["read"] = chars_read

        ctx_summary = [
            {"context_id": c.context_id, "name": c.name, "summary": c.summary}
            for c in shared_contexts
        ]
        user_sections = [
            f"## 目标业务动作（单动作聚焦）\n{behavior.model_dump_json(indent=2)}",
            f"## 已知页面共享上下文\n{json.dumps(ctx_summary, ensure_ascii=False, indent=2)}",
        ]
        if fe_inventory:
            user_sections.append(
                "## 页面关联前端文件清单（可按需使用 search_code / outline_file / read_code_lines 查证前端事件处理与配套表单校验脚本）\n"
                + "\n".join(fe_inventory)
            )
        if fe_snippets:
            user_sections.append(
                "## 起始前端入口源码（按调用点与事件符号定位，未全量预展开）\n"
                + "\n\n".join(fe_snippets)
            )
        user_sections.append(
            "## 起始后端入口源码（未预展开调用树，请使用 CodeGraph 工具按需逐跳取证）\n"
            + (
                "\n\n".join(entry_snippets)
                if entry_snippets
                else "（该动作暂无定位到的后端入口，请用 codegraph_explore / search_code 查证）"
            )
        )
        if reflow_findings:
            user_sections.append(
                "## S3 门禁回流修复要求（仅修复以下缺口，保留已有有效规则）\n"
                + json.dumps([f.model_dump() for f in reflow_findings], ensure_ascii=False, indent=2)
            )
        if previous_rules:
            user_sections.append(
                "## 上轮已提取的该动作规则\n"
                + json.dumps([r.model_dump() for r in previous_rules], ensure_ascii=False, indent=2)
            )

        messages: List[Dict[str, Any]] = [
            {
                "role": "system",
                "content": _build_action_system_prompt(max_tool_turns, behavior.is_write_op),
            },
            {"role": "user", "content": "\n\n".join(user_sections)},
        ]

        tool_calls_log: List[ToolCallRecord] = []
        draft_errors: List[str] = []
        tool_turns = 0
        total_llm_turns = 0
        format_retries = 0
        phase = "EXPLORE"
        stop_reason = "done"
        disable_reasoning_next = False
        extracted: Optional[ActionExtractionOutput] = None
        max_loop_turns = max_tool_turns + self.budget.max_format_retries + 4
        output_template = render_action_output_template()

        for _ in range(max_loop_turns):
            if tool_turns >= max_tool_turns:
                if phase == "EXPLORE":
                    stop_reason = "max_tool_turns_reached"
                    phase = "DRAFT"
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "【直接输出模式 | max_tool_turns_reached】探索轮次已用尽，工具已关闭。\n"
                                "请严格基于上述已读取的真实源码，按以下 JSON 模板直接输出结案 JSON（不要省略 rules）：\n"
                                f"```json\n{output_template}\n```"
                            ),
                        }
                    )

            can_tools = phase == "EXPLORE"
            effort = "none" if disable_reasoning_next else None
            disable_reasoning_next = False

            total_llm_turns += 1
            stage = "POC_S2_EXPLORE" if can_tools else "POC_S2_DRAFT"
            with llm_call_stage(stage):
                turn = provider.chat_turn(
                    messages,
                    tools=openai_tools if can_tools else None,
                    tool_choice="auto" if can_tools else None,
                    temperature=0.0,
                    max_tokens=8192,
                    reasoning_effort=effort,
                    response_schema=None if can_tools else ActionExtractionOutput,
                )

            if turn.tool_calls:
                messages.append(
                    turn.raw_assistant_msg
                    or {
                        "role": "assistant",
                        "content": turn.content,
                        "tool_calls": [
                            {
                                "id": c.id,
                                "type": "function",
                                "function": {
                                    "name": c.name,
                                    "arguments": c.arguments
                                    if isinstance(c.arguments, str)
                                    else json.dumps(c.arguments, ensure_ascii=False),
                                },
                            }
                            for c in turn.tool_calls
                        ],
                    }
                )
                if not can_tools:
                    for tc in turn.tool_calls:
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "name": tc.name,
                                "content": "[工具已关闭] 请直接输出 ActionExtractionOutput JSON。",
                            }
                        )
                    continue

                tool_turns += 1
                batch = turn.tool_calls[: self.budget.max_calls_per_turn]
                exec_map = {}
                if len(batch) >= 2:
                    with ThreadPoolExecutor(max_workers=min(4, len(batch))) as pool:
                        futs = {
                            idx: pool.submit(registry.execute, tc.name, tc.arguments)
                            for idx, tc in enumerate(batch)
                        }
                        exec_map = {idx: f.result() for idx, f in futs.items()}
                else:
                    for idx, tc in enumerate(batch):
                        exec_map[idx] = registry.execute(tc.name, tc.arguments)

                for idx, tc in enumerate(turn.tool_calls):
                    if idx >= self.budget.max_calls_per_turn:
                        out_text = f"[已跳过] 单轮工具调用超过上限 ({self.budget.max_calls_per_turn})"
                    else:
                        tres = exec_map[idx]
                        out_text = tres.output
                        if (
                            tc.name not in ("read_code_lines", "codegraph_explore")
                            and self.budget.max_chars_per_action > 0
                            and chars_read >= self.budget.max_chars_per_action
                            and len(out_text) > self.budget.soft_tool_output_chars
                        ):
                            out_text = (
                                out_text[: self.budget.soft_tool_output_chars]
                                + "\n... (当前动作已达字符软预算，本条检索输出已截断；可继续精准 read_code_lines)"
                            )
                        chars_read += len(out_text)
                        chars_state["read"] = chars_read
                        tool_calls_log.append(
                            ToolCallRecord(
                                turn=tool_turns,
                                tool=tc.name,
                                args=tres.normalized_args or tc.arguments,
                                ok=tres.ok,
                                result_chars=len(out_text),
                            )
                        )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "name": tc.name,
                            "content": out_text,
                        }
                    )
                continue

            if turn.truncated:
                format_retries += 1
                draft_errors.append(f"turn {total_llm_turns}: truncated")
                disable_reasoning_next = True
                phase = "DRAFT"
                if format_retries > self.budget.max_format_retries:
                    stop_reason = "truncated"
                    break
                messages.append(_compact_assistant_msg(turn.content, limit=1200))
                messages.append(
                    {
                        "role": "user",
                        "content": "上一轮输出因触及长度上限被截断，请精简描述并直接输出完整合法的 ActionExtractionOutput JSON。",
                    }
                )
                continue

            if isinstance(turn.parsed_dict, dict):
                parsed_out, errs = _parse_action_output_resilient(turn.parsed_dict)
                if parsed_out is not None:
                    if errs:
                        draft_errors.extend(errs)
                    extracted = parsed_out
                    if stop_reason != "max_tool_turns_reached":
                        stop_reason = "done"
                    break

                format_retries += 1
                err_msg = errs[0] if errs else "schema validation failed"
                draft_errors.append(f"turn {total_llm_turns}: {err_msg}")
                phase = "DRAFT"
                if format_retries > self.budget.max_format_retries:
                    stop_reason = f"schema_error:{err_msg[:120]}"
                    break
                messages.append(_compact_assistant_msg(turn.content))
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"### [JSON Schema 校验失败 - 请仅修正以下字段并保留全部 rules]\n{err_msg}\n\n"
                            f"请严格对照标准字段名与枚举取值：\n```json\n{output_template}\n```"
                        ),
                    }
                )
                continue

            if can_tools:
                phase = "DRAFT"
                draft_errors.append(f"turn {total_llm_turns}: non-json text during EXPLORE, transitioning to DRAFT")
                messages.append(_compact_assistant_msg(turn.content))
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "探索已完成，请严格按照以下 JSON 模板输出最终结构化 JSON（不要省略 rules）：\n"
                            f"```json\n{output_template}\n```"
                        ),
                    }
                )
                continue

            format_retries += 1
            draft_errors.append(f"turn {total_llm_turns}: invalid_json")
            if format_retries > self.budget.max_format_retries:
                stop_reason = "invalid_json"
                break
            messages.append(_compact_assistant_msg(turn.content))
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "输出不是合法 JSON 对象，请直接输出以 `{` 开头、以 `}` 结尾的 JSON，严格遵循以下模板：\n"
                        f"```json\n{output_template}\n```"
                    ),
                }
            )

        rules: List[RuleAtom] = []
        updated_inputs: List[str] = []
        updated_outputs: List[str] = []
        affected_tables: List[str] = []
        new_ctxs: List[SharedContextAtom] = []

        if extracted is not None:
            updated_inputs = [x.strip() for x in extracted.updated_inputs if x.strip()]
            updated_outputs = [x.strip() for x in extracted.updated_outputs if x.strip()]
            affected_tables = [x.strip() for x in extracted.affected_tables if x.strip()]
            new_ctxs = list(extracted.new_shared_contexts)
            for idx, r in enumerate(extracted.rules, start=1):
                rid = r.rule_id.strip() if r.rule_id else f"{behavior.action_id}_R{idx}"
                aids = list(r.action_ids) if r.action_ids else [behavior.action_id]
                if behavior.action_id not in aids:
                    aids = [behavior.action_id, *aids]
                rules.append(r.model_copy(update={"rule_id": rid, "action_ids": aids}))

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        trace = ActionPullTrace(
            action_id=behavior.action_id,
            api_endpoints=list(behavior.api_endpoints),
            tool_turns=tool_turns,
            total_llm_turns=total_llm_turns,
            format_retries=format_retries,
            draft_errors=draft_errors,
            chars_read=chars_read,
            elapsed_ms=elapsed_ms,
            codegraph_indexed=self.graph_store.is_indexed(),
            observed_ranges=export_observed_ranges(
                ledger, self.project_root, self.client_root
            ),
            tool_calls=tool_calls_log,
            stop_reason=stop_reason,
        )
        return ActionEvidenceResult(
            action_id=behavior.action_id,
            rules=rules,
            updated_inputs=updated_inputs,
            updated_outputs=updated_outputs,
            affected_tables=affected_tables,
            new_shared_contexts=new_ctxs,
            trace=trace,
        )


def merge_reflow_result(
    prev_res: Optional[ActionEvidenceResult],
    reflow_res: ActionEvidenceResult,
    *,
    prev_observed: Optional[Dict[str, List[Tuple[int, int]]]] = None,
    prev_behavior: Optional[BehaviorUnit] = None,
    fallback_shared_contexts: Optional[List[SharedContextAtom]] = None,
    plan_ctx_ids: Optional[Set[str]] = None,
) -> ActionEvidenceResult:
    """Merge an S3->S2 single-action reflow result with its prior R1 state so incremental
    reflow preserves earlier observed_ranges, metadata, and referenced shared contexts."""
    merged_obs: Dict[str, List[Tuple[int, int]]] = {}
    for source in (
        prev_observed or {},
        prev_res.trace.observed_ranges if prev_res else {},
        reflow_res.trace.observed_ranges,
    ):
        for fp, spans in source.items():
            norm_fp = _norm_rel_path(fp)
            merged_obs[norm_fp] = merge_ranges([*merged_obs.get(norm_fp, []), *spans])

    merged_inputs = list(
        dict.fromkeys(
            [
                *(prev_res.updated_inputs if prev_res else []),
                *(prev_behavior.inputs if prev_behavior else []),
                *reflow_res.updated_inputs,
            ]
        )
    )
    merged_outputs = list(
        dict.fromkeys(
            [
                *(prev_res.updated_outputs if prev_res else []),
                *(prev_behavior.outputs if prev_behavior else []),
                *reflow_res.updated_outputs,
            ]
        )
    )
    merged_tables = list(
        dict.fromkeys(
            [
                *(prev_res.affected_tables if prev_res else []),
                *(prev_behavior.affected_tables if prev_behavior else []),
                *reflow_res.affected_tables,
            ]
        )
    )

    final_rules = list(reflow_res.rules) if reflow_res.rules else list(prev_res.rules if prev_res else [])
    referenced_cids: Set[str] = {
        cid for r in final_rules for cid in r.shared_context_refs if cid
    }
    plan_ids = set(plan_ctx_ids or ())
    fallback_by_id = {c.context_id: c for c in (fallback_shared_contexts or [])}

    merged_ctxs: List[SharedContextAtom] = []
    seen_ctx_ids: Set[str] = set()
    seen_ctx_sigs: Set[Tuple[str, str]] = set()

    for cid in sorted(referenced_cids):
        if cid in plan_ids:
            continue
        ctx = fallback_by_id.get(cid)
        if ctx is not None and cid not in seen_ctx_ids:
            seen_ctx_ids.add(cid)
            seen_ctx_sigs.add((ctx.kind, _norm_text(ctx.name)))
            merged_ctxs.append(ctx)

    for src_ctxs in (reflow_res.new_shared_contexts, prev_res.new_shared_contexts if prev_res else []):
        for c in src_ctxs:
            sig = (c.kind, _norm_text(c.name))
            if c.context_id in seen_ctx_ids or sig in seen_ctx_sigs:
                continue
            seen_ctx_ids.add(c.context_id)
            seen_ctx_sigs.add(sig)
            merged_ctxs.append(c)

    api_eps = list(
        reflow_res.trace.api_endpoints
        or (prev_res.trace.api_endpoints if prev_res else [])
        or (prev_behavior.api_endpoints if prev_behavior else [])
    )
    merged_trace = reflow_res.trace.model_copy(
        update={
            "api_endpoints": api_eps,
            "observed_ranges": merged_obs,
        }
    )
    return ActionEvidenceResult(
        action_id=reflow_res.action_id,
        rules=final_rules,
        updated_inputs=merged_inputs,
        updated_outputs=merged_outputs,
        affected_tables=merged_tables,
        new_shared_contexts=merged_ctxs,
        trace=merged_trace,
    )


def _merge_anchor_lists(
    existing: List[EvidenceAnchor], incoming: List[EvidenceAnchor]
) -> List[EvidenceAnchor]:
    merged = list(existing)
    seen = {
        (_norm_rel_path(a.file_path), a.start_line, a.end_line) for a in existing
    }
    for a in incoming:
        key = (_norm_rel_path(a.file_path), a.start_line, a.end_line)
        if key not in seen:
            seen.add(key)
            merged.append(a)
    return merged


def _anchors_strongly_overlap(
    a_list: List[EvidenceAnchor],
    b_list: List[EvidenceAnchor],
    *,
    min_lines: int = 3,
    min_ratio: float = 0.5,
) -> bool:
    """Return True when two anchor lists share a substantial overlapping line block in the same file."""
    for a in a_list:
        afp = _norm_rel_path(a.file_path)
        aspan = max(1, a.end_line - a.start_line + 1)
        for b in b_list:
            if afp != _norm_rel_path(b.file_path):
                continue
            bspan = max(1, b.end_line - b.start_line + 1)
            min_span = min(aspan, bspan)
            if min_span < min_lines:
                continue
            overlap = min(a.end_line, b.end_line) - max(a.start_line, b.start_line) + 1
            if overlap >= min_lines and (overlap / min_span) >= min_ratio:
                return True
    return False


def _find_matching_s2_context(
    incoming: SharedContextAtom,
    ctx_list: List[SharedContextAtom],
    s1_ctx_ids: Set[str],
) -> Optional[str]:
    """Deterministically deduplicate S2-discovered contexts by dict_code or strong source anchor overlap."""
    inc_dict = _norm_text(incoming.dict_code or "")
    for existing in ctx_list:
        if inc_dict and existing.dict_code and inc_dict == _norm_text(existing.dict_code):
            return existing.context_id
        if existing.context_id in s1_ctx_ids:
            continue
        if incoming.anchors and existing.anchors and _anchors_strongly_overlap(
            incoming.anchors, existing.anchors
        ):
            return existing.context_id
    return None


def assemble_ledger(
    plan: BehaviorPlan,
    action_results: List[ActionEvidenceResult],
) -> PageRuleLedger:
    """S3 Assembly: merge per-action evidence with collision-free CTX renumbering,
    anchor-overlap S2 context deduplication, per-action observed_ranges isolation,
    full-condition rule deduplication, and BR_xxx numbering."""
    results_by_id = {res.action_id: res for res in action_results}

    merged_behaviors: List[BehaviorUnit] = []
    ctx_list: List[SharedContextAtom] = []
    ctx_id_to_idx: Dict[str, int] = {}
    ctx_sig_to_id: Dict[Tuple[str, str], str] = {}
    s1_ctx_ids: Set[str] = set()
    max_ctx_num = 0

    for c in plan.shared_contexts:
        if c.context_id in ctx_id_to_idx:
            continue
        ctx_id_to_idx[c.context_id] = len(ctx_list)
        ctx_list.append(c)
        s1_ctx_ids.add(c.context_id)
        ctx_sig_to_id[(c.kind, _norm_text(c.name))] = c.context_id
        m = re.fullmatch(r"CTX_(\d+)", c.context_id.strip())
        if m:
            max_ctx_num = max(max_ctx_num, int(m.group(1)))

    next_ctx_num = max(max_ctx_num + 1, len(ctx_list) + 1)

    def _alloc_ctx_id() -> str:
        nonlocal next_ctx_num
        while f"CTX_{next_ctx_num:02d}" in ctx_id_to_idx:
            next_ctx_num += 1
        cid = f"CTX_{next_ctx_num:02d}"
        next_ctx_num += 1
        return cid

    observed_ranges: Dict[str, List[Tuple[int, int]]] = {}
    observed_ranges_by_action: Dict[str, Dict[str, List[Tuple[int, int]]]] = {}
    per_action_ctx_remaps: Dict[str, Dict[str, str]] = {}

    for b in plan.behaviors:
        res = results_by_id.get(b.action_id)
        if res is None:
            merged_behaviors.append(b)
            continue

        merged_behaviors.append(
            b.model_copy(
                update={
                    "inputs": list(dict.fromkeys([*b.inputs, *res.updated_inputs])),
                    "outputs": list(dict.fromkeys([*b.outputs, *res.updated_outputs])),
                    "affected_tables": list(
                        dict.fromkeys([*b.affected_tables, *res.affected_tables])
                    ),
                }
            )
        )

        act_remap: Dict[str, str] = {}
        for c in res.new_shared_contexts:
            sig = (c.kind, _norm_text(c.name))
            target_id = ctx_sig_to_id.get(sig) or _find_matching_s2_context(
                c, ctx_list, s1_ctx_ids
            )
            if target_id is not None:
                existing_idx = ctx_id_to_idx[target_id]
                existing_ctx = ctx_list[existing_idx]
                merged_anchors = _merge_anchor_lists(existing_ctx.anchors, c.anchors)
                ctx_list[existing_idx] = existing_ctx.model_copy(
                    update={
                        "anchors": merged_anchors,
                        "dict_code": existing_ctx.dict_code or c.dict_code,
                    }
                )
            else:
                target_id = _alloc_ctx_id()
                ctx_id_to_idx[target_id] = len(ctx_list)
                ctx_sig_to_id[sig] = target_id
                ctx_list.append(c.model_copy(update={"context_id": target_id}))
            act_remap[c.context_id] = target_id
        per_action_ctx_remaps[b.action_id] = act_remap

        act_obs: Dict[str, List[Tuple[int, int]]] = {}
        for fp, rlist in res.trace.observed_ranges.items():
            norm_fp = _norm_rel_path(fp)
            act_obs[norm_fp] = merge_ranges([*act_obs.get(norm_fp, []), *rlist])
            observed_ranges.setdefault(norm_fp, []).extend(rlist)
        observed_ranges_by_action[b.action_id] = act_obs

    for fp in list(observed_ranges.keys()):
        observed_ranges[fp] = merge_ranges(observed_ranges[fp])

    dedup_rules: List[RuleAtom] = []
    sig_to_idx: Dict[Tuple[Any, ...], int] = {}

    for b in merged_behaviors:
        res = results_by_id.get(b.action_id)
        if res is None:
            continue
        act_remap = per_action_ctx_remaps.get(b.action_id, {})
        for rule in res.rules:
            remapped_ctxs = list(
                dict.fromkeys(
                    act_remap.get(cid, cid) for cid in rule.shared_context_refs if cid
                )
            )
            norm_rule = rule.model_copy(update={"shared_context_refs": remapped_ctxs})
            anchor_sig = tuple(
                sorted(
                    (_norm_rel_path(a.file_path), a.start_line, a.end_line)
                    for a in norm_rule.anchors
                )
            )
            dedup_key = (
                anchor_sig,
                norm_rule.category,
                norm_rule.is_negative_branch,
                _norm_text(norm_rule.condition),
            )
            if anchor_sig and dedup_key in sig_to_idx:
                existing = dedup_rules[sig_to_idx[dedup_key]]
                merged_aids = list(
                    dict.fromkeys([*existing.action_ids, *norm_rule.action_ids])
                )
                merged_ctxs = list(
                    dict.fromkeys(
                        [*existing.shared_context_refs, *norm_rule.shared_context_refs]
                    )
                )
                dedup_rules[sig_to_idx[dedup_key]] = existing.model_copy(
                    update={
                        "action_ids": merged_aids,
                        "shared_context_refs": merged_ctxs,
                    }
                )
            else:
                sig_to_idx[dedup_key] = len(dedup_rules)
                dedup_rules.append(norm_rule)

    numbered_rules = [
        r.model_copy(update={"rule_id": f"BR_{idx:03d}"})
        for idx, r in enumerate(dedup_rules, start=1)
    ]

    return PageRuleLedger(
        entry_id=plan.entry_id,
        page_title=plan.page_title,
        shared_contexts=ctx_list,
        behaviors=merged_behaviors,
        rules=numbered_rules,
        observed_ranges=observed_ranges,
        observed_ranges_by_action=observed_ranges_by_action,
    )
