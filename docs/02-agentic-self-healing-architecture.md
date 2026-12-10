# 基于 CodeGraph 与智能体运行期自检的端到端实证架构设计方案

> **v3.0 实现真源说明**：在 `v3-clean` 中，原 `investigator.py` / `loop.py` / `evidence_ledger.py` / `semantic_verifier.py` 已收敛为 `case_builder/agent/` 下的 5 个高内聚模块（`ledger.py`、`tools.py`、`critic.py`、`verifier.py`、`runner.py`），门禁版本升级为 `CRITIC_GATE_VERSION = "5"`，并采用批内并发 Tier-2 盲审 + 截断降思考/二分兜底 + 串行 Stage 2（≤140K 字符复用 KV-Cache 前缀）。最新模块映射与接口请以 [18-v3-clean-architecture.md](18-v3-clean-architecture.md) 为准。

---

## 一、 演进背景：从“开环流水线”走向“运行期自检 + 离线诊断闭环”

在早期传统全栈工程验证中，系统跑通了 `Client SPI -> PathNormalizer -> GraphSlicer -> LLM Gateway -> Exporters` 的主干链路，但也暴露了**静态开环流水线（Open-Loop Pipeline）**的天然天花板：

| 真实工程遇见的复杂情况 | 开环流水线的表现 | 本质症结 |
| :--- | :--- | :--- |
| 嵌套配置对象（`radio: [{...}]`）、别名导入（`add as addFolderApi`） | 正则静默漏抓，无任何报错 | 静态规则无法穷举前端代码变体 |
| Vuex 间接调用（`store.dispatch('user/Login')`） | 丢失核心登录接口 `/doLogin.do` | 静态适配器只看当前文件，不会跨文件溯源 |
| Spring `ExtendController` 继承型路由、MyBatis 尾部 SQL | 找不到显式注解或截断关键校验 SQL | 固定切片策略无法按上下文需求动态调整深度 |
| `width == 80` 等内部状态变量 | 模型误判为“用户可输入 79/80/81”的伪用例 | 单次推理缺少“存疑 $\rightarrow$ 查证”的回溯通道 |

```mermaid
flowchart LR
    classDef open fill:#fee2e2,stroke:#dc2626,stroke-width:2px,color:#7f1d1d;
    classDef closed fill:#dcfce7,stroke:#16a34a,stroke-width:2px,color:#14532d;

    subgraph OldWay ["传统开环流水线 (Open-Loop)"]
        direction LR
        O1["固定正则 / SQL 提取"]:::open --> O2["一次性塞入 Prompt"]:::open --> O3["单次 LLM 输出"]:::open
    end

    subgraph NewWay ["运行期自检 + 离线诊断闭环"]
        direction LR
        N1["确定性快路径初筛"]:::closed --> N2["缺口探测 / 原生工具"]:::closed
        N2 -->|"缺上下文"| N3["CodeGraph + 源码按需补查"]:::closed
        N3 --> N2
        N2 -->|"通过 Critic 门禁"| N4["高保真资产交付"]:::closed
    end
```

**核心设计哲学**：
1. **快路径保下限，智能体破上限**：80% 的标准结构仍由确定性代码（`CodeGraph SQLite + SPI 适配器`）秒级完成，保证低成本与高速度；20% 的未知写法、截断盲区和语义歧义交由智能体内循环自主查证解决。
2. **运行期只读与离线治理分离**：运行期（`build`/`all`）严格只读引擎代码，靠只读工具补查与三层实证门禁保质量；离线期靠 `audit` 体检、`profile` 结构方言（`.casebuilder.yml`）、`learn` A/B/C 诊断与 4 字段语义规则（`.casebuilder/rules.yml`）持续提效。

---

## 二、 系统全景架构设计 (Runtime Verification & Offline Governance)

整体架构在 `case_builder` 五层模型之上，串联**异常与缺口探测器**、**运行期调查自检内循环（内循环 I）**和**离线体检/配置/诊断闭环**：

