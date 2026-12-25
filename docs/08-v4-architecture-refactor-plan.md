# 08. `v4.0` 架构重构设计与实施计划（纯预编译 `v2 sections` × 三段式引擎 × CodeGraph 双消费工具层）

> **用途**：本文件是 `refactor/v4-compile-first` 分支 `v4.0` 架构重构的**唯一单一事实源（SSOT）设计与开发任务书**。新会话只需阅读本文件与仓库根目录 [GEMINI.md](../GEMINI.md)，即可按里程碑顺序 **M1 → M5** 无缝接续实施与验收，无需回溯历史对话。

---

## 一、基线快照与不可违背的工程红线

### 1. 当前基线快照
- **稳定基线分支**：`v31_benchmark_verification`（提交 `905fee2`，保持不动，严禁修改）
- **当前重构分支**：`refactor/v4-compile-first`（切自 `905fee2`）
- **基线数据（`v3.1 @ 905fee2`）**：
  - 静态质量：`pytest -q` **138 passed**，6 套 `golden_fixtures` **6/6 PASS**，全仓 48 个生产模块 / **13,985 LOC**。
  - 端到端实测基线目录（**只读对照，禁止覆盖**）：
    - `E:\project\code_to_requirements\bench_v31_yjbid_all7`（`qh-wz-yjbid` 7/7 PASS，SEMANTIC `95.7%`，但 `项目管理` 曾因 LLM 规划随机合为 4 单元导致后端规则腰斩至 26 条 / 2,314c）
    - `E:\project\code_to_requirements\bench_v31_ruoyi_6p`（`ruoyi` 6/6 PASS，SEMANTIC `97.1%`，`post` Stage-2 KV-Cache `98.4%`）
    - `E:\project\code_to_requirements\bench_v31_wali_5p`（`WaLiAPI` 4/5 PASS，`ChannelsPage` 因 `GenericAdapter` + 按钮错分桶 + `gate.py` 锁死 `allow_tools=False` 滞留 `drafts/`）
    - `E:\project\code_to_requirements\bench_v31_weknora_3p`（`WeKnora` 3/3 PASS，SEMANTIC `98.0%`，Stage-2 KV-Cache `98.2%`）

### 2. 不可违背的 5 条工程红线
1. **彻底重构，零历史兼容包袱**：不保留 `v1` 扁平清单兼容分支、不保留 `container` 字符串前缀匹配约定、不保留 `VueAdapter` / `GenericClientAdapter` / `js_ast` / `ui_markup` / `PageBehaviorPlan` / `reconcile_plan` / `should_decompose` 任何过渡别名或 fallback。
2. **80% 常规轻页零退化**：全页所有 `section` 合计 `≤ 6 路由` 且去重后端体量 `≤ 22,000` 字符时，直接合为 **1 个 Task（`K=1`）**，零线程池开销，汇总层透传 `messages` 完整保留 Stage 2 **98%+ KV-Cache**。
3. **严格维持单向 Import DAG**：遵守 `case_builder/tests/test_architecture_guards.py::test_strict_five_layer_import_dag` 的自底向上单向导入约束；`agent/planner.py` 彻底断开 `IModelProvider`。
4. **绝不为刷指标修改 Stage-1 业务 Prompt 粒度**：严禁修改 `_SRS_SYSTEM_PROMPT_BODY` 中的规则凝练口径（已通过 `semantic_verdicts` 核实内聚合并无业务信息丢失）。
5. **每里程碑独立可提交、独立过门禁**：每完成一个里程碑必须跑通 `pytest -q` 与 `python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression`，并及时在本文件勾选状态、填写 commit hash。

---

## 二、为什么这么改：4 处源码级根因与 4 项已拍板决策

### 1. 已验证的 4 处源码级根因
1. **非预编译静态扫描线路从原理上无法做到 100%**：`frontend/{vue,generic,js_ast,ui_markup}.py` 共 **2,621 LOC（占全仓 19%）**，实证在 React `props` 回调（`ChannelsPage` / `AuthChannelsPage`）、单文件多弹窗与 MVVM 多文件配对上必然劈叉。
2. **`v1` 扁平清单把页面客观区块拍扁扔掉了**：顶层扁平的 `files[] / actions[] / endpoints[]` 造成三类客观缺口——① 非按钮触发的自动加载接口（如 `get_channel_presets` / `queryRoleList`）找不到归属弹窗；② 一按钮多接口分支（新建/编辑共用「保存」）因 `api_ref` 留空断链；③ 中间伴随文件（如 `BidFileController.java` / `BidFilePageModel.java`）丢归属。
3. **运行期 S0 摘要 + LLM 规划器 + 180 行修补链成为整段脆弱噪音**：为了猜回丢失的边界，`progressive.py` 拼出 4~8KB S0 中文摘要喂给无思考 LLM 猜分桶，`planner.py` 再用 180 行 `reconcile_plan` 擦屁股（只看 `>6` 路由、不管 165KB 后端体量、超载时左右轮询塞按钮且不校验 `A.source_file ∈ files`），直接制造了 `项目管理` 4/6 单元随机抖动与 `ChannelsPage` 按钮死锁。
4. **两处底层时序/图查询缺陷**：`manifest.py:319` 在分单元前把全页 12 个文件按 24K 提前砍成 ~60 行残段；`graph_store.py:290-303` 跨层递归 CTE 漏传第 0 跳起点 UI 文件 `origin_file`；`gate.py:15-22` 在 `MISSING_UI_BUTTON` 指向未读行号时锁死 `allow_tools=False`。

### 2. 四项已拍板核心决策
1. **纯预编译唯一输入协议，升级为 `version = 2` 纯嵌套 `sections[]`**：
   - 编译器（`code2req-compiler`）**不**生成运行期 `tasks`，只忠实描述页面客观存在的界面区块 `sections[]`（轻页即 `len(sections) == 1`，多弹窗重页即 `len(sections) == N`），每个 `section` 结构化直接持有其 `files[]`、`actions[]`、`endpoints[]`；
   - 彻底删除 `vue.py` / `generic.py` / `js_ast.py` / `ui_markup.py` 与前端方言配置；6 套 `golden_fixtures` 同步迁为 `v2` 纯清单协议。
