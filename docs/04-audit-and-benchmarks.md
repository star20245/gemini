# 离线体检、黄金基准与发布评测 (`v3.0`)

本文档说明如何使用 `code2req audit` 执行 0-Token 工程健康体检与黄金基准回归门禁，以及如何基于 `run_summary.json` 与 `run.log` 评估批量生成质量。

---

## 一、0-Token 离线全仓体检（`AuditRunner`）

`case_builder/audit.py` 在不调用任何大模型的前提下，遍历全部扫描入口并计算工程覆盖率与切片健康度指标：

```bash
# 1. 输出控制台摘要与结构化 JSON 体检报告
python run_builder.py audit --project /path/to/repo --output audit_report.json

# 2. 与历史基线对比，发现指标退化或 HIGH 级根因时返回退出码 1
python run_builder.py audit --project /path/to/repo --baseline baseline_audit.json --fail-on-regression
```

### 核心守恒探针与根因聚类（`INV-00` ~ `INV-05`）

| 探针编号 | 聚类 ID | 触发条件与工程含义 |
| :--- | :--- | :--- |
| **INV-00** | `INV00_ZERO_CLIENT_ENTRIES` | 后端已索引 `>= 3` 条路由但前端扫描入口为 `0`（常见于 `--client-dir` 或 `--framework` 未对齐）。 |
| **INV-01** | `INV01_PARAM_PREFIX_URL` | 存在 `>= 2` 次未匹配调用以 `{param}` 开头（前端 API 基地址变量未在静态常量中展开）。 |
| **INV-02** | `INV02_STALE_OR_MISSING_INDEX` | 仓库存在 `>= 5` 个后端 Controller 文件但图谱仅索引 `<= 2` 条路由（索引陈旧或未建图）。 |
| **INV-04** | `INV04_FANOUT_OVERFLOW` | 单入口最大调用树 `> 60` 节点或切片文本 `> 36,000` 字符（存在扇出膨胀风险）。 |
| **INV-04** | `INV04_CONTROLLER_STARVATION` | 入口层 Controller / Service 源码片段在预算裁剪后的留存率 `< 90%`。 |
| **INV-05** | `INV05_ANOMALY_*` | 统计全仓触发 `ANOMALY_ZERO_API`、`ANOMALY_PARTIAL_API_LOSS` 或 `ANOMALY_SHELL_COMPONENT` 的受影响入口与样本证据。 |

`compare_audit_reports()` 对比基线与当前报告时，严格校验 `matched_be_entries`、`matched_unique_routes`、`entries_with_tables`、`total_unique_tables`、`unique_dict_codes`、`active_ui_actions`、`commented_ui_actions`、`unique_permissions` 与 `controller_survival_rate` 不得退化，且扇出上限、`max_metrics` 过提取防膨胀上限与高危异常计数不得恶化。

---

## 二、6 套黄金基准防回归门禁

`case_builder/tests/golden_fixtures/` 内置 6 套全脱敏跨栈基准工程，每次修改前端扫描、路由归一化、UI 按钮提取或图谱切片逻辑后均须执行离线回归门禁：

```bash
python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression
```

| 基准夹具 | 覆盖场景与守恒目标 |
| :--- | :--- |
| `fixture_kb_dialect` | 企业知识库方言配置（`custom.js`、`x-page` 薄壳穿透、`gateway_prefixes`、多表关联抽表）。 |
| `fixture_legacy_extend` | 老旧 Vue 2 `Vue.extend` / 混入继承、相对路径子路由与 `.do` 接口后缀映射。 |
| `fixture_manifest_desktop` | 桌面端声明式入口清单（`.casebuilder/entries.json` + `.fxml` 按钮提取 + `SNAKE_CASE` 常量漂移零误报 + 后端抽表）。 |
| `fixture_precision_guard` | 精确度防膨胀门禁（`max_metrics` 约束 `unique_dict_codes == 0`，防止误把普通字符串识别为字典）。 |
| `fixture_ui_action_grounding` | 重页 UI 按钮实证与防膨胀门禁（>4K 模板截断后按钮召回、注释死导入子组件与接口双裁剪、全局复用搜索/上传组件展开与私有弹窗剪枝、`v-auth` 与空权限过滤、注释按钮负样本捕获）。 |
| `fixture_vue3_modern` | Vue 3 `<script setup lang="ts">` + TypeScript 模块化 API 封装与现代路由写法。 |

---

## 三、批跑质量与成本诊断（`run_summary.json` & `run.log`）

每次 `build` / `all` 运行结束后，流水线原子落盘 `<output_dir>/run_summary.json` 与 `<output_dir>/run.log`（`--resume` 续跑时追加写入 `run.log`）：

### 1. `run_summary.json` 核心字段
* **`entries`**：`total`（总入口）、`skipped_resume`（内容寻址跳过数）、`succeeded`（正式交付数）、`failed`（失败或门禁驳回隔离数）。
* **`quality`**：
  * `critic_evaluated` / `critic_first_pass` / `critic_final_pass` / `critic_rejected`：门禁首过率与终过率；
  * `avg_steps`：单页平均交互轮次；
  * `semantic_checked_rules` / `semantic_supported_rules` / `semantic_verified_ratio`：Tier-2 规则级语义实证率；
  * `semantic_incomplete_pages`：启用盲审时存在未审、降级（`degraded`）或漏判（`omitted`）规则的页面数（健康运行应为 `0`）。
* **`usage` & `llm_stage_breakdown`**：基于 `RunTelemetry` 单一真源统计的调用次数、Prompt/Completion/Reasoning/Cached Token、HTTP 重试次数、`max_tokens` 截断次数、JSON 修复次数及分阶段（`EXPLORE` / `SYNTHESIZE` / `PATCH` / `SEMANTIC` / `STAGE2`）耗时分布。
* **`top_slow_entries`**：按 `duration_ms` 降序排列的 Top-5 最慢入口及其步数与通过状态。

### 2. 发布验收建议清单
1. **代码与单元门禁**：`pytest -q` 全绿（含 `test_architecture_guards.py` 架构纯度守卫与 `semantic_fixtures/cases.json` 确定性 Oracle 门禁）。
2. **黄金基准门禁**：`python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression` 返回退出码 `0`。
3. **实仓端到端抽测**：在目标全栈仓运行 `all`，核查 `drafts/` 残留为 `0`、`semantic_incomplete_pages == 0` 且 `run_summary.json` 中 `length_truncations` 无异常飙升。

---

## 四、历史基准数据归档索引（`docs/benchmarks/`）

`docs/benchmarks/` 保留了项目演进过程中的脱敏实测报告与离线体检基线，供跨版本对比参考：

* `docs/benchmarks/enterprise_kb/`：企业知识库全量 62 页全栈基准（`audit_enterprise_kb.json` 及 `exp5` ~ `exp10` 实测汇总）。
* `docs/benchmarks/ruoyi/`：RuoYi 经典 Vue + Spring Boot 基准（`audit_vue.json` / `audit_generic.json` 及 `exp1` ~ `exp3` 实测）。
* `docs/benchmarks/wali/`：WaLiAPI Tauri + React + Rust 跨语言 IPC 基准（`audit_wali.json` 及 `exp4` 实测）。
