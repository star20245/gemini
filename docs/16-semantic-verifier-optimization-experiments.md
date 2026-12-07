# Tier-2 语义盲审（SEMANTIC）耗时与成本优化：三项单变量实证方案

> **文档状态**：实验设计稿（待按 P1 → P2 → P3 顺序逐项单变量实证，未达门禁即止损归零）  
> **设计日期**：2026-12-07  
> **相关文档**：[Exp 6/7 跨代全量基准对照](benchmarks/enterprise_kb/exp6_full62_three_gen_comparison.md) | [Exp 7 原始汇总数据](benchmarks/enterprise_kb/exp7_enterprise_kb_full62_run_summary.json) | [通用内核边界归位与重构设计](15-core-boundary-realignment-and-refactor-assessment.md) | [设计与修改原则](../GEMINI.md)

---

## 一、背景与实证基线（Exp 7 瓶颈画像）

在完成核心边界归位与同步单轨收敛后，[Exp 7 企业知识库全量 62 页复跑](benchmarks/enterprise_kb/exp7_enterprise_kb_full62_run_summary.json)（`workers=4`，含 `codegraph init`）已将端到端墙钟耗时从 Exp 6 的 `2,147.2s` 压降至 `1,681.6s`（**-21.7%**），总 Token 从 `9.79M` 降至 `9.10M`（**-7.0%**），Critic 首过率升至 `74.2%`（46/62）。

但从 `llm_stage_breakdown` 来看，**Tier-2 语义盲审（`SEMANTIC`）已成为全链路绝对第一大耗时与调用数瓶颈**：

| 指标 | Exp 7 全量 62 页（`SEMANTIC` 阶段） | 占全链路比例 / 关键诊断 |
| :--- | :---: | :--- |
| **模型调用数** | **458 次** | 占总调用（723 次）的 **63.3%**，平均 **7.4 批/页** |
| **累计耗时（多线程累加）** | **5,031.6s** | 远超 `SYNTHESIZE`（3,243.8s）与 `STAGE2`（1,764.3s） |
| **Prompt Tokens / 缓存命中** | `1,390,851` / `38,400` | KV-Cache 命中率仅 **2.76%**（对比 `EXPLORE` 为 47.2%） |
| **Completion / Reasoning Tokens** | `567,171` / **`373,179`** | 推理 Token 占盲审总输出的 **65.8%** |
| **长尾单页表现** | `问答助手 (/chat/:id)` 仅 2 步耗时 `167.1s` | 瓶颈不在多轮探索，而在单页多微批排队与深度推理 |
| **真矛盾门禁基线** | 1 页拦截（`我发起表单流程 BR_011`） | 61 页成功资产 `CONTRADICTED = 0`，规则实证率 `94.0%` |

结合 `case_builder/agent/semantic_verifier.py` 现状（`RULE_BATCH_SIZE = 3`、`MICRO_BATCH_MAX_TOKENS = 8192`、`MAX_PARALLEL_BATCHES = 5`，`strict` 模式全量开启默认深度推理），以及对主流开源 Coding Agent / 代码评审工具工程实践的横向调研，锁定三大根因与对应开源参照：

1. **固定小微批导致并发排队与前缀重复**：对标 `The-PR-Agent/pr-agent` 的 `AttemptTokenBudget` 与 `pr_processing.py`（先算含推理预留的预算、能单次装箱绝不硬拆碎）。
2. **评审角色全量无差别深度推理**：对标 `openai/codex` Guardian Reviewer 的 `preferred_reasoning_effort` 角色解耦与 `anomalyco/opencode` 的高低档位分层思路。
3. **零历史微批间缺乏前缀共享与缓存亲和**：对标 `openai/codex` 的 `PromptCacheKey` + `prepare_review_prewarm`、`anomalyco/opencode` 的 `promptCacheKey` / `acceptsAffinity`，以及 `cline/cline` 的 `cache_control: {"type": "ephemeral"}` 多网关兼容写法。

---

## 二、总体实验纪律、隔离样本集与硬门禁

严格遵循 [GEMINI.md](../GEMINI.md) **原则 4（全局端到端净收益）** 与 **原则 5（先单变量最小实证，未达门禁即止损归零）**：

### 2.1 执行优先级（严格串行单变量验证）

按**改造成本、收益确定性与风险梯度**排序，三项实验依次推进，**严禁把多个自变量绑在一起混测**：

