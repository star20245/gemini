# 全链路阶段与产物地图

目标工程运行 Code2Req 后，所有状态与产物严格收口于三大目录，职责互不交叉：

- **`.codegraph/`**：外部代码图谱索引底座（引擎只读）。
- **`.casebuilder/`**（及根目录 `.casebuilder.yml`）：结构性方言、带 `SHA256[:12]` 指纹的验真事实缓存，以及人工维护的规则/反馈（规则与反馈严格只读）。
- **`output_cases/`**：面向交付的文档/数据资产、驳回隔离草稿、运行日志与账单、产后健康分析及离线诊断报告。

| 阶段 | CLI 入口 | 产出文件与路径 | 读写与缓存属性 | 下游消费方 / 用途 |
| :--- | :--- | :--- | :--- | :--- |
| **0. 图谱索引** | `codegraph init -i` / `codegraph sync` | `.codegraph/codegraph.db` | 本地 SQLite 索引（`build`/`all` 可自动触发，`--no-auto-index` 禁用） | `ProjectAnalyzer`、`GraphSlicer`、`audit`、`codegraph_explore` |
| **1. 扫描与体检** | `scan` / `audit` | `stdout` 入口表；`audit` 可选输出 `{output}/audit_report.json` | 0 LLM 纯离线；支持 `--baseline`、`--golden-dir`、`--fail-on-regression` | 确认范围、CI 零退化门禁、`profile` 自验、`INV-06` 遥测 |
| **2. 方言与先验编译** | `profile` / `discover-dicts`（及 `build`/`all` Phase 0） | `.casebuilder.yml`（`--write`）；`.casebuilder/facts.json`（`sql_dict` / `baseline` / `api_mapping`） | 确定性验真落盘，强绑定源码 `SHA256[:12]`；受 `--no-memory` / `--clear-memory` 控制 | API 快路径、`DictCatalog` 反向字典关联、`GLOBAL_BASELINE.md` |
| **2b. 人工规范输入** | 人工编辑（随仓走 Git） | `.casebuilder/rules.yml`、`~/.casebuilder/rules/*.yml`、`.casebuilder/human_feedback.md` | **引擎严格只读**；全局共享规则可用 `--no-user-rules` / `CASEBUILDER_NO_USER_RULES=1` 隔离 | 按 `when` 零噪音注入 `Investigator`（`writer`）与 `SemanticVerifier`（`judge`）；`human_feedback` 人工覆盖 |
| **3. 单页调查与门禁** | `build --entry` / `all` | **通过**：`output_cases/features/{entry}.md` 与 `.json`<br>**驳回隔离**：`output_cases/drafts/{sha256(key)}.json` | O(1) 增量原子落盘；未过 Critic 绝不进 `features/`；重跑通过自动删对应草稿 | 单功能 SRS 交付、`--resume` 断点续跑、`critic_history[].findings` 与 `rejected_samples` |
| **4. 全仓汇总、日志与重导出** | `all` 收尾 / `export`（0 LLM） | `output_cases/README.md`、`GLOBAL_BASELINE.md`、`DATA_DICTIONARY.md`、`all_test_cases.json`、`test_cases_matrix.csv`、`run_summary.json`、`run.log` | 原子写盘；`export` 零 LLM 刷新全部交付文档；`run_summary.json` 由 `RunTelemetry` 单一账单真源产出；`run.log` 全量覆写、`--resume` 追加写入 `--- RESUME RUN ---` | 产品/测试交付、Excel 导入、`--resume` 恢复底座、分阶段耗时与 Token 账单、产后日志聚类 |
| **5. 产后健康与日志分析** | `analyze --output-dir output_cases` | `output_cases/analyze_report.md`（及可选 `--json-out`） | 0 LLM **只读审计**；支持 `--baseline` 回归对比、`--redact-paths` 脱敏、`--fail-on-regression`（参数非法退出码 `2`） | 0 门槛盲审完整性、账单一致性、`run.log` 告警聚类、`applied_rule_stats` 规则集效能统计 |
| **6. 高频错离线诊断** | `learn --assets output_cases/all_test_cases.json` | `output_cases/learn_report.md` | 0 LLM **只读诊断**，绝不自动改盘；默认跨 `>= 3` 页聚簇（`--min-pages` 可调） | 按 **桶 A → 桶 B → 桶 C** 归因：A 回修代码/Phase 0，B/C 人工裁决写入 `.casebuilder/rules.yml` |

### 角色查阅路径

- **产品 / 测试**：打开 `output_cases/README.md` 总导航 → `features/*.md`、`GLOBAL_BASELINE.md`、`DATA_DICTIONARY.md`，用例导入取 `test_cases_matrix.csv`。
- **研发 / 实施**：先看 `analyze_report.md`（0 门槛健康体检、`run.log` 聚类与 `applied_rule_stats`）与 `run_summary.json` / `drafts/*.json`，再结合 `learn_report.md` 归因（A 桶修引擎/方言，B/C 桶写 `.casebuilder/rules.yml`）。
- **CI / 门禁**：`pytest -q` + `audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression` + 冻结盲审集 `eval_semantic_suite.py --repeats 3`，隔离实验统一启用 `CASEBUILDER_NO_USER_RULES=1`。
