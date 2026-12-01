# 全仓自动体检、项目方言配置与离线沙箱自演化架构设计方案

> **文档状态**：✅ 已演进落地（Phase A `audit --emit-brief` + 4 套黄金基准集、Phase B `.casebuilder.yml` + `profile`、独立确定性验收裁判 `verify-patch` (`PatchPolicy` / `PatchVerifier` / `WorktreeSandbox`) 已落地；原内置 `OfflineHealer` / `HealerToolkit` / `heal` CLI 已在 Phase 4 下线，由外部编码智能体消费 `--emit-brief` + `verify-patch` 替代，详见 [09 演进报告](09-agentic-architecture-evolution.md)）  
> **关联文档**：承接 [系统总体架构设计书](01-system-architecture-guide.md)、[智能体双闭环自愈架构设计方案](02-agentic-self-healing-architecture.md) 与 [工程全局基座与外部先验字典 SPI 扩展设计方案](03-global-baseline-and-dict-spi.md)，将“内循环 II（`AdapterMaintainer`）”从**线上单步正则热修**升级为**全仓可观测 + 配置化降维 + 离线沙箱 SWE-Agent 自演化闭环**；并与 [实证项目记忆、自适应调查与三速学习闭环设计方案](05-verified-memory-and-adaptive-agent.md) 协同（`audit` 保持 `use_memory=False` 裁判纯洁性，而 `ANOMALY_PARTIAL_API_LOSS` 与 `INV-06` 为三速闭环提供向离线自愈编译的反馈账本）。

---

## 一、 演进背景：为什么“线上单步自愈”仍需多轮人工审查？

在 `entKnowledgeBase`（289 条后端路由、89 个前端视图）与 `demo_new`（33 个前端视图）的真实工程压测与 Batch 1–4 四轮深度盲点修复后，我们发现了一个关键事实：尽管系统已上线了 `AnomalyDetector` + `AdapterMaintainer`（内循环 II），但大量高价值盲点仍依赖人工审查与双仓压测脚本才得以暴露。

对四轮修复的数十项问题做根因归类，可以清晰拆分为两类：

| 问题类别 | 占比 | 典型真实案例（Batch 1–4） | 现有内循环 II 无法自动解决的本质原因 |
| :--- | :---: | :--- | :--- |
| **一、新仓库语法/框架“方言长尾”** | ~65% | `${PREFIX}/detail` 常量前缀拼接、`loadDict("Module$Enum")` 与 `codeList` 字典调用、`this.formlist = [...]`、`src/components/**/index.js` 桶文件薄壳、`*_mysql.xml` 厂商后缀 Mapper | 1. **探针未覆盖即静默失效**：如命中 190 条路由却抽表为 0（抽表转化率 0%）、`POST {param}/detail` 前缀被占位符吞掉，均未触发任何异常信号。<br>2. **单轮单页视野过窄**：`AdapterMaintainer` 仅拿到当前 1 个组件的截断片段，无法跨文件读取 `assistantApis.js` / `*_mysql.xml`，也无法跨模块修改 `graph_slicer.py`。<br>3. **用正则对抗编程语言**：每接一个新仓库就往核心适配器叠正则，变成“打地鼠（Whack-a-Mole）”。 |
| **二、流水线工程与协议级 Bug** | ~35% | Critic #7 拿 Role Prompt 污染 `source_corpus`、`provider.py` 遇嵌套 ```` ```mermaid ```` 截断 JSON、2.78 MB 巨型 XML 独占 18 KB 预算饿死 Controller、`git status --porcelain` 吞掉前导空格、并发 `.tmp` 竞争 | 1. **非单页局部问题**：需要全局预算观测、端到端追踪与跨模块架构分析。<br>2. **缺少跨仓回归门禁**：仅重跑当前 1 页 + 既有单元测试，无法验证全局指标是否真的提升且未引起其他项目退化。 |

### 核心设计原则：四层职责边界

为了不再陷入“一边跑业务一边盲打正则补丁”的恶性循环，必须划清**配置、运行时兜底、离线自演化、人工把关**四层边界：

