# 便携式原子规则包、内核去定制化与闭环规则学习方案

> 目标基线：`star20245/gemini` 主干（截至第一波全量实测基线 `c0cd0b5e` 与第二波方案 `docs/12`，2026-12-06）  
> 实施策略：**先落契约迁出硬编码，再接带微回放门禁的产后学习闭环**。不新增独立数据库或重型存储，直接复用 `.casebuilder.yml`（`case_builder/profile/`）与现有 `all_test_cases.json` / `drafts/*.json` 运行轨迹，实现“内核零栈特化 + 实证闭环自学习 + 跨项目原子复用”。

---

## 一、问题背景与重构动机

在 Phase 7 收敛（`a5f7249`）之后，仓库已形成清晰的主干骨架：`VerifiedFactStore`（`.casebuilder/facts.json`）只保存强指纹事实，`.casebuilder.yml`（`ProjectDialectProfile`）负责声明式方言配置，`EvidenceContext` 与 `CriticValidator` 负责通用实证门禁。

但在后续高强度实测与排障（`7a394d5`、`6cdcdb5`）中，为了压制高频误杀与上下文膨胀，核心代码重新渗入了三类问题：

1. **栈定制硬编码渗入中立内核**：
   - `case_builder/agent/semantic_verifier.py` 中的 `_extract_ui_template_context()` 硬编码了 Vue 的 `### 组件模板`、`computed:`、`:disabled=` 等提取正则；系统 Prompt 硬编码了 Vue `:disabled` 与 Java `@OperateLog(riskLevel = RiskLevel.LOW)` 防误杀条款。
   - `case_builder/client/vue_adapter.py` 中硬编码了目录白名单（`/common/`、`/components/`、`/shared/`、`/widgets/`）及项目级辅助模块名（`common`、`workflow`、`base`）。
2. **项目特性与跨项目通用能力未分层**：
   - 某个项目踩出的有效经验要么写死在引擎源码里污染其他技术栈（如 Rust/Tauri、Python、React），要么散落在单项目的 `human_feedback.md` 中无法复用到新项目。
3. **产后日志与轨迹未形成实证闭环**：
   - `agent_metadata.critic_history`（含每轮 `finding_codes`、`issues`、`warnings`）与 `semantic_verdicts` 已经完整落盘，但仅用于离线体检打印（`INV-06`）；若简单地把报错日志自动写成 Prompt 塞回模型，又会面临**未验证回归风险**、**裁判自我放水风险**以及**规则生命周期震荡**（有效规则因消除了报错而被误判过时淘汰）三大陷阱。

---

## 二、总体架构：原子规则包 + 微回放闭环学习飞轮

核心思想：将所有**技术栈惯例、项目方言与产后长错规则**收口为细粒度、可组合的声明式 YAML 规则包（`presets/*.yml` + `.casebuilder.yml`），核心引擎只按当前页特征（`when`）零噪音按需消费；所有产后学习产出的候选规则，必须通过**微回放门禁**（运动员）或**证据对账卡人工审批**（裁判）才能准入生效。

![双层记忆与长错规则蒸馏数据流全景图](assets/portable-profile-dataflow.svg)

### 五条架构红线
1. **内核零栈特化**：`semantic_verifier.py`、`investigator.py`、`critic.py` 中不保留任何具体框架标签、注解名或项目目录名硬编码。
2. **零噪音按需注入**：所有补充上下文、裁判护栏与长错避坑规则均声明 `when` 触发条件（文件扩展名或源码正则）；当前页面未命中时 **0 字符注入**，避免跨栈 Prompt 污染与 Token 浪费。
3. **运动员与裁判权限隔离（防作弊红线）**：
   - `chronic_lessons`（面向 `Investigator` 运动员）：允许由 `learn` 提炼并在通过**微回放门禁**后生效，帮助首轮少踩坑，**绝不放宽任何 Critic / SemanticVerifier 门禁**。
   - `judge_guardrails`（面向 `SemanticEvidenceVerifier` 裁判）：`learn` 即使识别出疑似误杀，也**只能写入 `pending_guardrails`（附带 3 组实证对账样本，默认不生效）**，必须经人工三选一裁决后才能迁入 `judge_guardrails`，从机制上杜绝系统自我放水刷分。
