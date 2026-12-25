# 06. 第二步架构重构开发与跟踪计划（四层正交 × 六阶段流水线）

> **用途**：本文件是 `exp/v3-progressive-disclosure` 分支第二步架构重构的**唯一单一事实源（SSOT）开发与进度跟踪文档**。任何新开对话只需读取本文件与仓库根目录 [GEMINI.md](../GEMINI.md)，即可按里程碑顺序无缝接续推进，无需回溯历史对话。

---

## 一、基线与重构红线

### 1. 当前基线快照
- **上游基线**：`github/exp/v3-progressive-disclosure`（`bac7a62`）
- **已完成前置清理**：
  - [x] **Step 1（`e764867`）**：清净私有/遗留硬编码（`Qoder-`、`_dm`/`_kingbase`、`getSqlMapClientTemplate`、`$enum.load`、`defHttp`、`v-hasPermi`、`/prod-api` 等），修复 `field_config_files` 未内联 Bug，统一共享常量 SSOT，缓存 `compute_fact_clusters`，参数化 `AgentLoop` 截断提示词，补齐机械守卫。
  - [x] **Step 1.5（`ad9c31e`）**：移除框架默认配置里残留的 `custom.js`/`custom.ts`、`dicCode`/`dicCodes`、`.do`/`.action`；为 `fixture_legacy_extend` 补齐显式 `.casebuilder.yml`；`dict_code_arg_keys` 同步支持 `<template>` 属性扫描；全量单测 `133 passed` + 6 套黄金基准全 `PASS`。

### 2. 不可违背的工程红线
1. **零兼容垫片，一步到位切换**：禁止保留 `EntryContext` 别名、`FeatureInvestigator` 过渡壳、`_allow_decompose`/`_unit_scope`/`_case_budget`/`_retry_direct` 递归标志、旧方法包装器或任何 legacy fallback；所有调用点与测试一步改净。
2. **80% 常规页快路径零退化**：普通页走 `U=1` 单单元计划（0 额外规划 LLM），跳过多单元合并仅做附录水合，Stage 2 在前缀 `<= 140,000` 字符时继续复用 Stage 1 `Messages` 命中 KV-Cache。
3. **严格维持单向 Import DAG**：不破坏 `case_builder/tests/test_architecture_guards.py::test_strict_five_layer_import_dag` 的底向上导入约束，所有新增模块均纳入行数上限与架构守卫。
4. **每个里程碑独立可提交、独立过门禁**：每完成一个里程碑必须跑通全量 `pytest -q` 与 `python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression`，并立刻在本文件勾选进度与记录 commit hash。

---

## 二、目标架构蓝图（4 层纵向依赖 × 6 阶段横向流水线）

```text
L1 · 编排工作流层（只管“怎么跑”：并发 / 顺序推进 / 重试 / --resume；零业务与 Prompt）
   [AuditRunner 离线侧通道]     [PipelineOrchestrator] ──▶ [FeatureRunner (~130L)]
            │                                                        │
            ▼ (0-Token)                         flat orchestrate ① → ② → ③ → ④ → ⑤ → ⑥
L2 · 横向 6 阶段流水线（纯输入 → 纯输出，从左到右数据接力，阶段间 0 互相调用）
   [① Context] ──▶ [② Plan] ──▶ [③ Stage 1] ──▶ [④ Reduce] ──▶ [⑤ Stage 2] ──▶ [⑥ Store]
    PageFacts     ExecutionPlan   UnitSrsResult   MergedAsset    TestCase[]     features/drafts
        │              │               │                             │   │
        ▼              ▼               ▼                             ▼   ▼
L3 · 共享运行时能力底座（仅被 L2 向下调用，绝不向上回勾）
   [先验字典&规则]   [LLM 执行内核: PromptRenderer + AgentLoop + IModelProvider]
                          │  ▲ tools                              │ gate callback (T1+T2)
                          ▼  │                                    ▼
                     [运行期证据账本: SourceLedger + 4 Tools] ◀── [独立实证裁判: VerificationGate + Critic + Verifier]
        │                                │
        ▼                                ▼
L4 · 双向可插拔采集底座 & Layer 0 公共契约
   [前端 SPI: IClientAdapter]   [纯图谱底座: RepoIndex · Normalizer · GraphStore] ──▶ [后端 SPI: ISchemaExtractor]
   [Layer 0 零依赖公共契约: config.py · entities.py · languages.py · utils.py]
```

