# 编码需求映射 (Code to Requirements · v3.0)

基于 **CodeGraph 代码拓扑图谱** 与 **单轨实证智能体** 的自动化需求规格说明书（SRS）与端到端测试用例构建系统。

系统从前端业务菜单、页面入口或声明式清单（`.casebuilder/entries.json` 或 `.casebuilder/entries/*.json` 模块分片，支持由 `code2req-compiler` Skill 跨技术栈逐页精读预编译）出发，结合 **PathNormalizer 路由归一化**、**CodeGraph 跨层拓扑边 (`client→server`)** 与 **跨栈无截断 UI 按钮实证提取** 构建全链路上下文；复杂大页自动走 **S0 事实索引 → S1 动作单元拆解 → 并行调查 → S4 确定性合并** 渐进式披露，并通过单轨 ReAct 调查循环及 **Tier-1 确定性门禁（锚点/按钮/规则对齐）+ Tier-2 零历史语义盲审**，沉淀可追溯的需求规格资产与端到端测试用例库，实现**“代码即文档、代码即测试资产”**。

---

## 一、设计文档与架构图

![v3.0 系统总体架构图](docs/assets/system-architecture.svg)

![v3.0 渐进式披露与动态区间预算数据处理流](docs/assets/progressive-data-pipeline.svg)

![v3.0 智能体实证与双层门禁流转图](docs/assets/verification-flow.svg)

1. **[系统总体架构与模块真源 (`docs/01-architecture.md`)](docs/01-architecture.md)**  
   阐述 v3.0 极简设计原则、5 层单向依赖 DAG（42 个生产模块）、双通道跨层对齐（路由 CTE + CodeGraph 跨层边）、跨栈 UI 操作按钮实证骨架、`ProgressivePolicy`、`GenericClientAdapter` / `VueAdapter` / `ManifestClientAdapter` 边界、CLI 5 子命令与交付物生命周期。
2. **[单轨实证智能体与双层门禁 (`docs/02-agent-and-gates.md`)](docs/02-agent-and-gates.md)**  
   阐述单轨 ReAct 状态机（`EXPLORE` → `DRAFT`/`PATCH` → `GATE` → 串行 `STAGE2` KV-Cache 复用）、`SourceLedger` 源码观察账本、4 个只读调查工具、Tier-1 确定性门禁（`CRITIC_GATE_VERSION = "5"` + UI 按钮实证校验 + 3 条语言无关 `rule_lint`）与 Tier-2 零历史语义盲审。
3. **[跨栈接入、工程配置与便携规则 (`docs/03-customization-and-dialects.md`)](docs/03-customization-and-dialects.md)**  
   阐述零改源码接入 React / Next.js / Vue / Tauri / JavaFX / Qt / WPF 等多端工程（含 `.casebuilder/entries.json` 与 `.casebuilder/entries/*.json` 分片清单）、`.casebuilder.yml` 五段声明式配置、`DictCatalog` 轻量字典/菜单/角色目录，以及 `.casebuilder/rules.yml` 4 字段便携规则层。
4. **[离线体检、黄金基准与发布评测 (`docs/04-audit-and-benchmarks.md`)](docs/04-audit-and-benchmarks.md)**  
   阐述 0-Token `code2req audit` 守恒探针（`INV-00/01/02/04/05`）与根因聚类、6 套黄金基准防回归门禁、`run_summary.json` 质量/账单/慢页诊断及 `docs/benchmarks/` 基准归档索引。
5. **[页面粒度上限与渐进式演进分析 (`docs/05-granularity-limits-and-evolution.md`)](docs/05-granularity-limits-and-evolution.md)**  
   阐述复杂页面粒度上限与 `S0` 事实索引、`S1` 动作单元拆解（`PageBehaviorPlan`）、并行单元取证与 `S4` 确定性合并设计。

---

## 二、5 层极简包结构

