---
name: code2req
description: 使用 Code2Req v3 CLI（`code2req` / `run_builder.py`）对前后端全栈项目（Vue 2/3 及 React/Tauri/Rust/Go/Python 等跨栈工程）执行 5 命令工作流：图谱扫描（`scan`）、离线体检与黄金基线回归（`audit`）、单入口或全仓需求规格与端到端测试用例生成（`build` / `all`）以及离线重导出（`export`）。当用户要求扫描项目、体检路由/切片覆盖率、生成需求规格（SRS）或端到端测试用例时使用。
---

# Code2Req v3 标准驱动流程

当用户指定目标工程路径并要求扫描、体检或生成需求文档/测试用例时，按以下 4 步执行（共 5 个 CLI 子命令：`scan | build | all | export | audit`）：

## 1. 检查并同步 CodeGraph 图谱索引
在目标工程根目录（含 `pom.xml` / `package.json` / `Cargo.toml` / `go.mod` 的实际工程目录）检查 `.codegraph/codegraph.db`：
- 不存在时执行：`codegraph init -i`（或 `codegraph init`，也可省略 `--no-auto-index` 由工具自动初始化）
- 已存在时执行：`codegraph sync`

## 2. 0-Token 扫描与离线体检
```bash
# Vue 2/3 项目（默认自动探测）
python run_builder.py scan --project "<目标工程>"
python run_builder.py audit --project "<目标工程>"

# 非 Vue Web 跨栈项目（如 React / Next.js / Tauri + Rust / Go / Python）
python run_builder.py scan --project "<目标工程>" --framework generic --client-dir .
python run_builder.py audit --project "<目标工程>" --framework generic --client-dir .

# 非 Web 客户端或非标路由项目（JavaFX / Qt / WPF / Android / iOS 等，仓库根含 .casebuilder/entries.json）
python run_builder.py scan --project "<目标工程>"
python run_builder.py audit --project "<目标工程>" --fail-on-regression

# 4 套黄金基准防回归体检
python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression
```
- 根据 `scan` 输出区分**核心业务模块**与通用系统底座页，并核对 `--include` / `--exclude` / `--only-menu` 精确匹配的页面清单。
- 若 `audit` 提示路由命中率低或无静态路由，可补充 `--include-standalone`，或在目标仓根目录维护 `.casebuilder.yml`（结构化方言配置：前缀映射、忽略路径、外部工作流前缀等）。
- 当仓库根目录即前端（如 Tauri 2 桌面端，且另含无关 `web/` 子目录）时，务必显式传入 `--client-dir .`。
- 如需补充外部字典/菜单/角色先验数据，可传入 `--dict-file <dicts.json>` 或 `--context-file <context.json>`。

## 3. 生成需求规格（SRS）或端到端测试用例
- **仅生成需求文档**：加 `--mode srs`
- **生成需求文档 + 测试用例**：使用默认 `--mode full`（Stage 1 SRS + 门禁通过后串行 Stage 2 用例）
- **单入口调试**：`python run_builder.py build --project "<目标工程>" --entry "<标题或路由关键字>"`
- **隔离全局规则（基准对比/纯净运行）**：加 `--no-user-rules` 或设置 `CASEBUILDER_NO_USER_RULES=1`
- **思考模型调优**：若使用默认开启长思考链的模型，可按需设置 `CODEGRAPH_LLM_REASONING_EFFORT=none`；遇到 `max_tokens` 截断时框架也会自动降思考重试。
- **推荐范围策略**：入口较多（>15 个）时，优先用 `--include "<核心前缀>"` 跑通核心业务模块，再扩展全仓：
```bash
python run_builder.py all --project "<目标工程>" --include "/核心模块/" --mode full --workers 4
```

## 4. 断点续跑、离线重导出与产物核对
- 若个别入口因 Tier-1/Tier-2 语义盲审被拦截（自动隔离到 `drafts/`，不污染正式交付），用 `--resume` 仅重跑未通过或源码变更的入口（已通过且内容哈希未变项 0 Token 跳过）：
```bash
python run_builder.py all --project "<目标工程>" --include "/核心模块/" --mode full --resume --max-critic-retries 2
```
- 仅重新渲染汇总文档/CSV（0 Token）：
```bash
python run_builder.py export --project "<目标工程>" --output "<输出目录>"
```
- 完成后向用户汇总交付目录 `<输出目录>` 下的核心资产：`README.md`、`DATA_DICTIONARY.md`、`all_test_cases.json`、`test_cases_matrix.csv`、`run_summary.json`、`run.log`、`features/*.md` 及 `drafts/`（确认残留为 0）。
- 若需在目标仓沉淀项目级写作/评审约束，可在目标仓 `.casebuilder/rules.yml` 编写 4 字段规则（`id` / `role` / `when` / `text`），严禁用规则掩盖底层切片或工具缺陷。

## 5. 非 Web / 非标路由项目接入闭环（`.casebuilder/entries.json`）
针对 JavaFX / Qt / WPF / Android / iOS 或动态菜单 Web 工程，**严禁生成有损转译壳（如假 `.vue`）**：
1. 先在目标仓运行 `codegraph init -i`，拉取后端注册路由真源与客户端文件符号；
2. 按“顶层业务菜单 → 主视图 `component_path` + 关联真实源码 `files[]` + 逐条源码核验的 `endpoints[]`（带精确 `api_file` 与 `source_line`）”生成 `.casebuilder/entries.json`（禁止按包名粗粒度批量归类接口，纯本地菜单可省略 `endpoints`）；
3. 运行 `python run_builder.py audit --project "<目标工程>" --fail-on-regression`，确认 `ANOMALY_MANIFEST_DRIFT = 0`、无串味与路径漂移后再执行 `build` / `all`。
