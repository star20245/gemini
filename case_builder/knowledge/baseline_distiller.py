import fnmatch
import hashlib
import json
import logging
import os
import re
from typing import Any, List, Optional

from ..client.base import (
    BaselineSourceBundle,
    IClientAdapter,
    ProjectBaseline,
)
from ..facts import VerifiedFact, VerifiedFactStore
from ..languages import BACKEND_CODE_EXTS
from ..model.provider import IModelProvider
from ..utils import DEFAULT_IGNORE_DIRS

logger = logging.getLogger(__name__)


BASELINE_DISTILL_SYSTEM_PROMPT = """你是一个资深全栈架构与需求分析专家。
你的任务是根据给定的【工程全局公共基座源码片段】（包含前端路由守卫、全局 HTTP 拦截器、公共组件默认契约、以及后端全局异常处理/鉴权过滤器/数据权限/配置限额），提炼一份**框架无关、面向需求与测试人员的工程全局基线（ProjectBaseline）**。

【严格规范】
1. 只输出合法 JSON，严格符合以下模式：
{
  "global_auth_and_guards": [
    {
      "name": "守卫或拦截机制名称",
      "trigger_scope": "作用范围 (如 全局受保护路由 / 登录态 / 后端所有接口)",
      "behavior": "用业务语言描述流转条件、放行规则与阻断跳转行为",
      "source_anchor": "源码相对路径"
    }
  ],
  "shared_widget_defaults": [
    {
      "widget_role": "组件业务角色 (如 数据表格 / 查询栏 / 文件上传 / 表单)",
      "default_behaviors": ["影响需求或测试的默认行为1", "默认行为2"],
      "source_anchor": "公共组件或文档相对路径"
    }
  ],
  "global_http_contracts": [
    "全局请求/响应拦截契约 (如 统一 Token 携带、会话失效跳登录、请求加密、统一错误提示)"
  ],
  "backend_global_contracts": [
    "后端全局横切契约 (如 统一异常码与兜底提示、多租户/数据权限隔离、文件上传大小限制、逻辑删除规则)"
  ],
  "summary_for_prompt": "300~500字以内的高度浓缩全局基线摘要，供单页需求分析参考（业务语言，简明扼要）"
}
2. **严禁输出前端渲染实现细节**：禁止提及 `loading`、`v-model`、样式类名、DOM 属性、内部 `width` 或防抖毫秒数；只保留对业务规则、前置条件、分页/上传/校验默认值和异常处理有实质影响的行为契约。
3. **严格代码实证与脱敏**：只归纳给定源码中真实存在的规则，禁止臆造未出现的功能，严禁输出任何数据库密码/密钥/Token 明文。
"""


