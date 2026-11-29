# 基于 CodeGraph 与智能体双闭环的端到端自愈架构设计方案

---

## 一、 演进背景：从“开环流水线”走向“双闭环自愈系统”

在前期 `demo_new` 与 `bw-config-manage` 的真实工程验证中，我们已经跑通了 `Client SPI -> PathNormalizer -> GraphSlicer -> LLM Gateway -> Exporters` 的主干链路，但也暴露了**静态开环流水线（Open-Loop Pipeline）**的天然天花板：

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

    subgraph NewWay ["智能体双闭环自愈架构 (Dual Closed-Loop)"]
        direction LR
        N1["确定性快路径初筛"]:::closed --> N2["缺口探测 / Allow-Ask"]:::closed
        N2 -->|"缺上下文"| N3["CodeGraph + 源码按需补查"]:::closed
        N3 --> N2
        N2 -->|"通过 Critic 门禁"| N4["高保真资产交付"]:::closed
    end
```

**核心设计哲学**：
1. **快路径保下限，智能体破上限**：80% 的标准结构仍由确定性代码（`CodeGraph SQLite + SPI 适配器`）秒级完成，保证低成本与高速度；20% 的未知写法、截断盲区和语义歧义交由智能体内循环自主解决。
2. **双闭环分离职责**：将**“运行期查证补全（不改代码，安全通用）”**与**“工程期适配器自进化（改解析器+跑测试，降本提效）”**彻底解耦。

---

## 二、 系统全景架构设计 (Hybrid Self-Healing Architecture)

整体架构在现有 `case_builder` 五层模型之上，新增**异常与缺口探测器**、**运行期调查自检内循环（内循环 I）**和**工程期适配器进化内循环（内循环 II）**：

```mermaid
flowchart TD
    classDef fast fill:#e0f2fe,stroke:#0284c7,stroke-width:2px,color:#0c4a6e;
    classDef probe fill:#fef3c7,stroke:#d97706,stroke-width:2px,color:#78350f;
    classDef loop1 fill:#f3e8ff,stroke:#9333ea,stroke-width:2px,color:#581c87;
    classDef loop2 fill:#ffe4e6,stroke:#e11d48,stroke-width:2px,color:#88123e;
    classDef asset fill:#dcfce7,stroke:#16a34a,stroke-width:2px,color:#14532d;

    subgraph FastPath ["1. 确定性快路径 (Deterministic Fast Path)"]
        direction LR
        ClientSPI["Client SPI 适配器\n(Vue / React / Generic)"]:::fast
        Normalizer["PathNormalizer\n网关与后缀对齐"]:::fast
        GraphDB[("CodeGraph\ncodegraph.db + 源码")]:::fast
        ClientSPI --> Normalizer --> GraphDB
    end

    subgraph AnomalyGate ["2. 覆盖度与异常探测器 (Anomaly & Gap Detector)"]
        direction TB
        SignalCheck{"静态信号检测\n(零接口 / 零规则 / 截断 / 孤立路由)"}:::probe
    end

    subgraph InnerLoop1 ["3. 内循环 I: 运行期按需补全与自检 (Agent-as-Investigator)"]
        direction TB
        Investigator["推理与调查智能体\n(Allow-Ask 协议)"]:::loop1
        Tools["只读工具箱\n(codegraph_explore / read_lines / search_code)"]:::loop1
        Critic["Critic 自检裁判\n(锚点真实性 / 动作覆盖率 / 伪用例审查)"]:::loop1

        Investigator <-->|"按需取证 (Max 4 步)"| Tools
        Investigator --> Critic
        Critic -->|"驳回并指明缺口"| Investigator
    end

    subgraph InnerLoop2 ["4. 内循环 II: 工程期适配器自进化 (Agent-as-Maintainer)"]
        direction TB
        RepairAgent["修复智能体\n(分析盲区样本 + 适配器源码)"]:::loop2
        PatchGen["生成代码补丁 + 回归单元测试"]:::loop2
        SandboxTest{"沙箱回归门禁\n(unittest 全量通过?)"}:::loop2

        RepairAgent --> PatchGen --> SandboxTest
        SandboxTest -->|"失败: 自我修正"| RepairAgent
    end

    subgraph Delivery ["5. 资产交付层 (Asset Exporter)"]
        Out["Markdown / JSON / CSV + 置信度报告"]:::asset
    end

    FastPath --> SignalCheck
    SignalCheck -->|"正常 / 局部存疑"| Investigator
    SignalCheck -->|"触发模式级盲区信号"| RepairAgent
    SandboxTest -->|"通过: 更新适配器 / 待确认合入"| ClientSPI
    Critic -->|"通过校验"| Out