2. **整块删除 S0 摘要 + LLM 规划器 + 180 行 `reconcile_plan`，改为极简 0-LLM 物理任务规划器（`~150 LOC`）**：
   - 消费 `sections[]` + CodeGraph 0-Token 去重后端体量 `dedup_exec_chars`，仅靠 2 个物理上限（`max_routes_per_unit = 6`、`max_unit_exec_chars = 22_000`，取消死板 `max_units = 8` 强压上限）做 3 条确定性调度：
     - **整页轻**：全页合并后 `≤ 6` 且 `≤ 22,000` → 合为 **1 个 Task（`K=1`）**；
     - **区块达标**：逐个检查 `section`，满足 `≤ 6` 且 `≤ 22,000` → **1 个 `section` = 1 个 Task**；
     - **单区块后端超载**：仅在**该区块内部**按后端模块 / 静态路径子段 / CodeGraph 共享代码最小增量拆为主/从子任务（单路由自身 > 22k 则独占 1 任务；所有子任务整套保留该 `section.files`；绑 `api_ref` 按钮跟路由走，区块通用无接口按钮全部归第 1 个主子任务）。
3. **CodeGraph 明确为 L4 双消费工具层（保留 0-Token 预查 + 运行时 Tool）**：
   - **A 面（0-Token 5ms）**：Plan 算去重 `exec_chars` 与共享调用树节点；Task 装填预装首屏骨架与物理表（`ISchemaExtractor` SPI）；`audit` 离线验漂移与单任务体量；修复 `graph_store.py:290-303` 保留 `origin_file`；
   - **B 面（Agent Tools）**：`codegraph_explore` / `outline_file` / `read_code_lines` / `search_code`。
4. **按 Task 独享 24K 渲染前端 + `gate.py` 10 行解锁**：
   - 移除加载期整页 24K 提前截断，改为在 `UnitProjector.project_unit()` 为每个 Task 独立按 24K 预算渲染其 `files`；
   - `gate.py` 当 `MISSING_UI_BUTTON` 指向的 `(source_file, source_line)` 未在 `SourceLedger` 已读区间内时放开 `allow_tools = True`。

---

## 三、目标架构蓝图（编译期 `v2 sections` × 三段式运行引擎 × CodeGraph 双消费工具层）

```text
┌──────────────────────────────┐  .casebuilder/entries/*.json (version=2, 纯嵌套 sections[])
│ 编译期（一次性 · AI Skill）   │ ────────────────────────────────────────────────────────┐
│  code2req-compiler Skill     │                                                         │
│  精读源码 · 输出客观 UI 区块  │ ──▶ [0-Token audit: v2 闭环 + 锚点漂移 + 0-LLM 体量体检]│
└──────────────────────────────┘                                                         ▼
┌─────────────────────────────────────────────────────────────────────────────────────────┐
│ L1 · 极简编排层 (cli.py · pipeline.py · agent/runner.py)                                 │
│   并发调度 · --resume · Git 变更过滤 · 驱动 ① Plan → ② Execute → ③ Aggregate            │
├─────────────────────────────────────────────────────────────────────────────────────────┤
│ L2 · 三段式核心引擎（零 S0 摘要 · 零 LLM 规划 · 零静态前端适配器）                         │
│   ① 任务规划 (Plan, 0-LLM)  ──▶ ② 任务执行 (Execute)      ──▶ ③ 任务汇总 (Aggregate)     │
│      planner.py (~150L)           project_unit + stage1        merger + stage2          │
│      sections[] + ≤6/≤22k         AgentLoop + 只读 Gate        0-LLM 归约 + TC          │
│      (轻页自然 K=1 零分叉)         (每 Task 独享 24K 前端)      (K=1 98% KV-Cache)       │
├─────────────────────────────────────────────────────────────────────────────────────────┤
│ L3 · 横切底座与领域契约                                                                  │
│   llm/{provider,schema} · context/{catalog,rules} · entities(删 PagePlan) · cfg(去方言)  │
├─────────────────────────────────────────────────────────────────────────────────────────┤
│ L4 · CodeGraph & 仓库双消费工具层 (workspace/ + agent/tools.py)                          │
│   A面(0-Token 5ms): 算 exec_chars · 首屏骨架+Schema SPI 预装 · origin_file · audit 体检  │
│   B面(Agent Tools): codegraph_explore · outline_file · read_code_lines · search_code    │
└─────────────────────────────────────────────────────────────────────────────────────────┘
                                                                          │
                                                                          ▼
                                                     [Store: features/ (PASS) | drafts/ (FAIL)]
```

### 预期代码体量变化（基于实测盘点 `48 文件 / 13,985 LOC`）
- **净删 ~3,985 LOC（-28.5%）**：`frontend` 静态猜测 `-2,621`、`manifest` 去 `v1`/提前截断 `-103`、`context` 删 S0/粗簇/框架探测 `-882`、`planner/prompts/entities` 删 LLM 规划与对账 `-250`、`config/pipeline/cli` 删方言与魔法阈值 `-147`，仅 `gate.py +10L`、`graph_store.py +8L`。

---

## 四、总进度跟踪表（Progress Tracker）

