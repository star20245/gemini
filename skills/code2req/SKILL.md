---
name: code2req
description: 使用 Code2Req CLI（`code2req` / `run_builder.py`）对前后端全栈项目执行索引、离线扫描体检、SQL 字典发现与需求文档/测试用例生成。当用户要求扫描项目、生成需求规格（SRS）或端到端测试用例时使用。
---

# Code2Req 标准驱动流程

当用户指定目标工程路径并要求生成需求文档或测试用例时，按以下 4 步执行：

## 1. 检查并同步 CodeGraph 图谱索引
在目标工程根目录（含 `pom.xml` / `package.json` 的实际工程目录）检查 `.codegraph/codegraph.db`：
- 不存在时执行：`codegraph init -i`
- 已存在时执行：`codegraph sync`

## 2. 0-Token 扫描与离线体检
```bash
python run_builder.py scan --project "<目标工程>"
python run_builder.py audit --project "<目标工程>"
```
- 根据 `scan` 输出区分**核心业务模块**与通用系统管理底座页（如 `/security/*`）。
- 若 `audit` 提示路由命中率低（`INV01_LOW_ROUTE_MATCH_RATE`）或无静态路由（如若依动态菜单），可补充 `--include-standalone` 或先运行 `profile --offline --write`。

## 3. 按需生成需求规格（SRS）或测试用例
- **仅生成需求文档**：加 `--mode srs`
- **生成需求文档 + 测试用例**：使用默认 `--mode full`
- **推荐范围策略**：入口较多（>15 个）时，优先用 `--include "<核心前缀>"` 跑通核心业务模块，再按需扩展全仓：
```bash
python run_builder.py all --project "<目标工程>" --include "/核心模块/" --mode srs --workers 3
```
> 注：`build` / `all` 默认开启 SQL 字典自动发现与 `.casebuilder/facts.json` 缓存复用；如无需 SQL 字典发现可加 `--no-sql-dicts`。

## 4. 断点续跑与交付汇总
- 若个别入口因 Tier-2 `strict` 语义盲审被拦截，优先用 `--resume --max-critic-retries 2` 仅重跑失败项（已通过项 0 Token 跳过）：
```bash
python run_builder.py all --project "<目标工程>" --include "/核心模块/" --mode srs --resume --max-critic-retries 2
```
- 完成后向用户汇总交付目录 `<目标工程>/output_cases/` 下的 `README.md`、`GLOBAL_BASELINE.md`、`DATA_DICTIONARY.md`、`all_test_cases.json` 及 `features/*.md`。
