# 版本测评数据集与产后日志分析指南

> **文档定位**：面向每个版本迭代后的实测验收与产后质量复盘，复用既有 [docs/13](13-portable-profile-and-chronic-rule-learning.md) 开源跨栈靶场、[docs/16](16-semantic-verifier-optimization-experiments.md) 盲审冻结集与 [docs/benchmarks/](benchmarks) 历史基线，建立“**固定样本测评 + 自动落盘 `run.log` + `code2req analyze --baseline` 机械对比**”的极简闭环。

---

## 零、测评资产存放边界（仓库内 vs 本地外部仓）

不要将第三方大型被测源码仓、内部业务仓或原始运行产物提交到 `code_to_requirements` 仓库中，按以下两层分离管理：

| 资产层 | 存放位置 | 是否入 Git | 内容 |
| :--- | :--- | :---: | :--- |
| **仓库内轻量测试集** | `case_builder/tests/`<br>`case_builder/tests/golden_fixtures/`<br>`case_builder/tests/semantic_fixtures/` | 是 | 全量单测、4 套 0-LLM 跨栈黄金假仓、6 用例盲审冻结集 |
| **仓库内脱敏基线** | `docs/benchmarks/{ruoyi,wali,enterprise_kb}/` | 是 | `run_summary.json`、`analyze_report.{json,md}`、`audit_*.json`（路径均已 `--redact-paths` 脱敏） |
| **本机外部被测仓** | `<benchmarks_root>/repos/{ruoyi-bench,wali-bench,enterprise-kb}` | **否** | 真实端到端靶场源码（`ruoyi-bench` 按 [docs/13 §4.2](13-portable-profile-and-chronic-rule-learning.md) `git clone --depth 1` 拉取并锁死版本；其余可用目录联接指向本地已有仓库） |
| **本机原始运行产物** | `<benchmarks_root>/runs/<version_tag>/` | **否** | 含完整 `run.log`、`all_test_cases.json`、`drafts/` 等，供本地复盘与 `code2req analyze` 分析 |

---

## 一、两步版本测评数据集（零新配置，全复用既有资产）

为避免跨版本对比被模型波动或样本漂移污染，所有端到端测评必须遵循两条纪律：
1. **锁定同一个模型与网关**（禁止拿 A 模型的新版本对比 B 模型的旧基线）；
2. **隔离本机用户规则**（统一加 `--no-user-rules` 或 `CASEBUILDER_NO_USER_RULES=1`）。

### 第一步：日常快检（每次改代码后必跑，~15 秒）

| 测评集 | 位置 | 验证目标 | 执行命令 | 门禁红线 |
| :--- | :--- | :--- | :--- | :--- |
| **全量单测** | `case_builder/tests/` | 核心推理链、契约与源码净度守卫 | `python -m pytest -q` | 100% 通过 |
| **静态黄金基准（4 套）** | `case_builder/tests/golden_fixtures/` | 0-LLM 跨栈路由/切片/字典零退化 | `python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression` | 4/4 PASS |
| **盲审冻结集（6 用例）** | `case_builder/tests/semantic_fixtures/cases.json` | Java/TS/Rust/Go 边界取反、正文矛盾与区间诚实性 | `python case_builder/tests/semantic_fixtures/eval_semantic_suite.py --repeats 3` | 真矛盾召回 100%、误杀 0、看 3 轮中位数耗时 |

### 第二步：发版端到端测评集（发版前跑，直接复用 `docs/13` 与 `docs/16` 样本）

| 样本组 | 技术栈与定位 | 固定页面 | 标准执行命令 | 历史参考基线 |
| :--- | :--- | :--- | :--- | :--- |
| **1. RuoYi（开源）** | Vue 3 + Java + MyBatis<br>（存量加速层 + 动态菜单 + SQL 字典） | `user / dept / role / dict / post`（5 入口/8 页，含 `post` 金丝雀） | `python run_builder.py all --project <ruoyi-bench> --framework vue --include-standalone --no-user-rules --include "system/user/index,system/dept/index,system/role/index,system/dict/index,system/post/index" --output <out> --workers 2` | [exp3a_honest_run_summary.json](benchmarks/ruoyi/exp3a_honest_run_summary.json)<br>[exp3b_rules_run_summary.json](benchmarks/ruoyi/exp3b_rules_run_summary.json) |
| **2. WaLiAPI（开源）** | Tauri 2 + React TS + Rust<br>（通用底座 + 跨层 IPC + 大文件区间诚实性） | `ApiKeysPage / ChannelsPage / AuthChannelsPage / AppConfigPage`（4 页） | `python run_builder.py all --project <wali-bench> --framework generic --client-dir . --no-user-rules --include "ApiKeysPage,ChannelsPage,AuthChannelsPage,AppConfigPage" --output <out> --workers 2` | [exp4_wali_smoke_run_summary.json](benchmarks/wali/exp4_wali_smoke_run_summary.json) |
| **3. 企业仓哨兵 / 全量** | Vue 2.6 + 多模块 Java<br>（真实生产复杂度与大仓并发压测） | 6 页核心哨兵集（见 [docs/16 §2.3](16-semantic-verifier-optimization-experiments.md)）或全量 62 页 | `python run_builder.py all --project <enterprise-kb> --no-user-rules --workers 4 --output <out>`（小批加 `--include "$EXP_INCLUDE"`） | [exp9_full62_workbuddy_analyze_report.json](benchmarks/enterprise_kb/exp9_full62_workbuddy_analyze_report.json) |

