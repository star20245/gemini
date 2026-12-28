# 实证抽取、Fact IR 与双层守恒门禁 (`v5.0`)

本文档阐述 `case_builder/planner.py`、`context_loader.py`、`scheduler.py` 与 `agent/` 在 `v5.0` 中的 0-Read 规划、懒加载切片、Fact IR 结构化中间层、并行双渲染与双层只读门禁机制。

---

## 一、扁平 4 阶段 Task DAG 与单层全局调度

每个 `Feature` 由 `TaskPlanner` 生成扁平 `FeatureDagPlan`，交由单层全局 `TaskScheduler`（`scheduler.py`）全仓混合并发调度：

```text
ManifestFeature (version=3, business-atomic scopes[])
  │
  ▼ ① Plan（0-LLM / 0-Read · TaskPlanner）
    4级符号种子 + 兄弟边界截断 + First-Fit 合箱 + 正交模型上下限
    ──▶ FeatureDagPlan (analyze_tasks[1..K] → reduce_task → render_srs_task || testcase_tasks[1..M])
  │
  ▼ ② AnalyzeTask[]（仅缓存未命中触发 · TaskContextLoader + run_analyze）
    懒加载私有前端 + BFS 共享服务优先后端切片
    ──▶ AgentLoop (FACT_EXTRACT_SYSTEM_PROMPT -> FactDraftOutput / FactPatchOutput)
          ▲                     │
          │ (驳回反馈/未读解锁)   ▼
          └── VerificationGate.evaluate_fact_ir() [v6]
               (Tier-1 verify_fact_ir + 未读按钮解锁 + Tier-2 零历史语义盲审)
  │
  ▼ ③ ReduceTask（0-LLM · reduce_feature + persist_fact_ir）
    BR_001..BR_nnn 全局重排 + 静态表去重 + 按钮守恒 + 校验 warm_br_aligned
    ──▶ 落盘 {output_dir}/ir/{feature_id}.fact.json (FeatureFactIR v1.0)
  │
  ├──▶ ④a RenderSrsTask（run_render_srs · 只读 Fact IR，绝不读源码）
  │         └─ build_render_srs_system_prompt ──▶ SrsRenderOutput
  │               ▲                 │
  │               │ (repair_turns)  ▼
  │               └── verify_rendered_srs()（5 项 0-LLM 守恒门禁）
  │
  └──▶ ④b TestCaseTask[]（run_testcase · 与 RenderSrsTask 并行；--mode full 触发）
            └─ [K=1 且 warm_br_aligned=True: 复用 warm_messages 98%+ KV-Cache]
               [K>1: 弹性分批并行] ──▶ VerificationGate.evaluate_cases()
  │
  ▼ ⑤ Assemble & Store（0-LLM · assemble_final_feature_asset + AssetRepository）
    将 Fact IR（权威附录/规则/契约/表结构）+ SrsRenderOutput（正文/流程）+ TestCase 零篡改拼装
    ──▶ PASS: features/{id}.md,.json | FAIL: drafts/{hash}.json（撤回旧版）
```

---

## 二、0-Read 规划与懒加载上下文（`planner.py` + `context_loader.py`）

### 1. CodeGraph 4 级种子与兄弟边界截断（`workspace/graph_store.py`）
* **4 级种子优先级**：显式 `scope.symbols[]`（P0）→ 按钮派生局部 `handler`（P1）→ `files[].lines` 行区间节点（P2）→ 独占整文件节点（P3），避免多原子共享大文件时整文件扇出无关后端接口。
* **兄弟边界截断**：沿前端 `calls` 追踪跨层边时，一旦命中同页面其他兄弟 `Scope` 声明的专属入口符号即停止向下扩散，防止不同业务原子串台。

### 2. First-Fit 业务原子合箱（`planner.py`）
* **轻页 `K=1` 快路径**：整页合并估算未超 `max_frontend_tokens` / `max_backend_tokens` / `max_routes_per_task` 时合为单个 `AnalyzeTask`，保留 Stage-2 KV-Cache 前缀复用。
* **重页 First-Fit 合箱**：多个业务原子按“共享后端路由重叠度 > 共享前端文件”贪心装箱，尽量减少跨箱重复拉取同一份源码；单 `Scope` 自身超限时再按 Controller → 静态路径前缀 → CodeGraph 增量做兜底二分。

### 3. 懒加载与 BFS 共享服务优先切片（`context_loader.py`）
* `Plan` 与 `audit` 阶段 **0 源码全文读盘**；仅对缓存未命中的 `AnalyzeTask` 触发 `TaskContextLoader.load()`。
* 后端调用树按 **BFS 广度优先 + 共享 Service 优先配额** 分配 `max_backend_tokens`，保证跨多条路由复用的核心服务逻辑优先完整入屏；当存在截断或未读节点时置 `has_gaps = True`，按需开放 `AgentLoop` 只读探索轮次。

---

## 三、Fact IR 中间层与并行双渲染（`executors.py` + `critic.py`）

