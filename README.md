# 编码需求映射 (Code to Requirements · v3.1)

基于 **CodeGraph 代码拓扑图谱** 与 **4 层正交 × 6 阶段实证管道** 的自动化需求规格说明书（SRS）与端到端测试用例构建系统。

系统从前端业务菜单、页面入口或声明式清单（`.casebuilder/entries.json` 或 `.casebuilder/entries/*.json` 模块分片，支持由 `code2req-compiler` Skill 跨技术栈逐页精读预编译）出发，结合 **PathNormalizer 路由归一化**、**CodeGraph 跨层拓扑边 (`client→server`)**、**可插拔 `ISchemaExtractor` 后端表结构提取** 与 **跨栈无截断 UI 按钮实证提取** 产出不可变 `PageFacts`；80% 常规页直走 **0-LLM `U=1` 快路径（续接 Stage-1 KV-Cache）**，复杂巨页走 **② `Plan (R+A 强 ID 互斥拆解)` → ③ `Stage 1 (并行 SRS + 单元按钮闭环)` → ④ `Reduce (0-LLM 归约与 O(1) 按钮守恒)` → ⑤ `Stage 2 (后置弹性用例)`**，经严格只读的 **VerificationGate（Tier-1 确定性门禁 + Tier-2 跨文件零历史语义盲审）** 沉淀可追溯的需求规格资产与端到端测试用例库，实现**“代码即文档、代码即测试资产”**。

---

## 一、设计文档与架构图

![v3.1 系统总体架构图](docs/assets/system-architecture.svg)

![v3.1 6 阶段渐进式分治与后置弹性用例流水线](docs/assets/progressive-data-pipeline.svg)

![v3.1 只读实证门禁与后置 Stage 2 流转图](docs/assets/verification-flow.svg)

1. **[系统总体架构与模块真源 (`docs/01-architecture.md`)](docs/01-architecture.md)**  
   阐述 v3.1 **4 层正交 × 6 阶段管道**、底层 5 层单向依赖 DAG（48 个生产模块）、双向可插拔 SPI（前端 `IClientAdapter` + 后端 `ISchemaExtractor`）、不可变 `PageFacts`/`UnitScope` 边界、CLI 5 子命令与交付物生命周期。
2. **[6 阶段实证智能体与只读双层门禁 (`docs/02-agent-and-gates.md`)](docs/02-agent-and-gates.md)**  
   阐述薄平铺 `FeatureRunner`、`ExecutionPlanner`（0-LLM `U=1` 快路径 + `R+A` 强 ID 互斥分配）、`SrsSynthesizer`、`AssetMerger.merge_and_hydrate`、后置弹性 `TestCaseSynthesizer`（`compute_case_budget`）、只读 `VerificationGate`（Tier-1 `CRITIC_GATE_VERSION = "5"` + Tier-2 跨文件独立 `body_only` 语义盲审）与 `SourceLedger`。
3. **[跨栈接入、工程配置与便携规则 (`docs/03-customization-and-dialects.md`)](docs/03-customization-and-dialects.md)**  
   阐述零改源码接入 React / Next.js / Vue / Tauri / JavaFX / Qt / WPF 等多端工程（含 `.casebuilder/entries.json` 与 `.casebuilder/entries/*.json` 分片清单）、`.casebuilder.yml` 五段声明式配置（含 `project.include_flowchart`）、`DictCatalog` 轻量字典/菜单/角色目录，以及 `.casebuilder/rules.yml` 4 字段便携规则层。
4. **[离线体检、黄金基准与发布评测 (`docs/04-audit-and-benchmarks.md`)](docs/04-audit-and-benchmarks.md)**  
   阐述 0-Token `code2req audit` 守恒探针（`INV-00/01/02/04/05`）与根因聚类、6 套黄金基准防回归门禁、`run_summary.json` 质量/账单/慢页诊断及 `docs/benchmarks/` 基准归档索引。
5. **[页面粒度上限与渐进式演进分析 (`docs/05-granularity-limits-and-evolution.md`)](docs/05-granularity-limits-and-evolution.md)**  
   记录 62 页基线瓶颈分析、3 组对照实验复盘及 Step 2 重构对 P0/P1/P2 演进目标的闭环状态。
6. **[Step 2 架构重构方案与里程碑记录 (`docs/06-step2-architecture-refactor-plan.md`)](docs/06-step2-architecture-refactor-plan.md)**  
   记录 M1–M6 四层正交化重构的实施清单、机械守卫与提交追踪。

---

## 二、4 层正交包结构（底层 5 层单向依赖 DAG）