4. **实证准入与科学退役（消除衰减悖论）**：
   - **禁止使用 `idle_runs` 计数淘汰**：一条规则极其有效时，日志里报错数自然降为 `0`，按“未复现次数”自动关闭会误杀最有效的规则，导致“注入 → 消失 → 淘汰 → 复发”的震荡死循环。
   - **采用 `born_under` + 消融体检退役**：每条规则记录诞生时的模型与触发样本；平时保持稳定生效，仅在升级模型或定期清理时执行 `code2req learn --prune-ablation`，在历史样本上临时关闭该规则做消融对比——**关掉后模型自己能一次做对，才说明模型变强、允许光荣退役；关掉后立刻复发，则证明仍是刚需必须保留**。
5. **100% 向后兼容**：目标仓库无 `.casebuilder.yml` 时，自动按探测到的技术栈加载对应原子预设，保持现有单测与 4 套黄金基准仓（`golden_fixtures`）行为一致。

---

## 三、统一声明式契约设计（`case_builder/profile/`）

### 3.1 `ProjectDialectProfile` Schema 扩展（`case_builder/profile/schema.py`）

在现有 `ProjectDialectProfile` 基础上，新增顶层 `extends`、补充 `UIExtractionSection` 两个参数字段，并新增 `VerificationSection`：

```python
class ContextExtractorRule(LLMBaseModel):
    """声明式补充观测视野（一期用于迁出硬编码正则，二期可无缝升级为 AST 语义闭包）"""
    id: str
    when_ext: List[str] = Field(default_factory=list)       # 如 [".vue"]
    when_regex: str = ""                                    # 可选源码正则触发条件
    section_titles: List[str] = Field(default_factory=list) # 如 ["组件模板"]
    line_patterns: List[str] = Field(default_factory=list)  # 如 ["\\bcomputed\\s*:", ":disabled\\s*="]
    max_block_chars: int = 1400
    max_lines: int = 20
    enabled: bool = True


class GuardrailSampleCase(LLMBaseModel):
    """人工审批 30 秒对账样本（避免人类对着抽象 YAML 规则盲批）"""
    entry: str = ""                # 页面标题或路由路径
    rule_claim: str = ""           # 模型产出的业务规则/正文断言
    source_excerpt: str = ""       # 核对到的磁盘源码原句（<= 300 字）
    critic_reason: str = ""        # 裁判当时的驳回理由


class JudgeGuardrailRule(LLMBaseModel):
    """裁判防视野缺失/元数据误杀准则（仅约束推理前提，不豁免真实逻辑矛盾）"""
    id: str
    applies_to: List[str] = Field(default_factory=lambda: ["SEMANTIC_RULE", "SRS_BODY"])
    when_ext: List[str] = Field(default_factory=list)
    when_regex: str = ""
    rule: str
    sample_cases: List[GuardrailSampleCase] = Field(default_factory=list)  # pending 阶段最多附 3 条对账样本
    born_model: str = ""
    portable: bool = True
    enabled: bool = True


class ChronicLessonRule(LLMBaseModel):
    """经日志聚类与微回放验证的高频长错避坑规则（仅注入 Investigator，绝不放宽裁判）"""
    id: str
    finding_code: str = ""                 # 如 SEMANTIC_UNVERIFIABLE / ANCHOR_LINE_UNOBSERVED
    when_ext: List[str] = Field(default_factory=list)
    when_regex: str = ""
    scope: str = "*"                       # "*" 全局，或路由/目录前缀
    rule: str                              # <= 60 字凝练动作指引
    hits: int = 1                          # 历史累计命中页数
    born_model: str = ""                   # 规则诞生时的模型标识（供模型升级后消融体检）
    verified_by_replay: bool = False       # 是否已通过微回放门禁实证提效
    replay_entries: List[str] = Field(default_factory=list)  # 冻结的典型触发入口，供消融退役复测
    portable: bool = False
    enabled: bool = True


class VerificationSection(LLMBaseModel):
    context_extractors: List[ContextExtractorRule] = Field(default_factory=list)
    judge_guardrails: List[JudgeGuardrailRule] = Field(default_factory=list)
    pending_guardrails: List[JudgeGuardrailRule] = Field(default_factory=list)  # 运行期严格忽略，仅供人工裁决
    rejected_guardrail_ids: List[str] = Field(default_factory=list)             # 人工确认为真 Bug 的负样本 ID，防止重复推荐
    chronic_lessons: List[ChronicLessonRule] = Field(default_factory=list)
```