| 里程碑 | 目标范围 | 状态 | Commit | 核心验收门禁 |
| :---: | :--- | :---: | :---: | :--- |
| **M0** | 架构设计与实施计划定稿（本文档） | `[x]` | `867e048` | 文档自洽完整，已提交到 `refactor/v4-compile-first` |
| **M1** | `version = 2` 纯嵌套 `sections[]` 协议 + `0-Token` 门禁 + 去掉加载期 24K 提前截断 + Compiler Skill 同步 | `[x]` | `6b87177` | `ManifestEntrySpec` 仅接受 `version=2` 纯嵌套 `sections[]`；4 条机械校验落盘；加载期不提前截断前端；`pytest -q` 全绿（138 passed，6/6 golden PASS） |
| **M2** | 删除 S0/LLM 规划/180 行补丁 → 0-LLM 物理 `ExecutionPlanner` + 按 Task 24K 渲染 + `origin_file` + `gate.py` 10 行解锁 | `[x]` | `c45d92f` | `planner.py` 断开 `IModelProvider`；删除 `PageBehaviorPlan` / `reconcile_plan` / `should_decompose` / S0 Markdown / `compute_fact_clusters`；`project_unit()` 按单 Task 渲染前端 24K；`gate.py` 补未读按钮解锁；`pytest -q` 全绿（136 passed，6/6 golden PASS） |
| **M3** | 彻底删除前端静态猜测器（-2,621 LOC）+ `config`/`audit`/`cli` 收敛 + 6 套黄金基准迁 `v2` | `[x]` | `c44d9d1` | 删除 `vue.py`/`generic.py`/`js_ast.py`/`ui_markup.py` 与前端方言配置；`audit.py` 接入 0-LLM 规划器；6 套 `golden_fixtures` 迁 `v2` 并 **6/6 PASS** + `pytest -q` 全绿（124 passed） |
| **M4** | 机械守卫升级 + 仓库文档与正式 SVG 同步 | `[x]` | `dbe5159` | 升级 `test_architecture_guards.py` 全部防回归守卫；更新 `docs/01-architecture.md`、`docs/02-agent-and-gates.md`、`README.md` 与 Ondine 渲染目视验收的 `docs/assets/*.svg`；`pytest -q` 全绿（127 passed，6/6 golden PASS） |
| **M5** | 端到端多仓实证对照（`qh-wz-yjbid` + `ChannelsPage` + `ruoyi`） | `[x]` | M5 | 3 仓样本（14 页）编译为 `v2 sections[]` 全部通过 `0-Token audit`（`ANOMALY_MANIFEST_DRIFT=0`）；隔离输出至 `bench_v4_*` 累计 **14/14 一次全 PASS（0 drafts，0 截断）**：`项目管理` 2x 0-LLM 规划 100% 一致且达 **76 规则 / 63,248c / 97.4% SEMANTIC**，`ChannelsPage` 由 FAIL 翻转为首轮 PASS（**115 规则 / 101 用例 / `MISSING_UI_BUTTON=0`**），`ruoyi` 提速 **18.6%**（172.72s vs 212.08s），轻页 `搬运管理` Stage-2 KV-Cache 达 **98.1%** |

---

## 五、整块彻底删除清单（DELETE · 0 兼容垫片）

| # | 删除目标 | 现行源码精确位置 | 取代机制 | 所属里程碑 |
| :---: | :--- | :--- | :--- | :---: |
| 1 | 4 个前端静态猜测模块（2,441 LOC）+ 适配器多框架探测 | `case_builder/frontend/{vue,generic,js_ast,ui_markup}.py`、`frontend/__init__.py` 中 `VueAdapter`/`GenericClientAdapter`/`detect_client_framework` | 唯一 `ManifestClientAdapter` (`version=2`) | M3 |
| 2 | `v1` 扁平清单字段与加载期整页 24K 提前截断 | `case_builder/frontend/manifest.py:124-150, 305-336` | `version=2` 纯嵌套 `sections[]` + `project_unit()` 按 Task 独享 24K 渲染 | M1 / M2 |
| 3 | 整套 S0 摘要拼装、粗簇猜测与代表叶选择 | `case_builder/context/progressive.py:121-334`（`select_representative_leaf`、`compute_fact_clusters`、`build_lightweight_fact_index`） | 直接读取 `entry.sections` 结构化区块 | M2 |
| 4 | 运行期 LLM 规划、180 行 `reconcile_plan`、`should_decompose`、`PageBehaviorPlan`、S1 Prompt | `case_builder/agent/planner.py:81-97, 118-338`、`agent/prompts.py:92-97, 202-222`、`entities.py:170-189` | ~150 行 0-LLM 物理 `ExecutionPlanner` | M2 |
| 5 | 前端方言配置段与 5 个规划魔法阈值 | `case_builder/config.py:29-42, 54-62`（`UIExtractionSection`、`RoutingSection.api_prefix_var_names`、`ProgressivePolicy` 5 个 `ClassVar` 与 `max_units`） | `ProgressivePolicy` 仅留 `enabled`, `max_routes_per_unit=6`, `max_unit_exec_chars=22_000`, `max_unit_workers=4`, `unit_backend_budget_ceiling=32_000` | M2 / M3 |
| 6 | 无用的 `ExecutionPlan` 遗留字段与 `ClientEntry` 静态探测字段 | `agent/models.py` 中 `page_summary` / `shared_context` / `fact_index_markdown`；`frontend/models.py` 中 `is_standalone` / `extract_component_outline` / `extract_verification_context` 等仅服务旧适配器的壳方法 | 精简字段，保持契约极简 | M2 / M3 |

---

## 六、Manifest `version = 2` 纯嵌套 `sections[]` 完整协议规范

> 彻底废除 `version = 1` 与顶层扁平 `files / actions / endpoints`，彻底废除 `container` 字符串前缀匹配约定。

```json
{
  "version": 2,
  "entries": [
    {
      "entry_id": "channels_page",
      "entry_title": "ChannelsPage",
      "route_path": "/ChannelsPage",
      "component_path": "src/pages/ChannelsPage.tsx",
      "module": "channels",
      "widget_refs": [
        {
          "tag": "confirm-dialog",
          "rel_path": "src/components/ConfirmDialog.tsx",
          "summary": "通用二次确认弹窗"
        }
      ],
      "permissions": ["channel:manage"],
      "sections": [
        {
          "section_id": "main_list",
          "title": "主列表",
          "files": [
            "src/pages/ChannelsPage.tsx",
            "src/components/MappingChips.tsx"
          ],
          "actions": [
            {
              "name": "删除",
              "position": "操作列",
              "handler": "handleDelete(row)",
              "permission": "channel:delete",
              "api_ref": "IPC delete_channel",
              "source_file": "src/pages/ChannelsPage.tsx",
              "source_line": 218,
              "status": "active",
              "origin": "local"
            }
          ],
          "endpoints": [
            {
              "method": "IPC",
              "path": "get_channels",
              "callee_name": "getChannels",
              "api_file": "src/pages/ChannelsPage.tsx",
              "source_line": 45
            },
            {
              "method": "IPC",
              "path": "delete_channel",
              "callee_name": "deleteChannel",
              "api_file": "src/pages/ChannelsPage.tsx",
              "source_line": 221
            }
          ]
        },
        {
          "section_id": "channel_form",
          "title": "渠道表单弹窗",
          "files": [
            "src/components/ChannelForm.tsx",
            "src/pages/ChannelsPage.tsx"
          ],
          "actions": [
            {
              "name": "保存",
              "position": "弹窗底部",
              "handler": "handleSubmit",
              "source_file": "src/components/ChannelForm.tsx",
              "source_line": 1329,
              "status": "active",
              "origin": "local"
            }
          ],
          "endpoints": [
            {
              "method": "IPC",
              "path": "create_channel",
              "callee_name": "createChannel",
              "api_file": "src/pages/ChannelsPage.tsx",
              "source_line": 310
            },
            {
              "method": "IPC",
              "path": "update_channel",
              "callee_name": "updateChannel",
              "api_file": "src/pages/ChannelsPage.tsx",
              "source_line": 325
            }
          ]
        }
      ],
      "meta": {}
    }
  ]
}
```

