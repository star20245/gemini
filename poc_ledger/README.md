# 规则账本 + 按需渐进取证（`poc_ledger` · S0–S4 架构设计）

> **隔离分支**：`poc/rule-ledger-retrieval`（基于 `case_builder` v3 基础设施构建）  
> **设计原则**：通用正交契约、零框架/样本/业务词表硬编码、前端共享前缀全量提取与后端按需渐进取证解耦、分层确定性门禁与可溯源 Map-Reduce 投射。

---

## 一、核心问题与适用边界

### 解决的核心痛点（对比 v3 整页单轨管道，详见 [`docs/05-granularity-limits-and-evolution.md`](../docs/05-granularity-limits-and-evolution.md)）
1. **入口噪音淹没深层规则**：S0 不预展开 `call_tree`，不预打包超大后端切片，仅输出 `depth=0` 入口坐标与前端调用点，避免薄层转发壳与 DTO 定义挤占上下文预算。
2. **前后端规则提取与输出截断冲突**：全页前端源码由 S1a/S1b 共享静态前缀一次看全并分批提取前端规则；S2 专注纯后端按需取证，按 `BehaviorUnit` 隔离读取与工具预算。
3. **幻觉规则与用例覆盖失衡**：以 `PageRuleLedger` 为唯一事实账本，经 S3 `G1~G5` 确定性门禁（含按动作隔离的源码观察区间校验）与最多 1 轮分层定向回流固化，再经 S4 有界分块 Map-Reduce 投射为 SRS 与黑盒测试用例。

### 适用边界
- **适用形态**：前后端分离 Web 应用（前端页面/组件源码 + 后端 REST 接口入口，兼容通用 JS/TS/React/Vue 等前端与 Java/Python/Go 等 CodeGraph 后端图谱）。
- **非目标场景**：无前端入口的纯后端批处理/MQ/CLI 服务，或前后端混写的传统服务端模板渲染（SSR）页面。

---

## 二、S0–S4 总体数据流与落盘产物

```mermaid
flowchart TD
    S0["S0. 轻量事实索引 (bridge.py · 0-LLM)<br/>全页前端清单 + 调用点 + 后端 depth=0 入口坐标"] --> FI["01_fact_index.json"]
    FI --> S1A["S1a. 动作拆解 (decomposer.py)<br/>BehaviorPlan + SharedContextAtom + 覆盖率自纠正"]
    S1A --> BP["02_behavior_plan.json<br/>02_s1_diagnostics.json"]
    BP --> S1B["S1b. 前端规则分批提取 (decomposer.py)<br/>不可变前端源码前缀置顶 · 并发分批"]
    S1B --> FET["03_fe_traces/*.json"]
    BP --> S2["S2. 纯后端按需渐进取证 (retriever.py)<br/>跳过纯前端动作 · 相同端点去重复用<br/>GraphStore + Toolkit + SourceLedger"]
    S2 --> BET["03_action_traces/*.json"]
    FET --> ASM["FE/BE 合并组装 + CTX 去冲突重映射"]
    BET --> ASM
    ASM --> RAW["04_ledger_raw.json"]
    RAW --> S3["S3. G1~G5 确定性门禁 (gate.py)"]
    S3 -- "通过" --> FIN["06_ledger_final.json"]
    S3 -- "ERROR · 最多 1 轮分层回流" --> ROUTE{"按失败规则层级路由<br/>(run_poc.py)"}
    ROUTE -- "tier=frontend" --> S1B_R["S1b 单动作补提"]
    ROUTE -- "backend / 写动作无规则" --> S2_R["S2 单动作补读<br/>(纯前端永不入 S2)"]
    S1B_R --> MERGE["merge_reflow_result 合并观察区间与上下文"]
    S2_R --> MERGE
    MERGE --> S3_R2["S3 R2 复核 (05_gate_report_r2.json)"] --> FIN
    FIN --> S4["S4. 双视图投射 (projector.py)<br/>0-LLM 白盒审计 + 有界 Map-Reduce LLM 投射<br/>100% BR/ACT/CTX 编号溯源门禁"]
    S4 --> OUT["07_srs_view.md / 08_tests_view.md<br/>07/08_ledger_audit_*.md<br/>09_s4_projection_report.json"]
```

