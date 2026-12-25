# 系统总体架构与模块真源 (`v4.0`)

本文档定义 `code-to-requirements`（`v4.0` 编译优先架构重构后）的 **纯预编译 `v2 sections[]` × 三段式运行引擎 × CodeGraph 双消费工具层** 架构原则、5 层自底向上单向依赖 DAG 及 CLI 交付生命周期，作为当前代码库的唯一架构真源。

---

## 一、核心设计原则

1. **纯预编译唯一输入协议（Compile-First `version = 2` `sections[]`）**  
   彻底删除静态前端启发式猜测器（`vue.py` / `generic.py` / `js_ast.py` / `ui_markup.py` 与前端方言配置），统一由一次性 `code2req-compiler` Skill 精读源码产出 `.casebuilder/entries.json`（或 `.casebuilder/entries/*.json` 分片）。清单严格要求 `version = 2` 且以客观界面区块 `sections[]` 组织每个页面的 `files[]` / `actions[]` / `endpoints[]`（轻页 1 区块，多弹窗重页 N 区块），编译器绝不编造运行期 `tasks`。
2. **0-LLM 物理任务规划与 80% 常规轻页零退化（Deterministic Plan & Fast-Path）**  
   彻底删除 S0 摘要、运行期 LLM 规划器与 `reconcile_plan` 修补链，`agent/planner.py` 彻底断开 `IModelProvider`。`ExecutionPlanner` 仅凭 `entry.sections[]` 与 CodeGraph `dedup_exec_chars` 执行 3 条 100% 确定性调度规则：全页 `≤ 6 路由` 且 `≤ 22,000c` 直接合为 `K=1`（零线程池、`AssetMerger` 透传 `messages` 保留 Stage-2 **98%+ KV-Cache**）；超限时按 `1 section = 1 Task` 映射，单区块超载时仅在区块内按 Controller → 静态路径子段 → CodeGraph 最小增量拆为主/从子任务。
3. **按 Task 独享 24K 前端预算 + CodeGraph L4 双消费工具层**  
   加载期（`ManifestClientAdapter.extract_ui_rules`）不再做整页 24K 提前截断，改为在 `UnitProjector.project_unit()` 为每个执行 Task 独立按 24,000 字符公平预算渲染其 `files`。CodeGraph 作为 L4 双消费工具层，**A 面（0-Token 5ms）**负责 `dedup_exec_chars`、首屏骨架 + `ISchemaExtractor` 物理表提取、跨层边 `origin_file` 溯源与 `audit` 离线体检；**B 面（Agent Tools）**提供 4 个只读调查工具。
4. **严格只读双层门禁与单向 Import DAG**  
   `SourceLedger` 精确登记已观察行区间，`VerificationGate` 严格只读（当 `MISSING_UI_BUTTON` 指向未读 `(source_file, source_line)` 时自动放开 `allow_tools = True` 允许定向补读）。全仓 44 个生产模块（约 11,375 LOC）严格满足自底向上 5 层单向依赖 DAG 与 L2 阶段间隔离守卫。
5. **Schema 单一事实源（Pydantic-Driven Contracts）**  
   大模型输出契约、Prompt JSON 示例模板与校验纠偏均由 Layer 0 `case_builder/entities.py` 派生；所有 Prompt 渲染统一收口于 `agent/prompts.py`（`PromptRenderer`），`context/` 严禁拼装提示词或触碰交付实体。

---

## 二、4 层正交架构与三段式运行引擎

`case_builder/` 共 44 个生产模块（含包入口），同时满足**自底向上单向导入 DAG**（`test_strict_five_layer_import_dag`）、**L2 阶段间隔离**（`test_step2_orthogonal_layer_and_stage_isolation_guards`）与 **`v4.0` 三项防回归机械守卫**（零静态前端适配器、规划器 0-LLM、清单严格 `v2`）：