```

---

## 三、 内循环 I：运行期“按需补全 + Critic 自检”闭环

该内循环运行在单条功能分析的过程中，定位是 **Agent-as-Investigator（调查员智能体）**——当初始切片信息不足或存在歧义时，不盲猜，而是像高级工程师一样自己查代码求证。

### 3.1 协议无关的 Allow-Ask 迭代机制

考虑到各类模型（如 `Qoder-dsf4.1`、`deepseek-r1` 或私有化部署端点）对原生 OpenAI `tools`（Function Calling）支持度参差不齐，内循环 I 采用**结构化 JSON 状态机（Allow-Ask 协议）**，100% 兼容任何文本输出模型：

模型每轮仅允许输出以下两种形态之一：
1. **请求补充上下文（`status = "NEED_CONTEXT"`）**：
   ```json
   {
     "status": "NEED_CONTEXT",
     "reasoning": "loginForm.vue 第 58 行调用了 store.dispatch('user/Login')，当前切片未包含该 action 对应的真实接口 URL，且 width == 80 的赋值逻辑未看全。",
     "requests": [
       { "tool": "codegraph_explore", "query": "user Login doLogin" },
       { "tool": "read_code_lines", "file": "src/views/systemPage/Login/loginForm.vue", "start": 45, "end": 85 }
     ]
   }
   ```
2. **提交最终分析资产（`status = "READY"`）**：Stage 1 返回标准化的 `FeatureAsset` SRS 规格资产（含 `sub_use_cases`、`access_control`、`table_schemas`、`api_contracts` 和 `business_rules`）；若运行在 `--mode full` 下，随后在 Stage 2 基于 Stage 1 资产生成带 `related_rules` 追溯的 `test_cases`。

### 3.2 受限只读工具箱（Sandboxed Read-Only Toolkit）

为防止智能体瞎翻目录或产生越权副作用，内循环仅开放 3 个只读、高信噪比的工具：

| 工具名 | 底层实现 | 解决的具体问题 |
| :--- | :--- | :--- |
| `codegraph_explore(query)` | 调用本地 `codegraph explore` 或查询 `codegraph.db` | 追踪跨文件调用链、接口实现类、Vuex Action 到 API 的跳转 |
| `read_code_lines(file, start, end)` | 安全路径校验 + 行号范围读取（单次限 120 行） | 精准补读被截断的 MyBatis XML 尾部 SQL、Vue `methods` 方法体 |
| `search_code(keyword, scope)` | 限定在工程内的快速正则/FTS5 检索 | 检索 `v-permission` 权限定义、系统字典 `dicCode`、全局拦截器白名单 |

### 3.3 Critic 裁判门禁（Self-Critique Gate）

即使模型给出了 `READY` 结果，在落盘前还需经过一层确定性校验 + 轻量语义裁判（Critic）：

```mermaid
sequenceDiagram
    participant Orch as 调度微内核
    participant Inv as 调查/推理智能体
    participant CG as CodeGraph / 源码工具
    participant Critic as Critic 裁判

    Orch->>Inv: 投喂快路径初始切片 (Vue规则 + 已知后端切片)
    Inv->>Orch: status=NEED_CONTEXT (请求补查 store/user 与 PzglXmlx.xml 尾部)
    Orch->>CG: 执行 codegraph_explore & read_code_lines
    CG-->>Orch: 返回 /doLogin.do 链路与 checkCodeExists SQL
    Orch->>Inv: 追加补充证据 (Loop 2/4)
    Inv->>Orch: status=READY (产出 FeatureAsset 草稿)
    Orch->>Critic: 核对草稿真实性与覆盖度
    alt 存在硬伤 (如虚构锚点 / 把 loading 状态当输入 / 漏掉删除按钮链路)
        Critic-->>Orch: REJECT + 具体纠偏意见
        Orch->>Inv: 带纠偏意见打回重写 (Loop 3/4)
        Inv->>Orch: 修正后的 FeatureAsset
    end
    Critic-->>Orch: PASS (附带 Grounding 置信度评分)
    Orch->>Orch: 导出 MD / JSON / CSV
