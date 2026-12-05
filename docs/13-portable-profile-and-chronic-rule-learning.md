# 便携式栈规则包、内核去定制化与产后长错规则学习闭环设计方案

> 目标基线：`star20245/gemini` 主干（截至第一波全量实测基线 `c0cd0b5e` 与第二波方案 `docs/12`，2026-12-05）  
> 实施策略：**先落契约再迁出硬编码，后接产后学习闭环**。不新增独立数据库或重型存储，直接复用 `.casebuilder.yml`（`case_builder/profile/`）与现有 `all_test_cases.json` / `drafts/*.json` 运行轨迹，实现“内核零栈特化 + 单项目自学习 + 跨项目可复用”。

---

## 一、问题背景与重构动机

在 Phase 7 收敛（`a5f7249`）之后，仓库已形成清晰的主干骨架：`VerifiedFactStore`（`.casebuilder/facts.json`）只保存强指纹事实，`.casebuilder.yml`（`ProjectDialectProfile`）负责声明式方言配置，`EvidenceContext` 与 `CriticValidator` 负责通用实证门禁。

但在后续高强度实测与排障（`7a394d5`、`6cdcdb5`）中，为了压制高频误杀与上下文膨胀，核心代码重新渗入了三类问题：

1. **栈定制硬编码渗入中立内核**：
   - `case_builder/agent/semantic_verifier.py` 中的 `_extract_ui_template_context()` 硬编码了 Vue 的 `### 组件模板`、`computed:`、`:disabled=` 等提取正则；系统 Prompt 硬编码了 Vue `:disabled` 与 Java `@OperateLog(riskLevel = RiskLevel.LOW)` 防误杀条款。
   - `case_builder/client/vue_adapter.py` 中硬编码了目录白名单（`/common/`、`/components/`、`/shared/`、`/widgets/`）及项目级辅助模块名（`common`、`workflow`、`base`）。
2. **项目特性与跨项目通用能力未分层**：
   - 某个项目踩出的有效经验（如 Vue 按钮模板绑定、Spring 审计注解非业务风险）要么写死在引擎源码里污染其他技术栈（如 Rust/Tauri、Python、React），要么散落在单个项目的 `human_feedback.md` 中无法复用到新项目。
3. **产后日志与轨迹未反哺配置**：
   - `agent_metadata.critic_history`（含每轮 `finding_codes`、`issues`、`warnings`）与 `semantic_verdicts` 已经完整落盘，但目前仅用于离线体检打印（`INV-06`），尚未沉淀出跨多页反复触发的“长错规则（Chronic Lessons）”。

---

## 二、总体架构：ESLint 式两级规则包 + 轨迹挖矿闭环

核心思想：将所有**技术栈惯例、项目方言与产后长错规则**统一收口为可继承的声明式 YAML 规则包（`presets/*.yml` + `.casebuilder.yml`），核心引擎只按当前页特征（`when`）按需消费契约。

```mermaid
flowchart LR
    subgraph Shared["跨项目复用层 (内置 presets/ + 用户共享目录)"]
        P1["presets/vue.yml"]
        P2["presets/java_spring.yml"]
        P3["presets/react_tauri.yml"]
    end

    subgraph Project["单项目私有层 (.casebuilder.yml)"]
        CFG["extends: [vue, java_spring]\n+ 前置静态探测方言 (profile)\n+ 本项目长错规则 (chronic_lessons)\n+ 待审裁判护栏 (pending_guardrails)"]
    end

    subgraph Runtime["栈无关核心引擎 (按 when 零噪音按需注入)"]
        AD["Adapter / Analyzer\n只消费 profile 参数"]
        INV["AgenticInvestigator\n注入命中 chronic_lessons"]
        VER["SemanticEvidenceVerifier\n执行 context_extractors + judge_guardrails"]
    end

    subgraph Feedback["产后日志挖矿闭环 (code2req learn)"]
        LOG["all_test_cases.json + drafts/*.json\n首轮驳回→二轮修过轨迹 + 终败记录"]
        MINE["确定性聚类 (>=3页长错簇)\n1 次轻量归纳 + 自动衰减淘汰"]
    end

    Shared -- "extends 继承合并" --> CFG
    CFG --> Runtime
    Runtime --> LOG --> MINE
    MINE -- "自动写回 chronic_lessons\n疑似误杀挂入 pending_guardrails" --> CFG
    MINE -. "便携校验通过后 --promote" .-> Shared
```

