import json
from typing import List, Dict, Any, Tuple, Optional

from ..model.provider import IModelProvider
from ..model.entities import FeatureAsset
from ..client.base import ClientEntry, NetworkCall
from ..graph.graph_slicer import BackendSlice
from .toolkit import IInvestigationToolkit
from .anomaly_detector import AnomalySignal
from .critic import CriticValidator, CriticReport


AGENTIC_SYSTEM_PROMPT = """你是一个具备自主源码调查能力的资深全栈架构与测试专家（Agent-as-Investigator）。
你的任务是基于已提供的代码切片与显性规则，推理端到端业务规则并生成高保真测试用例。

【Allow-Ask 自主调查协议】
你可以按需采取两种输出状态之一（必须严格输出合法 JSON，不要附带额外解释）：

1. **当上下文存在盲区、关键方法/SQL被截断、或存在间接调用（如 store.dispatch、未知封装 API）时**：
   输出 `NEED_CONTEXT`，通过只读工具主动取证：
   {
     "status": "NEED_CONTEXT",
     "reasoning": "简要说明缺什么上下文以及为什么要查",
     "requests": [
       {"tool": "codegraph_explore", "query": "符号名或路径关键字"},
       {"tool": "read_code_lines", "file_path": "相对路径", "start": 1, "end": 120},
       {"tool": "search_code", "keyword": "关键字", "scope": "all | client | backend"}
     ]
   }

2. **当证据充足时，直接输出最终资产 `READY`**：
   {
     "status": "READY",
     "feature_name": "功能名称",
     "menu_path": "菜单路径",
     "api_endpoint": "请求方法与路径",
     "summary": "功能核心逻辑概述",
     "business_rules": [
       {
         "rule_id": "BR_001",
         "rule_type": "VALIDATION | PERMISSION | STATE_MACHINE | EXCEPTION",
         "tier": "CLIENT_UI | BACKEND_SERVICE",
         "code_anchor": "真实存在的文件名:行号或符号名",
         "description": "详细业务规则描述"
       }
     ],
     "test_cases": [
       {
         "case_id": "TC_001",
         "type": "POSITIVE | NEGATIVE | BOUNDARY | SECURITY",
         "title": "用例标题",
         "pre_condition": "前置条件",
         "input_and_steps": "操作步骤与输入数据",
         "expected_ui": "前端界面预期表现",
         "expected_db": "后端/状态/数据库预期表现"
       }
     ]
   }

【严格实证与质量要求】
- **严禁伪造代码锚点**：`code_anchor` 中出现的文件名必须真实存在于本轮已展示或工具读取过的文件中；无本地后端源码的外部依赖接口，请注明“【契约推演】”且不要编造 `.java:行号`。
- **严禁把内部 UI/Loading 状态变量（如 width==80、show、loading）当成用户输入项**。
- 提炼 5~10 条核心规则和 6~10 条高价值用例（覆盖 POSITIVE / NEGATIVE / BOUNDARY / SECURITY）。
"""


