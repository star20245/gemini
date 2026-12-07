import json
import logging
import os
import re
import tempfile
from typing import Any, Dict, List, Optional

from pydantic import BaseModel

from ..audit import AuditDiffReport, AuditReport, AuditRunner, compare_audit_reports
from ..knowledge.baseline_distiller import BaselineDistiller
from ..languages import CLIENT_CODE_EXTS, fence_language_for_path
from ..model.provider import IModelProvider
from ..model.schema_prompt import render_pydantic_prompt_template
from ..normalizer.path_normalizer import FRONTEND_PROXY_CONFIG_FILES
from ..repo_index import RepoIndex
from ..utils import merge_pydantic_models
from .loader import save_project_profile
from .schema import ProjectDialectProfile

logger = logging.getLogger(__name__)
_PROFILE_SCHEMA_TEMPLATE = render_pydantic_prompt_template(ProjectDialectProfile, empty_collections=True)

PROFILE_SYSTEM_PROMPT = f"""你是资深全栈工程分析专家。你的任务是根据给定目标仓库的【静态抽样片段与初检摘要】，提炼一份严格符合 Schema 的 `.casebuilder.yml` 项目方言配置（JSON 格式）。

【输出 JSON Schema】
{_PROFILE_SCHEMA_TEMPLATE}

【严格规范】
1. 只输出合法 JSON，禁止输出 Markdown 解释。
2. 仅填入在样本中**真实观察到**的方言命名，禁止臆造未出现的函数名、前缀或文件名。
3. 未发现特殊方言的字段请留空数组 `[]` 或 `null`。
4. 禁止将框架内置动态组件标签填入 `shell_component_tags`。
5. 严格区分 `gateway_prefixes`（剥离后命中后端路由）与 `ignore_unmatched_prefixes`（外部公共平台接口）。
"""


class ProfileRunResult(BaseModel):
    profile: ProjectDialectProfile
    before_report: AuditReport
    after_report: AuditReport
    diff: AuditDiffReport
    accepted: bool = True
    written_path: Optional[str] = None
    notes: str = ""


