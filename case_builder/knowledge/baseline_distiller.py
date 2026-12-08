import fnmatch
import hashlib
import logging
import os
import re
from typing import Any, List, Optional

from ..client.base import BaselineSourceBundle, IClientAdapter, ProjectBaseline
from ..facts import VerifiedFact, VerifiedFactStore
from ..languages import BACKEND_CODE_EXTS
from ..model.provider import IModelProvider, llm_call_stage
from ..repo_index import RepoIndex

logger = logging.getLogger(__name__)

BASELINE_DISTILL_SYSTEM_PROMPT = """你是一个资深全栈架构与需求分析专家。
你的任务是根据给定的【工程全局公共基座源码片段】（包含前端路由守卫、全局 HTTP 拦截器、公共组件默认契约、以及后端全局异常处理/鉴权过滤器/数据权限/配置限额），提炼一份**框架无关、面向需求与测试人员的工程全局基线（ProjectBaseline）**。

【严格规范】
1. 只输出合法 JSON，严格符合以下模式：
{
  "global_auth_and_guards": [{"name": "...", "trigger_scope": "...", "behavior": "...", "source_anchor": "源码相对路径"}],
  "shared_widget_defaults": [{"widget_role": "...", "default_behaviors": ["..."], "source_anchor": "源码相对路径"}],
  "global_http_contracts": ["全局请求/响应拦截契约"],
  "backend_global_contracts": ["后端全局横切契约"],
  "summary_for_prompt": "300~500字以内的高度浓缩全局基线摘要（业务语言）"
}
2. **严禁输出前端渲染实现细节**（如 loading、v-model、样式类名、width、防抖毫秒数）。
3. **严格代码实证与脱敏**：只归纳给定源码中真实存在的规则，严禁输出密码/密钥/Token 明文。"""


