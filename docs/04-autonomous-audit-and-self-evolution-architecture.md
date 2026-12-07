# 全仓自动体检与项目方言配置架构设计方案

> **文档状态**：✅ Phase A（`audit` + 跨栈守恒探针 + 4 套黄金基准集）与 Phase B（`.casebuilder.yml` + `profile`）已落地；早期规划的 Phase C 补丁自愈沙箱（`OfflineHealer` / `governance/` / `verify-patch`）及 MyBatis XML 专用探针（`INV-03`）已全部退役清理，产后闭环由 [便携式 4 字段规则层与 `code2req learn` 离线诊断方案](13-portable-profile-and-chronic-rule-learning.md) 承接。  
> **关联文档**：承接 [系统总体架构设计书](01-system-architecture-guide.md)、[智能体运行期自检架构](02-agentic-self-healing-architecture.md) 与 [工程全局基座与外部先验字典 SPI 扩展设计方案](03-global-baseline-and-dict-spi.md)，并与 [实证项目记忆与自适应调查方案](05-verified-memory-and-adaptive-agent.md)、[便携式规则层与离线诊断闭环方案](13-portable-profile-and-chronic-rule-learning.md) 协同。

---

## 一、 设计背景与四层职责边界

面对不同企业仓库的路由前缀、API 封装、字典调用与切片预算差异，如果仅靠单页运行期补查或在核心代码里不断堆正则，会陷入“打地鼠（Whack-a-Mole）”且缺乏跨仓回归门禁。因此系统将**结构性方言、运行时补查、离线诊断与人工把关**清晰拆分为四层（业务语义规范另由 [docs/13](13-portable-profile-and-chronic-rule-learning.md) 的 `.casebuilder/rules.yml` 承载）：

| 层次 | 负责解决什么问题 | 是否改核心源码 | 典型示例 |
| :--- | :--- | :---: | :--- |
| **Layer 0：结构性方言配置（`.casebuilder.yml`）** | 大多数项目的结构命名差异（网关前缀、字典函数名、壳组件标签、XML 后缀、噪声方法） | **否**（`code2req profile` 自动生成） | `loadDict` / `queryDictByCode`、`*_mysql.xml`、网关前缀映射 |
| **Layer 1：运行时兜底（Inner Loop I）** | 仅出现 1~2 次的页面动态写法与跨文件长链路 | **否**（多轮只读工具补查） | 复杂动态权限表达式、特殊拼装子组件、长文件尾部逻辑 |
| **Layer 2：离线体检、诊断与黄金基准门禁（`audit` + `learn`）** | 真正的通用解析/切片算法缺口、跨页高频错归因与指标退化 | **按桶归口**（A 桶改引擎 / B、C 桶写 `.casebuilder/rules.yml`） | 模板常量 URL 展开、`code2req learn` A/B/C 分桶、4 套 Golden Fixtures 回归门禁 |
| **Layer 3：人工架构把关（Human-in-the-Loop）** | 安全边界、并发原语、裁判规则（Critic/Audit）、领域模型演进 | **是**（人工主导 + 审阅合入） | 密钥脱敏规则、`CriticValidator` 校验口径、核心引擎变更 |

---

## 二、 总体架构：体检、方言配置与黄金基准门禁

整体架构在 `case_builder` 之上，将“全仓发现（`audit`）”、“结构方言降维（`profile`）”与“黄金基准回归门禁（`golden_fixtures`）”解耦为独立可验证的工程闭环：

