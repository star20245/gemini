"""Frontend adapter registry and project/client directory & framework auto-detection."""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, List, Optional, Set, Tuple

from ..languages import CLIENT_CODE_EXTS
from ..utils import DEFAULT_IGNORE_DIRS
from .generic import GenericClientAdapter
from .manifest import (
    DEFAULT_MANIFEST_REL_PATH,
    ManifestClientAdapter,
    has_client_manifest,
    resolve_manifest_path,
)
from .models import (
    ClientEntry,
    FieldSpec,
    IClientAdapter,
    NetworkCall,
    SourceBlockSpec,
    UIActionSpec,
    UIRules,
)
from .vue import VueAdapter

logger = logging.getLogger(__name__)


class ClientAdapterRegistry:
    _adapters: Dict[str, IClientAdapter] = {}

    @classmethod
    def register(cls, framework_name: str, adapter: IClientAdapter) -> None:
        cls._adapters[framework_name.lower()] = adapter

    @classmethod
    def get(cls, framework_name: str) -> IClientAdapter:
        adapter = cls._adapters.get(framework_name.lower())
        if not adapter:
            supported = ", ".join(sorted(cls._adapters.keys()))
            raise ValueError(f"未注册的客户端技术栈插件: {framework_name} (支持: {supported})")
        return adapter

    @classmethod
    def list_supported(cls) -> List[str]:
        return sorted(cls._adapters.keys())


_vue = VueAdapter()
_generic = GenericClientAdapter()
_manifest = ManifestClientAdapter()
for _name in ("vue", "vue2", "vue3"):
    ClientAdapterRegistry.register(_name, _vue)
ClientAdapterRegistry.register("generic", _generic)
ClientAdapterRegistry.register("manifest", _manifest)


def resolve_project_root(raw_root: str) -> str:
    """Resolve actual project root when given an outer workspace directory."""
    root_markers = (
        ".codegraph/codegraph.db",
        DEFAULT_MANIFEST_REL_PATH,
        "pom.xml",
        "build.gradle",
        "go.mod",
        "pyproject.toml",
        "package.json",
    )
    if any(os.path.isfile(os.path.join(raw_root, marker)) for marker in root_markers):
        return raw_root
    if os.path.isdir(raw_root):
        candidates: List[Tuple[int, str, str]] = []
        for item in sorted(os.listdir(raw_root)):
            if item.startswith("."):
                continue
            sub = os.path.join(raw_root, item)
            if not os.path.isdir(sub):
                continue
            score = 0
            if os.path.isfile(os.path.join(sub, ".codegraph", "codegraph.db")):
                score += 100
            elif os.path.isdir(os.path.join(sub, ".codegraph")):
                score += 60
            if has_client_manifest(sub):
                score += 50
            if any(os.path.isfile(os.path.join(sub, f)) for f in ("pom.xml", "build.gradle", "go.mod", "pyproject.toml")):
                score += 40
            if os.path.isfile(os.path.join(sub, "package.json")):
                score += 10
            if score > 0:
                candidates.append((-score, item, sub))
        if candidates:
            candidates.sort()
            return candidates[0][2]
    return raw_root


def _has_client_sources(dir_path: str) -> bool:
    if not os.path.isdir(dir_path):
        return False
    for _, dirs, files in os.walk(dir_path):
        dirs[:] = [d for d in dirs if d not in DEFAULT_IGNORE_DIRS and not d.startswith(".")]
        for fn in files:
            low = fn.lower()
            if low.endswith(CLIENT_CODE_EXTS) and not low.endswith(".html"):
                return True
    return False


def _count_client_sources(cand_dir: str, excluded_abs: Set[str]) -> int:
    src_sub = os.path.join(cand_dir, "src")
    scan_root = src_sub if os.path.isdir(src_sub) else cand_dir
    count = 0
    for root, dirs, files in os.walk(scan_root):
        dirs[:] = [
            d for d in dirs
            if d not in DEFAULT_IGNORE_DIRS
            and not d.startswith(".")
            and os.path.abspath(os.path.join(root, d)) not in excluded_abs
        ]
        for fn in files:
            low = fn.lower()
            if low.endswith(CLIENT_CODE_EXTS) and not low.endswith(".html"):
                count += 1
    return count


