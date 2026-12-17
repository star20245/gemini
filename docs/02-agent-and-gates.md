# 单轨实证智能体与双层门禁 (`v3.0`)

本文档阐述 `case_builder/agent/`、`case_builder/llm/` 与 `case_builder/store/` 的运行期状态机、源码观察账本、Tier-1 确定性门禁、Tier-2 零历史语义盲审及交付隔离机制。

---

## 一、单轨 ReAct 调查循环（`AgentLoop` + `FeatureInvestigator`）

每个业务入口由 `FeatureInvestigator.investigate()` 独立驱动，内部执行**单轨同步 ReAct 状态机**：

```text
EntryContext ──▶ [EXPLORE: native tools] ──▶ [DRAFT / PATCH: json_schema] ──▶ [Tier-1 Critic]
                        ▲                                                           │
                        │ (缺源码/未读区间)                                           ▼ (PASS)
                        └─────────────── [GATE 驳回反馈] ◀── [Tier-2 SemanticVerifier]
                                                                  │
                                                                  ▼ (PASS & mode=full)
                                                           [Sequential Stage 2]
                                                                  │
                                                                  ▼
                                                     AssetRepository (features/ | drafts/)
```

### 1. 协议严格互斥与 KV-Cache 前缀保护
* **协议互斥**：`UniversalOpenAICompatibleProvider._build_payload()` 严格保证单轮请求只携带 `tools`（`EXPLORE` 阶段）或 `response_format: json_schema`（`DRAFT` / `PATCH` / `STAGE2` / `SEMANTIC` 阶段），绝不混发。
* **Append-Only 前缀**：`messages[0]`（系统提示）与 `messages[1]`（`EntryContext.user_prompt` + 命中的 `writer` 规则）在整个调查周期内保持字节不变；工具输出超过历史软预算（`max_history_tool_chars = 14,000`）后仅对**新增**工具结果截断至 `soft_tool_output_chars = 1,800`，不回溯修改旧消息，最大化命中网关 Prefix Cache。
* **结构化纠偏回灌**：当终稿 JSON 发生 Pydantic `ValidationError` 时，`schema.format_validation_error()` 按父路径分组汇总缺失字段并指出未定义键名，先压入折叠后的 `assistant` 消息（`<= 2,400` 字符）再追加 `user` 纠偏提示，保证消息角色严格交替。

### 2. 自适应探索预算与分离重试配额
* **三档探索预算**（`max_steps` 默认 `5`，设 `1` 时为单轮直出）：
  * 存在 `HIGH` 级静态盲区（`ANOMALY_SHELL_COMPONENT` / `ANOMALY_ZERO_API` / `ANOMALY_PARTIAL_API_LOSS`）：分配 `max_steps - 1` 轮工具预算，并强制首轮调用只读工具（`require_initial_tool=True`）；
  * 存在 `>= 2` 处未内联深层缺口（以结构化字段 `EntryContext.unread_index_count` 与 `EntryContext.truncated_snippet_count` 作为唯一真源，彻底去除对 `source_corpus` 做中文字符串计数回退以防源码注释误触发）：通过 `clamp_budget(..., hard_cap=max_steps - 1, policy_cap=4, floor=2)` 动态分配探索预算，严格受 `min(max_steps - 1, 4)` 硬顶约束；
  * 存在 `MEDIUM` 级未命中后端或明显源码截断：分配 `min(max_steps - 1, 2)` 轮探索预算；
  * 静态切片完整（无上述异常）：跳过工具轮直接进入 `DRAFT` 模式输出终稿，仍保留 `min(max_steps - 1, 1)` 轮预算供驳回后按需补查。
* **增量补丁（`FeaturePatchOutput`）与分离重试配额**：
  * 首稿已有 `business_rules` 时，门禁驳回后自动切换为紧凑补丁 Schema（`upsert_business_rules` / `remove_rule_ids` / `upsert_sub_use_cases` / `remove_use_case_names`），避免全量重写导致长输出截断；同时通过显式 `from_patch` 标记确保模型若改交全量草稿会完整覆盖旧草稿并作废旧语义缓存。
  * 门禁重试区分 `evidence`（证据/锚点缺失）与 `semantic`（语义矛盾）两类独立计数器（各受 `max_critic_retries` 约束），证据缺口驳回时自动授予 `+1` 额外工具轮次。

