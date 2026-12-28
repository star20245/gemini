# 编码需求映射 (Code to Requirements · v5.0)

基于 **Manifest v3 业务原子协议** × **单层全局 Task DAG 引擎（Fact IR + 并行双渲染）** × **CodeGraph 符号级图谱与只读双层门禁** 的自动化需求规格说明书（SRS）与端到端测试用例构建系统。

系统彻底消除脆弱的前端正则/AST 猜测、双轨执行路径与运行期 LLM 规划：由一次性 `code2req-compiler` Skill 精读任意技术栈源码（Vue / React / Tauri / JavaFX / Qt / WPF / 纯后端服务等）产出 `version = 3` 的 `Feature → Scope` 业务原子清单（`.casebuilder/manifest.json` 或分片 `.casebuilder/manifest/*.json`），经 **0-Token / 0 源码全文渲染的 `audit` 门禁** 验收后，交由 **0-LLM TaskPlanner**（轻页自然合为 `K=1` 保留 Stage-2 **98%+ KV-Cache**，重页按业务原子 First-Fit 合箱 + 超载二分）、**Fact IR 结构化事实中间层（`ir/{feature_id}.fact.json`）** 以及 **并行 `RenderSrsTask || TestCaseTask[]`** 产出零代码符号泄漏、100% 规则守恒的需求规格与端到端测试用例库，实现**“代码即文档、代码即测试资产”**。

---

## 一、核心架构与数据流

> **交互式全景架构与三轨数据流图**：直接在浏览器打开 [docs/assets/v5-architecture-dataflow.html](docs/assets/v5-architecture-dataflow.html) 查看 4 层正交分层、Fact IR 中间层与并行双渲染拓扑。

### 核心执行链路（单层全局 `TaskScheduler`）

```text
.casebuilder/manifest.json (version=3, Feature → Business-Atomic Scope)
  │
  ▼ ① Plan（0-LLM / 0 源码读盘 · TaskPlanner）
    CodeGraph 4级种子 + 兄弟边界截断 + First-Fit 合箱 + 正交模型上下限
  │
  ▼ ② AnalyzeTask[]（仅缓存未命中懒加载 · TaskContextLoader + AgentLoop）
    私有前端源码 + BFS 共享服务优先后端切片 ──▶ 纯结构化事实 FactDraftOutput
    └──▶ VerificationGate v6（Tier-1 确定性门禁 + 未读按钮解锁 + Tier-2 零历史语义盲审）
  │
  ▼ ③ ReduceTask（0-LLM 确定性归约 · persist_fact_ir）
    BR_001..BR_nnn 全局重排 + 静态表去重 + 按钮守恒 ──▶ 落盘 ir/{feature_id}.fact.json
  │
  ├──▶ ④a RenderSrsTask（只读 Fact IR，绝不读源码 · 5 项 0-LLM 守恒门禁自愈）
  │       └─ 输出自然语言业务描述、子用例主流程与可选 Mermaid 流程图（0 代码泄漏）
  │
  └──▶ ④b TestCaseTask[]（与 RenderSrsTask 并行；K=1 对齐时复用 warm_messages KV-Cache）
          └─ 输出弹性正向/负向/边界测试用例（100% 关联 BR_xxx）
  │
  ▼ ⑤ Assemble & Store（0-LLM 确定性拼装 · AssetRepository）
    PASS → features/{id}.md,.json + ir/{id}.fact.json + all_test_cases.json / matrix.csv
    FAIL → drafts/{hash}.json 墓碑隔离并自动撤回旧版正式文件
```

### 设计文档索引

1. **[系统总体架构与模块真源 (`docs/01-architecture.md`)](docs/01-architecture.md)**  
   阐述 `v5.0` Manifest v3 业务原子协议、单层 `TaskScheduler`、Fact IR 中间层、37 模块单向依赖 DAG 与 CLI 5 子命令。
2. **[实证抽取、Fact IR 与双层守恒门禁 (`docs/02-agent-and-gates.md`)](docs/02-agent-and-gates.md)**  
   阐述 0-LLM `TaskPlanner`、懒加载 `TaskContextLoader`、Stage-1 事实抽取、5 项 0-LLM `verify_rendered_srs` 守恒门禁、只读 `VerificationGate`（v6）与 Task 级原子续跑。
3. **[跨栈接入、工程配置与便携规则 (`docs/03-customization-and-dialects.md`)](docs/03-customization-and-dialects.md)**  
   阐述 `.casebuilder.yml`（4 段配置与 `budget` 正交上下限）、`DictCatalog` 先验目录与 `.casebuilder/rules.yml` 4 字段便携规则层。
4. **[离线体检、黄金基准与发布评测 (`docs/04-audit-and-benchmarks.md`)](docs/04-audit-and-benchmarks.md)**  
   阐述 0-Token / 0 读源码 `audit`（`INV00`~`INV06` + 跑前 Token 预估）、6 套 `v3` 黄金基准门禁与 `run_summary.json` 评测指标。
