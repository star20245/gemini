# 系统总体架构与模块真源 (`v3.0`)

本文档定义 `code-to-requirements`（`v3-clean`）的整体架构原则、5 层包依赖关系、双通道跨层对齐机制、前端适配边界及 CLI 交付生命周期，作为当前代码库的唯一架构真源。

---

## 一、核心设计原则

1. **重图谱、薄通用（Graph-First, Thin Adapters）**  
   跨语言符号定义、上下游调用链与跨层调用边（`HTTP` / `Tauri IPC` / `RPC` / `Event`）统一下沉至 `@colbymchenry/codegraph` 生成的 `.codegraph/codegraph.db`。内核与通用适配器不包含任何业务词表或项目特化正则；项目级差异通过声明式 `.casebuilder.yml` 与 4 字段 `.casebuilder/rules.yml` 注入。
2. **同步单轨并发内核（Single-Track Sync Runtime）**  
   全链路统一基于标准库 `ThreadPoolExecutor` + 线程局部 `requests.Session` 连接池 + 网关并发信号量执行，不存在异步双轨镜像或投机并行分支，确保线程安全、账单可精确归因且排查路径唯一。
3. **单一真源账本与双层实证门禁（Single-Ledger & Two-Tier Gates）**  
   所有源码切片与工具补读统一记入 `SourceLedger`。模型产出的每条业务规则必须附带真实文件与行号锚点，依次经过 **Tier-1 确定性校验（`CRITIC_GATE_VERSION = "5"`）** 与 **Tier-2 零历史语义盲审**，未通过门禁的草稿隔离落盘至 `drafts/`，严禁污染正式交付物。
4. **Schema 单一事实源（Pydantic-Driven Contracts）**  
   大模型输出契约、Prompt JSON 示例模板、运行时校验与纠偏压缩均由 Layer 0 `case_builder/entities.py` 中的 Pydantic 模型自动派生；系统托管字段（如 `anchor`、`verification_tier`）对模型完全隐藏，由系统在后处理阶段确定性水合。

---

## 二、5 层架构与依赖 DAG

`case_builder/` 收敛为 42 个生产模块，严格遵循自底向上的单向依赖（由 `test_architecture_guards.py` 机械守护）：

```text
Layer 4b (编排/体检/CLI)   cli.py ──▶ pipeline.py / audit.py
                                          │
Layer 4a (交付仓储)                        ├──▶ store/ (repository.py, exporters.py)
                                          │
Layer 3b (实证智能体)                      ├──▶ agent/ (runner.py, loop.py, planner.py, merger.py, prompts.py, verifier.py, critic.py, tools.py, ledger.py)
                                          │
Layer 3a (网关与 Schema 工具)               ├──▶ llm/   (provider.py, schema.py)
                                          │
Layer 2b (先验与上下文)                    ├──▶ context/ (builder.py, progressive.py, formatter.py, models.py, catalog.py, rules.py)
                                          │
Layer 2a (前端静态扫描)                    ├──▶ frontend/ (vue.py, generic.py, manifest.py, ui_markup.py, js_ast.py, models.py)
                                          │
Layer 1  (工作区基础设施)                  └──▶ workspace/ (graph_store.py, normalizer.py, repo_index.py)
                                                    │
Layer 0  (公共底座与领域契约)                       └──▶ config.py, entities.py, languages.py, utils.py
```

### 各层职责边界

