# 离线体检、黄金基准与发布评测 (`v5.0`)

本文档说明如何使用 `code2req audit` 执行 **0-Token / 0 源码全文读盘** 的全仓体检、跑前 Token 预估与黄金基准回归门禁，以及如何基于 `run_summary.json`、`run.log` 和 `ir/*.fact.json` 评估批量生成质量。

---

## 一、0-Token / 0-Read 离线全仓体检（`AuditRunner`）

`case_builder/audit.py` 在不调用任何大模型、不读取源码全文的前提下，校验 Manifest v3 清单、调用 0-LLM `TaskPlanner` 生成真实 DAG 计划，并给出全仓预期 Token 消耗区间：

```bash
# 1. 输出控制台摘要（含 DAG 规划统计与跑前 Token 预估）及 JSON 体检报告
python run_builder.py audit --project /path/to/repo --output audit_report.json

# 2. 按指定预算档位与模型物理上下限预演体检
python run_builder.py audit --project /path/to/repo --budget-preset standard-32k --model-context-limit 128000 --model-output-limit 16384

# 3. 与历史基线对比，发现退化或 HIGH 级告警时返回退出码 1
python run_builder.py audit --project /path/to/repo --baseline baseline_audit.json --fail-on-regression
```

### 核心守恒探针与根因聚类（`INV00` ~ `INV06`）

| 探针编号 | 聚类 ID | 严重度 | 触发条件与工程含义 |
| :--- | :--- | :---: | :--- |
| **INV-00** | `INV00_ZERO_CLIENT_ENTRIES` | HIGH | 后端已索引 `>= 3` 条路由但清单 `Feature` 数为 `0`（常见于未生成 `.casebuilder/manifest.json` 或 `--client-dir` 未对齐）。 |
| **INV-01** | `INV01_PARAM_PREFIX_URL` | MEDIUM | 存在 `>= 2` 次未匹配端点以 `{param}` 开头（前端 API 基地址变量未展开）。 |
| **INV-02** | `INV02_STALE_OR_MISSING_INDEX` | HIGH | 仓库存在 `>= 5` 个后端 Controller 文件但图谱仅索引 `<= 2` 条路由（索引陈旧或未执行 `codegraph init -i`）。 |
| **INV-04** | `INV04_FANOUT_OVERFLOW` | MEDIUM | 单任务估算后端调用树或切片体量超出健康阈值（存在共享聚合接口异常扇出风险，应收敛 `scope.symbols[]`）。 |
| **INV-05** | `INV05_ANOMALY_MANIFEST_DRIFT` | HIGH | Manifest v3 漂移拦截：版本非 3、未定义字段、路径越界/缺失、共用组件混入 `scope.files[]`、`local`/`widget` 按钮归属越界、插值按钮名或 `±3` 行锚点未命中。 |
| **INV-06** | `INV06_OVERSIZED_SCOPE_FILE` | MEDIUM | 0 读盘 `os.stat()` 检测到某 `scope.files[]` 未设 `lines` 切片且整文件估算 Token 超过当前前端甜点预算，提示按需补 `lines` 区间以节省 Token。 |

### 跑前 Token 预估输出
`audit` 报告同步输出 `total_planned_tasks`、轻页 `K=1` 占比、最大单 Task 估算 `T_fe / T_be / T_out`，以及计入 `AnalyzeTask` + `RenderSrsTask` + `TestCaseTask` 的全仓预估 Token 区间，便于开跑前识别异常扇出或预算档位不匹配。

---

## 二、6 套黄金基准防回归门禁

`case_builder/tests/golden_fixtures/` 内置 6 套全脱敏跨栈 **Manifest v3** 基准工程，每次修改清单校验、图谱切片、预算规划或审计逻辑后均须执行离线回归门禁：

```bash
python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression
```

| 基准夹具 | 覆盖场景与守恒目标 |
| :--- | :--- |
| `fixture_kb_dialect` | 企业知识库方言配置（`gateway_prefixes`、多表关联抽表与业务原子合箱）。 |
| `fixture_legacy_extend` | 老旧 Vue 2 项目、相对路径子路由与 `.do` 接口后缀映射。 |
| `fixture_manifest_desktop` | 桌面端清单（`.fxml` 按钮锚点、零误报漂移校验与后端抽表）。 |
| `fixture_precision_guard` | 精确度防膨胀门禁（约束 `unique_dict_codes == 0`，防止误把普通字符串识别为字典）。 |
| `fixture_ui_action_grounding` | 重页 UI 按钮闭环、共用组件 `widget_refs` 隔离、权限过滤与注释按钮负样本捕获。 |
| `fixture_vue3_modern` | Vue 3 `<script setup lang="ts">` + TypeScript 模块化 API 封装与符号级跨层追踪。 |

---

## 三、批跑质量与成本诊断（`run_summary.json`、`run.log` & `ir/*.fact.json`）

每次 `build` / `all` 运行结束后，引擎原子落盘 `<output_dir>/run_summary.json`、`<output_dir>/run.log` 与 `<output_dir>/ir/{feature_id}.fact.json`：

### 1. `run_summary.json` 核心字段
* **`engine`**：`"v5-task-first"`；
* **`features_total` / `features_passed` / `features_failed`**：功能级交付与隔离统计；
* **`tasks`**：`AnalyzeTask` / `ReduceTask` / `RenderSrsTask` / `TestCaseTask` 各阶段通过数、缓存命中数与重试统计；
* **`quality`**：
  * `semantic_checked_rules` / `semantic_supported_rules` / `semantic_verified_ratio`：Tier-2 规则级语义实证率；
  * 配合 `ir/{feature_id}.fact.json` 可离线交叉核验 SRS 正文与 Fact IR 的零篡改守恒、正文 `BR_xxx` 引用率与 0 代码符号泄漏。
* **`usage`**：基于 `RunTelemetry` 统计的总调用次数、Prompt / Completion / Reasoning / Cached Token、HTTP 重试次数与 `max_tokens` 截断次数。

### 2. 发布验收清单
1. **单元测试与架构守卫**：`pytest case_builder/tests -q` 全绿（含单向 DAG 守卫、0-Read 守卫、5 项 `verify_rendered_srs` 守恒测试与 CLI `--model` 回归测试）；
2. **黄金基准门禁**：`python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression` 返回退出码 `0`；
3. **实仓端到端抽测**：在目标全栈仓运行 `all`，核查 `drafts/` 残留为 `0`、`ir/*.fact.json` 完整落盘、正文代码泄漏为 `0` 且 `length_truncations` 无异常飙升。

---

## 四、历史基准数据归档索引（`docs/benchmarks/`）

`docs/benchmarks/` 保留了历史版本的脱敏实测报告与离线体检基线，供跨版本对比参考：
* `docs/benchmarks/enterprise_kb/`：企业知识库全量 62 页全栈基准；
* `docs/benchmarks/ruoyi/`：RuoYi Vue + Spring Boot 基准；
* `docs/benchmarks/wali/`：WaLiAPI Tauri + React + Rust 跨语言 IPC 基准。