```text
case_builder/
├── config.py                  # L3 底座 (DAG L0): PipelineConfig (含 include_flowchart 默认关闭) + ProjectConfig + ProgressivePolicy
├── entities.py                # L3 底座 (DAG L0): 领域契约单一真源 (FeatureAsset / SubUseCaseCoreSpec / SubUseCaseSpec / BehaviorUnitPlan / Patch)
├── languages.py               # L3 底座 (DAG L0): 多语言扩展名、代码围栏语言与行锚点正则单一真源
├── utils.py                   # L3 底座 (DAG L0): LLMBaseModel 容错基座、norm_rel_path、预算裁剪、原子写盘与路径沙箱
├── workspace/                 # L4 后端 SPI (DAG L1): 代码仓与图谱基础设施
│   ├── models.py              #   CallTreeNode / BackendSlice 共享切片模型
│   ├── repo_index.py          #   单次遍历线程安全文件、行列表与 SHA256[:12] 内容哈希缓存
│   ├── normalizer.py          #   网关前缀、ContextPath、后缀剥离与路径参数归一化
│   ├── schema_extractor.py    #   后端 ORM/SQL 表结构提取 SPI (ISchemaExtractor + 默认 JavaOrmSchemaExtractor)
│   └── graph_store.py         #   ORM 无关 CodeGraph SQLite 只读连接池、路由 CTE、跨层边与 FTS5 检索
├── frontend/                  # L4 前端 SPI (DAG L2): 客户端入口与网络调用静态扫描
│   ├── models.py              #   ClientEntry / UIRules / UIActionSpec / NetworkCall / IClientAdapter 3 方法 SPI
│   ├── ui_markup.py           #   框架无关声明式标记扫描 (HTML/Vue/Svelte/FXML/XAML 活跃与注释按钮、权限指令)
│   ├── js_ast.py              #   Tree-sitter JS/TS/TSX/SFC 常量、导入、死导入裁剪、JSX 按钮与调用链提取
│   ├── generic.py             #   通用跨栈适配器 (React/Next/Tauri/TS/JS，支持 tsconfig paths 与 JSX 按钮提取)
│   ├── manifest.py            #   声明式入口清单适配器 (.casebuilder/entries.json 与 entries/**/*.json 分片与漂移门禁)
│   └── vue.py                 #   Vue 2/3 存量加速适配器 (路由边界隔离、死导入裁剪、全局复用组件按钮提取、薄壳穿透)
├── context/                   # L2 ① Context (DAG L3): 纯静态事实与投影 (零 Prompt / 零 FeatureAsset / 零 subprocess)
│   ├── models.py              #   不可变 PageFacts / UnitScope / AnomalySignal 结构化契约
│   ├── formatter.py           #   SliceFormatter 切片排序/共享去重/三轮预算渲染、UI 按钮骨架与 is_write_slice
│   ├── progressive.py         #   无状态 UnitProjector: S0 事实索引与 S2 强 ID (R+A) UnitScope 投影
│   ├── rules.py               #   4 字段便携规则层 (.casebuilder/rules.yml: id/role/when/text)
│   ├── catalog.py             #   轻量字典/菜单/角色目录 (仓库静态枚举 + --dict-file/--context-file)
│   └── builder.py             #   ContextBuilder 双通道静态切片提取与 extract_page_facts()
├── llm/                       # L3 底座 (DAG L4): 模型网关与 Schema 编解码工具
│   ├── schema.py              #   Pydantic Prompt 示例模板生成、紧凑校验错误压缩与弹性列表解析
│   └── provider.py            #   OpenAI 兼容同步连接池网关 (tools XOR json_schema + RunTelemetry)
├── agent/                     # L1 + L2 ②~⑤ + L3 (DAG L5): 6 阶段执行与只读双层实证门禁 (4 个 L2 阶段零跨阶段互调)
│   ├── models.py              #   L3: 阶段交接不可变结构 ExecutionPlan / UnitSrsResult
│   ├── prompts.py             #   L3: PromptRenderer 唯一提示词真源 (build_srs_system_prompt 按 include_flowchart 动态派生)
│   ├── loop.py                #   L3: 通用 ReAct 状态机内核 (AgentLoop / GateResult / LoopResult，零业务耦合)
│   ├── gate.py                #   L3: 严格只读 VerificationGate (evaluate_srs / evaluate_cases / compute_verification_tiers)
│   ├── ledger.py              #   L3: SourceLedger (from_unit_scope 工厂、行区间账本、注解上溯与未观察区间计算)
│   ├── tools.py               #   L3: 4 个只读工具 (codegraph_explore / read_code_lines / search_code / outline_file)
│   ├── critic.py              #   L3: Tier-1 确定性门禁 (v5，含单元必覆按钮与空尾结构门禁) + 3 条语言无关 rule_lint
│   ├── verifier.py            #   L3: Tier-2 零历史预算装箱语义盲审器 (子集自动拆独立跨文件 body_only 并发批)
│   ├── planner.py             #   L2 ② Plan: ExecutionPlanner (0-LLM U=1 快路径 + U=K 互斥 R+A 强 ID 校准)
│   ├── stage1.py              #   L2 ③ Stage 1: SrsSynthesizer (单单元 SRS 合成 + 按钮闭环 + 可选流程图 Schema)
│   ├── merger.py              #   L2 ④ Reduce: AssetMerger.merge_and_hydrate (U=1 透传 / U>1 0-LLM 归约 + 附录水合 + O(1) 按钮守恒)
│   ├── stage2.py              #   L2 ⑤ Stage 2: TestCaseSynthesizer (后置弹性 compute_case_budget + U=1 KV-Cache 复用 + U>1 并行合成)
│   └── runner.py              #   L1: 薄平铺 FeatureRunner (零自我递归、单单元失败隔离重试 1 次直落 drafts/，无回退单轨)
├── store/                     # L2 ⑥ Store (DAG L6): 交付隔离仓储与多格式导出
│   ├── repository.py          #   O(1) 增量落盘、drafts/ 驳回隔离与旧版撤回、离线重导出
│   └── exporters.py           #   Markdown / JSON / CSV 统一导出器 (含数据字典锚点联跳与按需 Mermaid 渲染)
├── audit.py                   # L1 编排 (DAG L7): 离线全仓体检、基线回归对比与 6 套黄金基准门禁
├── pipeline.py                # L1 编排 (DAG L7): 同步并发调度器 (ThreadPoolExecutor、Git --changed-since、内容寻址 --resume)
└── cli.py                     # L1 编排 (DAG L7): 5 个核心子命令: scan | build | all | export | audit
```

