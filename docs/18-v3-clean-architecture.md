# Code2Req v3.0 精简架构与模块真源说明 (`v3-clean`)

## 一、架构收敛概览

`v3-clean` 从第一性原理出发，将原 v2 的 65 个生产文件（~16.9k LOC）和 9 个 CLI 子命令收敛为 **5 层扁平架构（33 个生产文件 / ~9.2k LOC）与 5 个核心 CLI 子命令**，在保留全部核心质量能力的前提下大幅降低维护与认知成本。

### 保留的核心能力
- **前端适配层 (`frontend/`)**：`GenericClientAdapter`（跨栈通用底座）与冻结加速层 `VueAdapter`（Vue 2/3、`custom.js`、`x-page` 薄壳穿透、4/4 Golden Fixtures 零退化）。
- **两层实证门禁 (`agent/critic.py` + `agent/verifier.py`)**：
  - Tier-1 确定性门禁（`CRITIC_GATE_VERSION = "5"`）：文件/行区间/符号核验、倒置区间拦截、外部未命中接口防伪造、零硬编码角色反向语料核验、逐字段/规则未解析字典提醒、3 条语言无关 `rule_lint`。
  - Tier-2 零历史语义盲审：批内并发 `ThreadPoolExecutor`、逐文件 `unobserved_spans` 诚实性、增量复审（强制复查未修复的 `SRS_BODY` 矛盾）、思考模型截断自动 `reasoning_effort="none"` 重试与规则/正文拆分 + 递归二分兜底。
- **离线体检与黄金基线 (`audit.py`)**：`audit --project` 与 `audit --golden-dir ... --fail-on-regression`（4 套黄金基准）。

### 已正式下线的子系统
| 原 v2 模块 / 子命令 | 下线原因 |
|---|---|
| `knowledge/sql_mapping.py`、`sql_parser.py`、`discover-dicts` | SQL 方言脆弱；改由轻量静态枚举扫描 + `--dict-file` / `--context-file` 外部快照替代 |
| `audit/post_run_analyzer.py` (`analyze`)、`profile/learner.py` (`learn`) | 离线统计指标直接收敛进 `run_summary.json`（含 `avg_steps`、语义汇总、`top_slow_entries`）与 `run.log` |
| `facts/` (`VerifiedFactStore`)、`knowledge/api_mapping.py` | 跨页隐式共享状态复杂且收益低，改为单页独立实证 + 内容哈希 `--resume` 缓存 |
| `profile/profiler.py` (`profile`) | LLM 猜方言不稳定，改为显式静态 `.casebuilder.yml` 配置 |
| `knowledge/baseline_distiller.py` (`GLOBAL_BASELINE.md`) | 0-LLM 上下文预算已足够，消除额外调用与基线漂移 |
| 投机并发 Stage 2 + 签名失效状态机 | 以 ~250 行复杂度换取少量重叠且会产生作废调用；通过页内并发 `SEMANTIC` 与消除双倍 `SYNTHESIZE` 已反超墙钟耗时 |
| `asyncio` / `httpx` 异步双轨 | 统一为同步单轨 `ThreadPoolExecutor` + 线程局部 `requests.Session` 连接池 |

---

## 二、5 层目录与模块真源

```text
case_builder/
├── config.py, languages.py, utils.py       # Layer 0: 强类型配置、语言常量、LLMBaseModel 与行渲染工具
├── workspace/                              # Layer 1: RepoIndex(缓存/内容哈希)、PathNormalizer、GraphStore(SQLite/FTS5/CTE)
├── frontend/                               # Layer 2a: models、js_ast、GenericClientAdapter、VueAdapter、注册与探测
├── context/                                # Layer 2b: rules(4字段)、catalog(DictCatalog)、builder(EntryContext/异常探测)
├── llm/                                    # Layer 3a: entities(DraftBusinessRuleEntity/FeaturePatchOutput/FeatureAsset)、schema、provider(RunTelemetry)
├── agent/                                  # Layer 3b: ledger(SourceLedger)、tools(4只读工具)、critic(Tier-1)、verifier(Tier-2)、runner(AgentLoop/FeatureInvestigator)
├── store/                                  # Layer 4a: repository(drafts隔离/增量落盘)、exporters(Markdown/JSON/CSV)
├── audit.py, pipeline.py, cli.py           # Layer 4b: 离线体检与黄金套件、单轨编排器、5子命令 CLI
└── tests/                                  # 单元测试与 4 套 golden_fixtures + semantic_fixtures
```

---

## 三、5 个 CLI 子命令

| 子命令 | 用途 |
|---|---|
| `scan` | 0-Token 扫描入口清单与路由覆盖 |
| `audit` | 0-Token 离线工程体检或 `--golden-dir` 黄金基线防回归 |
| `build --entry <kw>` | 单入口生成 SRS（`--mode srs`）或全套 SRS + 测试用例（`--mode full`） |
| `all` | 全仓/过滤子集并发生成，支持 `--resume` 内容哈希断点续跑 |
| `export` | 基于已有 `features/*.json` 0-Token 重导出汇总 `README.md` / JSON / CSV |