---

## 二、产后日志分析与版本对比机制

### 1. 自动留痕（零手动成本）
每次运行 `code2req build` 或 `code2req all` 时：
- 完整运行日志自动同步落盘到 **`<output_dir>/run.log`**（不再因终端滚动丢失 `WARNING`/`ERROR`）；
- **`<output_dir>/run_summary.json`** 的 `quality` 字段自动写入 `semantic_checked_rules`、`semantic_supported_rules`、`semantic_verified_ratio` 与 `semantic_incomplete_pages`，终端收尾同步打印一行质量摘要。

### 2. 一键深度复盘与跨版本对比（`code2req analyze`）
每次跑完后执行 1 条 0-LLM 命令即可把全部隐性问题摆上台面：

```bash
# 1. 单次产后健康体检与 run.log 告警聚类（自动产出 <output_dir>/analyze_report.md）
python run_builder.py analyze --output-dir <output_dir>

# 2. 与上个版本基线做回归对比（同时兼容 analyze_report.json 与历史 run_summary.json）
python run_builder.py analyze \
  --output-dir <output_dir> \
  --baseline docs/benchmarks/enterprise_kb/exp8_full62_workbuddy_analyze_report.json \
  --json-out <output_dir>/analyze_report.json \
  --fail-on-regression

# 3. 需要入库归档为新基线时，加 --redact-paths 自动脱敏本机路径
python run_builder.py analyze --output-dir <output_dir> --redact-paths \
  --output docs/benchmarks/<stack>/<ver>_analyze_report.md \
  --json-out docs/benchmarks/<stack>/<ver>_analyze_report.json
```

> **与 `code2req learn` 的职责边界**：
> - `code2req analyze` 看**整次运行是否健康**（0 门槛，哪怕只有 1 页漏审/截断/账单差值/日志报错也会暴露，支持 `applied_rule_stats` 规则集效能统计表及 `--baseline` 版本对比）；
> - `code2req learn` 看**跨 ≥ 3 页的共性业务错因**（A/B/C 分桶并生成 `.casebuilder/rules.yml` 规则骨架）。

### 3. 自动告警分级速查

| 级别 | 告警码 | 含义与处置 |
| :---: | :--- | :--- |
| **HIGH** | `DELIVERY_REJECTED_OR_FAILED` | 存在 `drafts/` 隔离页或异常失败页；先查失败原因，必要时 `--resume` 补跑 |
| **HIGH** | `PASSED_WITH_CONTRADICTION` | 已通过页中残留 `CONTRADICTED`（门禁异常）；立即排查代码回归 |
| **HIGH** | `HIGH_TRUNCATIONS` | 单次运行 `max_tokens` 截断 ≥ 3 次；检查提示词膨胀或分批预算 |
| **MEDIUM** | `SEMANTIC_INCOMPLETE_PASSED` | 已通过页中存在盲审漏判（`SEMANTIC_OMITTED`）、局部降级（`SEMANTIC_BATCH_SKIPPED`）或正文跳过（`SEMANTIC_BODY_CHECK_SKIPPED`） |
| **MEDIUM** | `BILLING_STAGE_GAP` | `usage.calls` 与分阶段 `calls` 之和不一致（说明存在漏打点的 LLM 调用） |
| **MEDIUM** | `TRUNCATION_OR_RETRY_DETECTED` / `LOG_ERRORS_DETECTED` | 存在零星截断/网关重试或 `run.log` 报错，查看报告中归一化日志聚类 Top-8 |
| **LOW** | `ANCHOR_ONLY_UNCHECKED_RULES` / `STAGE2_INVALIDATIONS` | 存在无行号/符号的规则未进盲审，或 Stage 1 PATCH 后触发投机 Stage 2 失效重跑 |

---

## 三、首批版本基线实测结果数据

### 1. 跨栈端到端历史基线总表（来自 `docs/benchmarks/`）