```mermaid
flowchart TD
    classDef cfg fill:#e0f2fe,stroke:#0284c7,stroke-width:2px,color:#0c4a6e;
    classDef audit fill:#fef3c7,stroke:#d97706,stroke-width:2px,color:#78350f;
    classDef gate fill:#dcfce7,stroke:#16a34a,stroke-width:2px,color:#14532d;

    subgraph L0 ["Layer 0: 结构方言降维层 (Project Dialect & AST)"]
        direction LR
        Profiler["Phase 0 方言探测器\ncode2req profile"]:::cfg
        YamlCfg[".casebuilder.yml\n声明式结构方言契约"]:::cfg
        Engine["确定性核心引擎\nGeneric/Vue Adapter / PathNormalizer / GraphSlicer"]:::cfg
        Profiler -->|"抽样 + Audit 自验"| YamlCfg --> Engine
    end

    subgraph L1 ["Layer 1: 全仓自动发现层 (Autonomous Audit & Telemetry)"]
        direction LR
        AuditCmd["全仓体检探针\ncode2req audit (零LLM/10s级)"]:::audit
        Telemetry["产后运行遥测\nInnerLoop I 热点补查 / Critic 驳回分布"]:::audit
        Cluster["根因指纹聚类引擎\n按 impact_score 排序 Top-K"]:::audit
        Report[("audit_report.json\n指标快照 + Top-K 根因样本")]:::audit

        Engine --> AuditCmd --> Cluster
        Telemetry --> Cluster
        Cluster --> Report
    end

    subgraph L2 ["Layer 2: 黄金基准回归门禁 (Golden Benchmark Gate)"]
        direction TB
        Golden["4 套 Golden Fixtures\ncompare_audit_reports 零退化校验"]:::gate
        Human["人工审阅 / 引擎修复 / learn 分桶闭环"]:::gate
        Report --> Golden --> Human
    end
```

---

## 三、 Phase A：全仓自动体检与根因聚类体系（`case_builder audit`）

**发现问题的能力决定了自愈的天花板。** Phase A 将我们人工压测总结出的经验固化为纯本地、零 LLM 成本、10 秒级完成的正式 CLI 命令。

### 3.1 CLI 契约

```bash
# 1. 对目标工程执行纯离线全仓体检（绝不触发耗时 codegraph init）
python run_builder.py audit --project /path/to/repo --output audit_report.json

# 2. 叠加已有生成结果，一并分析 InnerLoop I 热点补查与 Critic 驳回分布
python run_builder.py audit --project /path/to/repo --assets output_cases/all_test_cases.json

# 3. 与基线报告对比并开启回归门禁
python run_builder.py audit --project /path/to/repo --baseline prev_audit.json --fail-on-regression

# 4. 批量执行 4 套黄金基准集离线回归体检
python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression
```

### 3.2 跨栈仓库级守恒不变量（Corpus-level Invariants）

区别于 `AnomalyDetector` 的单页判定，`audit` 站在**全仓库统计分布**视角，自动捕捉静默失效（注：早期依赖 MyBatis XML 扫描的 `INV-03` 抽表转化率告警已在跨栈净化中移除，避免在 Rust/Go/Python/非 MyBatis 仓库产生假高危）：

| 探针编号 | 指标名称 | 计算口径 | 默认告警阈值 | 指向的典型根因 |
| :--- | :--- | :--- | :--- | :--- |
| **INV-01** | **路由匹配与占位符退化率** | `matched_entries / entries_with_calls`；未匹配中 `{param}` 作为首段的占比 `param_prefix_ratio` | 匹配率 `< 0.50` 或 `param_prefix_ratio > 0.10` | API 常量前缀未展开、网关/ContextPath 未配置、路径归一化规则缺失 |
| **INV-02** | **图谱索引陈旧度** | 后端 Controller 文件数 vs `codegraph.db` 已索引路由数 | `controllers >= 5` 且 `routes <= 2` | `.codegraph/codegraph.db` 过期、未索引或 `project_root` 指向子目录 |
| **INV-04** | **Prompt 预算与核心代码留存率** | 单路由最大节点数 `max_call_tree_nodes`；单页最终 Prompt 字节数 `max_prompt_slice_chars`；**`controller_survival_rate`**（最终切片包含至少 1 段 depth 0/1 核心后端源码的匹配页占比） | `max_call_tree_nodes > 60` 或 `max_prompt_slice_chars > 36000` 或 `controller_survival_rate < 0.90` | 公共方法/DTO 高扇出爆炸、巨型切片独占预算饿死业务代码 |
| **INV-05** | **前端调用/薄壳异常聚合** | `ANOMALY_ZERO_API` / `ANOMALY_PARTIAL_API_LOSS` / `ANOMALY_SHELL_COMPONENT` / `ANOMALY_ORPHAN_BACKEND` 聚合计数 | 对应异常计数 `>= 1` | 局部自定义 HTTP 包装漏提取、桶文件全局注册薄壳、孤立后端路由 |
| **INV-06** | **产后运行遥测（可选）** | 读取 `all_test_cases.json`：优先从 `tool_queried_files` / `tool_calls`（`file_path`/`file`）统计主动补查热点（出现 `>= 3` 页），并统计 Critic 驳回率 | 同一类文件被 `>= 3` 个模块重复补查，或 Critic 驳回率 `> 0.30` | 静态切片系统性漏掉了某类通用文件（如全局常量、公共 Service、枚举文件） |

