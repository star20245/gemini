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
   * **内循环 I（`Agent-as-Investigator`）**：基于 `Allow-Ask` 文本 JSON 协议的按需源码补查（`codegraph_explore` / `read_code_lines` / `search_code`）+ 单模型双模态切换（`reasoning_effort="none"` 快速探查 vs 深度思考推理）+ `CriticValidator` 实证校验门禁。
   * **引擎自演化升级**：早期线上热修（`--self-heal` / `AdapterMaintainer`）已退役，统一由下文 `docs/04` 的离线全仓体检与隔离沙箱自愈（`audit -> heal`）替代。
3. **[工程全局基座与外部先验字典 SPI 扩展设计方案](docs/03-global-baseline-and-dict-spi.md)**  
   阐述 Phase 0 工程全局基座（`ProjectBaseline` + `BaselineDistiller` 指纹缓存，输出 `GLOBAL_BASELINE.md`）与多源字典插件（`IDictProvider`：仓库静态扫描 + `--dict-file` / `--context-file` 快照，输出 `DATA_DICTIONARY.md` 与未解析字典清单）。
4. **[全仓自动体检、项目方言配置与离线沙箱自演化架构设计方案](docs/04-autonomous-audit-and-self-evolution-architecture.md)**  
   阐述从“线上单步正则热修”向“全仓守恒体检（`audit` + 4 套黄金基准集）+ 声明式项目方言配置（`.casebuilder.yml` + `profile`）+ 隔离 `git worktree` 离线 SWE-Agent 自愈环（`heal` + 裁判只读隔离 + 三层硬门禁）”演进的完整落地架构。
5. **[实证项目记忆、自适应调查与三速学习闭环设计方案](docs/05-verified-memory-and-adaptive-agent.md)**  
   阐述运行期实证项目记忆（`.codegraph/project_memory.json` + `.codegraph/human_feedback.md`，SHA256 指纹防腐化）、解耦双预算自适应 `InnerLoop I` 与反馈账本（`ANOMALY_PARTIAL_API_LOSS` + 真实补查热点 `INV-06`）的三速学习闭环。

---

## 二、 核心能力与架构概览

```
[前端/客户端工程 (Vue / Generic SPI)]
         │  菜单树发现 · 表单/校验提取 · API 导入与 Vuex 追踪
         ▼
[网关路径归一化器 (PathNormalizer)]
         │  抹平 /api、ContextPath、.do 扩展名及路径参数差异
         ▼
[CodeGraph 拓扑切片器 (GraphSlicer)]
         │  SQLite 递归 CTE · 同语言域隔离 · Spring 继承型 Controller · MyBatis XML 保留
         ▼
[智能体运行与自演化引擎]
         ├─ 内循环 I: Allow-Ask 按需取证 + Critic 实证门禁 (grounding_score)
         ├─ 实证项目记忆: .codegraph/project_memory.json + human_feedback.md (SHA256 防腐化跨页复用)
         └─ 离线自演化: audit 守恒体检 -> profile 方言配置 -> heal 隔离 worktree 三层门禁出补丁
         ▼
[多端资产交付层 (Exporters)]
         └─ Markdown 规格书 · 结构化 JSON · Excel/CSV 矩阵 · 实证溯源报告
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
│   └── 05-verified-memory-and-adaptive-agent.md               # 实证项目记忆、自适应调查与三速学习闭环
├── case_builder/
│   ├── agent/                 # 智能体调查、实证裁判与离线沙箱自愈核心 (探测器 / 工具箱 / 调查员 / Critic / OfflineHealer)
│   ├── audit/                 # Phase A 全仓离线体检引擎 (INV-01..06 探针 / 根因聚类 / 黄金基准门禁)
│   ├── memory/                # 实证项目记忆底座 (project_memory.json / human_feedback.md / SHA256 防腐化)
│   ├── profile/               # Phase B 项目方言声明式配置 (.casebuilder.yml Schema / 加载器 / Phase 0 自动探测)
│   ├── client/                # 客户端 SPI 插件体系 (VueAdapter / GenericClientAdapter / Registry)
│   ├── knowledge/             # Phase 0 工程全局基座浓缩器与多源字典 SPI (IDictProvider / BaselineDistiller)
│   ├── normalizer/            # 网关与路由路径归一化器
│   ├── graph/                 # CodeGraph SQLite 拓扑图谱切片器
│   ├── model/                 # 统一大模型网关、Prompt 与 Pydantic 领域实体
│   ├── exporter/              # Markdown / JSON / CSV 交付导出器
│   ├── tests/                 # 单元测试与自进化回归测试集
│   ├── orchestrator.py        # 核心调度微内核 (并发 / 断点续跑 / 增量落盘)
│   └── cli.py                 # CLI 命令行入口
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

### 2. 安装项目依赖
```bash
# 安装依赖
pip install -r requirements.txt

