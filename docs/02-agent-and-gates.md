# 6 阶段实证智能体与只读双层门禁 (`v3.1`)

本文档阐述 `case_builder/agent/`、`case_builder/llm/` 与 `case_builder/store/` 在 Step 2 重构后的运行期状态机、只读 `VerificationGate`、源码观察账本、S1 强 ID 绑定与后置弹性测试用例合成机制。

---

## 一、平铺编排与 6 阶段执行流（`FeatureRunner`）

每个业务入口由 L1 薄编排 `FeatureRunner.run()`（`agent/runner.py`，<= 220 行，零自我递归、零失败回退单轨）平铺驱动：

```text
ClientEntry
  │
  ▼ ① Context (ContextBuilder.extract_page_facts)
PageFacts (route_index R01..Rnn, action_index A01..Ann)
  │
  ▼ ② Plan (ExecutionPlanner.plan)
ExecutionPlan ──[U=1 常规页: 0 LLM]──┐
              └──[U=K 巨页: S1 R+A]──┤
                                     ▼ ③ Stage 1 (SrsSynthesizer.synthesize_unit)
                        UnitScope ──▶ AgentLoop (EXPLORE -> DRAFT/PATCH)
                                          ▲              │
                                          │ (驳回反馈)     ▼
                                          └── VerificationGate.evaluate_srs()
                                               (Tier-1 Critic + Tier-2 盲审)
                                                         │
                                     ▼ ④ Reduce (AssetMerger.merge_and_hydrate)
                        [U=1: 跳过合并+附录水合+透传 messages]
                        [U>1: 0-LLM BR重排 + 静态表去重 + 附录水合 + O(1)按钮守恒]
                                     │
                                     ▼ (mode == "full" & critic.passed)
                                     ⑤ Stage 2 (TestCaseSynthesizer.run)
                        [U=1 <=140k: 续接 KV-Cache 前缀 | >140k/U>1: 弹性分批并行]
                        ──▶ VerificationGate.evaluate_cases()
                                     │
                                     ▼ ⑥ Store (AssetRepository)
                            features/*.md,.json | drafts/*.json
```

### 1. 集中式提示词渲染与 KV-Cache 前缀保护
* **提示词唯一真源（`agent/prompts.py`）**：`PromptRenderer`（及函数 `render_stage1_user_prompt`、`render_stage2_prompt`、`serialize_srs_for_stage2`）集中持有 `USER_PROMPT_TEMPLATE` 与全部阶段模板；`context/` 严禁触碰提示词拼装。
* **协议严格互斥**：`UniversalOpenAICompatibleProvider._build_payload()` 严格保证单轮请求仅携带 `tools`（`EXPLORE`）或 `response_format: json_schema`（`DRAFT` / `PATCH` / `STAGE2` / `SEMANTIC`），绝不混发。
* **Append-Only 前缀**：`messages[0]`（系统提示）与 `messages[1]`（`PromptRenderer.render_stage1_user_prompt(scope)` + 命中的 `writer` 规则）全程字节不变；超出工具输出软预算（`max_history_tool_chars = 14,000`）仅截断新增工具结果（`soft_tool_output_chars = 1,800`），最大化命中 Prefix Cache。
* **结构化纠偏回灌**：Pydantic `ValidationError` 经 `schema.format_validation_error()` 折叠后按 `assistant`（`<= 2,400` 字符）+ `user` 严格交替压入对话。

### 2. ② `ExecutionPlanner`：0-LLM 快路径与 `R+A` 强 ID 互斥绑定（`agent/planner.py`）
* **80% 常规页快路径**：不满足 `ProgressivePolicy` 阈值时直接返回 `ExecutionPlan(is_progressive=False, units=[U1])`，零规划 LLM 调用。
* **巨页 S1 拆解与确定性校准（`reconcile_plan`）**：
  * S1 提示词要求对 S0 索引中的路由编号 `R01..Rnn` 与必覆按钮编号 `A01..Ann` 做 100% 互斥分配，落盘通过显式回调 `on_progressive_plan(fact_index, plan)` 交由 `PipelineOrchestrator` 写入 `progressive_index/`。
  * `reconcile_plan` 彻底删除中文拆句与 2-gram 打分，纯结构化保证：
    1. `route_ids` 100% 互斥全覆盖（漏分按 `(same_controller, common_prefix_len, -unit_load)` 归位）；
    2. 超 `max_units` 合并与超 `max_routes_per_unit` 拆分时，按 `api_ref` 匹配与负载均衡同步拆分 `action_ids`；
    3. 所有必覆 `action_ids` 100% 互斥全覆盖（S1 漏分按 `api_ref` → `source_file` → 最小负载 3 步确定性兜底）。

