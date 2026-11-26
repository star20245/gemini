import hashlib
import json
import os
from typing import List, Optional

from ..client.base import (
    BaselineSourceBundle,
    IClientAdapter,
    ProjectBaseline,
)
from ..model.provider import IModelProvider


BASELINE_DISTILL_SYSTEM_PROMPT = """你是一个资深全栈架构与需求分析专家。
你的任务是根据给定的【工程全局公共基座源码片段】（包含路由守卫、全局 HTTP 拦截器、公共组件默认契约与全局配置），提炼一份**框架无关、面向需求与测试人员的工程全局基线（ProjectBaseline）**。

【严格规范】
1. 只输出合法 JSON，严格符合以下模式：
{
  "global_auth_and_guards": [
    {
      "name": "守卫或拦截机制名称",
      "trigger_scope": "作用范围 (如 全局受保护路由 / 登录态)",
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
  "summary_for_prompt": "300~500字以内的高度浓缩全局基线摘要，供单页需求分析参考（业务语言，简明扼要）"
}
2. **严禁输出前端渲染实现细节**：禁止提及 `loading`、`v-model`、样式类名、DOM 属性、内部 `width` 或防抖毫秒数；只保留对业务规则、前置条件、分页/上传/校验默认值和异常处理有实质影响的行为契约。
3. **严格代码实证**：只归纳给定源码中真实存在的规则，禁止臆造未出现的功能。
"""


