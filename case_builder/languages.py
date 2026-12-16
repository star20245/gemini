"""CodeGraph 支持语言与文件扩展名的单一事实源。"""
import os
import re
from typing import Dict, Tuple

CLIENT_CODE_EXTS: Tuple[str, ...] = (
    ".vue", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts",
    ".jsx", ".tsx", ".svelte", ".astro", ".html",
)

BACKEND_CODE_EXTS: Tuple[str, ...] = (
    ".java", ".kt", ".kts", ".py", ".pyw", ".go", ".rs", ".cs",
    ".rb", ".rake", ".php", ".swift", ".dart", ".scala", ".sc",
    ".c", ".h", ".cpp", ".cc", ".cxx", ".hpp", ".hxx",
    ".lua", ".luau", ".m", ".mm", ".erl", ".hrl", ".pas", ".dpr",
    ".vb", ".sol", ".r", ".ets", ".cu", ".cuh", ".metal",
    ".cfc", ".cfm", ".cfs", ".cbl", ".cob", ".cobol", ".cpy",
)

UI_MARKUP_EXTS: Tuple[str, ...] = (
    ".fxml", ".xaml", ".qml", ".ui", ".xib", ".storyboard", ".wxml", ".axml",
)

CONFIG_DATA_EXTS: Tuple[str, ...] = (
    ".xml", ".yml", ".yaml", ".properties", ".sql", ".json", ".toml",
    ".md", ".graphql", ".proto", ".tf", ".tfvars", ".tofu", ".nix",
    ".twig", ".liquid", ".razor", ".cshtml",
    *UI_MARKUP_EXTS,
)

ALL_CODEGRAPH_TEXT_EXTS: Tuple[str, ...] = tuple(
    dict.fromkeys((*CLIENT_CODE_EXTS, *BACKEND_CODE_EXTS, *CONFIG_DATA_EXTS))
)

_ALL_EXT_NAMES = sorted(
    {e.lstrip(".") for e in ALL_CODEGRAPH_TEXT_EXTS},
    key=lambda x: (-len(x), x),
)
CODE_FILE_PATTERN: str = (
    rf"([\w./\\-]+\.(?:{'|'.join(re.escape(e) for e in _ALL_EXT_NAMES)}))(?![\w.])"
)

_BACKEND_EXT_NAMES = sorted(
    {e.lstrip(".") for e in BACKEND_CODE_EXTS},
    key=lambda x: (-len(x), x),
)
BACKEND_LINE_REF_PATTERN: str = (
    rf"\.(?:{'|'.join(re.escape(e) for e in _BACKEND_EXT_NAMES)}):\d+"
)

SHARED_LANG_FAMILIES: Dict[str, Tuple[str, ...]] = {
    "java": ("java", "kotlin"),
    "kotlin": ("java", "kotlin"),
    "c": ("c", "cpp"),
    "cpp": ("c", "cpp"),
    "typescript": ("javascript", "typescript", "tsx", "jsx", "vue"),
    "javascript": ("javascript", "typescript", "tsx", "jsx", "vue"),
    "tsx": ("javascript", "typescript", "tsx", "jsx", "vue"),
    "jsx": ("javascript", "typescript", "tsx", "jsx", "vue"),
    "vue": ("javascript", "typescript", "tsx", "jsx", "vue"),
}


def language_family(lang: str) -> Tuple[str, ...]:
    """返回同语言域集合，未在共享族中的语言默认自成一族。"""
    norm = (lang or "").strip().lower()
    if not norm:
        return ()
    return SHARED_LANG_FAMILIES.get(norm, (norm,))


_FENCE_LANG_MAP: Dict[str, str] = {
    ".xml": "xml",
    ".fxml": "xml",
    ".xaml": "xml",
    ".ui": "xml",
    ".xib": "xml",
    ".storyboard": "xml",
    ".wxml": "xml",
    ".axml": "xml",
    ".qml": "qml",
    ".java": "java",
    ".kt": "java",
    ".kts": "java",
    ".rs": "rust",
    ".py": "python",
    ".pyw": "python",
    ".go": "go",
    ".cs": "csharp",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "typescript",
    ".vue": "vue",
    ".sql": "sql",
    ".rb": "ruby",
    ".rake": "ruby",
    ".php": "php",
    ".swift": "swift",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hxx": "cpp",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
}


def fence_language_for_path(file_path: str) -> str:
    """根据文件路径后缀返回 Markdown 代码块高亮语言标识。"""
    _, ext = os.path.splitext((file_path or "").strip().lower())
    return _FENCE_LANG_MAP.get(ext, "")