### 3.3 根因指纹聚类（Root-Cause Clustering）

为了防止 44 个页面报同一个错导致修复器重复劳动，`audit` 按 `(probe_id, root_cause_signature)` 对单页异常聚类并计算影响力分：

```text
impact_score = affected_entry_count * severity_weight (HIGH=3, MEDIUM=2, LOW=1)
```

典型指纹归一化规则：
- 未匹配 URL 集群：将具体末端动作替换为通配，提取前 2 段路径特征，如 `INV01_PARAM_PREFIX_URL`、`INV01_LOW_ROUTE_MATCH_RATE`；
- 预算与留存率集群：识别调用树扇出爆炸、切片超预算与核心后端代码留存率偏低（`INV04_FANOUT_OR_BUDGET_OVERFLOW`、`INV04_CONTROLLER_STARVATION`）；
- 前端调用/薄壳集群：聚合 `ANOMALY_ZERO_API`、`ANOMALY_PARTIAL_API_LOSS`、`ANOMALY_SHELL_COMPONENT` 等结构异常并指向 `client_adapter` 或 `.casebuilder.yml`。

### 3.4 `audit_report.json` 核心数据模型（`case_builder/audit/models.py`）

```python
from typing import List, Dict, Any, Optional
from pydantic import BaseModel, Field


class AuditMetrics(BaseModel):
    """仓库级聚合健康指标快照（用于基线对比与回归门禁）"""
    total_entries: int = 0
    registered_routes: int = 0
    backend_controller_files: int = 0
    zero_call_entries: int = 0
    matched_be_entries: int = 0
    matched_unique_routes: int = 0
    entries_with_tables: int = 0
    total_unique_tables: int = 0
    unique_dict_codes: int = 0
    max_call_tree_nodes: int = 0
    max_prompt_slice_chars: int = 0
    controller_survival_rate: float = 1.0
    unmatched_calls_total: int = 0
    param_prefix_unmatched_calls: int = 0
    unmatched_prefix_counts: Dict[str, int] = Field(default_factory=dict)
    anomaly_counts: Dict[str, int] = Field(default_factory=dict)


class SampleEvidence(BaseModel):
    """最小脱敏/定位样本，供人工排障或基准复现"""
    entry_title: str
    route_path: str
    component_path: str
    detail: str
    related_files: List[str] = Field(default_factory=list)


class RootCauseCluster(BaseModel):
    """按根因指纹聚类的缺陷集群"""
    cluster_id: str = Field(description="如 INV01_PARAM_PREFIX_URL")
    probe_id: str = Field(description="INV-01 / INV-02 / INV-04 / INV-05 / INV-06")
    severity: str = Field(description="HIGH | MEDIUM | LOW")
    impact_score: int = 0
    affected_entries: int = 0
    recommended_layer: str = Field(
        description="建议修复层级: DIALECT_CONFIG | ENGINE_HEAL | INDEX_REFRESH | MANUAL"
    )
    suggested_targets: List[str] = Field(
        default_factory=list,
        description="建议检查的引擎模块或配置段 (如 client_adapter, graph_slicer, .casebuilder.yml)"
    )
    summary: str
    samples: List[SampleEvidence] = Field(default_factory=list, description="最多保留 3 条代表性样本")


class AuditReport(BaseModel):
    schema_version: str = "1.0"
    project_root: str
    client_root: str
    generated_at: str
    dialect_profile_used: Optional[str] = None
    run_options: AuditRunOptions = Field(default_factory=AuditRunOptions)
    metrics: AuditMetrics
    clusters: List[RootCauseCluster] = Field(default_factory=list)
    telemetry_hotspots: List[Dict[str, Any]] = Field(default_factory=list)
```

### 3.5 脱敏黄金基准集（Golden Benchmark Fixtures）

将真实项目反复踩过的典型模式沉淀为轻量化、无业务敏感信息的微型测试工程，放置于 `case_builder/tests/golden_fixtures/`：

