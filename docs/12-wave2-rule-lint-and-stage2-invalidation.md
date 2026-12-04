# 第二波方案：规则对齐静态 Lint、子句缺口反馈与投机 Stage 2 失效重跑

> 目标基线：`star20245/gemini` 主干（截至第一波全量实测提交 `c0cd0b5e`，2026-12-04）  
> 前置成果：第一波已在 62 页全量实测中达成 **61/62 最终通过**、**48/62 Critic 首过**、**0.975 实证率均值**、**整轮语义复验跳过 0 次**，12 页定向与全量同批实证率均值达 **0.971 / 0.965**，但 12 页 Critic 首过为 **9/12**（距 `>= 10/12` 差 1 页），且仍存在修正轮反馈粒度与投机 Stage 2 脏数据重跑隐患。

---

## 一、第一波实测基线与第二波切入点

### 1.1 第一波（`c0cd0b5e`）达标与遗留项
- **已达标项**：
  - 62 页全量最终通过 `61/62`（唯一未交付“知识图谱卡片列表”因 `finally` 缓存失效逻辑与规则描述矛盾被语义 Critic 驳回，草稿已保留）；
  - 按页实证率均值从 ~0.74 跃升至 `0.975`（62 页）与 `0.971`（12 页定向），整轮复验跳过 `0` 次；
  - 12 页平均单页耗时 `104.23s`（定向）/ `81.83s`（全量同批），满足 `<= 120s` 目标。
- **需第二波继续收口的切入点**：
  1. **12 页首过差 1 页（9/12 vs 目标 `>= 10/12`）**：在首轮草稿阶段，若规则存在“全局/全量泛化断言单锚点”、“多子句规则单锚点”、“前端交互规则缺少模板绑定行”或“常量/状态定义与逻辑行分离”等结构性瑕疵，目前缺乏零模型成本的确定性 Lint 统计与修正轮合并注入。
  2. **驳回反馈粒度不够精准**：Tier-2 盲审出现 `UNVERIFIABLE` 时，尚缺少按子句拆解出的未证实片段（`unsupported_clauses`），且 `build_gate_res()` 仅拼接 `rep.issues` 而未附带 `rule_lint` 告警与子句级缺口说明，导致进入修正轮时模型需自行猜测缺失细节。
  3. **投机并行 Stage 2 与增量 Patch 一致性**：`split_stage2_parallel=True` 下，若 Stage 1 在投机 Stage 2 触发后又经历了 `PATCH` 规则变更（或 `remove_rule_ids` 删除了旧规则），当前仅以 `post_speculative_patched` 控制是否覆盖 `critic`，尚未强制清空过期 `speculative_s2_res` / `asset.test_cases` 并基于最终修订资产重新生成/复验 Stage 2 用例。

---

## 二、第二波总体设计

```mermaid
flowchart LR
    A["Stage 1 规则草稿"] --> B["rule_lint 确定性对齐检查（0 次 LLM）"]
    B --> C["写入 agent_metadata.rule_lint 与 WARNING 提示"]
    C --> D["Tier-1 锚点门禁 + Tier-2 盲审（含 unsupported_clauses）"]
    D -->|驳回| E["精准反馈：issues + rule_lint 告警 + 子句缺口"]
    E --> F["局部补丁 PATCH 修正"]
    F -->|变更了规则或删除规则| G["作废投机 Stage 2 缓存，重跑 Stage 2 用例"]
    D -->|通过| H["交付 SRS 与同步后的 TestCases"]
```

设计原则延续第一波：
- **零额外无意义调用**：`rule_lint` 纯确定性正则与结构分析，不增加模型调用；仅当规则发生实质变更/删除且投机 Stage 2 已过期时才触发重跑 Stage 2。
- **先告警、后定向收口**：`rule_lint` 四类检查项默认以 `WARNING` 级别记录，不盲目阻断首过，在进入修正轮或写入元数据时提供可量化归因指标。

---

## 三、第二波详细改动规格

### 3.1 新增 `case_builder/agent/rule_lint.py`：确定性规则–锚点对齐检查

在 `CriticValidator` Tier-1 校验阶段调用，对 `asset.business_rules` 执行四类确定性检查，返回结构化统计结果与 `CriticFinding(severity="WARNING", blocks_memory=False)`：