**核心不变量（为什么这套架构能删掉 450 行脆弱补丁）**：
- **按钮守恒源头闭环**：② `Plan` 在进入任何 Stage 1 之前，将整页所有必覆路由 `R` 与活跃按钮 `A` **100% 互斥分配**到各单元；③ `Stage 1` 每个单元都在自己的 `AgentLoop` + `VerificationGate` 内把自有按钮修到 `PASS`；因此数学上 $\bigcup A_i = A$，④ `Reduce` 只需 0-LLM 合并 + 附录水合 + O(1) 守恒断言，**整块 S4 按钮自愈旁路彻底失去存在理由**。
- **失败即止损隔离**：任一单元经隔离重试 2 次仍 `FAIL` 时直接经 ⑥ `Store` 落入 `drafts/`（保留精确失败单元与 `critic_history` 供 `--resume`），彻底废除“作废 K-1 个已成单元回退单轨撞 18k/16k 墙”的负收益路径。
- **上下文工程彻底纯化**：`context/` 只做静态事实提取、预算切片与强 ID 投影（产出不可变 `PageFacts` / `UnitScope`），零 Prompt 拼装、零 Git 进程调用、零 `FeatureAsset` 写回。

---

## 三、总进度跟踪表（Progress Tracker）

| 里程碑 | 目标范围 | 状态 | Commit | 核心验收门禁 |
| :--- | :--- | :---: | :---: | :--- |
| **M1** | Layer 0 契约收敛 + 后端 `ISchemaExtractor` SPI 抽离 | `[x]` | `ce691b1` | `GraphStore` 零 Java/MyBatis 正则；`BehaviorUnitPlan` 统一 `action_ids`；133+ 测 + 6 基准 PASS |
| **M2** | `context/` 纯化（`PageFacts` + `UnitScope`）& Prompt 收口 `prompts.py` | `[x]` | `3dbd5ae` | 删净 `EntryContext`（0 别名）；`context/` 零 Prompt / 零 Git / 零 `FeatureAsset` |
| **M3** | 独立实证门禁 `agent/gate.py` 抽离 | `[x]` | `c39fcdf` | 取代 `runner.py:536-625` 90 行闭包；`VerificationGate` 严格只读并有独立单测 |
| **M4** | ② `planner.py` 强绑定 `R+A` + ③ `stage1.py` + ④ `merger.py` 归约水合 | `[x]` | `f737534` | 删净 S4 按钮自愈、中文拆句与 2-gram 打分；`merger.py` 吸收附录水合 |
| **M5** | ⑤ `stage2.py` 后置弹性用例 + L1 `FeatureRunner` + `pipeline.py` 接线 | `[x]` | `M5` | 删净 `FeatureInvestigator` 与递归标志；`runner.py <= 200L`；`pipeline.py` 吸收 Git 过滤 |
| **M6** | 机械守卫收紧 + `docs/` 同步 + 全量验收 | `[ ]` | — | 新增防回流守卫全绿；`docs/01,02,05` 同步；全量 `pytest` + 6 黄金基准 PASS |

---

## 四、6 整块彻底删除清单（DELETE · 0 兼容垫片）

| # | 删除目标 | 现行源码锚点 | 取代机制 | 所属里程碑 |
| :---: | :--- | :--- | :--- | :---: |
| 1 | `investigate()` 自我递归、4 个 `_xxx` 开关与 `FeatureInvestigator` 类名 | `case_builder/agent/runner.py:387-696` | L1 平铺 `FeatureRunner`（~130L）+ `stage1.py` + `stage2.py` | M5 |
| 2 | 整块 S4 按钮自愈旁路（~150L） | `runner.py:222-315`、`merger.py:545-613`、`entities.py:362` | ② 互斥划分 `action_ids` + ③ 单元门禁内闭环 | M1 / M4 / M5 |
| 3 | 中文正则拆句、2-gram 按钮打分与 5 级按钮猜测回退链（~120L） | `planner.py:322-377, 402-468`、`progressive.py:441-475` | S1 Schema 显式强绑定 `action_ids` + 强 ID 投影 | M2 / M4 |
| 4 | `EntryContext` 22 字段混装巨类（不留类型别名） | `case_builder/context/models.py:44-74` | 不可变 `PageFacts` + `UnitScope`（纯数据，无 Prompt/服务句柄） | M2 |
| 5 | 3 处越界逻辑 + 单元失败雪崩回退单轨（~150L） | `runner.py:209, 536-625`、`builder.py:276-339, 528-574` | 归位 `gate.py`、`pipeline.py`、`merger.py`；失败精准落 `drafts/` | M2 / M3 / M5 |
| 6 | `GraphStore` 内嵌 Java/MyBatis 抽表逻辑（~140L） | `case_builder/workspace/graph_store.py:615-772` | 后端对称 SPI `ISchemaExtractor` + `JavaOrmSchemaExtractor` | M1 |