```mermaid
flowchart TD
    classDef fast fill:#e0f2fe,stroke:#0284c7,stroke-width:2px,color:#0c4a6e;
    classDef probe fill:#fef3c7,stroke:#d97706,stroke-width:2px,color:#78350f;
    classDef loop1 fill:#f3e8ff,stroke:#9333ea,stroke-width:2px,color:#581c87;
    classDef loop2 fill:#ffe4e6,stroke:#e11d48,stroke-width:2px,color:#88123e;
    classDef asset fill:#dcfce7,stroke:#16a34a,stroke-width:2px,color:#14532d;

    subgraph FastPath ["1. 确定性快路径 (Deterministic Fast Path)"]
        direction LR
        ClientSPI["Client SPI 适配器\n(Generic 通用底座 / Vue 存量加速层)"]:::fast
        Normalizer["PathNormalizer\n网关与后缀对齐"]:::fast
        GraphDB[("CodeGraph\ncodegraph.db + 源码")]:::fast
        ClientSPI --> Normalizer --> GraphDB
    end

    subgraph AnomalyGate ["2. 覆盖度与异常探测器 (Anomaly & Gap Detector)"]
        direction TB
        SignalCheck{"静态信号检测\n(零接口 / 局部漏提 / 截断 / 薄壳 / 孤立路由)"}:::probe
    end

    subgraph InnerLoop1 ["3. 内循环 I: 运行期按需补全与自检 (Agent-as-Investigator)"]
        direction TB
        Investigator["统一 ReAct 引擎 AgentLoop + ToolRegistry\n(原生 tools · EXPLORE / SYNTHESIZE)"]:::loop1
        Tools["只读工具箱 LocalCodeGraphToolkit\n(codegraph_explore / read_lines / search / outline)"]:::loop1
        Critic["三层实证门禁 (Critic v4)\nTier-1 8规则+3条rule_lint · Tier-2 区间诚实盲审 · Tier-3 IVerifier"]:::loop1

        Investigator <-->|"按需取证 (自适应预算)"| Tools
        Investigator --> Critic
        Critic -->|"驳回并内联磁盘源码 / 子句缺口"| Investigator
    end

    subgraph OfflineGov ["4. 离线体检、配置降维与诊断闭环 (audit / profile / learn)"]
        direction TB
        Audit["AuditRunner (0-LLM)\n跨栈守恒体检与根因聚类"]:::loop2
        Profiler["ProjectProfiler (Phase 0)\n生成 .casebuilder.yml 并零退化自验"]:::loop2
        Learner["code2req learn (0-LLM)\nA/B/C 分桶 -> .casebuilder/rules.yml"]:::loop2
        Golden["4 套 Golden Fixtures\n回归门禁基线"]:::loop2

        Audit --> Profiler --> Golden
        Audit --> Learner
    end

    subgraph Delivery ["5. 交付隔离与多端资产导出 (AssetRepository)"]
        Out["Markdown / JSON / CSV + run_summary.json\n(驳回项隔离至 drafts/)"]:::asset
    end

    FastPath --> SignalCheck
    SignalCheck -->|"正常 / 局部存疑"| Investigator
    SignalCheck -.->|"离线 audit 聚类触发"| Audit
    Profiler -.->|"写入结构方言"| ClientSPI
    Learner -.->|"人工确认后写入语义规则"| Investigator
    Critic -->|"通过校验"| Out
    Out -.->|"产后结构化诊断"| Learner
```

---

## 三、 内循环 I：运行期“按需补全 + Critic 自检”闭环

该内循环运行在单条功能分析的过程中，定位是 **Agent-as-Investigator（调查员智能体）**——当初始切片信息不足或存在歧义时，不盲猜，而是像高级工程师一样自己查代码求证。

### 3.1 原生工具回合与结构化输出

`AgenticInvestigator` 基于 `AgentLoop` 和 `ToolRegistry` 运行。注册表从 Pydantic 参数模型生成原生 OpenAI `tools` 描述，校验参数后执行工具。网关回传的每个 `tool_call_id` 都有对应结果，包括额度用尽、重复调用或同批被截停的请求；单轮严格遵守 `tools` XOR `response_format` 互斥。

