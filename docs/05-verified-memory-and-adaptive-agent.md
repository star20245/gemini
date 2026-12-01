# 实证项目记忆、自适应调查与三速学习闭环设计方案

> **文档状态**：✅ 已落地并升级为统一实证事实库（`case_builder/facts/` + `case_builder/memory/`、`AgenticInvestigator` 双预算与 `audit --emit-brief` + `verify-patch` 慢环；原 `.codegraph/project_memory.json` 已迁至 `.casebuilder/facts.json`，内置 `OfflineHealer` 已在 Phase 4 下线）  
> **关联文档**：承接 [总体架构设计书](01-system-architecture-guide.md)、[智能体双闭环自愈架构](02-agentic-self-healing-architecture.md) 与 [全仓体检与离线自演化方案](04-autonomous-audit-and-self-evolution-architecture.md)，补齐运行期跨页经验复用与反馈沉淀层，完成从“单页失忆流水线”向“三速学习自主智能体”的演进。

---

## 一、 演进动机：补齐“快/中环经验记忆”

此前系统已具备完整的**确定性验真底座**（CodeGraph 拓扑切片、Critic 七项门禁、`audit` 守恒探针、隔离 `git worktree` 离线自愈），但运行期存在两处明显约束：
1. **单页失忆**：页面 A 在内循环里查明的自定义 API 封装（如 `post('task/list') -> POST /evaluation/task/list`）或 900 行核心 Service 规则，在页面 A 结束后即被丢弃，后续同域页面 B/C 与二次重跑只能重复摸索。
2. **探索与修正耦合 + 发现层漏网**：`max_steps=4` 将探索与 Critic 修正混算，耗尽探索轮次后末轮强行直出并跳过 Critic 驳回；同时局部 API 封装失效易被 `/common/` 等外部豁免接口掩盖。

本方案引入**三速学习闭环（Three-Speed Learning Loop）**，在严格守住“不把幻觉记成规则”的前提下释放智能体跨页协同与自适应调查能力。

---

## 二、 三速学习闭环全景架构

```mermaid
flowchart TD
    classDef fast fill:#e0f2fe,stroke:#0284c7,stroke-width:2px,color:#0c4a6e;
    classDef mem fill:#ede9fe,stroke:#7c3aed,stroke-width:2px,color:#4c1d95;
    classDef ai fill:#ffe4e6,stroke:#e11d48,stroke-width:2px,color:#88123e;
    classDef gate fill:#dcfce7,stroke:#16a34a,stroke-width:2px,color:#14532d;
    classDef fb fill:#fef3c7,stroke:#d97706,stroke-width:2px,color:#78350f;

    subgraph L1 ["1. 快路径装载与实证记忆召回 (<= 2500 字)"]
        Static["确定性快路径\nVueAdapter / GraphSlicer / DictCatalog"]:::fast
        MemStore[("Verified Fact Store\n.casebuilder/facts.json\nApiMapping / Table / ModuleSummary / SQLDict")]:::mem
        HumanFb["人工审阅与 Critic 避坑规则\n.casebuilder/human_feedback.md\nCRITIC_AUTO (hit >= 2)"]:::fb
    end

    subgraph L2 ["2. 自适应调查与副产物上报 (Adaptive InnerLoop I)"]
        Investigator["AgenticInvestigator\nexplore_budget (可早停 READY)\n+ 独立 critic_retry_budget"]:::ai
        Discover["零额外调用副产物\nREADY.memory_discoveries\n+ 确定性 API/路由配对兜底"]:::ai
    end

    subgraph L3 ["3. 实证准入门禁与防污染写盘 (Verification Gates)"]
        Critic["CriticValidator 结构化门禁\nCriticFinding(blocks_memory) + 锚点/角色/覆盖核验"]:::gate
        WriteGate["实证写入闸门\n磁盘实存 + SHA256[:12] 指纹绑定\nmemory_safe 才写事实 · 源码改动自动淘汰"]:::gate
    end

    subgraph L4 ["4. 三速反馈输出与离线代码编译 (Three-Speed Outputs)"]
        FastOut["快环 (秒级)\n同仓后续页面直通匹配后端路由与物理表"]:::mem
        MedOut["中环 (分钟级)\nCritic 教训累计与真实补查热点 (INV-06)"]:::fb
        SlowOut["慢环 (离线编译)\nAudit (ANOMALY_PARTIAL_API_LOSS)\n-> audit --emit-brief + verify-patch 验收"]:::gate
    end

    Static --> Investigator
    MemStore --> Static
    MemStore --> Investigator
    HumanFb --> Investigator
    Investigator --> Discover --> Critic --> WriteGate
    WriteGate --> FastOut
    Critic --> MedOut --> SlowOut
```

---

## 三、 四大防线原则（防止记忆退化为幻觉污染）