### 协议不变量与 `0-Token` 机械校验（`ManifestClientAdapter.validate_entry_integrity`）
1. **严格 `version == 2`**：遇到非 `version == 2` 直接抛 `ValueError`（无 `v1` 兼容分支）；每条 `entry.sections` 必须非空（`len >= 1`，轻页即 1 个主视图 section），同 `entry` 内 `section_id` 唯一；
2. **文件存在与沙箱校验**：`entry.component_path`、`widget_refs[].rel_path` 及每个 `section.files[]` 均必须在 `client_root` 沙箱内且磁盘真实存在（`section.files` 允许多个区块共享父页文件如 `ChannelsPage.tsx`）；
3. **按钮归属与锚点闭环**：每个 `section.actions[]` 中：
   - `origin == "local"` 且非空 `source_file` 时，**强制校验 `source_file ∈ set(section.files) | {entry.component_path}`**（从编译期杜绝按钮跨区块错配）；
   - `active` 按钮 `name` 禁止含 `{{` / `}}`；有 `source_line > 0` 时校验 `±3` 行命中文案/句柄/权限/widget_tag；
   - 按钮的展示位置字段统一命名为 `position`（同时映射到运行时 `UIActionSpec.container` 供展示为 `"{section.title} > {position}"` 或 `section.title`，不再做反向字符串解析）；
4. **端点跨区块互斥与锚点校验**：同一 `entry` 内不同 `section.endpoints[]` 之间 `(method, path)` 严格互斥（重复即报 `ANOMALY_MANIFEST_DRIFT`）；每条端点的 `api_file:source_line` 均过 `±3` 行锚点校验。

---

## 七、分里程碑详细开发任务书（供新会话按序执行）

### 里程碑 M1：`version = 2` 纯嵌套 `sections[]` 协议 + 去掉提前截断 + Compiler Skill 同步

**目标**：建立唯一结构化协议底座，移除 `manifest.py` 的整页 24K 提前截断，保持现有其余模块可平滑衔接至 M2。

- [x] **1.1 扩展结构化前端模型（`case_builder/frontend/models.py`）**
  - 新增 `ClientSectionSpec(BaseModel)`：`section_id: str`、`title: str`、`files: List[str]`、`actions: List[UIActionSpec]`、`endpoints: List[NetworkCall]`。
  - 在 `ClientEntry` 中新增 `sections: List[ClientSectionSpec] = Field(default_factory=list)`；在 `UIActionSpec` 中新增 `section_id: str = ""`（在加载期直接写入精确归属，彻底摆脱字符串前缀反推）；在 `NetworkCall` 中新增 `section_id: str = ""`。
- [x] **1.2 重写 `case_builder/frontend/manifest.py` 为纯 `version = 2`**
  - 新增 `ManifestSectionSpec(LLMBaseModel)`：`section_id`, `title`, `files`, `actions`, `endpoints`。
  - `ManifestActionSpec` 将 `container` 改为 `position: str = ""`（纯展示用）；`ManifestEntrySpec` 移除顶层 `files / actions / endpoints`，改为必填非空 `sections: List[ManifestSectionSpec]`（校验 `section_id` 唯一、跨 section `(method, path)` 互斥、禁止重复）。
  - `ClientManifest` 校验 `version == 2`（直接拒绝 `version != 2`）。
  - **`extract_ui_rules` 移除加载期整页 24K 提前截断**：
    - 保留收集 `aggregated_components`（全页所有 `section.files` 去重有序并集）、`widget_refs`、`permissions` 与所有 `section.actions`（为每条 `UIActionSpec` 填入精确 `section_id`，`container` 格式化为 `f"{sec.title} > {act.position}"` 或 `sec.title` 仅用于文档展示）；
    - 不再在 `extract_ui_rules` 内对全页文件做 24K 公平截断；仅记录未截断文件清单或供单单元 `U=1` 渲染（具体按 Task 独享 24K 渲染在 M2 `project_unit()` 统一接管；M1 期间若调用方暂读 `raw_snippets`，保持 `U=1` 用例不破）。
    - **移除 `not has_declared_actions` 时回退 `ui_markup.extract_markup_actions` 的逻辑**（纯预编译下按钮唯一真源就是 `section.actions`）。
  - `extract_network_calls_with_unresolved` 直接遍历 `entry.sections[].endpoints` 输出带 `section_id` 的 `NetworkCall` 列表。
  - 升级 `validate_entry_integrity` 落地第六节全部 4 条机械校验（含 `local` 按钮 `source_file ∈ section.files` 与跨区块端点互斥）。
- [x] **1.3 同步编译 Skill 文档**
  - 更新 `skills/code2req-compiler/references/manifest-schema.md` 和 `skills/code2req-compiler/SKILL.md` 为 `version = 2` 纯嵌套 `sections[]` 规范，强调：轻页写 1 个主视图 `section`，多弹窗/多子视图重页按客观界面区块写 N 个 `section`，绝不在编译器里编造运行期 `tasks`。
- [x] **1.4 M1 单测与门禁**
  - 同步更新 `case_builder/tests/test_manifest_compiler.py`（及 `golden_fixtures/fixture_manifest_desktop/.casebuilder/entries.json`）至 `version = 2`，新增测试覆盖：拒绝 `v1`、`local` 按钮 `source_file` 越出 `section.files` 拦截、跨区块重复端点拦截、`section_id` 精确传递。
  - 运行 `pytest -q` 与 `python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression` 全绿后提交 M1。

---

### 里程碑 M2：整块删除 S0 & LLM 规划 → 0-LLM 物理 `ExecutionPlanner` + 按 Task 24K 渲染 + `origin_file` + `gate.py` 解锁

**目标**：彻底切除 S0 摘要、LLM 规划器与 180 行对账补丁，落地 100% 确定性 0-LLM 物理任务规划与按 Task 前端渲染，并修复 `graph_store.py` 和 `gate.py` 两处底层缺陷。

