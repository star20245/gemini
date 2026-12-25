# 编码需求映射 (Code to Requirements · v4.0)

基于 **纯预编译 `v2 sections[]` 协议** × **三段式运行引擎（0-LLM Plan / Execute / Aggregate）** × **CodeGraph 双消费工具层** 的自动化需求规格说明书（SRS）与端到端测试用例构建系统。

系统彻底告别脆弱的前端静态正则/AST 猜测与运行期 LLM 规划：由一次性 `code2req-compiler` Skill 精读任意技术栈源码（Vue / React / Tauri / JavaFX / Qt / WPF 等）生成 `version = 2` 纯嵌套 `sections[]` 清单（`.casebuilder/entries.json` 或 `.casebuilder/entries/*.json`），经 0-Token `audit` 校验锚点闭环与单任务体量后，交由 **0-LLM 物理任务规划器**（80% 常规轻页自然合为 `K=1` 保留 Stage-2 **98%+ KV-Cache**；重页与多弹窗按客观区块与 CodeGraph 去重体量确定性分治，每 Task 独享完整 24K 前端预算）和严格只读的 **VerificationGate（Tier-1 确定性门禁 + 未读按钮行自动解锁 + Tier-2 零历史语义盲审）** 沉淀可追溯的需求规格与端到端测试用例库，实现**“代码即文档、代码即测试资产”**。

---

## 一、设计文档与架构图

### 1. 系统总体架构（编译期 `v2 sections[]` × 三段式引擎 × CodeGraph 双消费工具层）

![v4.0 系统总体架构图](docs/assets/system-architecture.svg)

> **看图导读（左 → 中 → 右）**：
> - **左栏（编译期 · 一次性 AI Skill）**：由 `code2req-compiler` Skill 精读源码输出 `version = 2` 纯嵌套 `sections[]` 清单，经 `0-Token audit`（4 条机械闭环校验 + 0-LLM 物理规划同尺体检）核验零漂移后再交付运行期。
> - **中间（4 层单向 DAG 运行时，44 个生产模块 / ~11.4K LOC）**：**L1 编排层**（`CLI` / `PipelineOrchestrator` / 薄平铺 `FeatureRunner`）；**L2 三段式核心引擎**（`① 0-LLM Plan → ② Execute (独享 24K 前端 + 只读 Gate) → ③ Aggregate (0-LLM 归约 + 后置弹性用例)`）；**L3 横切底座与领域契约**；**L4 CodeGraph 双消费工具层**（A 面 0-Token 5ms 预查 `dedup_exec_chars` / 骨架+Schema SPI / `origin_file`；B 面 4 个只读 Agent 工具）。
> - **右栏（⑥ Store 交付隔离）**：`AssetRepository` 为唯一发布闸门——`PASS` 进入 `features/` 正式交付，`FAIL` 落入 `drafts/` 墓碑隔离并自动撤回旧版。

### 2. 三段式运行与轻/重页确定性分流流水线（一个页面进来怎么跑完）

![v4.0 轻重页物理规划与数据流水线](docs/assets/progressive-data-pipeline.svg)

> **看图导读（自上而下，关注中间 0-LLM 物理分流与底部合流）**：
> - **顶部 ① 静态装载（0-LLM）**：`ManifestClientAdapter` 不截断加载 `v2 sections[]`，结合 CodeGraph A 面切片与 `origin_file` 产出不可变 `PageFacts`。
> - **左路 · 80% 常规轻页快路径（`K=1`）**：全页 `≤ 6 路由` 且去重后端 `≤ 22,000c` → 零线程池、`UnitProjector` 独享 24K 渲染前端 → `SrsSynthesizer` → `AssetMerger` 透传 `messages` → Stage 2 续接对话前缀保留 **98%+ KV-Cache**。
> - **右路 · 重页与多弹窗物理分治（`K>1`）**：100% 确定性按 `entry.sections[]` 逐区块检查——达标区块 `1 section = 1 Task`；纯 UI 区块独立成 0 路由 Task；单区块超载时按 Controller → 静态路径子段 → CodeGraph 最小增量拆为主/从子任务（整套保留 `section.files`，通用按钮归主子任务），每个 Task 独享 24K 前端预算与 18K~32K 后端预算，最后经 `AssetMerger` 零 LLM 归约与后置并行 Stage 2 合成用例。