1. **`fixture_kb_dialect/`**（抽象自企业多模块知识库方言）：包含 `const PREFIX = '/kb/ast'` 模板拼接、`loadDict("Mod$Enum")` + `codeList`、`src/components/sys/index.js` 桶注册薄壳、`v-if="a > 0"` 按钮、独立 `v-model="form.name"`、`*_mysql.xml` 映射及超大 XML 预算压力样本。
2. **`fixture_legacy_extend/`**（抽象自传统企业管理端）：包含 `this.formlist = [...]`、`custom.js` + `index.vue` 新增/编辑双声明去重、`ExtendController` 继承型路由、`@RequestMapping` + `.do` 后缀。
3. **`fixture_vue3_modern/`**：包含 `<script setup>`、Vue 3 `reactive`/`ref` `rules`、默认导出 + 命名空间 API 导入、多路由复用组件。
4. **`fixture_precision_guard/`**：负面精确率防误报上限基准，校验 `max_metrics` 防止正则过度扩张误提取假 API 调用或错误路由。

每个 fixture 附带一份 `expected_baseline.json`（最低指标下限），作为 CI 回归门禁的**零退化基准尺**。

---

## 四、 Phase B：项目方言声明式配置与 Phase 0 自动适配（`.casebuilder.yml`）

### 4.1 设计目标：把“改引擎代码”降维为“生成项目配置”

大多数新项目的“盲点”并不是算法错了，而是**命名约定与二次封装方言不同**。通过在目标仓库根目录（或 `--profile <path>`）支持只读声明式配置文件 `.casebuilder.yml`，让 `VueAdapter`、`PathNormalizer`、`GraphSlicer` 和 `BaselineDistiller` 从配置读取方言参数，无需改动 `case_builder` 核心源码。

### 4.2 `.casebuilder.yml` 完整契约（Schema v1）

```yaml
# .casebuilder.yml (由 case_builder profile 自动探测生成，支持人工微调)
version: 1

project:
  client_dir: "web"                         # 前端相对目录（可选，覆盖自动探测）
  framework: "vue"
  include_patterns: []
  exclude_patterns: ["/sys/", "/demo"]      # 过滤通用框架底座或示例页
  ignore_path_patterns: ["**/mock/**"]      # 忽略特定路径模式（图谱切片与探索共享）

routing:
  gateway_prefixes:                         # 额外网关/微服务前缀剥离
    - "/svc-prefix"
    - "/api"
  context_paths: []                         # 后端 ContextPath 补齐/剥离
  strip_suffixes: [".do", ".action"]        # 请求后缀归一化
  api_prefix_var_names: ["PREFIX", "BASE_URL", "API_PREFIX"]
  ignore_unmatched_prefixes:                # 跨服务公共网关路由豁免（不计入未匹配告警）
    - "/common/workflowCall"

ui_extraction:
  field_config_files: ["custom.js", "custom.ts", "config.js", "rules.js"]
  dict_call_functions:                      # 动态加载字典的函数名
    - "loadDict"
    - "queryDictByCode"
    - "getDictByType"
  dict_code_arg_keys: ["codeList", "dictCodes", "dicCode", "dictCode", "dictType"]
  shell_component_tags: ["x-page", "lowcode-page"]
  component_barrel_globs:                   # 全局/批量组件注册桶文件
    - "src/components/**/index.js"
    - "src/components/**/index.ts"

backend_slicing:
  xml_vendor_suffixes: ["_mysql", "_oracle", "_pg", "_dm", "_kingbase"]
  noise_methods: ["success", "fail", "getNamespace", "info", "debug", "error"]
  max_slice_nodes: 35
  max_prompt_slice_chars: 18000
  max_single_snippet_chars: 4000
  explore_backend: "sqlite"                 # 图谱探索后端: sqlite | cli

baseline:
  extra_guard_globs: []
  extra_backend_config_globs: []
  extra_redact_keys: ["appSecret", "sm4Key"]
```

### 4.3 Phase 0 方言自动探测闭环（`case_builder profile`）

接入一个全新仓库时，用户只需执行一次：

```bash
python run_builder.py profile --project /path/to/new_repo --write
```

