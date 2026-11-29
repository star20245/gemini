# 编码需求映射 (Code to Requirements)

基于 **CodeGraph 代码拓扑图谱** 与 **智能体双闭环（Agentic Dual Closed-Loop）** 的自动化业务规则提炼与端到端测试用例构建系统。

系统从前端业务菜单与页面入口出发，穿透网关路由与反向代理差异，结合 CodeGraph 的后端源码调用链切片（Controller $\rightarrow$ Service $\rightarrow$ DAO / MyBatis SQL），通过大模型的双模态推理与程序化自检门禁，自动沉淀结构化的**业务规则矩阵**与**多维度测试用例库**，实现**“代码即文档、代码即测试资产”**。

---

## 一、 设计文档

本项目完整的架构演进与技术方案沉淀于 `docs/` 目录：

1. **[系统总体架构设计书](docs/01-system-architecture-guide.md)**  
   阐述微内核 + SPI 插件化分层架构、**五层数据支撑体系架构**（静态代码与图谱 / 初始化数据 SPI：字典·菜单·角色·流程·运行开关 / 方言基座 / 体检遥测）、客户端抽象接口（`IClientAdapter` 与菜单优先/子组件聚合）、网络路径归一化器（`PathNormalizer`）、CodeGraph 递归 CTE 后端切片与库表提取引擎、统一大模型网关及领域资产实体模型（`SubUseCaseSpec` / `FeatureAsset` / `BusinessRuleEntity` / `TestCaseEntity`）。
2. **[智能体双闭环自愈架构设计方案](docs/02-agentic-self-healing-architecture.md)**  
   阐述从“开环流水线”向“确定性快路径 + 双层自愈内循环”的演进：
   * **内循环 I（`Agent-as-Investigator`）**：基于 `Allow-Ask` 文本 JSON 协议的按需源码补查（`codegraph_explore` / `read_code_lines` / `search_code`）+ 单模型双模态切换（`reasoning_effort="none"` 快速探查 vs 深度思考推理）+ `CriticValidator` 实证校验门禁。
   * **内循环 II（`Agent-as-Maintainer`）**：异常探测（`ANOMALY_ZERO_API` / `ANOMALY_PARTIAL_API_LOSS` / `ANOMALY_ZERO_UI_RULES`）$\rightarrow$ 沙箱生成补丁与回归单测 $\rightarrow$ 全量 `unittest` 门禁 $\rightarrow$ `importlib.reload()` 进程内热更新并继续批量扫描。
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
[智能体双闭环引擎 (InnerLoop I & InnerLoop II)]
         ├─ 内循环 I: Allow-Ask 按需取证 + Critic 实证门禁 (grounding_score)
         ├─ 内循环 II: 异常样本自动修补适配器 + 回归单测 + 热重载 (--self-heal)
         └─ 实证项目记忆: .codegraph/project_memory.json + human_feedback.md (SHA256 防腐化跨页复用)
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
│   ├── 02-agentic-self-healing-architecture.md                # 智能体双闭环自愈架构设计方案
│   ├── 03-global-baseline-and-dict-spi.md                     # 工程全局基座与外部先验字典 SPI 设计方案
│   ├── 04-autonomous-audit-and-self-evolution-architecture.md # 全仓自动体检、方言配置与离线自演化方案
│   └── 05-verified-memory-and-adaptive-agent.md               # 实证项目记忆、自适应调查与三速学习闭环
├── case_builder/
│   ├── agent/                 # 智能体双闭环与离线沙箱自愈核心 (探测器 / 工具箱 / 调查员 / Critic / Maintainer / OfflineHealer)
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

# 3. 批量分析全系统 (4 线程并发 + 断点续跑 + 开启内循环 II 自进化热更新)
python run_builder.py all --project /path/to/your_project --workers 4 --resume --self-heal --mode full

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

| 参数 | 说明 | 默认值 |
| :--- | :--- | :--- |
| `--project` | 待分析的目标全栈工程根目录（默认当前目录，可用 `CODEGRAPH_PROJECT` 覆盖） | `.` |
| `--framework` | 客户端适配器标识（`vue` / `vue2` / `vue3` / `generic`） | `vue` |
| `--model` | OpenAI 兼容大模型名称（可用 `CODEGRAPH_LLM_MODEL` / `OPENAI_MODEL` 覆盖） | `Qoder-dsf4.1` |
| `--mode` | 生成模式：`full`（标准功能用例规格 + 附录 + 验收测试用例）或 `srs`（仅沉淀需求规格资产，两阶段加速） | `full` |
| `--include-standalone` | 扫描并包含未被路由引用的独立顶层视图（已归属子组件与 demo 仍自动过滤） | `False` |
| `--include` / `--exclude` | 按路径或标题关键字过滤业务入口（逗号分隔）；可叠加 `--only-menu` 仅保留菜单树节点 | `None` |
| `--changed-since` | 增量变更筛选：仅扫描/重跑相对指定 Git 引用（如 `HEAD~1`）有代码变更影响的入口 | `None` |
| `--workers` | 批量构建并发线程数 | `3` |
| `--resume` | 断点续跑：自动跳过 `all_test_cases.json` 中已通过 Critic 且文件完整的模块 | `False` |
| `--self-heal` | 开启内循环 II：遇静态解析盲区自动生成补丁、AST 安全审计并跑通单测 | `False` |
| `--self-heal-mode` | 内循环 II 应用策略：`patch`（默认，导出 `.patch` 审阅文件不污染主仓）或 `apply`（直接热重载） | `patch` |
| `--max-steps` | 内循环 I 最大总步数（`max_steps - 1` 轮探索；设为 `1` 即单轮快速直出） | `5` |
| `--max-critic-retries` | Critic 裁判独立修正配额（与探索轮次解耦） | `1` |
| `--no-memory` / `--clear-memory` | 禁用或重建 `.codegraph/project_memory.json` 实证记忆（`--memory-file` 可指定路径） | `False` |
| `--dict-file` | 外部系统字典快照 JSON 文件路径（小字典内联展开，大字典生成全局附录） | `None` |
| `--context-file` | 外部先验上下文包 JSON 文件路径（可同时包含 `dictionaries` 与 `runtime_configs`） | `None` |
| `--output` | 交付资产输出目录 | `<project>/output_cases` |

---

## 五、 交付产出物结构

运行完成后会在目标项目输出目录（默认 `output_cases/`）生成：

```
output_cases/
├── README.md                 # 全系统汇总表（含规则数、用例数、实证置信度、Critic 通过率与全局基线/字典入口）
├── GLOBAL_BASELINE.md        # 工程全局基座与通用规范（路由守卫、公共组件契约、状态索引、外部运行参数）
├── DATA_DICTIONARY.md        # 全局数据字典全量附录（已解析枚举表、引用模块反查与未解析编码清单）
├── all_test_cases.json       # 全量强类型结构化 JSON 资产（含 agent_metadata 溯源信息）
├── test_cases_matrix.csv     # 兼容 Excel 的测试用例矩阵（UTF-8 BOM 编码）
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
