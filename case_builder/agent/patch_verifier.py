import datetime
import json
import os
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

from pydantic import BaseModel, Field

from ..audit import AuditDiffReport, AuditReport, RootCauseCluster, compare_audit_reports
from ..utils import atomic_write_json, atomic_write_text
from .patch_policy import PatchPolicy
from .worktree_sandbox import WorktreeSandbox


class PatchVerificationResult(BaseModel):
    """三层硬门禁 + 裁判只读锁的统一验收结果（供 verify-patch 使用）"""
    passed: bool = False
    cluster_id: str = ""
    source: str = "workspace"  # "sandbox" | "workspace" | "patch"
    repro_tests: List[str] = Field(default_factory=list)
    modified_files: List[str] = Field(default_factory=list)
    changed_lines: int = 0
    gate0_compliance_passed: bool = False
    gate1_red_to_green: bool = False
    gate2_unittest_passed: bool = False
    gate3_golden_and_target_passed: bool = False
    target_diff: Optional[AuditDiffReport] = None
    golden_passed: bool = True
    golden_details: Dict[str, Any] = Field(default_factory=dict)
    errors: List[str] = Field(default_factory=list)
    bundle_dir: Optional[str] = None
    patch_path: Optional[str] = None
    report_path: Optional[str] = None
    summary: str = ""


def _is_noise_workspace_path(rel_path: str) -> bool:
    norm = (rel_path or "").replace("\\", "/").lstrip("./")
    if not norm:
        return True
    parts = norm.split("/")
    if "__pycache__" in parts or ".pytest_cache" in parts or norm.endswith(".pyc"):
        return True
    if parts[0] in ("heal_reports", "output_cases", ".codegraph"):
        return True
    return False


def _git_show_file(repo_root: str, base_ref: str, rel_path: str) -> str:
    norm = rel_path.replace("\\", "/").lstrip("./")
    proc = subprocess.run(
        ["git", "show", f"{base_ref}:{norm}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
        timeout=15,
    )
    return proc.stdout if proc.returncode == 0 else ""


def export_pr_bundle(
    output_dir: str,
    cluster: Optional[RootCauseCluster],
    sandbox: WorktreeSandbox,
    repro_tests: List[str],
    gate_info: Dict[str, Any],
    root_cause_summary: str = "",
    stacked_on: Optional[List[str]] = None,
) -> Dict[str, str]:
    """统一导出人工审阅 PR 包（fix.patch + audit_diff.json + REPORT.md）"""
    cid = cluster.cluster_id if cluster is not None else "VERIFY_PATCH"
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    safe_cid = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in cid)[:48]
    bdir = os.path.join(os.path.abspath(output_dir), f"{ts}_{safe_cid}")
    os.makedirs(bdir, exist_ok=True)

    patch_text = sandbox.generate_unified_diff()
    patch_path = os.path.join(bdir, "fix.patch")
    with open(patch_path, "w", encoding="utf-8") as f:
        f.write(patch_text)

    changed_files = sandbox.get_changed_files()
    diff_obj: Optional[AuditDiffReport] = gate_info.get("target_diff")
    diff_json_path = os.path.join(bdir, "audit_diff.json")
    with open(diff_json_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "cluster_id": cid,
                "repro_test_name": repro_tests[0] if repro_tests else "",
                "repro_tests": list(repro_tests),
                "modified_files": changed_files,
                "gate1_red_to_green": bool(gate_info.get("gate1")),
                "gate2_unittest_passed": bool(gate_info.get("gate2")),
                "gate3_golden_and_target_passed": bool(gate_info.get("gate3")),
                "target_diff": diff_obj.model_dump() if diff_obj else None,
                "golden_details": gate_info.get("golden_details") or {},
            },
            f,
            ensure_ascii=False,
            indent=2,
        )

    repro_display = (
        ", ".join(f"`case_builder.tests.test_evolved_cases.TestEvolvedCases.{t}`" for t in repro_tests)
        if repro_tests
        else "`-`"
    )
    md_lines = [
        f"# 离线自愈修复审阅报告 (`{cid}`)",
        "",
        f"- **生成时间**: {datetime.datetime.now().isoformat(timespec='seconds')}",
    ]
    if cluster is not None:
        md_lines.append(
            f"- **来源探针**: `{cluster.probe_id}` | **严重级别**: `{cluster.severity}` | **影响入口**: {cluster.affected_entries}"
        )
    md_lines.extend([
        f"- **复现回归单测**: {repro_display}",
        "- **三层硬门禁状态**: Gate 1 (Red->Green) ✅ | Gate 2 (全量 Unittest) ✅ | Gate 3 (目标改善 & 黄金仓零退化) ✅",
        "",
        "## 1. 根因总结",
        root_cause_summary or (cluster.summary if cluster is not None else "通过独立 verify-patch 三层硬门禁验收。"),
        "",
        "## 2. 修改文件清单",
    ])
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


