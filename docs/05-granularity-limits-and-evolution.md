# `v3-clean` 架构深度分析报告：粒度、限额墙与演进路线

> **范围与基准**：本文档记录 `v3-clean@2e1f5d2` 时期的 62 页全量跑批基线、3 组对照实验复盘及原始演进路线；**文末第六节已更新 Step 2 重构（M1–M6）对各项演进目标的闭环状态**。

---

## 一、现状解剖：`v3-clean` 到底是怎么跑的？

很多人直觉会以为系统是**“按菜单发现页面 → 拆出表格/表单/按钮等资源 → 按资源独立请求生成 SRS 与用例”**。但 `v3-clean` 的真实架构是**以菜单入口（整页）为唯一调度粒度的线性管道**：

```mermaid
flowchart TD
    A["菜单/路由扫描 (ClientEntry)<br/>1 菜单页面 = 1 调度单元"] --> B["ContextBuilder 整页打包<br/>前端主文件+子组件 + CodeGraph 后端切片"]
    B --> C["后端 3 轮 Round-Robin 裁剪<br/>硬上限 18,000 chars / 树概览 60 行"]
    C --> D["Stage 1: AgentLoop (Explore -> Draft)<br/>单次输出 SrsDraftOutput (max_tokens=16384)"]
    D --> E{"Tier-1 Critic +<br/>Tier-2 SemanticVerifier"}
    E -- "驳回 (Patch 重试)" --> D
    E -- "通过" --> F{"prefix <= 140k chars?"}
    F -- "是 (60/62 页)" --> G["Stage 2: 复用 KV-cache 前缀<br/>单次调用 · Prompt 写死 6~10 条"]
    F -- "否 (2/62 页, 含知识文件库)" --> H["Stage 2 降级兜底 compact_srs<br/>丢弃 buttons/form_fields/api_contracts<br/>Prompt 写死 6~10 条"]
    G --> I["渲染 features/*.md & 导出 CSV/JSON"]
    H --> I
```

### 核心设计特征
1. **调度粒度**：以 `ClientEntry`（一个菜单路由入口）为最小并发与生成单元，不拆分页面内部子资源。
2. **上下文组装**：`SliceFormatter.format_backend_slices_detailed` 将该页面匹配到的全部后端路由按“写接口优先”排序，提取跨链路共享片段（4.9 节），再用 3 轮 Round-Robin 塞入 `18,000` 字符预算。
3. **Stage 1（SRS + 业务规则）**：单次 `AgentLoop` 一次性产出整页的 `sub_use_cases` + `api_contracts` + `table_schemas` + `business_rules`，随后经过确定性 Critic 与并发分批的 `SemanticEvidenceVerifier`。
4. **Stage 2（端到端测试用例）**：Stage 1 通过后，顺序追加 **1 次** LLM 请求，Prompt 与 Pydantic Schema 均写死 **`6~10 条`**。

---

## 二、62 页全量实测暴露的 4 个结构性瓶颈

对 `ekb_full62_v3_2e1_out` 全部 62 页做分布统计，呈现显著的 **80/20 长尾分布**：

| 指标（全库 62 页） | Min | P50（中位数） | P80 | P90 | Max | 合计 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **关联接口数** | 1 | 6 | 9 | 10 | **25**（知识文件库） | 362 |
| **子用例数** | 1 | 3 | 5 | 6 | **7**（标准问答列表） | 221 |
| **业务规则数** | 10 | 16 | 22 | 25 | **40**（巡检配置） | 1,157 |
| **测试用例数** | 10 | **10** | 11 | 12 | 14 | 650 |

> **关键事实**：80% 的页面（50/62 页）规模适中（≤ 9 接口、≤ 5 子用例），整页模式跑得非常顺畅；真正出问题的是 **Top 10%~15% 的巨型工作台页面**，同时撞上了四道墙：

### 瓶颈 1：Stage 2 双重硬伤（`6~10 条` 死限额 + `>140k` 降级丢按钮）
- 全库 **44/62 页恰好停在 10 条用例**，即使页面有 36 条规则（知识健康，覆盖率 **52.8%**）或 25 个接口 + 18 个按钮（知识文件库，覆盖率 **68.0%**，1.3 节 8 个行操作仅覆 2 个）。
- 当 Stage 1 总字符超过 `140,000`（知识文件库恰好撞线），`runner.py` 走 `compact_srs` 降级——只保留子用例名和 `case_business_rules[:500]`，**把 `buttons`、`form_fields`、`filters`、`api_contracts` 全部丢弃**。

