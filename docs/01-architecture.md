# 系统总体架构与模块真源 (`v5.0`)

本文档定义 `code-to-requirements`（`v5.0` Task-First 极简架构）的 **Manifest v3 业务原子协议 × 单层全局 Task DAG（Fact IR + 并行双渲染）× CodeGraph 符号级图谱与只读双层门禁** 架构原则、37 模块单向依赖 DAG 及 CLI 交付生命周期，作为当前代码库的架构真源。

---

## 一、核心设计原则

1. **纯预编译业务原子协议（Manifest `version = 3`：`Feature → Scope`）**  
   引擎不保留任何静态前端正则/AST 解析器，唯一输入为一次性 `code2req-compiler` Skill 产出的 `.casebuilder/manifest.json`（或分片 `.casebuilder/manifest/*.json`）。L1 `Feature` 对应最终交付文档，L2 `Scope` 按**独立业务原子能力**组织（私有源码 `files[]` 及可选 `lines`、入口符号 `symbols[]`、真实按钮 `actions[]`、可选补漏 `endpoints[]`），共用 UI 组件统一收口于 `feature.widget_refs[]`，允许不同业务原子合法共享同一后端接口。
2. **Plan 阶段 0-LLM / 0 读盘 + 单层全局 TaskScheduler**  
   彻底消除双轨执行（`is_progressive` / 嵌套线程池）与运行期 LLM 规划。`TaskPlanner` 仅凭清单 JSON、CodeGraph SQLite 拓扑行区间与 `os.stat()` 字节数规划扁平 DAG：轻页直接合为 `K=1`，重页按业务原子 **First-Fit 合箱**（优先聚合同后端接口与同文件原子）+ 单 Scope 超载二分，并由单层全局 `TaskScheduler` 混合并发调度全仓 Task。
3. **Fact IR 中间层 + 并行双渲染（`RenderSrsTask || TestCaseTask[]`）**  
   Stage-1 `AnalyzeTask` 仅抽取客观结构化业务事实（`FactDraftOutput`），经 `ReduceTask` 0-LLM 归约、重排 `BR_001..BR_nnn` 与静态表去重后，持久化标准中间层 `ir/{feature_id}.fact.json`（`FeatureFactIR`，`schema_version="1.0"`）。随后由同一份不可变 Fact IR **并行驱动** `RenderSrsTask`（纯业务 SRS 渲染，绝不读源码，受 5 项 0-LLM 守恒门禁护航）与 `TestCaseTask[]`（端到端用例合成），最后经 0-LLM `assemble_final_feature_asset` 零篡改拼装正式交付物。
4. **甜点预算与模型物理上下限正交解耦（`ModelBudgetProfile`）**  
   `budget.py` 提供 `compact-16k` / `standard-32k` / `extended-64k` 三档注意力甜点预设，并与 `--model-context-limit` / `--model-output-limit`（及 `.casebuilder.yml` 中 `budget` 字段）正交叠加，独立控制输入封顶与接口 `api_max_tokens`，既保护大窗口模型不被噪音稀释，也避免小窗口模型超限截断。
5. **只读双层实证门禁（`CRITIC_GATE_VERSION = "6"`）与单向依赖 DAG**  
   `SourceLedger` 精确登记已观察行区间，`VerificationGate` 严格只读（未读 `MISSING_UI_BUTTON` 行自动开放 `allow_tools = True` 定向补读）。全仓 37 个生产模块（约 12.1K LOC）受 `test_architecture_guards.py` 机械守卫约束，严禁反向依赖与旧契约回流。

---

## 二、4 层正交架构与单层 DAG 执行流

```text
┌────────────────────────────────────────────────────────────────────────────┐
│ 编译期（一次性 · code2req-compiler Skill）                                  │
│   精读源码(含私有子组件/弹窗) ─▶ .casebuilder/manifest[.json] (version=3)   │
│                                    └─▶ 0-Token/0-Read audit (INV00~INV06)  │
├────────────────────────────────────────────────────────────────────────────┤
│ L1 编排与调度层                                                            │
│   cli.py (5命令) ─▶ scheduler.py (TaskEngine + 单层 TaskScheduler + 缓存)  │
│                 └─▶ audit.py (0-Read 体检 + 跑前 Token 预估 + 6 黄金基准)   │
├────────────────────────────────────────────────────────────────────────────┤
│ L2 Task DAG 核心引擎（扁平 4 类 Task，全仓混合排程）                        │
│   ① Plan       planner.py (0-LLM/0-Read: K=1 / First-Fit 合箱 / 超载二分)  │
│   ② Analyze    context_loader.py (懒加载 BFS) + agent/executors.py (事实)   │
│                └─▶ VerificationGate v6 (Tier-1 确定性 + Tier-2 语义盲审)   │
│   ③ Reduce     reduce_feature (0-LLM 归约) ─▶ 落盘 ir/{feature_id}.fact.json│
│   ④a RenderSrs run_render_srs (只读 Fact IR + 5项 0-LLM 守恒门禁自愈)       │
│   ④b TestCase  run_testcase (与 RenderSrs 并行; K=1 对齐复用 KV-Cache)      │
│   ⑤ Store      assemble_final_feature_asset ─▶ features/ | ir/ | drafts/   │
├────────────────────────────────────────────────────────────────────────────┤
│ L3 领域契约与通用底座                                                      │
│   entities.py · tasks.py · manifest.py · budget.py · config.py             │
│   languages.py · utils.py · llm/{provider,schema}.py                       │
│   context/{catalog,rules}.py · agent/{critic,verifier,gate,prompts,loop}   │
├────────────────────────────────────────────────────────────────────────────┤
│ L4 CodeGraph & 仓库双消费工具层                                            │
│   A面 (0-Token 5ms): workspace/{graph_store,repo_index,normalizer,schema}  │
│   B面 (Agent Tools): agent/{ledger,tools}.py (4 个只读工具)                │
└────────────────────────────────────────────────────────────────────────────┘
```

