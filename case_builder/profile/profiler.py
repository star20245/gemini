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
  "routing": { "gateway_prefixes": [], "context_paths": [], "strip_suffixes": [], "api_prefix_var_names": [], "ignore_unmatched_prefixes": [] },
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
4. 禁止将 Vue 内置 `<component>` 标签填入 `shell_component_tags`（引擎已内置支持 `<component :is=...>`）。
5. 严格区分 `gateway_prefixes`（剥离前缀后能命中本仓库后端 Controller 路由）与 `ignore_unmatched_prefixes`（如 `/common/` 等外部公共平台/工作流底座接口，不在本仓库后端实现）。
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
    def _heuristic_detect(
        project_root: str,
        client_root: str,
        before_report: Optional[AuditReport] = None,
        registered_routes: Optional[List[Dict[str, Any]]] = None,
    ) -> ProjectDialectProfile:
        """纯本地零 LLM 启发式方言探测，自动捕捉非常规字典函数、表单数组名、厂商 XML 后缀与外部底座路由前缀"""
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

        # 3. 识别外部公共底座/工作流未命中前缀（在大量页面出现，但本仓库后端既无该前缀路由、剥离第一段后也无对应路由）
        #    直接消费 AuditMetrics.unmatched_prefix_counts（不再依赖 INV01 < 50% 阈值，同时保留 inv01.summary 回退）
        ignore_prefix_hits = set()
        if before_report is not None and before_report.metrics.registered_routes >= 5:
            prefix_candidates: List[tuple] = []
            for pfx, page_cnt in (before_report.metrics.unmatched_prefix_counts or {}).items():
                clean_p = "/" + pfx.strip("/").rstrip("*").strip("/")
                if clean_p and clean_p != "/":
                    prefix_candidates.append((clean_p, int(page_cnt)))
            inv01 = next(
                (cl for cl in before_report.clusters if cl.cluster_id == "INV01_LOW_ROUTE_MATCH_RATE"),
                None,
            )
            if inv01:
                for pm in re.finditer(r"`(/[^`]+?)/\*`\s*\((\d+)页\)", inv01.summary or ""):
                    prefix_candidates.append((pm.group(1), int(pm.group(2))))

            if prefix_candidates:
                if registered_routes is None:
                    try:
                        from ..graph.graph_slicer import GraphSlicer
                        registered_routes = GraphSlicer(before_report.project_root, auto_index=False).get_all_routes()
                    except Exception:
                        registered_routes = []
                route_paths = {
                    "/" + (r.get("path") or "").strip().strip("/").lower()
                    for r in (registered_routes or [])
                    if (r.get("path") or "").strip()
                }
                for prefix_path, page_cnt in prefix_candidates:
                    if page_cnt < 10:
                        continue
                    segs = [s.lower() for s in prefix_path.strip("/").split("/") if s]
                    if not segs:
                        continue
                    seg1 = segs[0]
                    if seg1 in ("api", "v1", "v2", "{param}"):
                        continue
                    direct_hit = any(rp == f"/{seg1}" or rp.startswith(f"/{seg1}/") for rp in route_paths)
                    rest = "/" + "/".join(segs[1:]) if len(segs) > 1 else ""
                    stripped_hit = bool(rest) and any(rp == rest or rp.startswith(rest + "/") for rp in route_paths)
                    if not direct_hit and not stripped_hit:
                        ignore_prefix_hits.add(f"/{seg1}/")

        profile.ui_extraction.dict_call_functions = sorted(dict_fn_hits)[:10]
        profile.ui_extraction.form_config_array_names = sorted(arr_name_hits)[:10]
        profile.backend_slicing.xml_vendor_suffixes = sorted(xml_suffix_hits)[:8]
        profile.routing.ignore_unmatched_prefixes = sorted(ignore_prefix_hits)[:8]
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
                comp_dir = os.path.dirname(full)
                for cfg_name in ("custom.js", "custom.ts"):
                    cfg_p = os.path.join(comp_dir, cfg_name)
                    if os.path.isfile(cfg_p):
                        try:
                            with open(cfg_p, "r", encoding="utf-8", errors="ignore") as cf:
                                ctxt = cf.read(1500)
                            cfg_rel = os.path.relpath(cfg_p, client_root).replace("\\", "/")
                            parts.append(f"### 样本配置: {cfg_rel}\n```javascript\n{ctxt}\n```")
                        except Exception:
                            pass
                        break

        # 抽样代表性 API 模块文件 (优先 common.js 或 src/api 下的模块，最多 2 个)
        api_dir = os.path.join(client_root, "src", "api")
        if os.path.isdir(api_dir):
            api_candidates: List[str] = []
            for root, _dirs, files in os.walk(api_dir):
                for fn in sorted(files):
                    if fn.endswith((".js", ".ts")):
                        api_candidates.append(os.path.join(root, fn))
            api_candidates.sort(key=lambda p: (0 if os.path.basename(p).startswith("common.") else 1, len(p)))
            for ap in api_candidates[:2]:
                try:
                    with open(ap, "r", encoding="utf-8", errors="ignore") as af:
                        atxt = af.read(1500)
                    arel = os.path.relpath(ap, client_root).replace("\\", "/")
                    parts.append(f"### API 模块样本: {arel}\n```javascript\n{atxt}\n```")
                except Exception:
                    pass

        # 抽样后端 XML Mapper 文件名清单 (最多 15 份)
        if project_root and os.path.isdir(project_root):
            xml_names: List[str] = []
            ignore_dirs = {"node_modules", ".git", ".codegraph", "target", "build", "dist", "__pycache__"}
            for root, dirs, files in os.walk(project_root):
                dirs[:] = [d for d in dirs if d not in ignore_dirs and not d.startswith(".")]
                for fn in sorted(files):
                    if not fn.lower().endswith(".xml"):
                        continue
                    low = fn.lower()
                    if any(k in low for k in ("pom.xml", "logback", "log4j", "mybatis-config", "web.xml")):
                        continue
                    xml_names.append(os.path.relpath(os.path.join(root, fn), project_root).replace("\\", "/"))
                    if len(xml_names) >= 15:
                        break
                if len(xml_names) >= 15:
                    break
            if xml_names:
                parts.append("### 后端 XML Mapper 文件名清单\n" + "\n".join(f"- {x}" for x in xml_names))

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
        merged.routing.api_prefix_var_names = _uniq(merged.routing.api_prefix_var_names, extra.routing.api_prefix_var_names)
        merged.routing.ignore_unmatched_prefixes = _uniq(
            merged.routing.ignore_unmatched_prefixes, extra.routing.ignore_unmatched_prefixes
        )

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
        framework: Optional[str] = None,
        include_standalone: bool = False,
        include_patterns: Optional[List[str]] = None,
        exclude_patterns: Optional[List[str]] = None,
        write_path: Optional[str] = None,
    ) -> ProfileRunResult:
        # 1. 基线无配置体检
        before_report = AuditRunner.run(
            project_root=project_root,
            client_dir=client_dir,
            framework=framework,
            include_standalone=include_standalone,
            include_patterns=include_patterns,
            exclude_patterns=exclude_patterns,
        )

        # 2. 确定性启发式探测 + 可选 1 次受限 LLM 提炼
        candidate = cls._heuristic_detect(
            before_report.project_root,
            before_report.client_root,
            before_report=before_report,
        )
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
                    include_patterns=include_patterns,
                    exclude_patterns=exclude_patterns,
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
