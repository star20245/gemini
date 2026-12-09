# 编码需求映射 (Code to Requirements)

基于 **CodeGraph 代码拓扑图谱** 与 **运行期实证智能体 + 离线质量护栏** 的自动化业务规则提炼与端到端测试用例构建系统。

系统从前端业务菜单与页面入口出发，穿透网关路由与反向代理差异，结合 CodeGraph 的后端源码调用链切片（Controller $\rightarrow$ Service $\rightarrow$ DAO / MyBatis SQL），通过大模型的双模态推理与程序化自检门禁，自动沉淀结构化的**业务规则矩阵**与**多维度测试用例库**，实现**“代码即文档、代码即测试资产”**。

---

## 一、 设计文档

本项目完整的架构演进与技术方案沉淀于 `docs/` 目录：

1. **[系统总体架构设计书](docs/01-system-architecture-guide.md)**  
   阐述微内核 + SPI 插件化分层架构、**五层数据支撑体系架构**（静态代码与图谱 / 初始化数据 SPI：字典·菜单·角色·流程·运行开关 / 方言基座 / 体检遥测）、客户端抽象接口（`IClientAdapter` 与菜单优先/子组件聚合）、网络路径归一化器（`PathNormalizer`）、CodeGraph 递归 CTE 后端切片与库表提取引擎、统一大模型网关及领域资产实体模型（`SubUseCaseSpec` / `FeatureAsset` / `BusinessRuleEntity` / `TestCaseEntity`）。
2. **[智能体运行期自检与自愈演进方案](docs/02-agentic-self-healing-architecture.md)**  
   阐述从“开环流水线”向“确定性快路径 + 运行期自检内循环”的演进：基于统一 ReAct 执行引擎 `AgentLoop` + `ToolRegistry`，使用原生 OpenAI `tools` 补查与 JSON Schema 终稿，结合 `CriticValidator` 与 Tier-2 语义盲审实证门禁实现高实证交付。
3. **[工程全局基座与外部先验字典 SPI 扩展设计方案](docs/03-global-baseline-and-dict-spi.md)**  
   阐述 Phase 0 工程全局基座（`ProjectBaseline` + `BaselineDistiller` 统一事实库缓存，输出 `GLOBAL_BASELINE.md`）与多源字典插件（`IDictProvider`：仓库静态扫描 + SQL 字典发现验真 + `--dict-file` / `--context-file` 快照，输出 `DATA_DICTIONARY.md` 与未解析字典清单）。
4. **[全仓自动体检与项目方言配置架构设计方案](docs/04-autonomous-audit-and-self-evolution-architecture.md)**  
   阐述“全仓跨栈守恒体检（`audit` + 4 套黄金基准集）+ 声明式项目方言配置（`.casebuilder.yml` + `profile`）”落地架构。
5. **[实证项目记忆、自适应调查与三速学习闭环设计方案](docs/05-verified-memory-and-adaptive-agent.md)**  
   阐述运行期实证项目记忆（`.casebuilder/facts.json` + 只读 `.casebuilder/human_feedback.md`）、解耦双预算自适应 `InnerLoop I` 与产后遥测反馈闭环。
6. **[智能体架构全面演进与实测报告（Phase 1–7）](docs/09-agentic-architecture-evolution.md)**  
   阐述协议严格互斥（`tools` XOR `response_format`）、KV-Cache Append-Only 前缀保护、Tier-2 语义盲审（`SemanticEvidenceVerifier`）、统一实证事实库（`.casebuilder/facts.json`）、CodeGraph 跨层边消费（`tier='client→server'`）、单轮一体化 `UnifiedFeatureOutput`、异步 `arun_pipeline` 与 P0/P1/P2 工程加固。
7. **[便携式极简规则层、内核去定制化与 Error-Driven 闭环方案](docs/13-portable-profile-and-chronic-rule-learning.md)**  
   确立“重图谱、薄通用、`VueAdapter` 冻结为存量加速层”架构，清空内核与外围诊断器的栈硬编码，落地裁判可见区间诚实性（区分直接冲突与缺失证伪）、3 条语言无关 `rule_lint`、投机 Stage 2 签名失效重跑、4 字段扁平规则层（`.casebuilder/rules.yml`）与纯结构化只读离线诊断器（`code2req learn`），并附 RuoYi（Exp 1–3）、WaLiAPI Tauri+React+Rust（Exp 4）及脱敏企业多模块仓（Exp 5）三套实测基准。
8. **[通用内核边界归位、同步单轨收敛与 JS/TS API 追踪下沉设计](docs/15-core-boundary-realignment-and-refactor-assessment.md)**  
   彻底切断加速层向通用内核的残留外溢，收敛同步线程池单轨执行（移除异步双轨镜像与 `httpx`），将通用 JS/TS API 封装静态追踪下沉至共享底座并加固 `GenericClientAdapter`。
