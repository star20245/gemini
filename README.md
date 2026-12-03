# 编码需求映射 (Code to Requirements)

基于 **CodeGraph 代码拓扑图谱** 与 **运行期实证智能体 + 离线质量护栏** 的自动化业务规则提炼与端到端测试用例构建系统。

系统从前端业务菜单与页面入口出发，穿透网关路由与反向代理差异，结合 CodeGraph 的后端源码调用链切片（Controller $\rightarrow$ Service $\rightarrow$ DAO / MyBatis SQL），通过大模型的双模态推理与程序化自检门禁，自动沉淀结构化的**业务规则矩阵**与**多维度测试用例库**，实现**“代码即文档、代码即测试资产”**。

---

## 一、 设计文档

本项目完整的架构演进与技术方案沉淀于 `docs/` 目录：

1. **[系统总体架构设计书](docs/01-system-architecture-guide.md)**  
   阐述微内核 + SPI 插件化分层架构、**五层数据支撑体系架构**（静态代码与图谱 / 初始化数据 SPI：字典·菜单·角色·流程·运行开关 / 方言基座 / 体检遥测）、客户端抽象接口（`IClientAdapter` 与菜单优先/子组件聚合）、网络路径归一化器（`PathNormalizer`）、CodeGraph 递归 CTE 后端切片与库表提取引擎、统一大模型网关及领域资产实体模型（`SubUseCaseSpec` / `FeatureAsset` / `BusinessRuleEntity` / `TestCaseEntity`）。
2. **[智能体自愈架构设计方案](docs/02-agentic-self-healing-architecture.md)**  
   阐述从“开环流水线”向“确定性快路径 + 运行期自检内循环”的演进：
   * **内循环 I（`Agent-as-Investigator`）**：基于统一 ReAct 执行引擎 `AgentLoop` + `ToolRegistry`，使用原生 OpenAI `tools` 补查和 JSON Schema 终稿，按需执行源码与 SQLite FTS5 图谱补查（`codegraph_explore` / `read_code_lines` / `search_code`）+ 单模型双模态切换 + `CriticValidator` 结构化 `CriticFinding` / `EvidenceContext` 实证门禁。
   * **引擎自演化升级**：早期线上热修（`--self-heal` / `AdapterMaintainer`）及内置 `OfflineHealer`（`heal`）已退役，统一由下文 `docs/04` 的离线全仓体检、任务单派发与隔离沙箱独立验收闭环（`audit --emit-brief -> 外部编码智能体 -> verify-patch`）替代。
3. **[工程全局基座与外部先验字典 SPI 扩展设计方案](docs/03-global-baseline-and-dict-spi.md)**  
   阐述 Phase 0 工程全局基座（`ProjectBaseline` + `BaselineDistiller` 指纹缓存，输出 `GLOBAL_BASELINE.md`）与多源字典插件（`IDictProvider`：仓库静态扫描 + `--dict-file` / `--context-file` 快照，输出 `DATA_DICTIONARY.md` 与未解析字典清单）。
4. **[全仓自动体检、项目方言配置与离线沙箱验收架构设计方案](docs/04-autonomous-audit-and-self-evolution-architecture.md)**  
   阐述“全仓守恒体检（`audit --emit-brief` + 4 套黄金基准集）+ 声明式项目方言配置（`.casebuilder.yml` + `profile`）+ 独立确定性验收裁判（`verify-patch` + `PatchPolicy`/`PatchVerifier` + `WorktreeSandbox` 四重门禁）”落地架构。
5. **[实证项目记忆、自适应调查与三速学习闭环设计方案](docs/05-verified-memory-and-adaptive-agent.md)**  
   阐述运行期实证项目记忆、解耦双预算自适应 `InnerLoop I` 与反馈账本的三速学习闭环。
6. **[智能体架构全面演进与实测报告（Phase 1–7）](docs/09-agentic-architecture-evolution.md)**  
   阐述协议严格互斥（`tools` XOR `response_format`）、KV-Cache Append-Only 前缀保护、Tier-2 语义盲审（`SemanticEvidenceVerifier`）、统一实证事实库（`.casebuilder/facts.json`）、瘦身前端正则与 `EvidenceManifest`、下线内置 `OfflineHealer`、框架无关 SQL 字典验真与反向词元匹配，以及 Phase 6–7 会话前缀复用、行区间 `EvidenceLedger`、`Stage1BusinessRuleEntity`/`UnifiedFeatureOutput` 契约收敛与治理隔离。

