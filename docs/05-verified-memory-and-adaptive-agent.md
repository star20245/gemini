# 实证项目记忆、自适应调查与三速学习闭环设计方案

> **文档状态**：✅ 已落地并升级为统一实证事实库（`case_builder/facts/`、`knowledge/api_mapping.py` 前置单文件 API 提炼验真、`AgenticInvestigator` 双预算与 `audit` / `learn` 产后闭环；慢环语义规范层已升级至 [docs/13](13-portable-profile-and-chronic-rule-learning.md) 的 4 字段 `.casebuilder/rules.yml` 与 `code2req learn` 只读诊断）  
> **关联文档**：承接 [总体架构设计书](01-system-architecture-guide.md)、[智能体运行期自检架构](02-agentic-self-healing-architecture.md) 与 [全仓体检与项目方言配置方案](04-autonomous-audit-and-self-evolution-architecture.md)，并衔接 [便携式规则层与离线诊断闭环方案](13-portable-profile-and-chronic-rule-learning.md)。

---

## 一、 演进动机：补齐“快/中环经验记忆”

此前系统已具备完整的**确定性验真底座**（CodeGraph 拓扑切片、Critic 实证门禁、`audit` 守恒探针），但运行期存在两处明显约束：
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
        MemStore[("Verified Fact Store\n.casebuilder/facts.json\nApiMapping / Baseline / SQLDict")]:::mem
        HumanFb["人工审阅强制约束\n.casebuilder/human_feedback.md\nHUMAN_OVERRIDE (只读)"]:::fb
    end

    subgraph L2 ["2. 确定性 API 提炼验真与自适应调查 (Pre-Loop + InnerLoop I)"]
        Discover["前置单文件 API 提炼验真\nknowledge/api_mapping.py\nAST函数体字面校验 + 路由匹配 -> facts.json"]:::ai
        Investigator["AgenticInvestigator\nexplore_budget (可早停直出)\n+ 独立 critic_retry_budget"]:::ai
    end

    subgraph L3 ["3. 三层实证门禁与交付隔离 (Verification & Delivery Gates)"]
        Critic["CriticValidator + Tier-2 语义盲审\nCriticFinding + memory_safe + 锚点/角色校验"]:::gate
        Delivery["AssetRepository 交付闸门\nPASS -> features/* | FAIL -> drafts/"]:::gate
    end

    subgraph L4 ["4. 三速反馈输出与离线体检 (Three-Speed Outputs)"]
        FastOut["快环 (秒级)\n同仓后续页面直通匹配后端路由与物理表"]:::mem
        MedOut["中环 (分钟级)\n运行账单 run_summary.json 与真实补查热点 (INV-06)"]:::fb
        SlowOut["慢环 (离线诊断与治理)\nAudit + code2req learn (A/B/C 分桶)\n-> .casebuilder.yml / .casebuilder/rules.yml / 引擎演进"]:::gate
    end

    Static --> Discover --> Investigator
    MemStore --> Static
    MemStore --> Investigator
    HumanFb --> Investigator
    Investigator --> Critic --> Delivery
    Discover --> FastOut
    Critic --> MedOut --> SlowOut
```

---

## 三、 四大防线原则（防止记忆退化为幻觉污染）

| 防线原则 | 核心约束 | 工程实现（`case_builder/facts/store.py`） |
| :--- | :--- | :--- |
| **1. 实证准入**<br>(`Evidence-Gated Write`) | 未经核验的猜测绝不入库；API 映射必须经过磁盘存在性、`js_ast` 函数体源码字面核验与路由校验；Critic 阻断级告警标记 `memory_safe=False` 并拦截正式交付。 | `discover_api_file_mappings()` 仅在函数体字面量与路由双校验通过后写入 `ApiMappingFact`；`CriticReport.memory_safe` 记录于 `agent_metadata["critic_memory_safe"]`。 |
| **2. 指纹自动淘汰**<br>(`SHA256 Anti-Rot`) | 目标代码一旦修改或删除，旧记忆必须立刻失效，避免过期规则误导。 | 每条事实绑定目标文件 `sha256[:12]`；加载、快路径检索（纯只读 `lookup_api_mappings`）与 Prompt 召回前自动校验指纹，哈希变化即毫秒级剔除。 |
| **3. 精准检索 + 硬预算**<br>(`Scoped <= 2500 chars`) | 避免 Context Rot 与注意力稀释，仅注入与当前页面相关的记忆。 | 按当前组件、API 文件与路由域前缀精准过滤，按 `HUMAN_OVERRIDE > ApiMapping` 优先级裁剪至 `<= 2500` 字符，且**不混入 `source_corpus`**。 |
| **4. 运动员与裁判隔离**<br>(`Referee Isolation`) | 记忆只帮“运动员”提速与避坑，绝不能跳过或放宽“裁判”门禁。 | 每次产出仍须完整通过 `CriticValidator` 校验；离线静态 `AuditRunner` 默认 `use_memory=False`，保证体检与黄金基准可重现。 |

---

## 四、 核心契约与模块说明

### 4.1 记忆存储模型（`case_builder/facts/`）
持久化于目标仓库 `.casebuilder/facts.json`（由 `VerifiedFactStore` 统一管理，原子写盘 `tmp + os.replace`，`threading.RLock` 并发保护；原 `case_builder/memory/` 已合并至 `case_builder/facts/`），人工规则文件 `.casebuilder/human_feedback.md` 严格只读（已裁撤冗余的 `TableFact`、`ModuleSummaryFact`、`CRITIC_AUTO` 静态复读与主模型 `memory_discoveries` 副产物）：
1. **`ApiMappingFact`**：`api_file`、`func_name`、`method`、`path`、`file_hash`、`backend_route`、`hit_count`。用于 `ProjectAnalyzer.extract_and_slice()` 在静态解析失败时通过纯只读 `lookup_api_mappings()` 直接还原 `NetworkCall` 并切出后端源码与物理 SQL 表。
2. **`FeedbackLesson`（`HUMAN_OVERRIDE`）**：只读解析 `.casebuilder/human_feedback.md`，支持 `[scope: /prefix]` 限定域，最高优先级注入 Prompt。

### 4.2 自适应 `AgenticInvestigator`（`case_builder/agent/investigator.py`）
- **解耦双预算**：将探索步数 `explore_budget = max_steps - 1`（默认 `max_steps=5`，支持 `--max-steps 1` 单轮快速直出）与 Critic 修正步数 `critic_retry_budget = max_critic_retries`（默认 `1`）分离。简单页或命中记忆页可在 Turn 1 直接收口；复杂页耗尽探索轮次后，仍保留独立的 Critic 驳回修正机会。
- **单轮 4 并发工具 + 前置单文件 API 提炼 + 逐轮 Critic 轨迹**：每轮最多并发执行 4 个工具请求；`extract_and_slice()` 在静态导入未解析时由 `discover_api_file_mappings()` 前置提炼验真并落库；每轮 Critic 校验结果独立追加至 `agent_metadata.critic_history` 并产出 `critic_first_pass` 与 `duration_ms`，配合运行结束的 `output_cases/run_summary.json` 支撑 Cold vs Warm 指标对照。 `--no-memory` 与 `--memory-file` 统一贯通 `api_mapping`、`sql_dict` 与 `baseline` 三类事实。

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