### 1. Stage-1 纯事实抽取（`FactDraftOutput` → `FeatureFactIR`）
* `FACT_EXTRACT_SYSTEM_PROMPT` 要求模型只输出结构化业务事实（`fact_scopes`、`business_rules`、`api_contracts`、`table_schemas`、`data_fields`、`access_control`），**不再要求 Stage-1 同时写长篇自然语言 SRS 叙述或 Mermaid 流程图**，显著降低单次输出膨胀与截断风险。
* `ReduceTask` 0-LLM 归约后落盘标准中间层 `ir/{feature_id}.fact.json`（含 `schema_version="1.0"`、`source_task_ids`、`business_rules`、`api_contracts`、`table_schemas`、`fact_scopes` 等），可供下游 SRS 渲染、测试用例生成或未来其他文档形态独立消费。

### 2. `RenderSrsTask` 与 5 项 0-LLM 守恒门禁（`verify_rendered_srs`）
`run_render_srs` **只接收 `FeatureFactIR` 摘要，绝不输入原始代码**，并按 `repair_turns` 支持定向自愈。`critic.py` 对 `SrsRenderOutput` 执行 5 项确定性 0-LLM 守恒检查：
1. **代码与内部术语零泄漏**：拦截函数/文件名/路径/SQL/技术栈标识符及内部工程术语（如 `Scope`、`Fact IR`、`Task`、`CodeGraph`）；
2. **按钮全集守恒**：Fact IR 中全部活跃必覆按钮必须在渲染后的子用例按钮清单中 100% 出现；
3. **规则引用合法且达标**：正文中引用的每个 `BR_xxx` 均须存在于 `FeatureFactIR.business_rules`（严禁幻觉编号），且正文 `BR_xxx` 引用覆盖率不低于阈值；
4. **子用例结构完整**：`summary` 非空、每个子用例具备合法 `scene_type` / `actors` / `post_condition` / `flow_steps`；
5. **流程图守恒（开启 `--include-flowchart` 时）**：校验 Mermaid 语法合法且无代码符号泄漏。

### 3. `TestCaseTask[]` 并行执行与 `warm_br_aligned` 守卫
* `TaskScheduler` 在 `ReduceTask` 通过后**同时派发** `RenderSrsTask` 与 `TestCaseTask[]`。
* 对于 `K=1` 轻页，`reduce_feature` 校验 `BR_xxx` 编号在归约前后是否完全一致（`warm_br_aligned`）；仅在完全对齐且前缀在 `stage2_prefix_cache_tokens` 内时透传 `warm_messages`，既复用 **98%+ KV-Cache** 又杜绝编号错位。
* `assemble_final_feature_asset` 为纯 0-LLM 拼装：权威附录（规则表、接口契约、物理表结构、权限、字典）直接取自不可变的 `FeatureFactIR`，`RenderSrsTask` 无法篡改任何一条实证事实。

---

## 四、只读双层实证门禁（`VerificationGate` v6）与统一账本

* **`SourceLedger`（`agent/ledger.py`）与 4 个只读工具（`agent/tools.py`）**：精确登记已读前端片段、后端切片及 `codegraph_explore` / `read_code_lines` / `search_code` / `outline_file` 读取行区间。
* **Tier-1 确定性门禁（`verify_fact_ir`，`CRITIC_GATE_VERSION = "6"`）**：校验行号锚点真实性、必覆按钮闭环、未读 `MISSING_UI_BUTTON` 行自动解锁 `allow_tools = True`、未解析字典防臆造（`UNRESOLVED_DICT_ENUM_HINT`）、内部术语泄漏（`INTERNAL_JARGON_LEAK`）与占位符角色过滤。
* **Tier-2 零历史语义盲审（`agent/verifier.py`）**：独立无历史上下文逐条核验 `business_rules` 与 `fact_claims` 是否被磁盘真实源码支持；发现直接冲突时附带磁盘原文回灌局部修补。
* **正交轮数与 Token 硬熔断（`agent/loop.py`）**：使用 `explore_turns` / `repair_turns` / `format_retries` / `testcase_turns` 4 项正交旋钮 + 无进展早停 + 单 Task Token 硬熔断，取代旧版杂糅 `max_steps`。

---

## 五、Task 级原子续跑与交付隔离

* **Task 级内容寻址缓存（`.cache/tasks/{task_id}.{input_hash}.json`）**：`AnalyzeTask`、`RenderSrsTask`（`input_hash` 含 `include_flowchart`）与 `TestCaseTask` 均独立缓存；修改单个文件或开关流程图仅失效受影响 Task，未变更兄弟 Task 0-Token 秒跳过。
* **交付隔离闸门（`store/repository.py`）**：仅全链路门禁通过的资产写入 `features/{id}.md` & `.json` 与 `ir/{id}.fact.json`；任何环节失败均隔离至 `drafts/{hash}.json` 并自动撤回历史已发布文件。