| 阶段 | 核心模块 | 关键机制 | 落盘产物 |
| :--- | :--- | :--- | :--- |
| **S0** | `bridge.py` | 调用 `case_builder` 公开接口提取页面关联前端文件、全文件调用点及后端 `depth=0` 入口坐标（默认 `auto_index=True`，自动构建 `.codegraph/`）；丢弃预展开 `call_tree` 与未核验表清单。 | `01_fact_index.json` |
| **S1** | `decomposer.py`<br>`llm_utils.py` | **S1a**：拆解唯一真源 `BehaviorPlan`（单主归属 `BehaviorUnit[]` + `SharedContextAtom[]`），内置接口与 `frontend_actions` 覆盖率自纠正及 `ACT_AUTO_*` 守卫。<br>**S1b**：全页前端源码作为不可变前缀置顶，动态 `target_items` 置底；按 `module_group` 分批并发提取 `tier="frontend"` 规则，批次新建上下文以 `FE_B{n}_{cid}` 命名空间隔离。 | `02_behavior_plan.json`<br>`02_s1_diagnostics.json`<br>`03_fe_traces/<action_id>.json` |
| **S2** | `retriever.py` | 跳过纯前端动作（`api_endpoints=[]`）；相同非空 `api_endpoints` 集合的动作由主动作拉取一次、从属动作经 `clone_reused_backend_result` 复用（含 `new_shared_contexts`）；`EXPLORE` 使用 4 只读工具，`DRAFT` 结构化落盘（网关拒绝 `json_schema` 时自动降级纯文本解析）。 | `03_action_traces/<action_id>.json`<br>`04_ledger_raw.json` |
| **S3** | `gate.py`<br>`retriever.py`<br>`run_poc.py` | 跨动作共享规则按锚点去重重排 `BR_001..BR_N`；双根物理路径规范化；执行 `G1~G5` 门禁。若存在 `ERROR`，通过 `partition_reflow_findings_by_tier` + `execute_s3_reflow` 执行最多 **1 轮**分层定向回流（前端报错回流 S1b，后端报错回流 S2）。 | `05_gate_report_r1.json`<br>`05_gate_report_r2.json`<br>`06_ledger_final.json` |
| **S4** | `projector.py`<br>`llm_utils.py` | 保留 0-LLM 白盒审计基线；`--llm` 启用无工具 Map-Reduce 投射：`plan_s4_module_chunks` 按 `module_group` 与 `max_rules_per_chunk` 切块（超大单动作自动按上限切分），强制零编造 `BR_xxx`/`ACT_xx`/`CTX_xx` 且遗漏规则数必须归零（`validate_s4_projection`）。 | `07_ledger_audit_srs.md`<br>`08_ledger_audit_tests.md`<br>`07_srs_view.md`<br>`08_tests_view.md`<br>`09_s4_projection_report.json` |

---

## 三、模块布局与 `case_builder` 公开边界

```text
poc_ledger/
├── schema.py       # S0-S4 正交强类型 Pydantic 契约
├── llm_utils.py    # S1a / S1b / S1b回流 / S4 唯一无工具结构化调用原语 (run_toolless_structured_call)
├── bridge.py       # S0 静态事实索引桥接与写操作分类委托
├── decomposer.py   # S1a 动作拆解、S1b 共享前缀并发前端提取与单动作前端回流
├── retriever.py    # S2 纯后端渐进取证、FE/BE 合并、上下文去冲突重映射与 R1/R2 合并
├── gate.py         # S3 双根路径规范化与 G1~G5 确定性门禁
├── projector.py    # S4 0-LLM 审计视图 + 有界 Map-Reduce 业务 SRS/QA 投射与溯源校验
├── run_poc.py      # 统一 CLI (s0-index ~ s4-project, batch-run) 与分层回流调度
└── tests/
    └── test_poc_ledger.py  # 31 项单元回归 + 架构净度/通用化机械守卫测试
```

### 与 `case_builder` 的稳定边界（严禁 monkey-patch 或读取私有属性）
`poc_ledger` 只通过以下公开接口复用 `case_builder` 底座（由单元测试静态扫描守卫）：
- `case_builder.agent.ledger.SourceLedger`：`claim_tool_range()`（原子读去重）、`export_observed_spans()`（导出已读文件行区间）。
- `case_builder.agent.tools.build_registry(...)`：支持参数化 `read_lines_max_output_chars` 与 `codegraph_max_chars_fn`；`read_code_lines` 标记 `parallel_safe=False` 避免同批重复读。
- `case_builder.context.builder`：`is_write_endpoint(method, path)`（HTTP Method 优先 + 驼峰/非字母数字词边界匹配，单一写操作判定真源）、`ContextBuilder.is_write_slice()`、`ContextBuilder.find_frontend_callsites()`。
- `case_builder.workspace`：`GraphStore`、`RepoIndex`；`case_builder.llm`：`UniversalOpenAICompatibleProvider`、`render_pydantic_prompt_template`、`format_validation_error`。

---

## 四、关键设计契约