9. **[全链路阶段与产物地图](docs/14-live-viewer-and-artifact-map.md)**  
   以 `.codegraph/` / `.casebuilder/` / `output_cases/` 三大目录为轴，逐阶段梳理 CLI 入口、产出文件路径与读写缓存属性及下游消费方。
10. **[Tier-2 语义盲审耗时与成本优化实验手册](docs/16-semantic-verifier-optimization-experiments.md)**  
   基于 `git worktree` 单变量隔离的 P1→P3 实证实验设计，量化 `SemanticEvidenceVerifier` 的耗时与 Token 成本优化路径。
11. **[版本测评数据集与产后日志分析指南](docs/17-release-eval-and-log-analysis.md)**  
   整合日常快检与开源跨栈/企业仓发版测评集，规范 `run.log` 自动落盘与 `code2req analyze --baseline` 产后健康审计与回归对比闭环。

---

## 二、 核心能力与架构概览

![系统全景架构图](docs/assets/system-architecture.svg)

![数据架构全景图](docs/assets/data-architecture.svg)

- **双通道跨层对齐**：通道 A 通过 `PathNormalizer` 抹平 `/api`、ContextPath、`.do` 后缀及路径参数差异并执行 SQLite 递归 CTE 切片；通道 B 直接消费 CodeGraph 合成的跨层调用边（`tier='client→server'`），支持 HTTP / Tauri IPC / Event / RPC。
- **单轮一体化 + 共享前缀回退**：`--mode full` 默认基于 `UnifiedFeatureOutput` 单轮产出 SRS 与测试用例；若未产齐用例则自动接续 Stage 1 会话前缀（`<= 140K` 字符复用 KV-Cache）进入 Stage 2 补全。
- **同步单轨并发内核**：统一通过 `PipelineOrchestrator.run_pipeline`（`ThreadPoolExecutor` + `requests.Session` 连接池 + 网关并发信号量）调度全链路执行。
- **三层实证门禁与交付隔离**：Tier-1 `CriticValidator`（v4，8 条规则 + 行区间账本 + 3 条语言无关 `rule_lint`）+ Tier-2 `SemanticEvidenceVerifier`（零历史封闭方法盲审 + 裁判可见区间诚实性 + `unsupported_clauses` 子句缺口）+ Tier-3 `IVerifier` SPI；未通过门禁的资产隔离落盘 `drafts/<sha256>.json`，投机 Stage 2 检测到 Stage 1 签名变更时自动失效重跑。
- **便携式 4 字段规则层与只读离线诊断**：项目语义规范收口至 `.casebuilder/rules.yml`（`id`/`role`/`when`/`text`，未命中 0 字符注入，支持 `--no-user-rules` 隔离）；产后可通过 0-LLM `code2req learn` 基于结构化信号（`rejected_samples`、`semantic_verdicts`、`rule_lint`、`critic_history.findings`）输出 A/B/C 分桶诊断报告与唯一 ID 规则骨架。

---

## 三、 目录结构