class BaselineDistiller:
    """
    Phase 0 工程全局基座提炼器
    结合“前后端横切确定性定位 + 一次性工程级 LLM 浓缩 + 指纹缓存 (.casebuilder/facts.json)”，
    实现跨未知框架的通用基座提取与零重复消耗。
    """

    PROMPT_VERSION = "v3-observed-source-baseline"
    MAX_TOTAL_CHARS = 26000
    MAX_PER_FILE_CHARS = 4000
    MAX_WIDGET_DOC_CHARS = 1500
    HIGH_PRIORITY_WIDGET_HINTS = ("table", "grid", "search", "filter", "form", "upload", "popup", "dialog", "modal")
    BACKEND_FILENAME_HINTS = (
        "exceptionhandler", "globalexception", "advice", "securityconfig", "shiroconfig",
        "satoken", "authinterceptor", "jwtfilter", "webmvcconfig", "datascope", "tenant",
        "mybatisconfig", "mybatisplusconfig"
    )
    SECRET_LINE_REGEX = re.compile(
        r"((?:password|passwd|secret|api[-_]?key|access[-_]?key|token|private[-_]?key)\s*[:=]\s*)"
        r"(\"[^\"]*\"|'[^']*'|[^\s#,&;]+)",
        re.IGNORECASE
    )
    URI_CRED_REGEX = re.compile(r"(://[^/\s:@]*:)([^/\s@]+)(@)", re.IGNORECASE)

    @classmethod
    def _sanitize_config_content(cls, content: str, extra_redact_keys: Optional[List[str]] = None) -> str:
        """发送给 LLM 前自动脱敏配置文件中的密码、带空格引号密钥、URI 内嵌凭据及方言额外敏感键"""
        masked = cls.SECRET_LINE_REGEX.sub(r"\1***REDACTED***", content)
        masked = cls.URI_CRED_REGEX.sub(r"\1***REDACTED***\3", masked)
        if extra_redact_keys:
            escaped = "|".join(re.escape(k.strip()) for k in extra_redact_keys if k and k.strip())
            if escaped:
                extra_re = re.compile(
                    rf"((?:{escaped})\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s#,&;]+)",
                    re.IGNORECASE,
                )
                masked = extra_re.sub(r"\1***REDACTED***", masked)
        return masked

    @classmethod
    def discover_backend_baseline_files(cls, project_root: str, max_files: int = 8) -> List[str]:
        """确定性定位后端全局横切源码（全局异常/鉴权/数据权限/主配置），优先全局核心类而非字母序首模块"""
        if not project_root or not os.path.isdir(project_root):
            return []
        ignore_dirs = {
            "node_modules", "dist", "build", "target", ".git", ".codegraph",
            "__pycache__", ".venv", "venv", "test", "tests"
        }
        code_hits: List[str] = []
        cfg_hits: List[str] = []

        for root, dirs, files in os.walk(project_root):
            dirs[:] = [d for d in dirs if d not in ignore_dirs and not d.startswith("output_cases")]
            for fname in sorted(files):
                fl = fname.lower()
                full = os.path.join(root, fname)
                rel = os.path.relpath(full, project_root).replace("\\", "/")
                if fl in ("application.yml", "application.yaml", "application.properties", "bootstrap.yml"):
                    cfg_hits.append(rel)
                    continue
                if fl.endswith(BACKEND_CODE_EXTS):
                    stem = os.path.splitext(fl)[0]
                    if any(h in stem for h in cls.BACKEND_FILENAME_HINTS):
                        code_hits.append(rel)
                        continue
                    # 轻量探查注解特征（如 @RestControllerAdvice / @ControllerAdvice / SecurityFilterChain）
                    if "config" in rel.lower() or "handler" in fl or "filter" in fl or "interceptor" in fl or "middleware" in fl:
                        try:
                            with open(full, "r", encoding="utf-8", errors="ignore") as f:
                                head = f.read(2048)
                            if any(tok in head for tok in ("@RestControllerAdvice", "@ControllerAdvice", "SecurityFilterChain", "HandlerInterceptor", "TenantLineInnerInterceptor")):
                                code_hits.append(rel)
                        except Exception:
                            pass

        def _code_rank(rel_path: str):
            rl = rel_path.lower()
            is_global = 0 if any(k in rl for k in ("global", "security", "shiro", "satoken", "common", "core", "framework")) else 1
            is_advice = 0 if any(k in rl for k in ("exception", "advice", "security", "auth", "tenant", "datascope")) else 1
            return (is_global, is_advice, rl.count("/"), rl)

        code_hits.sort(key=_code_rank)
        cfg_hits.sort(key=lambda p: (0 if p.lower().endswith(("application.yml", "application.yaml")) else 1, p.count("/"), p))
        return (code_hits[:max_files - 2] + cfg_hits[:2])[:max_files]

    @staticmethod
    def _resolve_baseline_file(project_root: str, client_root: str, rel: str) -> Optional[str]:
        for base in (client_root, project_root):
            cand = os.path.join(base, rel)
            if os.path.isfile(cand):
                return cand
        return None

    @classmethod
    def compute_fingerprint(cls, client_root: str, rel_files: List[str], project_root: Optional[str] = None) -> str:
        """根据基线源文件列表及其内容 + Prompt 版本计算确定性 SHA-256 指纹"""
        hasher = hashlib.sha256()
        hasher.update(cls.PROMPT_VERSION.encode("utf-8"))
        base_proj = project_root or client_root
        for rel in sorted(rel_files):
            norm = rel.replace("\\", "/")
            hasher.update(norm.encode("utf-8"))
            full = cls._resolve_baseline_file(base_proj, client_root, rel)
            if full:
                try:
                    with open(full, "rb") as f:
                        hasher.update(f.read())
                except Exception:
                    pass
        return hasher.hexdigest()

    @classmethod
    def _load_cache(
        cls,
        project_root: str,
        expected_fingerprint: str,
        client_root: Optional[str] = None,
    ) -> Optional[ProjectBaseline]:
        try:
            store = VerifiedFactStore(project_root, client_root or project_root)
            fact = store.get_fresh("baseline", "global", verifier_version=cls.PROMPT_VERSION)
            if fact is None:
                return None
            cached = ProjectBaseline.model_validate(fact.payload)
            if cached.fingerprint and cached.fingerprint == expected_fingerprint:
                return cached
        except Exception:
            return None
        return None

    @classmethod
    def _save_cache(
        cls,
        project_root: str,
        baseline: ProjectBaseline,
        client_root: Optional[str] = None,
    ) -> None:
        try:
            store = VerifiedFactStore(project_root, client_root or project_root)
            ev_hashes = store.compute_file_hashes(baseline.source_files)
            if not ev_hashes:
                return
            store.put(
                VerifiedFact(
                    kind="baseline",
                    key="global",
                    payload=baseline.model_dump(),
                    evidence_hashes=ev_hashes,
                    verifier_version=cls.PROMPT_VERSION,
                ),
                require_evidence=True,
                persist=True,
            )
        except Exception as e:
            logger.warning("[BaselineDistiller] 写入基线缓存失败: %s", e)

    @classmethod
    def _prioritize_widgets(cls, rel_list: List[str]) -> List[str]:
        def _rank(path: str):
            pl = path.lower()
            for idx, hint in enumerate(cls.HIGH_PRIORITY_WIDGET_HINTS):
                if hint in pl:
                    return (0, idx, pl)
            return (1, 0, pl)
        return sorted(rel_list, key=_rank)

    @staticmethod
    def _match_globs_under(base_dir: str, globs: List[str], max_files: int = 8) -> List[str]:
        if not base_dir or not os.path.isdir(base_dir) or not globs:
            return []
        ignore_dirs = {"node_modules", "dist", "build", "target", ".git", ".codegraph", "__pycache__", ".venv", "venv"}
        hits: List[str] = []
        for root, dirs, files in os.walk(base_dir):
            dirs[:] = [d for d in dirs if d not in ignore_dirs and not d.startswith("output_cases")]
            for fname in sorted(files):
                rel = os.path.relpath(os.path.join(root, fname), base_dir).replace("\\", "/")
                if any(fnmatch.fnmatch(rel, g) for g in globs if g):
                    hits.append(rel)
                    if len(hits) >= max_files:
                        return hits
        return hits

    @classmethod
    def _build_distill_prompt(
        cls,
        client_root: str,
        bundle: BaselineSourceBundle,
        project_root: Optional[str] = None,
        extra_redact_keys: Optional[List[str]] = None,
    ) -> tuple[str, list[str]]:
        base_proj = project_root or client_root
        sections = [
            ("一、前端路由守卫与全局鉴权", bundle.guard_and_router_files, cls.MAX_PER_FILE_CHARS, False),
            ("二、前端全局网络请求/响应拦截器", bundle.http_interceptor_files, cls.MAX_PER_FILE_CHARS, False),
            ("三、后端全局异常、安全过滤器、数据权限与配置基线", bundle.backend_global_files, cls.MAX_PER_FILE_CHARS, True),
            ("四、公共基础组件契约与文档", cls._prioritize_widgets(bundle.shared_component_files), cls.MAX_WIDGET_DOC_CHARS, False),
            ("五、前端全局配置文件", bundle.global_config_files, cls.MAX_PER_FILE_CHARS, True),
            ("六、全局状态管理模块", bundle.store_files, cls.MAX_WIDGET_DOC_CHARS, False),
        ]
        blocks: List[str] = []
        shown_files: list[str] = []
        total_chars = 0

        for title, rel_list, per_file_limit, sanitize in sections:
            if not rel_list or total_chars >= cls.MAX_TOTAL_CHARS:
                continue
            sec_parts: List[str] = []
            for rel in rel_list:
                if total_chars >= cls.MAX_TOTAL_CHARS:
                    break
                full = cls._resolve_baseline_file(base_proj, client_root, rel)
                if not full:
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
                if len(content) > per_file_limit:
                    content = content[:per_file_limit] + "\n// ... (已截断)"
                block = f"#### 文件: `{rel}`\n```\n{content}\n```"
                sec_parts.append(block)
                shown_files.append(rel)
                total_chars += len(block)
            if sec_parts:
                blocks.append(f"### {title}\n" + "\n\n".join(sec_parts))

        if not blocks:
            return "", []

        return (
            "请从以下工程全局基座文件中提炼框架无关的前后端全局前置守卫、公共组件默认契约、全局 HTTP 拦截规则、后端横切契约与精简摘要：\n\n"
            + "\n\n".join(blocks), shown_files
        )

    @classmethod
    def build_or_load(
        cls,
        project_root: str,
        client_root: str,
        adapter: IClientAdapter,
        model_provider: Optional[IModelProvider] = None,
        use_llm: bool = True,
        dialect_profile: Optional[Any] = None,
    ) -> ProjectBaseline:
        """
        加载或构建工程全局基座 (前后端合并，优先命中指纹缓存，未命中时最多触发 1 次 LLM 浓缩；支持 .casebuilder.yml 扩展基线通配与脱敏键)
        """
        base_d = getattr(dialect_profile, "baseline", None) if dialect_profile else None
        extra_guard_globs = list(getattr(base_d, "extra_guard_globs", None) or [])
        extra_be_globs = list(getattr(base_d, "extra_backend_config_globs", None) or [])
        extra_redact_keys = list(getattr(base_d, "extra_redact_keys", None) or [])

        bundle = adapter.discover_baseline_sources(client_root)
        if extra_guard_globs:
            extra_guards = cls._match_globs_under(client_root, extra_guard_globs)
            bundle.guard_and_router_files = list(dict.fromkeys(bundle.guard_and_router_files + extra_guards))

        backend_files = cls.discover_backend_baseline_files(project_root)
        if extra_be_globs:
            backend_files = list(dict.fromkeys(backend_files + cls._match_globs_under(project_root, extra_be_globs)))
        if backend_files:
            bundle.backend_global_files = list(dict.fromkeys(bundle.backend_global_files + backend_files))

        det_baseline = adapter.extract_project_baseline(client_root)
        all_files = bundle.all_files()
        if not all_files and det_baseline.is_empty():
            return ProjectBaseline()

        fingerprint = cls.compute_fingerprint(client_root, all_files, project_root=project_root)
        if extra_redact_keys:
            fingerprint = hashlib.sha256((fingerprint + "|" + ",".join(sorted(extra_redact_keys))).encode("utf-8")).hexdigest()
        det_baseline.fingerprint = fingerprint
        det_baseline.source_files = all_files

        # 1. 优先命中指纹缓存 (0 次 LLM 调用)
        cached = cls._load_cache(project_root, fingerprint, client_root=client_root)
        if cached is not None:
            if det_baseline.state_action_index and not cached.state_action_index:
                cached.state_action_index = dict(det_baseline.state_action_index)
            return cached

        # 2. 不启用 LLM 或无源文件时直接返回确定性基线
        if not use_llm or model_provider is None or not all_files:
            return det_baseline

        # 3. 仅发起 1 次工程级 LLM 浓缩并落盘缓存
        user_prompt, shown_files = cls._build_distill_prompt(
            client_root, bundle, project_root=project_root, extra_redact_keys=extra_redact_keys
        )
        if not user_prompt.strip():
            return det_baseline

        try:
            distilled = model_provider.generate_structured_json(
                BASELINE_DISTILL_SYSTEM_PROMPT, user_prompt, ProjectBaseline
            )
            observed = {path.replace("\\", "/").removeprefix("./") for path in shown_files}
            for claim in [*distilled.global_auth_and_guards, *distilled.shared_widget_defaults]:
                path = re.sub(r":\d+(?:-\d+)?$", "", claim.source_anchor.strip()).replace("\\", "/").removeprefix("./")
                if path not in observed:
                    raise ValueError(f"基线结论引用了未展示的源码位置 {claim.source_anchor!r}")
            distilled.fingerprint = fingerprint
            distilled.source_files = shown_files
            distilled.state_action_index = dict(bundle.state_action_index or det_baseline.state_action_index)
            cls._save_cache(project_root, distilled, client_root=client_root)
            return distilled
        except Exception as e:
            logger.warning("[BaselineDistiller] Phase 0 基线浓缩失败，已降级为确定性基线: %s", e)
            return det_baseline