### 3. ③ `SrsSynthesizer`：单单元 SRS 合成与按钮闭环（`agent/stage1.py`）
* **自适应探索预算**（`max_steps` 默认 `5`）：
  * `HIGH` 级静态盲区：`max_steps - 1` 轮且强制首轮调工具（`require_initial_tool=True`）；
  * `UnitScope.unread_index_count + truncated_snippet_count >= 2`：`clamp_budget(..., hard_cap=max_steps - 1, policy_cap=4, floor=2)`；
  * `MEDIUM` 级未命中后端或存在源码截断：`min(max_steps - 1, 2)` 轮；
  * 切片完整：跳过工具轮直出 `DRAFT`，保留 `min(max_steps - 1, 1)` 轮供驳回后按需补查。
* **增量补丁与单元内按钮闭环**：
  * 首稿已有 `business_rules` 时自动切换 `FeaturePatchOutput` 紧凑补丁（已移除 S4 按钮特判分支）；证据缺口与语义矛盾重试配额分离。
  * 在 `is_unit_scope=True` 时，Tier-1 `verify_asset()` 直接核验 `scope.assigned_action_specs` 全部出现在本单元 `sub_use_cases[].buttons` 中，缺漏在单元内 `AgentLoop` Patch 循环即时闭环修复。
* **单单元异常快速失败隔离（`FeatureRunner._run_stage1_units`）**：
  * `U>1` 并行单元中任一单元发生非网关异常时，仅对该单元隔离重试 1 次（`direct_only=True`）；若仍失败，直接标记 `UNIT_EXECUTION_FAILED` 并保留其余健康单元产出进入 Reduce 后落 `drafts/`，**彻底废弃“整页回退单轨重跑”的反模式**。

### 4. ④ `AssetMerger.merge_and_hydrate`：确定性归约与 O(1) 守恒（`agent/merger.py`）
* **`U=1` 快路径**：跳过多单元合并，在 `critic.passed` 时执行 `hydrate_appendix()`（权限、接口实证标记、静态物理表补齐），原样透传 Stage-1 `messages` 供 Stage 2 命中 KV-Cache。
* **`U>1` 零 LLM 归约**：
  * 全字段递归重排 `BR_001..BR_nnn`，重映射 `semantic_verdicts` 与 `rule_lint`；
  * 以 `facts.backend_slices` 静态提取物理表为锚点执行并查集去重（通用前缀 `t`/`tb`/`tbl`/`sys` + `entity_name` 精确归并）；
  * 汇总对称的 `critic_history`、`rule_lint` 与 `observed_files`；
  * 执行 O(1) 整页 `check_missing_ui_buttons()` 按钮守恒断言（已彻底删除旧 S4 按钮自愈旁路），通过后执行 `hydrate_appendix()`。

### 5. ⑤ `TestCaseSynthesizer`：后置弹性测试用例合成（`agent/stage2.py`）
* 仅在 `mode == "full"` 且全页 SRS 通过 Stage-4 Reduce 门禁（`critic.passed == True`）后启动，确保 `U>1` 用例直接绑定全局定稿的 `BR_xxx` 编号。
* **统一弹性配额（`compute_case_budget`）**：废除写死 `6~12` 上限，按子用例数、活跃按钮数、业务规则数与写接口数动态计算 `(floor_min, elastic_max)`（常规页约 `3~12`，复杂页平滑扩展至 `16~28`）。
* **执行策略**：
  * `U=1` 且 `shared_messages` 总字符 `<= 140,000`：直接续接 `shared_messages` 复用 KV-Cache；
  * `U=1` 且超 `140,000`：走 `serialize_srs_for_stage2()` 完整保留 `buttons` / `form_fields` / `api_contracts` 独立生成（记录 `stage2_shared_prefix = False`）；
  * `U>1`：基于全局定稿 `srs_asset` 与各单元映射后的全局 `BR_xxx`，按单元线程池并发生成用例并统一重排 `TC_001..TC_nnn`；
  * 全部批次经 `VerificationGate.evaluate_cases()` 校验（拦截 `PSEUDO_UI_INPUT`、`INVALID_RULE_REF` 等），支持 1 次自动纠偏与思考模型截断降级（`reasoning_effort="none"`）。

---

## 二、统一源码账本（`SourceLedger`）与只读工具集

`case_builder/agent/ledger.py` 是单页/单单元调查期间唯一的源码可见性真源：

1. **精确行区间登记（`SourceLedger.from_unit_scope`）**：基于 `UnitScope` 初始化，仅登记 `ui_rules.source_blocks`、已内联后端切片 `[start_line, end_line]` 与前端入口/API 文件；工具调用期间由 `LocalCodeGraphToolkit` 实时登记读取区间。
2. **安全路径解析与注解上溯**：`safe_resolve()` 将路径限制在 `(client_root, project_root)` 沙箱内；`extract_excerpt(expand_enclosing=True)` 借助 `GraphStore.find_enclosing_node()` 回溯最多 6 行紧邻注解；`is_range_observed(tolerance=2)` 允许跨 `1..12` 行纯空行/注释/注解桥接。
3. **4 个只读工具（`case_builder/agent/tools.py`）**：`codegraph_explore`、`read_code_lines`（单次上限 200 行）、`search_code`（单文件上限 3 条/全局 20 条）、`outline_file`（只读预览不污染账本）。

---

## 三、只读双层实证裁判（`VerificationGate` + `critic.py` + `verifier.py`）