```
code_to_requirements/
├── docs/
│   ├── assets/
│   │   ├── system-architecture.svg                            # 最新系统全景架构图
│   │   ├── data-architecture.svg                              # 最新数据架构与流转全景图
│   │   └── portable-profile-dataflow.svg                      # 双层记忆与闭环规则学习数据流全景图
│   ├── benchmarks/                                            # 公开与脱敏基准实测数据 (ruoyi / wali / enterprise_kb)
│   ├── 01-system-architecture-guide.md                        # 总体架构与领域模型设计书
│   ├── 02-agentic-self-healing-architecture.md                # 智能体运行期自检与演进方案
│   ├── 03-global-baseline-and-dict-spi.md                     # 工程全局基座与外部先验字典 SPI 设计方案
│   ├── 04-autonomous-audit-and-self-evolution-architecture.md # 全仓自动体检与项目方言配置方案
│   ├── 05-verified-memory-and-adaptive-agent.md               # 实证项目记忆、自适应调查与三速学习闭环
│   ├── 09-agentic-architecture-evolution.md                   # 智能体架构全面演进与实测报告 (Phase 1–7)
│   ├── 13-portable-profile-and-chronic-rule-learning.md       # 便携式 4 字段规则层、内核去定制化与三栈基准报告
│   ├── 14-live-viewer-and-artifact-map.md                     # 全链路阶段与产物地图
│   ├── 15-core-boundary-realignment-and-refactor-assessment.md # 通用内核边界归位、同步单轨收敛与 JS/TS API 追踪下沉设计
│   ├── 16-semantic-verifier-optimization-experiments.md       # Tier-2 语义盲审耗时与成本优化实验手册
│   └── 17-release-eval-and-log-analysis.md                    # 版本测评数据集与产后日志分析指南
├── skills/
│   └── code2req/
│       └── SKILL.md                                           # 供 AI 编程助手自动驱动本 CLI 的标准 Skill 规范
├── case_builder/
│   ├── agent/                 # 智能体运行时内核 (AgentLoop / ToolRegistry / EvidenceLedger / Investigator / CriticValidator / rule_lint / IVerifier / SemanticEvidenceVerifier)
│   ├── audit/                 # Phase A 全仓离线体检引擎 (跨栈守恒探针 INV-01/02/04/05/06 / 根因聚类 / 黄金基准门禁)
│   ├── facts/                 # 统一实证事实库与跨页记忆 (.casebuilder/facts.json / human_feedback.md / ApiMappingFact / SHA256 防腐化)
│   ├── rules/                 # 便携式 4 字段扁平规则层 (.casebuilder/rules.yml Schema / 两级加载与零噪音 when 匹配)
│   ├── profile/               # Phase 0 项目方言探测 (.casebuilder.yml) 与只读离线诊断报告器 (learner.py / `code2req learn`)
│   ├── client/                # 客户端 SPI 插件体系 (GenericClientAdapter 通用底座 / VueAdapter 存量加速层 / js_ast / Registry)
│   ├── knowledge/             # 全局基座浓缩器、单文件 API 映射 (api_mapping)、SQL 词法解析与字典/菜单/角色验真 (sql_mapping) 及多源字典 SPI
│   ├── normalizer/            # 网关与路由路径归一化器
│   ├── graph/                 # CodeGraph SQLite 拓扑图谱切片器 (GraphSlicer / models)
│   ├── model/                 # 原生工具与结构化输出网关、Pydantic 实体、schema_prompt 与 Prompts
│   ├── exporter/              # Markdown / JSON / CSV 导出器与 AssetRepository 持久化仓储 (含 drafts/ 隔离)
│   ├── tests/                 # 单元测试与黄金基准回归测试集
│   ├── config.py              # 统一配置与证据包契约 (PipelineConfig / EntryEvidenceBundle)
│   ├── languages.py           # 统一多语言扩展名、后缀与源码行锚点正则定义
│   ├── repo_index.py          # 全仓单次遍历线程安全文件与 SHA256[:12] 缓存索引 (RepoIndex)
│   ├── analyzer.py            # 纯静态扫描、切片、EvidenceManifest 构建与反向字典匹配引擎 (ProjectAnalyzer)
│   ├── orchestrator.py        # 生命周期与同步线程池并发调度微内核 (PipelineOrchestrator)
│   ├── utils.py               # 公共底座模型 (LLMBaseModel)、安全路径解析与原子写盘工具
│   └── cli.py                 # CLI 命令行入口 (discover-dicts / scan / build / all / export / audit / profile / learn)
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

# 4. 纯离线全仓体检 (10秒级零LLM成本，支持 --baseline 零退化对比与 --golden-dir 黄金基准回归)
python run_builder.py audit --project /path/to/your_project --output audit_report.json

# 5. Phase 0 项目方言探测 (自动生成 .casebuilder.yml 并执行 audit 闭环自验，--offline 纯本地启发式)
python run_builder.py profile --project /path/to/your_project --offline --write

# 6. 非 Vue 跨栈工程 (如 React / Tauri / Rust / Go / Python) 使用通用底座
python run_builder.py all --project /path/to/your_project --framework generic --client-dir . --no-user-rules

# 7. 只读离线诊断闭环 (0 LLM，从 all_test_cases.json + drafts/ 聚类高频错并输出 A/B/C 报告)
python run_builder.py learn --assets /path/to/your_project/output_cases/all_test_cases.json --min-pages 3

# 8. 产后健康审计与日志分析 (0 LLM，审计盲审完整性、账单一致性、run.log 告警并支持 --baseline 版本对比)
python run_builder.py analyze --output-dir /path/to/your_project/output_cases --baseline docs/benchmarks/enterprise_kb/exp9_full62_workbuddy_analyze_report.json

# 9. 指定自定义 OpenAI 兼容大模型网关
python run_builder.py build \
  --project /path/to/your_project \
  --base-url http://127.0.0.1:8000/v1 \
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

> CLI 参数按子命令职责分组隔离（例如 `scan`/`export`/`audit` 不暴露 `--model`/`--workers`/`--resume`/`--max-steps` 等无关参数；根级共享参数兼容写在子命令前或后）。内部模块过程与告警日志统一走标准库 `logging`（`stderr`，并发时自动携带 `[模块名]` 线程标识）。

| 参数 | 适用范围 / 说明 | 默认值 |
| :--- | :--- | :--- |
| `--project` | 全部子命令：待分析的目标全栈工程根目录（可用 `CODEGRAPH_PROJECT` 覆盖） | `.` |
| `--framework` / `--client-dir` / `--profile` | `scan`/`build`/`all`/`export`/`audit`/`profile`：客户端适配器（`generic` 通用底座 / `vue` 存量加速层）、前端子目录与 `.casebuilder.yml` 路径 | 自动探测 |
| `-v` / `--verbose`、`-q` / `--quiet` | 全部子命令：日志级别控制（`DEBUG` 详细日志 / `WARNING` 静默模式，仅输出告警与最终汇总） | `False` |
| `--model` / `--base-url` / `--api-key` | `build`/`all`/`profile`/`discover-dicts`：OpenAI 兼容大模型网关配置（优先读 `CODEGRAPH_LLM_*`，回退 `OPENAI_*`） | `127.0.0.1:8000/v1` / `Qoder-dsf4.1` / `""` |
| `--semantic-critic` | `build`/`all`：Tier-2 锚点源码语义盲审模式 `strict` / `warn` / `off` | `strict` |
| `--no-sql-dicts` | `build`/`all`：禁用默认开启的 SQL 字典自动发现与验真 | `False` |
| `--baseline` / `--golden-dir` / `--fail-on-regression` | `audit`：与历史报告对比零退化、跑 4 套黄金基准集，或在退化时返回非零退出码 | `None` / `False` |
| `--mode` | `build`/`all`：生成模式 `full`（SRS + 测试用例）或 `srs`（仅需求规格） | `full` |
| `--include-standalone` | `scan`/`build`/`all`/`audit`/`profile`：包含未被路由引用的独立顶层视图 | `False` |
| `--include` / `--exclude` / `--only-menu` | 入口关键字过滤（逗号分隔）；`--only-menu` 仅保留菜单树节点（不含 `profile`） | `None` / `False` |
| `--changed-since` | `scan`/`build`/`all`：增量变更筛选，仅扫描/重跑相对指定 Git 引用（如 `HEAD~1`）受影响的入口 | `None` |
| `--workers` / `--resume` | `build`/`all`：批量构建并发线程数；断点续跑（基于 `profile_hash` + `evidence_hashes` 内容寻址跳过） | `3` / `False` |
| `--max-steps` / `--max-critic-retries` | `build`/`all`：内循环 I 最大总步数（`1` 为单轮直出）与 Critic 独立修正配额 | `5` / `1` |
| `--no-memory` / `--clear-memory` / `--memory-file` | `build`/`all`：禁用、清空重建或指定 `.casebuilder/facts.json` 路径 | `False` / `None` |
| `--no-user-rules` | `build`/`all`：隔离本机全局共享规则 `~/.casebuilder/rules/*.yml`（等价于环境变量 `CASEBUILDER_NO_USER_RULES=1`） | `False` |
| `--assets` / `--min-pages` | `learn`（及 `audit --assets`）：指定 `all_test_cases.json` 路径与高频错聚类最小跨页阈值 | `output_cases/all_test_cases.json` / `3` |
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
├── drafts/                   # 未通过 Critic 门禁的驳回隔离草稿 (<sha256(key)>.json，供 --resume 重试与 INV-06 遥测)
└── features/                 # 按功能拆分的专属规格书与 JSON 文件
    ├── 配置管理_-_项目工程类型.md
    ├── 配置管理_-_项目工程类型.json
    └── ...
```

---

## 六、 运行测试

```bash
# 运行全量单元测试 (pytest)
pytest -q

# 运行 4 套脱敏黄金基准集离线回归门禁
python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression
```

---

## 七、 扩展指南

1. **接入新前后端技术栈（React / Next.js / Tauri / Rust / Go / Python 等）**：遵循“**重图谱、薄通用**”原则，**无需编写重型框架适配器**——直接建图（`codegraph init`）并启用 `--framework generic`（前端位于仓库根目录时显式加 `--client-dir .`）；项目特有语义规范统一沉淀至 4 字段 `.casebuilder/rules.yml`（`id` / `role` / `when` / `text`）。`VueAdapter` 已冻结为老旧 Vue 2/3 存量加速层，不再新增项目特化逻辑。
2. **接入新大模型或私有网关**：使用通用的 `UniversalOpenAICompatibleProvider` 配置 `base_url`、`api_key`、`model_name`，或实现 `case_builder.model.provider.IModelProvider`。