---

原有六项瘦身建议及逐项进展见[瘦身方案](docs/06-entknowledgebase-scan-findings.md)和[探索与确认的实现进度](docs/08-exploration-confirmation-roadmap.md)。SQL 字典试点对账见[项目对账](docs/07-verified-sql-dictionary-trial.md)。

## 二、 核心能力与架构概览

```
[前端/客户端工程 (Vue / Generic SPI)]
         │  路由发现 · 子组件聚合 · 源码切片 · API 导入追踪 · 反向字典匹配
         ▼
[网关路径归一化器 (PathNormalizer)]
         │  抹平 /api、ContextPath、.do 扩展名及路径参数差异
         ▼
[CodeGraph 拓扑切片器 (GraphSlicer)]
         │  SQLite 递归 CTE · 同语言域隔离 · Spring 继承型 Controller · MyBatis XML 保留
         ▼
[智能体运行与验收引擎]
         ├─ 内循环 I: 两阶段 AgentLoop (EXPLORE/SYNTHESIZE + ready_to_draft + arun 异步) + UnifiedFeatureOutput / Stage 2 共享前缀 KV-Cache + 统一证据账本 (EvidenceLedger)
         ├─ 多层实证门禁: Tier-1 行区间账本 Critic + Tier-2 语义盲审 (SemanticEvidenceVerifier) + 可插拔 IVerifier (verification_tier)
         ├─ 统一事实库: .casebuilder/facts.json (api_mapping/sql_dict/baseline) + 只读 human_feedback.md (SHA256 绑定 + 内容寻址 --resume)
         └─ 离线自演化 (governance/): audit --emit-brief 生成外部编码智能体任务单 -> verify-patch 隔离沙箱四重门禁验收
         ▼
[多端资产交付层 (Exporters)]
         └─ Markdown 规格书 · 结构化 JSON · Excel/CSV 矩阵 · 运行账单
```

---

## 三、 目录结构

```
code_to_requirements/
├── docs/
│   ├── 01-system-architecture-guide.md                        # 总体架构与领域模型设计书
│   ├── 02-agentic-self-healing-architecture.md                # 智能体运行期自检与自愈演进方案
│   ├── 03-global-baseline-and-dict-spi.md                     # 工程全局基座与外部先验字典 SPI 设计方案
│   ├── 04-autonomous-audit-and-self-evolution-architecture.md # 全仓自动体检、方言配置与离线自演化方案
│   ├── 05-verified-memory-and-adaptive-agent.md               # 实证项目记忆、自适应调查与三速学习闭环
│   ├── 06-entknowledgebase-scan-findings.md                   # 全仓瘦身与过度兼容排查清单
│   ├── 07-verified-sql-dictionary-trial.md                    # SQL 字典映射试点与对账记录
│   ├── 08-exploration-confirmation-roadmap.md                 # 探索与确认的实现进度路线图
│   └── 09-agentic-architecture-evolution.md                   # 智能体架构全面演进与实测报告（Phase 1–7）
├── skills/
│   └── code2req/
│       └── SKILL.md                                           # 供 AI 编程助手自动驱动本 CLI 的标准 Skill 规范
├── case_builder/
│   ├── agent/                 # 智能体运行时内核 (AgentLoop / ToolRegistry / EvidenceLedger / Investigator / CriticValidator / IVerifier / SemanticEvidenceVerifier)
│   ├── governance/            # 离线补丁治理与裁判隔离沙箱 (PatchPolicy / PatchVerifier / WorktreeSandbox)
│   ├── audit/                 # Phase A 全仓离线体检引擎 (INV-01..06 探针 / 根因聚类 / 黄金基准门禁)
│   ├── facts/                 # 统一实证事实库与跨页记忆 (.casebuilder/facts.json / human_feedback.md / ApiMappingFact / SHA256 防腐化)
│   ├── profile/               # Phase B 项目方言声明式配置 (.casebuilder.yml Schema / 加载器 / Phase 0 自动探测)
│   ├── client/                # 客户端 SPI 插件体系 (VueAdapter / GenericClientAdapter / js_ast / Registry)
│   ├── knowledge/             # 全局基座浓缩器、单文件 API 映射 (api_mapping)、SQL 词法解析与字典/菜单/角色验真 (sql_mapping) 及多源字典 SPI
│   ├── normalizer/            # 网关与路由路径归一化器
│   ├── graph/                 # CodeGraph SQLite 拓扑图谱切片器 (GraphSlicer / models / JavaMyBatisEnricher)
│   ├── model/                 # 原生工具与结构化输出网关、Pydantic 实体、schema_prompt 与 Prompts
│   ├── exporter/              # Markdown / JSON / CSV 导出器与 AssetRepository 持久化仓储
│   ├── tests/                 # 单元测试与自进化回归测试集
│   ├── config.py              # 统一配置与证据包契约 (PipelineConfig / EntryEvidenceBundle)
│   ├── languages.py           # 统一多语言扩展名、后缀与源码行锚点正则定义
│   ├── repo_index.py          # 全仓单次遍历线程安全文件与 SHA256[:12] 缓存索引 (RepoIndex)
│   ├── analyzer.py            # 纯静态扫描、切片、EvidenceManifest 构建与反向字典匹配引擎 (ProjectAnalyzer)
│   ├── orchestrator.py        # 生命周期与并发调度微内核 (PipelineOrchestrator)
│   ├── utils.py               # 公共底座模型 (LLMBaseModel)、安全路径解析与原子写盘工具
│   └── cli.py                 # CLI 命令行入口 (discover-dicts / scan / build / all / export / audit / profile / verify-patch)
├── run_builder.py             # 顶层快捷启动脚本
├── pyproject.toml             # Python 打包配置 (注册 code2req / case-builder 命令)
└── requirements.txt           # 运行依赖清单
```

