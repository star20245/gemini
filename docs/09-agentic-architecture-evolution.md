# 智能体架构全面演进与实测报告（Phase 1–7）

本次重构围绕“**所有智能体均配备支持原生 `tools` 与 `response_format` 的现代大模型**”这一第一性前提，完成七个阶段的架构瘦身与闭环升级，并在 **EntKnowledgeBase** 与 **RuoYi-Vue** 两套真实全栈工程上完成端到端实测。

---

## 一、七个演进阶段总览

### Phase 1：协议正交、KV-Cache 稳定与 Tier-2 语义盲审
1. **单轮 `tools` XOR `response_format` 严格互斥**（`model/provider.py`、`agent/loop.py`）
   - 探索轮仅携带 `tools`（禁用 `response_format`），收口/强迫终稿轮仅携带 `response_schema`（禁用 `tools`），彻底消除网关混用报错。
2. **Append-Only KV-Cache 上下文与工具预算**（`agent/loop.py`）
   - 移除会破坏前缀缓存的旧工具消息改写压缩，改为每次工具输出软截断（`soft_tool_output_chars=2500`）与总探索轮次预算；放开 Critic 驳回后重新调工具查证（`allow_tools_after_reject=True`）。
3. **Critic 去篡改 + Tier-2 锚点语义盲审**（`agent/critic.py`、`agent/semantic_verifier.py`、`analyzer.py`）
   - 移除 Critic 前静默合并覆盖规则的 `deterministic_merger`，改为只读契约检查 + Critic 通过后由 `enrich_deterministic_appendix` 追加确定性附录。
   - 新增 `SemanticEvidenceVerifier`（`--semantic-critic strict|warn|off`，默认 `strict`，`CRITIC_GATE_VERSION="3"`），基于 `ObservedSourceIndex` 提取的磁盘锚点源码切片，逐条盲审规则是否被源码实证支持。

### Phase 2：统一实证事实库与内容寻址增量恢复
- 新增 `case_builder/facts/`（`VerifiedFactStore`），将原分散在 `.codegraph/project_memory.json` 与 `.codegraph/baseline_cache.json` 的缓存统一迁移至 `.casebuilder/facts.json` 与 `.casebuilder/human_feedback.md`（不再保留旧 `.codegraph/` 兼容路径）。
- `run_pipeline(resume=True)` 升级为基于 `profile_hash` 与 `evidence_hashes` 的内容寻址增量跳过：未改动的模块 0 Token 秒级跳过，源码变更精准失效。

### Phase 3：瘦身前端正则与统一 `EvidenceManifest`
- 删去 `client/vue_adapter.py` 中约 545 行表单/按钮/校验正则提取逻辑，保留路由发现、子组件穿透、源码切片、网络调用、权限标识与字典编码识别。
- `analyzer.py` 与 `model/prompts.py` 引入紧凑的 `【一、证据地图 (Evidence Manifest)】`，移除重复语料。
- 精简 `AnomalyDetector`、`audit/` 与 4 个 `golden_fixtures` 基线（移除 `total_fields`、`INV05_ZERO_FIELD_WITH_FORM_HINT` 等 UI 表单正则指标）。

### Phase 4：下线内置 `OfflineHealer`，保留独立审校裁判
- 移除 `agent/healer.py`、`agent/healer_toolkit.py`、`tests/test_healer_phase_c.py` 与 `cli.py` `heal` 子命令。
- 保留并解耦 `audit --emit-brief` 与 `verify-patch`（`PatchPolicy` + `PatchVerifier` + `WorktreeSandbox`），由外部编码智能体按任务单改代码、本地独立裁判执行四重门禁验收。