---

## 五、分里程碑详细任务书

### 里程碑 M1：Layer 0 契约收敛 + 后端 `ISchemaExtractor` SPI 抽离

**目标**：先打牢底层契约与后端对称扩展点，零上层破坏面，独立验证通过。

- [x] **1.1 清理 `case_builder/entities.py`（Layer 0）**
  - 在 `BehaviorUnitPlan`（现行 L168-177）中将 `assigned_action_ids` / `assigned_actions` 双轨收敛为统一公开字段 `action_ids: List[str]`（供 S1 Schema 直接输出与下游强 ID 引用；删除冗余的 `assigned_actions` 字符串列表与 `assigned_action_ids`）。
  - 删除 `apply_feature_patch` 中专服务于 S4 按钮自愈的特判分支（现行 L362：`if not (fname == "buttons" and nu.model_fields_set <= {"use_case_name", "buttons"}):`），恢复通用空列表保护逻辑。
  - 同步更新 `prompts.py`（不再从 `_S1_PLAN_TPL` 排除 `action_ids`）、`planner.py`、`progressive.py`、`merger.py` 及相关单测对 `BehaviorUnitPlan` 的字段引用（本里程碑先保持上层行为绿灯，M4 彻底重写规划与归约）。
- [x] **1.2 抽离后端 `ISchemaExtractor` SPI（Layer 1）**
  - 新建 `case_builder/workspace/schema_extractor.py`，定义抽象接口：
    ```python
    class ISchemaExtractor(ABC):
        @abstractmethod
        def enrich_slice(self, bslice: BackendSlice, *, project_root: str, repo_index: RepoIndex, project_config: ProjectConfig, controller_file: str = "") -> None: ...
    ```
  - 将 `graph_store.py:615-772` 的 `_normalize_mapper_stem`、`_ensure_xml_catalog`、`_append_related_xml_and_entities`、`_extract_table_schemas` 完整迁入 `JavaOrmSchemaExtractor(ISchemaExtractor)` 作为首个内置插件（持有线程安全 XML/Entity 目录缓存）。
  - 修改 `case_builder/workspace/graph_store.py`：
    - `__init__` 增加可选参数 `schema_extractors: Optional[Sequence[ISchemaExtractor]] = None`（默认注册 `[JavaOrmSchemaExtractor(project_config=self.project_config)]`）。
    - 移除 `GraphStore` 内 `_DB_VENDOR_RE`、`_vendor_suffix_re`、`_xml_catalog` 及全部 Java/MyBatis 专属正则，改为遍历 `self._schema_extractors` 调用 `enrich_slice(...)`。
    - 在 `workspace/__init__.py` 导出 `ISchemaExtractor`、`JavaOrmSchemaExtractor`。
- [x] **1.3 M1 测试与验收**
  - 在 `test_workspace.py` 新增自定义 `ISchemaExtractor` 插件注入测试（验证非 Java 技术栈可零改 `GraphStore` 注入抽表器）。
  - 运行 `pytest -q` 与 `python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression` 全绿。

---

### 里程碑 M2：静态上下文工程纯化（`PageFacts` + `UnitScope`）& Prompt 收口

**目标**：让 `context/` 回归 100% 纯静态上下文工程（零 Prompt、零 Git、零 `FeatureAsset`、零反向引用），并将全部 Prompt 渲染收口到 `agent/prompts.py`。