# （可选）以可编辑模式安装 CLI 命令 `code2req` / `case-builder`
pip install -e .
```

### 3. 常用命令示例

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

# 6. 离线沙箱 SWE-Agent 自愈 (在隔离 git worktree 内按 audit 报告修复 Top-K 根因并过三层硬门禁导出 PR 审阅包)
python run_builder.py heal --project /path/to/your_project --audit audit_report.json --top 3

# 7. 指定自定义 OpenAI 兼容大模型网关
python run_builder.py build \
  --project /path/to/your_project \
  --base-url http://10.1.20.30:8777/v1 \
  --model Qoder-dsf4.1 \
  --api-key your_api_key \
  --entry 部门管理
```

### 4. CLI 关键参数说明

> CLI 参数按子命令职责分组隔离（例如 `scan`/`export`/`audit` 不暴露 `--model`/`--workers`/`--resume`/`--max-steps` 等无关参数；根级共享参数兼容写在子命令前或后）。内部模块过程与告警日志统一走标准库 `logging`（`stderr`，并发时自动携带 `[模块名]` 线程标识）。

| 参数 | 适用范围 / 说明 | 默认值 |
| :--- | :--- | :--- |
| `--project` | 全部子命令：待分析的目标全栈工程根目录（可用 `CODEGRAPH_PROJECT` 覆盖） | `.` |
| `--framework` / `--client-dir` / `--profile` | 除 `heal` 外：客户端适配器（`vue`/`generic`）、前端子目录与 `.casebuilder.yml` 路径 | `vue` / 自动探测 |
| `-v` / `--verbose`、`-q` / `--quiet` | 全部子命令：日志级别控制（`DEBUG` 详细日志 / `WARNING` 静默模式，仅输出告警与最终汇总） | `False` |
| `--model` / `--base-url` / `--api-key` | `build`/`all`/`profile`/`heal`：OpenAI 兼容大模型网关配置（支持 `CODEGRAPH_LLM_*` / `OPENAI_*`） | `Qoder-dsf4.1` |
| `--mode` | `build`/`all`：生成模式 `full`（SRS + 测试用例）或 `srs`（仅需求规格） | `full` |
| `--include-standalone` | `scan`/`build`/`all`/`audit`/`profile`：包含未被路由引用的独立顶层视图 | `False` |
| `--include` / `--exclude` / `--only-menu` | 入口关键字过滤（逗号分隔）；`--only-menu` 仅保留菜单树节点（不含 `profile`） | `None` / `False` |
| `--changed-since` | `scan`/`build`/`all`：增量变更筛选，仅扫描/重跑相对指定 Git 引用（如 `HEAD~1`）受影响的入口 | `None` |
| `--workers` / `--resume` | `build`/`all`：批量构建并发线程数；断点续跑跳过已通过 Critic 且文件完整的模块 | `3` / `False` |
| `--max-steps` / `--max-critic-retries` | `build`/`all`：内循环 I 最大总步数（`1` 为单轮直出）与 Critic 独立修正配额 | `5` / `1` |
| `--no-memory` / `--clear-memory` / `--memory-file` | `build`/`all`：禁用、清空重建或指定 `.codegraph/project_memory.json` 路径 | `False` / `None` |
| `--dict-file` / `--context-file` | `scan`/`build`/`all`/`export`/`audit`：外部字典快照或综合先验上下文包 JSON | `None` |
| `--output` | 交付资产输出目录或体检报告输出路径 | `<project>/output_cases` |

---

## 五、 交付产出物结构

运行完成后会在目标项目输出目录（默认 `output_cases/`）生成：

```
output_cases/
├── README.md                 # 全系统汇总表（含规则数、用例数、实证置信度、Critic 通过率与全局基线/字典入口）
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