| 层级 | 包 / 模块 | 核心职责 | 关键约束 |
| :--- | :--- | :--- | :--- |
| **Layer 0** | `config.py` / `entities.py` / `languages.py` / `utils.py` | 强类型配置（`PipelineConfig`、`ProjectConfig`、`ProgressivePolicy` 收敛为 5 个公开字段并挂载至 `.casebuilder.yml`）、领域实体单一真源（SRS/规则/用例/库表/`BehaviorUnitPlan(route_ids)`/增量补丁）、多语言扩展名与行锚点正则、Pydantic `null` 容错基座（`LLMBaseModel`）、`norm_rel_path`、原子写盘、预算裁剪与路径沙箱 | 零框架与运行期依赖 |
| **Layer 1** | `workspace/` | `RepoIndex` 单次遍历文件/行/SHA256[:12] 缓存；`PathNormalizer` 路由与代理前缀归一化；`GraphStore` SQLite 只读连接池、路由递归 CTE、跨层边与 FTS5 检索 | 线程安全，只读查询 |
| **Layer 2a** | `frontend/` | 3 方法 `IClientAdapter` SPI（含 `validate_entry_integrity` / `content_fingerprint` 扩展钩子）：`GenericClientAdapter` 覆盖通用 Web 与 `tsconfig.json` 路径别名；`VueAdapter` 保留为 Vue 2/3 存量加速层（含死导入剪枝与全局复用组件按钮提取）；`ManifestClientAdapter` 读取声明式 `.casebuilder/entries.json` 直连真实源码；`ui_markup.py` 与 `js_ast.py` 提供跨栈无截断 `UIActionSpec` 按钮/注释/权限指令提取与死导入剪枝；`SourceBlockSpec.rendered_snippet` 结构化承载前端渲染片段 | 严禁反向泄露至 `context/` 或 `agent/`；严禁有损转译壳与 UI 库硬编码 |
| **Layer 2b** | `context/` | `models.py` 定义 `EntryContext` 与 `AnomalySignal`；`formatter.py`（`SliceFormatter` / `is_write_slice`，噪声过滤收口至 `noise_backend_symbols`）负责切片排序、共享去重与动态预算渲染；`progressive.py`（`ProgressiveProjector`，持有 `ContextBuilder` 引用）负责 S0 轻量事实索引与 S2 按 `route_ids` + `SourceBlockSpec` 的结构化投影；`builder.py`（`ContextBuilder`）负责双通道静态提取与整页上下文装配；`rules.py` 与 `catalog.py` 装配便携规则及轻量字典/菜单/角色先验目录 | 零 LLM 调用，纯确定性 |
| **Layer 3a** | `llm/` | `schema.py` 生成紧凑 JSON 模板与校验错误摘要；`provider.py` 实现 `tools XOR json_schema` 网关与 `RunTelemetry` | 唯一模型通信与账单真源 |
| **Layer 3b** | `agent/` | `loop.py`（`AgentLoop` / `GateResult` / `LoopResult`）封装零业务耦合的 ReAct 状态机；`prompts.py` 集中维护系统/阶段提示词（S1 动态注入 `max_routes_per_unit`）；`planner.py`（`ProgressivePlanner`）负责 S1 `route_ids` 强绑定拆解与容量重平衡；`merger.py`（`AssetMerger`）执行 S4 确定性合并、静态切片真源锚定表去重与 `critic_history`/`rule_lint` 聚合；`ledger.py`（`SourceLedger`，含 `from_entry_context()` 工厂）统一观察区间记账；`tools.py` 提供 4 个只读工具；`critic.py` 执行 Tier-1 门禁 + `rule_lint`；`verifier.py` 执行 Tier-2 语义盲审；`runner.py`（`FeatureInvestigator`）驱动单轨调查、并行单元调度（含单单元异常安全回退）与顺序 Stage 2 | 严格只读工作区；严禁跨层调用 `context` 私有方法 |
| **Layer 4a** | `store/` | `AssetRepository` 管理 O(1) 单页增量落盘、`drafts/` 隔离与旧文件撤回；`exporters.py` 导出 Markdown / JSON / CSV 与 `DATA_DICTIONARY.md` | 仅持久化 `critic_passed=True` 资产 |
| **Layer 4b** | `pipeline.py` / `audit.py` / `cli.py` | `PipelineOrchestrator` 并发调度、内容寻址 `--resume` 与 `on_progressive_plan` 回调落盘；`AuditRunner` 离线守恒体检与 6 套黄金基准门禁；`cli.py` 提供 5 子命令及 `ProgressivePolicy` 参数（`--max-unit-workers` / `--max-units`） | 统一入口与生命周期管理 |

---

## 三、双通道跨层对齐机制

`ContextBuilder.extract_and_slice()` 通过两条互补通道将前端入口与后端实现精准绑定：