- [x] **2.1 重写 `case_builder/context/models.py`**
  - 彻底删除 `EntryContext` 与 `USER_PROMPT_TEMPLATE`（不保留任何别名）。
  - 定义两个职责清晰的纯数据模型：
    - `PageFacts`（整页静态事实真源，不可变消费）：含 `entry`, `ui_rules`, `network_calls`, `backend_slices`, `anomalies`, `unresolved_api_imports`, `route_index: Dict[str, BackendSlice]`, `action_index: Dict[str, UIActionSpec]`, `dict_context_text`, `unresolved_dict_codes`, `referenced_dict_codes`, `known_roles`, `roles_text`, `menu_breadcrumb`, `menu_code`, `net_summary`, `_fact_clusters_cache`。
    - `UnitScope`（单单元投影视角，U=1 与 U=K 统一结构）：含 `unit_id`, `unit_name`, `is_unit_scoped: bool`, `entry`, `ui_rules`, `network_calls`, `backend_slices`, `anomalies`, `unresolved_api_imports`, `route_ids`, `action_ids`, `assigned_action_specs`, `frontend_focus`, `shared_context`, `sibling_units_summary`, `client_snippets_text`, `backend_slice_text`, `evidence_manifest_text`, `locked_skeleton_text`, `ui_action_skeleton_text`, `source_corpus`, `included_backend_ranges`, `supplemental_context`, `unread_index_count`, `truncated_snippet_count`, `dict_context_text`, `unresolved_dict_codes`, `referenced_dict_codes`, `known_roles`, `roles_text`, `menu_breadcrumb`, `menu_code`, `net_summary`。
  - 保留 SSOT 常量 `IMPLICIT_DIALOG_BUTTONS`、`MAX_ACTIVE_UI_BUTTONS`、`WRITE_ENDPOINT_STEMS` 与 `AnomalySignal`。
- [x] **2.2 净化 `case_builder/context/builder.py`**
  - 删除对 `FeatureAsset` / `AccessControlSpec` / `ApiContractEntity` 的导入与 `enrich_deterministic_appendix`（先暂迁至 `agent/merger.py::hydrate_appendix`，在 `pipeline.py` 直接调用）。
  - 删除 `_get_git_changed_files` / `_filter_entries_by_git_changes`（L276-339）及 `subprocess` 导入；将其移入 `pipeline.py`（或 `pipeline.py` 内独立私有辅助函数，消费 `ContextBuilder.extract_and_slice`）。
  - 将 `build_entry_context(entry)` 重命名为 `extract_page_facts(entry) -> PageFacts`（只提取结构化事实与预构建 `route_index` / `action_index`，不拼接 `user_prompt`）。
  - 删除 `ContextBuilder` 对 `ProgressiveProjector` 的双向耦合；提供无状态 `project_unit(facts: PageFacts, unit_plan: BehaviorUnitPlan, *, is_unit_scoped: bool, shared_context: str = "", sibling_summary: str = "") -> UnitScope`。
- [x] **2.3 重构 `case_builder/context/progressive.py` 为纯 `UnitProjector`**
  - 断掉对 `ContextBuilder` 实例的反向引用（改为显式传入 `formatter`, `normalizer`, `client_index`, `client_adapter`, `registered_routes`, `project_config`, `progressive_policy` 等轻量依赖）。
  - 删除 L553-605 的中文 Prompt 横幅与 `USER_PROMPT_TEMPLATE.format(...)` 渲染逻辑（只产出结构化 `UnitScope`）。
  - 删除 L441-475 的 5 级按钮猜测回退链：投影严格按 `unit_plan.action_ids`（强 ID）筛选活跃按钮；非活跃/全局挂载动作按 `origin` / `source_file` 保留。
- [x] **2.4 统一收口 `case_builder/agent/prompts.py`（`PromptRenderer`）**
  - 接管 `USER_PROMPT_TEMPLATE`、整页/单元 Stage 1 User Prompt 渲染（`render_stage1_user_prompt(scope: UnitScope, *, writer_rules_text: str = "", start_with_tools: bool = True)`）、S1 拆解 Prompt（`build_s1_decompose_prompt`）、Stage 2 Prompt（`render_stage2_prompt`）与 `SRS_TRUNCATION_RETRY_PROMPT`。
  - 同步更新 `SourceLedger.from_unit_scope(scope, ...)`（取代 `from_entry_context`）及 `critic.py` / `verifier.py` / `audit.py` / 所有单测中的 `EntryContext` 引用。
