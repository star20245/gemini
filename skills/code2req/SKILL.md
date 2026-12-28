---
name: code2req
description: 使用 Code2Req v5（Task-First 极简任务引擎，`code2req` / `run_builder.py`）对任意全栈或后端项目（Web / Tauri / JavaFX / Qt / WPF / 纯后端服务等）执行 5 命令标准工作流：图谱与清单扫描（`scan`）、0 读源码离线体检与跑前 Token 预估（`audit`）、单功能或全仓单层全局 Task DAG 构建（`build` / `all`）以及离线重导出（`export`）。当用户要求扫描项目、体检 Manifest v3 清单与 Token 预算、生成需求规格（SRS）或端到端测试用例、或执行 Task 级断点续跑时使用。
---

# Code2Req v5 标准驱动流程（Task-First）

当用户指定目标工程路径并要求扫描、体检或生成需求文档/测试用例时，按以下 5 步执行（共 5 个 CLI 子命令：`scan | audit | build | all | export`）。

> **v5.0 架构前置约定**：引擎已彻底移除静态前端解析器（无 `--framework` / `--include-standalone`）与双层嵌套线程池，**唯一输入协议**为 `version = 3` 的 `.casebuilder/manifest.json`（或分片 `.casebuilder/manifest/*.json`，`Feature → Scope` 两层模型，L2 `Scope` 按业务原子能力划分）。运行期由 0-LLM Planner 结合 CodeGraph 行数与 `ModelBudgetProfile`（支持正交 `--model-context-limit` / `--model-output-limit`）生成单层扁平 DAG（`AnalyzeTask[] → ReduceTask (落盘 Fact IR) → RenderSrsTask || TestCaseTask[]`），经单层全局 `TaskScheduler` 并发执行并支持 Task 级原子续跑。

---

## 1. 检查并同步 CodeGraph 图谱索引
在目标工程根目录（含 `pom.xml` / `package.json` / `Cargo.toml` / `go.mod` 或 `.casebuilder/` 的实际工程目录）检查 `.codegraph/codegraph.db`：
- 不存在时执行：`codegraph init -i`（或 `codegraph init`，也可省略 `--no-auto-index` 由工具自动初始化）
- 已存在时执行：`codegraph sync`

---

## 2. 确认或预编译 Manifest v3 清单（`.casebuilder/manifest[.json]`）
检查目标工程是否已存在 `version = 3` 的 `.casebuilder/manifest.json` 或分片目录 `.casebuilder/manifest/*.json`：
- **尚无清单或仍为旧版 `v1/v2`（`.casebuilder/entries.json`）**：先调用 **`code2req-compiler` Skill**（见 `skills/code2req-compiler/SKILL.md`）按业务模块精读源码预编译 `Feature → Scope` 清单（含私有 `files[]` 及可选行区间 `lines`、CodeGraph 入口 `symbols[]`、共用组件 `widget_refs[]`、真实 `actions[]`、字典 `dict_codes[]` 及可选补漏 `endpoints[]`）。
- **严禁生成有损转译壳（如假 `.vue`）**，所有路径必须直连仓库真实源码，且共用组件严禁混入 `scope.files[]`。

---

## 3. 0-Token / 0 全文读盘扫描与跑前体检（`scan` / `audit`）
```bash
# 查看已编译的 Feature / Scope 清单
python run_builder.py scan --project "<目标工程>"

# 0-Token 离线体检（v3 清单机械门禁 + INV06 超大整文件预警 + 0-LLM Task DAG 规划 + 跑前 Token 预估）
python run_builder.py audit --project "<目标工程>" --fail-on-regression

# 6 套黄金基准防回归体检
python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression
```
- 根据 `scan` 输出确认**核心业务模块**与 `--include` / `--exclude` / `--only-menu` 精确匹配的 `Feature` 清单。
- 核对 `audit` 报告的两类关键指标：
  1. **机械门禁与体量预警**：确认 `ANOMALY_MANIFEST_DRIFT = 0`（无路径越界、文件缺失、共用组件混入 `scope.files`、`local`/`widget` 按钮归属越界或 `±3` 行锚点漂移；允许不同业务原子合法共享同一后端端点），并留意是否存在 `INV06_OVERSIZED_SCOPE_FILE` 超大整文件预警（可按需补 `lines` 切片）；
  2. **DAG 与跑前成本预估**：核查总 `AnalyzeTask` 数、轻页 `K=1` 占比、最大单 Task 估算 `T_fe / T_be / T_out` 与全仓预估 Token 区间（已计入 `RenderSrsTask`）；若某 `Scope` 出现异常扇出，先收敛 `scope.files[]` / `scope.symbols[]` 再开跑。