def render_audit_repair_brief(
    report: AuditReport,
    audit_json_path: str = "audit_report.json",
    top_k: int = 3,
    cluster_ids: Optional[List[str]] = None,
) -> str:
    """
    面向任意外部编码智能体（Claude Code / Codex / Cursor / Antigravity）或人类工程师的结构化修复任务单：
    将 audit 报告的 Top-K ENGINE_HEAL 集群、样本路径、白名单红线与确定性验收命令 verify-patch 打包输出。
    """
    if cluster_ids:
        wanted = set(cluster_ids)
        targets = [c for c in report.clusters if c.cluster_id in wanted]
    else:
        targets = [c for c in report.clusters if c.recommended_layer == "ENGINE_HEAL"][:max(1, int(top_k))]

    m = report.metrics
    lines: List[str] = [
        "# 引擎盲区修复任务单（供编码智能体 / 工程师消费）",
        "",
        "## 1. 目标仓库与当前基线指标",
        f"- **目标工程**: `{report.project_root}`",
        f"- **前端目录**: `{report.client_root}`",
        f"- **体检报告**: `{audit_json_path}`",
        f"- **当前基线**: 入口 `{m.total_entries}` | 后端命中 `{m.matched_be_entries}` | 抽表入口 `{m.entries_with_tables}` (`{m.total_unique_tables}` 张表) | 字典码 `{m.unique_dict_codes}` | Controller 留存 `{m.controller_survival_rate:.0%}`",
        "",
        "## 2. 待修复 ENGINE_HEAL 根因集群",
    ]

    if not targets:
        lines.append("- 当前体检报告未发现需要修改引擎代码的 `ENGINE_HEAL` 根因集群。")
    else:
        for idx, cl in enumerate(targets, 1):
            lines.extend([
                f"### {idx}. `{cl.cluster_id}` ({cl.probe_id} | {cl.severity} | 影响 {cl.affected_entries} 个入口)",
                f"- **根因摘要**: {cl.summary}",
                f"- **建议检查模块**: {', '.join(f'`{t}`' for t in cl.suggested_targets) or '-'}",
                "- **代表样本**:",
            ])
            if cl.samples:
                for s in cl.samples:
                    lines.append(f"  - `{s.component_path}` ({s.entry_title} | `{s.route_path}`): {s.detail}")
            else:
                lines.append("  - (无样本明细)")
            lines.extend([
                "- **确定性验收命令（完成修改后必须执行并通过）**:",
                "  ```bash",
                f"  python run_builder.py verify-patch --audit {audit_json_path} --cluster {cl.cluster_id}",
                "  ```",
                "",
            ])

    allowed_list = list(PatchPolicy.ALLOWED_ENGINE_PREFIXES) + sorted(PatchPolicy.ALLOWED_ENGINE_EXACT)
    lines.extend([
        "## 3. 强制 TDD 流程与裁判只读红线",
        f"1. **先写最小复现单测**：在 `{PatchPolicy.EVOLVED_TEST_REL}` 的 `TestEvolvedCases` 中新增 `test_evolved_*` 方法；`verify-patch` 会自动在干净 `HEAD` 上单独验证该测试先 FAIL（Red），再打完整补丁验证 PASS（Green）。",
        f"2. **白名单与变更半径**：单次最多修改 `{PatchPolicy.MAX_ENGINE_FILES}` 个引擎文件、累计变更不超过 `{PatchPolicy.MAX_CHANGED_LINES}` 行；允许修改路径仅限：",
        "   - " + ", ".join(f"`{p}`" for p in allowed_list),
        "3. **绝对只读裁判红线**：严禁修改 `case_builder/audit/`、`case_builder/tests/golden_fixtures/`、`critic.py`、`semantic_verifier.py`、`anomaly_detector.py`、`patch_verifier.py`、`patch_policy.py`、`worktree_sandbox.py`、`loop.py`、`tool_registry.py` 及既有核心测试文件。",
        "4. **安全红线**：补丁与测试中禁止新增 `subprocess`、`eval`、`exec`、`importlib`、网络/危险文件系统调用。",
        "",
    ])
    return "\n".join(lines)


