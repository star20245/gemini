# 系统总体架构与模块真源 (`v3.1`)

本文档定义 `code-to-requirements`（`v3-clean` Step 2 重构后）的 **4 层正交 × 6 阶段管道**架构原则、双向 SPI 扩展边界、底层 5 层单向依赖 DAG 及 CLI 交付生命周期，作为当前代码库的唯一架构真源。

---

## 一、核心设计原则

1. **4 层正交 × 6 阶段确定性管道（Orthogonal Layers & Stage Isolation）**  
   将业务编排、6 阶段执行、横切底座与双向 SPI 彻底正交拆分。L2 的 6 个阶段彼此独立，**阶段间严禁互相跨阶段导入**，仅通过 `context/models.py`（`PageFacts` / `UnitScope`）与 `agent/models.py`（`ExecutionPlan` / `UnitSrsResult`）传递不可变/结构化交接对象。
2. **80% 常规页零退化快路径（Fast-Path First）**  
   常规页（`U=1`）在 ② `Plan` 阶段 0 LLM 直出单单元计划，③ `Stage 1` 单轨运行，④ `Reduce` 跳过多单元合并并原样透传 `messages`，⑤ `Stage 2` 在对话前缀 `<= 140,000` 字符时直接续接前缀完整保留 KV-Cache 收益；仅 Top 15% 巨页触发并行分治。
3. **重图谱、双向 SPI 薄适配（Graph-First, Symmetric SPI）**  
   跨语言符号定义、上下游调用链与跨层调用边（`HTTP` / `Tauri IPC` / `RPC` / `Event`）统一下沉至 `.codegraph/codegraph.db`。前端接入通过 `IClientAdapter` SPI 插件化，后端 ORM / 数据库表结构提取通过 `ISchemaExtractor` SPI 插件化（`GraphStore` 100% ORM/语言无关，默认注册 `JavaOrmSchemaExtractor`）；内核不包含任何业务词表或项目特化正则。
4. **同步单轨并发内核与单一真源账本（Single-Ledger & Read-Only Gate）**  
   全链路基于标准库 `ThreadPoolExecutor` + 线程局部 `requests.Session` + 网关并发信号量执行。源码可见区间统一记入 `SourceLedger`，每条业务规则经严格只读的 `VerificationGate`（Tier-1 `CRITIC_GATE_VERSION = "5"` + Tier-2 零历史语义盲审）把关；未通过资产隔离落盘至 `drafts/`，严禁污染正式交付物。
5. **Schema 单一事实源（Pydantic-Driven Contracts）**  
   大模型输出契约、Prompt JSON 示例模板与校验纠偏均由 Layer 0 `case_builder/entities.py` 的 Pydantic 模型派生；所有 Prompt 渲染统一收口于 `agent/prompts.py`（`PromptRenderer`），`context/` 严禁拼装提示词或触碰交付实体。

---

## 二、4 层正交架构与 6 阶段管道

`case_builder/` 共 48 个生产模块（含包入口），同时满足**自底向上单向导入 DAG**（`test_strict_five_layer_import_dag`）与 **L2 阶段间隔离红线**（`test_step2_orthogonal_layer_and_stage_isolation_guards`）：

```text
┌────────────────────────────────────────────────────────────────────────────┐
│ L1 编排层 (Orchestration)                                                  │
│   cli.py ──▶ pipeline.py (并发/--resume/Git增量过滤) / audit.py            │
│                    └──▶ agent/runner.py (薄平铺 FeatureRunner, <=220L)      │
├────────────────────────────────────────────────────────────────────────────┤
│ L2 6 阶段管道 (零跨阶段互调; 交接经 PageFacts/UnitScope & ExecutionPlan)     │
│   ① Context  context/{builder,progressive,formatter,models,catalog,rules}  │
│   ② Plan     agent/planner.py   (ExecutionPlanner: U=1 0-LLM / U=K R+A)    │
│   ③ Stage 1  agent/stage1.py    (SrsSynthesizer: 单单元 SRS + 按钮闭环)      │
│   ④ Reduce   agent/merger.py    (AssetMerger.merge_and_hydrate + 守恒断言)  │
│   ⑤ Stage 2  agent/stage2.py    (TestCaseSynthesizer: 后置弹性用例合成)      │
│   ⑥ Store    store/{repository,exporters}.py (features/ | drafts/)         │
├────────────────────────────────────────────────────────────────────────────┤
│ L3 横切核心底座 (Cross-Cutting Core & Domain Contracts)                     │
│   agent/{loop,gate,critic,verifier,ledger,tools,prompts,models}.py         │
│   llm/{provider,schema}.py · entities.py · config.py · languages.py · utils│
├────────────────────────────────────────────────────────────────────────────┤
│ L4 双向可插拔 SPI (Symmetric Pluggable Adapters)                            │
│   前端 SPI: frontend/ (IClientAdapter: Generic / Vue / Manifest + markup)   │
│   后端 SPI: workspace/ (GraphStore · ISchemaExtractor/JavaOrm · Normalizer) │
└────────────────────────────────────────────────────────────────────────────┘
```