| 防线原则 | 核心约束 | 工程实现（`case_builder/memory/store.py`） |
| :--- | :--- | :--- |
| **1. 实证准入**<br>(`Evidence-Gated Write`) | 未通过 Critic 或触发 `blocks_memory` 阻断告警的事实绝不入库；LLM 上报的发现必须经过磁盘存在性、符号/文件锚点与路由核验。 | `record_from_run` 检查 `critic_report.passed` 与 `critic_report.memory_safe`（结构化 `CriticFinding` 判定）；任一不满足时**仅累计 `FeedbackLesson`**，绝不写入 `ApiMappingFact` / `TableFact` / `ModuleSummaryFact`。 |
| **2. 指纹自动淘汰**<br>(`SHA256 Anti-Rot`) | 目标代码一旦修改或删除，旧记忆必须立刻失效，避免过期规则误导。 | 每条事实绑定目标文件 `sha256[:12]`；加载、快路径检索与 Prompt 召回前自动运行 `prune_stale()`，哈希变化即毫秒级剔除。 |
| **3. 精准检索 + 硬预算**<br>(`Scoped <= 2500 chars`) | 避免 Context Rot 与注意力稀释，仅注入与当前页面相关的记忆。 | 按当前组件、API 文件、后端调用树与路由域前缀精准过滤，按 `HUMAN_OVERRIDE > CRITIC_AUTO > ApiMapping > ModuleSummary > TableFact` 优先级裁剪至 `<= 2500` 字符，且**不混入 `source_corpus`**。 |
| **4. 运动员与裁判隔离**<br>(`Referee Isolation`) | 记忆只帮“运动员”提速与避坑，绝不能跳过或放宽“裁判”门禁。 | 每次产出仍须完整通过 `CriticValidator` 七项校验；离线静态 `AuditRunner` 默认 `use_memory=False`，保证体检与黄金基准可重现。 |

---

## 四、 核心契约与模块说明

### 4.1 记忆存储模型（`case_builder/facts/` + `case_builder/memory/`）
持久化于目标仓库 `.casebuilder/facts.json`（由 `VerifiedFactStore` 统一管理，原子写盘 `tmp + os.replace`，`threading.RLock` 并发保护），人工规则文件 `.casebuilder/human_feedback.md` 严格只读：
1. **`ApiMappingFact`**：`api_file`、`func_name`、`method`、`path`、`file_hash`、`backend_route`、`hit_count`。用于 `ProjectAnalyzer.extract_and_slice()` 在静态解析失败时直接还原 `NetworkCall` 并切出后端源码与物理 SQL 表。
2. **`TableFact`**：`table_name`、`entity_name`、`mapper_file`、`primary_key`、`key_columns`、`file_hash`。
3. **`ModuleSummaryFact`**：`file_path`、`summary`（≤ 300 字）、`key_rules`、`file_hash`，加速同域后续页理解大型 Service。
4. **`FeedbackLesson`**：区分 `CRITIC_AUTO`（Critic 高频驳回/告警归因，仅在 `hit_count >= 2` 或命中作用域时注入）与 `HUMAN_OVERRIDE`（解析 `.casebuilder/human_feedback.md`，支持 `[scope: /prefix]` 限定域，最高优先级注入）。

### 4.2 自适应 `AgenticInvestigator`（`case_builder/agent/investigator.py`）
- **解耦双预算**：将探索步数 `explore_budget = max_steps - 1`（默认 `max_steps=5`，支持 `--max-steps 1` 单轮快速直出）与 Critic 修正步数 `critic_retry_budget = max_critic_retries`（默认 `1`）分离。简单页或命中记忆页可在 Turn 1 直接 `READY` 早停；复杂页耗尽探索轮次后，仍保留独立的 Critic 驳回修正机会。
- **单轮 4 并发工具 + 零额外调用回流 + 逐轮 Critic 轨迹**：每轮最多并发执行 4 个工具请求；`READY` JSON 新增可选 `memory_discoveries` 字段，单轮顺带回收新发现，零额外 LLM 开销；每轮 Critic 校验结果独立追加至 `agent_metadata.critic_history` 并产出 `critic_first_pass` 与 `duration_ms`，配合运行结束的 `output_cases/run_summary.json` 支撑 Cold vs Warm 指标对照。

### 4.3 闭合“反馈账本 → 离线自愈”断点
- **`ANOMALY_PARTIAL_API_LOSS`**（[vue_adapter.py](../case_builder/client/vue_adapter.py)、[anomaly_detector.py](../case_builder/agent/anomaly_detector.py)、[clustering.py](../case_builder/audit/clustering.py)）：当页面/子组件从有效 HTTP API 模块导入函数但未解析出 URL 时抛出高危异常并路由至 `ENGINE_HEAL`，避免被 `/common/` 等外部豁免调用掩盖。
- **`INV-06` 真实补查热点**（[probes.py](../case_builder/audit/probes.py)）：优先从 `tool_queried_files` 与 `tool_calls`（兼容 `file_path`/`file`）提取主动补查文件，剔除 Phase 0 基座带来的误报热点。

---

## 五、 CLI 参数与对照测试接口

| 参数 | 说明 | 默认值 |
| :--- | :--- | :--- |
| `--max-steps` | 内循环 I 总步数上限（`max_steps - 1` 轮探索；`1` 为单轮直出） | `5` |
| `--max-critic-retries` | Critic 裁判独立修正次数配额 | `1` |
| `--no-memory` | 禁用项目实证记忆读写（用于 Cold vs Warm A/B 对照） | `False` |
| `--clear-memory` | 清空已有自动记忆并重建（绝不删除 `human_feedback.md`） | `False` |
| `--memory-file` | 自定义统一实证事实库 JSON 路径（默认 `<project>/.casebuilder/facts.json`） | `None` |
