# 第二波方案：规则对齐静态 Lint、子句缺口反馈与投机 Stage 2 失效重跑

> 目标基线：`star20245/gemini` 主干（截至第一波全量实测提交 `c0cd0b5e`，2026-12-04）  
> 前置成果：第一波已在 62 页全量实测中达成 **61/62 最终通过**、**48/62 Critic 首过**、**0.975 实证率均值**、**整轮语义复验跳过 0 次**，12 页定向与全量同批实证率均值达 **0.971 / 0.965**（首过 **9/12**，平均单页耗时 **104.23s / 81.83s**）。第二波聚焦于补齐静态对齐观测、细化修正轮反馈粒度与完善投机 Stage 2 一致性闭环，让核心机制更健壮。

---

## 一、第一波实测基线与第二波切入点

### 1.1 第一波（`c0cd0b5e`）达标与遗留项
- **已达标项**：
  - 62 页全量最终通过 `61/62`（唯一未交付“知识图谱卡片列表”因 `finally` 缓存失效逻辑与规则描述矛盾被语义 Critic 驳回，草稿已保留）；
  - 按页实证率均值从 ~0.74 跃升至 `0.975`（62 页）与 `0.971`（12 页定向），整轮复验跳过 `0` 次；
  - 12 页平均单页耗时 `104.23s`（定向）/ `81.83s`（全量同批），满足 `<= 120s` 目标。
- **第二波工程切入点**：
  1. **缺少零成本的规则–锚点静态对齐观测**：当规则存在“单锚点撑全局泛化断言”、“多子句规则单锚点”、“前端视图状态规则缺少 `.vue` `<template>` 绑定行”或“同文件常量定义行未覆盖”等结构性瑕疵时，目前缺乏确定性 Lint 统计与修正轮搭车提示。
  2. **驳回反馈粒度不够精准**：Tier-2 盲审出现 `UNVERIFIABLE` 时，尚缺少按子句拆解出的未证实片段（`unsupported_clauses`），且 `build_gate_res()` 仅拼接 `rep.issues` 与矛盾源码片段，未附带 `rule_lint` 告警与子句级缺口说明，导致进入修正轮时模型难以在同一轮顺带收口未证实子句。
  3. **投机并行 Stage 2 与 Stage 1 修正收敛的一致性闭环未闭合**：`split_stage2_parallel=True` 下，若 Stage 1 在投机 Stage 2 触发后又经历了 `PATCH` 规则增删改、全量重写回退或 `SRS_BODY` 正文/契约修订，当前仅以 `post_speculative_patched` 控制是否覆盖 `critic`，尚未基于最终收敛资产签名判定投机缓存失效并重跑 Stage 2 用例。

---

## 二、第二波总体设计

```mermaid
flowchart LR
    A["Stage 1 规则草稿"] --> B["rule_lint 确定性对齐检查（0 次 LLM）"]
    B --> C["汇总至 CriticReport（由 _finalize 落盘 agent_metadata.rule_lint）"]
    C --> D["Tier-1 锚点门禁 + Tier-2 盲审（含 unsupported_clauses）"]
    D -->|存在 ISSUE 驳回| E["精准反馈：issues + rule_lint 告警 + 子句缺口（搭车修正）"]
    E --> F["局部补丁 PATCH 或全量重写修正"]
    F --> D
    D -->|Stage 1 收敛且 critic.passed| G{"投机 Stage 2 快照签名 == 最终资产签名?"}
    G -->|否（规则/正文/契约变更）| H["作废投机 Stage 2 缓存与旧用例，重跑 Stage 2"]
    G -->|是| I["复用投机 Stage 2 结果"]
    H --> J["交付 SRS 与强同步后的 TestCases"]
    I --> J
```

设计原则延续第一波：
- **零额外无意义调用**：`rule_lint` 纯确定性正则与结构分析，复用 `ObservedSourceIndex`，不增加模型调用；仅当投机 Stage 2 快照与 Stage 1 最终收敛资产不一致且 `critic.passed` 时才触发重跑 Stage 2。
- **低噪音、先观测、后搭车收口**：`rule_lint` 四类检查项收紧触发条件并默认以 `WARNING` 级别记录，不盲目阻断首过，仅在发生驳回进入修正轮时作为精准信号搭车注入。
- **强一致性闭环**：以 Stage 1 收敛后的完整资产签名统一判定投机 Stage 2 有效性，覆盖局部补丁、全量回退和正文修订全部路径。

---

## 三、第二波详细改动规格

### 3.1 新增 `case_builder/agent/rule_lint.py`：确定性规则–锚点对齐检查