### 3. 只读实证门禁与后置 Stage 2 流转

![只读实证门禁与后置 Stage 2 流转图](docs/assets/verification-flow.svg)

### 4. 设计文档索引

1. **[系统总体架构与模块真源 (`docs/01-architecture.md`)](docs/01-architecture.md)**  
   阐述 `v4.0` 纯预编译 `v2 sections[]` 协议、三段式核心引擎、CodeGraph L4 双消费工具层、44 模块 5 层单向依赖 DAG 与 CLI 5 子命令。
2. **[三段式实证引擎与只读双层门禁 (`docs/02-agent-and-gates.md`)](docs/02-agent-and-gates.md)**  
   阐述 0-LLM `ExecutionPlanner`、按 Task 独享 24K 渲染、`SrsSynthesizer`、`AssetMerger.merge_and_hydrate`、后置弹性 `TestCaseSynthesizer` 与只读 `VerificationGate`（含未读 `MISSING_UI_BUTTON` 解锁）。
3. **[`v4.0` 架构重构设计与实施计划 (`docs/08-v4-architecture-refactor-plan.md`)](docs/08-v4-architecture-refactor-plan.md)**  
   记录 `v4.0` 架构重构的源码级根因、4 项拍板决策、`version = 2` 完整协议规范、M1–M5 里程碑追踪与实证对照。
4. **[跨栈接入、工程配置与便携规则 (`docs/03-customization-and-dialects.md`)](docs/03-customization-and-dialects.md)**  
   阐述 `.casebuilder.yml` 配置、`DictCatalog` 字典/菜单/角色目录与 `.casebuilder/rules.yml` 便携规则层。
5. **[离线体检、黄金基准与发布评测 (`docs/04-audit-and-benchmarks.md`)](docs/04-audit-and-benchmarks.md)**  
   阐述 0-Token `audit` 守恒探针、6 套黄金基准防回归门禁与 `docs/benchmarks/` 历史基线归档。

---

## 二、4 层正交包结构（44 个生产模块 · 底层 5 层单向依赖 DAG）