- [x] **2.5 M2 测试与验收**
  - 确认全仓 `git grep EntryContext` 为 0 命中。
  - 运行 `pytest -q` 与 6 套黄金基准全绿。

---

### 里程碑 M3：独立实证裁判抽离（`case_builder/agent/gate.py`）

**目标**：消灭 `runner.py:536-625` 的 90 行局部 `gate` 闭包，把 Tier-1 Critic + Tier-2 SemanticVerifier 封装为纯只读、可独立单测的 `VerificationGate`。

- [x] **3.1 新建 `case_builder/agent/gate.py`**
  - 定义 `VerificationGate` 类（初始化参数：`verifier_provider`, `semantic_critic`, `include_user_rules`, `loaded_rules`）：
    - `evaluate_srs(asset: FeatureAsset, scope: UnitScope, ledger: SourceLedger, *, turn_no: int, previous_sem: Optional[SemanticVerificationResult] = None, changed_rule_ids: Optional[Set[str]] = None, recheck_body: bool = True) -> Tuple[GateResult, Optional[SemanticVerificationResult]]`
      - 内部调用 `verify_asset(..., require_test_cases=False, is_unit_scope=scope.is_unit_scoped)` 与 `SemanticEvidenceVerifier.verify(...)`。
      - 严格只读：绝不原地修改 `asset` 字段（将原 `_apply_verification_tiers` 拆为纯函数 `compute_verification_tiers(asset, sem)` 由调用方按需应用，或由 `stage1.py` 在落状态前赋予）。
      - 保留增量语义缓存复用、盲审源码原文反馈与 `allow_tools` 判定（`_CODE_DISCOVERY_CODES`）。
    - `evaluate_cases(asset: FeatureAsset, scope: UnitScope, ledger: SourceLedger) -> List[CriticFinding]`（专用于 Stage 2 用例门禁）。
- [x] **3.2 接入 `runner.py` 并补充独立单测**
  - 删掉 `runner.py:536-625` 局部 `gate` 闭包，改调用 `VerificationGate`。
  - 在 `test_agent.py` 新增 `VerificationGate` 单元测试（覆盖 Tier-1 拦截、Tier-2 增量复用、盲审原文反馈、`allow_tools` 分流与只读不变性）。
  - 运行 `pytest -q` 与 6 套黄金基准全绿。

---

### 里程碑 M4：② `Plan` 强绑定 `R+A` + ③ `Stage 1` 抽离 + ④ `Reduce` 归约水合

**目标**：从源头数学保证按钮守恒，抽离单单元 SRS 合成阶段，彻底删除 S4 按钮自愈与中文启发式拆句/打分。

- [x] **4.1 重构 `case_builder/agent/planner.py` 为 `ExecutionPlanner`**
  - 定义 `ExecutionPlan`（统一承载 `U=1` 快路径与 `U=K` 巨页路径）：
    ```python
    @dataclass
    class ExecutionPlan:
        is_progressive: bool
        page_summary: str
        shared_context: str
        units: List[BehaviorUnitPlan]
        fact_index_markdown: str = ""
    ```
  - 提供统一入口 `ExecutionPlanner.plan(facts: PageFacts, projector: UnitProjector) -> ExecutionPlan`：
    - **快路径（~80% 常规页）**：不触发渐进门槛时直接返回 `ExecutionPlan(is_progressive=False, units=[U1(all route_ids, all action_ids)])`（0 LLM）。
    - **巨页路径（Top 15%）**：调用 S1 LLM（提示词显式要求对输入索引中的 `R01..Rnn` 和 `A01..Ann` 做 100% 互斥分配）。
  - 彻底删除 `_split_focus_for_routes`（现行 L322-377）与整块中文 2-gram 按钮打分（现行 L402-468）。
  - `reconcile_plan` 简化为纯结构化确定性校准：
    1. 校验并强制 `route_ids` 100% 互斥全覆盖；
    2. 超载单元拆分（按 controller → container → path-prefix → midpoint）时，同步按 `api_ref` / `source_file` / 均匀分配同步切分该单元的 `action_ids`，不再拆中文自然语言 `frontend_focus`；
    3. 校验并强制所有必覆 `action_ids` 100% 互斥全覆盖（若 S1 漏分某按钮，仅按 `api_ref` 匹配 → `source_file` 匹配 → 最小负载单元 3 步确定性兜底，零中文分词/2-gram）。
