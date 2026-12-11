# 编码需求映射 (Code to Requirements · v3)

基于 **CodeGraph 代码拓扑图谱** 与 **渐进式披露实证智能体** 的自动化需求规格说明书（SRS）与端到端测试用例构建系统。

系统从前端业务菜单与页面入口出发，结合 **PathNormalizer 路由归一化** 与 **CodeGraph 跨层拓扑边 (`client→server`)** 双通道切片；针对常规页面执行单轨 ReAct 调查，针对复杂大页面自动启用 **S0 事实索引 → S1 动作单元拆解 → 并行单元级调查 → S4 确定性资产合并** 的渐进式披露机制，经 **Tier-1 确定性锚点校验 + Tier-2 零历史语义盲审** 双层门禁后沉淀可追溯的需求规格资产与端到端测试用例库，实现**“代码即文档、代码即测试资产”**。

---

## 一、设计文档与架构图

![v3 系统总体架构图](docs/assets/system-architecture.svg)

![v3 渐进式披露与双层门禁流转图](docs/assets/verification-flow.svg)

1. **[系统总体架构与模块真源 (`docs/01-architecture.md`)](docs/01-architecture.md)**  
   阐述 v3 极简设计原则、5 层单向依赖 DAG（33 个生产模块）、双通道跨层对齐（路由 CTE + CodeGraph 跨层边）、`GenericClientAdapter` / `VueAdapter` 边界、CLI 5 子命令与交付物生命周期。
2. **[单轨实证智能体与双层门禁 (`docs/02-agent-and-gates.md`)](docs/02-agent-and-gates.md)**  
   阐述单轨 ReAct 状态机（`EXPLORE` → `DRAFT`/`PATCH` → `GATE` → 串行 `STAGE2` KV-Cache 复用）、`SourceLedger` 源码观察账本、4 个只读调查工具、Tier-1 确定性门禁（`CRITIC_GATE_VERSION = "5"` + 3 条语言无关 `rule_lint`）与 Tier-2 零历史语义盲审。
3. **[跨栈接入、工程配置与便携规则 (`docs/03-customization-and-dialects.md`)](docs/03-customization-and-dialects.md)**  
   阐述零改源码接入 React / Next.js / Tauri / Rust / Go / Python 等多技术栈工程、`.casebuilder.yml` 四段声明式配置、`DictCatalog` 轻量字典/菜单/角色目录，以及 `.casebuilder/rules.yml` 4 字段便携规则层。
4. **[离线体检、黄金基准与发布评测 (`docs/04-audit-and-benchmarks.md`)](docs/04-audit-and-benchmarks.md)**  
   阐述 0-Token `code2req audit` 守恒探针（`INV-00/01/02/04/05`）与根因聚类、4 套黄金基准防回归门禁、`run_summary.json` 质量/账单/慢页诊断及 `docs/benchmarks/` 基准归档索引。
5. **[页面粒度上限与渐进式演进分析 (`docs/05-granularity-limits-and-evolution.md`)](docs/05-granularity-limits-and-evolution.md)**  
   阐述单页 Context 预算天花板分析，以及 `S0` 轻量事实索引、`S1` 动作单元拆解（`PageBehaviorPlan`）、并行单元取证与 `S4` 零冲突确定性合并的渐进式披露架构设计。

---

## 二、5 层极简包结构

```text
case_builder/
├── config.py          # Layer 0: PipelineConfig 运行配置 + ProjectConfig (.casebuilder.yml)
├── languages.py       # Layer 0: 多语言扩展名、代码围栏语言与行锚点正则单一真源
├── utils.py           # Layer 0: LLMBaseModel 容错基座、原子写盘、路径沙箱与编号行渲染
├── workspace/         # Layer 1: 代码仓基础设施
│   ├── repo_index.py  #   单次遍历线程安全文件、行列表与 SHA256[:12] 内容哈希缓存
│   ├── normalizer.py  #   网关前缀、ContextPath、.do/.action 后缀与路径参数归一化
│   └── graph_store.py #   CodeGraph SQLite 线程局部连接池、路由 CTE、跨层边、FTS5 与库表提取
├── frontend/          # Layer 2a: 客户端入口与网络调用静态扫描
│   ├── models.py      #   ClientEntry / UIRules / NetworkCall / IClientAdapter 3 方法 SPI
│   ├── js_ast.py      #   Tree-sitter JS/TS/TSX/SFC 常量、导入、对象数组与调用链提取
│   ├── generic.py     #   通用跨栈适配器 (React/Next/Tauri/TS/JS，支持 tsconfig paths 与组件大纲)
│   └── vue.py         #   Vue 2/3 存量加速适配器 (路由边界隔离、双 script、模板公平预算、薄壳穿透)
├── context/           # Layer 2b: 轻量先验目录与渐进式上下文装配
│   ├── rules.py       #   4 字段便携规则层 (.casebuilder/rules.yml: id/role/when/text)
│   ├── catalog.py     #   轻量字典/菜单/角色目录 (仓库静态枚举 + --dict-file/--context-file)
│   └── builder.py     #   双通道切片融合、S0 轻量事实索引与预聚簇、单元级隔离上下文 (18K 预算)
├── llm/               # Layer 3a: 模型网关与强类型领域契约
│   ├── entities.py    #   FeatureAsset / SubUseCaseSpec / BusinessRuleEntity / TestCaseEntity / PageBehaviorPlan
│   ├── schema.py      #   Pydantic Prompt 示例模板生成、紧凑校验错误压缩与弹性列表解析
│   └── provider.py    #   OpenAI 兼容同步连接池网关 (tools XOR json_schema + RunTelemetry)
├── agent/             # Layer 3b: 渐进式披露实证智能体内核
│   ├── ledger.py      #   SourceLedger (单页/单单元独立观察区间账本、注解上溯与未观察区间诚实报告)
│   ├── tools.py       #   4 个只读工具 (codegraph_explore / read_code_lines / search_code / outline_file)
│   ├── critic.py      #   Tier-1 确定性门禁 (v5) + 3 条语言无关 rule_lint
│   ├── verifier.py    #   Tier-2 零历史预算装箱语义盲审器 (strict / warn / off)
│   └── runner.py      #   单轨 AgentLoop + FeatureInvestigator (S0→S1→并行单元→S4 合并 + ReAct/Stage2)
├── store/             # Layer 4a: 交付隔离仓储与多格式导出
│   ├── repository.py  #   O(1) 增量落盘、drafts/ 驳回隔离与撤回、离线重导出
│   └── exporters.py   #   Markdown / JSON / CSV 统一导出器 (含数据字典锚点联跳)
├── audit.py           # Layer 4b: 离线全仓体检、基线回归对比与 4 套黄金基准门禁
├── pipeline.py        # Layer 4b: 同步并发调度器 (ThreadPoolExecutor、SHA256 --resume、progressive_index)
└── cli.py             # Layer 4b: 5 个核心子命令: scan | build | all | export | audit
```