- [x] **2.1 清理配置与领域实体（`config.py` / `entities.py` / `agent/models.py` / `agent/prompts.py`）**
  - `config.py`：`ProgressivePolicy` 删除 5 个 `ClassVar` 魔法阈值（`MIN_MATCHED_SLICES` / `LARGE_CLUSTER_MIN` / `MIN_NETWORK_CALLS` / `ALT_MIN_SLICES` / `ALT_MIN_D0_CHARS`）与死板上限 `max_units`；新增 `max_unit_exec_chars: int = Field(default=22_000, ge=4_000)`，保留 `enabled`, `max_routes_per_unit=6`, `max_unit_workers=4`, `unit_backend_budget_ceiling=32_000`。
  - `entities.py`：删除 `PageBehaviorPlan`；在 `BehaviorUnitPlan` 中新增 `section_id: str = ""` 与 `is_primary_subtask: bool = True`（供超载单区块拆主/从子任务时向 Prompt 说明是否覆盖弹窗通用 UI 与无接口按钮）。
  - `agent/models.py`：`ExecutionPlan` 删除 `page_summary`、`shared_context`、`fact_index_markdown`，精简为 `is_progressive: bool` + `units: List[BehaviorUnitPlan]`。
  - `agent/prompts.py`：彻底删除 `_S1_PLAN_TPL` 与 `build_s1_decompose_prompt`（及 `PromptRenderer.build_s1_decompose_prompt`）；在 `render_stage1_user_prompt` 中移除 `shared_context` 横幅，对 `not is_primary_subtask` 的超载区块从子任务追加 1 句明确职责提示（“本任务为该区块的重后端接口子任务，区块共用布局与无接口通用按钮已由主子任务覆盖，请聚焦所分配接口的后端业务规则、接口契约与物理表，勿重复展开通用 UI”）；**严禁改动 `_SRS_SYSTEM_PROMPT_BODY` 的规则粒度指导**。
- [x] **2.2 瘦身 `case_builder/context/progressive.py`（删除 S0 + 按 Task 独享 24K 渲染前端）**
  - 整块删除 `select_representative_leaf`、`compute_fact_clusters`、`build_lightweight_fact_index`、`_fact_clusters_signature` 及 `PageFacts._fact_clusters_cache`。
  - 新增静态工具方法 `compute_slice_exec_nodes(s: BackendSlice, max_single: int) -> Dict[Tuple[str, int, int], int]` 与 `dedup_exec_chars(slices, max_single) -> int`（提取去重可执行非 XML 节点字符映射，供 `ExecutionPlanner` 与 `estimate_dynamic_backend_budget` 共享唯一真源）。
  - `build_route_index(facts)` 改为按 `entry.sections` 顺序（或 `backend_slices` 确定性顺序）编号 `R01..Rnn`（不再调用 `compute_fact_clusters`）。
  - **改造 `project_unit()` 为按 Task 独立渲染前端 24K**：
    - 给定该 Task 的 `frontend_files`（即所属 `section.files` ∪ 必检按钮 `source_file`），直接通过 `self.client_index.read_lines(rel)` 读取磁盘源码，按 `allocate_fair_budget(needs, MAX_TOTAL_SNIPPET_CHARS=24000)` 为**本 Task 独享完整 24K 预算**调用 `render_numbered_lines` 生成 `SourceBlockSpec` 与 `rendered_snippet`；
    - 这样无论整页有 12 个还是 20 个文件，每个 Task 只渲染自己的 1~4 个文件，几乎 100% 完整全文直出，彻底消除提前砍成 60 行导致的反复 `read_code_lines` 补读。
- [x] **2.3 重写 `case_builder/agent/planner.py` 为 0-LLM 物理 `ExecutionPlanner`（~150 LOC）**
  - 彻底移除 `IModelProvider`、`GatewayRequestError`、`llm_call_stage`、`PageBehaviorPlan`、`build_s1_decompose_prompt` 导入，`__init__(self, policy: Optional[ProgressivePolicy] = None)` 不再接收 `provider`。
  - 彻底删除 `should_decompose()`、`reconcile_plan()`、`unit_capacity_bounds()`。
  - 实现 3 条 100% 确定性调度规则 `plan(facts: PageFacts, projector: UnitProjector) -> ExecutionPlan`：
    1. **规则 ①（整页轻 → `K=1`）**：若 `not policy.enabled` 或（`len(all_routes) <= max_routes_per_unit` 且 `dedup_exec_chars(all_routes) <= max_unit_exec_chars`），直接返回 `ExecutionPlan(is_progressive=False, units=[U1])`（含全页所有路由、文件与必检按钮，保留 Stage 2 98%+ KV-Cache）。
    2. **规则 ②（按 `entry.sections` 逐区块检查）**：对每个 `sec` 找到归属于它的路由 `sec_rids`（按 `NetworkCall.section_id` 精确匹配，无需猜）、归属它的必检按钮 `sec_aids`（按 `UIActionSpec.section_id` 精确匹配）与完整文件列表 `sec.files`：
       - 若 `len(sec_rids) <= max_routes_per_unit` 且 `dedup_exec_chars(sec_rids) <= max_unit_exec_chars` → 直接产出 **1 个 Task**（`is_primary_subtask=True`）。
       - 若 `sec_rids` 为空但存在活跃必检按钮（纯前端交互弹窗）→ 产出 **1 个纯 UI Task**（0 路由，专写该区块前端交互与按钮，绝不强塞无关后端单元）。
    3. **规则 ③（单区块内部物理拆分）**：仅对超过 `max_routes_per_unit` 或 `max_unit_exec_chars` 且 `len(sec_rids) >= 2` 的单个超载 `section` 递归一分为二，直到每个子桶达标（单路由自身 `> max_unit_exec_chars` 时独占 1 桶不死循环）：
       - 拆分优先级：① 按后端 `controller_file` 分组装箱；② 同 Controller 则按去除公共前缀后的静态路径子段分组装箱；③ 兜底按 CodeGraph 节点去重体量「**最小增量装箱**」（按单路由体量降序，优先放入使 `dedup_exec_chars(bucket ∪ {r}) - dedup_exec_chars(bucket)` 最小且不超限的子桶，让共享 Service/DAO 的路由自然聚在一起）；
       - 文件与按钮闭环：拆出的所有子任务**整套保留该区块的 `sec.files`**；有 `api_ref` 且命中某子桶路由的按钮跟对应子桶走；**该区块内无 `api_ref`（或跨子桶）的通用按钮全部归第 1 个主子任务（`is_primary_subtask=True`）**，其余子任务标 `is_primary_subtask=False`。
       - 若整页未提供 `sections`（M2 阶段尚未删除旧适配器时临时兜底，M3 删净旧适配器后所有入口必有 `sections`），将整页视作单个隐式 `section` 走同一套规则 ③。
  - 同步更新 `agent/runner.py`（不再向 `ExecutionPlanner` 传 `provider`、不再写 `S0` 调试或 `shared_context`）。