执行流程（**仅 1 次受限 LLM 调用 + 纯本地 `audit` 闭环验证**）：
1. **初始体检**：先以默认配置跑一遍 `audit`（记为 `before_metrics`）。
2. **高信噪比抽样**：从仓库抽样最具代表性的文件（路由入口、`vue.config.js`/`vite.config.*`、`src/api/` 封装文件、零调用或薄壳入口组件、后端配置/映射文件名列表）。
3. **LLM 提炼草案**：提示模型基于真实抽样片段输出严格符合 `ProjectDialectProfile` Schema 的 `.casebuilder.yml` 候选（严禁凭空编造未出现在样本中的配置）。
4. **本地闭环复验**：加载候选 `.casebuilder.yml` 重跑一遍 `audit`（记为 `after_metrics`），对比指标：
   - 仅保留使指标**严格改善且无退化**的配置段；
   - 若 `--write` 启用，将验证后的 `.casebuilder.yml` 与改善摘要写入目标仓库（供团队提交到目标仓或本地复用）。

### 4.4 与现有代码的兼容策略及 AST 渐进迁移

- **100% 向后兼容**：目标仓库无 `.casebuilder.yml` 时，所有模块使用默认 `ProjectDialectProfile()`，既有行为与全量回归单测完全不受影响。
- **渐进式 AST 替代高风险正则（已落地并持续扩展）**：针对 `vue_adapter.py` 中最容易因语法变体失效的逻辑——① JS/TS 常量与 API URL 表达式解析、② `<script>` 导出对象与对象数组提取、③ ES Module `import`/`export` 组件注册追踪、④ 函数边界内 HTTP 调用定位——已落地 `case_builder/client/js_ast.py`（基于 `tree-sitter-typescript`，同时兼容 JS/TS/TSX），并保留正则作为零依赖兜底。

---

## 五、 分阶段落地状态与验收标准

| 阶段 | 核心模块 | 交付能力 | 阶段验收标准（Definition of Done） |
| :--- | :--- | :--- | :--- |
| **Phase A：全仓体检与黄金基准**（✅ 已落地） | `case_builder/audit/`（`models.py`、`probes.py`、`clustering.py`、`runner.py`）<br>`case_builder/tests/golden_fixtures/`<br>`case_builder/cli.py` `audit` 子命令 | `code2req audit` 纯离线 10 秒体检 + 跨栈守恒探针 + 根因聚类 Top-K + 4 套脱敏黄金基准仓 + `--fail-on-regression` | 1. 跑 `audit` 对多栈目标仓输出完整 `audit_report.json`，无 LLM 调用。<br>2. 4 套 Golden Fixtures 零退化回归门禁全绿。<br>3. 全量 `pytest -q` 通过。 |
| **Phase B：项目方言配置与自动探测**（✅ 已落地） | `case_builder/profile/`（`schema.py`、`loader.py`、`profiler.py`）<br>`VueAdapter` / `PathNormalizer` / `GraphSlicer` / `BaselineDistiller` 接入配置<br>`case_builder/cli.py` `profile` 子命令 | `.casebuilder.yml` 声明式契约 + `code2req profile` 自动采样生成与 `audit` 自验闭环 | 1. 无 `.casebuilder.yml` 时 100% 向后兼容现有行为。<br>2. 自定义方言工程仅靠 `.casebuilder.yml`（零改引擎代码）即可完成提取。<br>3. `profile` 可端到端生成并通过 `audit` 校验。 |

> 注：后续演进中，项目语义规范与产后高频错闭环已统一收敛至 [docs/13](13-portable-profile-and-chronic-rule-learning.md) 的 **4 字段扁平规则层（`.casebuilder/rules.yml`）** 与 **只读离线诊断器（`code2req learn`）**。

---

## 六、 风险与边界说明

1. **并非所有问题都应自动配置化**：并发锁竞争、原子落盘协议、安全脱敏边界、业务 SRS 模板定义属于架构决策与安全底座，`audit` 会将此类问题标记为 `recommended_layer = "MANUAL"` 交由人工处理。
2. **避免过度配置化导致配置膨胀**：`.casebuilder.yml` 仅承载“不同企业项目间必然变化的命名与约定参数”（约 15~20 个字段），不试图把任意代码逻辑塞进 YAML DSL。
3. **与 CodeGraph 上游能力的协同**：当后端路由解析本身缺失（如新后端框架或动态代理路由未被 `codegraph.db` 索引）时，归属上游 CodeGraph 索引能力范畴，`audit` 仅通过 `INV-02` 明确识别边界并提示刷新或补充上游提取器，避免在 `case_builder` 层做无意义的正则堆砌。
