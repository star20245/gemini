import os
import re
from typing import Dict, List, Optional, Set
from pydantic import BaseModel, Field

from ..model.entities import FeatureAsset
from ..client.base import NetworkCall
from ..graph.graph_slicer import BackendSlice


class CriticReport(BaseModel):
    """Critic 裁判门禁审查报告"""
    passed: bool = True
    issues: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    grounding_score: float = Field(default=1.0, description="实证锚点命中率 (0.0 ~ 1.0)")


class CriticValidator:
    """
    Critic 自检裁判
    负责在资产落盘前执行程序化实证核查:
    1. 锚点真实性核查 (cited files must exist in observed_files)
    2. 伪输入状态变量拦截 (禁止把 width=80 / show=true / loading=true 当成用户输入)
    3. 外部切片诚实性核查 (无本地后端源码时不得伪造 .java 行号锚点)
    4. 关键网络端点覆盖度核查
    """

    FILE_REF_REGEX = re.compile(r'([A-Za-z0-9_.-]+\.(?:java|kt|py|go|vue|js|ts|jsx|tsx|xml|sql|yml|yaml|json|md))')
    PSEUDO_INPUT_REGEX = re.compile(
        r'(?:将|把|设置|输入)\s*(?:变量|字段)?\s*(?:width|show|loading|visible|dialogVisible)\s*(?:设置为|设为|改为|=|为)\s*(?:80|79|81|true|false)',
        re.IGNORECASE
    )
    HALLUCINATED_ENUM_HINT_REGEX = re.compile(
        r'(?:如|例如|包括|可选值|枚举值|选项)\s*[：:]\s*[^，。；\n]{2,}'
    )
    GENERIC_ACTOR_HINTS = (
        "已登录用户", "登录用户", "匿名", "免登录", "访客", "所有用户", "普通用户",
        "权限管理动态配置", "访问权限", "系统", "定时任务", "后台任务", "调用方", "外部应用", "第三方"
    )

    @classmethod
    def verify(
        cls,
        asset: FeatureAsset,
        observed_files: Set[str],
        network_calls: List[NetworkCall],
        backend_slices: List[BackendSlice],
        require_test_cases: bool = True,
        unresolved_dict_codes: Optional[List[str]] = None,
        field_label_to_dict: Optional[Dict[str, str]] = None,
        expected_field_labels: Optional[List[str]] = None,
        expected_action_names: Optional[List[str]] = None,
        known_roles: Optional[List[str]] = None,
        source_corpus: str = ""
    ) -> CriticReport:
        issues: List[str] = []
        warnings: List[str] = []

        if not asset.business_rules:
            issues.append("未生成任何业务规则 (business_rules 为空)。")
        if require_test_cases and not asset.test_cases:
            issues.append("未生成任何测试用例 (test_cases 为空)。")

        observed_basenames = {os.path.basename(p).lower() for p in observed_files}
        observed_lower = {p.replace("\\", "/").lower() for p in observed_files}

        # 1. 锚点真实性核查
        total_file_anchors = 0
        grounded_anchors = 0
        for i, rule in enumerate(asset.business_rules, 1):
            rid = rule.rule_id or f"BR_{i:03d}"
            anchor = rule.code_anchor or ""
            refs = cls.FILE_REF_REGEX.findall(anchor)
            for fname in refs:
                total_file_anchors += 1
                fl = fname.lower()
                if fl in observed_basenames or any(obs.endswith("/" + fl) or obs == fl for obs in observed_lower):
                    grounded_anchors += 1
                else:
                    issues.append(
                        f"规则 {rid} 的 code_anchor 引用了未在本轮切片或工具读取中出现的源码文件 '{fname}'。"
                        f"请使用 search_code/codegraph_explore 查证该文件，或移除虚构文件锚点。"
                    )

        # 2. 伪输入状态变量拦截
        for i, tc in enumerate(asset.test_cases, 1):
            cid = tc.case_id or f"TC_{i:03d}"
            combined = f"{tc.title} {tc.input_and_steps}"
            if cls.PSEUDO_INPUT_REGEX.search(combined):
                issues.append(
                    f"测试用例 {cid} ('{tc.title}') 疑似将前端内部 UI/Loading 状态变量作为用户手动输入项，"
                    f"请改为真实的用户交互触发条件（如点击提交按钮后的禁用状态检查）。"
                )

        # 3. 外部依赖切片未标注契约推演检查 (同时认可内循环 I 通过工具实证读取到的本地后端源码)
        has_observed_backend = any(
            obs.endswith((".java", ".kt", ".py", ".go", ".cs"))
            for obs in observed_lower
        )
        has_any_local_backend = any(s.matched for s in backend_slices) or has_observed_backend
        if network_calls and not has_any_local_backend:
            for i, rule in enumerate(asset.business_rules, 1):
                if rule.tier == "BACKEND_SERVICE" and re.search(r'\.(?:java|kt):\d+', rule.code_anchor or ""):
                    issues.append(
                        f"规则 {rule.rule_id} 声称存在本地后端源码行号 ({rule.code_anchor})，但当前后端无本地源码匹配，请修正。"
                    )

        # 4. 关键写操作端点覆盖检查 (仅在需要测试用例时核查)
        if require_test_cases:
            full_text = (
                asset.api_endpoint + " "
                + " ".join(r.description + " " + r.code_anchor for r in asset.business_rules) + " "
                + " ".join(tc.title + " " + tc.input_and_steps + " " + tc.expected_db for tc in asset.test_cases)
            ).lower()

            missing_critical = []
            for c in network_calls:
                tail = c.path.strip("/").split("/")[-1].lower()
                stem = tail[:-3] if tail.endswith(".do") else tail
                if stem in ("save", "delete", "update", "dologin", "login"):
                    if stem not in full_text and c.path.lower() not in full_text:
                        missing_critical.append(f"{c.method} {c.path}")

            if missing_critical:
                warnings.append(f"以下关键变更/认证接口未在用例描述中显式体现: {', '.join(missing_critical)}")

        # 5. 未解析字典防幻觉告警：禁止对未提供快照的字典编码臆造具体枚举示例
        if unresolved_dict_codes:
            unresolved_upper = {c.strip().upper() for c in unresolved_dict_codes if c and c.strip()}
            label_map = {k.strip().lower(): v for k, v in (field_label_to_dict or {}).items()}
            for uc in asset.sub_use_cases:
                for ff in uc.form_fields:
                    dcode = (ff.dict_code or label_map.get((ff.label or "").strip().lower(), "")).strip()
                    if dcode and dcode.upper() in unresolved_upper:
                        if cls.HALLUCINATED_ENUM_HINT_REGEX.search(ff.business_rule or ""):
                            warnings.append(
                                f"字段 '{ff.label}' 关联未解析字典 '{dcode}'，但业务规则描述中疑似包含未经快照实证的示例枚举，请核查避免幻觉。"
                            )

        # 6. 静态要素召回率门禁 (Recall Gate)：检查静态已实证的关键表单字段与操作按钮是否被 SRS 遗漏
        if asset.sub_use_cases and (expected_field_labels or expected_action_names):
            srs_corpus = " ".join([
                asset.summary or "",
                " ".join(
                    " ".join([
                        uc.use_case_name,
                        uc.description,
                        uc.case_business_rules,
                        " ".join(ff.label + " " + ff.business_rule for ff in uc.form_fields),
                        " ".join(lc.label + " " + lc.display_rule for lc in uc.list_columns),
                        " ".join(fl.label + " " + fl.description for fl in uc.filters),
                        " ".join(pe.element + " " + pe.description for pe in uc.page_elements),
                        " ".join(bt.name + " " + bt.logic for bt in uc.buttons),
                        " ".join(st.system_behavior + " " + st.business_rule for st in uc.flow_steps),
                    ])
                    for uc in asset.sub_use_cases
                )
            ]).lower()

            if expected_field_labels:
                missing_fields = [
                    lbl for lbl in expected_field_labels
                    if lbl and lbl.strip().lower() not in srs_corpus
                ]
                if len(missing_fields) >= 2:
                    issues.append(
                        f"静态源码已实证存在以下关键字段，但生成的子用例规格中完全遗漏: {', '.join(missing_fields[:6])}。请补充至对应表单/列表说明。"
                    )
                elif len(missing_fields) == 1:
                    warnings.append(f"静态源码关键字段 '{missing_fields[0]}' 未在子用例规格中显式提及。")

            if expected_action_names:
                missing_actions = [
                    act for act in expected_action_names
                    if act and act.strip().lower() not in srs_corpus
                ]
                if missing_actions:
                    warnings.append(
                        f"静态源码已识别以下操作按钮，但未在子用例按钮/流程说明中显式体现: {', '.join(missing_actions[:6])}"
                    )

        # 7. 参与者角色反向实证核查：未提供角色绑定快照时，凡既非通用兜底措辞、又未在源码语料中出现的具体角色称谓均告警
        if asset.sub_use_cases and not known_roles:
            corpus_lower = (source_corpus or "").lower()
            flagged_actors: List[str] = []
            for uc in asset.sub_use_cases:
                raw_actors = (uc.actors or "").strip()
                if not raw_actors or raw_actors in ("-", "无", "用户"):
                    continue
                if any(h in raw_actors for h in cls.GENERIC_ACTOR_HINTS):
                    continue
                for part in re.split(r"[、,，;；/]+", raw_actors):
                    token = re.sub(r"[（(][^）)]*[）)]", "", part).strip()
                    if not token or len(token) < 2 or token in ("用户", "操作人", "前端", "后端"):
                        continue
                    if any(h in token for h in cls.GENERIC_ACTOR_HINTS):
                        continue
                    # 含显式权限/角色码 (如 ROLE_ADMIN / sys:user:edit) 放行
                    if re.search(r"[A-Za-z0-9_]+[:_][A-Za-z0-9_]+", token):
                        continue
                    # 若该角色称谓在当前源码语料中真实存在则放行
                    if corpus_lower and token.lower() in corpus_lower:
                        continue
                    if token not in flagged_actors:
                        flagged_actors.append(token)
            if flagged_actors:
                warnings.append(
                    f"当前未提供角色-菜单绑定快照，且源码中未出现以下具体岗位称谓: "
                    f"{', '.join(flagged_actors[:6])}；建议改写为“具备该菜单访问权限的已登录用户（具体角色由权限管理动态配置）”。"
                )

        score = 1.0
        if total_file_anchors > 0:
            score = round(grounded_anchors / total_file_anchors, 2)
        if issues:
            score = round(max(0.0, score - 0.15 * len(issues)), 2)

        return CriticReport(
            passed=(len(issues) == 0),
            issues=issues,
            warnings=warnings,
            grounding_score=score
        )