---

## 四、 快速开始

### 1. 环境前置依赖
* **Python**: `>= 3.10`
* **Node.js & CodeGraph CLI**（用于对目标项目的 Java/后端源码生成 `.codegraph/codegraph.db` 拓扑库）：
  ```bash
  npm install -g @colbymchenry/codegraph
  ```

模型网关需要支持 Chat Completions 的原生 `tools` 和 `response_format: json_schema`。旧命令中的 `--tool-mode` 参数已移除。自定义模型提供者实现 `IModelProvider.chat_turn`，包括 `response_schema` 参数。

测试用例 CSV 的“实证置信度”列已更名为“源码锚点命中率”。按列名读取 CSV 的程序需要更新表头映射。JSON 继续使用 `grounding_score`。该数值衡量规则所引源码位置的匹配情况。

### 2. 安装项目依赖
```bash
# 安装依赖
pip install -r requirements.txt

# （可选）以可编辑模式安装 CLI 命令 `code2req` / `case-builder`
pip install -e .
```

### 3. 标准使用步骤（4 步）

1. **建/同步图谱索引**（在目标项目根目录执行）：
   ```bash
   codegraph init -i   # 首次建立索引；已有 .codegraph/ 则用 codegraph sync
   ```
2. **0-Token 扫描与离线体检**（先看清入口与范围，避免盲目全量运行）：
   ```bash
   python run_builder.py scan --project /path/to/your_project
   python run_builder.py audit --project /path/to/your_project
   ```
3. **按需生成需求规格（`--mode srs`）或测试用例（默认 `--mode full`）**：
   ```bash
   # 建议大项目先用 --include 跑通核心业务模块
   python run_builder.py all --project /path/to/your_project --include "/核心模块/" --mode srs --workers 3
   ```
4. **断点续跑与重导出**：
   ```bash
   python run_builder.py all --project /path/to/your_project --resume
   ```

> **AI 助手 Skill 驱动**：仓库内置了 [skills/code2req/SKILL.md](skills/code2req/SKILL.md)（可复制到全局 `~/.agents/skills/code2req/SKILL.md` 或直接在支持 Skill 的助手中引用），用于规范 AI 编程助手自动执行上述 4 步流程。

### 4. 常用命令示例

