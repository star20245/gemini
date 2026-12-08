---
name: code2req
description: 使用 Code2Req CLI（`code2req` / `run_builder.py`）对前后端全栈项目（Vue 2/3 及 React/Tauri/Rust/Go/Python 等跨栈工程）执行索引、离线扫描体检、SQL 字典发现、需求文档/测试用例生成，以及 `analyze` 产后日志健康审计与 `learn` 只读离线诊断闭环。当用户要求扫描项目、生成需求规格（SRS）、端到端测试用例或复盘批跑质量与错因时使用。
---

# Code2Req 标准驱动流程

当用户指定目标工程路径并要求生成需求文档或测试用例时，按以下 5 步执行：

## 1. 检查并同步 CodeGraph 图谱索引
在目标工程根目录（含 `pom.xml` / `package.json` / `Cargo.toml` / `go.mod` 的实际工程目录）检查 `.codegraph/codegraph.db`：
- 不存在时执行：`codegraph init -i`（或 `codegraph init`）
- 已存在时执行：`codegraph sync`

## 2. 0-Token 扫描与离线体检
```bash
# Vue 2/3 项目（默认自动探测）
python run_builder.py scan --project "<目标工程>"
python run_builder.py audit --project "<目标工程>"

# 非 Vue 跨栈项目（如 React / Next.js / Tauri + Rust / Go / Python）
python run_builder.py scan --project "<目标工程>" --framework generic --client-dir .
python run_builder.py audit --project "<目标工程>" --framework generic --client-dir .
```
- 根据 `scan` 输出区分**核心业务模块**与通用系统管理底座页，并核对 `--include` 精确匹配的页面清单。
- 若 `audit` 提示路由命中率低（`INV01_LOW_ROUTE_MATCH_RATE`）或无静态路由（如动态菜单项目），可补充 `--include-standalone` 或先运行 `profile --offline --write`。
- 当仓库根目录即前端（如 Tauri 2 桌面端，且另含无关 `web/` 子目录）时，务必显式传入 `--client-dir .`。

## 3. 按需生成需求规格（SRS）或测试用例
- **仅生成需求文档**：加 `--mode srs`
- **生成需求文档 + 测试用例**：使用默认 `--mode full`
- **隔离全局规则（基准对比/纯净运行）**：加 `--no-user-rules` 或设置 `CASEBUILDER_NO_USER_RULES=1`
- **推荐范围策略**：入口较多（>15 个）时，优先用 `--include "<核心前缀>"` 跑通核心业务模块，再按需扩展全仓：
```bash
python run_builder.py all --project "<目标工程>" --include "/核心模块/" --mode full --workers 3
```
> 注：`build` / `all` 默认开启 SQL 字典自动发现与 `.casebuilder/facts.json` 缓存复用；如无需 SQL 字典发现（例如无 SQL 字典的桌面/微服务项目）可加 `--no-sql-dicts`。

## 4. 断点续跑与交付汇总
- 若个别入口因 Tier-2 `strict` 语义盲审被拦截，优先用 `--resume --max-critic-retries 2` 仅重跑失败项（已通过项 0 Token 跳过）：
```bash
python run_builder.py all --project "<目标工程>" --include "/核心模块/" --mode full --resume --max-critic-retries 2
```
- 完成后向用户汇总交付目录 `<目标工程>/output_cases/` 下的 `README.md`、`GLOBAL_BASELINE.md`、`DATA_DICTIONARY.md`、`all_test_cases.json`、`run_summary.json`、`run.log` 及 `features/*.md`。

## 5. 产后健康审计（`analyze`）与离线诊断（`learn`）
批量跑完后，**先运行 0-LLM `analyze`** 做整次运行健康与日志复盘（0 门槛，1 页漏审/截断/账单差值/日志报错也会暴露；有历史基线时可加 `--baseline <上版.json>`）：
```bash
python run_builder.py analyze --output-dir "<目标工程>/output_cases"
```
若需进一步复盘跨页高频业务错并沉淀规则，再运行 0-LLM 只读诊断报告器（小样本可调 `--min-pages 2`）：
```bash
python run_builder.py learn --assets "<目标工程>/output_cases/all_test_cases.json" --min-pages 3
```
- 报告严格按 **桶 A（缺上下文/工具盲区）> 桶 B（裁判标尺偏差）> 桶 C（编写习惯）** 归因，绝不自动篡改配置文件：
  - **桶 A**：归口引擎/切片/Phase 0 修复，**严禁用 Prompt 规则掩盖工具缺陷**；
  - **桶 B / 桶 C**：核对源码对账样本后，按需补全 4 行规则骨架（`id` / `role` / `when` / `text`）写入目标仓 `.casebuilder/rules.yml`，再用 `all --include` 抽跑 2～3 页验证实效。
