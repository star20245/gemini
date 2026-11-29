import datetime
import difflib
import json
import logging
import os
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field, model_validator

from ..audit import AuditDiffReport, AuditReport, AuditRunner, RootCauseCluster, compare_audit_reports
from ..model.provider import IModelProvider
from .healer_toolkit import HealerToolkit
from .worktree_sandbox import WorktreeSandbox

logger = logging.getLogger(__name__)


HEALER_SYSTEM_PROMPT = """你是资深代码分析引擎维护专家（Offline SWE-Healer）。
你的任务是在隔离的 `git worktree` 沙箱中，针对 `audit_report.json` 中定位出的高影响缺陷集群，执行严格的 TDD 调试与修复流程。

【可用工具与精确入参 Schema（tool_args 字段名必须严格对齐）】
1. `read_target_sample`: 只读查看目标工程源码样本
   - `{"rel_path": "src/views/xxx/index.vue", "start_line": 1, "end_line": 160}`
2. `read_engine_file`: 只读查看沙箱内 `case_builder` 引擎源码（单次最多 260 行）
   - `{"rel_path": "case_builder/client/vue_adapter.py", "start_line": 1, "end_line": 220}`
3. `search_engine_code`: 在沙箱内按关键字搜索引擎 Python 代码
   - `{"keyword": "extract_network_calls", "path_prefix": "case_builder"}`
4. `add_repro_test`: 向 `case_builder/tests/test_evolved_cases.py` 追加最小复现单测并立即执行验证 Red（修改前必现 FAIL）
   - `{"test_method_name": "test_evolved_xxx", "test_method_code": "def test_evolved_xxx(self):\\n    ..."}`
   - 若复现单测在改引擎前就 PASS（空壳测试），系统会自动回滚该测试并中止同批后续修改，以便你重写。
5. `edit_engine_file`: 在沙箱内对白名单引擎文件执行唯一匹配的代码块替换
   - `{"rel_path": "case_builder/client/vue_adapter.py", "old_block": "唯一匹配的原文代码块", "new_block": "替换后的代码块"}`
6. `run_unit_tests`: 运行沙箱内单元测试（留空跑全量，或填模块路径如 `case_builder.tests.test_evolved_cases`）
   - `{"test_target": ""}`
7. `run_audit_benchmark`: 在沙箱代码上重跑目标仓同口径 `audit` + 黄金基准集回归对比
   - `{"include_golden": true}`

【批量调用与高效节奏（强烈推荐 4~6 轮内收敛）】
- 当 `action = "CALL_TOOL"` 时，你**应优先通过 `tool_calls` 数组单轮批量执行最多 4 个独立工具调用**（仍向后兼容单个 `tool_name`/`tool_args`）：
  - **Step 1**：批量读取样本文件（如 `index.vue` + 同目录 `custom.js`）+ `search_engine_code` 一次定位关键源码；
  - **Step 2**：`read_engine_file` 精读命中的引擎代码段；
  - **Step 3**：先独立调用 `add_repro_test` 写入最小复现单测并确认 Red（FAIL）；
  - **Step 4**：按序批量调用 `edit_engine_file` + `run_unit_tests` + `run_audit_benchmark` 完成修复与全套验证；
  - **Step 5**：输出 `action = "SUBMIT"`。

【必须遵守的工作流】
1. 先用 `read_target_sample` 查看目标工程触发盲区的源码，再用 `read_engine_file` / `search_engine_code` 定位引擎对应逻辑。
2. 在修改任何引擎源码之前，必须先调用 `add_repro_test` 追加一条最小复现单测并确认修改前 FAIL（门禁 1: Red-to-Green）。
3. 调用 `edit_engine_file` 实施最小化、通用、无硬编码的精准修复（`old_block` 必须唯一匹配）。
4. 调用 `run_unit_tests` 与 `run_audit_benchmark` 验证新单测转绿、全量单测零回归、目标仓指标改善且黄金仓零退化。
5. 全部通过后输出 `action = "SUBMIT"`。若确认无法安全修复，输出 `action = "ABORT"`。

【红线约束】
- 绝对禁止试图修改 `critic.py`、`anomaly_detector.py`、`healer*.py`、`audit/`、`golden_fixtures/` 或既有核心测试文件。
- 严禁在补丁或测试中引入 `subprocess`/`eval`/`exec`/`importlib`/网络调用。

【输出 JSON 格式】
{
  "action": "CALL_TOOL | SUBMIT | ABORT",
  "thought": "本轮诊断思路与下一步计划",
  "tool_calls": [
    {"tool_name": "read_target_sample", "tool_args": {"rel_path": "...", "start_line": 1, "end_line": 160}},
    {"tool_name": "search_engine_code", "tool_args": {"keyword": "...", "path_prefix": "case_builder"}}
  ],
  "tool_name": "单工具调用时可选",
  "tool_args": {},
  "root_cause_summary": "提交或中止时的根因总结"
}
"""