def resolve_client_root(project_root: str, client_dir: Optional[str]) -> str:
    if client_dir:
        path = os.path.join(project_root, client_dir) if not os.path.isabs(client_dir) else client_dir
        if os.path.isdir(path):
            return path

    root_abs = os.path.abspath(project_root)
    candidates: List[str] = []
    seen_abs: Set[str] = set()

    def _add(path: str) -> None:
        ap = os.path.abspath(path)
        if ap not in seen_abs and os.path.isdir(ap):
            seen_abs.add(ap)
            candidates.append(path)

    if os.path.isdir(project_root):
        for item in sorted(os.listdir(project_root)):
            sub = os.path.join(project_root, item)
            if os.path.isdir(sub) and item.endswith(("-vue", "-web", "-frontend", "-ui", "-client")):
                if os.path.isdir(os.path.join(sub, "src")):
                    _add(sub)

    for candidate in ("vue", "frontend", "client", "web", "ui", "src/client"):
        p = os.path.join(project_root, candidate)
        if os.path.isdir(p):
            _add(p)

    if os.path.isfile(os.path.join(project_root, "package.json")) or _has_client_sources(os.path.join(project_root, "src")):
        _add(project_root)

    if not candidates:
        return project_root
    if len(candidates) == 1:
        return candidates[0]

    scored: List[Tuple[int, int, int, str, str]] = []
    for cand in candidates:
        c_abs = os.path.abspath(cand)
        excluded = seen_abs - {c_abs}
        file_count = _count_client_sources(cand, excluded)
        is_not_root = 0 if c_abs == root_abs else 1
        rel = os.path.relpath(c_abs, root_abs).replace("\\", "/")
        scored.append((-file_count, is_not_root, len(rel), rel, cand))
    scored.sort()
    chosen = scored[0][4]
    logger.info(
        "[ClientDetect] 发现多个前端候选目录 %s，按源码文件数选择: %s",
        [(s[3], -s[0]) for s in scored],
        os.path.relpath(os.path.abspath(chosen), root_abs).replace("\\", "/"),
    )
    return chosen


def detect_client_framework(client_root: str, manifest_path: Optional[str] = None) -> str:
    """Detect client framework: declarative manifest -> Vue -> generic fallback."""
    if has_client_manifest(client_root, manifest_path=manifest_path):
        return "manifest"
    pkg_path = os.path.join(client_root, "package.json")
    if os.path.isfile(pkg_path):
        try:
            with open(pkg_path, "r", encoding="utf-8", errors="ignore") as f:
                pkg = json.load(f)
            deps: Dict[str, Any] = {}
            for sec in ("dependencies", "devDependencies", "peerDependencies"):
                if isinstance(pkg.get(sec), dict):
                    deps.update(pkg[sec])
            dep_names = {str(k).lower() for k in deps.keys()}
            if any(d in ("vue", "nuxt", "nuxt3") or d.startswith("@vue/") for d in dep_names):
                return "vue"
            if any(d in ("react", "react-dom", "next", "svelte", "@angular/core", "preact", "solid-js") for d in dep_names):
                return "generic"
        except Exception:
            pass

    src_dir = os.path.join(client_root, "src")
    scan_root = src_dir if os.path.isdir(src_dir) else client_root
    scanned = 0
    if os.path.isdir(scan_root):
        for _, dirs, files in os.walk(scan_root):
            dirs[:] = [d for d in dirs if d not in DEFAULT_IGNORE_DIRS and not d.startswith(".")]
            for fn in files:
                scanned += 1
                if fn.lower().endswith(".vue"):
                    return "vue"
                if scanned >= 200:
                    return "generic"
    return "generic"


__all__ = [
    "ClientAdapterRegistry",
    "ClientEntry",
    "DEFAULT_MANIFEST_REL_PATH",
    "FieldSpec",
    "GenericClientAdapter",
    "IClientAdapter",
    "ManifestClientAdapter",
    "NetworkCall",
    "SourceBlockSpec",
    "UIActionSpec",
    "UIRules",
    "VueAdapter",
    "detect_client_framework",
    "has_client_manifest",
    "resolve_client_root",
    "resolve_manifest_path",
    "resolve_project_root",
]
