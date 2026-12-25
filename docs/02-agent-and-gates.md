# 三段式实证引擎与只读双层门禁 (`v4.0`)

本文档阐述 `case_builder/agent/`、`case_builder/llm/` 与 `case_builder/store/` 在 `v4.0` 架构重构后的 0-LLM 物理任务规划、按 Task 独享 24K 渲染、只读 `VerificationGate`（含未读按钮行解锁）与后置弹性测试用例合成机制。

---

## 一、平铺编排与三段式执行流（`FeatureRunner`）

每个预编译 `v2` 业务入口由 L1 薄编排 `FeatureRunner.run()`（`agent/runner.py`，零自我递归、零失败回退单轨）平铺驱动：

```text
ClientEntry (version=2, sections[])
  │
  ▼ ① Context (ContextBuilder.extract_page_facts · 0-LLM)
PageFacts (route_index R01..Rnn, action_index A01..Ann, 不提前截断前端)
  │
  ▼ ② Plan (ExecutionPlanner.plan · 0-LLM 100% 确定性)
ExecutionPlan ──[轻页 ≤6路由 & ≤22k: K=1]──┐
              └──[重页 sections[] 物理调度: K>1]──┤
                                                 ▼ ③ Execute (UnitProjector + SrsSynthesizer)
                                    UnitScope (每 Task 独享 24K 前端 + 18K~32K 后端)
                                      └──▶ AgentLoop (EXPLORE -> DRAFT/PATCH)
                                              ▲              │
                                              │ (驳回反馈)     ▼
                                              └── VerificationGate.evaluate_srs()
                                                   (Tier-1 Critic + 未读按钮解锁 + Tier-2 盲审)
                                                             │
                                                 ▼ ④ Reduce (AssetMerger.merge_and_hydrate)
                                    [K=1: 跳过合并 + 附录水合 + 透传 messages]
                                    [K>1: 0-LLM BR重排 + 静态表去重 + 附录水合 + O(1)按钮守恒]
                                                             │
                                                 ▼ (mode == "full" & critic.passed)
                                                 ⑤ Stage 2 (TestCaseSynthesizer.run)
                                    [K=1 <=140k: 续接 KV-Cache 前缀 (98%+) | K>1: 弹性分批并行]
                                    ──▶ VerificationGate.evaluate_cases()
                                                             │
                                                 ▼ ⑥ Store (AssetRepository)
                                        features/*.md,.json | drafts/*.json
```

### 1. ② 0-LLM 物理任务规划器（`agent/planner.py`）
彻底移除 `IModelProvider`、`PageBehaviorPlan`、`reconcile_plan`、`should_decompose` 与 S0 Markdown 拼装，仅保留 2 个物理上限（`max_routes_per_unit = 6`、`max_unit_exec_chars = 22_000`）驱动 3 条确定性规则：
1. **整页轻 → `K=1`**：全页合并 `len(routes) <= 6` 且 `dedup_exec_chars <= 22_000` 时直接返回单任务 `ExecutionPlan(is_progressive=False)`，零线程池开销并保留 Stage-2 **98%+ KV-Cache**；
2. **逐区块 1:1 映射**：逐个检查 `entry.sections[]`，满足 `≤ 6` 且 `≤ 22,000` 时直接映射为 `1 section = 1 Task`；0 路由但含活跃必覆按钮的纯 UI 区块独立产出纯 UI Task；
3. **单区块内部物理拆分**：仅对超限的单个区块按 **Controller → 去除公共前缀后的静态路径子段 → CodeGraph 节点去重最小增量装箱** 递归拆分（单路由自身 `> 22k` 独占 1 任务防死循环）；所有子任务整套保留 `section.files`，绑定 `api_ref` 的按钮跟路由走，无 `api_ref` 通用按钮全部归第 1 个主子任务（`is_primary_subtask=True`），其余从子任务（`is_primary_subtask=False`）通过 Prompt 边界声明聚焦后端接口与业务规则。