- [x] **4.2 新建 `case_builder/agent/stage1.py`（`SrsSynthesizer`）**
  - 定义 `UnitSrsResult(unit_plan, asset, critic, sem_result, messages, scope, ledger)`。
  - 从 `runner.py` 抽离单单元 Stage 1 SRS 合成逻辑：渲染 Prompt（调 `PromptRenderer`）→ 算预算 → 运行 `AgentLoop`（注入 `VerificationGate.evaluate_srs` + `FeaturePatchOutput` 增量修补）→ 回填 `verification_tiers` 与 `agent_metadata`。
  - 关键增强：在单元门禁（`critic.py::verify_asset` 当 `is_unit_scope=True` 时）强制检查 `scope.assigned_action_specs` 全部出现在本单元 `sub_use_cases[].buttons` 中，缺漏直接在当前单元的 `AgentLoop` Patch 循环内闭环修复。
- [x] **4.3 瘦身 `case_builder/agent/merger.py` 并吸收附录水合**
  - 彻底删除 `map_missing_actions_to_units`（L545-587）和 `merge_healed_sub_use_case_buttons`（L589-613）。
  - 承接原 `builder.py:528-574` 的确定性附录水合方法 `AssetMerger.hydrate_appendix(asset: FeatureAsset, facts: PageFacts, formatter: ContextFormatter) -> None`。
  - 提供统一入口 `AssetMerger.merge_and_hydrate(facts: PageFacts, plan: ExecutionPlan, unit_results: Sequence[UnitSrsResult], formatter: ContextFormatter) -> Tuple[FeatureAsset, CriticReport, Optional[List[Dict[str, Any]]]]`：
    - `U=1`：跳过多单元合并，仅在 `passed` 时执行 `hydrate_appendix`，原样透传 `r0.messages` 供 Stage 2 命中 KV-Cache。
    - `U>1`：0-LLM 合并（`BR_xxx` 全局重排 + 静态表并查集去重）+ `hydrate_appendix` + O(1) 按钮守恒断言（验证合并后按钮集覆盖整页必覆动作集）。
- [x] **4.4 M4 测试与验收**
  - 更新 `test_agent.py`、`test_context.py`、`test_manifest_compiler.py` 中涉及 `planner` / `merger` / `S4 heal` 的旧单测（删除测试已废除 S4 自愈的测试，替换为验证 ② `Plan` `action_ids` 互斥全覆盖 + ③ 单元门禁按钮闭环 + ④ `merge_and_hydrate` O(1) 守恒）。
  - 运行 `pytest -q` 与 6 套黄金基准全绿。

---

### 里程碑 M5：⑤ `Stage 2` 后置弹性用例 + L1 `FeatureRunner` + `pipeline.py` 接线

**目标**：将 Stage 2 后置到全页 SRS PASS 之后，彻底删除 698 行递归 `FeatureInvestigator`，替换为 ~130 行平铺 `FeatureRunner`。

- [x] **5.1 新建 `case_builder/agent/stage2.py`（`TestCaseSynthesizer`）**
  - 统一弹性用例配额算法 `compute_case_budget(asset: FeatureAsset, scope_actions: int, write_endpoints: int) -> Tuple[int, int]`，废除硬编码 `6~12` 限额。
  - 提供统一入口 `TestCaseSynthesizer.run(srs_asset: FeatureAsset, facts: PageFacts, plan: ExecutionPlan, unit_results: Sequence[UnitSrsResult], gate: VerificationGate, *, shared_messages: Optional[List[Dict[str, Any]]] = None) -> None`：
    - `U=1` 且 `shared_messages` 总字符 `<= 140,000`：直接续接 `shared_messages` 生成用例，完整保留 KV-Cache 收益。
    - `U=1` 且超 `140,000`：走 `serialize_srs_for_stage2` 独立上下文。
    - `U>1`：基于已过全页门禁的 `srs_asset`，按单元并行生成用例并全局重排 `TC_001..TC_nnn`，全部通过 `gate.evaluate_cases` 核验。