1. **P1 · 实验 1（预算驱动动态装箱 / 放宽微批粒度）** —— 改动最小、风险最低，先压缩 458 次碎片调用与并发排队；
2. **P2 · 实验 3（评审推理档位独立化 / 两级级联盲审）** —— 直击 `373k` 推理 Token 最大耗时源，重点守住真矛盾零漏拦红线；
3. **P3 · 实验 2（稳定前缀结构与网关缓存亲和）** —— 在 P1/P2 收敛后的新基线上，再评估剩余多批页与跨轮 `PATCH` 的缓存复用净收益，避免在调用数未压减前为局部指标做无用功。

### 2.2 固定隔离样本集（建议 6–8 页）

每次实验均在完全相同的模型、网关、`workers=4`、`--no-user-rules` 隔离环境下运行同一批固定页面（以企业知识库样本为例，涵盖四类关键画像）：

| 样本类型 | 建议入选页面（来自 Exp 7 实测画像） | 核心验证目的 |
| :--- | :--- | :--- |
| **真矛盾回归哨兵（必选）** | `我发起表单流程`（`/security/flowable/bwActFormLaunch/`，`BR_011` 边界逻辑冲突） | 检验是否出现**假阴性漏拦**（核心红线） |
| **高耗时多规则长尾页** | `企业知识库 -> 日志审计主页面`（209.4s）、`企业知识库 -> 知识文件库`（209.1s） | 检验大页面装箱、截断率与尾延迟改善 |
| **少步高耗时密集页** | `问答助手`（`/chat/:id`，2 步 167.1s）、`企业知识库 -> 知识切片`（3 步 168.6s） | 剥离探索干扰，纯粹观测 `SYNTHESIZE + SEMANTIC` 耗时变化 |
| **多轮 PATCH 修通页** | `企业知识库 -> 问答助手详情页`（6 步 193.2s）及 1 个 Exp 7 首败→修通页 | 检验增量复用、跨轮缓存与重验稳定性 |
| **常规基线页** | 1–2 个 Exp 7 首过常规页面 | 验证未受影响的 80% 主路径零退化 |

### 2.3 硬门禁与止损规则（所有实验统一适用）

任何单变量实验在合入 `main` 前必须同时满足以下 **4 条硬门禁**；**任一条不达标，默认直接否决并清净实验代码**：

1. **真矛盾召回红线（零漏拦）**：哨兵样本中的已知真实语义矛盾（如 `BR_011`）必须继续被准确判为 `CONTRADICTED` 并拦截；
2. **裁判诚实性与零误杀**：通过页面保持 `CONTRADICTED = 0`，缺失证伪仍诚实判 `UNVERIFIABLE`（不因改批或降档导致幻觉放水或无端误杀）；
3. **稳定性不退化**：`length_truncations`、`retries`、`json_repairs` 以及 `SEMANTIC_BODY_CHECK_SKIPPED` / 单条规则降级数不出现显著恶化；
4. **端到端净收益为正**：隔离样本**墙钟耗时**（核心）或**总 Token** 取得清晰净降幅（建议墙钟降幅 `>= 10%` 或 `SEMANTIC` 阶段耗时降幅 `>= 20%`），且非目标主路径无退化。

---

## 三、三项单变量实验详细方案

### P1 · 实验 1：预算驱动动态装箱，放宽固定微批粒度

* **开源对标**：`The-PR-Agent/pr-agent`（`pr_agent/algo/token_budget.py` 的 `AttemptTokenBudget` + `pr_processing.py` 预算优先单次打包，仅超限时分块）。
* **核心假设**：
  在 `workers=4` 且全局信号量 `CODEGRAPH_LLM_MAX_CONCURRENCY = 8` 下，每个并发页面实际仅分到 ~2 个并发请求槽；当前 `RULE_BATCH_SIZE = 3` 把平均 17.2 条规则/页硬切成 6–7 批，微批无法真正并行铺开，反而产生大量串行排队、重复系统提示词与多轮 TTFT 开销。由于 `_execute_task_isolated_sync` 已内置**截断/异常自动二分拆分重试**兜底，不需要预防性地切得过碎。
* **唯一自变量**：
  仅修改 `SemanticEvidenceVerifier._build_verification_tasks()` 的规则装箱上限（**严禁同时改动 `reasoning_effort`、Prompt 文案或缓存逻辑**）：
  * **对照组（Baseline）**：现网 `RULE_BATCH_SIZE = 3`；
  * **实验组 1a（定长放大）**：`RULE_BATCH_SIZE = 8`（或 `10`），同步按单批规则数适度保障 `max_tokens`（如沿用 `16384` 或按条数线性给足输出余量）；
  * **实验组 1b（预算驱动，可选对照）**：按字符/估算 Token 双阈值动态装箱（例如单批规则数 `<= 10` **且** 序列化证据 payload `<= 12,000` chars），大证据规则自动独立成批，小规则合并装箱。