### 四条架构红线
1. **内核零栈特化**：`semantic_verifier.py`、`investigator.py`、`critic.py` 中不保留任何具体框架标签、注解名或项目目录名硬编码。
2. **零噪音按需注入**：所有补充上下文、裁判护栏与长错避坑规则均声明 `when` 触发条件（文件扩展名或源码正则）；当前页面未命中时 **0 字符注入**，避免跨栈 Prompt 污染与 Token 浪费。
3. **运动员与裁判权限隔离（防作弊红线）**：
   - `chronic_lessons`（面向 `Investigator` 运动员）：允许由 `learn` 自动沉淀并生效，帮助首轮少踩坑，**绝不放宽任何 Critic / SemanticVerifier 门禁**。
   - `judge_guardrails`（面向 `SemanticEvidenceVerifier` 裁判）：`learn` 即使识别出疑似误杀，也**只能写入 `pending_guardrails`（默认不生效）**，必须经人工审阅后手动迁入 `judge_guardrails`，从机制上杜绝系统自我放水刷分。
4. **100% 向后兼容**：目标仓库无 `.casebuilder.yml` 时，自动按探测到的技术栈加载对应内置预设，保持现有单测与 4 套黄金基准仓（`golden_fixtures`）行为一致。

---

## 三、统一声明式契约设计（`case_builder/profile/`）

### 3.1 `ProjectDialectProfile` Schema 扩展（`case_builder/profile/schema.py`）

在现有 `ProjectDialectProfile` 基础上，仅新增顶层 `extends` 字段、补充 `UIExtractionSection` 两个参数字段，并新增 `VerificationSection`：

```python
class ContextExtractorRule(LLMBaseModel):
    """声明式补充观测视野（取代硬编码的 _extract_ui_template_context）"""
    id: str
    when_ext: List[str] = Field(default_factory=list)       # 如 [".vue"]
    when_regex: str = ""                                    # 可选源码正则触发条件
    section_titles: List[str] = Field(default_factory=list) # 如 ["组件模板"]
    line_patterns: List[str] = Field(default_factory=list)  # 如 ["\\bcomputed\\s*:", ":disabled\\s*="]
    max_block_chars: int = 1400
    max_lines: int = 20
    enabled: bool = True


class JudgeGuardrailRule(LLMBaseModel):
    """裁判防视野缺失/元数据误杀准则（仅约束推理前提，不豁免真实逻辑矛盾）"""
    id: str
    applies_to: List[str] = Field(default_factory=lambda: ["SEMANTIC_RULE", "SRS_BODY"])
    when_ext: List[str] = Field(default_factory=list)
    when_regex: str = ""
    rule: str
    portable: bool = True
    enabled: bool = True


class ChronicLessonRule(LLMBaseModel):
    """产后日志沉淀的高频长错避坑规则（仅注入 Investigator，绝不放宽裁判）"""
    id: str
    finding_code: str = ""                 # 如 SEMANTIC_UNVERIFIABLE / ANCHOR_LINE_UNOBSERVED
    when_ext: List[str] = Field(default_factory=list)
    when_regex: str = ""
    scope: str = "*"                       # "*" 全局，或路由/目录前缀
    rule: str                              # <= 60 字凝练动作指引
    hits: int = 1                          # 历史累计命中页数
    idle_runs: int = 0                     # 连续未再触发的运行轮次（>= 2 自动休眠）
    evidence_entries: List[str] = Field(default_factory=list)
    portable: bool = False
    enabled: bool = True


class VerificationSection(LLMBaseModel):
    context_extractors: List[ContextExtractorRule] = Field(default_factory=list)
    judge_guardrails: List[JudgeGuardrailRule] = Field(default_factory=list)
    pending_guardrails: List[JudgeGuardrailRule] = Field(default_factory=list)  # 运行期严格忽略，仅供人工审批
    chronic_lessons: List[ChronicLessonRule] = Field(default_factory=list)
```

同时在现有 `UIExtractionSection` 中补充两项原硬编码在 `vue_adapter.py` 中的配置：
- `shared_widget_dirs: List[str] = Field(default_factory=list)`（默认迁入 `presets/vue.yml`：`["/common/", "/components/", "/shared/", "/widgets/"]`）
- `shared_helper_api_modules: List[str] = Field(default_factory=list)`（`presets/vue.yml` 默认仅放通用名 `["common", "base"]`，项目特有的如 `"workflow"` 由 `profile` 写入单项目 `.casebuilder.yml`）

顶层 `ProjectDialectProfile` 新增：
- `extends: List[str] = Field(default_factory=list)`：支持内置预设名（如 `vue`、`java_spring`、`react_tauri`）、用户级共享目录 `~/.casebuilder/presets/<name>.yml` 或相对路径 YAML。
- `verification: VerificationSection = Field(default_factory=VerificationSection)`。