### 3. 顺序 Stage 2 测试用例生成
* 仅在 `mode == "full"` 且 Stage 1 SRS 通过全部门禁（`critic.passed == True`）后执行，彻底避免为不合格 SRS 浪费测试生成 Token。
* 当 Stage 1 对话前缀 `<= 140,000` 字符时，直接续接 `loop_res.messages` 发送 `STAGE2_FOLLOWUP_PROMPT` 复用前缀缓存；超过 `140,000` 字符时自动降级为紧凑独立 SRS 摘要会话（记录 `stage2_shared_prefix = False`）。
* 生成的 `test_cases` 随即接受 `verify_asset(..., require_test_cases=True)` 校验（拦截 `PSEUDO_UI_INPUT` 与 `INVALID_RULE_REF`），支持 1 次自动纠偏重试。

### 4. 思考模型截断护栏
* 网关层（`UniversalOpenAICompatibleProvider`）同时识别显式 `finish_reason == "length"` 与“网关返回 `stop` 但 `completion_tokens >= max_tokens` 且 JSON 残缺”的伪正常结束。
* `AgentLoop`、Stage 2 与 `SemanticEvidenceVerifier` 在遭遇输出截断时，自动丢弃残缺内容并在重试轮注入 `reasoning_effort = "none"`（亦可通过环境变量 `CODEGRAPH_LLM_REASONING_EFFORT` 全局指定）。

### 5. 渐进式披露拆解与 S4 确定性合并（`planner.py` / `merger.py`）
* **S1 规划与 `route_ids` 强绑定（`ProgressivePlanner`）**：复杂页面满足 `ProgressivePolicy` 触发条件时，由 `agent/planner.py` 动态注入 `policy.max_routes_per_unit` 执行 S1 拆解，动作单元通过 `route_ids`（`R01..Rnn`）强引用 S0 路由编号；`reconcile_behavior_plan` 去除模糊字符串匹配，确定性完成漏 ID 补归属（`(has_same_ctrl, max_common_prefix, -len(unit.route_ids))` 三元组，避免大单元偏置）、超 `max_units` 合并、超 `max_routes_per_unit` 二次拆分与展示路由回填，并通过 `on_progressive_plan(fact_index, plan)` 回调落盘至 `progressive_index/`。
* **S2 单元隔离与单单元容错（`ProgressiveProjector.build_unit_context` / `runner.py`）**：各单元并行数由 `ProgressivePolicy.max_unit_workers` 控制，直接按 `route_ids` 取切片并按 `SourceBlockSpec.rel_path` / `rendered_snippet` 隔离前端源码片段；`_investigate_progressive` 捕获单单元非网关致命异常（如偶发截断或 Schema 耗尽），记录告警并安全返回 `None` 自动回退单轨完成构建。
* **S4 确定性合并与元数据对称性（`AssetMerger`）**：`agent/merger.py` 对并行单元产物执行全字段递归 `BR_xxx` / `TC_xxx` 无冲突重编号；物理表去重以 `ctx.backend_slices` 静态提取的 `(table_name, entity_name)` 为规范真源锚定，仅保留通用技术前缀（`t`/`tb`/`tbl`/`sys`）与 `entity_name` 精确归并（移除列重叠启发式与业务前缀白名单）；同时汇总 `[unit_id]` 标记的 `critic_history` 与全局重编号后的 `rule_lint`，确保与 `single` 模式 `agent_metadata` 契约 100% 对称。

---

## 二、统一源码账本（`SourceLedger`）与只读工具集

`case_builder/agent/ledger.py` 是单页调查期间唯一的源码可见性真源：

1. **精确行区间登记（`SourceLedger.from_entry_context`）**：通过 `SourceLedger.from_entry_context()` 工厂方法初始化，仅登记 `ui_rules.source_blocks`、已内联后端切片 `[start_line, end_line]` 与已知前端入口/API 文件；工具调用期间由 `LocalCodeGraphToolkit` 实时登记读取区间。
2. **安全路径解析与内部归一化**：`safe_resolve()` 将所有路径限制在 `(client_root, project_root)` 沙箱内，阻断 `../` 越仓逃逸；同时对路径内部冗余的 `sub/../File.ts` 段做规范化对齐。
3. **注解上溯与空白/注释行桥接**：
   * `extract_excerpt()` 在启用 `expand_enclosing=True` 时通过 `GraphStore.find_enclosing_node()` 定位闭合函数/方法，向上回溯最多 6 行吸收紧邻的 `@` / `#[` 注解行；若方法体超出 `max_lines`，保留方法头部注解/签名 + `... (方法体中间省略)` + 锚点窗口。
   * `is_range_observed(tolerance=2)` 在合并相邻区间时，若两段之间间隔 `1..12` 行且全为空行、注释（`//`、`#`、`/* */`、`<!-- -->`）、注解或 SFC 顶层标签，允许桥接合并。
