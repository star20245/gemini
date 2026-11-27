import json
import os
import re
import tempfile
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field

from ..audit import AuditDiffReport, AuditReport, AuditRunner, compare_audit_reports
from ..knowledge.baseline_distiller import BaselineDistiller
from ..model.provider import IModelProvider
from .loader import save_project_profile
from .schema import ProjectDialectProfile


PROFILE_SYSTEM_PROMPT = """你是资深全栈工程分析专家。你的任务是根据给定目标仓库的【静态抽样片段与初检摘要】，提炼一份严格符合 Schema 的 `.casebuilder.yml` 项目方言配置（JSON 格式）。

【输出 JSON Schema】
{
  "version": 1,
  "project": { "client_dir": null, "framework": null, "include_patterns": [], "exclude_patterns": [] },
  "routing": { "gateway_prefixes": [], "context_paths": [], "strip_suffixes": [] },
  "ui_extraction": {
    "field_config_files": [],
    "form_config_array_names": [],
    "dict_call_functions": [],
    "dict_code_arg_keys": [],
    "shell_component_tags": [],
    "component_barrel_globs": []
  },
  "backend_slicing": {
    "xml_vendor_suffixes": [],
    "noise_methods": [],
    "max_slice_nodes": null,
    "max_prompt_slice_chars": null,
    "max_single_snippet_chars": null
  },
  "baseline": {
    "extra_guard_globs": [],
    "extra_backend_config_globs": [],
    "extra_redact_keys": []
  }
}

【严格规范】
1. 只输出合法 JSON，禁止输出 Markdown 解释。
2. 仅填入在样本中**真实观察到**的方言命名，禁止臆造未出现的函数名、前缀或文件名。
3. 未发现特殊方言的字段请留空数组 `[]` 或 `null`。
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
    """
    Phase 0 项目方言自动探测器（case_builder profile）：
    1. 先以默认配置跑一遍离线 audit (before)
    2. 对仓库进行确定性方言启发式探测（可选叠加 1 次受限 LLM 提炼）
    3. 加载候选 .casebuilder.yml 重跑 audit (after) 做闭环自验，确保零退化才落盘
    """

    @staticmethod
    def _heuristic_detect(project_root: str, client_root: str) -> ProjectDialectProfile:
        """纯本地零 LLM 启发式方言探测，自动捕捉非常规字典函数、表单数组名与厂商 XML 后缀"""
        profile = ProjectDialectProfile()
        ignore_dirs = {"node_modules", ".git", ".codegraph", "target", "build", "dist", "__pycache__"}

        dict_fn_hits = set()
        arr_name_hits = set()
        xml_suffix_hits = set()

        known_dict_fns = {
            "loaddict", "querydictbycode", "querydict", "getdict", "getdicts", "fetchdict"
        }
        known_xml_vendors = {
            "_mysql", "_oracle", "_pg", "_postgres", "_postgresql", "_dm", "_kingbase",
            "_mssql", "_sqlserver", "_sqlite", "_gauss", "_tidb", "_db2",
        }
        default_arr_re = re.compile(r"(?:Cols|List|list|form|Form|columns)")

        # 1. 扫描前端源码抽样 (最多 40 个文件)
        scanned_fe = 0
        if client_root and os.path.isdir(client_root):
            for root, dirs, files in os.walk(client_root):
                dirs[:] = [d for d in dirs if d not in ignore_dirs and not d.startswith(".")]
                for fname in sorted(files):
                    if not fname.endswith((".vue", ".js", ".ts")):
                        continue
                    if scanned_fe >= 40:
                        break
                    scanned_fe += 1
                    fpath = os.path.join(root, fname)
                    try:
                        with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                            txt = f.read(16384)
                    except Exception:
                        continue

                    # 1a. 发现非内置命名的字典加载调用: fetchEnum('CODE') / getDictMap('CODE') / loadCodeList('CODE')
                    for dm in re.finditer(
                        r'(?<![A-Za-z0-9_])([a-z][A-Za-z0-9_]*(?:Dict|Enum|CodeList|CodeMap|Dic)[A-Za-z0-9_]*)\s*\(\s*[\'"`][A-Za-z0-9_$.:-]{2,}[\'"`]',
                        txt,
                    ):
                        fn = dm.group(1)
                        if fn.lower() not in known_dict_fns:
                            dict_fn_hits.add(fn)

                    # 1b. 发现非默认命名但元素包含 { label: '...', prop: '...' } 的表单/列数组
                    for am in re.finditer(
                        r'(?:export\s+(?:const|let|var)\s+|(?:const|let|var)\s+|this\.)([A-Za-z_]\w*)\s*=\s*\[\s*\{[^]]{0,300}?\blabel\s*:[^]]{0,200}?\bprop\s*:',
                        txt,
                        re.DOTALL,
                    ):
                        vname = am.group(1)
                        if not default_arr_re.search(vname):
                            arr_name_hits.add(vname)

        # 2. 扫描后端非标准厂商后缀 XML (如 *_hana.xml / *_clickhouse.xml)
        if project_root and os.path.isdir(project_root):
            for root, dirs, files in os.walk(project_root):
                dirs[:] = [d for d in dirs if d not in ignore_dirs and not d.startswith(".")]
                for fname in files:
                    if not fname.lower().endswith(".xml"):
                        continue
                    m = re.search(r"(_[a-z][a-z0-9]{2,14})\.xml$", fname.lower())
                    if not m:
                        continue
                    suf = m.group(1)
                    if suf in known_xml_vendors or suf in ("_mapper", "_dao", "_sql", "_config", "_test"):
                        continue
                    try:
                        with open(os.path.join(root, fname), "r", encoding="utf-8", errors="ignore") as xf:
                            head = xf.read(512)
                        if "<mapper" in head.lower():
                            xml_suffix_hits.add(suf)
                    except Exception:
                        pass

        profile.ui_extraction.dict_call_functions = sorted(dict_fn_hits)[:10]
        profile.ui_extraction.form_config_array_names = sorted(arr_name_hits)[:10]
        profile.backend_slicing.xml_vendor_suffixes = sorted(xml_suffix_hits)[:8]
        return profile

    @staticmethod
    def _collect_llm_samples(project_root: str, client_root: str, before_report: AuditReport) -> str:
        """收集高信噪比最小样本供 LLM 提炼方言（脱敏配置 + 代表性组件/API/XML清单）"""
        parts: List[str] = [
            "### 初始体检摘要",
            json.dumps(before_report.metrics.model_dump(), ensure_ascii=False, indent=2),
        ]
        if before_report.clusters:
            parts.append("### 初检 Top 根因集群")
            for cl in before_report.clusters[:5]:
                parts.append(f"- [{cl.severity}] {cl.cluster_id}: {cl.summary}")

        # 抽样代表性问题组件 (最多 3 个)
        sampled_paths: List[str] = []
        for cl in before_report.clusters[:4]:
            for s in cl.samples[:2]:
                if s.component_path and s.component_path not in sampled_paths:
                    sampled_paths.append(s.component_path)
                if len(sampled_paths) >= 3:
                    break
            if len(sampled_paths) >= 3:
                break

        for rel in sampled_paths:
            full = os.path.join(client_root, rel)
            if os.path.isfile(full):
                try:
                    with open(full, "r", encoding="utf-8", errors="ignore") as f:
                        txt = f.read(3000)
                    parts.append(f"### 样本组件: {rel}\n```vue\n{txt}\n```")
                except Exception:
                    pass

        # 抽样前端代理配置 (脱敏)
        for cfg in ("vue.config.js", "vite.config.js", "vite.config.ts"):
            cp = os.path.join(client_root, cfg)
            if os.path.isfile(cp):
                try:
                    with open(cp, "r", encoding="utf-8", errors="ignore") as f:
                        txt = BaselineDistiller._sanitize_config_content(f.read(2000))
                    parts.append(f"### 前端代理配置: {cfg}\n```javascript\n{txt}\n```")
                except Exception:
                    pass
                break

        return "\n\n".join(parts)

    @staticmethod
    def _merge_profiles(base: ProjectDialectProfile, extra: ProjectDialectProfile) -> ProjectDialectProfile:
        def _uniq(a: List[str], b: List[str]) -> List[str]:
            seen = set()
            out = []
            for x in a + b:
                if x and x not in seen:
                    seen.add(x)
                    out.append(x)
            return out

        merged = base.model_copy(deep=True)
        if not merged.project.client_dir and extra.project.client_dir:
            merged.project.client_dir = extra.project.client_dir
        if not merged.project.framework and extra.project.framework:
            merged.project.framework = extra.project.framework
        merged.project.include_patterns = _uniq(merged.project.include_patterns, extra.project.include_patterns)
        merged.project.exclude_patterns = _uniq(merged.project.exclude_patterns, extra.project.exclude_patterns)

        merged.routing.gateway_prefixes = _uniq(merged.routing.gateway_prefixes, extra.routing.gateway_prefixes)
        merged.routing.context_paths = _uniq(merged.routing.context_paths, extra.routing.context_paths)
        merged.routing.strip_suffixes = _uniq(merged.routing.strip_suffixes, extra.routing.strip_suffixes)

        merged.ui_extraction.field_config_files = _uniq(merged.ui_extraction.field_config_files, extra.ui_extraction.field_config_files)
        merged.ui_extraction.form_config_array_names = _uniq(merged.ui_extraction.form_config_array_names, extra.ui_extraction.form_config_array_names)
        merged.ui_extraction.dict_call_functions = _uniq(merged.ui_extraction.dict_call_functions, extra.ui_extraction.dict_call_functions)
        merged.ui_extraction.dict_code_arg_keys = _uniq(merged.ui_extraction.dict_code_arg_keys, extra.ui_extraction.dict_code_arg_keys)
        merged.ui_extraction.shell_component_tags = _uniq(merged.ui_extraction.shell_component_tags, extra.ui_extraction.shell_component_tags)
        merged.ui_extraction.component_barrel_globs = _uniq(merged.ui_extraction.component_barrel_globs, extra.ui_extraction.component_barrel_globs)

        merged.backend_slicing.xml_vendor_suffixes = _uniq(merged.backend_slicing.xml_vendor_suffixes, extra.backend_slicing.xml_vendor_suffixes)
        merged.backend_slicing.noise_methods = _uniq(merged.backend_slicing.noise_methods, extra.backend_slicing.noise_methods)
        if merged.backend_slicing.max_slice_nodes is None:
            merged.backend_slicing.max_slice_nodes = extra.backend_slicing.max_slice_nodes
        if merged.backend_slicing.max_prompt_slice_chars is None:
            merged.backend_slicing.max_prompt_slice_chars = extra.backend_slicing.max_prompt_slice_chars
        if merged.backend_slicing.max_single_snippet_chars is None:
            merged.backend_slicing.max_single_snippet_chars = extra.backend_slicing.max_single_snippet_chars

        merged.baseline.extra_guard_globs = _uniq(merged.baseline.extra_guard_globs, extra.baseline.extra_guard_globs)
        merged.baseline.extra_backend_config_globs = _uniq(merged.baseline.extra_backend_config_globs, extra.baseline.extra_backend_config_globs)
        merged.baseline.extra_redact_keys = _uniq(merged.baseline.extra_redact_keys, extra.baseline.extra_redact_keys)
        return merged

    @classmethod
    def discover_and_verify(
        cls,
        project_root: str,
        model_provider: Optional[IModelProvider] = None,
        client_dir: Optional[str] = None,
        framework: str = "vue",
        include_standalone: bool = False,
        write_path: Optional[str] = None,
    ) -> ProfileRunResult:
        # 1. 基线无配置体检
        before_report = AuditRunner.run(
            project_root=project_root,
            client_dir=client_dir,
            framework=framework,
            include_standalone=include_standalone,
        )

        # 2. 确定性启发式探测 + 可选 1 次受限 LLM 提炼
        candidate = cls._heuristic_detect(before_report.project_root, before_report.client_root)
        if model_provider is not None:
            try:
                sample_prompt = cls._collect_llm_samples(before_report.project_root, before_report.client_root, before_report)
                llm_obj = model_provider.generate_structured_json(
                    system_prompt=PROFILE_SYSTEM_PROMPT,
                    user_prompt=sample_prompt,
                    schema_model=ProjectDialectProfile,
                    reasoning_effort="none",
                )
                if isinstance(llm_obj, ProjectDialectProfile):
                    candidate = cls._merge_profiles(candidate, llm_obj)
            except Exception as e:
                print(f"[Profile] 提示: LLM 方言精炼失败，继续使用确定性启发式结果: {e}")

        # 3. 闭环本地 audit 自验（若候选方言为空，直接复用基线体检，避免无意义二次全仓扫描）
        if candidate.is_empty():
            after_report = before_report
        else:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_cfg = os.path.join(tmp, ".casebuilder.yml")
                save_project_profile(candidate, tmp_cfg)
                after_report = AuditRunner.run(
                    project_root=project_root,
                    client_dir=client_dir,
                    framework=framework,
                    include_standalone=include_standalone,
                    profile_path=tmp_cfg,
                )

        diff = compare_audit_reports(before_report, after_report)
        accepted = diff.passed
        written_path = None
        notes = diff.summary

        if accepted and write_path:
            written_path = save_project_profile(candidate, write_path)
        elif not accepted:
            notes = f"候选方言配置未通过零退化自验，已拒绝写入: {diff.summary}"

        return ProfileRunResult(
            profile=candidate,
            before_report=before_report,
            after_report=after_report,
            diff=diff,
            accepted=accepted,
            written_path=written_path,
            notes=notes,
        )
