# UNVERIFIABLE 治理与防截断扩散方案（第一波：防截断地基 + 源头契约）

> 目标版本基线：`star20245/gemini` 主干（截至 `f217f59e`）  
> 实施策略：**先落档再改码，分波推进**。本文件沉淀第一波“防截断地基 + 源头契约”完整设计、工作区取舍与验收标准，作为直接修改代码的施工蓝图。

---

## 一、问题背景与线下实证依据

### 1.1 截断级联放大风险
在“需求规则生成 → Critic 门禁 → Tier-2 语义复验 → 投机 Stage 2”链路中，局部截断极易向后级联扩散：

1. **Tier-2 微批连坐崩溃**：规则拆分为 `RULE_BATCH_SIZE = 3` 的微批并行复验，但任意单批发生 `truncated` 或 JSON 残缺时抛出异常，外层 `verify()` / `averify()` 未对规则微批做隔离，导致整轮复验退化跳过，已核出的矛盾被丢弃。
2. **主循环截断污染历史与破坏保底**：`AgentLoop._validate_draft()` 先将 `turn.raw_assistant_msg` 写入 `messages` 再判断 `turn.truncated`，导致超长残缺输出污染后续对话与 Stage 2 共享前缀；同时 `PATCH` 阶段截断耗尽重试后会抛异常，可能连带丢弃上一轮已产出的可用草稿。
3. **切片与复验视野硬截断**：`SemanticEvidenceVerifier.extract_items()` 中 `refs[:3]` 会截断多段锚点；`SRS_BODY` 参考切片硬限 `ref_items[:8]` 与 `code_excerpt[:1000]`，在规则条数放宽后会漏掉后半段规则的源码参考。

### 1.2 157 条 `UNVERIFIABLE` 线下归因
基于线下日志统计的 157 条 `UNVERIFIABLE` 样本（52 页全量 + 12 页定向对比）：

| 成因类别 | 样本量 | 性质 | 治理方向 |
| :--- | ---: | :--- | :--- |
| 逗号多行段解析只取首段（如 `a.vue:44-53,100-113`） | 19 | 代码 Bug | 保留已修复解析器，并打通切片提取 |
| 一条规则塞入多个子断言，锚点仅覆盖单段 | ~100 | 提示不足 | Stage 1“单规则单行为 + 多段锚点”契约 |
| “所有/全局统一”类断言仅给 1~4 个接口锚点 | 45 | 提示不足 | 禁止以偏概全，按已见范围或逐个标锚点 |
| 前端组件规则缺模板绑定或默认值行 | 多数交织于前两类 | 提示不足 | 补充模板/状态行要求与防盲猜保底 |
| 锚点停留在 Controller/DTO，未指向执行方法 | ~8 | 提示不足 | 锚点指向真正执行校验/流转/SQL 的方法 |
| 常量定义与使用分离，锚点漏掉定义行 | ~6 | 提示不足 | 同文件常量定义行与使用行一并覆盖 |

非逗号类 138 条样本的结构特征：
- **94.2%** 仅提供 1 个代码片段；
- **76.1%** 的规则描述包含 2 个及以上子句；
- **73.2%** 盲审指出“前半部分已证实，剩余子句不在切片里”。

线下对照实验结论：`evidence_recovery`（事后自动补证 + 重审 + 重跑 Stage 2）耗时约为 2.64 倍、Token 约为 2 倍，且实证率与通过率出现回退；`strict_budget` 导致首轮漏读，首过率由 `10/12` 降至 `3/12`。因此本方案坚持**源头立契约 + 截断局部隔离**，不做昂贵的事后全量重跑。

---

## 二、总体架构与实施边界

```mermaid
flowchart LR
    A["Stage 1 提示：规则-锚点契约 + 防盲猜保底"] --> B["产出原子规则 + 多段锚点 JSON"]
    B --> C["主循环校验：先判截断、残缺不入历史、PATCH 保底"]
    C --> D["Tier-1 锚点与结构门禁"]
    D --> E["Tier-2 盲审：6 段切片合并 + 微批隔离/二分重试"]
    E -->|局部降级/驳回| F["定向补丁修复，保留其余已验结果"]
    E -->|通过| G["交付 SRS 与下游资产"]
```

### 2.1 工作区取舍基线
- **保留**：`CodeAnchor.references()` 逗号多行段解析、`BusinessRuleEntity.source_anchors` 统一锚点、`critic.py` 移除跨文件 `LIKE` 闭合函数误匹配。
- **回退**：`evidence_recovery` 自动补证/重审/重跑 Stage 2、`strict_budget` 严格行预算截断。
- **独立提交**：`review` 离线核查报告与本次治理拆分为独立提交，避免污染 12 页 / 62 页评测对比。

---

## 三、第一波详细改动规格

### 3.1 改动 A：Stage 1 规则–锚点契约与防盲猜保底（`case_builder/agent/investigator.py`）

1. **更新 `_SHARED_FIELD_EXAMPLES`**：
   - `business_rules[].code_anchor` 示例明确同文件逗号多段（`a.vue:44-53,100-113`）、跨文件分号多段（`a.vue:44-53; Svc.java:63-72`）及无本地源码时的 `【契约推演】`。
   - `business_rules[].description` 示例强调单条原子行为，且数值、默认值、提示文案须出现在锚点行中。