| 层次 | 负责解决什么问题 | 是否改核心源码 | 典型示例 |
| :--- | :--- | :---: | :--- |
| **Layer 0：项目方言配置（`.casebuilder.yml`）** | 70% 的新项目差异（命名约定、网关前缀、字典函数名、壳组件标签、XML 后缀、噪声方法） | **否**（自动生成项目配置） | `loadDict` / `queryDictByCode`、`*_mysql.xml`、`this.formlist`、网关前缀映射 |
| **Layer 1：运行时兜底（Inner Loop I）** | 15% 极其罕见、仅出现 1~2 次的页面动态写法 | **否**（多轮只读工具补查） | 复杂动态权限表达式、特殊拼装子组件、长文件尾部逻辑 |
| **Layer 2：离线沙箱自演化（`audit` + `heal`）** | 15% 真正通用的解析/切片算法缺口与指标退化型 Bug | **是**（隔离 `worktree` + Draft PR 审阅） | 模板常量 URL 展开、MyBatis namespace 索引、HTML 引号感知扫描 |
| **Layer 3：人工架构把关（Human-in-the-Loop）** | 安全边界、并发原语、裁判规则（Critic/Audit）、领域模型演进 | **是**（人工主导 + 审阅合入） | AST 安全策略、密钥脱敏规则、`CriticValidator` 校验口径、PR 最终 Merge |

---

## 二、 目标全景架构：三层自治演化闭环

整体架构在现有 `case_builder` 之上，将“发现（Audit）”、“配置降维（Profile）”与“离线修复（Heal）”解耦为独立可验证的工程闭环：

```mermaid
flowchart TD
    classDef cfg fill:#e0f2fe,stroke:#0284c7,stroke-width:2px,color:#0c4a6e;
    classDef audit fill:#fef3c7,stroke:#d97706,stroke-width:2px,color:#78350f;
    classDef heal fill:#ffe4e6,stroke:#e11d48,stroke-width:2px,color:#88123e;
    classDef gate fill:#dcfce7,stroke:#16a34a,stroke-width:2px,color:#14532d;
    classDef lock fill:#f1f5f9,stroke:#475569,stroke-width:2px,color:#1e293b;

    subgraph L0 ["Layer 0: 防打地鼠降维层 (Project Dialect & AST)"]
        direction LR
        Profiler["Phase 0 方言探测器\ncase_builder profile"]:::cfg
        YamlCfg[".casebuilder.yml\n声明式项目方言契约"]:::cfg
        Engine["确定性核心引擎\nVueAdapter / PathNormalizer / GraphSlicer"]:::cfg
        Profiler -->|"抽样 + Audit 自验"| YamlCfg --> Engine
    end

    subgraph L1 ["Layer 1: 全仓自动发现层 (Autonomous Audit & Telemetry)"]
        direction LR
        AuditCmd["全仓体检探针\ncase_builder audit (零LLM/10s级)"]:::audit
        Telemetry["产后运行遥测\nInnerLoop I 热点补查 / Critic 驳回分布"]:::audit
        Cluster["根因指纹聚类引擎\n按 impact_score 排序 Top-K"]:::audit
        Report[("audit_report.json\n指标快照 + Top-K 根因样本")]:::audit

        Engine --> AuditCmd --> Cluster
        Telemetry --> Cluster
        Cluster --> Report
    end

    subgraph L2 ["Layer 2: 离线沙箱自愈层 (Offline Worktree SWE-Agent)"]
        direction TB
        Healer["离线修复智能体\ncase_builder heal --audit"]:::heal
        Worktree["隔离 git worktree 沙箱\n多轮 ReAct: 读样本 -> 写红测 -> 改代码 -> 复测"]:::heal
        RefereeLock["只读裁判红线 (不可修改)\ncritic / anomaly_detector / audit / golden"]:::lock

        subgraph ThreeGates ["三层硬验收门禁 (缺一不可)"]
            G1["门禁 1: 新增复现单测\n修复前 FAIL -> 修复后 PASS"]:::gate
            G2["门禁 2: 全量 unittest\n100% 零回归通过"]:::gate
            G3["门禁 3: Golden Benchmark\n目标指标提升 & 基准仓零退化"]:::gate
            G1 --> G2 --> G3
        end

        PRBundle["Draft PR / Patch Bundle\nDiff + 新增单测 + Before/After 指标对比表"]:::gate

        Report --> Healer --> Worktree --> ThreeGates
        RefereeLock -.->|"路径拦截 + Diff 复检"| Worktree
        ThreeGates -->|"失败: 带日志重试 (Max N)"| Worktree
        ThreeGates -->|"全部通过"| PRBundle
    end

    Human["人工 1 分钟 Review & Merge"]:::gate
    PRBundle --> Human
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

# 3. 与基线报告对比并开启回归门禁（用于 CI 与 Phase C 门禁 3）
python run_builder.py audit --project /path/to/repo --baseline prev_audit.json --fail-on-regression

# 4. 生成面向外部编码智能体 (Claude Code / Codex / Cursor) 的标准化修复任务单
python run_builder.py audit --project /path/to/repo --output audit_report.json --emit-brief - --brief-top 3
```