```bash
# 1. 扫描目标工程的全部前端菜单与业务入口 (默认菜单优先并聚合子组件)
python run_builder.py scan --project /path/to/your_project

# 2. 对单个业务模块执行端到端需求规格沉淀与用例生成 (默认 full 模式，支持 --mode srs 仅生成需求规格)
python run_builder.py build --project /path/to/your_project --entry 项目工程类型

# 3. 批量分析全系统 (4 线程并发 + 断点续跑)
python run_builder.py all --project /path/to/your_project --workers 4 --resume --mode full

# 4. 纯离线全仓体检 (10秒级零LLM成本，支持 --baseline 零退化对比、--golden-dir 黄金基准回归与 --emit-brief 生成外部智能体修复任务单)
python run_builder.py audit --project /path/to/your_project --output audit_report.json --emit-brief -

# 5. Phase 0 项目方言探测 (自动生成 .casebuilder.yml 并执行 audit 闭环自验，--offline 纯本地启发式)
python run_builder.py profile --project /path/to/your_project --offline --write

# 6. 独立确定性验收裁判 (对外部编码智能体修改的工作区或 .patch 执行裁判锁 + Red->Green + 全量单测 + 黄金基准零退化校验)
python run_builder.py verify-patch --project /path/to/your_project --audit audit_report.json --export-bundle --output heal_reports

# 7. 指定自定义 OpenAI 兼容大模型网关
python run_builder.py build \
  --project /path/to/your_project \
  --base-url http://10.1.20.30:8777/v1 \
  --model Qoder-dsf4.1 \
  --api-key your_api_key \
  --entry 部门管理
```

### 5. SQL 字典发现与反向关联

`build` 与 `all` 默认开启 SQL 字典自动发现与验真（可通过 `--no-sql-dicts` 关闭），也可单独运行：

```bash
python run_builder.py discover-dicts --project /path/to/project
python run_builder.py discover-dicts --project /path/to/project --offline
python run_builder.py discover-dicts --project /path/to/project --refresh
```

流程采用“**LLM 语义发现 + 框架无关数据级确定性验真 + 反向词元匹配**”：
1. 模型仅接收脱敏后的 `.sql` 建表列信息与前 5 行样本，识别字典表（支持单平表与主子表 `parent_table`）及 `dict_code` / `item_value` / `item_label` 列。
2. 验真器全量回放 `INSERT`、过滤软删除（`del_flag`），并执行主键基数门禁（拦截纯数字或每组 1 条的主键误判）、值/标签倒置门禁与跨端源码字面存在性校验。
3. 通过后写入统一的 `.casebuilder/facts.json`（`kind="sql_dict"`），指纹仅绑定 `.sql` 文件 Hash（修改业务代码不失效）。随后在入口解析阶段用已加载字典编码反向扫描前端组件源码，自动关联到对应页面与 `DATA_DICTIONARY.md`。

### 6. CLI 关键参数说明

> CLI 参数按子命令职责分组隔离（例如 `scan`/`export`/`audit`/`verify-patch` 不暴露 `--model`/`--workers`/`--resume`/`--max-steps` 等无关参数；根级共享参数兼容写在子命令前或后）。内部模块过程与告警日志统一走标准库 `logging`（`stderr`，并发时自动携带 `[模块名]` 线程标识）。