* **反面代价核算（重点观测风险）**：
  * 单批变大后，是否触发“长上下文注意力稀释（Lost in the Middle）”导致漏判细微逻辑冲突；
  * 单批输出变长后，是否触发 `length_truncations` 飙升并引起二分拆批重试，反而抵消调用减少带来的时间收益。
* **晋级判据**：调用次数显著下降、隔离样本墙钟耗时净降、二分重试未明显增多、真矛盾哨兵 100% 拦住。

---

### P2 · 实验 3：评审推理档位独立化与两级级联盲审

* **开源对标**：`openai/codex` Guardian Reviewer（`codex-rs/ext/guardian-reviewer/src/model.rs` 的 `preferred_reasoning_effort`，避免子审查无脑继承主代理高推理档位导致成本爆炸）；`anomalyco/opencode` 的角色分层推理控制。
* **核心假设**：
  Exp 7 中 `SEMANTIC` 产生 `373,179` 个 `reasoning_tokens`（占总输出 65.8%），但全仓 `94.0%` 的规则属于与源码字面/逻辑直接吻合的 `SUPPORTED` 项；将全部规则无差别送入深度推理是 `SEMANTIC` 单次尾延迟过高的核心诱因。
* **唯一自变量（基于 P1 确认后的基线，单测以下两种子方案之一，不混测）**：
  * **子方案 3a（单级推理档位校准）**：在 `_run_single_sync()` 中，针对 `strict` 模式测试将 `reasoning_effort` 从默认无上限（`None`）调整为明确受控档位（如 `"low"` 或网关支持的低思考档位），并在 Schema/Prompt 中约束 `SUPPORTED` 条目的 `reason` 精简为单句（仅对 `CONTRADICTED`/`UNVERIFIABLE` 输出完整子句差异与证据）。
  * **子方案 3b（两级级联盲审 / Cascaded Verification）**：
    1. **Pass 1（快筛）**：使用 `reasoning_effort="none"`（或最低档）扫描全部待审规则；
    2. **Pass 2（深度复核）**：仅将 Pass 1 判为 `CONTRADICTED`、`UNVERIFIABLE` 或边界存疑的规则子集（约占 6–10%）送入 `strict` 深度推理二次裁决，防止快筛误杀，同时把深度推理算力精准聚焦在异常条目上。
* **反面代价核算（重点观测风险）**：
  * **核心红线（假阴性风险）**：子方案 3b 只能纠正“快筛误杀（把对的判错）”，**无法挽回“快筛漏杀（把真矛盾直接判成 `SUPPORTED`）”**。必须用 `我发起表单流程 BR_011` 及历史 11 页真矛盾样本做高压验证：一旦出现任意 1 条真矛盾被快筛放过，立刻判定方案不达门禁并止损归零；
  * 子方案 3b 若 Pass 1 误报率偏高导致大量条目进入 Pass 2，两轮串行 RTT 反而可能拉长墙钟耗时。
* **晋级判据**：真矛盾哨兵 100% 命中零漏拦、`reasoning_tokens` 降幅显著（预期 `>= 40%`）、隔离样本墙钟耗时净降。

---

### P3 · 实验 2：页内稳定前缀结构与网关缓存亲和

* **开源对标**：
  * `openai/codex`（`codex-rs/core/src/client.rs` 的 `PromptCacheKey` 策略、`codex-rs/core/src/guardian/review_session_setup.rs` 的缓存键继承与 `prepare_review_prewarm` 预热机制）；
  * `anomalyco/opencode`（`packages/ai/src/protocols/openai-chat.ts` 的 `acceptsAffinity` + `promptCacheKey`，以及 `packages/ai/src/protocols/open-responses.ts` 避免中途变更顶层 `effort` 击穿前缀哈希的经验）；
  * `cline/cline`（`sdk/packages/llms/src/providers/routing/anthropic-compatible.ts` 对 OpenAI 兼容网关保持 multipart `cache_control: {"type": "ephemeral"}` 以防中转层静默丢弃）。