```text
case_builder/
├── config.py                  # L3 底座 (DAG L0): PipelineConfig + ProjectConfig + ProgressivePolicy (max_routes=6 / max_exec_chars=22000)
├── entities.py                # L3 底座 (DAG L0): 领域契约单一真源 (FeatureAsset / SubUseCaseSpec / BehaviorUnitPlan / Patch)
├── languages.py               # L3 底座 (DAG L0): 多语言扩展名、代码围栏语言与行锚点正则单一真源
├── utils.py                   # L3 底座 (DAG L0): LLMBaseModel、norm_rel_path、预算裁剪、原子写盘与路径沙箱
├── workspace/                 # L4 CodeGraph A面 (DAG L1): 代码仓与图谱基础设施
│   ├── models.py              #   CallTreeNode / BackendSlice 共享切片模型
│   ├── repo_index.py          #   单次遍历线程安全文件、行列表与 SHA256[:12] 内容哈希缓存
│   ├── normalizer.py          #   网关前缀、ContextPath、后缀剥离与路径参数归一化
│   ├── schema_extractor.py    #   后端 ORM/SQL 表结构提取 SPI (ISchemaExtractor + 默认 JavaOrmSchemaExtractor)
│   └── graph_store.py         #   ORM 无关 CodeGraph SQLite 只读连接池、路由 CTE、跨层边 (含 origin_file) 与 FTS5
├── frontend/                  # L3 预编译协议层 (DAG L2): 纯 v2 sections[] 清单加载与 4 条漂移门禁
│   ├── models.py              #   ClientEntry / ClientSectionSpec / UIRules / UIActionSpec / NetworkCall / IClientAdapter
│   └── manifest.py            #   ManifestClientAdapter (严格 version=2、local 归属校验、跨区块端点互斥、不提前截断)
├── context/                   # L2 静态装载与投影 (DAG L3): 零 Prompt / 零 FeatureAsset / 零 subprocess
│   ├── models.py              #   不可变 PageFacts / UnitScope / AnomalySignal
│   ├── formatter.py           #   SliceFormatter 切片排序/去重/三轮预算渲染、UI 按钮骨架与 is_write_slice
│   ├── progressive.py         #   无状态 UnitProjector: dedup_exec_chars 与按 Task 独享 24K 前端渲染
│   ├── rules.py               #   4 字段便携规则层 (.casebuilder/rules.yml)
│   ├── catalog.py             #   轻量字典/菜单/角色目录 (仓库静态枚举 + --dict-file/--context-file)
│   └── builder.py             #   ContextBuilder 双通道静态切片提取与 extract_page_facts()
├── llm/                       # L3 底座 (DAG L4): 模型网关与 Schema 编解码工具
├── agent/                     # L1 + L2 + L3 (DAG L5): 三段式执行与只读双层实证门禁
│   ├── planner.py             #   L2 ① Plan: 0-LLM 物理 ExecutionPlanner (sections[] + ≤6路由/≤22k，断开 IModelProvider)
│   ├── stage1.py              #   L2 ② Execute: SrsSynthesizer (单 Task SRS 合成 + 按钮闭环)
│   ├── merger.py              #   L2 ③ Aggregate: AssetMerger (K=1 透传 / K>1 0-LLM 归约 + 静态表去重 + O(1) 按钮守恒)
│   ├── stage2.py              #   L2 ③ Aggregate: TestCaseSynthesizer (后置弹性用例 + K=1 KV-Cache 复用)
│   ├── gate.py / critic.py / verifier.py / ledger.py / tools.py / loop.py / prompts.py / models.py
│   └── runner.py              #   L1: 薄平铺 FeatureRunner
├── store/                     # L2 ⑥ Store (DAG L6): 交付隔离仓储 (features/ | drafts/) 与多格式导出
├── audit.py                   # L1 编排 (DAG L7): 0-Token 清单漂移 + 0-LLM 物理规划同尺体检 + 6 套黄金基准
├── pipeline.py                # L1 编排 (DAG L7): 同步并发调度、Git --changed-since 与内容寻址 --resume
└── cli.py                     # L1 编排 (DAG L7): 5 子命令: scan | build | all | export | audit
```

---

## 三、快速开始

### 1. 环境与安装
* **Python**: `>= 3.10`
* **CodeGraph CLI**：`npm install -g @colbymchenry/codegraph`
* **安装依赖**：`pip install -r requirements.txt && pip install -e .`

### 2. 标准 4 步工作流
```bash
# 1. 目标项目建立/同步 CodeGraph 索引
codegraph init -i

# 2. 使用 code2req-compiler Skill 预编译生成 version=2 的 .casebuilder/entries.json，并用 0-Token audit 验收
python run_builder.py audit --project /path/to/repo --fail-on-regression

# 3. 单模块调试或全仓并发构建 (默认不生成 Mermaid 流程图，按需加 --include-flowchart 开启)
python run_builder.py build --project /path/to/repo --entry 部门管理
python run_builder.py all --project /path/to/repo --workers 4 --resume

# 4. 纯离线重新导出 Markdown / JSON / CSV 交付包
python run_builder.py export --project /path/to/repo
```

> **双 Skill 闭环**：
> - **前端预编译 Skill**：[skills/code2req-compiler/SKILL.md](skills/code2req-compiler/SKILL.md) —— 引导 AI 按菜单树与客观界面区块精读源码，生成 `version = 2` 纯嵌套 `sections[]` 清单（`.casebuilder/entries.json` 或分片 `.casebuilder/entries/<module>.json`），并通过 `audit --fail-on-regression` 核验零漂移。
> - **全流程执行 Skill**：[skills/code2req/SKILL.md](skills/code2req/SKILL.md) —— 引导 AI 自动执行索引、体检、生成与续跑闭环。

### 3. 运行测试与黄金基准门禁
```bash
pytest -q
python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression
```