`case_builder/agent/gate.py` 封装严格只读的 `VerificationGate`（绝不原地修改 `asset` 字段；`verification_tier` 由纯函数 `compute_verification_tiers()` 计算、`apply_verification_tiers()` 由调用方 `stage1.py` 写回）：

* **`evaluate_srs(...)`**：依次执行 Tier-1 确定性校验与 Tier-2 零历史语义盲审，根据 `CODE_DISCOVERY_CODES` 判定驳回后是否开放工具探索（`allow_tools`），在证据矛盾时向模型回灌盲审抽取的源码原文片段。
* **`evaluate_cases(...)`**：专用于 Stage 2 测试用例门禁（`verify_asset(..., require_test_cases=True)`）。

### Tier-1 确定性门禁（`CRITIC_GATE_VERSION = "5"`）

| 发现码 | 级别 | 触发条件 |
| :--- | :---: | :--- |
| `EMPTY_CORE` / `EMPTY_RULES` / `EMPTY_CASES` | `ISSUE` | 子用例与规则均为空、业务规则为空，或 `full` 模式下测试用例为空。 |
| `UNOBSERVED_ANCHOR` / `ANCHOR_LINE_OUT_OF_RANGE` / `ANCHOR_LINE_UNOBSERVED` / `ANCHOR_SYMBOL_NOT_FOUND` | `ISSUE` | `code_anchor` 引用文件未观察、行号越界/倒置、行区间未被切片或工具覆盖、或指定 `(symbol)` 不存在于目标区间。 |
| `HIGH_ANOMALY_ALL_INFERRED` | `ISSUE` | 存在 `HIGH` 级静态盲区但全部规则均为 `【契约推演】`，强制先调工具取证。 |
| `FORGED_EXTERNAL_BACKEND_ANCHOR` | `ISSUE` | 外部未命中后端接口的 `BACKEND_SERVICE` 规则伪造了本地后端行号锚点。 |
| `PSEUDO_UI_INPUT` / `INVALID_RULE_REF` | `ISSUE` | Stage 2 用例将内部 UI 状态变量当作用户输入，或 `related_rules` 引用了不存在的 `BR_xxx`。 |
| `INVALID_STEP_RULE_REF` / `EMPTY_SUB_USE_CASE_FIELD` | `ISSUE` | `flow_steps[].business_rule` 引用不存在的 `BR_xxx`，或子用例关键语义字段为无效占位符。 |
| `COMMENTED_BUTTON_LISTED` | `ISSUE` | `sub_use_cases[].buttons` 列入了源码中已被注释隐藏的不可达按钮。 |
| `MISSING_UI_BUTTON` | `ISSUE` | 整页模式下遗漏全页必覆活跃按钮，或单单元模式下（`is_unit_scope=True`）遗漏 `scope.assigned_action_specs` 分配的必覆按钮。 |
| `UNIT_EXECUTION_FAILED` | `ISSUE` | 并行渐进单元经 1 次 `direct_only=True` 隔离重试后仍异常失败。 |
| `UNVERIFIED_UI_BUTTON` / `UNRESOLVED_DICT_ENUM_HINT` / `UNVERIFIED_ACTOR` / `MISSING_WRITE_ENDPOINT` | `WARNING` | 按钮未命中静态清单、未解析字典猜测枚举、参与者反向语料未命中、或写操作接口未列入 `api_contracts`。 |

配套 `run_rule_lint()` 提供 3 条语言无关静态提示（`RULE_LINT_GLOBAL_CLAIM`、`RULE_LINT_COMPOUND_SINGLE_ANCHOR`、`RULE_LINT_MISSING_CONST_DEF`）。

### Tier-2 零历史语义盲审（`SemanticEvidenceVerifier`）
* 零对话历史、`temperature=0.0`，按 `MAX_BATCH_RULES = 10` / `MAX_BATCH_CHARS = 18,000` 装箱并通过 `ThreadPoolExecutor(max_workers=4)` 并发审计。
* 通过 `SourceLedger.compute_unobserved_spans()` 标注逐文件未观察区间，严格区分直接冲突（`CONTRADICTED`）与信息不足（`UNVERIFIABLE`）；首批次同步核验 `SRS_BODY` 正文一致性；局部 Patch 后复用未变更规则的 `SUPPORTED` 裁决；单批截断时先降级 `reasoning_effort="none"`，再拆纯规则批/纯正文批并递归二分防漏判。

---

## 四、交付隔离与内容寻址断点续跑

* **交付隔离闸门（`store/repository.py`）**：`AssetRepository.persist_incremental()` 仅允许 `critic_passed == True` 的资产写入 `features/<name>.md` 与 `.json`；未通过资产写入 `drafts/<sha256(key)>.json` 并自动撤回历史已发布的同入口正式文件。
* **内容寻址 `--resume`（`pipeline.py`）**：跳过已交付入口需同时满足 `critic_passed is True`、`critic_gate_version == "5"`、目标交付物非空、`profile_hash` 一致且 `evidence_hashes` 中全部已观察源码文件 SHA256[:12] 未变化。