| 检查项编码 | 触发条件 | 告警级别 | 治理目的 |
| :--- | :--- | :--- | :--- |
| `RULE_LINT_GLOBAL_CLAIM` | 规则描述包含“所有/全部/统一/均/任何”等全量泛化词，且解析出的锚点段数 `<= 1`（排除明确标注“【契约推演】”） | `WARNING` | 防止以偏概全、单点锚点撑全局断言 |
| `RULE_LINT_COMPOUND_SINGLE_ANCHOR` | 规则描述包含 `>= 3` 个分号/句号/中文句号分隔子句，且锚点段数 `<= 1` | `WARNING` | 促使多行为规则拆分为原子规则或补齐多段锚点 |
| `RULE_LINT_MISSING_CONST_DEF` | 规则描述含具体数字，且锚点关联源码中出现全大写常量名（如 `MAX_RETRY`、`PAGE_SIZE`），但锚点行区间未覆盖该常量的定义行 | `WARNING` | 消除常量定义与业务规则分离导致的语义盲区 |
| `RULE_LINT_UI_MISSING_TEMPLATE` | `tier == "CLIENT_UI"` 且描述含“置灰/禁用/不可点/默认/显示/隐藏”，但锚点仅落在 `.vue` `<script>` 区或未覆盖 `<template>` 绑定行 | `WARNING` | 补齐前端组件模板绑定与交互状态依据 |

输出与埋点：
- 在 `asset.agent_metadata["rule_lint"]` 记录各类告警计数与命中规则 `rule_id` 列表，便于 12 页 / 62 页对比追踪。

### 3.2 增强 `case_builder/agent/semantic_verifier.py`：盲审输出子句级缺口（`unsupported_clauses`）

1. **`RuleSemanticVerdict` 扩展**：
   - 增加可选字段 `unsupported_clauses: List[str] = Field(default_factory=list, description="当 verdict 为 UNVERIFIABLE 时，列出当前切片中未被证实或缺少源码依据的具体子句/断言")`；
   - 在 `SEMANTIC_VERIFIER_SYSTEM_PROMPT` 中明确要求：仅当 `verdict == "UNVERIFIABLE"` 时填写 `unsupported_clauses`，`SUPPORTED` / `CONTRADICTED` 须保持为空列表，避免冗余 Token 占用。
2. **`SemanticVerificationResult` 与 `_evaluate()` 汇总**：
   - 收集各条 `UNVERIFIABLE` 规则对应的 `unsupported_clauses`（如 `unverifiable_clauses: Dict[str, List[str]]`），在 `CriticFinding` 消息中附带具体未证实子句，方便下游与修正轮精准消费。

### 3.3 增强 `case_builder/agent/investigator.py`：修正轮反馈合并与投机 Stage 2 失效重跑

1. **驳回反馈合并（`build_gate_res`）**：
   - 当 `not rep.passed` 进入修正轮时，除 `rep.issues` 与 `contradicted_excerpts` 外，把本轮 `rule_lint` 告警及 `UNVERIFIABLE` 条目的 `unsupported_clauses` 一并整理进反馈提示，引导模型在同一次 `FeaturePatchOutput` 补丁中顺带拆解复合规则、补齐锚点或删改未证实子句。
2. **投机 Stage 2 失效检测与重跑（`_run_investigation` / `_arun_investigation` / `_finalize`）**：
   - 记录投机 Stage 2 触发时的规则集签名（如 `tuple((r.rule_id, r.description, r.code_anchor) for r in asset.business_rules)`）；
   - 当后续 `patch_merger` 应用了规则增删改（`changed_rule_ids` 非空或 `remove_rule_ids` 非空）且与投机 Stage 2 快照不一致时：
     - 作废 `state["speculative_s2_res"]` 与 `state["speculative_s2_shared"]`，并将 `asset.test_cases = []`；
     - 在 Stage 1 修正收敛后，若 `critic.passed` 且 `critic.memory_safe`，自动基于最新修订后的 `asset` 重跑 Stage 2 测试用例生成与校验，确保需求规则与测试用例严格同步。

---

## 四、验收标准与执行计划

| 指标 | 第一波实测（`c0cd0b5e`） | 第二波目标 |
| :--- | ---: | ---: |
| 12 页 Critic 首过率 | 9/12 | **>= 10/12** |
| 12 页最终通过率 | 12/12 | **12/12** |
| 12 页实证率均值 | 0.971（定向）/ 0.965（全量同批） | **>= 0.95** |
| 12 页平均单页耗时 | 104.23s（定向）/ 81.83s（全量同批） | **<= 115s** |
| 62 页全量最终通过率 | 61/62 | **>= 61/62** |
| 62 页整轮语义复验跳过 | 0 次 | **0 次** |
| 规则修改后用例过期/孤儿引用数 | 未显式校验 | **0 条** |

实施步骤：
1. 新增 `case_builder/agent/rule_lint.py` 并在 `critic.py` 接入；
2. 扩展 `semantic_verifier.py` 的 `unsupported_clauses` 字段与提示词；
3. 更新 `investigator.py` 的修正轮反馈拼接与投机 Stage 2 失效重跑逻辑；
4. 补充单元测试（`rule_lint` 四类规则、子句缺口反馈、投机 Stage 2 规则变更后失效重跑），跑通 `pytest -q` 与 `golden_fixtures` 审计（4/4），再执行 12 页与 62 页实测对比。