在 `CriticValidator` Tier-1 校验阶段调用，直接复用 `ObservedSourceIndex` 读取已观测源码区间与文件结构（避免重复磁盘读取），对 `asset.business_rules` 执行四类确定性检查，返回结构化统计结果与 `CriticFinding(severity="WARNING", blocks_memory=False)`：

| 检查项编码 | 触发条件（收紧误报边界） | 告警级别 | 治理目的 |
| :--- | :--- | :--- | :--- |
| `RULE_LINT_GLOBAL_CLAIM` | 规则描述包含全量泛化词（如“所有/全部/任何/统一”）且搭配全局域对象词（如“接口/API/请求/页面/模块/操作/用户/角色”），且解析出的锚点段数 `<= 1`（排除明确标注“【契约推演】”，避免对局部合法的“均”字误报） | `WARNING` | 防止以偏概全、单点锚点撑全局断言 |
| `RULE_LINT_COMPOUND_SINGLE_ANCHOR` | 按中文句号 `。` 与中英文分号 `;；`（及非小数/文件名/链式标识符场景的英文句号）切分后子句数 `>= 3`，且锚点段数 `<= 1` | `WARNING` | 促使多行为规则拆分为原子规则或补齐多段锚点 |
| `RULE_LINT_MISSING_CONST_DEF` | 规则描述含具体数字，且锚点关联源码中出现全大写常量名（排除 `GET`/`POST`/`PUT`/`DELETE`/`UTF_8`/`TRUE`/`FALSE`/`NULL`/`SELECT`/`INSERT`/`UPDATE` 等关键字黑名单），**仅当该常量在同文件内存在可定位的定义行且未被锚点行区间覆盖时**触发 | `WARNING` | 消除同文件常量定义与业务规则分离导致的语义盲区 |
| `RULE_LINT_UI_MISSING_TEMPLATE` | `tier == "CLIENT_UI"` 且描述含视图交互状态词（如“置灰/禁用/不可点/显示/隐藏/默认选中/默认展开/默认隐藏”，排除泛化的“默认”以免误伤 `data()`/`props` 初始值），且仅对实际包含 `<template>` 块的 `.vue` 文件生效，当锚点未覆盖 `<template>` 绑定行时触发 | `WARNING` | 补齐前端组件模板绑定与交互状态依据 |

输出与埋点：
- 统计结果（各类告警计数与命中 `rule_id` 列表）挂载在 `CriticReport`（或由 `investigator.py` 的 `state` 透传），最终在 `investigator.py` 的 `_finalize()` 组装 `meta` 时统一写入 `asset.agent_metadata["rule_lint"]`，避免在 Tier-1 直接写 `asset.agent_metadata` 后被 `_finalize()` 覆盖。

### 3.2 增强 `case_builder/agent/semantic_verifier.py`：盲审输出子句级缺口（`unsupported_clauses`）

1. **`RuleSemanticVerdict` 扩展与防截断上限**：
   - 增加可选字段 `unsupported_clauses: List[str] = Field(default_factory=list, description="当 verdict 为 UNVERIFIABLE 时，列出当前切片中未被证实或缺少源码依据的具体子句/断言（最多 3 条，每条不超过 80 字）")`；
   - 在 `SEMANTIC_VERIFIER_SYSTEM_PROMPT` 中明确约束：仅当 `verdict == "UNVERIFIABLE"` 时填写 `unsupported_clauses`（最多 3 条，单条凝练在 80 字以内），`SUPPORTED` / `CONTRADICTED` 须保持为空列表，避免冗余 Token 引发微批输出截断。
2. **复用与局部降级兼容**：
   - `_prepare()` / `_combine_with_reusable()` 复用上一轮判定时保留 `unsupported_clauses`；
   - `_single_rule_skip()` 局部降级分支显式设置 `unsupported_clauses=[]`。
3. **`SemanticVerificationResult` 与 `_evaluate()` 汇总**：
   - 收集各条 `UNVERIFIABLE` 规则对应的 `unsupported_clauses`（`unverifiable_clauses: Dict[str, List[str]]`），在 `SEMANTIC_UNVERIFIABLE` 对应的 `CriticFinding` 消息中附带具体未证实子句，方便下游与修正轮精准消费。

### 3.3 增强 `case_builder/agent/investigator.py`：修正轮搭车反馈与投机 Stage 2 失效重跑