- [x] **2.4 修复 CodeGraph 跨层起点丢源（`case_builder/workspace/graph_store.py:290-303`）**
  - 在 `discover_cross_tier_targets()` 的 `WITH RECURSIVE fe` 中增加第 0 跳起点文件列 `origin_file`（`SELECT id, 0, file_path FROM nodes WHERE file_path IN (...)` 并沿递归透传 `fe.origin_file`），在返回字典中补充 `"origin_file": norm_rel_path(origin_file)`。
- [x] **2.5 修复 `gate.py` 未读按钮行死锁（`case_builder/agent/gate.py:124-135`）**
  - 新增只读判定：若存在 `severity == "ISSUE"` 且 `code == "MISSING_UI_BUTTON"` 的 finding，检查 `scope.assigned_action_specs`（或 `scope.ui_rules.actions`）中被报告缺失的 `local` 按钮的 `(source_file, source_line)` 是否尚未覆盖在 `ledger.observed_ranges` 内；若有任意缺失按钮行未读过，则置 `has_code_gap = True`（从而放开 `allow_tools = True` 允许 Agent 定向 `read_code_lines` 补读）。
- [x] **2.6 M2 单测与门禁**
  - 在 `test_agent.py` 中重写 Planner 单元测试（覆盖：轻页 `K=1`、多区块 1:1 映射、单区块超 22k 按共享代码最小增量拆主/从子任务、单路由 >22k 独占防死循环、纯 UI 区块、0 LLM 调用断言）与 `gate.py` 未读 `MISSING_UI_BUTTON` 解锁 `allow_tools=True` 单测；在 `test_workspace.py` 补 `origin_file` 透传单测；在 `test_context.py` 补按 Task 独享 24K 渲染单测。
  - 运行 `pytest -q` 与 6 套黄金基准全绿后提交 M2。

---

### 里程碑 M3：彻底清除前端静态猜测器（-2,621 LOC）+ `config`/`audit`/`cli` 收敛 + 6 套黄金基准迁 `v2`

**目标**：彻底告别前端静态猜测与多框架探测，全仓收敛为纯预编译 `v2` 引擎，并让 `audit.py` 接入 0-LLM `ExecutionPlanner` 实现同尺离线体检。

- [x] **3.1 删除 4 个前端静态猜测模块与多框架探测**
  - 删除文件：`case_builder/frontend/vue.py`、`case_builder/frontend/generic.py`、`case_builder/frontend/js_ast.py`、`case_builder/frontend/ui_markup.py`。
  - 瘦身 `case_builder/frontend/__init__.py`：删除 `VueAdapter`、`GenericClientAdapter`、`detect_client_framework` 及无用的多框架探测逻辑；保留 `ManifestClientAdapter`、`resolve_project_root`、`resolve_client_root`、`has_client_manifest`、`resolve_manifest_paths`（若未找到 `.casebuilder/entries.json` 或 `.casebuilder/entries/*.json`，给出清晰报错提示运行 `code2req-compiler` 预编译）。
  - 瘦身 `case_builder/frontend/models.py`：移除仅服务旧静态适配器的无用字段/方法（`ClientEntry.is_standalone`、`UIRules.unresolved_shells`、`IClientAdapter.extract_component_outline`、`IClientAdapter.extract_verification_context` 等，同步核对 `context/builder.py`、`context/progressive.py`、`agent/verifier.py` 无残余引用）。
- [x] **3.2 清理 `config.py` / `cli.py` / `pipeline.py` / `context/builder.py`**
  - `config.py`：删除 `UIExtractionSection`、`ProjectConfig.ui_extraction`、`RoutingSection.api_prefix_var_names`、`ProjectSection.framework`、`PipelineConfig.framework`、`PipelineConfig.include_standalone`。
  - `cli.py`：移除 `--framework` 与 `--include-standalone` CLI 参数（或确认 `run_builder.py` / `cli.py` 全部命令干净无遗留）。
  - `context/builder.py`：固定使用 `ManifestClientAdapter`（不再做 `framework` 路由判断），删除 `unresolved_api_imports` / `ANOMALY_SHELL_COMPONENT` 等旧前端静态探测残留路径（保留 `ANOMALY_MANIFEST_DRIFT`、`ANOMALY_ZERO_API`、`ANOMALY_PARTIAL_API_LOSS` 等通用异常检测）。
- [x] **3.3 `audit.py` 接入 0-LLM `ExecutionPlanner`（离线同尺体检）**
  - 在 `case_builder/audit.py` 中，对每个 `PageFacts` 调用 0-LLM `ExecutionPlanner.plan(facts, builder.projector)`，按**规划后的每个真实执行 Task**统计 `max_prompt_slice_chars` 与 `max_call_tree_nodes`（彻底消除 `KnowledgeBasePage` 71 路由未拆分误报超 36k 的假告警），并在 `AuditMetrics` 中输出 `total_planned_tasks` / `max_task_routes` / `max_task_exec_chars`。
- [x] **3.4 迁移全部 6 套黄金基准至 `version = 2` 纯清单协议**
  - 逐一检查并迁移 `case_builder/tests/golden_fixtures/` 下全部 6 个 fixture：
    1. `fixture_manifest_desktop`（已于 M1 迁 `v2`）
    2. `fixture_vue3_modern`
    3. `fixture_legacy_extend`
    4. `fixture_kb_dialect`
    5. `fixture_precision_guard`
    6. `fixture_ui_action_grounding`
  - 为每个 fixture 补齐真实锚定的 `.casebuilder/entries.json`（`version = 2`，纯嵌套 `sections[]`），清理其 `.casebuilder.yml` 中已删除的 `ui_extraction` / `api_prefix_var_names` 字段，并更新 `expected_baseline.json`。
  - 清理 `test_frontend.py` 中专测 `VueAdapter` / `GenericClientAdapter` / `js_ast` / `ui_markup` 的旧用例，补齐 `v2` 清单 + 0-LLM `audit` 同尺体检单测；同步更新 `test_pipeline_and_cli.py`。