- 当客户端位于非默认子目录（或存在无关 `web/` 目录）时，显式传入 `--client-dir <dir>`；路由前缀重写、预算档位（`compact-16k` / `standard-32k` / `extended-64k`）与后端切片参数统一在目标仓根目录 `.casebuilder.yml` 维护。
- 如需补充外部字典/菜单/角色先验数据，可传入 `--dict-file <dicts.json>` 或 `--context-file <context.json>`。

---

## 4. 单层全局 Task DAG 构建（`build` / `all`）
- **仅生成需求文档（跳过 `TestCaseTask`）**：加 `--mode srs`（仍执行 `AnalyzeTask → ReduceTask → RenderSrsTask`，落盘 Fact IR 与正式 SRS）
- **生成需求文档 + 端到端测试用例**：使用默认 `--mode full`（`AnalyzeTask` 经只读双层门禁全部 `PASS` 后触发 0-LLM `ReduceTask` 落盘 `ir/{feature_id}.fact.json`，随后**并行派发** `RenderSrsTask`（受 5 项 0-LLM 守恒门禁护航）与后置弹性 `TestCaseTask[]`；轻页 `K=1` 在 `warm_br_aligned` 对齐时自动透传 `warm_messages` 保留 98%+ KV-Cache）
- **Mermaid 流程图开关**：默认关闭以节省输出 Token，按需显式加 `--include-flowchart` 开启
- **单功能调试**：
```bash
python run_builder.py build --project "<目标工程>" --entry "<Feature 标题或 feature_id>"
```
- **全仓 / 模块并发构建**（`--workers` 直接控制单层全局 `TaskScheduler` 线程池，全仓 `AnalyzeTask` 混合排程消除尾延迟）：
```bash
# 功能数较多（>15 个）时，优先用 --include 跑通核心业务模块再扩展全仓
python run_builder.py all --project "<目标工程>" --include "<核心模块或前缀>" --mode full --workers 4
```
- **预算、轮数与规则控制**：
  - 预算档位（`--budget-preset`）、模型物理上下文/输出上限（`--model-context-limit` / `--model-output-limit`）、正交轮数（`explore_turns` / `repair_turns` / `format_retries` / `testcase_turns`）及单 Task Token 硬熔断器均由 `.casebuilder.yml` 的 `budget` 与 CLI 覆盖统一托管（不再使用旧版杂糅 `max_steps`）；
  - 隔离本机全局规则（基准对比/纯净运行）：加 `--no-user-rules` 或设置 `CASEBUILDER_NO_USER_RULES=1`；
  - 思考模型调优：按需设置 `CODEGRAPH_LLM_REASONING_EFFORT=none`；触发输出截断时 `format_retries` 会自动降思考重试 1 次。

---

## 5. Task 级原子续跑、离线重导出与交付核对
- **Task 级精准 `--resume`**：每个 `AnalyzeTask` 按内容哈希独立缓存于 `<输出目录>/.cache/tasks/{task_id}.{input_hash}.json`。重页多 Task 中即便个别 Task 因 Tier-1/Tier-2 门禁或 80K 熔断失败（整 Feature 自动隔离至 `drafts/`，不污染正式交付），重跑 `--resume` 时**所有已通过且源码未变的兄弟 Task 均 0 读盘、0-Token 秒跳过**，仅重跑失败或变更的 Task：
```bash
python run_builder.py all --project "<目标工程>" --include "<核心模块或前缀>" --mode full --resume --workers 4
```
- **纯离线重导出汇总文档 / CSV（0 Token）**：
```bash
python run_builder.py export --project "<目标工程>" --output "<输出目录>"
```
- **产物验收与汇总**：完成后向用户汇报 `<输出目录>` 下的核心资产：
  - 正式交付：`README.md`、`DATA_DICTIONARY.md`、`features/*.md` & `features/*.json`、`ir/*.fact.json`（结构化 Fact IR 中间层）、`all_test_cases.json`、`test_cases_matrix.csv`；
  - 运行观测与缓存：`run_summary.json`、`run.log`、`.cache/tasks/`（Task 级原子缓存）及 `drafts/`（确认残留为 `0`）。
- 若需在目标仓沉淀项目级写作/评审约束，可在目标仓 `.casebuilder/rules.yml` 编写 4 字段规则（`id` / `role` / `when` / `text`），严禁用规则掩盖底层清单、图谱对齐或工具缺陷。