### 瓶颈 2：输入侧 `18,000` 字符切片墙 + DTO `class` 噪音污染
- 在 25 个接口的“知识文件库”上，实测后端切片字符分布为：
  - `depth=0` Controller 方法：25 个，合计 **21,252 字符**（单这一层就已经吃光 `18,000` 预算！）
  - `depth=1` 可执行 `method`：31 个，合计仅 **11,584 字符**；而 `depth=1` 的 DTO/实体 `class` 转储有 27 个，占 **20,355 字符**；
  - `depth=2` 可执行 `method`：31 个，合计仅 **9,426 字符**；
  - `depth=4` 真正的业务执行类（`MoveFile.execute`、`RegenerateSlice.execute`、`StartKnFile.startKnFile`）：17 个，合计 **19,147 字符**。
- 由于 `Round 1`（`depth=0`）无上限，`知识文件库` 成了**全库 48 个有 Java 的页面中唯一一个 0 个 Service 内联的页面**；且 `per_chain_tree_cap` 缩为 2 行，第 2 行又全被 `KnowledgeBaseModuleMoveFileDto` 这类 DTO `class` 占满，导致模型连 `MoveFile.java`、`ProjectGraphPushService.java` 的名字都没看到。

### 瓶颈 3：输出侧 `16,384` Token 物理天花板
- 观察 Top 5 重页的 Stage 1 单次输出 token：`标准问答列表`（9 API）`15,064`、`知识健康`（10 API）`14,204`、`知识文件库`（25 API）`13,802`、`巡检报告`（9 API）`12,224`、`巡检配置`（8 API）`11,658`。
- 这些页面已经贴着 `max_tokens = 16384` 的硬天花板在飞。一旦后端切片变丰富、模型想写细，就会触发 `turn.truncated = True`，落入 `runner.py:293` 的紧急重试指令（`请大幅精简各字段描述（保留 6~15 条核心原子规则）`），直接导致**砍规则、砍列表列、丢步骤 `BR_xxx` 引用**。

### 瓶颈 4：门禁只验“单条真实性”，不验“覆盖完整性”与“用例精炼度”
- Critic 只检查 `test_cases` 非空、无幽灵 `BR_xxx`、无伪 UI 输入；既不提醒漏掉的按钮/规则，也不约束 Stage 2 生成 90+ 条重复注水用例。

---

## 三、本次 3 组单变量实验的实证复盘（什么成立、什么被证伪）

| 实验 | 改动的变量 | 实证成立的结论 | 暴露的反面代价（为什么否决/需收敛） |
| :--- | :--- | :--- | :--- |
| **实验 A** | 废除 Stage 2 `6~10 条` + 复杂页按子用例分 4 批 + 保留 `buttons` | 1.3 节 **8/8 按钮全部覆齐**，规则覆盖率 68%→92%~100%；80% 常规页保持单次 KV-cache 零退化 | 无精炼上限 + 每批带全量 25 个 `api_contracts`，导致整页膨胀到 **71~94 条（知识健康 112 条）**，且容易产生跨批重复与微变体注水 |
| **实验 B** | `builder.py` 可执行方法优先于 DTO `class` + `Round 1` 占比上限（18k / 36k 弹性） | **确定性验证成功**：非 Controller Service 内联从 0→6 个，首次挖出 `LibFilePageService`、`ProjectRequirementFileGuard`、`LibFileExpireService` 等深层校验规则 | 在单次 Stage 1 不变的前提下出现两难：**18k 下压 Round 1 会挤丢 `repush` 等后端 Controller；扩到 36k 又把 Stage 1 推爆 `16,384` 输出墙**，触发压扁重试把 SRS 写残 |
| **实验 C** | 重页 Stage 1 拆成 1A（事实与规则）→ 1B（子用例）两段式 | 彻底消除 `16,384` 输出截断，规则数 28~32 条、语义实证率 100% | **重大教训**：1A 带 36k 跑完后超 `140k` 触发 1B 降级，**丢掉了 1A 工具读取的完整前端源码**，导致 1B 盲猜编造列表列、错挂 `BR_xxx`、丢失 Mermaid 流程图与自然语言用例级规则 |

> [!IMPORTANT]
> **核心复盘教训**：
> 1. **永远不能只看汇总指标（列数、规则数、覆盖率）验收**——实验 C 账面指标全绿，但逐行通读发现 1B 丢失前端源码后发生了严重幻觉与错配；
> 2. **任何“拆成前后两步、第二步丢失第一步工具观测源码”的设计都是危险的**；
> 3. **解除限额不等于放任无上限膨胀**——测试用例从 10 条直接飙到 94~112 条，对人类评审者同样是不可读的灾难。

---

## 四、四种架构路线的第一性原理对比