```text
┌────────────────────────────────────────────────────────────────────────────┐
│ 编译期（一次性 · AI Skill）                                                 │
│   code2req-compiler Skill ──▶ .casebuilder/entries.json (version=2)        │
│                                  └──▶ 0-Token audit (v2 闭环 + 0-LLM 体检) │
├────────────────────────────────────────────────────────────────────────────┤
│ L1 极简编排层 (Orchestration)                                              │
│   cli.py ──▶ pipeline.py (并发/--resume/Git过滤) / audit.py (同尺体检)     │
│                    └──▶ agent/runner.py (薄平铺 FeatureRunner)              │
├────────────────────────────────────────────────────────────────────────────┤
│ L2 三段式核心引擎 (零跨阶段互调; 交接经 PageFacts/UnitScope & ExecutionPlan) │
│   ① Plan      agent/planner.py   (0-LLM ExecutionPlanner: sections+≤6/≤22k)│
│   ② Execute   context/progressive.py (每Task独享24K) + agent/stage1.py     │
│   ③ Aggregate agent/merger.py (0-LLM 归约/K=1透传) + agent/stage2.py (TC)   │
│   ⑥ Store     store/{repository,exporters}.py (features/ | drafts/)        │
├────────────────────────────────────────────────────────────────────────────┤
│ L3 横切核心底座与领域契约                                                   │
│   agent/{loop,gate,critic,verifier,ledger,tools,prompts,models}.py         │
│   llm/{provider,schema}.py · context/{builder,formatter,catalog,rules}.py  │
│   frontend/{manifest,models}.py · entities.py · config.py · languages/utils│
├────────────────────────────────────────────────────────────────────────────┤
│ L4 CodeGraph & 仓库双消费工具层                                             │
│   A面 (0-Token 5ms): workspace/{graph_store,schema_extractor,normalizer}   │
│   B面 (Agent Tools): agent/tools.py (explore/outline/read_lines/search)    │
└────────────────────────────────────────────────────────────────────────────┘
```

### 包依赖分层与职责真源

| 包 / 模块 | 所属逻辑层 | 核心职责 | 机械守卫约束 |
| :--- | :---: | :--- | :--- |
| `config.py` / `entities.py` / `languages.py` / `utils.py` | L3 底座 (DAG L0) | `PipelineConfig`、`ProjectConfig`（已删前端方言段）、`ProgressivePolicy`（`enabled` / `max_routes_per_unit=6` / `max_unit_exec_chars=22000` / `max_unit_workers=4` / `unit_backend_budget_ceiling=32000`）、Pydantic 领域实体单一真源（`BehaviorUnitPlan` 含 `section_id` / `is_primary_subtask`，已删 `PageBehaviorPlan`） | 零框架与运行期依赖 |
| `workspace/` | L4 CodeGraph A面 (DAG L1) | `RepoIndex` 单次遍历缓存；`PathNormalizer` 路由归一化；`models.py`（`CallTreeNode` / `BackendSlice`）；`GraphStore` 只读连接池、递归 CTE、跨层边（保留第 0 跳 `origin_file`）与 FTS5；`schema_extractor.py` 定义 `ISchemaExtractor` SPI 与默认 `JavaOrmSchemaExtractor` | `graph_store.py` 禁止出现 ORM 硬编码与 Java-only 后缀 |
| `frontend/` | L3 协议加载 (DAG L2) | 唯一适配器 `ManifestClientAdapter`：严格校验 `version == 2` 纯嵌套 `sections[]`、沙箱文件存在、`local` 按钮 `source_file ∈ section.files \| {component_path}`、跨区块端点 `(method, path)` 互斥与 `±3` 行锚点；加载期不提前截断前端源码 | 禁止存在 `vue.py`/`generic.py`/`js_ast.py`/`ui_markup.py` 及 `version == 1` 分支 |
| `context/` | L2 静态装载与投影 (DAG L3) | `models.py` 定义纯静态 `PageFacts` / `UnitScope` / `AnomalySignal`；`builder.py` 执行双通道静态提取（固定 `ManifestClientAdapter`）；`progressive.py`（无状态 `UnitProjector`）提供 `compute_slice_exec_nodes` / `dedup_exec_chars` 与按 Task 独享 24K 前端渲染的 `project_unit()`；`formatter.py`、`catalog.py`、`rules.py` | 零 LLM、零 `FeatureAsset`、零 `subprocess`、零 S0 Markdown 拼装 |
| `llm/` | L3 底座 (DAG L4) | `schema.py` 派生紧凑 JSON 模板与结构化纠偏摘要；`provider.py` 实现 `tools XOR json_schema` 网关与 `RunTelemetry` | 严禁重导出 `entities` 符号 |
| `agent/` | L1 + L2 + L3 (DAG L5) | **L1**：`runner.py`；**L2**：`planner.py`（0-LLM 物理规划）、`stage1.py`（单 Task SRS 合成）、`merger.py`（0-LLM 归约与守恒）、`stage2.py`（后置弹性用例）；**L3**：`models.py`、`prompts.py`、`loop.py`、`gate.py`（含未读按钮行解锁）、`critic.py`、`verifier.py`、`ledger.py`、`tools.py` | `planner.py` 禁止导入 `IModelProvider`/`llm_call_stage`；4 个 L2 阶段文件严禁互相导入 |
| `store/` | L2 ⑥ Store (DAG L6) | `AssetRepository` 管理 O(1) 单页增量落盘、`drafts/` 墓碑隔离与旧文件撤回；`exporters.py` 导出 Markdown / JSON / CSV 与 `DATA_DICTIONARY.md` | 仅持久化 `critic_passed=True` 资产 |
| `pipeline.py` / `audit.py` / `cli.py` | L1 编排 (DAG L7) | `PipelineOrchestrator` 并发调度、Git `--changed-since`、`--resume`；`AuditRunner` 接入 0-LLM `ExecutionPlanner` 按真实 Task 同尺统计体量与 6 套 `v2` 黄金基准回归；`cli.py` 5 子命令入口 | 严禁跨层重复附录水合 |