### 3.2 `extends` 继承与合并语义（`case_builder/profile/loader.py`）

1. **解析顺序**：按 `extends` 声明顺序依次加载父级预设（防环检测，最大继承深度 3），最后覆盖加载当前项目 `.casebuilder.yml`。
2. **列表合并规则**：
   - 字符串列表（如 `gateway_prefixes`、`shared_widget_dirs`、`shared_helper_api_modules`）：保序去重合并。
   - 带 `id` 的规则列表（`context_extractors`、`judge_guardrails`、`chronic_lessons`）：按 `id` 覆写合并；子项目可通过声明同 `id` 且 `enabled: false` 精准关闭父预设中的某条规则。
3. **预设查找优先级**：相对路径 > `~/.casebuilder/presets/<name>.yml`（团队/个人共享层）> `case_builder/profile/presets/<name>.yml`（引擎内置层）。

### 3.3 内置跨项目预设包示例

**`case_builder/profile/presets/vue.yml`**
```yaml
ui_extraction:
  shared_widget_dirs: ["/common/", "/components/", "/shared/", "/widgets/"]
  shared_helper_api_modules: ["common", "base"]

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

**`case_builder/profile/presets/java_spring.yml`**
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
   - `EvidenceContext` 携带解析后的 `dialect_profile`（或已匹配的 `verification_policy`）；
   - `SemanticEvidenceVerifier._prepare()` 调用 `extract_supplemental_context()` 动态生成 `ui_template_context`（保持 payload 键名兼容，或升级为 `supplemental_context` 并兼容旧测试）；
   - 在 `SEMANTIC_VERIFIER_SYSTEM_PROMPT` 与 `SRS_BODY_VERIFIER_SYSTEM_PROMPT` 尾部按需拼接当前页命中的 `judge_guardrails`（最多 5 条，上限 800 字；无命中时不追加任何字符）。
2. **`case_builder/client/vue_adapter.py`**：
   - 将 `_is_shared_widget` 的目录集合与 `is_shared_helper_mod` 的模块名集合改为读取 `self.dialect_profile.ui_extraction`，未配置时退回内置 `vue` 预设默认集（不含项目特化的 `workflow`）。
3. **`case_builder/agent/investigator.py`**：
   - 在 `_prepare_investigation()` 组装初始 Prompt 时，按 `match_when()` 筛选命中的 `chronic_lessons`（按 `hits` 降序，最多 5 条，总长 ≤ 1000 字），以 `【本项目高频避坑规范】` 区块注入，不混入 `source_corpus`（避免污染角色/锚点核查）。

---

## 五、前置显性扫描与产后长错规则学习闭环

### 5.1 前置显性扫描增强（`case_builder/profile/profiler.py`）
在现有 `code2req profile` 的 `_heuristic_detect()` 中新增 3 个零 LLM 确定性探针：
1. **技术栈自动匹配 `extends`**：
   - 前端检出 `.vue` → 挂载 `vue`；
   - 后端检出 Spring 注解（`@RestController` / `@RequestMapping`）或 `pom.xml` → 挂载 `java_spring`；
   - 检出 `src-tauri/` + `.tsx` → 挂载 `react_tauri`。
2. **高频未调用公共 API 辅助模块探测**：
   - 统计跨 `>= 5` 个组件被命名导入但在组件体/模板中调用率为 `0` 的 `src/api/*.js|ts` 文件名（如 `workflow`），自动写入单项目 `ui_extraction.shared_helper_api_modules`。
3. **后端高频横切注解探测**：
   - 统计出现在 `>= 5` 个 Controller 方法上的非路由、非鉴权注解（如 `@OperateLog`、`@Log`），记入探测摘要，辅助团队确认是否需要对应护栏。

### 5.2 产后日志长错规则挖矿（新增 `case_builder/profile/learner.py` + CLI `learn`）

新增子命令：
```bash
# 1. 从一轮构建产物与草稿中挖矿长错规则，并更新项目 .casebuilder.yml
python run_builder.py learn --project /path/to/repo --assets output_cases/all_test_cases.json --write

# 2. 将本项目验证有效的通用规则晋升到跨项目预设包（默认写入 ~/.casebuilder/presets/<name>.yml）
python run_builder.py learn --project /path/to/repo --promote vue_button_anchor_pair --to vue
```

执行流水线（严格 4 步）：
1. **全轨迹采集（不止看终败，更看“首败后修通”）**：
   - 复用 `audit/probes.py` 的 `_telemetry_assets()` 同时加载 `all_test_cases.json` 与 `drafts/*.json`；
   - 提取两类样本：
     - **已修复跌倒轨迹**：`critic_history[0].passed == False` 但最终 `critic_passed == True`（天然自带“怎么错 + 怎么改对”的对照信息）；
     - **高频残余告警与终败**：`SEMANTIC_UNVERIFIABLE`、`SEMANTIC_CONTRADICTION`、`SEMANTIC_BODY_CONTRADICTION`、`ANCHOR_LINE_UNOBSERVED`，以及 Wave-2 落地后的 `RULE_LINT_*` 与 `unsupported_clauses`。
2. **确定性长错聚类（0 次 LLM）**：
   - 按 `(finding_code, 主锚点文件扩展名, 归一化错误模式)` 聚合；
   - **长错准入门槛**：仅保留命中 **至少 3 个不同页面** 的簇（过滤单页偶发错），取 Top-5 簇。
3. **一次轻量归纳 + 裁判/运动员分流**：
   - 无 `--offline` 时，仅发起 **1 次**低成本结构化 LLM 调用（`temperature=0.0`），将 Top-5 簇归纳为 ≤ 60 字的动作指引，并判定分类：
     - 属于编写/锚定习惯问题 → 写入 `verification.chronic_lessons`（生效）；
     - 疑似裁判误杀问题 → **仅写入 `verification.pending_guardrails`（`enabled=false`，待人工审阅后才能迁入 `judge_guardrails`）**。
   - `--offline` 模式仅走确定性模板映射，不调用模型。
4. **生命周期防腐与跨项目晋升**：
   - **自动衰减**：每次运行 `learn`，未在本批日志中复现的既有 `chronic_lessons` 将 `idle_runs += 1`；当 `idle_runs >= 2` 时自动置 `enabled: false`（保留记录但停止注入，防止上下文陈旧膨胀）。
   - **跨项目晋升（`--promote`）**：校验目标规则不含项目私有路径（如 `src/views/...`）、具体表名或业务专有名词，通过后写入 `~/.casebuilder/presets/<preset>.yml`（或 `--builtin` 写入 `case_builder/profile/presets/<preset>.yml`），供所有同类新项目开箱继承。

---

## 六、与 Wave-2 方案的协同及分步实施计划

本方案与 `docs/12-wave2-rule-lint-and-stage2-invalidation.md` 属于**上下游正交互补关系**：
- 本方案把“栈定制与长错沉淀”收口到声明式配置层，让内核保持简洁可复用；
- Wave-2 的 `rule_lint` 四类静态告警与 `unsupported_clauses` 子句级缺口一旦上线，会直接为 `code2req learn` 提供高信噪比、结构化的聚类信号，大幅提升长错规则提炼精度。

### 实施步骤与验收门禁

| 阶段 | 核心文件 | 验收标准 |
| :--- | :--- | :--- |
| **Step 1：预设包与 `extends` 加载** | `profile/schema.py`、`profile/loader.py`、新增 `profile/presets/{vue,java_spring}.yml` | 支持多层 `extends` 合并、按 `id` 覆写与 `enabled: false` 禁用；无 `.casebuilder.yml` 时 100% 兼容。 |
| **Step 2：内核去硬编码 + 按 `when` 消费** | 新增 `profile/matcher.py`，改造 `semantic_verifier.py`、`vue_adapter.py`、`investigator.py`、`analyzer.py` | 源码检查确认 `semantic_verifier.py` 中不再出现 `@OperateLog` / `:disabled` / `组件模板` 硬编码；非 Vue/Java 页面 Prompt 中 0 注入无关护栏；`pytest -q` 与 `golden_fixtures`（4/4）全绿。 |
| **Step 3：前置扫描 + `learn` 闭环** | `profile/profiler.py`、新增 `profile/learner.py`、`cli.py` | 单元测试覆盖：① `profile` 自动生成 `extends` 与辅助模块；② `learn` 从首败→修通轨迹中聚出 `>=3` 页长错规则；③ 疑似误杀只进 `pending_guardrails` 不自动生效；④ 连续 2 轮未复现自动衰减；⑤ `--promote` 拒绝含私有路径的规则并成功晋升通用规则。 |
| **Step 4：回接 Wave-2 并实测对比** | 按 `docs/12` 落地 `rule_lint.py`、`unsupported_clauses`、Stage 2 签名失效重跑 | 在 EntKnowledgeBase 12 页 / 62 页及至少 1 个非 Vue/Java 仓库（如 React+Tauri）上验证：无回归、零跨栈污染、孤儿用例引用数为 `0`。 |