### 模块职责与分层清单（37 个生产模块）

| 模块 / 包 | 核心职责 | 关键约束 / 守卫 |
| :--- | :--- | :--- |
| `config.py` / `budget.py` / `entities.py` / `tasks.py` / `languages.py` / `utils.py` | `PipelineConfig`、`ProjectConfig`（`.casebuilder.yml` 4 段）、`ModelBudgetProfile`（3 档甜点 + 正交模型上下限）、领域契约（`FactDraftOutput` / `FeatureFactIR` / `SrsRenderOutput` / `FeatureAsset`）、DAG 任务定义 | `CRITIC_GATE_VERSION = "6"`；已彻底清理旧 `SrsDraft*` / `apply_feature_patch` |
| `manifest.py` | Manifest `v3` 加载、分片目录合并、`ConfigDict(extra="forbid")` 强校验与 `±3` 行流式锚点核验 | 仅接受 `version == 3`；共用组件严禁混入 `scope.files[]` |
| `workspace/` | `RepoIndex` 按需缓存；`PathNormalizer` 路由归一化；`GraphStore` 只读 SQLite 连接池、4 级符号种子（显式 `symbols` → 局部 `handler` → 行区间 → 独占文件）、兄弟边界截断与跨层边；`ISchemaExtractor` SPI 物理表提取 | Plan 阶段严禁读源码全文；`graph_store.py` 严禁硬编码框架/ORM |
| `context/` | `DictCatalog`（静态枚举 + `--dict-file`/`--context-file`）；`rules.py`（`.casebuilder/rules.yml` 4 字段便携规则） | 零 LLM、零 Prompt 拼装 |
| `planner.py` | 0-LLM / 0-Read `TaskPlanner`：轻页 `K=1`、重页按业务原子 First-Fit 合箱、超载单 Scope 兜底二分，生成 `FeatureDagPlan`（含 `render_srs_task`） | 严禁导入 `IModelProvider` 或触发源码全文读盘 |
| `context_loader.py` | 仅对缓存未命中 `AnalyzeTask` 懒加载私有前端源码与后端调用树切片（BFS + 共享服务优先分配预算），产出 `LoadedTaskContext` 与 `has_gaps` 信号 | 严格排除 `widget_refs`；不读取未声明文件 |
| `llm/` | `UniversalOpenAICompatibleProvider`（`tools XOR json_schema`、`RunTelemetry`、`api_max_tokens` 透传）与 `schema.py` 紧凑 JSON 模板生成 | 严禁重导出 `entities` |
| `agent/` | `executors.py`（`run_analyze` / `reduce_feature` / `run_render_srs` / `run_testcase` / `assemble_final_feature_asset`）；`critic.py`（`verify_fact_ir` + 5 项 `verify_rendered_srs`）；`verifier.py`；`gate.py`；`prompts.py`；`loop.py`；`ledger.py`；`tools.py` | `run_render_srs` 绝不接收源码；`VerificationGate` 严格只读 |
| `store/` | `AssetRepository`（`features/`、`ir/`、`drafts/` 隔离与旧版撤回）与 `MarkdownExporter` / `JsonExporter` / `CsvExporter` | 仅 `critic_passed=True` 资产进入 `features/` |
| `scheduler.py` / `audit.py` / `cli.py` | 单层全局 `TaskScheduler` + `TaskEngine` + `.cache/tasks/` 原子缓存；`AuditRunner`（`INV00`~`INV06` + 跑前 Token 预估 + 6 套黄金基准）；5 子命令 CLI（`allow_abbrev=False`） | 无双层嵌套线程池；`--model` 与 `--model-*-limit` 零歧义 |

---

## 三、CLI 5 子命令与产物生命周期

| 子命令 | 模型调用 | 核心行为与退出码约定 |
| :--- | :---: | :--- |
| `scan` | 0 Token | 读取 `.casebuilder/manifest[.json]` 列出 `Feature` 与 `Scope` 概览，支持 `--include` / `--exclude` / `--only-menu` / `--changed-since`。 |
| `audit` | 0 Token | 执行 `v3` 清单漂移门禁 + `INV06` 超大整文件预警 + 0-Read `TaskPlanner` 跑前 Token 预估（含 `RenderSrsTask`）；或 `--golden-dir` 跑 6 套黄金基准回归。 |
| `build --entry <kw>` | 需要 LLM | 构建单个匹配 `Feature` 的 Fact IR + SRS（`--mode srs`）或全套 SRS + 用例（`--mode full`）；支持 `--model`、`--budget-preset`、`--model-context-limit`、`--model-output-limit`、`--include-flowchart`、`--resume`。失败时隔离至 `drafts/` 并返回退出码 `1`。 |
| `all` | 需要 LLM | 单层线程池（`--workers`）全仓混合并发构建（支持 `--limit`、`--resume`、`--changed-since`）；存在失败入口时返回退出码 `1`。 |
| `export` | 0 Token | 基于已有 `features/*.json` 与最新 `DictCatalog` 纯离线重新生成 `README.md`、`all_test_cases.json`、`test_cases_matrix.csv` 与 `DATA_DICTIONARY.md`。 |