### Phase 5：字典子系统智能体化演进
- 删除 383 行的窄静态证明器 `knowledge/sql_mapping_evidence.py`，废除 `dict_providers.py` 中的旧 SQL 字典猜列启发式。
- 重写 `knowledge/sql_mapping.py`：
  - 1 次结构化 LLM 识别字典表（支持平表与主子表 `parent_table`）；
  - 框架无关数据级确定性验真：全量 `INSERT` 回放 + `del_flag` 过滤 + 主键基数门禁 + 值/标签倒置门禁 + 跨端源码字面存在性校验 + 跨表冲突校验；
  - 写入 `.casebuilder/facts.json`（`kind="sql_dict"`），指纹仅绑定 `.sql` 文件 Hash；`build`/`all` 默认开启。
- `analyzer.py` 新增 `_match_catalog_dicts_in_components` 反向词元匹配，替代各前后端框架的字典引用正则。

### Phase 6：会话复用、行级证据账本、记忆瘦身与配置收敛
1. **Stage 2 共享前缀 KV-Cache 复用 + 死分支清理**（`agent/loop.py`、`agent/investigator.py`、`model/prompts.py`）
   - `AgentLoop.run` 支持 `initial_messages` 前缀接续；Stage 2 默认复用 Stage 1 完整 `messages` 前缀（`STAGE2_FOLLOWUP_PROMPT_TEMPLATE`，超 `60,000` 字符时自动降级 `TESTCASE_SYSTEM_PROMPT` 独立摘要），并清理退役的 `allow_abort` 死分支。
2. **行区间级证据账本、`search_code` 升级与 Tier-2 方法级切片**（`agent/toolkit.py`、`agent/critic.py`、`agent/semantic_verifier.py`、`analyzer.py`、`orchestrator.py`）
   - 引入 `observed_ranges` 行区间账本，未读远端行触发 `ANCHOR_LINE_UNOBSERVED`；`search_code` 支持 `path_glob`、`focus_dir` 优先排序、每文件最多 3 条（总上限 24 条）且仅登记命中行；
   - Tier-2 `SemanticEvidenceVerifier` 结合 `.codegraph/codegraph.db` 展开封闭方法体及 `@` 注解（`radius=8, max_lines=60`），`strict` 模式采用默认推理深度，驳回反馈直接内联磁盘源码原文。
3. **`memory/` 瘦身与纯 `sql_parser.py` 抽离**（`memory/store.py`、`memory/models.py`、`knowledge/sql_parser.py`、`knowledge/sql_mapping.py`、`knowledge/dict_providers.py`）
   - 裁撤 `TableFact`、`ModuleSummaryFact`、`CRITIC_AUTO` 静态规则复读与主模型 `memory_discoveries` 副产物，保留只读 `human_feedback.md` 与确定性 `api_mapping` 缓存（`lookup_api_mappings` 纯只读无副作用）；
   - 抽离无依赖 `knowledge/sql_parser.py`，解除 `sql_mapping.py` 对 `dict_providers.py` 私有方法的反向导入。
4. **探索→收口平滑协议过渡与配置对象收敛**（`agent/loop.py`、`config.py`、`analyzer.py`、`orchestrator.py`、`cli.py`）
   - 探索轮纯文本收尾时平滑切入 `response_schema` 终稿轮，不误扣 `gate_retries`；
   - 新增 `PipelineConfig` 与 `EntryEvidenceBundle`，`PipelineOrchestrator` 对 `analyzer` 的 16 个镜像字段收敛为只读 `@property` 委托。

### Phase 7：智能体内核对齐、统一证据账本、领域解耦与治理隔离
1. **Stage 1 契约硬收口、单轮一体化与 Tier-2 盲审增强**（`model/entities.py`、`agent/critic.py`、`agent/semantic_verifier.py`）
   - 抽取 `Stage1BusinessRuleEntity` 供 `Stage1SrsOutput` 使用，仅向模型暴露 `code_anchor`（隐藏 `anchor` / `verification_tier` 避免模型误填 `symbol`），`to_feature_asset()` 转换时由 `BusinessRuleEntity._normalize_anchor` 确定性解析结构化 `CodeAnchor`；
   - 新增 `UnifiedFeatureOutput(Stage1SrsOutput)` 支持 `mode="full"` 下单轮一体化产出 SRS 与测试用例（未产齐时自动接续 Stage 2）；`CRITIC_GATE_VERSION` 升级至 `"4"`，Tier-2 语义盲审新增 `SEMANTIC_OMITTED`、`SEMANTIC_BODY_CONTRADICTION`、`srs_claims` 及独立 `verifier_provider` 注入。
