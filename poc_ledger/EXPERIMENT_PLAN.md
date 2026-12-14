# 规则账本 + 按需渐进取证（S0–S4 架构与实验方案）

> **隔离分支**：`poc/rule-ledger-retrieval`（基于 `v3-clean`）  
> **设计原则**：通用化静态索引、零业务词表硬编码、前端共享前缀全量提取与后端按需渐进取证分离、确定性门禁与可溯源投射。

---

## 一、核心问题与适用边界

### 解决的核心痛点
1. **入口噪音淹没深层规则**：避免在索引阶段静态展开深层调用树（`call_tree`）或预打包超大上下文，防止薄层转发壳与无关 DTO/SQL 映射淹没真正业务分支。
2. **前后端交互与写操作遗漏**：通过全页前端源码共享前缀拆解动作并分批提取前端规则，消除单次大输出截断或降级导致的前端校验/交互规则丢失。
3. **规则幻觉与用例覆盖失衡**：以 `PageRuleLedger` 作为唯一事实账本，通过确定性门禁校验源码观察区间与引用溯源，并按模块分块 Map-Reduce 投射 SRS 与测试用例。

### 适用范围与边界
* **适用形态**：前后端分离 Web 应用（前端页面/组件源码 + 后端 REST 接口入口，支持 Vue / React / TypeScript 等前端与 Java / Python / Go 等后端代码图谱）。
* **非目标场景**：纯后端批处理/消息队列/CLI 服务（无前端页面入口），或前后端逻辑混写在同文件的服务端模板渲染（SSR）页面。

---

## 二、五阶段架构与落盘产物（S0 → S4）

| 阶段 | 核心模块 | 机制说明 | 落盘产物 |
| :--- | :--- | :--- | :--- |
| **S0. 轻量事实索引** | `bridge.py` | 0-LLM 提取页面关联前端文件清单（`entry` / `source_block` / `component`）、全文件前端调用点扫描，以及后端接口 `depth=0` 入口坐标（丢弃预展开 `call_tree` 与未核验表列表）。 | `01_fact_index.json` |
| **S1. 动作拆解与前端规则提取** | `decomposer.py` | **S1a**：基于完整前端源码与轻量接口表拆解唯一真源 `BehaviorPlan`（含 `shared_contexts` 与单主归属的 `BehaviorUnit[]`），内置 Schema 与遗漏接口覆盖率自修正及 `ACT_AUTO_*` 守卫。<br>**S1b**：复用不可变全页前端前缀（利于命中 KV Prefix Cache），按模块分批并发提取前端规则（`tier="frontend"`）。 | `02_behavior_plan.json`<br>`02_s1_diagnostics.json`<br>`03_fe_traces/<action_id>.json` |
| **S2. 纯后端按需渐进取证** | `retriever.py` | 跳过纯前端动作（`api_endpoints=[]`），对相同端点集合的动作去重合并拉取；基于 `GraphStore` + `LocalCodeGraphToolkit` + `SourceLedger` 执行原生工具循环（`codegraph_explore` / `outline_file` / `read_code_lines` / `search_code`），并与 S1b 结果合并组装。 | `03_action_traces/<action_id>.json`<br>`04_ledger_raw.json` |
| **S3. 规则账本与门禁回流** | `gate.py`<br>`retriever.py` | 跨动作共享规则按锚点去重并重排 `BR_001..BR_N`；执行双根物理路径规范化与 `G1~G5` 确定性校验（含按动作隔离的 `ANCHOR_LINE_UNOBSERVED` 诚实性校验）。若存在 `ERROR`，按规则层级仅对命中的 `reflow_action_ids` 触发最多 **1 轮**定向回流（前端报错回流 `S1b`，后端报错回流 `S2`）。 | `05_gate_report_r1/r2.json`<br>`06_ledger_final.json` |
| **S4. 双视图可溯源投射** | `projector.py` | 保留 0-LLM 白盒审计视图作为确定性基线；同时执行无工具、有界按模块分块的 Map-Reduce LLM 投射，通过严格编号溯源门禁（零编造 `BR_xxx` / `ACT_xx` / `CTX_xx` + 全量覆盖率校验）生成业务 SRS 与黑盒 QA 用例。 | `07_ledger_audit_srs.md`<br>`08_ledger_audit_tests.md`<br>`07_srs_view.md`<br>`08_tests_view.md`<br>`09_s4_projection_report.json` |

---

## 三、标准运行命令

### 1. 离线单元测试
```bash
pytest poc_ledger/tests/test_poc_ledger.py -v
```

### 2. 分阶段单页调试（S0 → S4）
```bash
# S0: 导出轻量事实索引
python -m poc_ledger.run_poc s0-index \
  --repo-root <项目根路径> \
  --client-dir <前端根路径> \
  --entry "<页面名称或路由关键字>" \
  --out poc_out

# S1: 业务动作拆解 + 前端共享前缀规则提取
python -m poc_ledger.run_poc s1-decompose \
  --dir poc_out/<entry_id> \
  --repo-root <项目根路径> \
  --client-dir <前端根路径>

# S2: 纯后端按需渐进取证 + 账本组装（支持 --action / --filter 聚焦单动作）
python -m poc_ledger.run_poc s2-pull \
  --dir poc_out/<entry_id> \
  --repo-root <项目根路径> \
  --client-dir <前端根路径>

# S3: G1~G5 确定性门禁 + 最多 1 轮单动作回流
python -m poc_ledger.run_poc s3-gate \
  --dir poc_out/<entry_id> \
  --repo-root <项目根路径> \
  --client-dir <前端根路径> \
  --reflow

# S4: 双视图投射（--llm 开启有界 Map-Reduce 业务投射，默认输出 0-LLM 审计视图）
python -m poc_ledger.run_poc s4-project \
  --dir poc_out/<entry_id> \
  --llm
```

### 3. 跨仓库端到端批量评测（Batch Sweep）
```bash
python -m poc_ledger.run_poc batch-run \
  --repo-root <项目根路径> \
  --client-dir <前端根路径> \
  --framework generic \
  --out poc_out \
  --resume
```

---

## 四、硬性止损与质量门禁

1. **回流有界**：`S3 → S1b/S2` 分层定向补读最多执行 **1 轮**，防止无限重试循环。
2. **取证预算受控**：单动作写操作默认最多 `8` 轮工具调用、读操作最多 `4` 轮，单动作累计读取设 `16,000` 字符软阈值；全页前端前缀设 `200,000` 字符上限。
3. **S4 分块有界**：按 `module_group` 与 `max_rules_per_chunk`（默认 `35` 条）切分投射块，确保大页面输出不触及模型上下文与输出上限。
4. **双重验收口径**：所有页面须同时满足自动化门禁（`valid_anchor_ratio`、`srs_rule_accountability`、`test_action_coverage`）与人工盲读核验（零编造要素、规则语义自包含、用例去重精炼）。