1. **驳回反馈合并（`build_gate_res`）——明确“搭车修正”边界**：
   - `SEMANTIC_UNVERIFIABLE` 与 `rule_lint` 保持 `WARNING` 级别，不单独触发门禁驳回；
   - 仅当存在其他 `ISSUE`（如 Tier-1 锚点错误、`CONTRADICTED` 或 `SRS_BODY` 矛盾）导致 `not rep.passed` 进入修正轮时，除 `rep.issues` 与 `contradicted_excerpts` 外，把本轮 `rule_lint` 告警及 `UNVERIFIABLE` 条目的 `unsupported_clauses` 一并整理进反馈提示，引导模型在同一次 `FeaturePatchOutput` 补丁中顺带拆解复合规则、补齐锚点或删改未证实子句。
2. **投机 Stage 2 统一快照失效检测与重跑（`_run_investigation` / `_arun_investigation` / `_finalize`）**：
   - 定义资产快照签名函数，覆盖投机 Stage 2 消费的核心输入：
     - `business_rules`：`tuple((r.rule_id, r.rule_type, r.tier, r.description, r.code_anchor) for r in asset.business_rules)`；
     - `sub_use_cases`：`tuple((u.use_case_name, u.scene_type, u.case_business_rules) for u in asset.sub_use_cases)`；
     - `api_contracts`：`tuple(c.endpoint for c in asset.api_contracts)`。
   - 在投机 Stage 2 启动时记录 `speculative_s2_signature`；
   - 在 Stage 1 修正收敛后统一比对 `speculative_s2_signature` 与最终 `asset` 签名（同时覆盖 `patch_merger` 局部补丁、全量重写回退以及仅修改 `SRS_BODY` 正文的场景）；
   - 若签名不一致：
     - 作废 `state["speculative_s2_res"]` 与 `state["speculative_s2_shared"]`，将 `asset.test_cases = []`，并记录 `stage2_invalidated = True` 与 `stage2_invalidation_reason`；
     - 重跑门禁与主路径保持一致——**仅判断 `critic.passed`**（不额外要求 `critic.memory_safe`，与 `c0cd0b5e` 主路径对齐，避免单条 `UNVERIFIABLE` 导致重跑分支被静默跳过、产出空 `test_cases`）；通过后自动基于最新修订后的 `asset` 重跑 Stage 2 测试用例生成与校验；
   - 在 `_finalize()` 中统一将 `rule_lint`、`stage2_invalidated`、`stage2_invalidation_reason` 写入 `asset.agent_metadata`。

---

## 四、验收标准与执行计划

### 4.1 工程核心验收项（强约束）

| 验收项 | 目标 | 校验口径 |
| :--- | ---: | :--- |
| 规则/正文修改后用例过期与孤儿引用数 | **0 条** | 最终产物中每条 `test_case.related_rules` 均属于最终 `asset.business_rules` 的有效 `rule_id` 集合，且投机 Stage 2 发生签名变更时必须失效重跑 |
| 62 页整轮语义复验跳过 | **0 次** | 保持第一波微批隔离基线，不因新增 `unsupported_clauses` 引发截断回退 |
| 自动化测试与黄金基线 | **全绿** | `pytest -q` 全部通过，`golden_fixtures` 审计 `4/4` 通过 |

### 4.2 实测防回归观测指标（不退化即可）

| 指标 | 第一波实测（`c0cd0b5e`） | 防回归基线 |
| :--- | ---: | ---: |
| 12 页最终通过率 | 12/12 | 保持 **12/12** |
| 12 页 Critic 首过率 | 9/12 | 观测项（不退化） |
| 12 页实证率均值 | 0.971（定向）/ 0.965（全量同批） | 保持 **>= 0.95** |
| 12 页平均单页耗时 | 104.23s（定向）/ 81.83s（全量同批） | 保持 **<= 120s**（同时统计 `stage2_invalidated` 触发次数） |
| 62 页全量最终通过率 | 61/62 | 保持 **>= 61/62** |

### 4.3 实施步骤
1. 新增 `case_builder/agent/rule_lint.py`（复用 `ObservedSourceIndex`）并在 `critic.py` 接入；
2. 扩展 `semantic_verifier.py` 的 `unsupported_clauses` 字段、Prompt 长度约束与复用/降级兼容；
3. 更新 `investigator.py` 的修正轮搭车反馈拼接、统一签名失效检测与重跑逻辑及 `_finalize()` 元数据落盘；
4. 补充单元测试（`rule_lint` 四类规则及防误报边界、`unsupported_clauses` 搭车反馈与降级兼容、投机 Stage 2 在规则/正文/全量重写变更后的失效重跑与孤儿引用校验），跑通 `pytest -q` 与 `golden_fixtures` 审计（4/4），再执行 12 页与 62 页实测对比。