同时在现有 `UIExtractionSection` 中补充两项原硬编码在 `vue_adapter.py` 中的配置：
- `shared_widget_dirs: List[str] = Field(default_factory=list)`（迁入原子预设 `vue-routing.yml`：`["/common/", "/components/", "/shared/", "/widgets/"]`）
- `shared_helper_api_modules: List[str] = Field(default_factory=list)`（原子预设仅放通用名 `["common", "base"]`，项目特有的如 `"workflow"` 由 `profile` 写入单项目 `.casebuilder.yml`）

顶层 `ProjectDialectProfile` 新增：
- `extends: List[str] = Field(default_factory=list)`：支持原子预设名（如 `vue-routing`、`vue-template-state`、`java-spring-audit`）、便捷组合名（如 `vue`、`java_spring`）、用户级共享目录 `~/.casebuilder/presets/<name>.yml` 或相对路径 YAML。
- `verification: VerificationSection = Field(default_factory=VerificationSection)`。

### 3.2 细粒度原子预设包与 `extends` 合并语义（`case_builder/profile/loader.py`）

为了避免“一个巨型 `vue.yml` 捆绑所有特例、子项目写一堆 `enabled: false`”的配置地狱，内置预设按**单一关注点拆分为原子文件**：

```text
case_builder/profile/presets/
├── vue-routing.yml          # 仅管共享组件目录白名单与通用辅助模块
├── vue-template-state.yml   # 仅管 Vue 模板/禁用绑定上下文提取与防反推护栏
├── java-spring-audit.yml    # 仅管 @OperateLog 等审计日志元数据防误杀护栏
├── vue.yml                  # 轻量组合包：extends: [vue-routing, vue-template-state]
└── java_spring.yml          # 轻量组合包：extends: [java-spring-audit]
```

**合并与解析规则**：
1. **解析顺序**：按 `extends` 声明顺序依次加载父级预设（防环检测，最大继承深度 3），最后覆盖加载当前项目 `.casebuilder.yml`。
2. **列表合并规则**：
   - 字符串列表（`gateway_prefixes`、`shared_widget_dirs`、`shared_helper_api_modules`、`rejected_guardrail_ids`）：保序去重合并。
   - 带 `id` 的规则列表（`context_extractors`、`judge_guardrails`、`chronic_lessons`）：按 `id` 覆写合并；子项目可按单一原子预设按需引入，也可通过同 `id` + `enabled: false` 精准关闭单条规则。
3. **预设查找优先级**：相对路径 > `~/.casebuilder/presets/<name>.yml`（团队/个人共享层）> `case_builder/profile/presets/<name>.yml`（引擎内置层）。

**原子预设示例：**

`case_builder/profile/presets/vue-template-state.yml`
```yaml
verification:
  context_extractors:
    - id: vue_template_and_disabled_bindings
      when_ext: [".vue"]
      section_titles: ["组件模板"]
      line_patterns:
        - "\\bcomputed\\s*:"
        - "Disabled\\s*\\("
        - "unavailable\\s*\\("
        - ":disabled\\s*="
      max_block_chars: 1400
      max_lines: 20

  judge_guardrails:
    - id: vue_no_reverse_infer_disabled_without_template
      applies_to: ["SEMANTIC_RULE", "SRS_BODY"]
      when_ext: [".vue"]
      rule: "若未提供 <template> 或 computed 禁用绑定源码，严禁仅因事件处理函数内部存在防御性拦截分支（如 if (!x) return）就反推前端按钮未做 :disabled 置灰而判 CONTRADICTED。"
      portable: true
```