收到完整终稿时，`AgentLoop` 先用该阶段的 Pydantic 模型校验 JSON（若发生校验失败或输出截断，通过 `schema_guard.format_validation_error` 按父路径聚合缺失字段并提示未定义键名进行紧凑回灌，并将 `LENGTH_TRUNCATED` / `SCHEMA_INVALID_JSON` / `SCHEMA_VALIDATION_ERROR` 作为结构化 `findings` 落盘），再交给对应门禁（Tier-1 结构化 Critic + 3 条语言无关 `rule_lint` + Tier-2 `SemanticEvidenceVerifier` 封闭方法级盲审与裁判可见区间诚实性校验，驳回时将磁盘源码原文、`rule_lint` 告警及 `unsupported_clauses` 子句缺口一并搭车内联至反馈）。上下文保持 Append-Only 前缀稳定以保护 KV-Cache，并通过单次工具输出软截断（`soft_tool_output_chars=1800`、`max_history_tool_chars=14000`）与探索预算控制上下文长度；若探索轮模型以自然语言收尾（未发工具调用亦非 JSON），`AgentLoop` 直接平滑切入下一轮 `response_schema` 终稿态而不误扣门禁重试配额；驳回后允许在剩余预算内重新调用工具查证。

`--mode full` 下默认基于 `UnifiedFeatureOutput` 单轮一体化输出菜单、子用例、接口、表结构、业务规则与测试用例，并支持投机并行 Stage 2（若 Stage 1 修正导致最终资产签名变更，自动作废投机 Stage 2 缓存并重跑）；若 Stage 1 通过 Critic 但尚未产出 `test_cases`，则 Stage 2 自动接续 Stage 1 的 `messages` 前缀（`STAGE2_FOLLOWUP_PROMPT_TEMPLATE`，`<= 140,000` 字符命中前缀 KV-Cache，超限降级为独立摘要会话 `TESTCASE_SYSTEM_PROMPT`，`Stage2Loop` 配额 `max_total_turns=3` 以保障 1 次格式纠偏 + 1 次门禁重写独立配额）生成带 `related_rules` 的测试用例。`AgenticInvestigator` 内部由 `InvestigationSession` 与 `report_merger` 解耦状态与报告合并，杜绝无 `findings` 的裸报告与 Stage 2 覆盖 Stage 1 告警。

### 3.2 受限只读工具箱（Sandboxed Read-Only Toolkit）

为防止智能体越权或无序翻目录，内循环开放 4 个只读工具 + `ready_to_draft` 状态切换工具，并通过 `EvidenceLedger` 维护行区间级证据账本（`observed_ranges`）：

| 工具名 | 底层实现 | 解决的具体问题 |
| :--- | :--- | :--- |
| `codegraph_explore(query)` | 优先本地 SQLite FTS5 + `GraphSlicer`（可选 `cli` / 外部回调） | 追踪跨文件调用链、接口实现类、Vuex Action 到 API 的跳转，并按实际读取行区间登记 |
| `read_code_lines(file, start, end)` | 安全路径校验 + 行号范围读取（单次限 200 行） | 精准补读被截断的 MyBatis XML 尾部 SQL、Vue `methods` 方法体，并精确合并 `observed_ranges` |
| `search_code(keyword, scope, path_glob, regex, context_lines)` | 支持 `path_glob`、正则 `regex`、`context_lines(0~5)`、`focus_dir` 优先、每文件最多 3 条（总上限 24 条） | 检索 `v-permission` 权限定义、系统字典 `dicCode`、全局拦截器白名单；仅登记命中行及上下文区间 |
| `outline_file(file_path)` | 优先读取 `codegraph.db` 符号起止行，降级正则大纲 | 查看大文件符号与行号分布后再定向 `read_code_lines`，不污染 `observed_ranges` |
| `ready_to_draft(summary)` | `AgentLoop` 内置协议工具 | 在 `EXPLORE` 阶段查证完毕后显式切换至 `SYNTHESIZE` 结构化终稿输出 |

### 3.3 Critic 裁判门禁（Self-Critique Gate）

即使模型给出了 `READY` 结果，在落盘前还需经过一层确定性校验 + 轻量语义裁判（Critic）：