class BaselineDistiller:
    """
    Phase 0 工程全局基座提炼器
    结合“确定性定位 + 一次性工程级 LLM 浓缩 + 指纹缓存 (.codegraph/baseline_cache.json)”，
    实现跨未知框架的通用基座提取与零重复消耗。
    """

    CACHE_FILENAME = "baseline_cache.json"
    MAX_TOTAL_CHARS = 18000
    MAX_PER_FILE_CHARS = 2200
    MAX_WIDGET_DOC_CHARS = 1200
    HIGH_PRIORITY_WIDGET_HINTS = ("table", "grid", "search", "filter", "form", "upload", "popup", "dialog", "modal")

    @staticmethod
    def compute_fingerprint(client_root: str, rel_files: List[str]) -> str:
        """根据基线源文件列表及其内容计算确定性 SHA-256 指纹"""
        hasher = hashlib.sha256()
        for rel in sorted(rel_files):
            norm = rel.replace("\\", "/")
            hasher.update(norm.encode("utf-8"))
            full = os.path.join(client_root, rel)
            if os.path.isfile(full):
                try:
                    with open(full, "rb") as f:
                        hasher.update(f.read())
                except Exception:
                    pass
        return hasher.hexdigest()

    @classmethod
    def _cache_path(cls, project_root: str) -> str:
        return os.path.join(project_root, ".codegraph", cls.CACHE_FILENAME)

    @classmethod
    def _load_cache(cls, project_root: str, expected_fingerprint: str) -> Optional[ProjectBaseline]:
        cpath = cls._cache_path(project_root)
        if not os.path.isfile(cpath):
            return None
        try:
            with open(cpath, "r", encoding="utf-8") as f:
                data = json.load(f)
            cached = ProjectBaseline.model_validate(data)
            if cached.fingerprint and cached.fingerprint == expected_fingerprint:
                return cached
        except Exception:
            return None
        return None

    @classmethod
    def _save_cache(cls, project_root: str, baseline: ProjectBaseline) -> None:
        cpath = cls._cache_path(project_root)
        try:
            os.makedirs(os.path.dirname(cpath), exist_ok=True)
            with open(cpath, "w", encoding="utf-8") as f:
                json.dump(baseline.model_dump(), f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"[BaselineDistiller] 警告: 写入基线缓存失败 ({cpath}): {e}")

    @classmethod
    def _prioritize_widgets(cls, rel_list: List[str]) -> List[str]:
        def _rank(path: str):
            pl = path.lower()
            for idx, hint in enumerate(cls.HIGH_PRIORITY_WIDGET_HINTS):
                if hint in pl:
                    return (0, idx, pl)
            return (1, 0, pl)
        return sorted(rel_list, key=_rank)

    @classmethod
    def _build_distill_prompt(cls, client_root: str, bundle: BaselineSourceBundle) -> str:
        sections = [
            ("一、路由守卫与全局鉴权", bundle.guard_and_router_files, cls.MAX_PER_FILE_CHARS),
            ("二、全局网络请求/响应拦截器", bundle.http_interceptor_files, cls.MAX_PER_FILE_CHARS),
            ("三、公共基础组件契约与文档", cls._prioritize_widgets(bundle.shared_component_files), cls.MAX_WIDGET_DOC_CHARS),
            ("四、全局配置文件", bundle.global_config_files, cls.MAX_PER_FILE_CHARS),
            ("五、全局状态管理模块", bundle.store_files, cls.MAX_WIDGET_DOC_CHARS),
        ]
        blocks: List[str] = []
        total_chars = 0

        for title, rel_list, per_file_limit in sections:
            if not rel_list or total_chars >= cls.MAX_TOTAL_CHARS:
                continue
            sec_parts: List[str] = []
            for rel in rel_list:
                if total_chars >= cls.MAX_TOTAL_CHARS:
                    break
                full = os.path.join(client_root, rel)
                if not os.path.isfile(full):
                    continue
                try:
                    with open(full, "r", encoding="utf-8", errors="ignore") as f:
                        content = f.read().strip()
                except Exception:
                    continue
                if not content:
                    continue
                if len(content) > per_file_limit:
                    content = content[:per_file_limit] + "\n// ... (已截断)"
                block = f"#### 文件: `{rel}`\n```\n{content}\n```"
                sec_parts.append(block)
                total_chars += len(block)
            if sec_parts:
                blocks.append(f"### {title}\n" + "\n\n".join(sec_parts))

        return (
            "请从以下工程全局基座文件中提炼框架无关的全局前置守卫、公共组件默认契约、全局 HTTP 拦截规则与精简摘要：\n\n"
            + "\n\n".join(blocks)
        )

    @classmethod
    def build_or_load(
        cls,
        project_root: str,
        client_root: str,
        adapter: IClientAdapter,
        model_provider: Optional[IModelProvider] = None,
        use_llm: bool = True
    ) -> ProjectBaseline:
        """
        加载或构建工程全局基座 (优先命中指纹缓存，未命中时最多触发 1 次 LLM 浓缩)
        """
        bundle = adapter.discover_baseline_sources(client_root)
        det_baseline = adapter.extract_project_baseline(client_root)
        all_files = bundle.all_files()
        if not all_files and det_baseline.is_empty():
            return ProjectBaseline()

        fingerprint = cls.compute_fingerprint(client_root, all_files)
        det_baseline.fingerprint = fingerprint
        det_baseline.source_files = all_files

        # 1. 优先命中指纹缓存 (0 次 LLM 调用)
        cached = cls._load_cache(project_root, fingerprint)
        if cached is not None:
            # 确保确定性状态索引始终最新
            if det_baseline.state_action_index and not cached.state_action_index:
                cached.state_action_index = dict(det_baseline.state_action_index)
            return cached

        # 2. 不启用 LLM 或无源文件时直接返回确定性基线
        if not use_llm or model_provider is None or not all_files:
            return det_baseline

        # 3. 仅发起 1 次工程级 LLM 浓缩并落盘缓存
        user_prompt = cls._build_distill_prompt(client_root, bundle)
        if not user_prompt.strip():
            return det_baseline

        try:
            raw = model_provider.complete_json(BASELINE_DISTILL_SYSTEM_PROMPT, user_prompt)
            distilled = ProjectBaseline.model_validate({
                "fingerprint": fingerprint,
                "global_auth_and_guards": raw.get("global_auth_and_guards") or [],
                "shared_widget_defaults": raw.get("shared_widget_defaults") or [],
                "global_http_contracts": raw.get("global_http_contracts") or [],
                "state_action_index": dict(bundle.state_action_index or det_baseline.state_action_index),
                "source_files": all_files,
                "summary_for_prompt": str(raw.get("summary_for_prompt") or "").strip(),
            })
            cls._save_cache(project_root, distilled)
            return distilled
        except Exception as e:
            print(f"[BaselineDistiller] 警告: Phase 0 基线浓缩失败，已降级为确定性基线: {e}")
            return det_baseline