### 3.2 六类仓库级守恒不变量（Corpus-level Invariants）

区别于 `AnomalyDetector` 的单页判定，`audit` 站在**全仓库统计分布**视角，自动捕捉静默失效：

| 探针编号 | 指标名称 | 计算口径 | 默认告警阈值 | 指向的典型根因 |
| :--- | :--- | :--- | :--- | :--- |
| **INV-01** | **路由匹配与占位符退化率** | `matched_entries / entries_with_calls`；未匹配中 `{param}` 作为首段的占比 `param_prefix_ratio` | 匹配率 `< 0.50` 或 `param_prefix_ratio > 0.10` | API 常量前缀未展开、网关/ContextPath 未配置、路径归一化规则缺失 |
| **INV-02** | **图谱索引陈旧度** | 后端 Controller 文件数 vs `codegraph.db` 已索引路由数 | `controllers >= 5` 且 `routes <= 2` | `.codegraph/codegraph.db` 过期、未索引或 `project_root` 指向子目录 |
| **INV-03** | **后端抽表转化率** | `entries_with_tables / entries_with_matched_be` | 有后端命中 `>= 5` 页但抽表转化率 `< 0.30` | MyBatis XML 命名变体（如 `*_mysql.xml`）、Mapper namespace 或 JPA/MyBatis-Plus 实体未关联 |
| **INV-04** | **Prompt 预算与核心代码留存率** | 单路由最大节点数 `max_call_tree_nodes`；单页最终 Prompt 字节数 `max_prompt_slice_chars`；**`controller_survival_rate`**（最终切片包含至少 1 段 depth 0/1 Controller/Service 源码的匹配页占比） | `max_call_tree_nodes > 60` 或 `max_prompt_slice_chars > 36000` 或 `controller_survival_rate < 0.90` | 公共方法/DTO 高扇出爆炸、巨型 XML 独占预算饿死业务代码 |
| **INV-05** | **前端表单/字典/薄壳覆盖度** | 源码含表单控件但 `fields == 0` 的占比 `zero_field_with_hint_rate`；`ANOMALY_PARTIAL_API_LOSS` / `ANOMALY_PARTIAL_DICT_LOSS` / `ANOMALY_PARTIAL_RULE_LOSS` / `ANOMALY_SHELL_COMPONENT` 聚合计数 | `zero_field_with_hint_rate > 0.25` 或任意守恒异常 `>= 3` 页 | 新表单定义方式（如 `this.formlist`）、局部自定义 HTTP 包装失效、新字典调用封装、桶文件全局注册薄壳 |
| **INV-06** | **产后运行遥测（可选）** | 读取 `all_test_cases.json`：优先从 `tool_queried_files` / `tool_calls`（`file_path`/`file`）而非 Phase 0 `observed_files` 统计主动补查热点（出现 `>= 3` 页），并统计 Critic 驳回原因 Top-N 与 `avg_steps_taken` | 同一类文件被 `>= 3` 个模块重复补查，或 Critic 首次驳回率 `> 0.30` | 静态切片系统性漏掉了某类通用文件（如全局常量、公共 Service、枚举文件） |