---

## 三、渐进式披露执行机制（复杂大页面）

当单页满足复杂页阈值（网络调用 `>= 12`，或命中后端切片 `>= 6` 且跨模块簇/大控制器簇 `>= 7` 条路由，或命中切片 `>= 8` 且入口层源码 `>= 10,000` 字符）时，`FeatureInvestigator` 自动从单页直出切换为四阶段渐进式披露：

1. **S0 轻量事实索引（0-LLM）**：`ContextBuilder.build_lightweight_fact_index()` 提取前端文件/大组件结构大纲，并按 `(前端调用组件 × 后端控制器)` 对后端路由做确定性预聚簇，标注代表性深层业务方法与关联物理表（同步输出调试快照至 `progressive_index/<功能名>.md`）。
2. **S1 行为单元规划与路由守恒（`PageBehaviorPlan`）**：将复杂页面拆分为 `2~8` 个互不重叠的高内聚业务动作单元（每单元 `<= 6` 条路由），并通过 `_reconcile_behavior_plan()` 强制校验 `(method, path)` 100% 全覆盖、独立子组件簇不与主视图混装，同时提炼跨单元 `shared_context`。
3. **并行单元级实证调查（`ThreadPoolExecutor`）**：每个 `BehaviorUnitPlan` 通过 `build_unit_context()` 获得独立的 `18,000` 字符后端切片预算与独立的 `SourceLedger`，并行执行单轨 `EXPLORE -> DRAFT/PATCH -> Tier-1/Tier-2 门禁 -> 顺序 Stage 2`。
4. **S4 确定性 0-LLM 跨单元资产合并（`merge_unit_assets()`）**：按全局唯一序号重编号规则与用例（防级联映射重写所有 `BR_xxx` 引用），合并接口契约，并对跨单元 `table_schemas` 按模块前缀与实体别名做规范化去重。

---

## 四、快速开始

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

> **AI 编程助手驱动**：仓库内置标准 Skill [skills/code2req/SKILL.md](skills/code2req/SKILL.md)，可引导 AI 编码助手自动执行上述索引、体检、生成与续跑闭环。

### 3. 运行测试与黄金基准门禁
```bash
# 运行全部单元测试与架构净度守卫
pytest -q

# 运行 4 套脱敏黄金基准回归门禁
python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression
```

---

## 五、交付产出物 (`output_cases/`)

仅同时通过 Tier-1 确定性门禁与 Tier-2 语义盲审的功能页才会进入正式交付目录；未通过门禁的草稿隔离写入 `drafts/` 并自动撤回旧版正式文件。

* `README.md`：通过门禁的功能总览表（规则数、用例数、锚点命中率、语义实证率与详情链接）
* `features/*.md` & `features/*.json`：逐功能需求规格说明书（含子用例、流程图、接口契约、库表映射、业务规则矩阵与验收用例）及强类型 JSON 资产
* `all_test_cases.json` / `test_cases_matrix.csv`：全量结构化 JSON 与 UTF-8 BOM Excel 兼容用例矩阵
* `DATA_DICTIONARY.md`：已加载全局数据字典附录（带锚点索引，供单页字段直连跳转）
* `drafts/<sha256(key)>.json`：未通过门禁的隔离草稿与驳回明细（供 `--resume` 重试修复）
* `run_summary.json` & `run.log`：运行级 `RunTelemetry` Token/耗时账单、门禁首过率、语义实证率、Top-5 最慢模块与过程日志
* `progressive_index/<功能名>.md`：触发渐进式披露的复杂页面调试快照（记录 S0 轻量事实索引与 S1 动作单元拆解结果）