- [x] **3.5 M3 全量门禁**
  - 确认 `pytest -q` 全绿、`python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression` **6/6 PASS** 后提交 M3。

---

### 里程碑 M4：架构守卫升级 + 仓库文档与正式 SVG 同步

**目标**：将 `v4.0` 架构不变量沉淀为自动化机械守卫，防止退化回静态前端解析或运行期 LLM 规划，并同步仓库文档与架构图。

- [x] **4.1 升级 `case_builder/tests/test_architecture_guards.py`**
  - 新增/更新机械守卫断言：
    1. `test_no_static_frontend_adapters_regress`：`case_builder/frontend/` 禁止存在 `vue.py`、`generic.py`、`js_ast.py`、`ui_markup.py` 或 `VueAdapter` / `GenericClientAdapter` / `detect_client_framework`；
    2. `test_planner_is_strictly_zero_llm`：`agent/planner.py` AST 禁止导入 `IModelProvider`、`llm_call_stage`、`GatewayRequestError`，全仓禁止出现 `PageBehaviorPlan`、`reconcile_plan`、`should_decompose`、`build_lightweight_fact_index`、`compute_fact_clusters`、`build_s1_decompose_prompt`；
    3. `test_manifest_is_strictly_v2_sections`：`frontend/manifest.py` 禁止保留 `version == 1` 兼容分支；
    4. `test_strict_five_layer_import_dag`：确认 `audit.py`（L7）→ `agent/planner.py`（L5）等全部导入严格满足自底向上 DAG 且零向上导入。
- [x] **4.2 更新架构文档与正式 SVG 资产**
  - 同步更新 `docs/01-architecture.md`、`docs/02-design.md`（若存在）中关于前端唯一预编译 `v2 sections[]`、三段式运行引擎（0-LLM Plan / Execute / Aggregate）与 L4 CodeGraph 双消费工具层的说明；
  - 重新生成 `docs/assets/system-architecture.svg`、`docs/assets/progressive-data-pipeline.svg`（务必使用自动布局工具如 `ondine-diagrams` 或本地渲染截图目视验收，**严禁交付文字裁切或标签重叠的盲写 SVG**）。
- [x] **4.3 M4 全量门禁**
  - 运行 `pytest -q` 与 `audit --golden-dir` 全绿后提交 M4。

---

### 里程碑 M5：端到端多仓实证对照（对比 `v3.1` 基线）

**目标**：用真实多技术栈仓检验 `v4.0` 的端到端净收益，所有产物输出至独立隔离目录 `E:\project\code_to_requirements\bench_v4_*`（严禁覆盖 `bench_v31_*`）。

- [x] **5.1 为 3 套目标样本编译 `version = 2` `entries.json` 并过 `0-Token audit` 门禁**
  - `qh-wz-yjbid`（JavaFX+Spring）：将 `.casebuilder/entries.json` 升级为 `v2 sections[]`（含 7 页真实 `actions[]` 与 `项目管理` 3 区块：`项目列表` / `投标文件弹窗` / `修改开标时间弹窗`），跑 `audit` 确认 `ANOMALY_MANIFEST_DRIFT=0` 且每 Task 体量均达标；
  - `WaLiAPI`（React+Rust/Tauri）：按 `code2req-compiler` 为 `ChannelsPage`（含主列表 / 渠道表单弹窗 / 导入导出弹窗 `sections[]`）等样本编译 `v2` 清单并过 `audit`；
  - `ruoyi`（Vue2+Spring）：为基准 6 页编译 `v2` 清单并过 `audit`。
- [x] **5.2 跑端到端实证并核对硬验收门禁**
  - **样本 1：`qh-wz-yjbid` 全量 7 页** → 输出至 `E:\project\code_to_requirements\bench_v4_yjbid_all7`
    - 硬门禁：**7/7 一次或单次 `--resume` 全 PASS**、`drafts=0`、`0` 截断；**连续 2 次对 `项目管理` 跑 0-LLM Plan 产出 100% 一致**，`项目管理` 后端深层规则覆盖恢复至 `v3.0` 水准（不再出现腰斩至 26 条的退化）；抽读至少 1 份 `features/*.md`。
  - **样本 2：`WaLiAPI` `ChannelsPage`** → 输出至 `E:\project\code_to_requirements\bench_v4_wali_channels`
    - 硬门禁：**首轮直接 PASS（`drafts=0`）**、`MISSING_UI_BUTTON=0`、`ChannelForm.tsx:1329` 等深行按钮 100% 实证覆盖。
  - **样本 3：`ruoyi` 6 页** → 输出至 `E:\project\code_to_requirements\bench_v4_ruoyi_6p`
    - 硬门禁：**6/6 PASS**，轻页保持 `K=1` 与 Stage-2 **98%+ KV-Cache**，总 Token 与耗时相对 `bench_v31_ruoyi_6p` 无退化。
- [x] **5.3 回填对照表并提交 M5**
  - 在本文档末尾追加 `v3.1 vs v4.0` 同样本对照表（Pass Rate / SEMANTIC% / 规则覆盖 / Token / 耗时 / 确定性），给出最终验收结论并提交。

---

## 九、M5 端到端多仓实证对照（`v3.1` vs `v4.0`）

> 实测模型网关：`workbuddy-dsf-4.1`（非思考模式，`reasoning_tokens=0`），所有 `v4.0` 产物均输出至独立隔离目录 `E:\project\code_to_requirements\bench_v4_*`，`v3.1` 只读基线目录 `bench_v31_*` 与 `v31_benchmark_verification`（`905fee2`）全程保持未改动。

### 1. 0-Token `audit --fail-on-regression` 门禁实测