```

**Critic 的 6 条硬性核查与召回门禁（`CriticValidator.verify`，兼顾 Precision 防幻觉与 Recall 防遗漏）**：
1. **代码锚点真实性核查（Precision）**：检查每条 `business_rule.code_anchor` 中声明的文件名，是否在已读取/已检索的 `observed_files`（含 Phase 0 基线源文件）中真实存在。
2. **伪用例拦截（Precision）**：检查测试用例的标题与输入步骤中，是否出现了类似“将 `width`/`show`/`loading`/`visible`/`dialogVisible` 设为 80/true/false”这类内部 UI 状态变量。
3. **无本地源码诚实性核查（Precision）**：当所有接口均无本地后端源码切片（`matched=False`）时，禁止在 `BACKEND_SERVICE` 规则中编造 `.java/.kt:行号` 锚点。
4. **关键写操作/认证接口覆盖提示（Recall）**：对照已解析的 `network_calls` 中的关键变更/认证接口（`save`/`delete`/`update`/`dologin`/`login`），若未在规则与用例中体现则记录 `warnings`（在 `--mode full` 下检查）。
5. **未解析字典防幻觉告警（Precision）**：当表单字段关联未提供快照的 `dict_code` 时，若业务规则中疑似臆造具体枚举示例，输出 `warnings` 提示复核。
6. **静态要素召回率门禁（Recall Gate）**：对照静态提取已实证的关键字段（必填或带 `dict_code`）与操作按钮，若 `sub_use_cases` 遗漏 `>= 2` 个关键字段则直接**驳回要求补齐**，遗漏单个关键字段或静态按钮则记录 `warnings`。

---

## 四、 内循环 II：工程期“异常探测与适配器自进化”闭环

如果遇到一个全新前端框架（比如 React + AntD 或新封装的低代码表单引擎），每页都靠内循环 I 多轮查文件虽然能做对，但**全库批量扫描时效率太低**。此时需要内循环 II（**Agent-as-Maintainer**）来**升级快路径代码本身**。

### 4.1 静默失效探测器（Anomaly Signals）

在批量扫描时，系统对每个页面自动计算结构化异常信号：

| 异常信号码 | 触发条件（纯代码确定性判定） | 反映的深层问题 |
| :--- | :--- | :--- |
| `ANOMALY_ZERO_API` | 组件脚本出现 `axios`/`request`/`fetch`/`dispatch` 或 `@/api` 导入，但 `extract_network_calls()` 返回 0 条 | 遇到了未支持的新 API 封装写法（如 `this.$api.post`、新别名形式） |
| `ANOMALY_PARTIAL_API_LOSS` | 组件/子组件从有效 HTTP API 模块导入函数，但存在未解析出 URL 的导入函数（即使同页混有 `/common/` 等其他调用） | 局部自定义 HTTP 包装函数（如 `post()`）未被静态解析器展开，可触发 `ENGINE_HEAL` 或跨页实证记忆复用 |
| `ANOMALY_ZERO_UI_RULES` | 组件或同级配置文件出现 `required`/`rules`/`validate`/`v-permission` 关键字，但 `extract_ui_rules()` 返回空 | 遇到了未支持的表单定义风格（如 `el-form :rules="rules"` 对象形式、TS 装饰器） |
| `ANOMALY_PARTIAL_DICT_LOSS` | 源码守恒对账：去注释后的源码声明了多个 `dicCode`/`dictCode`/`dictType`，但结构化提取丢失了部分编码 | 遇到了同名字段去重覆盖或新型字典声明写法（可触发内循环 II 自愈） |
| `ANOMALY_PARTIAL_RULE_LOSS` | 源码守恒对账：源码中 `required: true` 数量 (`>=2`) 高于结构化提取捕获数 | 遇到了部分表单配置块未被适配器完整解析（可触发内循环 II 自愈） |
| `ANOMALY_ORPHAN_BACKEND` | 前端发出 `/xxx/yyy/save.do`，全部落入 `external_slice`，但 `codegraph.db` 中存在同前缀路由 | 遇到了新的路由前缀拼接、网关重写或父类继承模式 |
| `ANOMALY_TRUNCATED_SLICE` | 前端切片或后端 SQL 切片存在“已截断/已省略”标记 | 上下文过长被截断，提示内循环 I 通过 `read_code_lines` 按需补读 |

### 4.2 沙箱进化与回归门禁（严守安全边界）

为了让“自我修改代码”可控且不引入回归破坏，内循环 II 遵循严格的**状态机流转与测试门禁**：

```mermaid
stateDiagram-v2
    [*] --> FastScanning: 批量执行快路径扫描
    FastScanning --> AnomalyDetected: 触发异常信号 (如 ANOMALY_ZERO_API)
    FastScanning --> Completed: 全部入口扫描正常

    AnomalyDetected --> Diagnosing: 唤醒修复智能体 (样本源码 + 适配器源码)
    Diagnosing --> PatchSynthesized: 生成最小化解析器补丁 + 针对该样本的新增单元测试
    PatchSynthesized --> RegressionTesting: 在隔离沙箱运行 unittest 全量测试

    RegressionTesting --> Diagnosing: 测试失败 (收集 traceback 自我修复，最多 3 次)
    RegressionTesting --> VerifiedReady: 新测试 + 全部历史测试 100% 通过
    Diagnosing --> Quarantined: 超过最大尝试次数 -> 降级交由内循环 I 兜底处理

    VerifiedReady --> FastScanning: 热加载 / 提交补丁后继续高速批量扫描
    Quarantined --> FastScanning: 仅当前页面走内循环 I
    Completed --> [*]