---

## 三、双通道跨层对齐与三段式执行流

`ContextBuilder.extract_page_facts()` 消费 `v2 sections[]` 并通过双通道绑定后端切片，产出不可变 `PageFacts`（含按 `entry.sections` 顺序编号的 `route_index: R01..Rnn` 与 `action_index: A01..Ann`）：

1. **通道 A：静态路由归一化 + SQLite 递归 CTE（`PathNormalizer` + `GraphStore.slice_by_route`）**
   * 对齐 `section.endpoints[]` 与 `.codegraph/codegraph.db` 中的后端路由，沿 `calls` / `references` / `implements` 递归切片，再经 `ISchemaExtractor` SPI 提取物理表结构。
2. **通道 B：CodeGraph 跨层边（`GraphStore.discover_cross_tier_targets`）**
   * 消费 `json_extract(edges.metadata, '$.tier') = 'client→server'` 跨层边，沿递归 CTE 透传第 0 跳起点 UI 文件 `origin_file`，补充未显式声明的 RPC/IPC/事件调用。
3. **三段式运行引擎（Plan → Execute → Aggregate）**
   * **① Plan（0-LLM `ExecutionPlanner`）**：整页 `≤ 6 路由` 且 `dedup_exec_chars ≤ 22,000` → `K=1`；否则按 `entry.sections[]` 映射 `1 section = 1 Task`（纯 UI 区块保留为独立 0 路由 Task）；单区块超载时按 Controller → 静态路径子段 → CodeGraph 最小增量拆为主/从子任务（整套保留 `section.files`，`api_ref` 按钮跟路由走，通用按钮归主子任务）。
   * **② Execute（`UnitProjector` + `SrsSynthesizer`）**：每个 Task 在 `project_unit()` 中独享 24,000 字符前端预算与 18K~32K 动态后端预算；经 `AgentLoop` 与只读 `VerificationGate` 闭环（未读 `MISSING_UI_BUTTON` 行自动解锁 `allow_tools = True`）。
   * **③ Aggregate（`AssetMerger` + `TestCaseSynthesizer`）**：`K=1` 透传 `messages` 保留 98%+ KV-Cache；`K>1` 零 LLM 归约重排 `BR_xxx`、静态物理表并查集去重与 O(1) 按钮守恒，再后置并发生成弹性测试用例。

---

## 四、CLI 5 子命令与产物生命周期

| 子命令 | 模型调用 | 核心行为与退出码约定 |
| :--- | :---: | :--- |
| `scan` | 0 Token | 读取 `.casebuilder/entries[.json]` 列出预编译业务入口，支持 `--include` / `--exclude` / `--only-menu` / `--changed-since` 过滤。 |
| `audit` | 0 Token | 执行 `v2` 清单 4 条漂移门禁 + 0-LLM `ExecutionPlanner` 同尺 Task 体量体检（输出 `total_planned_tasks` / `max_task_routes` / `max_task_exec_chars`）或 `--golden-dir` 6 套黄金基准回归。 |
| `build --entry <kw>` | 需要 LLM | 构建单个匹配入口的 SRS（`--mode srs`）或全套 SRS + 用例（`--mode full`）；支持 `--max-unit-workers`、`--include-flowchart`；未通过门禁时隔离至 `drafts/` 并返回退出码 `1`。 |
| `all` | 需要 LLM | 批量并发构建全仓或过滤子集（`--workers`、`--limit`、`--resume`、`--changed-since`）；存在失败或驳回入口时返回退出码 `1`。 |
| `export` | 0 Token | 基于已有 `features/*.json` 与最新 `DictCatalog` 纯离线重新生成 `README.md`、`all_test_cases.json`、`test_cases_matrix.csv` 与 `DATA_DICTIONARY.md`。 |