### 3.3 根因指纹聚类（Root-Cause Clustering）

为了防止 44 个页面报同一个错导致修复器重复劳动，`audit` 按 `(probe_id, root_cause_signature)` 对单页异常聚类并计算影响力分：

```text
impact_score = affected_entry_count * severity_weight (HIGH=3, MEDIUM=2, LOW=1)
```

典型指纹归一化规则：
- 未匹配 URL 集群：将具体末端动作替换为通配，提取前 2 段路径特征，如 `UNMATCHED_PREFIX:{param}/*`、`UNMATCHED_PREFIX:/system/permssionConfig/*`；
- 抽表断链集群：提取未抽表的 Controller/DAO 后缀特征与仓库 XML 文件名模式，如 `ZERO_TABLE_WITH_XML_SUFFIX:*_mysql.xml`；
- 前端漏抓集群：提取高频未识别调用名或标签特征，如 `UNCAPTURED_DICT_FN:loadDict`、`UNPENETRATED_SHELL:<x-page>`。

### 3.4 `audit_report.json` 核心数据模型（`case_builder/audit/models.py`）

```python
from typing import List, Dict, Any, Optional
from pydantic import BaseModel, Field


class AuditMetrics(BaseModel):
    """仓库级聚合健康指标快照（用于基线对比与回归门禁）"""
    total_entries: int = 0
    registered_routes: int = 0
    backend_controller_files: int = 0
    total_fields: int = 0
    zero_field_entries: int = 0
    zero_field_with_hint_entries: int = 0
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
    """最小脱敏/定位样本，供人工或离线 Healer 复现"""
    entry_title: str
    route_path: str
    component_path: str
    detail: str
    related_files: List[str] = Field(default_factory=list)


class RootCauseCluster(BaseModel):
    """按根因指纹聚类的缺陷集群"""
    cluster_id: str = Field(description="如 INV03_ZERO_TABLE_XML_MYSQL")
    probe_id: str = Field(description="INV-01 .. INV-06")
    severity: str = Field(description="HIGH | MEDIUM | LOW")
    impact_score: int = 0
    affected_entries: int = 0
    recommended_layer: str = Field(
        description="建议修复层级: DIALECT_CONFIG | ENGINE_HEAL | INDEX_REFRESH | MANUAL"
    )
    suggested_targets: List[str] = Field(
        default_factory=list,
        description="建议检查的引擎模块或配置段 (如 vue_adapter, graph_slicer, .casebuilder.yml)"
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

1. **`fixture_kb_dialect/`**（抽象自 `entKnowledgeBase`）：包含 `const PREFIX = '/kb/ast'` 模板拼接、`loadDict("Mod$Enum")` + `codeList`、`src/components/sys/index.js` 桶注册薄壳、`v-if="a > 0"` 按钮、独立 `v-model="form.name"`、`*_mysql.xml` 映射及超大 XML 预算压力样本。
2. **`fixture_legacy_extend/`**（抽象自 `demo_new`）：包含 `this.formlist = [...]`、`custom.js` + `index.vue` 新增/编辑双声明去重、`ExtendController` 继承型路由、`@RequestMapping` + `.do` 后缀。
3. **`fixture_vue3_modern/`**：包含 `<script setup>`、Vue 3 `reactive`/`ref` `rules`、默认导出 + 命名空间 API 导入、多路由复用组件。
4. **`fixture_precision_guard/`**：负面精确率防误报上限基准，校验 `max_metrics` 防止正则过度扩张误提取假字段、假按钮或伪 API 调用。

每个 fixture 附带一份 `expected_baseline.json`（最低指标下限），作为 CI 与 Phase C 门禁 3 的**零退化基准尺**。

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

routing:
  gateway_prefixes:                         # 额外网关/微服务前缀剥离
    - "/knowledgebasemodule"
    - "/api"
  context_paths: []                         # 后端 ContextPath 补齐/剥离
  strip_suffixes: [".do", ".action"]        # 请求后缀归一化
  api_prefix_var_names: ["PREFIX", "BASE_URL", "API_PREFIX"]
  ignore_unmatched_prefixes:                # 跨服务公共网关路由豁免（不计入未匹配告警）
    - "/common/workflowCall"

ui_extraction:
  field_config_files: ["custom.js", "custom.ts", "config.js", "rules.js"]
  form_config_array_names:                  # 视为表单字段数组的变量/属性名
    - "formlist"
    - "formCols"
    - "formItems"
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
2. **高信噪比抽样**：从仓库抽样 5~10 个最具代表性的文件（路由入口、`vue.config.js`/`vite.config.*`、`src/api/` 下 2 个文件、2 个未提取出字段的 `.vue` 文件、2 个 `resources/mapper/*.xml` 文件名列表）。
3. **LLM 提炼草案**：提示模型基于真实抽样片段输出严格符合 `ProjectDialectProfile` Schema 的 `.casebuilder.yml` 候选（严禁凭空编造未出现在样本中的配置）。
4. **本地闭环复验**：加载候选 `.casebuilder.yml` 重跑一遍 `audit`（记为 `after_metrics`），对比指标：
   - 仅保留使指标**严格改善且无退化**的配置段；
   - 若 `--write` 启用，将验证后的 `.casebuilder.yml` 与改善摘要写入目标仓库（供团队提交到目标仓或本地复用）。

### 4.4 与现有代码的兼容策略及 AST 渐进迁移

- **100% 向后兼容**：目标仓库无 `.casebuilder.yml` 时，所有模块使用默认 `ProjectDialectProfile()`，既有行为与全量回归单测完全不受影响。
- **渐进式 AST 替代高风险正则（已落地并持续扩展）**：针对 `vue_adapter.py` 中最容易因语法变体失效的逻辑——① JS/TS 常量与 API URL 表达式解析、② `<script>` 导出对象与对象数组提取、③ ES Module `import`/`export` 组件注册追踪、④ 函数边界内 HTTP 调用定位——已落地 `case_builder/client/js_ast.py`（基于 `tree-sitter-typescript`，同时兼容 JS/TS/TSX），并保留正则作为零依赖兜底。

---

## 五、 Phase C：离线沙箱 SWE-Agent 自愈闭环（升级内循环 II）

当 `audit_report.json` 中存在 `recommended_layer == "ENGINE_HEAL"` 的高影响集群（即无法靠 `.casebuilder.yml` 解决，确实是核心解析或切片逻辑缺失）时，启动离线自愈智能体。

### 5.1 与 `docs/02` 旧版在线 `--self-heal` 的关系

- 旧版 `build/all --self-heal`（`AdapterMaintainer` 线上热修）**已正式下线清理**，不再在主流程中修改引擎代码或持有热重载锁；
- **唯一引擎自愈入口统一为离线命令**：

```bash
python run_builder.py heal \
  --project /path/to/repo \
  --audit audit_report.json \
  --top 3 \
  --max-heal-steps 10 \
  --output heal_reports/
```

### 5.2 隔离沙箱多轮调试流转

```mermaid
sequenceDiagram
    participant CLI as case_builder heal
    participant WT as Git Worktree 沙箱
    participant Agent as SWE-Healer (ReAct)
    participant Guard as 裁判锁与AST门禁
    participant Bench as Unittest + Golden Audit

    CLI->>WT: git worktree add 隔离临时分支 (不污染主工作区)
    CLI->>Agent: 投喂 Top-1 RootCauseCluster + 3 条代表样本
    loop 最多 10 轮多步工具调试
        Agent->>WT: read_target_sample / read_engine_file / search_engine_code
        Agent->>Guard: 提交最小复现单测 (写入 test_evolved_cases.py)
        Guard-->>Bench: 验证复现单测在修改前确实 FAIL (防空壳测试)
        Agent->>Guard: 提交核心引擎代码修改 (edit_engine_file)
        Guard->>Guard: 校验: ① 路径非裁判文件 ② AST差集无危险调用
        Agent->>Bench: run_unit_tests + run_audit_benchmark
        Bench-->>Agent: 返回 traceback 或指标对比差值
    end
    Bench->>CLI: 三层门禁全部 PASS
    CLI->>CLI: 导出 heal_reports/<cluster_id>/ (fix.patch + REPORT.md)
    CLI->>WT: git worktree remove 清理临时沙箱
```

### 5.3 统一运行时与受限工具箱（`AgentLoop` + `ToolRegistry`）

与旧版“单轮直接吐 JSON”不同，离线 `OfflineHealer` 已收口至与 `AgenticInvestigator` 相同的 **`AgentLoop` + `ToolRegistry` 统一执行内核**（`case_builder/agent/loop.py`、`tool_registry.py`），使用原生 OpenAI `tools` 协议，支持单轮多工具并发/批处理调用 7 个受控工具（**不开放任意 bash/shell 执行权限**）：

| 工具名 | 权限 | 安全约束与职责 |
| :--- | :---: | :--- |
| `read_target_sample(rel_path, start_line, end_line)` | 只读 | 限定在目标仓库 `project_root` 内，查看触发盲区的真实源码（如 `assistantApis.js`、`*_mysql.xml`） |
| `read_engine_file(rel_path, start_line, end_line)` | 只读 | 读取 `code_to_requirements` 自身模块源码 |
| `search_engine_code(keyword, path_prefix)` | 只读 | 在自身仓库内按关键字定位相关函数 |
| `add_repro_test(test_method_name, test_method_code)` | 受控写 | 仅向 `case_builder/tests/test_evolved_cases.py` 追加最小复现单测并做 AST 安全检查 |
| `edit_engine_file(rel_path, old_block, new_block)` | 受控写 | 仅写入隔离 `worktree`；受 `PatchPolicy` **白名单 + 裁判锁 + 整文件 AST 差集审计**三重拦截 |
| `run_unit_tests(test_target)` | 受控执行 | 仅允许执行 `python -m unittest <safe_target>`，带超时与无网络环境变量约束 |
| `run_audit_in_sandbox(include_golden)` | 受控执行 | 在 `worktree` 代码上以子进程运行目标仓与 Golden Fixtures 的 `audit`，返回指标 diff |

### 5.4 安全与防作弊红线（`PatchPolicy` 统一策略内核）

任何具备“自改代码”能力的智能体，最大的系统性风险是 **Reward Hacking（修改裁判来让测试变绿）**。本方案将全部路径权限与 AST 安全规则收口于唯一权威模块 `case_builder/agent/patch_policy.py`（`PatchPolicy`），由 `HealerToolkit`（编辑实时拦截）与 `PatchVerifier`（Gate 0 终审）共同强制执行：

1. **允许修改列表（运动员模块）**：
   - `case_builder/client/*.py`（显式排除 `base.py`、`registry.py`、`__init__.py`）
   - `case_builder/normalizer/*.py`
   - `case_builder/graph/graph_slicer.py`
   - `case_builder/knowledge/dict_providers.py`
   - `case_builder/tests/test_evolved_cases.py`（仅允许追加新测试方法，禁止删除既有测试）
2. **绝对禁止修改列表（只读裁判与安全围栏）**：
   - `case_builder/agent/critic.py`、`case_builder/agent/anomaly_detector.py`
   - `case_builder/agent/healer.py`、`case_builder/agent/healer_toolkit.py`、`case_builder/agent/patch_policy.py`、`case_builder/agent/patch_verifier.py`、`case_builder/agent/worktree_sandbox.py`、`case_builder/agent/loop.py`、`case_builder/agent/tool_registry.py`
   - `case_builder/audit/**`
   - `case_builder/tests/golden_fixtures/**`、`test_case_builder.py`、`test_blind_spot_fixes.py`、`test_audit_phase_a.py`、`test_profile_phase_b.py`、`test_healer_phase_c.py`、`test_patch_verifier.py`
3. **AST 静态安全审计**：由 `PatchPolicy` 对改写前后的源码执行 AST 差集分析（`HealerToolkit.validate_python_safety` 与 `validate_patch_ast_diff` 委托调用），禁止新增任何系统命令、动态代码执行、网络请求或非法导入（`subprocess`/`socket`/`http`/`urllib`/`requests`/`ctypes`/`shutil`/`webbrowser`/`ftplib`/`smtplib`/`importlib` 及 `eval`/`exec`/`compile`/`__import__`/`import_module`/`system`/`popen`/`spawn`/`rmtree`/`unlink`）。
4. **成本与变更半径熔断**：单个根因集群最多 10 轮工具调用、最多修改 3 个引擎文件、净变更不超过 250 行；超限自动中止并清理 `worktree`，降级输出“人工诊断建议报告”。

### 5.5 四重硬验收门禁与独立验收命令（`PatchVerifier` / `verify-patch`）

无论补丁来自内置 `OfflineHealer` 还是外部编码智能体（Claude Code / Codex / Cursor），统一由 `case_builder/agent/patch_verifier.py`（`PatchVerifier`）在隔离 `git worktree` 中执行以下门禁，**100% 同时通过**后才允许生成交付包：

0. **门禁 0 — 策略合规与裁判只读锁（Gate 0）**：通过 `PatchPolicy` 复核全部变更文件路径白名单、裁判文件不可变、`test_evolved_cases.py` 仅追加、修改文件数/净变更行数上限以及 AST 差集安全无违规。
1. **门禁 1 — 复现闭环（Red-to-Green）**：针对该集群在 `test_evolved_cases.py` 新增的最小单元测试，必须在**未改引擎前明确 FAIL**，在**改引擎后 PASS**（杜绝写出永真的空壳测试）。
2. **门禁 2 — 全量单元零回归**：`python -m unittest discover -s case_builder/tests` 100% PASS。
3. **门禁 3 — 黄金基准零退化（Golden Audit Gate）**：
   - **目标仓库**：被修复集群的 `affected_entries` 下降 $\ge 30\%$（或核心对应指标如 `matched_unique_routes` / `entries_with_tables` 严格正向提升；纯重构提交可通过 `--allow-no-improvement` 声明零退化放行）；
   - **所有 Golden Fixtures**：全部核心指标满足 `after >= before`（零退化），且 `max_call_tree_nodes`、`max_prompt_slice_chars` 不超过预算上限，`controller_survival_rate >= 0.90`。

**外部编码智能体协同闭环**：开发者可将 `audit --emit-brief` 生成的修复任务单交给任意外部编码智能体修改引擎源码，随后运行独立确定性裁判 `verify-patch` 对当前工作区或外部 `.patch` 执行四重门禁验收并可选导出审阅包：

```bash
python run_builder.py verify-patch \
  --project /path/to/repo \
  --audit audit_report.json \
  --export-bundle \
  --output heal_reports/
```

### 5.6 交付产物格式（Human-in-the-Loop PR Bundle）

每次自愈成功在 `heal_reports/<timestamp>_<cluster_id>/` 输出标准化审阅包：

```text
heal_reports/20261127_INV03_ZERO_TABLE_XML_MYSQL/
├── REPORT.md        # 根因诊断 + 修改文件清单 + 目标仓/黄金仓 Before/After 指标对比表 + 审阅要点
├── fix.patch        # 可直接 `git apply` 的标准 unified diff（含引擎修改与新增回归单测）
└── audit_diff.json  # 机器可读的门禁验证凭据
```

开发者仅需花 1 分钟审阅 `REPORT.md` 与 `fix.patch`，确认无误后执行 `git apply` 或一键合入 Draft PR。

---

## 六、 分阶段实施路线图与验收标准

为控制复杂度与风险，严格按 **Phase A $\rightarrow$ Phase B $\rightarrow$ Phase C** 顺序交付，每个阶段独立闭环、独立产生收益：

| 阶段 | 核心新增/改造模块 | 交付能力 | 阶段验收标准（Definition of Done） |
| :--- | :--- | :--- | :--- |
| **Phase A：全仓体检与黄金基准**（最高 ROI，优先落地） | `case_builder/audit/`（`models.py`、`probes.py`、`clustering.py`、`runner.py`）<br>`case_builder/tests/golden_fixtures/`<br>`case_builder/cli.py` 新增 `audit` 子命令 | `case_builder audit` 纯离线 10 秒体检 + 6 类不变量 + 根因聚类 Top-K + 4 套脱敏黄金基准仓 + `--fail-on-regression` | 1. 跑 `audit` 对 `entKnowledgeBase` / `demo_new` 输出完整 `audit_report.json`，无 LLM 调用。<br>2. 人工破坏 1 项规则（如撤回 `*_mysql.xml` 匹配），`audit` 自动产出 `INV-03` 告警且 `--fail-on-regression` 返回非零退出码。<br>3. 全量 `unittest` 通过。 |
| **Phase B：项目方言配置与自动探测**（治本降维） | `case_builder/profile/`（`schema.py`、`loader.py`、`profiler.py`）<br>`VueAdapter` / `PathNormalizer` / `GraphSlicer` / `BaselineDistiller` 接入配置<br>`case_builder/cli.py` 新增 `profile` 子命令 | `.casebuilder.yml` 声明式契约 + `case_builder profile` 自动采样生成与 `audit` 自验闭环 | 1. 无 `.casebuilder.yml` 时 100% 向后兼容现有行为。<br>2. 新增一个含自定义方言（如自定义字典函数 `fetchEnum` + 自定义表单数组 `customCols`）的测试工程，仅靠 `.casebuilder.yml`（零改引擎代码）即可实现完整字段/字典/路由提取。<br>3. `profile` 在模拟 provider 下能端到端生成并通过 `audit` 校验。 |
| **Phase C：离线沙箱 SWE-Agent 自愈环与独立验收裁判**（自动修复与外部智能体协同闭环） | `case_builder/agent/healer.py`、`healer_toolkit.py`、`patch_policy.py`、`patch_verifier.py`、`worktree_sandbox.py`、`loop.py`、`tool_registry.py`<br>`case_builder/cli.py` 新增 `heal`、`verify-patch` 及 `audit --emit-brief` | 统一 `AgentLoop` 隔离 `git worktree` 调试 + `PatchPolicy` 裁判只读硬锁 + `PatchVerifier` 四重硬门禁 + `heal_reports/` PR 审阅包 | 1. 单测验证：企图修改 `critic.py` / `anomaly_detector.py` / `patch_policy.py` / `patch_verifier.py` / `audit/` 或注入危险 AST 调用时被 `PatchPolicy` 硬拦截。<br>2. 单测验证：空壳恒真测试被门禁 1（Red-to-Green）拦截；导致黄金仓指标退化的补丁被门禁 3 拦截。<br>3. 端到端构造 1 个解析盲区样本，`heal` 能在隔离 `worktree` 内完成复现、修复、全门禁通过并导出审阅包；外部工作区改动或 `.patch` 可直接由 `verify-patch` 完成相同标准验收。 |

---

## 七、 风险与边界说明

1. **并非所有问题都应自动修复**：并发锁竞争、原子落盘协议、安全脱敏边界、业务 SRS 模板定义属于架构决策与安全底座，不在 `heal` 自动修改范围内；`audit` 会将此类问题标记为 `recommended_layer = "MANUAL"` 交由人工处理。
2. **避免过度配置化导致配置膨胀**：`.casebuilder.yml` 仅承载“不同企业项目间必然变化的命名与约定参数”（约 15~20 个字段），不试图把任意代码逻辑塞进 YAML DSL。
3. **与 CodeGraph 上游能力的协同**：当后端路由解析本身缺失（如新后端框架或动态代理路由未被 `codegraph.db` 索引）时，归属上游 CodeGraph 索引能力范畴，`audit` 仅通过 `INV-02` 明确识别边界并提示刷新或补充上游提取器，避免在 `case_builder` 层做无意义的正则堆砌。