class ToolCallItem(BaseModel):
    tool_name: str = ""
    tool_args: Dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _coerce_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        if not out.get("tool_name"):
            out["tool_name"] = out.get("tool") or out.get("name") or ""
        if out.get("tool_args") is None:
            args_val = out.get("args") if out.get("args") is not None else out.get("arguments")
            out["tool_args"] = args_val if isinstance(args_val, dict) else {}
        if out.get("tool_name") is None:
            out["tool_name"] = ""
        return out


class HealerStepDecision(BaseModel):
    action: str = Field(description="CALL_TOOL | SUBMIT | ABORT")
    thought: str = Field(default="")
    tool_calls: List[ToolCallItem] = Field(default_factory=list)
    tool_name: str = Field(default="")
    tool_args: Dict[str, Any] = Field(default_factory=dict)
    root_cause_summary: str = Field(default="")

    @model_validator(mode="before")
    @classmethod
    def _coerce_nulls(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        for k in ("thought", "tool_name", "root_cause_summary"):
            if out.get(k) is None:
                out[k] = ""
        if out.get("tool_args") is None:
            out["tool_args"] = {}
        if out.get("tool_calls") is None:
            out["tool_calls"] = []
        return out


class HealClusterResult(BaseModel):
    cluster_id: str
    success: bool = False
    steps_used: int = 0
    repro_test_name: str = ""
    modified_files: List[str] = Field(default_factory=list)
    gate1_red_to_green: bool = False
    gate2_unittest_passed: bool = False
    gate3_golden_and_target_passed: bool = False
    target_diff: Optional[AuditDiffReport] = None
    golden_passed: bool = True
    bundle_dir: Optional[str] = None
    patch_path: Optional[str] = None
    report_path: Optional[str] = None
    stacked_on_clusters: List[str] = Field(default_factory=list)
    message: str = ""


class HealSessionResult(BaseModel):
    project_root: str
    clusters_attempted: int = 0
    clusters_healed: int = 0
    combined_patch_path: Optional[str] = None
    results: List[HealClusterResult] = Field(default_factory=list)


class OfflineHealer:
    """
    Phase C 离线沙箱 SWE-Agent 自愈引擎（case_builder heal）：
    - 消费 audit_report.json 中的 Top-K ENGINE_HEAL 根因集群；
    - 每个集群在独立 git worktree 内多轮调试，不污染主工作区；
    - 强制通过三层硬门禁（Red-to-Green + 全量 unittest + 目标改善&黄金仓零退化）才导出 PR Bundle。
    """

    def __init__(
        self,
        engine_repo_root: str,
        model_provider: IModelProvider,
        golden_dir: Optional[str] = None,
        max_steps_per_cluster: int = 10,
        output_dir: Optional[str] = None,
    ):
        self.engine_repo_root = os.path.abspath(engine_repo_root)
        self.model_provider = model_provider
        default_golden = os.path.join(self.engine_repo_root, "case_builder", "tests", "golden_fixtures")
        self.golden_dir = os.path.abspath(golden_dir) if golden_dir else (default_golden if os.path.isdir(default_golden) else None)
        self.max_steps_per_cluster = max(2, int(max_steps_per_cluster))
        self.output_dir = os.path.abspath(output_dir or os.path.join(self.engine_repo_root, "heal_reports"))

    def heal_from_audit(
        self,
        audit_report: AuditReport,
        top_k: int = 3,
        cluster_ids: Optional[List[str]] = None,
    ) -> HealSessionResult:
        if cluster_ids:
            wanted = set(cluster_ids)
            targets = [c for c in audit_report.clusters if c.cluster_id in wanted]
        else:
            targets = [c for c in audit_report.clusters if c.recommended_layer == "ENGINE_HEAL"][:max(1, top_k)]

        session = HealSessionResult(
            project_root=audit_report.project_root,
            clusters_attempted=len(targets),
        )
        stacked_files: Dict[str, str] = {}
        stacked_clusters: List[str] = []
        current_report = audit_report

        for cl in targets:
            if stacked_clusters:
                remaining_ids = {c.cluster_id for c in (current_report.clusters or [])}
                if cl.cluster_id not in remaining_ids:
                    session.results.append(HealClusterResult(
                        cluster_id=cl.cluster_id,
                        success=False,
                        stacked_on_clusters=list(stacked_clusters),
                        message="前置已叠加补丁已顺带消解该缺陷集群，自动跳过。",
                    ))
                    continue

            res, changed_contents, after_rep = self._heal_single_cluster_internal(
                current_report,
                cl,
                seed_files=stacked_files or None,
                stacked_on=list(stacked_clusters),
            )
            session.results.append(res)
            if res.success:
                stacked_files.update(changed_contents)
                stacked_clusters.append(cl.cluster_id)
                session.clusters_healed += 1
                if after_rep is not None:
                    current_report = after_rep

        if len(stacked_clusters) >= 2 and stacked_files:
            session.combined_patch_path = self._export_combined_patch(stacked_files, stacked_clusters)
        return session

    def _export_combined_patch(self, stacked_files: Dict[str, str], stacked_clusters: List[str]) -> str:
        """为一次 heal --top K 多集群成功修复生成无冲突的合并 unified diff"""
        os.makedirs(self.output_dir, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        out_path = os.path.join(self.output_dir, f"{ts}_session_combined.patch")
        chunks: List[str] = []
        for rel in sorted(stacked_files.keys()):
            norm = rel.replace("\\", "/").lstrip("./")
            orig_abs = os.path.join(self.engine_repo_root, norm.replace("/", os.sep))
            orig_lines: List[str] = []
            if os.path.isfile(orig_abs):
                with open(orig_abs, "r", encoding="utf-8", errors="ignore", newline="") as f:
                    orig_lines = f.read().splitlines(keepends=True)
            new_lines = stacked_files[rel].splitlines(keepends=True)
            udiff = "".join(difflib.unified_diff(
                orig_lines,
                new_lines,
                fromfile=f"a/{norm}",
                tofile=f"b/{norm}",
            ))
            if udiff:
                chunks.append(udiff)
        with open(out_path, "w", encoding="utf-8", newline="") as f:
            f.write("\n".join(chunks))
        return out_path

    def _dispatch_tool(self, toolkit: HealerToolkit, tool_name: str, args: Dict[str, Any], before_report: AuditReport) -> str:
        name = (tool_name or "").strip()
        if name == "read_target_sample":
            rel = args.get("rel_path") or args.get("file") or args.get("path") or ""
            return toolkit.read_target_sample(
                str(rel),
                int(args.get("start_line") or args.get("start") or 1),
                int(args.get("end_line") or args.get("end") or 160),
            )
        if name == "read_engine_file":
            rel = args.get("rel_path") or args.get("file") or args.get("path") or ""
            s_line = int(args.get("start_line") or args.get("start") or 1)
            raw_end = args.get("end_line") or args.get("end")
            e_line = int(raw_end) if raw_end is not None else (s_line + 220)
            return toolkit.read_engine_file(str(rel), s_line, e_line)
        if name == "search_engine_code":
            kw = args.get("keyword") or args.get("query") or ""
            pfx = args.get("path_prefix") or args.get("scope") or "case_builder"
            return toolkit.search_engine_code(str(kw), str(pfx))
        if name == "add_repro_test":
            tname = args.get("test_method_name") or args.get("name") or ""
            tcode = args.get("test_method_code") or args.get("code") or ""
            return toolkit.add_repro_test(str(tname), str(tcode))
        if name == "edit_engine_file":
            rel = args.get("rel_path") or args.get("file") or args.get("target_file") or ""
            old_b = args.get("old_block") or args.get("search_block") or args.get("old") or ""
            new_b = args.get("new_block") if "new_block" in args else (args.get("replace_block") if "replace_block" in args else args.get("new", ""))
            return toolkit.edit_engine_file(str(rel), str(old_b), str(new_b))
        if name == "run_unit_tests":
            return toolkit.run_unit_tests(str(args.get("test_target") or args.get("target") or ""))
        if name == "run_audit_benchmark":
            ok, payload = toolkit.run_audit_in_sandbox(include_golden=bool(args.get("include_golden", True)))
            if not ok:
                return f"[AUDIT_BENCHMARK ERROR] {payload.get('error', 'unknown')}"
            after_rep = AuditReport.model_validate(payload["target_report"])
            diff = compare_audit_reports(before_report, after_rep)
            return json.dumps({
                "target_diff_passed": diff.passed,
                "target_diff_summary": diff.summary,
                "target_improvements": diff.improvements,
                "target_regressions": [r.model_dump() for r in diff.regressions],
                "golden_passed": payload.get("golden_passed", True),
                "golden_details": {
                    k: {"passed": v.get("passed"), "summary": v.get("summary")}
                    for k, v in (payload.get("golden_details") or {}).items()
                },
            }, ensure_ascii=False, indent=2)
        return f"[ERROR] 未知工具名: {name}"

    def _run_three_hard_gates(
        self,
        toolkit: HealerToolkit,
        before_report: AuditReport,
        cluster: RootCauseCluster,
    ) -> Dict[str, Any]:
        """执行三层不可绕过的硬验收门禁"""
        gate_info: Dict[str, Any] = {
            "passed": False,
            "gate1": False,
            "gate2": False,
            "gate3": False,
            "golden_passed": True,
            "target_diff": None,
            "golden_details": {},
            "errors": [],
        }

        # 0. 终审裁判只读锁 & 变更半径
        ok_comp, err_comp = toolkit.verify_final_changed_files_compliance()
        if not ok_comp:
            gate_info["errors"].append(err_comp)
            return gate_info

        # 门禁 1: Red-to-Green（若未通过，短路跳过耗时的门禁 2/3，直接反馈模型重写复现单测）
        if not toolkit.repro_test_name or not toolkit.repro_test_red_verified:
            gate_info["errors"].append("门禁 1 失败: 缺少修改前确认 FAIL 的最小复现单测 (Red 未验证)")
            return gate_info
        rc1, out1 = toolkit._exec_unittest(
            f"case_builder.tests.test_evolved_cases.TestEvolvedCases.{toolkit.repro_test_name}"
        )
        if rc1 == 0:
            gate_info["gate1"] = True
        else:
            gate_info["errors"].append(f"门禁 1 失败: 新增复现单测 `{toolkit.repro_test_name}` 仍未通过:\n{out1[-800:]}")
            return gate_info

        # 门禁 2: 全量 unittest 零回归
        rc2, out2 = toolkit._exec_unittest("")
        if rc2 == 0:
            gate_info["gate2"] = True
        else:
            gate_info["errors"].append(f"门禁 2 失败: 全量单元测试存在失败/回归:\n{out2[-1000:]}")

        # 门禁 3: 目标仓严格改善 + 黄金基准仓零退化
        ok_aud, payload = toolkit.run_audit_in_sandbox(include_golden=True)
        if not ok_aud:
            gate_info["errors"].append(f"门禁 3 失败: 沙箱 audit 评测执行失败: {payload.get('error')}")
        else:
            after_rep = AuditReport.model_validate(payload["target_report"])
            gate_info["after_report"] = after_rep
            diff = compare_audit_reports(before_report, after_rep)
            gate_info["target_diff"] = diff
            golden_ok = bool(payload.get("golden_passed", True))
            gate_info["golden_passed"] = golden_ok
            gate_info["golden_details"] = payload.get("golden_details") or {}

            # 检查目标集群是否严格改善（影响面下降 >= 30% 或集群消失或至少 1 项正向指标改善）
            after_cl = next((c for c in after_rep.clusters if c.cluster_id == cluster.cluster_id), None)
            before_aff = max(1, cluster.affected_entries)
            after_aff = after_cl.affected_entries if after_cl else 0
            cluster_improved = (after_aff <= before_aff * 0.7) or (after_cl is None)
            has_positive = cluster_improved or len(diff.improvements) > 0

            if not diff.passed:
                gate_info["errors"].append(f"门禁 3 失败 (目标仓退化): {diff.summary}")
            elif not has_positive:
                gate_info["errors"].append(
                    f"门禁 3 失败: 目标集群 `{cluster.cluster_id}` 影响面未改善 ({before_aff} -> {after_aff}) 且无正向指标提升"
                )
            elif not golden_ok:
                failed_g = [k for k, v in gate_info["golden_details"].items() if not v.get("passed")]
                gate_info["errors"].append(f"门禁 3 失败 (黄金基准仓退化): {', '.join(failed_g)}")
            else:
                gate_info["gate3"] = True

        gate_info["passed"] = gate_info["gate1"] and gate_info["gate2"] and gate_info["gate3"]
        return gate_info

    def _export_pr_bundle(
        self,
        cluster: RootCauseCluster,
        sandbox: WorktreeSandbox,
        toolkit: HealerToolkit,
        gate_info: Dict[str, Any],
        root_cause_summary: str,
        stacked_on: Optional[List[str]] = None,
    ) -> Dict[str, str]:
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        safe_cid = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in cluster.cluster_id)[:48]
        bdir = os.path.join(self.output_dir, f"{ts}_{safe_cid}")
        os.makedirs(bdir, exist_ok=True)

        patch_text = sandbox.generate_unified_diff()
        patch_path = os.path.join(bdir, "fix.patch")
        with open(patch_path, "w", encoding="utf-8") as f:
            f.write(patch_text)

        diff_obj: Optional[AuditDiffReport] = gate_info.get("target_diff")
        diff_json_path = os.path.join(bdir, "audit_diff.json")
        with open(diff_json_path, "w", encoding="utf-8") as f:
            json.dump({
                "cluster_id": cluster.cluster_id,
                "repro_test_name": toolkit.repro_test_name,
                "modified_files": sandbox.get_changed_files(),
                "gate1_red_to_green": gate_info["gate1"],
                "gate2_unittest_passed": gate_info["gate2"],
                "gate3_golden_and_target_passed": gate_info["gate3"],
                "target_diff": diff_obj.model_dump() if diff_obj else None,
                "golden_details": gate_info.get("golden_details") or {},
            }, f, ensure_ascii=False, indent=2)

        changed_files = sandbox.get_changed_files()
        md_lines = [
            f"# 离线自愈修复审阅报告 (`{cluster.cluster_id}`)",
            "",
            f"- **生成时间**: {datetime.datetime.now().isoformat(timespec='seconds')}",
            f"- **来源探针**: `{cluster.probe_id}` | **严重级别**: `{cluster.severity}` | **影响入口**: {cluster.affected_entries}",
            f"- **复现回归单测**: `case_builder.tests.test_evolved_cases.TestEvolvedCases.{toolkit.repro_test_name}`",
            f"- **三层硬门禁状态**: Gate 1 (Red->Green) ✅ | Gate 2 (全量 Unittest) ✅ | Gate 3 (目标改善 & 黄金仓零退化) ✅",
            "",
            "## 1. 根因总结",
            root_cause_summary or cluster.summary,
            "",
            "## 2. 修改文件清单",
        ]
        for cf in changed_files:
            md_lines.append(f"- `{cf}`")
        md_lines.append("")
        md_lines.append("## 3. 目标仓库 Before / After 指标对比")
        if diff_obj:
            md_lines.append(f"> {diff_obj.summary}")
            md_lines.append("")
            md_lines.append("| 指标 | Before | After | Delta |")
            md_lines.append("| :--- | ---: | ---: | ---: |")
            for k, v in diff_obj.metric_deltas.items():
                md_lines.append(f"| `{k}` | {v.get('before')} | {v.get('after')} | {v.get('delta')} |")
        if gate_info.get("golden_details"):
            md_lines.append("")
            md_lines.append("## 4. 黄金基准集零退化核验")
            for gname, gval in gate_info["golden_details"].items():
                md_lines.append(f"- `{gname}`: {'PASS' if gval.get('passed') else 'FAIL'} ({gval.get('summary', '')})")
        md_lines.extend([
            "",
            "## 5. 人工审阅与合入命令",
        ])
        if stacked_on:
            md_lines.append(
                f"> ⚠️ **顺序叠加补丁提示**：本补丁（`fix.patch`）是在前置集群 `{', '.join(stacked_on)}` "
                f"已合入的基础上生成的增量修改，切勿直接对主干 `HEAD` 单独执行 `git apply`。"
                f"请直接使用本次会话输出的合并补丁 `*_session_combined.patch`，或按前置顺序依次应用各集群补丁。"
            )
        md_lines.extend([
            "```bash",
            f"git apply --check {patch_path}",
            f"git apply {patch_path}",
            "python -m unittest discover -s case_builder/tests -v",
            "```",
            "",
        ])
        report_path = os.path.join(bdir, "REPORT.md")
        with open(report_path, "w", encoding="utf-8") as f:
            f.write("\n".join(md_lines))

        return {"bundle_dir": bdir, "patch_path": patch_path, "report_path": report_path}

    def heal_single_cluster(self, before_report: AuditReport, cluster: RootCauseCluster) -> HealClusterResult:
        res, _changed, _after_rep = self._heal_single_cluster_internal(before_report, cluster)
        return res

    def _heal_single_cluster_internal(
        self,
        before_report: AuditReport,
        cluster: RootCauseCluster,
        seed_files: Optional[Dict[str, str]] = None,
        stacked_on: Optional[List[str]] = None,
    ) -> tuple:
        res = HealClusterResult(
            cluster_id=cluster.cluster_id,
            stacked_on_clusters=list(stacked_on or []),
        )

        with WorktreeSandbox(self.engine_repo_root, seed_files=seed_files) as sandbox:
            toolkit = HealerToolkit(
                sandbox=sandbox,
                target_project_root=before_report.project_root,
                target_client_root=before_report.client_root,
                golden_dir=self.golden_dir,
                audit_run_options=before_report.run_options,
            )

            sample_lines = [
                f"- {s.entry_title} ({s.route_path}) -> `{s.component_path}`: {s.detail}"
                for s in cluster.samples
            ]
            history_blocks: List[str] = [
                f"### 待修复缺陷集群\n"
                f"- Cluster ID: `{cluster.cluster_id}` ({cluster.probe_id}, {cluster.severity})\n"
                f"- 建议检查模块: {', '.join(cluster.suggested_targets)}\n"
                f"- 摘要: {cluster.summary}\n"
                f"- 代表样本:\n" + ("\n".join(sample_lines) if sample_lines else "  (无样本列表)")
            ]

            consecutive_parse_errors = 0
            for step in range(1, self.max_steps_per_cluster + 1):
                res.steps_used = step
                user_prompt = "\n\n".join(history_blocks) + f"\n\n当前步数: {step}/{self.max_steps_per_cluster}。请输出下一步决策 JSON。"
                try:
                    decision: HealerStepDecision = self.model_provider.generate_structured_json(
                        system_prompt=HEALER_SYSTEM_PROMPT,
                        user_prompt=user_prompt,
                        schema_model=HealerStepDecision,
                        reasoning_effort="none" if step <= 2 else "low",
                    )
                    consecutive_parse_errors = 0
                except Exception as exc:
                    consecutive_parse_errors += 1
                    logger.warning(
                        "[Healer %s Step %s/%s] 解析/调用异常 (%s/3): %s",
                        cluster.cluster_id,
                        step,
                        self.max_steps_per_cluster,
                        consecutive_parse_errors,
                        exc,
                    )
                    if consecutive_parse_errors >= 3 or step >= self.max_steps_per_cluster:
                        res.message = f"第 {step} 步模型调用/结构化解析失败: {exc}"
                        break
                    history_blocks.append(f"### Step {step} 输出格式错误\n{str(exc)[:600]}\n请严格输出符合 Schema 的合法 JSON。")
                    continue

                act = (decision.action or "").upper().strip()
                if act == "ABORT":
                    logger.info("[Healer %s Step %s/%s] action=ABORT", cluster.cluster_id, step, self.max_steps_per_cluster)
                    res.message = f"智能体主动中止: {decision.root_cause_summary or decision.thought}"
                    break

                if act == "CALL_TOOL":
                    calls_to_run: List[ToolCallItem] = []
                    if decision.tool_calls:
                        calls_to_run = [c for c in decision.tool_calls if c.tool_name][:4]
                    elif decision.tool_name:
                        calls_to_run = [ToolCallItem(tool_name=decision.tool_name, tool_args=decision.tool_args or {})]

                    if not calls_to_run:
                        logger.info("[Healer %s Step %s/%s] action=CALL_TOOL (空调用)", cluster.cluster_id, step, self.max_steps_per_cluster)
                        history_blocks.append(f"### Step {step} CALL_TOOL 缺少有效 tool_calls 或 tool_name，请补齐工具参数。")
                        continue

                    logger.info(
                        "[Healer %s Step %s/%s] action=CALL_TOOL tools=%s",
                        cluster.cluster_id,
                        step,
                        self.max_steps_per_cluster,
                        [c.tool_name for c in calls_to_run],
                    )
                    step_obs_parts: List[str] = [f"### Step {step} Thought: {decision.thought}"]
                    for idx, tc in enumerate(calls_to_run, 1):
                        obs = self._dispatch_tool(toolkit, tc.tool_name, tc.tool_args or {}, before_report)
                        step_obs_parts.append(f"#### Tool {idx}: `{tc.tool_name}`\n{obs[:3500]}")
                        # 安全短路：add_repro_test 未过 Red 校验或出错时，立即中止同批后续 edit_engine_file，防止未红先改
                        if tc.tool_name == "add_repro_test" and (obs.startswith("[RED_GATE_WARNING]") or obs.startswith("[ERROR]")):
                            if idx < len(calls_to_run):
                                step_obs_parts.append("#### [安全短路] 因复现单测未通过 Red 校验，已中止同批后续工具调用，请先重写复现单测。")
                            break
                    history_blocks.append("\n\n".join(step_obs_parts))
                    continue

                if act == "SUBMIT":
                    logger.info("[Healer %s Step %s/%s] action=SUBMIT", cluster.cluster_id, step, self.max_steps_per_cluster)
                    gate_info = self._run_three_hard_gates(toolkit, before_report, cluster)
                    res.gate1_red_to_green = gate_info["gate1"]
                    res.gate2_unittest_passed = gate_info["gate2"]
                    res.gate3_golden_and_target_passed = gate_info["gate3"]
                    res.target_diff = gate_info.get("target_diff")
                    res.golden_passed = gate_info.get("golden_passed", True)
                    res.repro_test_name = toolkit.repro_test_name or ""
                    res.modified_files = sandbox.get_changed_files()

                    if gate_info["passed"]:
                        bundle = self._export_pr_bundle(
                            cluster, sandbox, toolkit, gate_info, decision.root_cause_summary or decision.thought,
                            stacked_on=stacked_on,
                        )
                        changed_contents = sandbox.read_changed_file_contents()
                        res.success = True
                        res.bundle_dir = bundle["bundle_dir"]
                        res.patch_path = bundle["patch_path"]
                        res.report_path = bundle["report_path"]
                        res.message = f"三层硬门禁全部通过，审阅包已导出至 {bundle['bundle_dir']}"
                        return res, changed_contents, gate_info.get("after_report")

                    err_txt = "\n".join(f"- {e}" for e in gate_info["errors"])
                    logger.warning("SUBMIT 被三层门禁驳回: %s", "; ".join(gate_info["errors"][:2]))
                    history_blocks.append(
                        f"### Step {step} SUBMIT 被三层门禁驳回\n{err_txt}\n请根据上述精确诊断继续修复后再次提交。"
                    )
                    res.message = "三层门禁未通过: " + "; ".join(gate_info["errors"][:2])
                    continue

                history_blocks.append(f"### Step {step} 无效 action `{decision.action}`，仅支持 CALL_TOOL | SUBMIT | ABORT")

            if not res.success and not res.message:
                res.message = f"达到最大步数 ({self.max_steps_per_cluster}) 仍未通过全部门禁，已清理沙箱并放弃。"
            return res, {}, None