2. **统一区间证据账本 `EvidenceLedger`、异步内核与两阶段 `AgentLoop`**（`agent/evidence_ledger.py`、`agent/loop.py`、`agent/toolkit.py`、`client/`）
   - 上下文注入统一经 `EvidenceLedger` 登记精确真实行号区间；`AgentLoop` 演进为 `EXPLORE` / `SYNTHESIZE` 两阶段状态机（支持 `arun` / `ainvestigate_bundle` / `averify` 异步链路），新增 `ready_to_draft`、`outline_file` 与 `search_code(..., regex=False, context_lines=0)`。
3. **事实库合并、单次索引缓存、SQL 菜单/角色泛化与架构分层隔离**（`facts/`、`repo_index.py`、`knowledge/`、`graph/`）
   - 删除 `case_builder/memory/` 并收敛至 `case_builder/facts/`（`VerifiedFactStore._load` 自动过滤旧版废弃 `kind` 条目），抽离 `knowledge/api_mapping.py` 与线程安全单次遍历文件/哈希缓存 `repo_index.py`（`RepoIndex`）；泛化 `knowledge/sql_mapping.py` 统一发现/验真/离线提取 `menu_tables`、`role_tables`、`role_menu_tables`；
   - 消费 CodeGraph 跨层调用边（`tier='client→server'`，支持 HTTP / Tauri IPC / Event / RPC，见 `GraphSlicer.discover_cross_tier_targets` / `slice_by_symbol`）；将 `GraphSlicer` 拆出 `graph/models.py`；清理退役 `patch_policy.py` / `patch_verifier.py` / `worktree_sandbox.py`；新增 `BusinessRuleEntity.verification_tier`（`ANCHOR | SEMANTIC | EXECUTED | INFERRED`）与 `IVerifier` 扩展协议；
   - **后续工程加固**：补齐 `httpx` 依赖并清理 `cli.py` 硬编码凭据，打通全链路共享 `RepoIndex` 与 `--no-memory`/`--memory-file` Phase 0 透传，完善 `PipelineOrchestrator.arun_pipeline` 异步调度与 `httpx.AsyncClient` 自动回收，并将 `MarkdownExporter` / `CsvExporter` 升级为原子写盘。

---

## 二、测试与真实项目实测基线

- **单元测试**：`pytest -q` / `python -m unittest discover -s case_builder/tests -b -q` → **165/165 全部通过（OK）**。
- **黄金基准审计**：`python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression` → **4/4 PASS**。
- **EntKnowledgeBase 实测**（`Qoder-dsf4.1`）：
  - `audit`：89 入口、287 路由、后端命中 44/89 页（42 张去重表），核心代码留存率 100%。
  - 2 个核心页面端到端（`evalIndex`、`assistantDetail`）：2/2 成功，17 次调用 **重试=0、截断=0、JSON修复=0**，`--resume` 复跑 0 Token 全量跳过。
  - `discover-dicts`：准确识别无 SQL 字典种子并干净返回 `no_candidates`（0 次模型调用）。
- **RuoYi-Vue 实测**（`Qoder-dsf4.1`）：
  - `discover-dicts`：1 次调用精准识别 `sys_dict_data`（10 组、29 项，源码引用 `10/10`），`audit` 去重字典从 `0` 提升至 **`10`**。
  - 3 个复杂采样（`/job`、`/user`、`/role`）：23 次调用 **重试=0、截断=0、JSON修复=0**；`/job` 与 `/user` Critic 首过，`/role` 因 `BR_008` 部门数据授权切片未覆盖全方法行被 Tier-2 `strict` 语义盲审精确拦截（未放行幻觉用例）。