```

**关键工程约束（`AdapterMaintainer` 五道安全闸门）**：
* **修改白名单隔离**：仅允许修改 `case_builder/client/`、`case_builder/normalizer/` 和 `case_builder/tests/`，禁止越权改动调度内核。
* **AST 静态语法与危险调用拦截**：在写盘与执行 `unittest` 前先对补丁源码与生成的回归单测做 AST 静态审计，严禁注入 `subprocess`/`os.system`/`eval`/`exec` 或网络模块，阻断不受信任目标仓库带来的 Prompt Injection 风险。
* **Test-First 自愈**：修复智能体每次修改解析器，**必须同步生成覆现该异常样本的回归单元测试**。
* **磁盘 + 内存原子双回滚**：新测试和原有全部回归测试必须 100% 通过，且热加载（含 `ClientAdapterRegistry` 与 `PathNormalizer` 刷新）后复验异常消除才算修复成功；任一步失败立即回滚磁盘并重新加载旧模块回内存，杜绝失败补丁残留。
* **默认审阅补丁模式（`--self-heal-mode patch | apply`）**：CLI 默认采用 `patch` 模式，全部验证通过后导出统一 diff `.patch` 至 `output_cases/self_heal_patches/` 并还原主仓工作区供人工审阅；仅显式传入 `--self-heal-mode apply` 时才原地保留补丁并持续热更新。

---

## 五、 双模型策略路由与现有代码库集成设计

### 5.1 双模型策略路由（Explorer + Reasoner）

你之前在网关设计中已经预留了模型路由概念，在双闭环架构下可以发挥最大价值：

| 角色 | 职责特点 | 推荐模型选型 |
| :--- | :--- | :--- |
| **Explorer / Critic 轻量路由** | 多轮短输入输出、判断是否缺上下文、生成工具查询参数、核对锚点 | 响应快的通用对话/Tool-Use 模型（如 Qwen3 / DeepSeek-V3 等，或同款低温度快捷端点） |
| **Reasoner 深度推理路由** | 基于完整切片进行跨层业务规则归纳、状态机推导、安全/边界用例设计 | 强推理模型（如当前默认接入的 **`Qoder-dsf4.1`**，或 `deepseek-r1` 等） |

> 注：当仅配置单个模型端点（如 `Qoder-dsf4.1`）时，系统通过第 3.1 节的 **Allow-Ask 文本 JSON 协议**配合 `reasoning_effort="none"`（快速探查）与默认深度思考切换即可无缝运行单模型内循环；且 `UniversalOpenAICompatibleProvider` 在遇到网关 `502`/`504` 或 `ReadTimeout` 时会自动降级 `reasoning_effort="low"` 重试兜底。

### 5.2 与现有 `case_builder` 的类结构演进

```mermaid
classDiagram
    class PipelineOrchestrator {
        +IClientAdapter client_adapter
        +GraphSlicer slicer
        +AnomalyDetector detector
        +AgenticInvestigator investigator
        +AdapterMaintainer maintainer
        +build_feature(entry) FeatureAsset
    }

    class AnomalyDetector {
        +inspect(entry, component_src, ui_rules, net_calls, slices) List~AnomalySignal~
    }

    class AgenticInvestigator {
        +IModelProvider model_provider
        +int max_steps
        +investigate_and_build(base_user_prompt, entry, toolkit, anomalies, network_calls, backend_slices, mode, prefused_data_dictionary, dict_context_text, unresolved_dict_codes) Tuple
        -_generate_stage2_test_cases(asset, prefused_data_dictionary, dict_context_text)
    }

    class IInvestigationToolkit {
        <<interface>>
        +codegraph_explore(query) str
        +read_code_lines(file_path, start, end) str
        +search_code(keyword, scope) str
        +get_observed_files() Set~str~
    }

    class CriticValidator {
        +verify(asset, observed_files, network_calls, backend_slices, require_test_cases) CriticReport
    }

    class AdapterMaintainer {
        +evolve_and_hot_reload(signal, sample_source, reverify_fn) PatchResult
    }

    PipelineOrchestrator --> AnomalyDetector
    PipelineOrchestrator --> AgenticInvestigator
    PipelineOrchestrator --> AdapterMaintainer
    AgenticInvestigator --> IInvestigationToolkit
    AgenticInvestigator --> CriticValidator