4. **4 个只读工具（`case_builder/agent/tools.py`）**：
   * `codegraph_explore(query)`：按符号/路径在图谱中检索 Top-3 节点及 2 跳上下游调用链，通过 `render_numbered_lines(..., char_budget=2200)` 渲染源码并严格按实际渲染行登记账本。
   * `read_code_lines(file_path, start, end)`：1-based 行号精读（单次上限 200 行），已读取区间自动去重提示。
   * `search_code(keyword, scope, path_glob, regex, context_lines)`：多范围源码检索，`focus_dir` 优先，单文件上限 3 条、全局上限 20 条防止大文件饿死配额。
   * `outline_file(file_path)`：提取文件符号与起止行号大纲（只读预览，不污染 `observed_ranges`）。

---

## 三、Tier-1 确定性门禁与 `rule_lint`（`critic.py`）

`verify_asset()` 执行零 LLM、确定性规则校验（当前门禁版本 `CRITIC_GATE_VERSION = "5"`）：

| 发现码 | 级别 | 触发条件 |
| :--- | :---: | :--- |
| `EMPTY_CORE` / `EMPTY_RULES` / `EMPTY_CASES` | `ISSUE` | 子用例与规则均为空、业务规则为空，或 `full` 模式下测试用例为空。 |
| `UNOBSERVED_ANCHOR` | `ISSUE` | `code_anchor` 引用的文件不在 `SourceLedger` 已观察集合中。 |
| `ANCHOR_LINE_OUT_OF_RANGE` | `ISSUE` | 行号 `< 1`、结束行 `< 起始行`（倒置区间）或超出磁盘文件总行数。 |
| `ANCHOR_LINE_UNOBSERVED` | `ISSUE` | 引用行区间未被初始切片或只读工具实际读取覆盖。 |
| `ANCHOR_SYMBOL_NOT_FOUND` | `ISSUE` | 锚点指定了 `(symbol)` 但目标代码区间内未出现该符号标识符。 |
| `HIGH_ANOMALY_ALL_INFERRED` | `ISSUE` | 存在 `HIGH` 级静态盲区但全部规则均为 `【契约推演】`，强制先调工具取证。 |
| `FORGED_EXTERNAL_BACKEND_ANCHOR` | `ISSUE` | 外部未命中后端接口的 `BACKEND_SERVICE` 规则伪造了本地后端行号锚点。 |
| `PSEUDO_UI_INPUT` | `ISSUE` | Stage 2 用例将 `loading`、`dialogVisible`、`width` 等内部 UI 状态变量当作用户输入。 |
| `INVALID_RULE_REF` | `ISSUE` | Stage 2 用例的 `related_rules` 引用了不存在的 `BR_xxx` 编号。 |
| `INVALID_STEP_RULE_REF` | `ISSUE` | 子用例 `flow_steps[].business_rule` 引用了本单元 `business_rules` 中不存在的 `BR_xxx` 编号。 |
| `EMPTY_SUB_USE_CASE_FIELD` | `ISSUE` | 子用例关键语义字段（`description` / `post_condition` / `actors`）出现 `"-"` / `"暂无"` / `"n/a"` 等无效占位符。 |
| `COMMENTED_BUTTON_LISTED` | `ISSUE` | `sub_use_cases[].buttons` 列入了源码中已被注释隐藏的不可达按钮。 |
| `MISSING_UI_BUTTON` | `ISSUE` | 整页单轨模式下，静态提取的无条件活跃可见按钮遗漏未出现在任何子用例 `buttons` 表中（单单元模式跳过以防兄弟单元误报）。 |
| `UNVERIFIED_UI_BUTTON` | `WARNING` | 输出的 `buttons` 条目未在静态提取的活跃模板/JSX 按钮清单中命中（排除隐式弹窗确认/取消），提示核查非孤儿脚本方法编造。 |
| `UNRESOLVED_DICT_ENUM_HINT` | `WARNING` | 表单字段或规则引用未解析字典编码且同条描述内出现“例如/可选值/枚举值”等猜测枚举。 |
| `UNVERIFIED_ACTOR` | `WARNING` | 零硬编码反向语料校验：子用例参与者既非通用兜底措辞、也未出现在角色快照或 `source_corpus` 中。 |
| `MISSING_WRITE_ENDPOINT` | `WARNING` | 关键写操作接口（`save`/`delete`/`update`/`login`/`approve` 等）未在 `api_contracts` 中体现。 |