`case_builder/profile/presets/java-spring-audit.yml`
```yaml
verification:
  judge_guardrails:
    - id: java_operate_log_not_biz_risk
      applies_to: ["SEMANTIC_RULE", "SRS_BODY"]
      when_regex: "@OperateLog\\b"
      rule: "仅依据真实控制流、边界校验、状态流转与权限拦截判定矛盾；严禁仅凭 @OperateLog(riskLevel=...) 审计日志注解元数据否定业务需求中对删除/不可逆操作的风险提示。"
      portable: true
```

---

## 四、核心引擎去定制化与按需消费改造

### 4.1 统一规则匹配器（`case_builder/profile/matcher.py`）
提供极简纯函数（约 60 行）：
- `match_when(rule, observed_files, source_corpus, route_path="") -> bool`：
  - `enabled` 为 `False` 直接跳过；
  - 若配置了 `when_ext`，要求 `observed_files` 中至少 1 个文件匹配后缀；
  - 若配置了 `when_regex`，要求 `source_corpus` 命中该正则；
  - 若配置了 `scope`（非 `*`），要求命中当前 `route_path` 或组件路径前缀。
- `extract_supplemental_context(extractors, observed_files, source_corpus, max_chars=3000) -> str`：通用化实现原 `_extract_ui_template_context` 的章节抓取 + 特征行抽取逻辑。

### 4.2 三个核心模块的精准瘦身
1. **`case_builder/agent/semantic_verifier.py`**：
   - 删除硬编码的 `_extract_ui_template_context` 具体正则与 Prompt 中的 Vue `:disabled` / Java `@OperateLog` 条款；
   - `EvidenceContext` 携带解析后的 `dialect_profile`；
   - `SemanticEvidenceVerifier._prepare()` 调用 `extract_supplemental_context()` 动态生成补充观测上下文（保持 payload 键名 `ui_template_context` 兼容既有测试）；
   - 在 `SEMANTIC_VERIFIER_SYSTEM_PROMPT` 与 `SRS_BODY_VERIFIER_SYSTEM_PROMPT` 尾部按需拼接当前页命中的 `judge_guardrails`（最多 5 条，上限 800 字；无命中时不追加任何字符；**严格忽略 `pending_guardrails`**）。
2. **`case_builder/client/vue_adapter.py`**：
   - 将 `_is_shared_widget` 的目录集合与 `is_shared_helper_mod` 的模块名集合改为读取 `self.dialect_profile.ui_extraction`，未配置时退回内置 `vue-routing` 默认集（不含项目特化的 `workflow`）。
3. **`case_builder/agent/investigator.py`**：
   - 在 `_prepare_investigation()` 组装初始 Prompt 时，按 `match_when()` 筛选命中的 `chronic_lessons`（按 `hits` 降序，最多 5 条，总长 ≤ 1000 字），以 `【本项目高频避坑规范】` 区块注入，不混入 `source_corpus`（避免污染角色/锚点核查）。

---

## 五、前置显性扫描与产后闭环学习飞轮

### 5.1 前置显性扫描增强（`case_builder/profile/profiler.py`）
在现有 `code2req profile` 的 `_heuristic_detect()` 中新增 3 个零 LLM 确定性探针：
1. **技术栈自动匹配原子预设**：
   - 前端检出 `.vue` → 挂载 `vue-routing`、`vue-template-state`；
   - 后端检出 `@OperateLog` 等审计切面注解 → 挂载 `java-spring-audit`（仅在源码真实存在对应特征时按需挂载，不再无脑挂全家桶）；
   - 检出 `src-tauri/` + `.tsx` → 预留 `react-tauri` 扩展位。