回到你的核心疑问——**“按页面资源（表格/表单/按钮）独立请求” vs “整页模式” vs “混合分层”**，从通用性、上下文完整度、输出天花板和 80% 常规页净收益四个维度做彻底对比：

| 架构路线 | 核心机制 | 优点 | 硬伤 / 风险 | 适用判断 |
| :--- | :--- | :--- | :--- | :--- |
| **路线 1：现有纯整页单次**（`v3-clean@2e1f5d2`） | 1 菜单页 = 1 次 Stage 1 + 1 次 Stage 2（6~10 条） | 80% 常规页极快、极简、跨组件共享状态不割裂、SRS 结构干净 | 巨页（Top 10%）同时撞 18k 输入墙、16k 输出墙、10 条用例墙 | 适合 80% 常规页，但对巨页不可接受 |
| **路线 2：全量按前端资源（表格/表单/按钮）拆独立请求** | 静态解析页面里的表格、表单、每个按钮，分别独立跑 SRS + 用例再拼装 | 单次上下文小，每个按钮都能深入 Service 且不抢用例配额 | **① 静态拆前端按钮极度依赖框架/低代码方言，无法通用；② `splitStrategy`、`klLibId`、目录树联动等跨区共享状态被割裂；③ 62 页 500+ 按钮请求数暴涨 5~10 倍，80% 小页严重负收益** | **不推荐全面采用** |
| **路线 3：Stage 1 拆 1A/1B 纵切（本次实验 C）** | 整页先出事实与规则，再整页出子用例 | 不需要做聚类拆分 | 1B 仍面临整页上下文超 `140k` 丢工具源码的风险；若把全部源码重喂给 1B，输入成本直接翻倍且仍难防 1B 与 1A 语义漂移 | **已实证风险过高，不推荐** |
| **路线 4：常规页保持整页 + 巨页按「后端能力簇/子组件」自适应分治** | ≤ 阈值（80%+ 常规页）保持路线 1；仅巨页按确定性路由前缀/Controller/子组件聚成 2~4 个能力簇，**每簇自带完整前后端源码独立产出局部 SRS+规则，再确定性合并**；Stage 2 保持精炼弹性配额 | **① 零前端按钮正则特判；② 80% 常规页零额外开销；③ 巨页每簇输入输出都远低于 18k/16k 墙，不丢源码、不撞截断、深入 Service/Action；④ 合并后统一编号无漂移** | 需要设计轻量的页面级“共享状态摘要（如页面壳子路由/策略变量）”注入各簇，以及确定性合并规则 | **长期架构最优解** |

```mermaid
flowchart LR
    Entry["菜单入口 ClientEntry"] --> Check{"复杂度判定<br/>(匹配后端链路 <= 10?)"}
    Check -- "是 (80%+ 常规页)" --> Fast["整页单次 Stage 1<br/>18k 切片 (可执行方法优先)"]
    Check -- "否 (Top 10% 巨页)" --> Cluster["确定性能力簇切分<br/>按 Controller/子组件聚为 2~4 簇"]
    Cluster --> M1["簇 1: 列表/上传<br/>独立 18k 切片 + 前端片段"]
    Cluster --> M2["簇 2: 行操作写接口<br/>独立 18k 切片 + 前端片段"]
    Cluster --> M3["簇 3: 目录树/复核<br/>独立 18k 切片 + 前端片段"]
    M1 --> Reduce["确定性合并与 BR 重排<br/>(保留页面共享上下文)"]
    M2 --> Reduce
    M3 --> Reduce
    Fast --> S2["Stage 2 精炼弹性生成<br/>小页 6~10 条 · 大页 15~25 条<br/>每独立按钮 >= 1 核心用例 · 拒绝注水"]
    Reduce --> S2
```

---

## 五、清晰的演进路线图（按投入产出比严格排序）

遵循**“先最小确定性修复，不越级堆复杂度；每步单变量实证并人工通读正文验收”**的原则，建议分三阶段推进：

### 阶段 P0（立刻可做、改动最小、收益最直接）：修 Stage 2 的“真 Bug + 精炼弹性配额”
- **完全不动 Stage 1**（保护现有基线 SRS 的高可读性、准确列定义、Mermaid 流程图与规则对齐）。
- 只做 2 处精准修复：
  1. **修复 `>140k` 降级 `compact_srs` 丢数据 Bug**：保留每个子用例的 `buttons`、`form_fields`、`filters` 和 `api_contracts`（不再砍掉 1.3 的 8 个按钮）；
  2. **取消 `6~10 条` 写死上限，改为“单次精炼弹性覆盖”**（不盲目拆 4 批）：
     - 常规页自然输出 **6~12 条**；
     - 复杂页（多子用例/多按钮）自然输出 **15~25 条**，明确要求：**每个独立操作按钮至少 1 条核心正向用例，仅对存在真实校验/分支/权限标识的场景补 1 条异常或边界用例，严禁微变体凑数与重复**。