1. **通道 A：静态路由归一化 + SQLite 递归 CTE（`PathNormalizer` + `GraphStore.slice_by_route`）**
   * `PathNormalizer.from_project()` 自动探测前端代理配置（`vite.config.*`、`vue.config.js`、`next.config.*`、`nuxt.config.*`）与后端 `application.yml` / `.properties` 的 `context-path`，结合 `.casebuilder.yml` 中的 `gateway_prefixes` / `strip_suffixes`，将前端请求路径与后端注册路由对齐。
   * 命中路由后，`GraphStore.slice_by_route(..., max_depth=6)` 沿 `calls` / `references` / `implements`（实现展开上限 15）边执行递归 CTE 切片（受 `MAX_SLICE_NODES = 40` 预算控制），自动滤除 `<= 4` 行的零出边叶访问器（同时覆盖 `camelCase` `get/set/is*` 与 `snake_case` `get_/set_/is_*`，并保护存在出边的薄委派包装器）、噪声方法（如 `toString`、`getId`、`success`）与 DTO/VO 样板类，并自动关联 MyBatis XML Mapper 与 `@Table` / `@TableName` 实体提取物理表结构（`TableSchemaEntity`）。
2. **通道 B：CodeGraph 合成跨层边（`GraphStore.discover_cross_tier_targets`）**
   * 直接消费 `.codegraph/codegraph.db` 中 `json_extract(edges.metadata, '$.tier') = 'client→server'` 的跨层调用边（原生覆盖 HTTP、Tauri `invoke` IPC、RPC 与事件通道）。
   * 从入口组件及其聚合子组件出发沿前端调用图向下遍历最多 4 跳，命中跨层边后直接切片目标后端路由（`max_depth=6`）或目标函数符号（`max_depth=4`），并自动消解前端 API 封装文件中的未解析导出符号。
3. **按接口链路分组、共享去重与三轮轮询预算（`SliceFormatter.format_backend_slices_detailed`）**
   * 后端切片由 `context/formatter.py`（`SliceFormatter` + 公开 `is_write_slice`）按接口拆分为独立链路区块，稳定排序为 **写操作/状态变更接口 > 只读查询接口 > 外部未匹配接口**，并自动回标前端调用点（通道 B 跨层边 `source_file:source_line`，或通道 A 在已加载前端源码块中跳过 `import`/`export` 行的词边界定位）。
   * 跨链路复用（引用数 `>= 2`）的共享片段（如公共 Service / XML Mapper）抽离至末尾 `4.9` 节仅内联一次，各链路仅保留短指针；独占片段**仅在单条链路内部**执行同文件间距 `<= 30` 行的相邻合并，避免跨接口误并相邻入口方法。
   * 单片段上限 `4,000` 字符（按换行符边界截断并同步收缩 `kept_end`），单页基础预算 `18,000` 字符（渐进式动作单元通过 `ProgressiveProjector` 按可执行代码 `[start_line, end_line]` 行区间动态估算至 `ProgressivePolicy.unit_backend_budget_ceiling`，默认 `32,000` 字符），按三轮 Round-Robin 分配：**Round 1 入口层保底（`depth=0` 非 XML）→ Round 2 核心业务层（`depth=1` 非 XML 及深层可执行方法）→ Round 3 共享层与 XML 补充**；仅实际内联的精确行区间 `[start_line, kept_end]` 写入 `SourceLedger`。
4. **渐进式披露（`S0 → S1 → 并行单元 → S4 合并`）**：
   * 由 `ProgressivePolicy`（`config.py`，公开字段收敛为 `enabled` / `max_units` / `max_routes_per_unit` / `max_unit_workers` / `unit_backend_budget_ceiling`，挂载至 `.casebuilder.yml` 并支持 CLI `--max-unit-workers` / `--max-units` 覆写）作为唯一配置真源；S0 大模块簇打标阈值、S1 提示词与 `ProgressivePlanner` 二次拆分上限统一读取 `max_routes_per_unit`。
   * S1 规划强绑定 S0 路由编号 `route_ids`（`R01..Rnn`）与前端活跃交互入口清单，遗漏路由编号按 `(has_same_ctrl, max_common_prefix, -len(unit.route_ids))` 三元组确定性补归属，遗漏活跃按钮按容器/文件匹配确定性归属至对应单元 `frontend_focus`；S1 拆解产物通过 `on_progressive_plan` 显式回调交由 `PipelineOrchestrator` 落盘至 `progressive_index/`（零 metadata 侧信道）；S2 `ProgressiveProjector.build_unit_context` 直接按 `route_ids` 取切片并按 `SourceBlockSpec.rel_path` / `rendered_snippet` 结构化隔离前端片段，按钮骨架以 `unit_scope=True` 约束防止兄弟单元按钮串味。
   * S4 合并由 `AssetMerger` 执行全字段递归 `BR_xxx` 重编号、以 `ctx.backend_slices` 静态提取物理表 `(table_name, entity_name)` 为真源锚定的并查集去重（仅保留通用技术前缀 `t`/`tb`/`tbl`/`sys` 与 `entity_name` 精确归并）、合并后整页级 `MISSING_UI_BUTTON` 守卫，并补齐与单轨模式对称的 `critic_history` 与 `rule_lint` 聚合。