- [x] **5.2 重写 `case_builder/agent/runner.py` 为薄编排 `FeatureRunner`（<= 200 行）**
  - 彻底删除 `FeatureInvestigator`、自我递归、4 个 `_xxx` 开关、`_heal_s4_missing_ui_buttons`（L222-315）与单元失败回退单轨逻辑（L209）。
  - 实现平铺 `FeatureRunner.run(entry, context_builder, *, mode="full", on_progressive_plan=None) -> Tuple[FeatureAsset, CriticReport]`：
    1. `facts = context_builder.extract_page_facts(entry)`
    2. `plan = self.planner.plan(facts, context_builder.projector)`（如 `plan.is_progressive` 触发 `on_progressive_plan`）
    3. `unit_results = self._run_stage1_units(facts, plan, context_builder)`（`U=1` 直跑；`U>1` 线程池并发；单单元异常隔离重试 1 次 `direct_only=True`；任一单元仍 FAIL → 不再回退单轨，直接进入归约标记失败供 `Store` 落 `drafts/`）
    4. `asset, critic, shared_msgs = AssetMerger.merge_and_hydrate(facts, plan, unit_results, context_builder.formatter)`
    5. `if mode == "full" and critic.passed: self.stage2.run(asset, facts, plan, unit_results, gate, shared_messages=shared_msgs)`
  - 同步更新 `case_builder/agent/__init__.py` 导出清单（移除 `FeatureInvestigator`，导出 `FeatureRunner`, `ExecutionPlanner`, `ExecutionPlan`, `SrsSynthesizer`, `TestCaseSynthesizer`, `VerificationGate`）。
- [x] **5.3 更新 `case_builder/pipeline.py`**
  - 承接原 `builder.py:276-339` 的 `--changed-since` Git 变更过滤逻辑。
  - 将 `self.investigator = FeatureInvestigator(...)` 替换为 `self.runner = FeatureRunner(...)`；删除 `build_feature` 中对 `self.context.enrich_deterministic_appendix` 的重复调用（已归位 ④ `Reduce`）。
- [x] **5.4 M5 测试与验收**
  - 确认全仓 `git grep FeatureInvestigator` 为 0 命中。
  - 更新 `test_agent.py`、`test_pipeline_and_cli.py`、所有引用旧门面的测试。
  - 运行 `pytest -q` 与 6 套黄金基准全绿。

---

### 里程碑 M6：机械守卫升级、文档同步与最终验收

**目标**：把新的四层正交红线固化成自动化测试守卫，同步架构文档，防止历史债务回流。

- [x] **6.1 升级 `case_builder/tests/test_architecture_guards.py`**
  - 更新 `test_core_orchestration_module_size_caps`：
    - `agent/runner.py`: `700` → **`220`**
    - `agent/planner.py`: `650` → **`320`**
    - `agent/merger.py`: `650` → **`480`**
    - `context/builder.py`: `700` → **`450`**
    - `context/progressive.py`: `650` → **`420`**
    - `workspace/graph_store.py`: `950` → **`760`**
    - 新增模块上限：`agent/gate.py <= 220`、`agent/stage1.py <= 260`、`agent/stage2.py <= 260`、`workspace/schema_extractor.py <= 260`。
  - 新增机械守卫断言：
    - 禁止生产代码出现已删旧符号：`EntryContext`、`FeatureInvestigator`、`_heal_s4_missing_ui_buttons`、`map_missing_actions_to_units`、`merge_healed_sub_use_case_buttons`、`_split_focus_for_routes`、`enrich_deterministic_appendix`。
    - 禁止 `context/*.py` 导入 `FeatureAsset`、`subprocess` 或拼装 `USER_PROMPT_TEMPLATE`。
    - 禁止 `workspace/graph_store.py` 出现 Java/MyBatis 专属正则（`@TableName`、`BaseMapper`、`JpaRepository`、`resultMap`）。
    - 禁止 L2 6 阶段模块之间互相跨阶段调用（`stage1.py` 不导入 `stage2.py`/`merger.py`/`planner.py`，`merger.py` 不导入 `stage1.py`/`stage2.py` 等）。