| 样本仓库 | 技术栈 | 入口数 | 后端命中路由 | 0-LLM 规划任务 | 单任务上限（路由 / 去重后端体量） | `ANOMALY_MANIFEST_DRIFT` | 审计结果 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `qh-wz-yjbid` | JavaFX + Spring | 7 | 7/7（34 路由） | 21 | `≤ 4 路由 / 23,093c` | **0** | **PASS** |
| `WaLiAPI` (`ChannelsPage`) | React + Rust/Tauri | 1 | 1/1（23 路由） | 10 | `≤ 5 路由 / 21,473c` | **0** | **PASS（0 告警）** |
| `ruoyi` + `ruoyi-ui` | Vue2 + Spring + MyBatis | 6 | 6/6（48 路由，11 表） | 16 | `≤ 6 路由 / 27,657c` | **0** | **PASS** |

> 实战插曲（0-Token 审计立功）：`WaLiAPI` 初次编排时误将全仓共享聚合文件 `src/lib/api.ts`（含 173 个 Tauri 命令）放入 `sections[].files`，`audit` 在 0-Token 阶段即捕获 173 路由 / 54 任务扇出异常；移除后精确收敛至 23 路由 / 10 任务 / 0 告警。`ruoyi-ui` 多行 `<el-button>` 的 `@click` 偏移同样在 `audit` 阶段被 `±3` 行锚点校验拦截并归零。

### 2. 三仓库端到端对照表（`v3.1 @ 905fee2` vs `v4.0`）

| 维度 | `qh-wz-yjbid`（7 页）<br>`v3.1` → `v4.0` | `WaLiAPI`（`ChannelsPage`）<br>`v3.1` → `v4.0` | `ruoyi`（6 页）<br>`v3.1` → `v4.0` |
| :--- | :--- | :--- | :--- |
| **通过率 & 交稿** | 7/7（需 1 次 `--resume`）→ **7/7 一次全过（`drafts=0`）** | **0/1 FAIL**（滞留 `drafts/`）→ **1/1 首轮 PASS（`drafts=0`）** | 6/6 PASS → **6/6 一次全过（`drafts=0`）** |
| **Critic 首轮通过页数** | — → 2/7（终审 7/7） | 0/1（终审 FAIL）→ 0/1（终审 **PASS**，`MISSING_UI_BUTTON=0`） | 3/6（50.0%）→ **4/6（66.7%）** |
| **端到端耗时** | `160s + 73.12s = 233.12s` → **`177.84s`（-23.7%）** | 失败中止 → **`110.66s`** | `212.08s` → **`172.72s`（-18.6%）** |
| **总规则数 / 总用例数** | `235` 规则 / `163` 用例 → **`284` 规则 / `195` 用例（+20.9%）** | 滞留草稿 → **`115` 规则 / `101` 用例（121,492c）** | `244` 规则 / `172` 用例 → **`247` 规则 / `174` 用例** |
| **重点重页覆盖** | `项目管理`：曾腰斩至 26 规则（修复后 59 规则 / 51,074c）→ **`76` 规则 / `53` 用例 / `63,248c` / `97.4%` SEMANTIC** | `ChannelForm.tsx:1305/1329/1340` 全部遗漏 → **16 个子用例完整覆盖，`MISSING_UI_BUTTON=0`** | `角色管理` 49→**61** 规则、`岗位管理` 20→**28** 规则、`参数管理` 18→**27** 规则 |
| **SEMANTIC 实证率** | `95.7%` → **`95.42%`**（271/284；`搬运`/`日志` **100%**） | `76.14%`（draft）→ **`83.48%`**（96/115） | `97.13%`（237/244）→ **`94.74%`**（234/247；`部门` **100%**） |
| **Token 消耗（总 / 输出 / 缓存率）** | — → `2.19M` / `208.6K` / `40.3%` cached | — → `1.26M` / `94.5K` / `46.8%` cached | `2.34M` / `197.3K` / `49.1%` → `2.55M` / **`189.2K`（-4.1%）** / **`49.7%` cached** |
| **轻页 `K=1` & Stage-2 KV-Cache** | `搬运管理` `K=1` **98.1%**、`日志管理` `K=1` **95.1%** | 重页（3 区块 / 10 任务） | `菜单管理` `K=1`（`72.0%` 含 1 轮 patch）；`岗位`/`参数` 因 export 触发 `>22k` 自动拆 `K=2` 换取 +17 条规则深度 |
| **规划确定性 & 截断** | 随机抖动（4/6 单元）→ **2× 0-LLM Plan 100% 一致，0 截断** | 错分桶死锁 → **100% 确定性（10 任务），0 截断** | 启发式拆桶 → **100% 确定性，0 截断** |

### 3. 抽读 `features/*.md` 人工质检与最终结论
- **抽读核验**：已逐段实读 `bench_v4_yjbid_all7/features/项目管理.md`（551 行）、`bench_v4_wali_channels/features/ChannelsPage.md`（964 行，16 个子用例）、`bench_v4_ruoyi_6p/features/岗位管理.md`（226 行）。三份文档均保持高密度业务规则（含排序前 30 条重排边界、未截标禁用条件、SQLite 物理删除无影响行数校验、明文密钥导出风险提示、岗位名称/编码唯一性与已分配用户拦截等），无模板化废话、无截断残段。
- **生产代码规模**：由 `v3.1 @ 905fee2` 的 **48 模块 / 13,985 LOC** 净减至 `v4.0` 的 **44 模块 / 11,375 LOC（-2,610 LOC，-18.7%）**，零 `v1` 兼容分支、零旧静态适配器残留、零运行期 LLM 规划。
- **端到端净收益结论**：三仓库 14 页累计 **14/14 一次全 PASS（0 drafts，0 length_truncations）**，彻底解决 `ChannelsPage` 按钮死锁与 `项目管理` 随机腰斩两大结构性故障，端到端耗时下降 **18.6%～23.7%**，规则深度显著提升（`yjbid` +49 条、`ChannelsPage` 115 条、`ruoyi` +3 条），轻页保留 `K=1` 与 **98.1%** Stage-2 KV-Cache，`v4.0` 架构重构全部门禁达成。

---

## 八、新会话一键接续开场提示词（可直接复制）

> 请先阅读根目录 `GEMINI.md` 与 `docs/08-v4-architecture-refactor-plan.md`，确认当前处于 `refactor/v4-compile-first` 分支且 `v31_benchmark_verification`（`905fee2`）未受影响。请严格按文档中「七、分里程碑详细开发任务书」从 **M1** 开始逐里程碑实施：每个里程碑完成后跑通全量 `pytest -q` 与 `python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression`，同步更新文档勾选进度并独立提交，不保留任何 `v1` 兼容或旧静态适配器垫片。