class PatchVerifier:
    """
    独立确定性验收裁判（运动员与裁判解耦）：
    作为 `code2req verify-patch` 独立校验任意外部编码智能体 / 人类 PR 的工作区改动或 .patch 文件。
    """

    @staticmethod
    def _exec_unittest(sandbox_root: str, test_target: str = "") -> Tuple[int, str]:
        target = (test_target or "").strip()
        if target and not re.match(r"^[A-Za-z0-9_.]+$", target):
            return 2, f"[ERROR] 非法 unittest 目标标识: {target}"
        cmd = (
            [sys.executable, "-m", "unittest", target, "-v"]
            if target
            else [sys.executable, "-m", "unittest", "discover", "-s", "case_builder/tests", "-v"]
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = sandbox_root
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["CODE2REQ_IN_HEALER_SANDBOX"] = "1"
        try:
            proc = subprocess.run(
                cmd,
                cwd=sandbox_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=90,
            )
            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            return proc.returncode, combined
        except subprocess.TimeoutExpired:
            return 124, "[ERROR] unittest 执行超时 (>90s)"
        except Exception as e:
            return 1, f"[ERROR] unittest 执行异常: {e}"

    @staticmethod
    def _run_audit_in_sandbox(
        sandbox_root: str,
        target_project_root: str,
        golden_dir: Optional[str],
        audit_run_options: Any = None,
        include_golden: bool = True,
    ) -> Tuple[bool, Dict[str, Any]]:
        script = (
            "import json, sys\n"
            "from case_builder.audit import AuditRunner, run_golden_suite\n"
            "target = sys.argv[1]\n"
            "gdir = sys.argv[2]\n"
            "opts = json.loads(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3] else {}\n"
            "rep = AuditRunner.run(\n"
            "    project_root=target,\n"
            "    client_dir=opts.get('client_dir'),\n"
            "    framework=opts.get('framework') or 'vue',\n"
            "    include_standalone=bool(opts.get('include_standalone', False)),\n"
            "    include_patterns=opts.get('include_patterns') or None,\n"
            "    exclude_patterns=opts.get('exclude_patterns') or None,\n"
            "    only_menu=bool(opts.get('only_menu', False)),\n"
            "    dict_file=opts.get('dict_file'),\n"
            "    context_file=opts.get('context_file'),\n"
            "    profile_path=opts.get('profile_path'),\n"
            ")\n"
            "out = {'target_report': rep.model_dump(), 'golden_passed': True, 'golden_details': {}}\n"
            "if gdir:\n"
            "    gp, gd = run_golden_suite(gdir)\n"
            "    out['golden_passed'] = gp\n"
            "    out['golden_details'] = gd\n"
            "print('__AUDIT_JSON_BEGIN__')\n"
            "print(json.dumps(out, ensure_ascii=False))\n"
        )
        gdir_arg = golden_dir if (include_golden and golden_dir and os.path.isdir(golden_dir)) else ""
        opts_payload = {}
        if audit_run_options is not None:
            opts_payload = (
                audit_run_options.model_dump()
                if hasattr(audit_run_options, "model_dump")
                else dict(audit_run_options)
            )
        opts_json = json.dumps(opts_payload, ensure_ascii=False)
        env = os.environ.copy()
        env["PYTHONPATH"] = sandbox_root
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["CODE2REQ_IN_HEALER_SANDBOX"] = "1"
        try:
            proc = subprocess.run(
                [sys.executable, "-c", script, target_project_root, gdir_arg, opts_json],
                cwd=sandbox_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if proc.returncode != 0:
                return False, {"error": f"sandbox audit exit={proc.returncode}: {(proc.stderr or proc.stdout)[-1200:]}"}
            marker = "__AUDIT_JSON_BEGIN__"
            stdout = proc.stdout or ""
            if marker not in stdout:
                return False, {"error": f"sandbox audit 未输出 JSON 标记: {stdout[-800:]}"}
            payload = json.loads(stdout.split(marker, 1)[1].strip())
            return True, payload
        except Exception as e:
            return False, {"error": str(e)}

    @classmethod
    def _evaluate_gate3(
        cls,
        sandbox_root: str,
        before_report: AuditReport,
        cluster: Optional[RootCauseCluster],
        golden_dir: Optional[str] = None,
        allow_no_target_improvement: bool = False,
    ) -> Tuple[bool, Optional[AuditReport], Optional[AuditDiffReport], bool, Dict[str, Any], List[str]]:
        errors: List[str] = []
        ok_aud, payload = cls._run_audit_in_sandbox(
            sandbox_root=sandbox_root,
            target_project_root=before_report.project_root,
            golden_dir=golden_dir,
            audit_run_options=before_report.run_options,
            include_golden=True,
        )
        if not ok_aud:
            errors.append(f"门禁 3 失败: 沙箱 audit 评测执行失败: {payload.get('error')}")
            return False, None, None, True, {}, errors

        after_rep = AuditReport.model_validate(payload["target_report"])
        diff = compare_audit_reports(before_report, after_rep)
        golden_ok = bool(payload.get("golden_passed", True))
        golden_details = payload.get("golden_details") or {}

        has_positive = len(diff.improvements) > 0
        cluster_msg = ""
        if cluster is not None:
            after_cl = next((c for c in after_rep.clusters if c.cluster_id == cluster.cluster_id), None)
            before_aff = max(1, cluster.affected_entries)
            after_aff = after_cl.affected_entries if after_cl else 0
            cluster_improved = (after_aff <= before_aff * 0.7) or (after_cl is None)
            has_positive = cluster_improved or has_positive
            cluster_msg = f"目标集群 `{cluster.cluster_id}` 影响面未改善 ({before_aff} -> {after_aff}) 且无正向指标提升"
        else:
            cluster_msg = "目标仓无任何正向指标提升"

        if not diff.passed:
            errors.append(f"门禁 3 失败 (目标仓退化): {diff.summary}")
            return False, after_rep, diff, golden_ok, golden_details, errors
        if not allow_no_target_improvement and not has_positive:
            errors.append(f"门禁 3 失败: {cluster_msg}")
            return False, after_rep, diff, golden_ok, golden_details, errors
        if not golden_ok:
            failed_g = [k for k, v in golden_details.items() if not v.get("passed")]
            errors.append(f"门禁 3 失败 (黄金基准仓退化): {', '.join(failed_g)}")
            return False, after_rep, diff, golden_ok, golden_details, errors

        return True, after_rep, diff, golden_ok, golden_details, []

    @staticmethod
    def _collect_workspace_changes(
        engine_repo_root: str,
        base_ref: str = "HEAD",
    ) -> Tuple[Dict[str, str], Dict[str, str], Optional[str]]:
        """从引擎仓库工作区收集相对 base_ref 的所有文件改动 (orig_map, new_map, error)"""
        r_check = subprocess.run(
            ["git", "rev-parse", "--verify", base_ref],
            cwd=engine_repo_root,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if r_check.returncode != 0:
            return {}, {}, f"目标引擎目录不是有效 Git 仓库或基线引用 `{base_ref}` 不存在"

        changed_paths: Set[str] = set()
        r_diff = subprocess.run(
            ["git", "diff", "--name-only", base_ref],
            cwd=engine_repo_root,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if r_diff.returncode == 0:
            for line in (r_diff.stdout or "").splitlines():
                p = line.strip().replace("\\", "/")
                if p and not _is_noise_workspace_path(p):
                    changed_paths.add(p)

        r_untracked = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard"],
            cwd=engine_repo_root,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if r_untracked.returncode == 0:
            for line in (r_untracked.stdout or "").splitlines():
                p = line.strip().replace("\\", "/")
                if p and not _is_noise_workspace_path(p):
                    changed_paths.add(p)

        orig_map: Dict[str, str] = {}
        new_map: Dict[str, str] = {}
        for rel in sorted(changed_paths):
            orig = _git_show_file(engine_repo_root, base_ref, rel)
            abs_p = os.path.join(engine_repo_root, rel.replace("/", os.sep))
            curr = ""
            if os.path.isfile(abs_p):
                with open(abs_p, "r", encoding="utf-8", errors="ignore") as f:
                    curr = f.read()
            if orig != curr:
                orig_map[rel] = orig
                new_map[rel] = curr
        return orig_map, new_map, None

    @staticmethod
    def _collect_patch_file_changes(
        engine_repo_root: str,
        patch_file: str,
        base_ref: str = "HEAD",
    ) -> Tuple[Dict[str, str], Dict[str, str], Optional[str]]:
        """在临时干净 worktree 中应用 .patch 文件并提取 (orig_map, new_map, error)，零污染主工作区"""
        abs_patch = os.path.abspath(patch_file)
        if not os.path.isfile(abs_patch):
            return {}, {}, f"补丁文件不存在: {patch_file}"

        with WorktreeSandbox(engine_repo_root, base_ref=base_ref) as tmp_sb:
            if not tmp_sb.sandbox_root:
                return {}, {}, "无法创建临时 worktree 沙箱"
            if not tmp_sb._use_git_worktree:
                return {}, {}, "--patch 模式需要有效的 Git 仓库环境以执行 git apply"

            chk = subprocess.run(
                ["git", "apply", "--check", abs_patch],
                cwd=tmp_sb.sandbox_root,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if chk.returncode != 0:
                return {}, {}, f"补丁无法干净应用到 `{base_ref}`: {(chk.stderr or chk.stdout).strip()[:600]}"

            app = subprocess.run(
                ["git", "apply", abs_patch],
                cwd=tmp_sb.sandbox_root,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if app.returncode != 0:
                return {}, {}, f"git apply 执行失败: {(app.stderr or app.stdout).strip()[:600]}"

            changed = tmp_sb.get_changed_files()
            orig_map: Dict[str, str] = {}
            new_map: Dict[str, str] = {}
            for rel in changed:
                if _is_noise_workspace_path(rel):
                    continue
                orig = _git_show_file(engine_repo_root, base_ref, rel)
                abs_p = os.path.join(tmp_sb.sandbox_root, rel.replace("/", os.sep))
                curr = ""
                if os.path.isfile(abs_p):
                    with open(abs_p, "r", encoding="utf-8", errors="ignore") as f:
                        curr = f.read()
                if orig != curr:
                    orig_map[rel] = orig
                    new_map[rel] = curr
            return orig_map, new_map, None

    @classmethod
    def verify_changes_map(
        cls,
        engine_repo_root: str,
        before_report: AuditReport,
        orig_map: Dict[str, str],
        new_map: Dict[str, str],
        cluster: Optional[RootCauseCluster] = None,
        base_ref: str = "HEAD",
        golden_dir: Optional[str] = None,
        source: str = "workspace",
        export_bundle: bool = False,
        output_dir: Optional[str] = None,
        root_cause_summary: str = "",
        allow_no_target_improvement: bool = False,
    ) -> PatchVerificationResult:
        """
        对任意候选改动映射 (orig_map -> new_map) 执行完整的四步隔离验收：
        Gate 0 (合规/裁判锁/行数/AST安全) -> Gate 1 (干净HEAD反演Red->完整补丁Green) -> Gate 2 (全量单测) -> Gate 3 (目标改善+黄金仓零退化)
        """
        repo_abs = os.path.abspath(engine_repo_root)
        default_golden = os.path.join(repo_abs, "case_builder", "tests", "golden_fixtures")
        eff_golden = os.path.abspath(golden_dir) if golden_dir else (default_golden if os.path.isdir(default_golden) else None)

        changed_files = sorted(new_map.keys())
        changed_lines = PatchPolicy.count_diff_lines(orig_map, new_map)
        res = PatchVerificationResult(
            cluster_id=cluster.cluster_id if cluster is not None else "",
            source=source,
            modified_files=changed_files,
            changed_lines=changed_lines,
        )

        # ── Gate 0: 静态合规、裁判只读锁、变更半径与 AST 安全审计（委托 PatchPolicy 统一核查）──
        ok_g0, err_g0, engine_files, added_tests = PatchPolicy.validate_changes_map(
            orig_map, new_map, require_repro_test=False
        )
        if not ok_g0:
            msg = f"门禁 0 失败: {err_g0}"
            res.errors.append(msg)
            res.summary = f"FAIL (Gate 0): {err_g0}"
            return res

        res.gate0_compliance_passed = True

        # 核验 test_evolved_cases.py 必须存在新增复现单测
        evolved_rel = PatchPolicy.EVOLVED_TEST_REL
        if evolved_rel not in new_map:
            msg = f"门禁 1 失败: 未在 `{evolved_rel}` 中新增最小复现单测，无法完成 Red-to-Green 验真"
            res.errors.append(msg)
            res.summary = f"FAIL (Gate 1): {msg}"
            return res

        res.repro_tests = added_tests
        if not added_tests:
            msg = f"门禁 1 失败: `{evolved_rel}` 未检测到新增 `test_*` 复现单测方法"
            res.errors.append(msg)
            res.summary = f"FAIL (Gate 1): {msg}"
            return res

        # ── Gate 1 / 2 / 3: 在隔离 WorktreeSandbox 内执行确定性 Red→Green 反演与全套验收 ──
        with WorktreeSandbox(repo_abs, base_ref=base_ref) as sandbox:
            if not sandbox.sandbox_root:
                res.errors.append("沙箱创建失败")
                res.summary = "FAIL: 沙箱创建失败"
                return res

            # 1a. RED 反演校验：仅写入测试文件，引擎保持干净 base_ref -> 每个新增复现单测必须 FAIL
            sandbox.snapshot_file_if_unseen(evolved_rel)
            test_abs = os.path.join(sandbox.sandbox_root, evolved_rel.replace("/", os.sep))
            os.makedirs(os.path.dirname(test_abs), exist_ok=True)
            with open(test_abs, "w", encoding="utf-8", newline="") as f:
                f.write(new_map[evolved_rel])

            for tname in added_tests:
                rc_red, out_red = cls._exec_unittest(
                    sandbox.sandbox_root,
                    f"case_builder.tests.test_evolved_cases.TestEvolvedCases.{tname}",
                )
                if rc_red == 0:
                    msg = (
                        f"门禁 1 失败 (Red 反演未通过): 复现单测 `{tname}` 在未应用引擎补丁前就已经 PASS，"
                        f"疑似空壳测试。\n{out_red[-600:]}"
                    )
                    res.errors.append(msg)
                    res.summary = f"FAIL (Gate 1 Red): `{tname}` 修改前已 PASS"
                    return res

            # 1b. GREEN 校验：再写入所有引擎修改文件 -> 每个新增复现单测必须 PASS
            for rel in engine_files:
                sandbox.snapshot_file_if_unseen(rel)
                target_abs = os.path.join(sandbox.sandbox_root, rel.replace("/", os.sep))
                os.makedirs(os.path.dirname(target_abs), exist_ok=True)
                with open(target_abs, "w", encoding="utf-8", newline="") as f:
                    f.write(new_map[rel])

            for tname in added_tests:
                rc_green, out_green = cls._exec_unittest(
                    sandbox.sandbox_root,
                    f"case_builder.tests.test_evolved_cases.TestEvolvedCases.{tname}",
                )
                if rc_green != 0:
                    msg = f"门禁 1 失败 (Green 未通过): 应用引擎补丁后复现单测 `{tname}` 仍 FAIL:\n{out_green[-800:]}"
                    res.errors.append(msg)
                    res.summary = f"FAIL (Gate 1 Green): `{tname}` 未通过"
                    return res

            res.gate1_red_to_green = True

            # 2. Gate 2: 全量 unittest 零回归
            rc2, out2 = cls._exec_unittest(sandbox.sandbox_root, "")
            if rc2 == 0:
                res.gate2_unittest_passed = True
            else:
                res.errors.append(f"门禁 2 失败: 全量单元测试存在失败/回归:\n{out2[-1000:]}")

            # 3. Gate 3: 目标仓严格改善 + 黄金基准仓零退化
            g3_ok, _after_rep, diff, golden_ok, golden_details, g3_errs = cls._evaluate_gate3(
                sandbox.sandbox_root,
                before_report,
                cluster,
                golden_dir=eff_golden,
                allow_no_target_improvement=allow_no_target_improvement,
            )
            res.gate3_golden_and_target_passed = g3_ok
            res.target_diff = diff
            res.golden_passed = golden_ok
            res.golden_details = golden_details
            res.errors.extend(g3_errs)

            res.passed = (
                res.gate0_compliance_passed
                and res.gate1_red_to_green
                and res.gate2_unittest_passed
                and res.gate3_golden_and_target_passed
            )

            if res.passed and export_bundle:
                bundle_root = output_dir or os.path.join(repo_abs, "heal_reports")
                bundle = export_pr_bundle(
                    output_dir=bundle_root,
                    cluster=cluster,
                    sandbox=sandbox,
                    repro_tests=added_tests,
                    gate_info={
                        "gate1": res.gate1_red_to_green,
                        "gate2": res.gate2_unittest_passed,
                        "gate3": res.gate3_golden_and_target_passed,
                        "target_diff": res.target_diff,
                        "golden_details": res.golden_details,
                    },
                    root_cause_summary=root_cause_summary,
                )
                res.bundle_dir = bundle["bundle_dir"]
                res.patch_path = bundle["patch_path"]
                res.report_path = bundle["report_path"]

            res.summary = (
                "PASS: Gate 0(合规/裁判锁) + Gate 1(Red->Green反演) + Gate 2(全量单测) + Gate 3(目标改善&黄金仓零退化) 全部通过"
                if res.passed
                else "FAIL: " + "; ".join(res.errors[:2])
            )
            return res

    @classmethod
    def verify_external_changes(
        cls,
        engine_repo_root: str,
        before_report: AuditReport,
        cluster_id: Optional[str] = None,
        patch_file: Optional[str] = None,
        base_ref: str = "HEAD",
        golden_dir: Optional[str] = None,
        export_bundle: bool = False,
        output_dir: Optional[str] = None,
        root_cause_summary: str = "",
        allow_no_target_improvement: bool = False,
    ) -> PatchVerificationResult:
        """独立命令 `code2req verify-patch` 的顶层入口"""
        repo_abs = os.path.abspath(engine_repo_root)
        target_cluster: Optional[RootCauseCluster] = None
        if cluster_id:
            target_cluster = next((c for c in before_report.clusters if c.cluster_id == cluster_id), None)
            if target_cluster is None:
                avail = ", ".join(c.cluster_id for c in before_report.clusters) or "(无集群)"
                return PatchVerificationResult(
                    cluster_id=cluster_id,
                    source="patch" if patch_file else "workspace",
                    errors=[f"在 audit 报告中未找到指定集群 `{cluster_id}`（可用集群: {avail}）"],
                    summary=f"FAIL: 未找到集群 `{cluster_id}`",
                )
        else:
            target_cluster = next(
                (c for c in before_report.clusters if c.recommended_layer == "ENGINE_HEAL"),
                None,
            )

        if patch_file:
            orig_map, new_map, err = cls._collect_patch_file_changes(repo_abs, patch_file, base_ref=base_ref)
            src = "patch"
        else:
            orig_map, new_map, err = cls._collect_workspace_changes(repo_abs, base_ref=base_ref)
            src = "workspace"

        if err:
            return PatchVerificationResult(
                cluster_id=target_cluster.cluster_id if target_cluster else (cluster_id or ""),
                source=src,
                errors=[err],
                summary=f"FAIL: {err}",
            )

        return cls.verify_changes_map(
            engine_repo_root=repo_abs,
            before_report=before_report,
            orig_map=orig_map,
            new_map=new_map,
            cluster=target_cluster,
            base_ref=base_ref,
            golden_dir=golden_dir,
            source=src,
            export_bundle=export_bundle,
            output_dir=output_dir,
            root_cause_summary=root_cause_summary,
            allow_no_target_improvement=allow_no_target_improvement,
        )