class BaselineDistiller:
    PROMPT_VERSION = "v3-observed-source-baseline"
    MAX_TOTAL_CHARS = 26000
    MAX_PER_FILE_CHARS = 4000
    MAX_WIDGET_DOC_CHARS = 1500
    HIGH_PRIORITY_WIDGET_HINTS = ("table", "grid", "search", "filter", "form", "upload", "popup", "dialog", "modal")
    BACKEND_FILENAME_HINTS = (
        "exceptionhandler", "globalexception", "advice", "securityconfig", "shiroconfig",
        "satoken", "authinterceptor", "jwtfilter", "webmvcconfig", "datascope", "tenant",
        "mybatisconfig", "mybatisplusconfig",
    )
    SECRET_LINE_REGEX = re.compile(r"((?:password|passwd|secret|api[-_]?key|access[-_]?key|token|private[-_]?key)\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s#,&;]+)", re.I)
    URI_CRED_REGEX = re.compile(r"(://[^/\s:@]*:)([^/\s@]+)(@)", re.I)

    @classmethod
    def _sanitize_config_content(cls, content: str, extra_redact_keys: Optional[List[str]] = None) -> str:
        masked = cls.URI_CRED_REGEX.sub(r"\1***REDACTED***\3", cls.SECRET_LINE_REGEX.sub(r"\1***REDACTED***", content))
        if extra_redact_keys:
            if esc := "|".join(re.escape(k.strip()) for k in extra_redact_keys if k and k.strip()):
                masked = re.sub(rf"((?:{esc})\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s#,&;]+)", r"\1***REDACTED***", masked, flags=re.I)
        return masked

    @classmethod
    def discover_backend_baseline_files(cls, project_root: str, max_files: int = 8, repo_index: Optional[RepoIndex] = None) -> List[str]:
        if not project_root or not os.path.isdir(project_root):
            return []
        idx = repo_index or RepoIndex(project_root)
        code_hits, cfg_hits = [], []
        for item in idx.all_files():
            rel, fl = item.rel_path, item.name_lower
            if "/test/" in f"/{rel.lower()}/" or "/tests/" in f"/{rel.lower()}/":
                continue
            if fl in ("application.yml", "application.yaml", "application.properties", "bootstrap.yml"):
                cfg_hits.append(rel)
            elif fl.endswith(BACKEND_CODE_EXTS):
                stem = os.path.splitext(fl)[0]
                if any(h in stem for h in cls.BACKEND_FILENAME_HINTS):
                    code_hits.append(rel)
                elif any(k in rel.lower() for k in ("config", "handler", "filter", "interceptor", "middleware")):
                    head = (idx.read_text(item.abs_path) or "")[:2048]
                    if any(t in head for t in ("@RestControllerAdvice", "@ControllerAdvice", "SecurityFilterChain", "HandlerInterceptor", "TenantLineInnerInterceptor")):
                        code_hits.append(rel)
        code_hits.sort(key=lambda r: (0 if any(k in r.lower() for k in ("global", "security", "shiro", "satoken", "common", "core", "framework")) else 1, 0 if any(k in r.lower() for k in ("exception", "advice", "security", "auth", "tenant", "datascope")) else 1, r.count("/"), r))
        cfg_hits.sort(key=lambda p: (0 if p.lower().endswith(("application.yml", "application.yaml")) else 1, p.count("/"), p))
        return (code_hits[:max_files - 2] + cfg_hits[:2])[:max_files]

    @staticmethod
    def _resolve_baseline_file(project_root: str, client_root: str, rel: str) -> Optional[str]:
        for base in (client_root, project_root):
            if os.path.isfile(cand := os.path.join(base, rel)):
                return cand
        return None

    @classmethod
    def compute_fingerprint(cls, client_root: str, rel_files: List[str], project_root: Optional[str] = None) -> str:
        h = hashlib.sha256(cls.PROMPT_VERSION.encode("utf-8"))
        base_proj = project_root or client_root
        for rel in sorted(rel_files):
            h.update(rel.replace("\\", "/").encode("utf-8"))
            if full := cls._resolve_baseline_file(base_proj, client_root, rel):
                try:
                    with open(full, "rb") as f:
                        h.update(f.read())
                except Exception:
                    pass
        return h.hexdigest()

    @classmethod
    def _match_globs_under(cls, base_dir: str, globs: List[str], max_files: int = 8, repo_index: Optional[RepoIndex] = None) -> List[str]:
        if not base_dir or not os.path.isdir(base_dir) or not globs:
            return []
        idx = repo_index if (repo_index and os.path.abspath(repo_index.root) == os.path.abspath(base_dir)) else RepoIndex(base_dir)
        hits = []
        for item in idx.all_files():
            if any(fnmatch.fnmatch(item.rel_path, g) for g in globs if g):
                hits.append(item.rel_path)
                if len(hits) >= max_files:
                    break
        return hits

    @classmethod
    def _build_distill_prompt(cls, client_root: str, bundle: BaselineSourceBundle, project_root: Optional[str] = None, extra_redact_keys: Optional[List[str]] = None) -> tuple[str, list[str]]:
        base_proj = project_root or client_root
        sections = [
            ("一、前端路由守卫与全局鉴权", bundle.guard_and_router_files, cls.MAX_PER_FILE_CHARS, False),
            ("二、前端全局网络请求/响应拦截器", bundle.http_interceptor_files, cls.MAX_PER_FILE_CHARS, False),
            ("三、后端全局异常、安全过滤器、数据权限与配置基线", bundle.backend_global_files, cls.MAX_PER_FILE_CHARS, True),
            ("四、公共基础组件契约与文档", sorted(bundle.shared_component_files, key=lambda p: next(((0, i, p.lower()) for i, h in enumerate(cls.HIGH_PRIORITY_WIDGET_HINTS) if h in p.lower()), (1, 0, p.lower()))), cls.MAX_WIDGET_DOC_CHARS, False),
            ("五、前端全局配置文件", bundle.global_config_files, cls.MAX_PER_FILE_CHARS, True),
            ("六、全局状态管理模块", bundle.store_files, cls.MAX_WIDGET_DOC_CHARS, False),
        ]
        blocks, shown, total_chars = [], [], 0
        for title, rel_list, per_lim, sanitize in sections:
            if not rel_list or total_chars >= cls.MAX_TOTAL_CHARS:
                continue
            sec_parts = []
            for rel in rel_list:
                if total_chars >= cls.MAX_TOTAL_CHARS or not (full := cls._resolve_baseline_file(base_proj, client_root, rel)):
                    continue
                try:
                    with open(full, "r", encoding="utf-8", errors="ignore") as f:
                        content = f.read().strip()
                except Exception:
                    continue
                if not content:
                    continue
                if sanitize or rel.lower().endswith((".yml", ".yaml", ".properties")):
                    content = cls._sanitize_config_content(content, extra_redact_keys=extra_redact_keys)
                if len(content) > per_lim:
                    content = content[:per_lim] + "\n// ... (已截断)"
                blk = f"#### 文件: `{rel}`\n```\n{content}\n```"
                sec_parts.append(blk)
                shown.append(rel)
                total_chars += len(blk)
            if sec_parts:
                blocks.append(f"### {title}\n" + "\n\n".join(sec_parts))
        return ("请从以下工程全局基座文件中提炼框架无关的前后端全局前置守卫、公共组件默认契约、全局 HTTP 拦截规则、后端横切契约与精简摘要：\n\n" + "\n\n".join(blocks), shown) if blocks else ("", [])

    @classmethod
    def build_or_load(
        cls, project_root: str, client_root: str, adapter: IClientAdapter, model_provider: Optional[IModelProvider] = None,
        use_llm: bool = True, dialect_profile: Optional[Any] = None, repo_index: Optional[RepoIndex] = None,
        fact_store: Optional[VerifiedFactStore] = None, use_cache: bool = True,
    ) -> ProjectBaseline:
        base_d = getattr(dialect_profile, "baseline", None) if dialect_profile else None
        extra_guards = list(getattr(base_d, "extra_guard_globs", None) or [])
        extra_be = list(getattr(base_d, "extra_backend_config_globs", None) or [])
        extra_redact = list(getattr(base_d, "extra_redact_keys", None) or [])

        bundle = adapter.discover_baseline_sources(client_root)
        if extra_guards:
            bundle.guard_and_router_files = list(dict.fromkeys(bundle.guard_and_router_files + cls._match_globs_under(client_root, extra_guards)))
        backend_files = cls.discover_backend_baseline_files(project_root, repo_index=repo_index)
        if extra_be:
            backend_files = list(dict.fromkeys(backend_files + cls._match_globs_under(project_root, extra_be, repo_index=repo_index)))
        if backend_files:
            bundle.backend_global_files = list(dict.fromkeys(bundle.backend_global_files + backend_files))

        det = adapter.extract_project_baseline(client_root)
        all_files = bundle.all_files()
        if not all_files and det.is_empty():
            return ProjectBaseline()
        fp = cls.compute_fingerprint(client_root, all_files, project_root=project_root)
        if extra_redact:
            fp = hashlib.sha256((fp + "|" + ",".join(sorted(extra_redact))).encode("utf-8")).hexdigest()
        det.fingerprint, det.source_files = fp, all_files

        store = (fact_store or VerifiedFactStore(project_root, client_root)) if use_cache else None
        if store is not None:
            try:
                fact = store.get_fresh("baseline", "global", verifier_version=cls.PROMPT_VERSION)
                if fact and (cached := ProjectBaseline.model_validate(fact.payload)).fingerprint == fp:
                    if det.state_action_index and not cached.state_action_index:
                        cached.state_action_index = dict(det.state_action_index)
                    return cached
            except Exception:
                pass

        if not use_llm or model_provider is None or not all_files:
            return det
        user_prompt, shown = cls._build_distill_prompt(client_root, bundle, project_root=project_root, extra_redact_keys=extra_redact)
        if not user_prompt.strip():
            return det
        try:
            with llm_call_stage("BASELINE"):
                distilled = model_provider.generate_structured_json(BASELINE_DISTILL_SYSTEM_PROMPT, user_prompt, ProjectBaseline)
            observed = {p.replace("\\", "/").removeprefix("./") for p in shown}
            for claim in [*distilled.global_auth_and_guards, *distilled.shared_widget_defaults]:
                p = re.sub(r":\d+(?:-\d+)?$", "", claim.source_anchor.strip()).replace("\\", "/").removeprefix("./")
                if p not in observed:
                    raise ValueError(f"基线结论引用了未展示的源码位置 {claim.source_anchor!r}")
            distilled.fingerprint, distilled.source_files = fp, shown
            distilled.state_action_index = dict(bundle.state_action_index or det.state_action_index)
            if store is not None and (ev_h := store.compute_file_hashes(distilled.source_files)):
                store.put(VerifiedFact(kind="baseline", key="global", payload=distilled.model_dump(), evidence_hashes=ev_h, verifier_version=cls.PROMPT_VERSION), require_evidence=True, persist=True)
            return distilled
        except Exception as e:
            logger.warning("[BaselineDistiller] Phase 0 基线浓缩失败，已降级为确定性基线: %s", e)
            return det