```mermaid
sequenceDiagram
    participant Orch as 调度微内核
    participant Inv as AgenticInvestigator
    participant CG as 只读工具箱 (observed_ranges)
    participant T1 as Tier-1 Critic (纯函数)
    participant T2 as Tier-2 SemanticVerifier

    Orch->>Inv: 投喂 EvidenceManifest + 切片 + 实证记忆
    Inv->>Orch: 原生 tool_calls (codegraph_explore / read_code_lines / search_code)
    Orch->>CG: 并发执行只读工具并登记行区间 observed_ranges
    CG-->>Orch: 返回链路与带行号源码片段
    Orch->>Inv: Append-Only 追加 tool 结果 (命中 KV-Cache)
    Inv->>Orch: 产出 Stage 1 FeatureAsset JSON (response_format)
    Orch->>T1: 核对锚点行区间 / 覆盖度 / 角色实证
    T1->>T2: Tier-1 通过 -> 封闭方法级切片 (含 @ 注解) 独立盲审
    alt 存在硬伤 (未读行区间 / 源码语义矛盾)
        T2-->>Orch: REJECT + 纠偏意见 + 磁盘源码原文内联
        Orch->>Inv: 保留草稿打回修正 (剩余预算内可继续调工具)
        Inv->>Orch: 修正后的 FeatureAsset
    end
    T2-->>Orch: PASS
    opt --mode full 且尚未生成用例
        Orch->>Inv: 接续 Stage 1 messages 前缀 (KV-Cache 复用) 生成 Stage 2 用例
        Inv->>Orch: Stage2TestCasesOutput -> Tier-1 用例门禁校验
    end
    Orch->>Orch: 追加确定性附录并导出 MD / JSON / CSV
```

**Critic 的结构化规则表、8 条确定性门禁与 3 条语言无关 `rule_lint`（`CriticValidator.DEFAULT_RULES` + `rule_lint.run_rule_lint`；每轮核查结果均以结构化 `findings: [{"code", "severity", "stage", "message"}]` 记录于 `agent_metadata.critic_history` 并产出 `critic_first_pass`）**：
> 内部采用 `CriticFinding(code, severity, stage, message, blocks_memory)` 与只读 `EvidenceContext` 规则表分离“Stage 1 SRS / Stage 2 用例”检查与记忆阻断标记（`CriticReport.memory_safe`），替代脆弱的中文子串匹配：
1. **核心非空门禁（`check_non_empty_core`）**：校验 `business_rules` 非空，且 `require_test_cases=True` 时 `test_cases` 非空。
2. **代码锚点真实性与行区间覆盖核查（`check_anchor_grounding`）**：检查每条 `business_rule` 声明的文件名、行号区间（`±2` 行容差）与符号，是否在已读取的 `observed_files` / `observed_ranges` 中真实存在。
3. **伪用例拦截（`check_pseudo_ui_inputs`）**：拦截将 `width`/`show`/`loading`/`visible`/`dialogVisible` 等内部 UI 状态变量当成用户手动输入项的伪用例。
4. **无本地源码诚实性核查（`check_external_backend_honesty`）**：当所有接口均无本地后端源码切片且未读到后端源码时，禁止在 `BACKEND_SERVICE` 规则中编造后端文件行号锚点。
5. **关键写操作接口覆盖与规则引用一致性（`check_write_endpoints_and_rule_refs`）**：核查 `save`/`delete`/`update`/`login` 等变更/认证接口是否被规则或用例体现，并检查 `test_cases[].related_rules` 是否存在悬空引用（`WARNING`）。
6. **未解析字典防幻觉告警（`check_unresolved_dict_hallucination`）**：当表单字段关联未提供快照的 `dict_code` 时，若业务规则疑似臆造枚举示例，输出 `WARNING` 并置 `blocks_memory=True`。
7. **参与者角色反向实证核查（`check_actor_grounding`）**：隔离纯源码 `source_corpus`，逐词核查参与者角色——无角色快照时禁止编造岗位名，有快照时禁止越权角色（`WARNING` + `blocks_memory=True`）。
8. **确定性接口与库表覆盖告警（`check_deterministic_contract_coverage`）**：核对已实证 `network_calls` 与 `backend_slices.table_schemas` 是否被 `api_contracts` / `table_schemas` 覆盖，缺失时输出 `MISSING_API_CONTRACT` / `MISSING_TABLE_SCHEMA`（`WARNING`）。