2. **高频未调用公共 API 辅助模块探测**：
   - 统计跨 `>= 5` 个组件被命名导入但在组件体/模板中调用率为 `0` 的 `src/api/*.js|ts` 文件名（如 `workflow`），自动写入单项目 `ui_extraction.shared_helper_api_modules`。
3. **后端高频横切注解探测**：
   - 统计出现在 `>= 5` 个 Controller 方法上的非路由、非鉴权注解（如 `@OperateLog`、`@Log`），记入探测摘要，辅助团队确认是否需要对应护栏。

### 5.2 产后轨迹学习、微回放门禁与消融退役（新增 `case_builder/profile/learner.py` + CLI `learn`）

新增子命令（覆盖学习、微回放验证、消融退役与跨项目晋升四类高频动作）：
```bash
# 1. 从运行产物与草稿中挖矿长错规则，并自动执行微回放门禁验证后写入 .casebuilder.yml
python run_builder.py learn --project /path/to/repo --assets output_cases/all_test_cases.json --verify --write

# 2. 模型升级后执行消融体检：在历史 replay_entries 上验证既有规则是否仍为刚需，淘汰已过时拐杖
python run_builder.py learn --project /path/to/repo --prune-ablation --write

# 3. 将本项目验证有效的通用规则晋升到跨项目原子预设包（默认写入 ~/.casebuilder/presets/<name>.yml）
python run_builder.py learn --project /path/to/repo --promote vue_button_anchor_pair --to vue-template-state
```

执行流水线（5 步闭环）：
1. **全轨迹采集（聚焦“首败 → 修通”金矿）**：
   - 复用 `audit/probes.py` 的 `_telemetry_assets()` 同时加载 `all_test_cases.json` 与 `drafts/*.json`；
   - 提取两类样本：
     - **已修复跌倒轨迹**：`critic_history[0].passed == False` 但最终 `critic_passed == True`（天然自带“错因 + 正确改法”对照）；
     - **高频残余告警与终败**：`SEMANTIC_UNVERIFIABLE`、`SEMANTIC_CONTRADICTION`、`SEMANTIC_BODY_CONTRADICTION`、`ANCHOR_LINE_UNOBSERVED`，以及 Wave-2 落地后的 `RULE_LINT_*` 与 `unsupported_clauses`。
2. **确定性长错聚类（0 次 LLM）**：
   - 按 `(finding_code, 主锚点文件扩展名, 归一化错误模式)` 聚合；
   - 仅保留命中 **至少 3 个不同页面** 的长错簇（过滤单页偶发错），取 Top-5 簇，并过滤已存在于 `rejected_guardrail_ids` 中的历史负样本。
3. **一次轻量归纳 + 权限分流**：
   - 非 `--offline` 模式仅发起 **1 次**低成本结构化 LLM 调用（`temperature=0.0`），将 Top-5 簇归纳为 ≤ 60 字动作指引，并分流：
     - 编写/锚定习惯问题 → 候选 `ChronicLessonRule`（附 `born_model` 与最多 5 个 `replay_entries`）；
     - 疑似裁判误杀问题 → 写入 `pending_guardrails`（`enabled=false`），同时**自动抽取最多 3 组 `GuardrailSampleCase`（`entry` / `rule_claim` / `source_excerpt` / `critic_reason`）**，生成 30 秒人工对账卡。
4. **微回放门禁（`--verify`，将开环升级为实证闭环）**：
   - 对每条候选 `ChronicLessonRule`，冻结该簇最具代表性的 **3 个触发页面 + 2 个已首过的金丝雀页面**，使用注入该候选规则的临时配置仅重跑这 5 个页面（同步复用当前 `--model`）；
   - **准入标准（缺一不可）**：
     1. 触发页的 Critic 首过数或目标 `finding_code` 命中率严格改善；
     2. 2 个金丝雀页面 **0 退化**（保持首过且实证率不下降）；
     3. 未引入任何新的 `SEMANTIC_CONTRADICTION`；
   - 仅通过微回放门禁的候选规则标记 `verified_by_replay=true` 并写入 `.casebuilder.yml`；未开启 `--verify` 时可输出预览报告供审阅，或以 `--no-verify` 显式离线写入。