| 参数 | 适用范围 / 说明 | 默认值 |
| :--- | :--- | :--- |
| `--project` | 全部子命令：待分析的目标全栈工程根目录（可用 `CODEGRAPH_PROJECT` 覆盖） | `.` |
| `--framework` / `--client-dir` / `--profile` | `scan`/`build`/`all`/`export`/`audit`/`profile`：客户端适配器（`vue`/`generic`）、前端子目录与 `.casebuilder.yml` 路径 | `vue` / 自动探测 |
| `-v` / `--verbose`、`-q` / `--quiet` | 全部子命令：日志级别控制（`DEBUG` 详细日志 / `WARNING` 静默模式，仅输出告警与最终汇总） | `False` |
| `--model` / `--base-url` / `--api-key` | `build`/`all`/`profile`/`discover-dicts`：OpenAI 兼容大模型网关配置（支持 `CODEGRAPH_LLM_*` / `OPENAI_*`） | `Qoder-dsf4.1` |
| `--semantic-critic` | `build`/`all`：Tier-2 锚点源码语义盲审模式 `strict` / `warn` / `off` | `strict` |
| `--no-sql-dicts` | `build`/`all`：禁用默认开启的 SQL 字典自动发现与验真 | `False` |
| `--emit-brief` / `--brief-top` | `audit`：输出面向外部编码智能体的 Markdown 修复任务单（`-` 打印到终端或写文件） | `None` / `3` |
| `--patch` / `--export-bundle` / `--allow-no-improvement` | `verify-patch`：校验指定 `.patch` 或工作区改动；导出现有审阅包；纯重构零退化放行 | `None` / `False` |
| `--mode` | `build`/`all`：生成模式 `full`（SRS + 测试用例）或 `srs`（仅需求规格） | `full` |
| `--include-standalone` | `scan`/`build`/`all`/`audit`/`profile`：包含未被路由引用的独立顶层视图 | `False` |
| `--include` / `--exclude` / `--only-menu` | 入口关键字过滤（逗号分隔）；`--only-menu` 仅保留菜单树节点（不含 `profile`） | `None` / `False` |
| `--changed-since` | `scan`/`build`/`all`：增量变更筛选，仅扫描/重跑相对指定 Git 引用（如 `HEAD~1`）受影响的入口 | `None` |
| `--workers` / `--resume` | `build`/`all`：批量构建并发线程数；断点续跑（基于 `profile_hash` + `evidence_hashes` 内容寻址跳过） | `3` / `False` |
| `--max-steps` / `--max-critic-retries` | `build`/`all`：内循环 I 最大总步数（`1` 为单轮直出）与 Critic 独立修正配额 | `5` / `1` |
| `--no-memory` / `--clear-memory` / `--memory-file` | `build`/`all`：禁用、清空重建或指定 `.casebuilder/facts.json` 路径 | `False` / `None` |
| `--dict-file` / `--context-file` | `scan`/`build`/`all`/`export`/`audit`：外部字典快照或综合先验上下文包 JSON | `None` |
| `--output` | 交付资产输出目录或体检报告输出路径 | `<project>/output_cases` |

---

## 五、 交付产出物结构

本次新资产只有通过 Critic 才进入正式汇总。明确驳回的页面在 `drafts/` 留下草稿和原因，`build`、`all` 对失败返回非零退出码。同批通过的入口正常导出，`--resume` 会重试待确认入口。

运行完成后会在目标项目输出目录（默认 `output_cases/`）生成：

```
output_cases/
├── README.md                 # 全系统汇总表（含规则数、用例数、源码锚点命中率、Critic 通过数与全局基线/字典入口）
├── GLOBAL_BASELINE.md        # 工程全局基座与通用规范（路由守卫、公共组件契约、状态索引、外部运行参数）
├── DATA_DICTIONARY.md        # 全局数据字典全量附录（已解析枚举表、引用模块反查与未解析编码清单）
├── all_test_cases.json       # 全量强类型结构化 JSON 资产（含 agent_metadata 完整溯源与 critic_history）
├── test_cases_matrix.csv     # 兼容 Excel 的测试用例矩阵（UTF-8 BOM 编码）
├── run_summary.json          # 本次运行轻量账单（总耗时、Token/重试/修复统计、Critic 首过率、失败明细与 Top-5 最慢模块）
└── features/                 # 按功能拆分的专属规格书与 JSON 文件
    ├── 配置管理_-_项目工程类型.md
    ├── 配置管理_-_项目工程类型.json
    └── ...
```

---

## 六、 运行测试

```bash
python -m unittest discover -s case_builder/tests -v
```

---

## 七、 扩展指南

1. **接入新前端技术栈（React / 小程序 / Flutter）**：继承 `case_builder.client.base.IClientAdapter`，实现 `discover_entries`、`extract_ui_rules`、`extract_network_calls` 三个方法，并通过 `ClientAdapterRegistry.register("react", ReactAdapter())` 注册。
2. **接入新大模型或私有网关**：使用通用的 `UniversalOpenAICompatibleProvider` 配置 `base_url`、`api_key`、`model_name`，或实现 `case_builder.model.provider.IModelProvider`。