> 除上述 8 条规则外，Tier-1 同步执行 3 条完全语言无关的静态对齐检查（`rule_lint.py`：`RULE_LINT_GLOBAL_CLAIM`、`RULE_LINT_COMPOUND_SINGLE_ANCHOR`、`RULE_LINT_MISSING_CONST_DEF`，默认 `WARNING`，落盘 `agent_metadata.rule_lint`）。随后进入 **Tier-2 `SemanticEvidenceVerifier`**（采用 **P2-b 两阶段级联复验**：`none` 快速筛查 + 矛盾/异常项升级 `strict` 复核，对规则锚点封闭方法体及 `srs_claims` 执行零历史独立语义盲审，显式注入裁判可见行区间与未观察区间声明，严格区分“直接冲突判 `CONTRADICTED`”与“缺失证伪判 `UNVERIFIABLE` + `unsupported_clauses`”；内部通过 `_LlmRuleSemanticVerdict` 与 `RuleSemanticVerdict` 分离，`degraded` / `omitted` 为系统独占标记以防模型通过 JSON 伪造，零框架硬编码，按需注入命中的 `role: judge` 项目规则）与 **Tier-3 `IVerifier`** 扩展校验，确定 `BusinessRuleEntity.verification_tier`。

---

## 四、 异常探测与离线诊断治理闭环

在批量扫描时，系统一方面在运行期通过确定性信号驱动 `AgenticInvestigator` 补查，另一方面将问题沉淀为离线体检、方言配置与结构化诊断闭环，**绝不在运行期热改引擎源码**。

### 4.1 静默失效探测器（Anomaly Signals）

在批量扫描时，系统对每个页面自动计算结构化异常信号：

| 异常信号码 | 触发条件（纯代码确定性判定） | 反映的深层问题 |
| :--- | :--- | :--- |
| `ANOMALY_ZERO_API` | 组件脚本出现 `axios`/`request`/`fetch`/`dispatch` 或 `@/api` 导入，但 `extract_network_calls()` 返回 0 条 | 遇到了未支持的新 API 封装写法（如 `this.$api.post`、新别名形式） |
| `ANOMALY_PARTIAL_API_LOSS` | 组件/子组件从有效 HTTP API 模块导入函数，但存在未解析出 URL 的导入函数（即使同页混有 `/common/` 等其他调用） | 局部自定义 HTTP 包装函数（如 `post()`）未被静态解析器展开，可触发 `ENGINE_HEAL` 或跨页实证记忆复用 |
| `ANOMALY_SHELL_COMPONENT` | 入口为薄壳包装组件（如低代码壳 `<x-page>` 或 `<component :is=...>`），静态提取未能穿透底层业务组件 | 需配置 `shell_component_tags` 或由内循环 I 追踪底层业务组件 |
| `ANOMALY_ORPHAN_BACKEND` | 前端发出 `/xxx/yyy/save.do`，全部落入 `external_slice`，但 `codegraph.db` 中存在同前缀路由 | 遇到了新的路由前缀拼接、网关重写或父类继承模式 |
| `ANOMALY_TRUNCATED_SLICE` | 前端切片或后端 SQL 切片存在“已截断/已省略”标记 | 上下文过长被截断，提示内循环 I 通过 `read_code_lines` 按需补读 |

### 4.2 离线体检、方言配置、产后审计与规则诊断闭环

引擎代码在运行期（`build` / `all`）严格只读；当需要排查新仓解析盲区或治理高频错时，采用离线闭环（详见 [docs/04](04-autonomous-audit-and-self-evolution-architecture.md) 与 [docs/13](13-portable-profile-and-chronic-rule-learning.md)）：
1. `python run_builder.py audit --project <repo> --output audit_report.json`：零 LLM 成本计算跨栈守恒不变量（`INV-01/02/04/05/06`）与根因聚类；
2. `python run_builder.py profile --project <repo> --write`：自动探测并生成结构方言 `.casebuilder.yml`，通过 `audit` 零退化自验后落地；
3. `code2req analyze --output-dir <out> --baseline <base>`：0 门槛产后健康审计、`run.log` 归一化聚类、`applied_rule_stats` 规则效能评估与基线回归门禁；
4. `python run_builder.py learn --assets <output>/all_test_cases.json`：零 LLM 只读聚类高频错并按 **A（工具/切片）> B（裁判标尺）> C（编写习惯）** 分桶，按需将项目语义规范沉淀至 4 字段 `.casebuilder/rules.yml`；
5. 对引擎源码本身的通用能力改进，统一在本地开发后通过 `pytest -q` 全量单测、`audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression` 黄金基准验证及冻结盲审回归门禁 `python case_builder/tests/semantic_fixtures/eval_semantic_suite.py --repeats 3`。