---

## 三、快速开始

### 1. 环境与安装
* **Python**: `>= 3.10`
* **CodeGraph CLI**（用于生成 `.codegraph/codegraph.db` 跨层拓扑图库）：
  ```bash
  npm install -g @colbymchenry/codegraph
  ```
* **安装项目依赖**：
  ```bash
  pip install -r requirements.txt
  pip install -e .
  ```

### 2. 标准 4 步工作流
```bash
# 1. 目标项目建立/同步 CodeGraph 索引
codegraph init -i

# 2. 0-Token 扫描前端入口与离线体检
python run_builder.py scan --project /path/to/repo
python run_builder.py audit --project /path/to/repo --output audit_report.json

# 3. 单模块调试或全仓并发构建 (默认不生成 Mermaid 流程图以节省输出 Token，按需加 --include-flowchart 开启)
python run_builder.py build --project /path/to/repo --entry 部门管理
python run_builder.py all --project /path/to/repo --workers 4 --resume

# 4. 纯离线重新导出 Markdown / JSON / CSV 交付包
python run_builder.py export --project /path/to/repo
```

> **跨栈接入提示**：前端位于仓库根目录或非标准子目录时，显式传入 `--client-dir <dir>`（React/Next/Tauri 等加 `--framework generic`）；任意非标前端或桌面端（Vue 定制封装 / React / Tauri / JavaFX / Qt / WPF）只需在仓库提供 `.casebuilder/entries.json` 或 `.casebuilder/entries/<module>.json` 分片目录即可自动启用 `manifest` 适配器，详见 [`docs/03-customization-and-dialects.md`](docs/03-customization-and-dialects.md)。
>
> **AI 编程助手驱动（双 Skill 闭环）**：
> - **前端预编译 Skill**：[skills/code2req-compiler/SKILL.md](skills/code2req-compiler/SKILL.md) —— 引导 AI 按菜单树/模块逐页精读源码并分片生成 `.casebuilder/entries/<module>.json`，配合 `audit --fail-on-regression`（0-Token 源码漂移校验）消除脆弱正则解析。
> - **全流程执行 Skill**：[skills/code2req/SKILL.md](skills/code2req/SKILL.md) —— 引导 AI 编码助手自动执行上述索引、体检、生成与续跑闭环。

### 3. 运行测试与黄金基准门禁
```bash
# 运行全部单元测试与四层正交架构守卫
pytest -q

# 运行 6 套脱敏黄金基准回归门禁
python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression
```

---

## 四、交付产出物 (`output_cases/`)

仅同时通过 Tier-1 确定性门禁与 Tier-2 语义盲审的功能页才会进入正式交付目录；未通过门禁的草稿隔离写入 `drafts/` 并自动撤回旧版正式文件。

* `README.md`：通过门禁的功能总览表（规则数、用例数、锚点命中率、语义实证率与详情链接）
* `features/*.md` & `features/*.json`：逐功能需求规格说明书（含子用例、操作步骤表、可选 Mermaid 流程图、接口契约、库表映射、业务规则矩阵与弹性验收用例）及强类型 JSON 资产
* `all_test_cases.json` / `test_cases_matrix.csv`：全量结构化 JSON 与 UTF-8 BOM Excel 兼容用例矩阵
* `DATA_DICTIONARY.md`：已加载全局数据字典附录（带锚点索引，供单页字段直连跳转）
* `drafts/<sha256(key)>.json`：未通过门禁的隔离草稿与驳回明细（墓碑屏蔽，供 `--resume` 定向重跑，通过后自动清除）
* `run_summary.json` & `run.log`：运行级 `RunTelemetry` Token/耗时账单、门禁首过率、语义实证率、Top-5 最慢模块与过程日志
* `progressive_index/<功能名>.md`：复杂页 S0 轻量事实索引与 S1 `R+A` 动作单元拆解快照