5. **[`v5.0` Task-First 架构设计方案 SSOT (`docs/09-v5-task-first-architecture-plan.md`)](docs/09-v5-task-first-architecture-plan.md)**  
   记录 v5 完整设计规范、业务原子 Scope 演进、正交模型上下限与 Fact IR 并行渲染决策。

---

## 二、正交包结构（37 个生产模块 · ~12.1K LOC · 单向依赖 DAG）

```text
case_builder/
├── config.py                  # PipelineConfig + ProjectConfig (.casebuilder.yml 4 段)
├── budget.py                  # ModelBudgetProfile (3 档甜点预设 + 正交 model_context_limit/model_output_limit + api_max_tokens)
├── entities.py                # 领域契约单一真源 (FactDraftOutput / FeatureFactIR / SrsRenderOutput / FeatureAsset / CRITIC_GATE_VERSION="6")
├── manifest.py                # Manifest v3 (Feature → Scope) 加载、分片合并与 0-Token 漂移门禁
├── tasks.py                   # 扁平 DAG 数据契约 (AnalyzeTask / ReduceTask / RenderSrsTask / TestCaseTask / FeatureDagPlan)
├── languages.py / utils.py    # 多语言映射、行锚点、路径沙箱与原子写盘
├── workspace/                 # CodeGraph A面基础设施 (0-Token SQLite CTE / 4级种子 / 兄弟边界截断 / ISchemaExtractor)
│   ├── models.py              #   CallTreeNode / BackendSlice
│   ├── repo_index.py          #   按需缓存文件、行列表与内容哈希
│   ├── normalizer.py          #   网关前缀、ContextPath、后缀剥离与路径参数归一化
│   ├── schema_extractor.py    #   ORM/SQL 表结构提取 SPI (ISchemaExtractor + JavaOrmSchemaExtractor)
│   └── graph_store.py         #   只读 SQLite 连接池、4级符号种子、兄弟边界截断与跨层边
├── context/                   # 先验目录与便携规则
│   ├── catalog.py             #   静态枚举扫描 + --dict-file / --context-file 字典/菜单/角色目录
│   └── rules.py               #   4 字段便携规则层 (.casebuilder/rules.yml)
├── planner.py                 # 0-LLM / 0-Read TaskPlanner (轻页 K=1 / 重页 First-Fit 合箱 / 超载二分 / RenderSrsTask 规划)
├── context_loader.py          # 仅缓存未命中触发的懒加载 TaskContextLoader (BFS + 共享服务优先切片)
├── llm/                       # 模型网关 (tools XOR json_schema / RunTelemetry) 与 Schema 编解码
├── agent/                     # 事实抽取、SRS 渲染、用例合成与只读门禁
│   ├── executors.py           #   run_analyze / reduce_feature / run_render_srs / run_testcase / assemble_final_feature_asset
│   ├── critic.py              #   verify_fact_ir + 5项 0-LLM verify_rendered_srs + 用例门禁
│   ├── verifier.py / gate.py  #   Tier-2 零历史语义盲审与只读 VerificationGate (v6)
│   ├── prompts.py / loop.py   #   FACT_EXTRACT / RENDER_SRS / TESTCASE 提示词与 AgentLoop (正交轮数 + Token 熔断)
│   └── ledger.py / tools.py   #   SourceLedger 行号账本与 4 个只读 CodeGraph B面工具
├── store/                     # AssetRepository (features/ | ir/ | drafts/ 隔离) 与 Markdown/JSON/CSV 导出器
├── scheduler.py               # 单层全局 TaskScheduler + TaskEngine + Task 级原子内容寻址缓存 (.cache/tasks/)
├── audit.py                   # 0-Token / 0-Read 全仓体检 (INV00~INV06) + 跑前 Token 预估 + 6 套黄金基准
└── cli.py                     # 5 子命令入口: scan | build | all | export | audit (allow_abbrev=False)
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

# 2. 使用 code2req-compiler Skill 预编译生成 version=3 的 .casebuilder/manifest.json，并用 0-Token audit 验收
python run_builder.py audit --project /path/to/repo --fail-on-regression

# 3. 单功能调试或全仓并发构建（支持 --model / --model-context-limit / --model-output-limit / --resume）
python run_builder.py build --project /path/to/repo --entry channels_page --model workbuddy-dsf-4.1
python run_builder.py all --project /path/to/repo --workers 4 --resume

# 4. 纯离线重新导出 Markdown / JSON / CSV 交付包
python run_builder.py export --project /path/to/repo --output /path/to/out
```

> **双 Skill 闭环**：
> - **前端预编译 Skill**：[skills/code2req-compiler/SKILL.md](skills/code2req-compiler/SKILL.md) —— 引导 AI 按业务原子能力精读源码（含私有子组件/弹窗），生成 `version = 3` 清单（`.casebuilder/manifest.json` 或分片 `.casebuilder/manifest/*.json`），并通过 `audit --fail-on-regression` 核验零漂移。
> - **全流程执行 Skill**：[skills/code2req/SKILL.md](skills/code2req/SKILL.md) —— 引导 AI 自动执行索引、体检、DAG 并发构建与 Task 级原子续跑。

### 3. 运行测试与黄金基准门禁
```bash
pytest case_builder/tests -q
python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression
```