class AgenticInvestigator:
    """
    内循环 I 引擎：运行期按需补全 + Critic 自检闭环
    利用单模型双模态切换 (reasoning_effort="none" 用于快速调查决策，默认深度思考用于最终规则推理)
    """

    def __init__(self, model_provider: IModelProvider, max_steps: int = 4):
        self.model_provider = model_provider
        self.max_steps = max(1, max_steps)

    def investigate_and_build(
        self,
        base_user_prompt: str,
        entry: ClientEntry,
        toolkit: IInvestigationToolkit,
        anomalies: List[AnomalySignal],
        network_calls: List[NetworkCall],
        backend_slices: List[BackendSlice]
    ) -> Tuple[FeatureAsset, CriticReport]:
        evidence_blocks: List[str] = []
        tool_history: List[str] = []
        seen_calls = set()

        if anomalies:
            anomaly_lines = [f"- [{a.code}] ({a.severity}) {a.message}" for a in anomalies]
            evidence_blocks.append(
                "### [系统异常探测器提示]\n"
                + "\n".join(anomaly_lines)
                + "\n建议优先使用 `codegraph_explore` / `search_code` / `read_code_lines` 补全缺失链路。"
            )

        last_asset: Optional[FeatureAsset] = None
        last_critic = CriticReport(passed=False, issues=["未执行校验"])

        for step in range(1, self.max_steps + 1):
            is_final_step = (step == self.max_steps)

            # 单模型双模态策略:
            # - 若有明确异常信号且第 1 步尚未补充证据，先用 reasoning_effort="none" 快速决定查什么工具
            # - 若是最后一步或常规快路径直出，关闭 reasoning_effort="none" 以启用完整深度思考
            use_fast_mode = (step == 1 and len(anomalies) > 0 and any(a.severity == "HIGH" for a in anomalies) and not is_final_step)
            effort = "none" if use_fast_mode else None

            turn_prompt = base_user_prompt
            if evidence_blocks:
                turn_prompt += "\n\n【四、智能体内循环调查补充证据与反馈】\n" + "\n\n".join(evidence_blocks)

            if is_final_step:
                turn_prompt += "\n\n【重要指令】已达最大调查轮次，本轮必须直接输出 `\"status\": \"READY\"` 的完整业务规则与测试用例 JSON，不得再请求 NEED_CONTEXT。"
            elif use_fast_mode:
                turn_prompt += "\n\n【快速调查提示】检测到静态提取存在高优先级盲区，请先用 `NEED_CONTEXT` 请求必要的工具查证以补全接口或规则。"

            resp_dict = self.model_provider.complete_json(
                AGENTIC_SYSTEM_PROMPT,
                turn_prompt,
                reasoning_effort=effort
            )

            status = str(resp_dict.get("status", "READY")).upper()

            if status == "NEED_CONTEXT" and not is_final_step:
                reqs = resp_dict.get("requests") or []
                reasoning = resp_dict.get("reasoning", "")
                print(f"    [AgenticLoop 第 {step}/{self.max_steps} 轮] 主动请求补查: {reasoning[:80]}...")
                new_evidence = []
                for req in reqs[:3]:
                    if not isinstance(req, dict):
                        continue
                    tname = str(req.get("tool", "")).strip()
                    call_sig = json.dumps(req, sort_keys=True, ensure_ascii=False)
                    if call_sig in seen_calls:
                        new_evidence.append(f"[重复调用已跳过] {tname}")
                        continue
                    seen_calls.add(call_sig)
                    tool_history.append(f"Step{step}:{tname}({req})")

                    res_text = self._execute_tool(toolkit, tname, req)
                    if len(res_text) > 2000:
                        res_text = res_text[:2000] + "\n... (工具输出过长已截断)"
                    new_evidence.append(f"#### 工具返回: `{tname}`\n```\n{res_text}\n```")

                if not new_evidence:
                    evidence_blocks.append("工具调用为空或参数重复，请直接依据现有全部证据输出 `status='READY'`。")
                else:
                    evidence_blocks.extend(new_evidence)
                continue

            # 解析 READY 资产并过 Critic 门禁
            asset_payload = {k: v for k, v in resp_dict.items() if k != "status"}
            last_asset = FeatureAsset.model_validate(asset_payload)

            last_critic = CriticValidator.verify(
                asset=last_asset,
                observed_files=toolkit.get_observed_files(),
                network_calls=network_calls,
                backend_slices=backend_slices
            )

            if last_critic.passed or is_final_step:
                last_asset.agent_metadata = {
                    "steps_taken": step,
                    "tool_calls": tool_history,
                    "anomalies_detected": [a.model_dump() for a in anomalies],
                    "critic_passed": last_critic.passed,
                    "grounding_score": last_critic.grounding_score,
                    "critic_issues": last_critic.issues,
                    "critic_warnings": last_critic.warnings
                }
                return last_asset, last_critic

            # Critic 驳回，将具体问题喂回下一轮重写或补充查证
            print(f"    [Critic 驳回 第 {step}/{self.max_steps} 轮] 发现 {len(last_critic.issues)} 个问题，正在要求修正...")
            feedback = "### [Critic 裁判驳回意见 - 请立即修正以下问题]\n" + "\n".join(
                f"- {iss}" for iss in last_critic.issues
            )
            evidence_blocks.append(feedback)

        # 兜底返回
        assert last_asset is not None
        last_asset.agent_metadata = {
            "steps_taken": self.max_steps,
            "tool_calls": tool_history,
            "anomalies_detected": [a.model_dump() for a in anomalies],
            "critic_passed": last_critic.passed,
            "grounding_score": last_critic.grounding_score,
            "critic_issues": last_critic.issues,
            "critic_warnings": last_critic.warnings
        }
        return last_asset, last_critic

    @staticmethod
    def _execute_tool(toolkit: IInvestigationToolkit, tool_name: str, args: Dict[str, Any]) -> str:
        if tool_name == "codegraph_explore":
            return toolkit.codegraph_explore(str(args.get("query", "")))
        if tool_name == "read_code_lines":
            return toolkit.read_code_lines(
                file_path=str(args.get("file_path") or args.get("file", "")),
                start=int(args.get("start", 1)),
                end=int(args.get("end", 120))
            )
        if tool_name == "search_code":
            return toolkit.search_code(
                keyword=str(args.get("keyword", "")),
                scope=str(args.get("scope", "all"))
            )
        return f"[未知工具: {tool_name}]"