此外，`run_rule_lint()` 执行 **3 条语言无关静态对齐检查**（均为 `WARNING`，随驳回反馈搭车提示模型顺手优化）：
* `RULE_LINT_GLOBAL_CLAIM`：规则含“所有/全部/任何/统一”全量断言却仅绑定 `<= 1` 个锚点；
* `RULE_LINT_COMPOUND_SINGLE_ANCHOR`：规则包含 `>= 3` 个独立子句却仅绑定 `<= 1` 个锚点；
* `RULE_LINT_MISSING_CONST_DEF`：规则含数字阈值且锚点片段引用了全大写常量名，但常量定义行未被锚点覆盖。

---

## 四、Tier-2 零历史语义盲审（`verifier.py`）

Tier-1 通过后，`SemanticEvidenceVerifier.verify()`（默认 `mode="strict"`）启动**零对话历史、低温度（`temperature=0.0`）**独立代码审计：

1. **预算装箱与批内并发**：
   * 合并同文件相邻锚点（最多 6 段、`MAX_LINES_PER_RULE = 96`）并从磁盘抽取源码片段；
   * 按 `MAX_BATCH_RULES = 10`、`MAX_BATCH_CHARS = 18,000` 装箱，多批次通过 `ThreadPoolExecutor(max_workers=4)` 并行评测。
2. **逐文件未观察区间诚实性（`unobserved_spans`）**：
   * 按 `// === <file> ===` 分块统计每个文件的裁判可见行区间，调用 `SourceLedger.compute_unobserved_spans()` 生成 `judge-visible L... / total N; unobserved: L...`。
   * 裁判提示词严格区分**直接冲突**（已见源码逻辑与规则明确相反 → 必判 `CONTRADICTED`）与**缺失证伪**（断言“未实现某校验/拦截”但文件存在未观察区间 → 判 `UNVERIFIABLE` 并输出最多 3 条 `unsupported_clauses`）。
3. **正文一致性核验（`SRS_BODY`）与增量复审**：
   * 首批次同步核验 `sub_use_cases` 摘要、字段规则与按钮逻辑是否存在直接代码矛盾（`SEMANTIC_BODY_CONTRADICTION`）。
   * 局部补丁后的复审直接复用未变更规则的 `SUPPORTED` 裁决；若修改了正文或上轮存在 `SEMANTIC_BODY_CONTRADICTION`，强制触发 `SRS_BODY` 复审（附带最多 12 条参考规则切片）。
4. **容错与防漏判**：
   * 单批发生截断或解析失败时，先自动切换 `reasoning_effort="none"` 重试 1 次；仍失败则拆分「纯规则批」与「纯正文批」，纯规则批继续递归二分拆批，仅单条仍失败或遇 `GatewayRequestError` 时局部降级（`degraded=True`）；
   * 任何未被模型返回裁决的规则均由系统自动回填为 `omitted=True`（`UNVERIFIABLE`），并在 `run_summary.json` 中计入 `semantic_incomplete_pages`。

---

## 五、交付隔离与内容寻址断点续跑

* **交付隔离闸门（`store/repository.py`）**：`AssetRepository.persist_incremental()` 仅允许 `agent_metadata["critic_passed"] == True` 的资产写入 `features/<name>.md` 与 `.json`；未通过资产写入 `drafts/<sha256(key)>.json`（墓碑文件），并自动撤回该入口历史已发布的 `features/*` 文件，防止脏资产混入汇总 `all_test_cases.json` 与 `test_cases_matrix.csv`。
* **内容寻址 `--resume`（`pipeline.py`）**：跳过已交付入口需同时满足：
  1. `critic_passed is True` 且 `critic_gate_version == CRITIC_GATE_VERSION`（当前 `"5"`）；
  2. 目标 `features/*.md` 文件存在且内容非空（`srs` 模式有规则、`full` 模式有用例）；
  3. `profile_hash` 与当前 `.casebuilder.yml` 指纹一致；
  4. `evidence_hashes` 中记录的全部已观察源码文件 SHA256[:12] 均未发生变化。