---

## 四、前端适配器边界（`frontend/`）

`IClientAdapter` 定义 3 个核心方法（`discover_entries`、`extract_ui_rules`、`extract_network_calls_with_unresolved`）及可选扩展钩子：

* **`GenericClientAdapter`（默认 Web 跨栈底座）**：支持 React、Next.js、Vue、Svelte、Astro 及任意 JS/TS 工程；自动解析 `tsconfig.json` / `jsconfig.json`（含 JSONC 注释与尾逗号）中的 `baseUrl` 与 `paths` 别名，按目录层级生成唯一路由（`pages/`、`views/`、`screens/`），并通过 `js_ast` 执行死导入剪枝、JSX/TSX 按钮 AST 提取及共享 API 封装调用追踪。
* **`VueAdapter`（存量加速层）**：针对 Vue 2/3 企业存量项目保留路由树展开、路由边界隔离（嵌套独立子路由不混入父页）、双 `<script>` + `<script setup>` 合并、按 `ui_extraction.field_config_files` 显式配置的同级配置文件聚合、按 `ui_extraction.shell_component_tags` 与 `<component :is="...">` 的动态薄壳穿透、按活跃模板执行死 `.vue` 导入剪枝，并通过 `ui_markup.py` 对完整未截断模板与全局复用组件提取 `UIActionSpec`（透传外层弹窗/容器标题，不内联千行复用组件源码）。
* **`ManifestClientAdapter`（通用声明式入口底座）**：读取目标仓 `.casebuilder/entries.json`（可在 `.casebuilder.yml` 通过 `project.manifest_path` 自定义），以零框架硬编码的方式直连真实源码文件与可选后端端点列表，通吃 JavaFX / Qt / WPF / Android / iOS 及非标准动态路由工程；自动对 `.fxml`/`.xaml`/`.html` 等声明式标记提取 `UIActionSpec` 按钮清单；内置路径沙箱、文件存在性、行号范围与调用点锚定校验（漂移时触发 `HIGH` 级 `ANOMALY_MANIFEST_DRIFT` 门禁），并将清单指纹并入 `profile_hash` 联动 `--resume` 增量重跑。**红线：严禁通过有损转译壳（如生成假 `.vue`）接入，避免伪源码污染 `SourceLedger` 真源账本。**

---

## 五、CLI 5 子命令与产物生命周期

`case_builder/cli.py` 收敛为 5 个职责正交的子命令（公共工程与字典参数兼容写在子命令前或后）：

| 子命令 | 模型调用 | 核心行为与退出码约定 |
| :--- | :---: | :--- |
| `scan` | 0 Token | 扫描前端业务入口清单，支持 `--include` / `--exclude` / `--only-menu` / `--changed-since` 过滤。 |
| `audit` | 0 Token | 执行全仓守恒体检（输出 `audit_report.json`）或 `--golden-dir` 黄金基准回归；指定 `--fail-on-regression` 且存在退化或 `HIGH` 级集群时返回退出码 `1`。 |
| `build --entry <kw>` | 需要 LLM | 构建单个匹配入口的 SRS（`--mode srs`）或全套 SRS + 用例（`--mode full`）；支持 `--max-unit-workers` / `--max-units` 覆写 `ProgressivePolicy`；未通过门禁时隔离至 `drafts/` 并返回退出码 `1`。 |
| `all` | 需要 LLM | 批量并发构建全仓或过滤子集（`--workers`、`--limit`、`--resume`、`--changed-since` 及 `ProgressivePolicy` 选项）；存在失败或驳回入口时返回退出码 `1`。 |
| `export` | 0 Token | 基于已有 `features/*.json` 与最新 `DictCatalog` 纯离线重新生成 `README.md`、`all_test_cases.json`、`test_cases_matrix.csv` 与 `DATA_DICTIONARY.md`。 |