class ProjectProfiler:
    @staticmethod
    def _heuristic_detect(
        project_root: str,
        client_root: str,
        before_report: Optional[AuditReport] = None,
        registered_routes: Optional[List[Dict[str, Any]]] = None,
    ) -> ProjectDialectProfile:
        profile = ProjectDialectProfile()
        known_dict_fns = {"loaddict", "querydictbycode", "querydict", "getdict", "getdicts", "fetchdict"}
        known_vendors = {"_mysql", "_oracle", "_pg", "_postgres", "_postgresql", "_dm", "_kingbase", "_mssql", "_sqlserver", "_sqlite", "_gauss", "_tidb", "_db2", "_mapper", "_dao", "_sql", "_config", "_test"}
        dict_fns, xml_suffixes, ignore_pfxs = set(), set(), set()

        if client_root and os.path.isdir(client_root):
            c_idx = RepoIndex(client_root)
            for item in c_idx.all_files(exts=CLIENT_CODE_EXTS)[:40]:
                txt = (c_idx.read_text(item.abs_path) or "")[:16384]
                for dm in re.finditer(r"(?<![A-Za-z0-9_])([a-z][A-Za-z0-9_]*(?:Dict|Enum|CodeList|CodeMap|Dic)[A-Za-z0-9_]*)\s*\(\s*['\"`][A-Za-z0-9_$.:-]{2,}['\"`]", txt):
                    if dm.group(1).lower() not in known_dict_fns:
                        dict_fns.add(dm.group(1))

        if project_root and os.path.isdir(project_root):
            p_idx = RepoIndex(project_root)
            for item in p_idx.all_files(exts=(".xml",)):
                if (m := re.search(r"(_[a-z][a-z0-9]{2,14})\.xml$", item.name_lower)) and m.group(1) not in known_vendors:
                    if "<mapper" in (p_idx.read_text(item.abs_path) or "")[:512].lower():
                        xml_suffixes.add(m.group(1))

        if before_report is not None and before_report.metrics.registered_routes >= 5:
            cands = [("/" + p.strip("/").rstrip("*").strip("/"), int(cnt)) for p, cnt in (before_report.metrics.unmatched_prefix_counts or {}).items() if p.strip("/*")]
            if cands:
                if registered_routes is None:
                    try:
                        from ..graph.graph_slicer import GraphSlicer
                        registered_routes = GraphSlicer(before_report.project_root, auto_index=False).get_all_routes()
                    except Exception:
                        registered_routes = []
                rpaths = {"/" + (r.get("path") or "").strip().strip("/").lower() for r in (registered_routes or []) if (r.get("path") or "").strip()}
                for ppath, cnt in cands:
                    if cnt < 10:
                        continue
                    segs = [s.lower() for s in ppath.strip("/").split("/") if s]
                    if not segs or segs[0] in ("api", "v1", "v2", "{param}"):
                        continue
                    rest = "/" + "/".join(segs[1:]) if len(segs) > 1 else ""
                    if not any(rp == f"/{segs[0]}" or rp.startswith(f"/{segs[0]}/") for rp in rpaths) and not (rest and any(rp == rest or rp.startswith(rest + "/") for rp in rpaths)):
                        ignore_pfxs.add(f"/{segs[0]}/")

        profile.ui_extraction.dict_call_functions = sorted(dict_fns)[:10]
        profile.backend_slicing.xml_vendor_suffixes = sorted(xml_suffixes)[:8]
        profile.routing.ignore_unmatched_prefixes = sorted(ignore_pfxs)[:8]
        return profile

    @staticmethod
    def _collect_llm_samples(project_root: str, client_root: str, before_report: AuditReport) -> str:
        parts: List[str] = ["### 初始体检摘要", json.dumps(before_report.metrics.model_dump(), ensure_ascii=False, indent=2)]
        if before_report.clusters:
            parts.append("### 初检 Top 根因集群\n" + "\n".join(f"- [{c.severity}] {c.cluster_id}: {c.summary}" for c in before_report.clusters[:5]))

        c_idx = RepoIndex(client_root) if client_root and os.path.isdir(client_root) else None
        p_idx = RepoIndex(project_root) if project_root and os.path.isdir(project_root) else None

        sampled: List[str] = []
        for cl in before_report.clusters[:4]:
            for s in cl.samples[:2]:
                if s.component_path and s.component_path not in sampled and len(sampled) < 3:
                    sampled.append(s.component_path)
        for rel in sampled:
            full = os.path.join(client_root, rel)
            if txt := (c_idx.read_text(full) if c_idx else None):
                lang = fence_language_for_path(rel)
                parts.append(f"### 样本组件: {rel}\n```{lang}\n{txt[:3000]}\n```")
            if c_idx is not None:
                comp_dir = os.path.dirname(rel).replace("\\", "/")
                siblings = sorted(
                    (
                        f for f in c_idx.all_files(exts=(".js", ".ts"))
                        if os.path.dirname(f.rel_path).replace("\\", "/") == comp_dir
                        and f.rel_path != rel
                        and ".test." not in f.name_lower
                        and ".spec." not in f.name_lower
                    ),
                    key=lambda f: f.rel_path,
                )
                for sib in siblings[:1]:
                    if ctxt := c_idx.read_text(sib.abs_path):
                        sib_lang = fence_language_for_path(sib.rel_path) or "javascript"
                        parts.append(f"### 样本配置: {sib.rel_path}\n```{sib_lang}\n{ctxt[:1500]}\n```")

        if c_idx is not None:
            api_cands = sorted(c_idx.all_files(subdir="src/api", exts=(".js", ".ts")), key=lambda f: (len(f.rel_path), f.rel_path))
            for f in api_cands[:2]:
                if atxt := c_idx.read_text(f.abs_path):
                    parts.append(f"### API 模块样本: {f.rel_path}\n```javascript\n{atxt[:1500]}\n```")

        if p_idx is not None:
            xmls = [f.rel_path for f in p_idx.all_files(exts=(".xml",)) if not any(k in f.name_lower for k in ("pom.xml", "logback", "log4j", "mybatis-config", "web.xml"))][:15]
            if xmls:
                parts.append("### 后端 XML Mapper 文件名清单\n" + "\n".join(f"- {x}" for x in xmls))

        for cfg in FRONTEND_PROXY_CONFIG_FILES:
            if c_idx and (txt := c_idx.read_text(os.path.join(client_root, cfg))):
                parts.append(f"### 前端代理配置: {cfg}\n```javascript\n{BaselineDistiller._sanitize_config_content(txt[:2000])}\n```")
                break
        return "\n\n".join(parts)

    @staticmethod
    def _merge_profiles(base: ProjectDialectProfile, extra: ProjectDialectProfile) -> ProjectDialectProfile:
        return merge_pydantic_models(base, extra)

    @classmethod
    def discover_and_verify(
        cls, project_root: str, model_provider: Optional[IModelProvider] = None, client_dir: Optional[str] = None,
        framework: Optional[str] = None, include_standalone: bool = False, include_patterns: Optional[List[str]] = None,
        exclude_patterns: Optional[List[str]] = None, write_path: Optional[str] = None,
    ) -> ProfileRunResult:
        before_report = AuditRunner.run(
            project_root=project_root, client_dir=client_dir, framework=framework, include_standalone=include_standalone,
            include_patterns=include_patterns, exclude_patterns=exclude_patterns,
        )
        candidate = cls._heuristic_detect(before_report.project_root, before_report.client_root, before_report=before_report)
        if model_provider is not None:
            try:
                sample_prompt = cls._collect_llm_samples(before_report.project_root, before_report.client_root, before_report)
                llm_obj = model_provider.generate_structured_json(PROFILE_SYSTEM_PROMPT, sample_prompt, ProjectDialectProfile, reasoning_effort="none")
                if isinstance(llm_obj, ProjectDialectProfile):
                    candidate = cls._merge_profiles(candidate, llm_obj)
            except Exception as e:
                logger.info("[Profile] LLM 方言精炼失败，继续使用确定性结果: %s", e)

        if candidate.is_empty():
            after_report = before_report
        else:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_cfg = os.path.join(tmp, ".casebuilder.yml")
                save_project_profile(candidate, tmp_cfg)
                after_report = AuditRunner.run(
                    project_root=project_root, client_dir=client_dir, framework=framework, include_standalone=include_standalone,
                    include_patterns=include_patterns, exclude_patterns=exclude_patterns, profile_path=tmp_cfg,
                )
        diff = compare_audit_reports(before_report, after_report)
        accepted = diff.passed
        written_path = save_project_profile(candidate, write_path) if (accepted and write_path) else None
        notes = diff.summary if accepted else f"候选方言配置未通过零退化自验，已拒绝写入: {diff.summary}"
        return ProfileRunResult(profile=candidate, before_report=before_report, after_report=after_report, diff=diff, accepted=accepted, written_path=written_path, notes=notes)
