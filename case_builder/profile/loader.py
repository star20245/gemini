import json
import logging
import os
import threading
from typing import Optional, Tuple

from .schema import ProjectDialectProfile

logger = logging.getLogger(__name__)

try:
    import yaml  # type: ignore
except Exception:
    yaml = None

PROFILE_FILENAMES = (".casebuilder.yml", ".casebuilder.yaml")


def _parse_yaml_or_json(raw_text: str) -> dict:
    text = (raw_text or "").strip()
    if not text:
        return {}
    if yaml is not None:
        data = yaml.safe_load(text)
        return data if isinstance(data, dict) else {}
    # 无 PyYAML 环境降级支持 JSON 格式
    data = json.loads(text)
    return data if isinstance(data, dict) else {}


def _dump_yaml_or_json(data: dict) -> str:
    if yaml is not None:
        header = "# .casebuilder.yml - Code2Req 项目方言声明式配置（支持 case_builder profile 自动生成与人工微调）\n"
        return header + yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    return json.dumps(data, ensure_ascii=False, indent=2)


def find_profile_file(project_root: str, explicit_path: Optional[str] = None, raw_root: Optional[str] = None) -> Optional[str]:
    if explicit_path:
        p = os.path.abspath(explicit_path)
        if os.path.isfile(p):
            return p
        return None
    for base in filter(None, (project_root, raw_root)):
        for fname in PROFILE_FILENAMES:
            cand = os.path.join(base, fname)
            if os.path.isfile(cand):
                return cand
    return None


def load_project_profile(
    project_root: str,
    explicit_path: Optional[str] = None,
    raw_root: Optional[str] = None,
) -> Tuple[ProjectDialectProfile, Optional[str]]:
    """
    加载项目方言配置；无配置文件时返回空默认配置，保证 100% 向后兼容。
    """
    fpath = find_profile_file(project_root, explicit_path=explicit_path, raw_root=raw_root)
    if not fpath:
        return ProjectDialectProfile(), None
    try:
        with open(fpath, "r", encoding="utf-8") as f:
            raw = _parse_yaml_or_json(f.read())
        profile = ProjectDialectProfile.model_validate(raw)
        return profile, fpath
    except Exception as e:
        logger.warning("[Profile] 解析 %s 失败，已回退默认配置: %s", fpath, e)
        return ProjectDialectProfile(), None


def save_project_profile(profile: ProjectDialectProfile, output_path: str) -> str:
    parent = os.path.dirname(os.path.abspath(output_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    payload = profile.model_dump(exclude_none=True)
    content = _dump_yaml_or_json(payload)
    tmp_path = f"{output_path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp_path, output_path)
    return output_path