5. **人工 30 秒裁决、消融退役与跨项目晋升**：
   - **裁判护栏三选一裁决**：人工阅读 `pending_guardrails[].sample_cases` 后可明确裁决：① 确认为误杀 → 迁入 `judge_guardrails`；② 实为运动员写得不严谨 → 改写进 `chronic_lessons`；③ 裁判抓对了真 Bug → ID 记入 `rejected_guardrail_ids`，后续 `learn` 不再重复骚扰。
   - **消融退役（`--prune-ablation`）**：切换至新一代模型后，遍历 `born_model != current_model` 的 `chronic_lessons`，在其冻结的 `replay_entries` 上临时置 `enabled=false` 重跑——若关闭后仍全数首过，自动将该规则退役（`enabled: false`）；若原错复发，则更新 `born_model` 为当前模型继续保留。
   - **跨项目晋升（`--promote`）**：校验目标规则不含项目私有路径（如 `src/views/...`）、具体表名或业务专有名词，通过后写入 `~/.casebuilder/presets/<preset>.yml`（或 `--builtin` 写入 `case_builder/profile/presets/<preset>.yml`）。

---

## 六、演进路线图与验收门禁（兼顾短期落地与长期理想态）

本方案与 `docs/12-wave2-rule-lint-and-stage2-invalidation.md` 上下游正交互补，分 4 个渐进式里程碑交付，并明确预留下一阶段向 **AST 语义闭包打包器** 演进的扩展接口：

| 阶段 | 核心文件 | 验收标准 |
| :--- | :--- | :--- |
| **Step 1：原子预设包与 `extends` 加载** | `profile/schema.py`、`profile/loader.py`、新增 `profile/presets/{vue-routing,vue-template-state,java-spring-audit,vue,java_spring}.yml` | 支持细粒度原子预设与多层 `extends` 合并、按 `id` 覆写与 `enabled: false` 禁用；无 `.casebuilder.yml` 时 100% 兼容。 |
| **Step 2：内核去硬编码 + 按 `when` 消费** | 新增 `profile/matcher.py`，改造 `semantic_verifier.py`、`vue_adapter.py`、`investigator.py`、`analyzer.py` | 源码检查确认 `semantic_verifier.py` 中不再出现 `@OperateLog` / `:disabled` / `组件模板` 硬编码；非 Vue/Java 页面 Prompt 中 0 注入无关护栏；`pytest -q` 与 `golden_fixtures`（4/4）全绿。 |
| **Step 3：前置扫描 + `learn` 闭环与微回放** | `profile/profiler.py`、新增 `profile/learner.py`、`cli.py` | 单元测试覆盖：① `profile` 按特征自动生成原子 `extends` 与辅助模块；② `learn` 聚出 `>=3` 页长错规则并附 `replay_entries` / `born_model`；③ `--verify` 拦截导致金丝雀退化的有害规则；④ `pending_guardrails` 自动携带 ≤3 条 `sample_cases` 且运行期严格忽略；⑤ `--prune-ablation` 仅在关闭规则后仍首过时退役；⑥ `--promote` 拒绝含私有路径的规则。 |
| **Step 4：衔接 Wave-2 与二期 AST 证据闭包** | 先按 `docs/12` 落地 `rule_lint.py`、`unsupported_clauses`、Stage 2 签名失效重跑；二期将 `context_extractors` 从 Markdown 语料正则升级为基于 Tree-sitter / CodeGraph 的 **Evidence Closure Packer**（自动打包符号定义 + 同文件常量 + UI 绑定 + 非行为注解打标） | 在 EntKnowledgeBase 12 页 / 62 页及至少 1 个非 Vue/Java 仓库（如 React+Tauri）上验证：无回归、零跨栈污染、孤儿用例引用数为 `0`，且二期闭包上线后自然淘汰大部分视野类护栏。 |