### 包依赖分层与职责真源

| 包 / 模块 | 所属逻辑层 | 核心职责 | 机械守卫约束 |
| :--- | :---: | :--- | :--- |
| `config.py` / `entities.py` / `languages.py` / `utils.py` | L3 底座 (DAG L0) | `PipelineConfig`、`ProjectConfig`、`ProgressivePolicy`（5 公开字段）、Pydantic 领域实体单一真源（含统一 `BehaviorUnitPlan.action_ids`）、多语言行锚点正则与路径沙箱 | 零框架与运行期依赖；`entities.py <= 400L` |
| `workspace/` | L4 后端 SPI (DAG L1) | `RepoIndex` 单次遍历缓存；`PathNormalizer` 路由与代理前缀归一化；`models.py`（`CallTreeNode` / `BackendSlice`）；`GraphStore` 只读连接池、递归 CTE、跨层边与 FTS5；`schema_extractor.py` 定义 `ISchemaExtractor` SPI 与默认 `JavaOrmSchemaExtractor` | `graph_store.py <= 760L` 且禁止出现 `@TableName`/`BaseMapper`/`JpaRepository`/`resultMap`；`schema_extractor.py <= 260L` |
| `frontend/` | L4 前端 SPI (DAG L2) | 3 方法 `IClientAdapter` SPI：`GenericClientAdapter`（跨栈默认 + `tsconfig.json` 别名）、`VueAdapter`（Vue 2/3 存量加速）、`ManifestClientAdapter`（`.casebuilder/entries.json` 零框架硬编码直连）；`ui_markup.py` 与 `js_ast.py` 提供无截断 `UIActionSpec` 提取与死导入剪枝 | 严禁反向泄露至 `context/` 或 `agent/`；严禁 UI 库与私有方言硬编码 |
| `context/` | L2 ① Context (DAG L3) | `models.py` 定义纯静态 `PageFacts` / `UnitScope` / `AnomalySignal`（无 Prompt 文本）；`builder.py`（`ContextBuilder.extract_page_facts`）执行双通道静态提取；`progressive.py`（无状态 `UnitProjector`）负责 S0 事实索引与 S2 强 ID `UnitScope` 投影；`formatter.py`（`SliceFormatter` / `is_write_slice`）负责切片排序去重；`catalog.py` / `rules.py` 装载先验目录与项目规则 | 零 LLM、零 `FeatureAsset`、零 `subprocess`、零 `USER_PROMPT_TEMPLATE`；`builder.py <= 450L`，`progressive.py <= 420L` |
| `llm/` | L3 底座 (DAG L4) | `schema.py` 派生紧凑 JSON 模板与结构化纠偏摘要；`provider.py` 实现 `tools XOR json_schema` 网关与 `RunTelemetry` | 严禁重导出 `entities` 符号 |
| `agent/` | L1 + L2 ②~⑤ + L3 (DAG L5) | **L1**：`runner.py`（平铺 `FeatureRunner`）；**L2**：`planner.py`（`ExecutionPlanner`）、`stage1.py`（`SrsSynthesizer`）、`merger.py`（`AssetMerger`）、`stage2.py`（`TestCaseSynthesizer`）；**L3**：`models.py`、`prompts.py`（`PromptRenderer`）、`loop.py`（`AgentLoop`）、`gate.py`（只读 `VerificationGate`）、`critic.py`、`verifier.py`、`ledger.py`（`SourceLedger.from_unit_scope`）、`tools.py` | 4 个 L2 阶段文件严禁互相导入；`runner <= 220L`、`gate <= 220L`、`stage1 <= 260L`、`stage2 <= 260L`、`planner <= 320L`、`merger <= 480L` |
| `store/` | L2 ⑥ Store (DAG L6) | `AssetRepository` 管理 O(1) 单页增量落盘、`drafts/` 墓碑隔离与旧文件撤回；`exporters.py` 导出 Markdown / JSON / CSV 与 `DATA_DICTIONARY.md` | 仅持久化 `critic_passed=True` 资产 |
| `pipeline.py` / `audit.py` / `cli.py` | L1 编排 (DAG L7) | `PipelineOrchestrator` 并发调度、Git `--changed-since` 变更过滤、内容寻址 `--resume` 与 `on_progressive_plan` 落盘；`AuditRunner` 离线守恒体检与 6 套黄金基准回归；`cli.py` 5 子命令入口 | 严禁跨层重复附录水合 |