2. **替换 `_PROMPT_BODY` 规则数量与约束说明**：
   - 删去“`business_rules` 严格提炼 5~10 条最核心规则用于附录溯源”。
   - 写入六条硬性契约：
     1. **单规则单行为**：一条规则只描述一个可被源码证实或证伪的原子行为；多个独立行为（如启用/停用、前端置灰/后端拦截、默认值/重置清空）拆分为多条规则。
     2. **字面可证与防盲猜保底**：描述中的数值、默认值、状态、提示文案、异常码必须能在锚点覆盖行中直接看到；**严禁猜测未展示的行号**，若依赖未展示行且无工具可查，须删减或收窄表述至已见源码可证实范围。
     3. **多段锚点完整覆盖**：同文件多段用逗号、跨文件用分号、同文件常量定义行与使用行一并标出、前端按钮可用/置灰规则同时覆盖模板绑定与状态/计算逻辑行。
     4. **直指执行层**：锚点指向实际执行校验、状态流转或 SQL 的方法/语句，避免仅停留在 Controller 转发层或 DTO 字段。
     5. **禁止以偏概全**：未观察到全量接口时不得写“所有/全部/统一/均”泛化断言。
     6. **规则数量建议 6~15 条**：按页面真实复杂度覆盖核心行为，不硬凑、不硬合并。

### 3.2 改动 B：多段锚点切片扩容 + 微批隔离与二分重试（`case_builder/agent/semantic_verifier.py`）

1. **锚点合并与扩容**：
   - 新增 `_merge_anchor_refs(refs, gap=4)`，合并同一文件重叠或行距不超过 `gap` 的锚点段，降低碎片化切片数量。
   - 将单条规则最大锚点段数从 `refs[:3]` 提升至 `MAX_ANCHORS_PER_RULE = 6`，并按单条规则总行数预算（`MAX_LINES_PER_RULE = 96`）在多段间分配行上限。
   - `SRS_BODY` 阶段 `ref_items` 扩容至 `[:15]`、单段摘录上限调整为 `[:700]`，适配放宽后的规则上限。
2. **微批故障隔离与二分重试（同步 `verify` 与异步 `averify` 对称）**：
   - 将规则批次与正文批次封装为内部任务对象，单批发生截断或异常时不直接掀翻整轮复验。
   - 若为“规则 + 正文”合并单批失败，先拆分为纯规则任务与纯正文任务分别执行。
   - 若为多条规则微批失败，按中点二分拆批重试（如 `3 -> 1 + 2 -> 1 + 1`）；退化为单条规则仍失败时，仅将该条规则标记为 `UNVERIFIABLE` 并附带 `SEMANTIC_BATCH_SKIPPED` 告警，其余成功批次的 `SUPPORTED` / `CONTRADICTED` 判决完整保留。
   - `_prepare()` 复用历史判定时，跳过含“局部降级”的条目，确保后续修正轮重新核验。

### 3.3 改动 C：主循环截断不污染上下文 + PATCH 保底回退（`case_builder/agent/loop.py`、`case_builder/agent/investigator.py`）

1. **先判截断再入历史**：
   - 在 `AgentLoop._validate_draft()` 中，当 `turn.truncated` 为真时，不将大体积残缺 `raw_assistant_msg` 写入 `messages`，改写为紧凑占位说明，保持角色交替合法且避免上下文膨胀。
   - 对非截断但解析或 Schema 校验失败的超长文本（超过 `4000` 字符）做首尾折叠（保留首尾各 `800` 字符）。
2. **PATCH 阶段保底回退**：
   - 当 `patch_active and result.output is not None` 且局部补丁因截断、解析失败或 Schema 校验失败耗尽 `max_format_retries` / `max_total_turns` 时，不抛异常炸毁整页，而是保留已有草稿与上一轮 `gate_result` 退出循环，并在 `_finalize()` 中记录 `patch_abort_reason` 与告警。

---

## 四、回归测试与验收标准

### 4.1 新增回归测试（`case_builder/tests/test_perf_optimizations.py`）
1. `test_extract_items_supports_six_anchors_and_merges_adjacent`：验证多段锚点邻近合并与第 4~6 段切片保留，不再被 `refs[:3]` 静默丢弃。
2. `test_semantic_micro_batch_isolation_and_binary_split_retry`：验证某微批截断触发二分重试与单条局部降级时，其他微批的 `CONTRADICTED` 判决仍完整生效，不会整轮跳过。
3. `test_loop_truncation_does_not_pollute_history_messages`：验证超长截断响应不会把残缺长文本塞进下一轮 `messages`。
4. `test_patch_truncation_falls_back_to_previous_draft`：验证已有草稿在补丁轮连续截断时平滑回退并保留草稿与诊断信息。

### 4.2 验收门禁与指标目标
1. `pytest -q` 全量通过；
2. `python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures` 保持 `4/4`；
3. 同一批 12 页真模型实测对比：
   - 通过率：`12/12`
   - Critic 首过率：`>= 10/12`
   - 实证率均值：由 `0.716` 提升至 `>= 0.80`
   - 平均单页耗时：`<= 120s`
   - 整轮复验跳过次数：降至 `0`
4. 12 页达标后，在 62 页样本集上验证无退化，再推进第二波（`rule_lint.py`、子句缺口反馈与投机 Stage 2 失效重跑）。