### 1. 正交通用 Schema（[`schema.py`](schema.py)）
- **`EvidenceAnchor.tier`**：`frontend | backend_entry | backend_domain | data_access`（不绑定特定 ORM 或 SQL 方言）。
- **`BehaviorUnit.trigger_type`**：5 个正交触发语义：`user_action | form_submit | query_filter | auto_load | ui_event`（无控件形态枚举，无 `other_*` 兜底项）。
- **`BehaviorUnit.covered_ui_labels`**：当 S1a 将共享同一后端接口的多个 UI 触发器（如新增/编辑、单条/批量）合并为同一 `BehaviorUnit` 时，显式列出全部覆盖文案，与 S3 `G2` 精确对齐，杜绝死锁。
- **`SharedContextAtom.code_key`**：通用标识/编码字段（覆盖状态码、字典码、权限码、API 字段名等），替代狭义的字典编码字段。

### 2. 跨批次 / 跨层 `NEW_CTX_xx` 命名空间隔离
- S1b 各并发批次产出的新上下文统一加前缀 `FE_B{batch_idx}_{cid}`，仅挂接到实际引用它的动作。
- `merge_frontend_and_backend_results` 合并前端与后端结果时，为双方冲突的局部 `NEW_CTX_xx` 分配不重叠临时 ID（如 `FE_...` / `BE_...`），并在 `assemble_ledger` 中统一去重重排为最终 `CTX_01..CTX_N`（按 `(name, code_key)` 与语义键归并）。

### 3. 统一无工具结构化调用原语（[`llm_utils.py`](llm_utils.py)）
- S1a、S1b、S1b 回流、S4 全部收口至唯一的 `run_toolless_structured_call`，统一处理：`response_schema` 网关降级、JSON 解析与 Pydantic 校验压缩自纠正、截断提示、以及可选语义校检器（如 S1a 接口/前端动作覆盖率检查、S1b 跨批 `action_id` 越界检查、S4 编号溯源与零遗漏检查）。

### 4. S3 `G1~G5` 门禁矩阵与回流路由（[`gate.py`](gate.py) / [`run_poc.py`](run_poc.py)）

| 门禁 | 规则码 | 级别 | 检查内容 | 触发动作 |
| :--- | :--- | :---: | :--- | :--- |
| **G1** | `INVALID_LINE_RANGE` / `ANCHOR_FILE_NOT_FOUND` / `ANCHOR_LINE_OUT_OF_BOUNDS` / `ANCHOR_LINE_UNOBSERVED` / `MISSING_VALID_EVIDENCE` | `ERROR` | 锚点文件存在、行号不越界，且落在对应动作实际观察区间内（按动作隔离 `observed_ranges_by_action`，支持双根及兄弟前端目录规范化） | 按规则层级路由至 S1b 或 S2 定向回流 |
| **G1** | `ANCHOR_SYMBOL_MISMATCH` | `WARNING` | 锚点行区间及所属外层方法未匹配声明符号 | 告警记录，不阻断 |
| **G2** | `UNCOVERED_FRONTEND_ACTION` / `UNASSIGNED_API` | `ERROR` | `FactIndex` 前端交互动作未覆盖到 `ui_label`/`covered_ui_labels`，或后端接口未归属任何 `BehaviorUnit` | 规划期缺口（记录 `patch_targets`，不在 S2 回流） |
| **G2** | `WRITE_ACTION_NO_RULE` | `ERROR` | 写操作动作没有任何规则 | 路由至 S2（或纯前端至 S1b）补读 |
| **G3** | `INCOMPLETE_RULE_FIELD` / `RULE_NO_ACTION` / `DANGLING_ACTION_REF` / `DANGLING_CTX_REF` | `ERROR` | 规则三段（条件/约束/结果）占位符或空值、未绑定动作、悬空动作或上下文引用 | 按规则层级路由回流 |
| **G3** | `COMPOSITE_RULE_TOO_LONG` | `WARNING` | 规则三段总长超 `300` 字符 | 建议拆分告警 |
| **G4** | `DUPLICATE_RULE_ID` | `ERROR` | 重复 `rule_id` | 路由回流 |
| **G4** | `POTENTIAL_DUPLICATE_RULE` | `WARNING` | 同动作/类别/分支下完整归一化条件相同，或锚点重叠且结果相同 | 建议合并告警 |
| **G5** | `ZERO_NEGATIVE_BRANCHES` | `WARNING` | 页面存在写操作但异常/拦截分支规则数为 0 | 漏读校验提醒 |

### 5. KV Prefix Cache 布局与并发策略
- S1b 严格将不可变全页前端源码（`prefix_bundle.prefix_text`）置于 `user_prompt` 最前，每批变化的 `target_items` 置底，使支持结构化输出前缀缓存的模型可直接命中。
- S1b 保持多批并发执行（`--workers`），**不串行化 Batch 1 预热**：实测在 `tools=False, schema=True` 路径下解码耗时占主导，串行化 Batch 1 会确定性拖慢墙钟耗时。