---

## 三、双通道跨层对齐与渐进式分治

`ContextBuilder.extract_and_slice()` 通过两条互补通道绑定前端入口与后端实现，并由 `extract_page_facts()` 产出不可变 `PageFacts`（含预构建 `route_index: R01..Rnn` 与 `action_index: A01..Ann`）：

1. **通道 A：静态路由归一化 + SQLite 递归 CTE（`PathNormalizer` + `GraphStore.slice_by_route`）**
   * `PathNormalizer.from_project()` 自动探测前端代理配置（`vite.config.*`、`vue.config.js`、`next.config.*`、`nuxt.config.*`）与后端 `context-path`，结合 `.casebuilder.yml` 中的 `gateway_prefixes` / `strip_suffixes` 对齐路由。
   * `GraphStore.slice_by_route(..., max_depth=6)` 沿 `calls` / `references` / `implements`（展开上限 15）执行递归 CTE 切片（`MAX_SLICE_NODES = 40`），自动滤除 `<= 4` 行零出边叶访问器与噪声方法；切片完成后委托可插拔的 `ISchemaExtractor` 链（默认 `JavaOrmSchemaExtractor`）提取物理表结构 `TableSchemaEntity`。
2. **通道 B：CodeGraph 合成跨层边（`GraphStore.discover_cross_tier_targets`）**
   * 直接消费 `.codegraph/codegraph.db` 中 `json_extract(edges.metadata, '$.tier') = 'client→server'` 的跨层边（覆盖 HTTP、Tauri `invoke` IPC、RPC 与事件通道），自入口组件及子组件向下遍历最多 4 跳并消解未解析 API 导出符号。
3. **三轮轮询预算与结构化投影（`SliceFormatter` + `UnitProjector`）**
   * 后端切片按 **写接口 > 读接口 > 外部未匹配接口** 排序，跨链路复用片段抽至末尾 `4.9` 节仅内联一次；单片段上限 `4,000` 字符，整页基础预算 `18,000` 字符（渐进单元按可执行代码区间动态估算至 `unit_backend_budget_ceiling`，默认 `32,000` 字符），按 Round 1（入口层）→ Round 2（可执行业务方法）→ Round 3（共享层与 XML）分配，仅实际内联区间记入 `SourceLedger`。
4. **统一 6 阶段渐进式分治（`U=1` 与 `U=K` 同构）**
   * ② `ExecutionPlanner.plan()`：常规页 0 LLM 返回单单元 `ExecutionPlan(is_progressive=False)`；巨页触发 S1 拆解，对 `R01..Rnn` 与必覆 `A01..Ann` 执行 100% 互斥强 ID 分配与 3 步确定性校准（`api_ref` → `source_file` → 最小负载，零中文分词/2-gram）。
   * ③ `SrsSynthesizer.synthesize_unit()`：按 `UnitScope` 独立运行 `AgentLoop` 与只读 `VerificationGate.evaluate_srs()`，单元门禁强制核验 `scope.assigned_action_specs` 全部落入本单元 `sub_use_cases[].buttons`，缺漏直接在单元内通过 Patch 闭环补齐。
   * ④ `AssetMerger.merge_and_hydrate()`：`U=1` 跳过合并、水合附录并原样透传 `messages`；`U>1` 执行 0-LLM 全局 `BR_xxx` 重排、静态物理表锚定并查集去重、附录水合与 O(1) 整页按钮守恒断言（不再需要 S4 按钮自愈旁路）。
   * ⑤ `TestCaseSynthesizer.run()`：严格后置于全页 SRS 通过 Reduce 之后，按 `compute_case_budget()` 弹性分配配额（`U=1 <= 140k` 续接 KV-Cache 前缀；`U>1` 按单元并行生成并全局重排 `TC_001..TC_nnn`）。