- [x] **6.2 同步文档**
  - 更新 [01-architecture.md](./01-architecture.md)（更新 4 层 × 6 阶段架构图、双向 SPI 说明、`PageFacts`/`UnitScope` 模型）。
  - 更新 [02-agent-and-gates.md](./02-agent-and-gates.md)（更新 `FeatureRunner`、`VerificationGate`、`stage1`/`stage2`、S1 强绑定 `action_ids` 与移除 S4 自愈）。
  - 更新 [05-granularity-limits-and-evolution.md](./05-granularity-limits-and-evolution.md)（记录本次重构已关闭的演进项）。
- [x] **6.3 最终全量验证**
  - `pytest -q` 全量绿灯。
  - `python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression` 6/6 全 `PASS`。

---

## 六、新对话无缝接续提示词（直接复制使用）

在任何新开的对话框里，只需发送下面一句话即可接力推进下一个未完成里程碑：

> 请阅读 `docs/06-step2-architecture-refactor-plan.md` 和根目录 `GEMINI.md`，严格遵守“零兼容垫片、一步到位切换、80% 常规页 KV-Cache 快路径零退化”红线，执行进度表中**下一个未勾选的里程碑（M_x）**。完成后跑通全量 `pytest -q` 和 `python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression`，勾选该文档中的进度项并提交一个独立 commit。

---

## 七、变更日志（Execution Log）

| 日期 | 里程碑 | Commit | 摘要与测试结果 |
| :--- | :--- | :--- | :--- |
| 2026-12-25 | Step 1 | `e764867` | 清净私有硬编码、修复 `field_config_files`、统一共享常量、缓存 `compute_fact_clusters`、参数化 `AgentLoop`（`133 passed`, 6/6 golden PASS） |
| 2026-12-25 | Step 1.5 | `ad9c31e` | 清净 `custom.js`/`dicCode`/`.do` 遗留默认配置，为 `fixture_legacy_extend` 补齐显式 `.casebuilder.yml`（`133 passed`, 6/6 golden PASS） |
| 2026-12-25 | M1 | `ce691b1` | 收敛 `BehaviorUnitPlan.action_ids`，移除 `apply_feature_patch` S4 特判，抽离 `ISchemaExtractor` / `JavaOrmSchemaExtractor` SPI（`134 passed`, 6/6 golden PASS） |
| 2026-12-25 | M2 | `3dbd5ae` | 删除 `EntryContext` 与 `USER_PROMPT_TEMPLATE`，落地纯 `PageFacts`/`UnitScope` 与 `UnitProjector`，收口 `PromptRenderer`，迁移 Git 过滤至 `pipeline.py` 与附录水合至 `merger.py`（`134 passed`, 6/6 golden PASS） |
| 2026-12-25 | M3 | `c39fcdf` | 抽离严格只读实证裁判 `VerificationGate`（`agent/gate.py`），取代 `runner.py` 局部 `gate` 闭包并补齐独立单测（`135 passed`, 6/6 golden PASS） |
| 2026-12-25 | M4 | `f737534` | 重构 `ExecutionPlanner`（100% 互斥 `R+A` 强绑定，删除中文拆句与 2-gram 打分）、抽离 `SrsSynthesizer`（`stage1.py`）与 `ExecutionPlan`/`UnitSrsResult`（`agent/models.py`）、瘦身 `AssetMerger.merge_and_hydrate`（删除 S4 自愈旁路）（`135 passed`, 6/6 golden PASS） |
| 2026-12-25 | M5 | `a689fb6` | 新建后置弹性 `TestCaseSynthesizer`（`stage2.py`），重写平铺 L1 `FeatureRunner`（`runner.py` 184L，彻底删除 `FeatureInvestigator`、递归标志与失败回退单轨），接线 `pipeline.py`（`135 passed`, 6/6 golden PASS） |
| 2026-12-25 | M6 | `— (本提交)` | 收紧全量模块行数上限并精简 `progressive.py`/`builder.py`/`planner.py`/`merger.py`，固化 Step 2 四层正交与零跨阶段导入机械守卫，同步 `docs/01`、`02`、`05`、`06` 架构文档（`136 passed`, 6/6 golden PASS） |
