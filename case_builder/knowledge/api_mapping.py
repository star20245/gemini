"""Discover and deterministically verify single-file API wrapper mappings."""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional
from weakref import WeakValueDictionary

from pydantic import BaseModel, ConfigDict, Field

from ..client import js_ast
from ..facts.models import ApiMappingFact
from ..facts.store import VerifiedFactStore
from ..model.provider import IModelProvider, llm_call_stage
from ..utils import LLMBaseModel

_LOCK_GUARD = threading.Lock()
_FILE_LOCKS: WeakValueDictionary = WeakValueDictionary()
_VALID_METHODS = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH"})

_API_SYSTEM_PROMPT = """你是一个前端 API 模块解析器。
给定单个前端 API 模块源码以及待解析的导出函数名列表，提取每个导出函数最终发起的 HTTP 方法与路径模板，返回 JSON：
{"mappings": [{"func_name": "...", "method": "POST", "path": "/prefix/action"}]}
规则：`func_name` 必须为真实导出函数名；`method` 限 GET/POST/PUT/DELETE/PATCH；`path` 以 `/` 开头并展开局部前缀常量，动态参数写为 `{param}`；不确定请省略。"""


class ApiMappingProposalItem(LLMBaseModel):
    func_name: str
    method: str = "POST"
    path: str


class ApiMappingProposal(LLMBaseModel):
    model_config = ConfigDict(extra="ignore")
    mappings: List[ApiMappingProposalItem] = Field(default_factory=list)


class ApiDiscoveryResult(BaseModel):
    api_file: str
    accepted: List[ApiMappingFact] = Field(default_factory=list)
    rejected: Dict[str, str] = Field(default_factory=dict)
    cache_hit: bool = False
    model_calls: int = 0


def verify_api_mapping_in_source(api_text: str, func_name: str, path: str) -> bool:
    """Confirm target path literals appear inside the resolved API function body."""
    if not api_text or not path:
        return False
    raw_path_l = path.strip().lower().rstrip("/")
    clean_segs = [re.sub(r"\.(?:do|action)$", "", s.lower()) for s in path.strip("/").split("/") if s and not s.startswith("{")]
    if not clean_segs:
        return False
    if not func_name or func_name == "*":
        body = api_text.lower()
    elif ast_body := js_ast.get_function_body_text_ast(api_text, func_name):
        body = ast_body.lower()
    else:
        m = re.search(rf"(?:export\s+(?:default\s+)?)?(?:(?:const|let|var|async\s+function|function)\s+)?(?<![A-Za-z0-9_$]){re.escape(func_name)}(?![A-Za-z0-9_$])\s*(?:=|\(|:)", api_text)
        if not m:
            return False
        body = api_text[m.start():m.start() + 650].lower()

    if (raw_path_l and raw_path_l in body) or (len(clean_segs) >= 2 and f"{clean_segs[-2]}/{clean_segs[-1]}" in body):
        return True
    tail = clean_segs[-1]
    return len(tail) >= 2 and bool(re.search(rf"""['"`/]{re.escape(tail)}(?:\.(?:do|action))?(?:['"`/?$]|$)""", body))


def discover_api_file_mappings(
    project_root: str | Path, client_root: str | Path, api_file_rel: str, unresolved_funcs: List[str],
    *, fact_store: VerifiedFactStore, model_provider: Optional[IModelProvider] = None,
    registered_routes: Optional[List[Dict[str, Any]]] = None, normalizer: Any = None,
) -> ApiDiscoveryResult:
    """Distill, source-verify, route-verify, and SHA256-cache a single frontend API file."""
    resolved = fact_store.resolve_existing_file(api_file_rel)
    if not resolved:
        return ApiDiscoveryResult(api_file=api_file_rel)
    norm_af, abs_af = resolved
    with _LOCK_GUARD:
        file_lock = _FILE_LOCKS.setdefault((str(Path(project_root).resolve()), norm_af.lower()), threading.Lock())

    with file_lock:
        wanted = [fn.strip() for fn in (unresolved_funcs or []) if fn and fn.strip()]
        cached = fact_store.lookup_api_mappings(norm_af, wanted)
        cached_fns = {c.callee_name for c in cached if c.callee_name}
        cached_facts = [ApiMappingFact(api_file=norm_af, func_name=c.callee_name, method=c.method, path=c.path) for c in cached]
        if (wanted and all(fn in cached_fns for fn in wanted)) or model_provider is None:
            return ApiDiscoveryResult(api_file=norm_af, accepted=cached_facts, cache_hit=bool(cached) and (model_provider is None or all(fn in cached_fns for fn in wanted)))

        try:
            api_text = Path(abs_af).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return ApiDiscoveryResult(api_file=norm_af)
        if not api_text.strip():
            return ApiDiscoveryResult(api_file=norm_af)

        fhash = fact_store.file_sha12(abs_af)
        user_prompt = json.dumps({"api_file": norm_af, "unresolved_functions": wanted, "source": api_text[:12000]}, ensure_ascii=False)
        try:
            with llm_call_stage("API_MAP"):
                proposal = ApiMappingProposal.model_validate(
                    model_provider.generate_structured_json(system_prompt=_API_SYSTEM_PROMPT, user_prompt=user_prompt, schema_model=ApiMappingProposal, temperature=0.0, reasoning_effort="none", max_attempts=1)
                )
        except Exception as exc:
            return ApiDiscoveryResult(api_file=norm_af, rejected={"_model": f"提炼失败 ({type(exc).__name__})"}, model_calls=1)

        accepted: List[ApiMappingFact] = []
        rejected: Dict[str, str] = {}
        for item in proposal.mappings:
            mr = None
            fn, method, path = (item.func_name or "").strip(), (item.method or "POST").strip().upper(), (item.path or "").strip()
            if not fn:
                continue
            if method not in _VALID_METHODS:
                rejected[fn] = f"不支持的 HTTP 方法: {method}"
            elif not path.startswith("/") or path.lstrip("/").startswith("{param}"):
                rejected[fn] = f"非法路径: {path}"
            elif not verify_api_mapping_in_source(api_text, fn, path):
                rejected[fn] = f"源码函数体未出现路径字面量: {path}"
            elif normalizer is not None and registered_routes and (mr := normalizer.find_best_route_match(path, method, registered_routes)) is None:
                rejected[fn] = f"未命中已索引后端路由: {method} {path}"
            else:
                be_name = (mr.get("name") or mr.get("path") or "") if (normalizer is not None and registered_routes and mr) else ""
                fact_store.upsert_api_mapping(norm_af, fn, method, path, fhash, backend_route=be_name, persist=False)
                accepted.append(ApiMappingFact(api_file=norm_af, func_name=fn, method=method, path=path, file_hash=fhash, backend_route=be_name))
        if accepted:
            fact_store.save()
        return ApiDiscoveryResult(api_file=norm_af, accepted=accepted, rejected=rejected, model_calls=1)