- **验收标准**：在原版干净的 `知识文件库` SRS 上，1.3 的 8 个按钮全部有对应精炼用例、整页总用例控制在 **20~30 条可读区间**、零重复、人工通读通过。

### 阶段 P1（纯确定性切片优化，不扩 36k 预算）：改善 `builder.py` 的信噪比
- **不扩大 `18,000` 字符总预算**（避免把单次 Stage 1 推爆 `16,384` 输出墙），只做两项纯降噪改进：
  1. **Executable-first**：在 `Round 2` / `Round 3` 中，让可执行的 `method/function` 排在笨重的 DTO/Entity `class` 转储之前（实测可释放约 20k 无效占位）；
  2. **调用树索引去 DTO 噪音**：每条链路的调用树索引优先露出可执行方法与深层叶执行类（如 `MoveFile.execute`、`ProjectGraphPushService.push`），让模型在 Explore 阶段按需精读，而不是被 `MoveFileDto` 挡住视线。

### 阶段 P2（按需启动的结构升级）：巨型页（`matched_slices > 12`）后端能力簇 Map-Reduce
- **触发条件**：仅当全库确实需要把 25+ 接口巨页的 **每一个按钮** 都挖透到 `depth=4` Service/Action 层（如 `MoveFile.java`、`RegenerateSlice.java`、`StartKnFile.java`）且单次 Stage 1 装不下时再立项。
- **核心边界**：
  - 拆分依据必须是**确定性的后端 Controller / 路由前缀 + 独立子组件目录**（例如 `cCatalogTree`、`expire/*`、`libFile/*`），绝不写脆弱的前端按钮正则；
  - 每个簇必须**完整携带对应前端片段与独立 18k 后端切片**（杜绝实验 C 那种丢源码盲猜）；
  - 90%+ 常规页面完全绕过 Map-Reduce，保证全局端到端净收益为正。

---

## 六、Step 2 重构演进闭环状态（`v3.1`，2026-12-25）

通过 [06-step2-architecture-refactor-plan.md](./06-step2-architecture-refactor-plan.md) 的 M1–M6 里程碑落地，上述演进路线与关联架构债务已全部闭环并由 `case_builder/tests/test_architecture_guards.py` 机械守护：

| 原演进项 / 瓶颈 | 闭环状态 | 当前实现位置与核心机制 |
| :--- | :---: | :--- |
| **P0：修复 `>140k` 丢按钮 + 废除 Stage 2 `6~10` 硬上限** | **已闭环** | `agent/prompts.py::serialize_srs_for_stage2` 完整保留 `buttons` / `form_fields` / `api_contracts`；`agent/stage2.py::compute_case_budget` 按子用例、按钮、规则与写接口动态计算弹性配额；`TestCaseSynthesizer` 后置到全页 SRS 通过 Reduce 后执行，80% 常规页（`U=1 <= 140k`）完整保留 KV-Cache 前缀复用。 |
| **P1：切片信噪比与可执行方法优先** | **已闭环** | `context/formatter.py::SliceFormatter` 执行写接口优先、共享片段抽离（4.9 节）与三轮 Round-Robin（可执行方法优先于 DTO/XML）；`context/progressive.py::UnitProjector.select_representative_leaf` 在 S0 索引中直接暴露代表性深层执行方法。 |
| **P2：巨页自适应 Map-Reduce 分治** | **已闭环** | `agent/planner.py::ExecutionPlanner` 统一承载 `U=1`（0 LLM 快路径）与 `U=K`（S1 拆解 + 100% 互斥 `R+A` 强 ID 校准）；`agent/stage1.py::SrsSynthesizer` 携带隔离前端切片与动态估算的单元后端预算并发合成，并在单元门禁内直接闭环必覆按钮；`agent/merger.py::AssetMerger.merge_and_hydrate` 执行 0-LLM 全局 `BR_xxx` 重排、静态表锚定去重、附录水合与 O(1) 按钮守恒断言。 |
| **架构正交化与历史债务清零** | **已闭环** | 抽离后端 `ISchemaExtractor` SPI（`workspace/schema_extractor.py`，净化 `GraphStore`）；清除 `EntryContext` 与 `FeatureInvestigator` 递归巨石，落地纯 `PageFacts`/`UnitScope`、只读 `VerificationGate`（`agent/gate.py`）与平铺 `FeatureRunner`（`agent/runner.py <= 220L`）；废除 S4 按钮自愈旁路与单元失败整页回退单轨。 |