```

---

## 六、 落地实现状态与当前默认策略

上述双闭环自愈架构及标准 SRS 升级均已在 `case_builder/` 中完成落地（可通过 `python -m unittest discover -s case_builder/tests -v` 验证全量单元测试）：

### 各阶段落地状态
1. **Phase 1（内循环 I 原型）— ✅ 已落地**：
   * 在 `case_builder/agent/` 实现了 `LocalCodeGraphToolkit`（`codegraph_explore` / `read_code_lines` / `search_code` 沙箱工具）、`AgenticInvestigator`（`Allow-Ask` 迭代循环，默认 `--max-steps 5` 与 `--max-critic-retries 1` 探索/修正双预算解耦，单轮最多 4 并发工具调用）与 `CriticValidator`（锚点核查 + 伪用例拦截 + `grounding_score` 评分）。
2. **Phase 2（可观测与探测器）— ✅ 已落地**：
   * 上线 `AnomalyDetector`，在批量扫描时自动计算多类确定性异常信号（含零接口 / 局部 API 丢失 / 字典与规则守恒 / 孤立后端 / 薄壳与截断）并沉淀至 `all_test_cases.json` 的 `agent_metadata.anomalies_detected`；`README.md` 汇总表输出每个模块的规则数、用例数、实证分（`grounding_score`）与 `Critic` 通过轮次。
3. **Phase 3（内循环 II 自进化）— ✅ 已落地（`--self-heal` 显式开关）**：
   * 上线 `AdapterMaintainer`，针对 `ANOMALY_ZERO_API` / `ANOMALY_ZERO_UI_RULES` / `ANOMALY_ORPHAN_BACKEND` 自动生成白名单内最小补丁并追加回归单测到 `case_builder/tests/test_evolved_cases.py`，经全量 `unittest` 与热加载复核通过后继续扫描（失败则原子回滚）。
4. **标准 SRS 模板与两阶段交付 — ✅ 已落地（`--mode full | srs`）**：
   * 升级 `FeatureAsset`（支持 `SubUseCaseSpec` 4 类标准场景、菜单优先 + 子组件 Import 聚合、MyBatis XML 库表提取、确定性直通补全），支持 Stage 1（SRS 规格）与 Stage 2（可追溯测试用例）两阶段生成。
5. **实证项目记忆与自适应三速学习闭环 — ✅ 已落地**：
   * 跨页实证记忆复用（`.codegraph/project_memory.json` + `.codegraph/human_feedback.md`）、自适应早停/重试解耦及反馈账本细节，详见 **[实证项目记忆、自适应调查与三速学习闭环设计方案](05-verified-memory-and-adaptive-agent.md)**。

### 当前代码采用的默认运行策略
1. **运行期延迟 vs 准确率策略**：全链路统一走 `AgenticInvestigator`（需要单轮快速直出时传入 `--max-steps 1` 即可，已移除旧版 `--no-agentic` 双分支），且仅当 `AnomalyDetector` 检出 `HIGH` 级异常时第 1 轮才用 `reasoning_effort="none"` 先快速查工具，常规无异常页面直接 1 轮推理产出，兼顾耗时与准确率。
2. **内循环 II 自改代码权限策略**：默认关闭（`--self-heal` 默认 `False`）；显式传入 `--self-heal` 时，默认以 `--self-heal-mode patch` 导出待审阅 `.patch` 并还原工作区（仅显式传入 `--self-heal-mode apply` 时才直接热更新并保留修改），且全流程受白名单路径限制 + AST 差集安全审计 + 全量 `unittest` + 热加载复验四重门禁保护，任一环节失败立即原子回滚并熔断降级。
   > **下一代演进**：针对多仓库推广过程中暴露的“单页探针盲区”与“正则打地鼠”问题，内循环 II 的后续架构演进（全仓守恒体检 `audit` + `.casebuilder.yml` 项目方言配置 + 隔离 `git worktree` 离线 SWE-Agent 自愈环与三层硬门禁）详见 **[全仓自动体检、项目方言配置与离线沙箱自演化架构设计方案](04-autonomous-audit-and-self-evolution-architecture.md)**。
3. **模型路由与容错策略**：当前默认使用 `Qoder-dsf4.1` 单模型双模态运行（`reasoning_effort="none"` 快速探查 + 默认深度思考推理），并在 `UniversalOpenAICompatibleProvider` 内置了遇 `ReadTimeout` 或网关 `502/504` 自动降级 `reasoning_effort="low"` 重试兜底机制。