### 2. ③ 按 Task 独享 24K 前端渲染与单单元 SRS 合成（`context/progressive.py` + `agent/stage1.py`）
* **按 Task 独享 24K 预算**：`UnitProjector.project_unit()` 直接从 `client_index` 读取当前 Task 所需的 `frontend_files`（所属 `section.files` ∪ 必检按钮 `source_file`），独占完整的 24,000 字符公平预算，消除加载期整页提前截断。
* **自适应探索预算与单元内按钮闭环**：`SrsSynthesizer` 按结构化缺口计数（`unread_index_count` / `truncated_snippet_count`）分配探索轮次；首稿已有 `business_rules` 时走 `FeaturePatchOutput` 局部补丁，缺失按钮在单元内即时闭环修复。
* **单单元异常隔离**：`K>1` 并行单元中任一单元发生非网关异常时，仅隔离重试 1 次（`direct_only=True`）；仍失败则标 `UNIT_EXECUTION_FAILED` 并保留其余健康单元产出直落 `drafts/`。

### 3. ④ 确定性归约与 ⑤ 后置弹性测试用例（`agent/merger.py` + `agent/stage2.py`）
* **`K=1` 快路径**：`AssetMerger.merge_and_hydrate()` 跳过多单元合并、水合附录并原样透传 `messages`，Stage 2 在 `<= 140,000` 字符内直接续接前缀复用 KV-Cache。
* **`K>1` 零 LLM 归约**：全局重排 `BR_001..BR_nnn`、静态物理表锚定并查集去重、O(1) 整页按钮守恒断言，通过后按单元并发合成弹性测试用例（`compute_case_budget`）并全局重排 `TC_001..TC_nnn`。

---

## 二、统一源码账本（`SourceLedger`）与 CodeGraph B 面工具集

`case_builder/agent/ledger.py` 是单 Task 调查期间唯一的源码可见性真源：
1. **精确行区间登记（`SourceLedger.from_unit_scope`）**：仅登记当前 Task 的 `source_blocks` 与已内联后端切片 `[start_line, end_line]`；工具调用期间由 `LocalCodeGraphToolkit` 实时登记读取区间。
2. **4 个只读工具（`case_builder/agent/tools.py`）**：`codegraph_explore`、`read_code_lines`（单次上限 200 行）、`search_code`（单文件上限 3 条/全局 20 条）、`outline_file`（只读预览不污染账本）。

---

## 三、只读双层实证裁判（`VerificationGate` + `critic.py` + `verifier.py`）

`case_builder/agent/gate.py` 封装严格只读的 `VerificationGate`（绝不原地修改 `asset`）：
* **`evaluate_srs(...)`**：依次执行 Tier-1 确定性门禁（`CRITIC_GATE_VERSION = "5"`）与 Tier-2 零历史语义盲审：
  * **未读 `MISSING_UI_BUTTON` 自动解锁工具**：当 Tier-1 报 `MISSING_UI_BUTTON` 时，检查缺失 `local` 按钮的 `(source_file, source_line)` 是否已覆盖在 `SourceLedger` 已读区间内；若存在未读按钮行，置 `has_code_gap = True` 自动开放 `allow_tools = True`，允许 Agent 定向 `read_code_lines` 补读（彻底消除深行按钮被 `allow_tools=False` 锁死的僵局）；若已读过则保持 `allow_tools = False` 走紧凑补丁。
  * **语义矛盾源码回灌**：Tier-2 发现直接冲突时直接附带盲审抽取的磁盘原文片段回灌模型做局部修正，无需重复调工具。
* **`evaluate_cases(...)`**：专用于 Stage 2 测试用例门禁（拦截 `PSEUDO_UI_INPUT`、`INVALID_RULE_REF` 等）。

---

## 四、交付隔离与内容寻址断点续跑

* **交付隔离闸门（`store/repository.py`）**：`AssetRepository.persist_incremental()` 仅允许 `critic_passed == True` 的资产写入 `features/<name>.md` 与 `.json`；未通过资产写入 `drafts/<sha256(key)>.json` 并撤回历史已发布的同入口正式文件。
* **内容寻址 `--resume`（`pipeline.py`）**：跳过已交付入口需同时满足 `critic_passed is True`、`critic_gate_version == "5"`、目标交付物非空、`profile_hash`（含 `.casebuilder/entries[.json]` 指纹）一致且 `evidence_hashes` 中全部已观察源码文件未变化。