---

## 五、运行命令与环境要求

### 1. 离线测试与架构守卫
> 注意：请使用 `python -m pytest`（直接调用全局 `pytest` 在部分 Windows 环境下可能遗漏工作目录导致找不到 `case_builder`）。

```bash
# 运行 poc_ledger 全量单元测试与架构净度守卫
python -m pytest poc_ledger/tests/test_poc_ledger.py -v

# 如同步修改了 case_builder 公开接口，需一并回归
python -m pytest case_builder/tests -q
```

### 2. LLM 鉴权与日志参数
`poc_ledger` 不内置任何默认网关地址或模型名，执行含 LLM 的子命令前必须显式配置：
- 环境变量 `CODEGRAPH_LLM_API_KEY`（或 `--api-key`，切勿写入源码/文档/日志）
- 显式传入 `--base-url <OpenAI兼容网关>` 与 `--model <模型名>`
- 日志级别默认为 `INFO`（实时输出 `[S1a]`/`[S1b FE]`/`[S2 BE]`/`[S3 R1/R2]`/`[S4 LLM]` 与 `[LLM]` 遥测行），支持 `-v/--verbose`（DEBUG）与 `-q/--quiet`（仅告警/错误）。

### 3. 端到端批量运行（推荐）
```powershell
# PowerShell 示例：运行并同时落盘完整过程日志 run.log
$env:CODEGRAPH_LLM_API_KEY = "<your-api-key>"
New-Item -ItemType Directory -Force poc_cand_run | Out-Null
python -u -m poc_ledger.run_poc batch-run `
  --repo-root "<项目根路径>" `
  --client-dir "<前端根路径>" `
  --entry "<可选页面关键字，留空跑全仓>" `
  --out poc_cand_run `
  --base-url "<OpenAI兼容网关URL>" `
  --model "<模型名>" `
  --resume 2>&1 | Tee-Object -FilePath poc_cand_run\run.log
```

### 4. 分阶段单页调试（S0 → S4）
```bash
# S0: 导出轻量事实索引（自动按需运行 codegraph init，可加 --no-auto-index 关闭）
python -m poc_ledger.run_poc s0-index \
  --repo-root "<项目根路径>" \
  --client-dir "<前端根路径>" \
  --entry "<页面关键字>" \
  --out poc_out

# S1: 动作拆解 + 前端共享前缀规则提取
python -m poc_ledger.run_poc s1-decompose \
  --dir poc_out/<entry_id> \
  --repo-root "<项目根路径>" \
  --client-dir "<前端根路径>" \
  --base-url "<URL>" --model "<模型名>"

# S2: 纯后端按需渐进取证（支持 --action ACT_01 / --filter 聚焦单动作）
python -m poc_ledger.run_poc s2-pull \
  --dir poc_out/<entry_id> \
  --repo-root "<项目根路径>" \
  --client-dir "<前端根路径>" \
  --base-url "<URL>" --model "<模型名>"

# S3: G1~G5 确定性门禁 + 最多 1 轮分层定向回流
python -m poc_ledger.run_poc s3-gate \
  --dir poc_out/<entry_id> \
  --repo-root "<项目根路径>" \
  --client-dir "<前端根路径>" \
  --reflow \
  --base-url "<URL>" --model "<模型名>"

# S4: 双视图投射（--llm 开启有界 Map-Reduce 投射，默认仅 0-LLM 审计视图）
python -m poc_ledger.run_poc s4-project \
  --dir poc_out/<entry_id> \
  --llm \
  --base-url "<URL>" --model "<模型名>"
```

---

## 六、硬性止损与机械守卫

1. **回流有界**：`S3 → S1b/S2` 分层定向补读最多执行 **1 轮**，防止无限重试。
2. **取证预算受控**：写操作默认最多 `8` 轮工具调用、读操作最多 `4` 轮，单动作软字符阈值 `16,000`（仅裁剪后续超大工具输出，绝不截断已登记 `SourceLedger` 的 `read_code_lines`）；全页前端前缀上限 `200,000` 字符。
3. **S4 分块有界**：默认 `max_rules_per_chunk = 35`，按 `module_group` 切分且支持单动作超限自动分片，严格门禁 `srs_rule_accountability == 1.0`、`test_rule_accountability == 1.0`、`test_action_coverage == 1.0`。
4. **源码级机械守卫（[`tests/test_poc_ledger.py`](tests/test_poc_ledger.py)）**：自动拦截通用逻辑/CLI/Schema 中的特定框架与样本硬编码词、禁止访问 `case_builder` 私有属性或运行时替换工具 handler，确保改动不引入隐性耦合。