```text
case_builder/
├── config.py          # Layer 0: PipelineConfig 运行配置 + ProjectConfig (.casebuilder.yml) + ProgressivePolicy 渐进式策略
├── entities.py        # Layer 0: 领域资产与结构化契约单一真源 (FeatureAsset / SubUseCaseSpec / BusinessRuleEntity / TableSchemaEntity / PageBehaviorPlan / Patch)
├── languages.py       # Layer 0: 多语言扩展名、代码围栏语言与行锚点正则单一真源
├── utils.py           # Layer 0: LLMBaseModel 容错基座、norm_rel_path、预算裁剪、原子写盘、路径沙箱与编号行渲染
├── workspace/         # Layer 1: 代码仓基础设施
│   ├── repo_index.py  #   单次遍历线程安全文件、行列表与 SHA256[:12] 内容哈希缓存
│   ├── normalizer.py  #   网关前缀、ContextPath、.do/.action 后缀与路径参数归一化
│   └── graph_store.py #   CodeGraph SQLite 线程局部连接池、路由 CTE、跨层边、FTS5 与库表提取
├── frontend/          # Layer 2a: 客户端入口与网络调用静态扫描
│   ├── models.py      #   ClientEntry / UIRules / UIActionSpec / NetworkCall / IClientAdapter 3 方法 SPI
│   ├── ui_markup.py   #   框架无关声明式标记扫描 (HTML/Vue/Svelte/FXML/XAML 活跃与注释按钮、权限指令、组件挂载容器)
│   ├── js_ast.py      #   Tree-sitter JS/TS/TSX/SFC 常量、导入、死导入裁剪、JSX 按钮与调用链提取
│   ├── generic.py     #   通用跨栈适配器 (React/Next/Tauri/TS/JS，支持 tsconfig paths 与 JSX 按钮提取)
│   ├── manifest.py    #   声明式入口清单适配器 (.casebuilder/entries.json 与 entries/**/*.json 分片合并、widget_refs 与 {{...}} 漂移门禁)
│   └── vue.py         #   Vue 2/3 存量加速适配器 (路由边界隔离、死导入裁剪、全局复用组件按钮提取、薄壳穿透)
├── context/           # Layer 2b: 轻量先验目录与静态上下文装配
│   ├── models.py      #   EntryContext 与 AnomalySignal 结构化上下文契约
│   ├── formatter.py   #   SliceFormatter 切片排序/共享去重/三轮预算渲染、UI 按钮骨架（区分整页/单单元防串味）与 is_write_slice
│   ├── progressive.py #   ProgressiveProjector S0 轻量事实索引（含活跃按钮入口）与 S2 单元隔离上下文投影
│   ├── rules.py       #   4 字段便携规则层 (.casebuilder/rules.yml: id/role/when/text)
│   ├── catalog.py     #   轻量字典/菜单/角色目录 (仓库静态枚举 + --dict-file/--context-file)
│   └── builder.py     #   ContextBuilder 双通道切片提取编排与兼容 Facade
├── llm/               # Layer 3a: 模型网关与 Schema 编解码工具
│   ├── schema.py      #   Pydantic Prompt 示例模板生成、紧凑校验错误压缩与弹性列表解析
│   └── provider.py    #   OpenAI 兼容同步连接池网关 (tools XOR json_schema + RunTelemetry)
├── agent/             # Layer 3b: 单轨实证智能体内核
│   ├── loop.py        #   通用 ReAct 状态机内核 (AgentLoop / GateResult / LoopResult，零业务耦合)
│   ├── prompts.py     #   系统提示词与 Stage 1/2/S1 阶段提示词模板 (动态注入 max_routes_per_unit)
│   ├── planner.py     #   ProgressivePlanner S1 route_ids/assigned_actions 强绑定拆解、三元组容量重平衡与按 api_ref 确定性归位
│   ├── merger.py      #   AssetMerger S4 确定性合并、子用例同名按钮去重、静态真源锚定表去重与 critic_history/rule_lint 聚合
│   ├── ledger.py      #   SourceLedger (from_entry_context 工厂、观察文件/行区间账本、注解上溯与未观察区间诚实报告)
│   ├── tools.py       #   4 个只读工具 (codegraph_explore / read_code_lines / search_code / outline_file)
│   ├── critic.py      #   Tier-1 确定性门禁 (v5，含单元级 UI 按钮与空尾结构门禁) + 3 条语言无关 rule_lint
│   ├── verifier.py    #   Tier-2 零历史预算装箱语义盲审器 (strict / warn / off)
│   └── runner.py      #   FeatureInvestigator (S0→S1→并行单元+单轨容错→S4 合并 + Explore -> Draft/Patch -> Gate -> Stage2)
├── store/             # Layer 4a: 交付隔离仓储与多格式导出
│   ├── repository.py  #   O(1) 增量落盘、drafts/ 驳回隔离与撤回、离线重导出
│   └── exporters.py   #   Markdown / JSON / CSV 统一导出器 (含数据字典锚点联跳)
├── audit.py           # Layer 4b: 离线全仓体检、基线回归对比与 6 套黄金基准门禁
├── pipeline.py        # Layer 4b: 同步并发调度器 (ThreadPoolExecutor、内容寻址 --resume、progressive_index、run.log/summary)
└── cli.py             # Layer 4b: 5 个核心子命令: scan | build | all | export | audit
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

# 3. 单模块调试或全仓并发构建 (支持 --mode srs | full，--resume 内容哈希断点续跑)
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
# 运行全部单元测试与架构净度守卫
pytest -q

# 运行 6 套脱敏黄金基准回归门禁
python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression
```

---

## 四、交付产出物 (`output_cases/`)

仅同时通过 Tier-1 确定性门禁与 Tier-2 语义盲审的功能页才会进入正式交付目录；未通过门禁的草稿隔离写入 `drafts/` 并自动撤回旧版正式文件。

* `README.md`：通过门禁的功能总览表（规则数、用例数、锚点命中率、语义实证率与详情链接）
* `features/*.md` & `features/*.json`：逐功能需求规格说明书（含子用例、流程图、接口契约、库表映射、业务规则矩阵与验收用例）及强类型 JSON 资产
* `all_test_cases.json` / `test_cases_matrix.csv`：全量结构化 JSON 与 UTF-8 BOM Excel 兼容用例矩阵
* `DATA_DICTIONARY.md`：已加载全局数据字典附录（带锚点索引，供单页字段直连跳转）
* `drafts/<sha256(key)>.json`：未通过门禁的隔离草稿与驳回明细（供 `--resume` 重试修复）
* `run_summary.json` & `run.log`：运行级 `RunTelemetry` Token/耗时账单、门禁首过率、语义实证率、Top-5 最慢模块与过程日志
* `progressive_index/<功能名>.md`：复杂页 S0 轻量事实索引与 S1 动作单元拆解快照