---

## 五、 模型策略路由与核心类结构

### 5.1 模型策略路由（Explorer + Reasoner / Verifier）

网关层支持按角色配置独立模型端点（如 `AgenticInvestigator` 支持单独注入 `verifier_provider` 用于 Tier-2 语义盲审）：

| 角色 | 职责特点 | 推荐模型选型 |
| :--- | :--- | :--- |
| **Explorer / Verifier 轻量路由** | 多轮短输入输出、生成工具查询参数、封闭方法级语义盲审 | 响应快、严格遵循 JSON Schema 的通用 Tool-Use 模型 |
| **Reasoner 深度推理路由** | 基于完整切片进行跨层业务规则归纳、状态机推导、安全/边界用例设计 | 强推理模型（如当前默认占位的 **`Qoder-dsf4.1`**，通过 `CODEGRAPH_LLM_*` 配置） |

> 注：单模型部署下，系统通过 `adaptive_explore` 三档策略自动控流（干净页直接进入 `SYNTHESIZE` 免探索），无需额外切分模型端点；`UniversalOpenAICompatibleProvider` 在遇到网关 `429`/`5xx` 或 `ReadTimeout` 时按重试预算重发原请求。

### 5.2 与现有 `case_builder` 的类结构演进

```mermaid
classDiagram
    class PipelineOrchestrator {
        +ProjectAnalyzer analyzer
        +AssetRepository repository
        +AgenticInvestigator investigator
        +VerifiedFactStore fact_store
        +build_feature(entry) FeatureAsset
        +run_pipeline(...)
    }

    class ProjectAnalyzer {
        +RepoIndex repo_index
        +scan_entries(...)
        +extract_and_slice(...)
        +filter_entries_by_git_changes(...)
        +enrich_deterministic_appendix(...)
    }

    class AgentLoop {
        +run(system_prompt, user_prompt) LoopResult
        +arun(system_prompt, user_prompt) LoopResult
    }

    class ToolRegistry {
        +register(spec)
        +execute(name, raw_args) ToolResult
    }

    class AnomalyDetector {
        +inspect(client_root, entry, ui_rules, net_calls, slices) List~AnomalySignal~
    }

    class AgenticInvestigator {
        +IModelProvider model_provider
        +int max_steps
        +int max_critic_retries
        +investigate_bundle(...) Tuple
        +ainvestigate_bundle(...) Tuple
    }

    class IInvestigationToolkit {
        <<interface>>
        +codegraph_explore(query) str
        +read_code_lines(file_path, start, end) str
        +search_code(keyword, scope) str
        +outline_file(file_path) str
        +get_observed_files() Set~str~
    }

    class CriticValidator {
        +verify_with_context(asset, ctx) CriticReport
        +verify(asset, observed_files, network_calls, backend_slices, require_test_cases) CriticReport
    }

    class SemanticEvidenceVerifier {
        +verify(asset, ctx, model_provider, mode) SemanticVerificationResult
        +averify(asset, ctx, model_provider, mode) SemanticVerificationResult
    }

    PipelineOrchestrator --> ProjectAnalyzer
    PipelineOrchestrator --> RunTelemetry
    ProjectAnalyzer --> AnomalyDetector
    PipelineOrchestrator --> AgenticInvestigator
    AgenticInvestigator --> AgentLoop
    AgenticInvestigator --> InvestigationSession
    AgenticInvestigator --> report_merger
    AgentLoop --> ToolRegistry
    AgenticInvestigator --> IInvestigationToolkit
    AgenticInvestigator --> CriticValidator
    AgenticInvestigator --> SemanticEvidenceVerifier
```

---

## 六、 落地实现状态与当前默认策略