* **前置探针（0 侵入校验，必须先跑）**：
  在修改业务代码前，先用最小脚本向当前目标网关发送 2 次相同长前缀（`> 2048` tokens）请求，核实三个客观事实：
  1. 当前网关是否原生自动缓存长前缀，还是必须显式传 `prompt_cache_key` / `cache_control` 才生效；
  2. 网关的最小缓存触发阈值（如 512 / 1024 / 2048 tokens）以及并发齐发时是否存在多节点冷启动 miss；
  3. 传入 `prompt_cache_key` 或 multipart `cache_control` 是否会引发网关 400 报错（决定是否需像 OpenCode 一样做能力门控）。
* **唯一自变量（仅当 P1 后仍有大量页需拆 `>= 2` 批，或 `PATCH` 跨轮复验占比显著时推进）**：
  1. 将 `SEMANTIC` 请求的静态公共头（`system_prompt` + `judge_rules_prompt` + 字节级确定排序的页级共享上下文）固定置顶，仅在末尾追加各批差异化的规则列表；
  2. 为同页的多个 `SEMANTIC` 批次及跨轮 `PATCH` 复验绑定统一的页级 `prompt_cache_key`（按网关探针结果决定是否附带 `cache_control`），必要时对首批做顺序发射以预热缓存，规避并发冷启动惊群（Thundering Herd）。
* **反面代价核算（重点观测风险）**：
  * 若将页级共享上下文塞入每个微批前缀以凑缓存复用，但网关本身不支持路由粘性或缓存命中率仍低于阈值，则每批 `prompt_tokens` 反而会净膨胀，导致耗时和成本双向退化；
  * 顺序预热首批会轻微牺牲批内并发度，必须对比“并发齐发无缓存”与“首批预热 + 后续命中”的真实墙钟耗时。
* **晋级判据**：`SEMANTIC` 的 `cached_tokens` 占比显著提升、总账面输入成本与端到端墙钟耗时双向净降；若实测无净收益则直接止损放弃，不在 `provider.py` 留死兼容分支。

---

## 四、全局关键路径与反面代价总览（落实 `GEMINI.md` 原则 4）

| 优先级 | 实验 | 目标解决的真瓶颈 | 核心反面代价 / 失败模式 | 止损归零触发线 |
| :---: | :--- | :--- | :--- | :--- |
| **P1** | **实验 1：预算驱动动态装箱** | 458 次碎片调用、并发槽排队、系统提示词重复发送 | 长单批截断率升高、二分重试抵消收益、或注意力稀释漏判矛盾 | 截断/重试激增、墙钟无净降、或真矛盾哨兵漏拦 |
| **P2** | **实验 3：推理档位独立化 / 级联盲审** | `373k` 推理 Token（占盲审输出 65.8%）、高尾延迟 | 低思考漏放边界逻辑真矛盾（假阴性）、或两轮级联 RTT 反向拉长耗时 | **任意 1 条已知真矛盾漏拦**，或墙钟无净降 |
| **P3** | **实验 2：稳定前缀 + 缓存亲和** | `SEMANTIC` KV-Cache 命中率仅 2.76% | 共享前缀撑大未命中请求的输入体积、网关不兼容字段报错、预热损失并发 | 网关探针不支持，或缓存收益无法覆盖前缀膨胀/预热成本 |

---

## 五、单变量对照实验记录模板（待实测回填）

> 每轮实测后将隔离样本集的真实指标填入下表，严格按“单变量独立过门禁 → 合入作为下一轮基线”的节奏推进。

| 轮次 | 实验变体 | 隔离样本数 | 墙钟耗时 (s) | `SEMANTIC` 调用数 | `SEMANTIC` 累计耗时 (s) | `SEMANTIC` 推理 Tokens | `SEMANTIC` 缓存命中率 | 截断 / 重试 | 真矛盾哨兵 (`BR_011`) | 实证率 / 误杀数 | 裁决（晋级 / 止损归零） |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Base** | Exp 7 现网基线（`BATCH=3`, `strict`） | 6–8 | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | 拦截 | *TBD* / 0 | 基线 |
| **P1-a** | 实验 1：`RULE_BATCH_SIZE = 8` | 同上 | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *待测* |
| **P1-b** | 实验 1：预算动态装箱（`<=10` 且 `<=12K`） | 同上 | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *待测* |
| **P2-a** | 实验 3a：`SEMANTIC` 受控推理档位 | 同上 | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *待测* |
| **P2-b** | 实验 3b：两级级联盲审（快筛 + 异常升级） | 同上 | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *待测* |
| **P3** | 实验 2：页内稳定前缀 + `prompt_cache_key` | 同上 | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *TBD* | *待测* |