---

## 四、双向可插拔 SPI 边界

### 1. 前端 SPI：`IClientAdapter`（`frontend/`）
定义 3 个核心方法（`discover_entries`、`extract_ui_rules`、`extract_network_calls_with_unresolved`）及 `validate_entry_integrity` / `content_fingerprint` / `extract_component_outline` / `extract_verification_context` 扩展钩子：
* **`GenericClientAdapter`**：通用 Web 跨栈底座（React / Next.js / Vue / Svelte / Astro 等），解析 `tsconfig.json` / `jsconfig.json` 别名并通过 `js_ast` 执行死导入剪枝与 JSX/TSX 按钮提取。
* **`VueAdapter`**：Vue 2/3 存量加速层，支持嵌套路由隔离、双 `<script>` 合并、显式 `field_config_files` 聚合、动态薄壳穿透与无截断 `ui_markup` 按钮提取。
* **`ManifestClientAdapter`**：读取声明式 `.casebuilder/entries.json` 直连真实源码文件与可选端点列表，通吃 JavaFX / Qt / WPF / Android / iOS 等非 Web 工程，内置路径沙箱与漂移体检（`ANOMALY_MANIFEST_DRIFT`）。**红线：严禁通过有损转译壳接入。**

### 2. 后端 Schema SPI：`ISchemaExtractor`（`workspace/schema_extractor.py`）
定义 `can_handle(call_tree, repo_index) -> bool` 与 `extract(call_tree, repo_index, graph_store) -> List[TableSchemaEntity]` 两个方法，默认注册 `JavaOrmSchemaExtractor`（覆盖 MyBatis XML Mapper、`@Table`/`@TableName` 与 JPA 实体）。后续扩展 Prisma / SQLAlchemy / GORM / TypeORM 仅需新增实现类并注入 `GraphStore(..., schema_extractors=[...])`，无需修改 `GraphStore` 核心图检索代码。

---

## 五、CLI 5 子命令与产物生命周期

`case_builder/cli.py` 提供 5 个职责正交的子命令（公共工程与字典参数兼容写在子命令前或后）：

| 子命令 | 模型调用 | 核心行为与退出码约定 |
| :--- | :---: | :--- |
| `scan` | 0 Token | 扫描前端业务入口清单，支持 `--include` / `--exclude` / `--only-menu` / `--changed-since` 过滤。 |
| `audit` | 0 Token | 执行全仓守恒体检（输出 `audit_report.json`）或 `--golden-dir` 黄金基准回归；指定 `--fail-on-regression` 且存在退化或 `HIGH` 级集群时返回退出码 `1`。 |
| `build --entry <kw>` | 需要 LLM | 构建单个匹配入口的 SRS（`--mode srs`）或全套 SRS + 用例（`--mode full`）；支持 `--max-unit-workers` / `--max-units` 覆写 `ProgressivePolicy`；未通过门禁时隔离至 `drafts/` 并返回退出码 `1`。 |
| `all` | 需要 LLM | 批量并发构建全仓或过滤子集（`--workers`、`--limit`、`--resume`、`--changed-since` 及 `ProgressivePolicy` 选项）；存在失败或驳回入口时返回退出码 `1`。 |
| `export` | 0 Token | 基于已有 `features/*.json` 与最新 `DictCatalog` 纯离线重新生成 `README.md`、`all_test_cases.json`、`test_cases_matrix.csv` 与 `DATA_DICTIONARY.md`。 |