| 样本组 / 批次 | 模型 | 通过 / 总数 | Critic 首过率 | 规则实证率 (`SUPPORTED`) | 盲审不完整通过页 | 墙钟 (s) | 总调用 / Token | 截断 / 重试 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **RuoYi Exp 3a（无项目规则）** | `azh-dsf-4.1` | 7 / 8 (87.5%) | 5/8 (62.5%) | 117/123 (95.1%) | — | 426.4 | 87 / 1.19M | 0 / 1 |
| **RuoYi Exp 3b（+极简规则）** | `azh-dsf-4.1` | 8 / 8 (100%) | 7/8 (87.5%) | 129/140 (92.1%) | — | 381.7 | 85 / 1.19M | 0 / 0 |
| **WaLiAPI Exp 4（跨栈零规则）** | `azh-dsf-4.1` | 4 / 4 (100%) | 2/4 (50.0%) | 62/71 (87.3%) | — | 285.4 | 52 / 0.56M | 1 / 0 |
| **enterprise-kb Exp 7（62 页）** | `azh-dsf-4.1` | 61 / 62 (98.4%) | 46/62 (74.2%) | 985/1048 (94.0%) | — | 1,681.6 | 723 / 9.10M | 2 / 1 |
| **enterprise-kb Exp 8（62 页）** | `workbuddy-dsf-4.1` | **62 / 62 (100%)** | 48/61 (78.7%)（首轮） | 975/996 (97.9%) | **0 / 62** | 1,188.2 + 88.3 | 511 + 28 / 8.90M | **0 / 0** |
| **enterprise-kb Exp 9（`3d81d8b` 加固后，最新基线）** | `workbuddy-dsf-4.1` | **62 / 62 (100%)** | **52/61 (85.2%)**（首轮） | **989/1015 (97.4%)** | **0 / 62** | 1,431.0 + 213.9 | **501 + 22 / 8.76M** | **0 / 0** |
| **enterprise-kb Exp 10（`cb3ba88` 模型对照）** | `deepseek-v4.1-flash` | **62 / 62 (100%)**（2 次续跑） | 43/62 (69.3%)（首轮） | 1003/1033 (97.1%) | 2 / 62 | 1,352.2 + 224.9 + 240.1 | 484 + 73 + 10 / 9.78M | 5 / 0 |

### 2. `code2req analyze` 实跑基线留档（2026-12-08 ~ 12-09）

- **最新标准基线（Exp 9 · `3d81d8b`）**：[exp9_full62_workbuddy_analyze_report.json](benchmarks/enterprise_kb/exp9_full62_workbuddy_analyze_report.json)（[Markdown 报告](benchmarks/enterprise_kb/exp9_full62_workbuddy_analyze_report.md) | [首轮 62 页脱敏账单](benchmarks/enterprise_kb/exp9_enterprise_kb_full62_run_summary.json)）
  - 首轮通过 **60/62**（较 Exp 8 首轮 +1 页）、Critic 首过率 **52/61 (85.2%)**（较 Exp 8 提升 **+6.5pp**），首轮调用 **501** 次（较 Exp 8 降 10 次）、总 Token **8.33M**（降 0.20M），且 `usage.calls == sum(stage_calls)` **账单差值为 `0`**；
  - 2 页 `--resume` 后累计 **62/62 (100%)**，规则实证 **989/1015 (97.4%)**，盲审不完整通过页 **0/62**、无行号未审规则 **0**、截断/重试 **0/0**，相对 Exp 8 基线对比 **PASS**（0 HIGH / 0 MEDIUM 告警）。
- **模型横向对照（Exp 10 · `cb3ba88` · `deepseek-v4.1-flash`）**：[exp10_full62_ds_v41_flash_analyze_report.json](benchmarks/enterprise_kb/exp10_full62_ds_v41_flash_analyze_report.json)（[Markdown 报告](benchmarks/enterprise_kb/exp10_full62_ds_v41_flash_analyze_report.md) | [首轮 62 页脱敏账单](benchmarks/enterprise_kb/exp10_enterprise_kb_full62_ds_v41_flash_run_summary.json)）
  - 验证 `OBS-01` 修复后 62/62 全部进入 Critic（无 Schema 击穿）；首轮通过 **53/62 (85.5%)**、Critic 首过 **43/62 (69.3%)**，经 2 轮 `--resume`（9 页→8/9、1 页→1/1）达成 **62/62 (100%)**，规则实证 **1003/1033 (97.1%)**，但存在 **2** 页盲审漏判（3 条规则）与 **5** 次 `max_tokens` 截断。
- **Exp 8 历史对照留档**：[exp8_full62_workbuddy_analyze_report.json](benchmarks/enterprise_kb/exp8_full62_workbuddy_analyze_report.json)（[Markdown 报告](benchmarks/enterprise_kb/exp8_full62_workbuddy_analyze_report.md)）；另实测用 Exp 8 对比 `wlt-dsf.4.1` 批次时，`code2req analyze --baseline` 准确拦截 `REGRESSION`（`pass_rate` `1.0 → 0.9032`、盲审不完整页 `0 → 2`、`length_truncations` `0 → 7`）。
