"""Pure pre-compiled v2 manifest frontend package and project/client root resolution."""
from __future__ import annotations

import os
from typing import List, Optional, Tuple

from .manifest import (
    DEFAULT_MANIFEST_REL_PATH,
    ManifestClientAdapter,
    has_client_manifest,
    resolve_manifest_paths,
)
from .models import (
    ClientEntry,
    ClientSectionSpec,
    IClientAdapter,
    NetworkCall,
    SourceBlockSpec,
    UIActionSpec,
    UIRules,
)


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
    if any(os.path.isfile(os.path.join(raw_root, marker)) for marker in root_markers) or has_client_manifest(raw_root):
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


def resolve_client_root(
    project_root: str,
    client_dir: Optional[str],
    *,
    manifest_path: Optional[str] = None,
) -> str:
    """Resolve client root prioritizing explicit `client_dir` and `.casebuilder/entries[.json]` location."""
    if client_dir:
        path = os.path.join(project_root, client_dir) if not os.path.isabs(client_dir) else client_dir
        if os.path.isdir(path):
            if not has_client_manifest(path, manifest_path=manifest_path) and has_client_manifest(project_root, manifest_path=manifest_path):
                return project_root
            return path

    if has_client_manifest(project_root, manifest_path=manifest_path):
        return project_root

    if os.path.isdir(project_root):
        for item in sorted(os.listdir(project_root)):
            sub = os.path.join(project_root, item)
            if os.path.isdir(sub) and item.endswith(("-vue", "-web", "-frontend", "-ui", "-client")):
                if has_client_manifest(sub, manifest_path=manifest_path):
                    return sub
        for candidate in ("vue", "frontend", "client", "web", "ui", "src/client"):
            p = os.path.join(project_root, candidate)
            if os.path.isdir(p) and has_client_manifest(p, manifest_path=manifest_path):
                return p
    return project_root


__all__ = [
    "ClientEntry",
    "ClientSectionSpec",
    "DEFAULT_MANIFEST_REL_PATH",
    "IClientAdapter",
    "ManifestClientAdapter",
    "NetworkCall",
    "SourceBlockSpec",
    "UIActionSpec",
    "UIRules",
    "has_client_manifest",
    "resolve_client_root",
    "resolve_manifest_paths",
    "resolve_project_root",
]