上述运行期智能体闭环、统一智能体运行时及标准 SRS 升级均已在 `case_builder/` 中完成落地（详情另见 [Phase 1–7 演进报告](09-agentic-architecture-evolution.md) 与 [便携式规则层与离线诊断闭环方案](13-portable-profile-and-chronic-rule-learning.md)）：

### 各阶段落地状态
1. **Phase 1（统一 `AgentLoop` 与内循环 I）— ✅ 已落地**：
   * 在 `case_builder/agent/` 实现了 `AgentLoop`（`loop.py`）+ `ToolRegistry`（`tool_registry.py`）统一 ReAct 内核、`LocalCodeGraphToolkit`（`codegraph_explore` / `read_code_lines` / `search_code`，SQLite FTS5 `nodes_fts` + 路径忽略规则）、`AgenticInvestigator`（探索 `--max-steps 5` 与修正 `--max-critic-retries 1` 双预算解耦）、`CriticValidator` 与 Tier-2 `SemanticEvidenceVerifier`（`--semantic-critic strict|warn|off`）。
2. **Phase 2（微内核解耦、Schema 单一事实源与可观测体系）— ✅ 已落地**：
   * 将 `PipelineOrchestrator` 拆分为 `ProjectAnalyzer`（`analyzer.py`，纯静态分析与切片）、`AssetRepository`（`exporter/repository.py`，增量落盘与离线重导出）与 `PipelineOrchestrator` 调度内核；引入 `schema_prompt.py` 从 Pydantic 自动生成 Prompt 示例，`LLMBaseModel`（`utils.py`）统一 null 容错；全仓日志走标准库 `logging`，产出 `output_cases/run_summary.json`、`critic_history` 与 `critic_first_pass`。
3. **离线体检与配置化演进 — ✅ 已落地（早期热修/沙箱已下线）**：
   * 现行统一通过 `audit` 全仓体检、`profile` 生成 `.casebuilder.yml` 方言配置、4 字段 `.casebuilder/rules.yml`、`code2req learn` 只读诊断与 4 套 Golden Fixtures 回归门禁保障演进质量（早期热修与补丁沙箱方案已清理）。
4. **标准 SRS 模板与两阶段交付 — ✅ 已落地（`--mode full | srs`）**：
   * 升级 `FeatureAsset`（支持 `SubUseCaseSpec` 4 类标准场景、菜单优先 + 子组件 Import 聚合、MyBatis XML 库表提取、确定性直通补全），支持 Stage 1（SRS 规格）与 Stage 2（可追溯测试用例）两阶段生成。
5. **实证项目记忆与自适应闭环 — ✅ 已落地**：
   * 跨页实证记忆复用（统一持久化于 `.casebuilder/facts.json` + 只读 `.casebuilder/human_feedback.md`）、自适应早停/重试解耦及反馈账本细节，详见 **[实证项目记忆、自适应调查与三速学习闭环设计方案](05-verified-memory-and-adaptive-agent.md)**。

### 当前代码采用的默认运行策略
1. **运行期延迟 vs 准确率策略（`adaptive_explore=True` 三档调度）**：全链路统一走 `AgenticInvestigator`（需单轮直出时传入 `--max-steps 1`）；`HIGH` 级异常时首轮强制 `EXPLORE` 补查，`MEDIUM` 或重度截断（`>=2` 处截断或 `>=4` 个后端切片）限制最多 2 轮探索，其余干净页面首轮直接进入 `SYNTHESIZE` 输出（若被 Critic 驳回仍保留 1 次驳回后补查配额）；`effort_for_phase=None` 保持模型默认推理配置，兼顾耗时与实证率。
2. **引擎代码只读与项目定制策略**：线上运行期（`build` / `all`）**严格只读引擎代码**；结构方言差异通过 `profile` 生成 `.casebuilder.yml`，业务语义规范沉淀至 4 字段 `.casebuilder/rules.yml`，并用 `code2req learn` 与 `audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression` 保障零退化。
3. **模型网关**。默认模型占位为 `Qoder-dsf4.1`（网关 URL 默认 `http://127.0.0.1:8000/v1`、API Key 为空，通过 `CODEGRAPH_LLM_*` / `OPENAI_*` 或 CLI 参数注入）并采用原生工具协议。网关超时或返回 HTTP 429/5xx 时，提供商按重试预算重发原请求。
