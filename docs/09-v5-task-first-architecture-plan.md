# 09. Code2Req v5.0 架构设计方案（Task-First 极简引擎 SSOT）

> **定位**：本文档为 `code-to-requirements` 引擎彻底脱离 `v3.1` 双轨历史包袱、重构为 **Task-First 极简任务引擎** 的唯一架构真源（SSOT）。  
> **重构基准**：切自 `refactor/v4-compile-first`（`2970292`，44 个生产模块 / 11,375 LOC），目标在保留“CodeGraph 图谱切片 + 行号账本 + 只读双层语义盲审”核心护城河的前提下，实现 **单层全局任务调度、Task 级增量续跑、Plan 阶段 0 读盘、Token 信封闭环**，并将生产代码体量收敛至 **22～26 个模块 / 6,000～7,000 LOC**。

---

## 一、核心原则与 5 条架构红线

1. **事实与调度彻底解耦**：编译期协议只描述代码库的客观业务边界（`Feature → Scope`），不预设运行期 `Task`；运行期由 0-LLM Planner 结合 CodeGraph 真实代码量与当前 `ModelBudgetProfile` 动态生成 `Task[]`。
2. **单一执行模型，彻底消灭双轨**：全系统只有一等公民 `Task` 与唯一单层全局 `TaskScheduler`。删除 `is_progressive`、`is_unit_scoped`、`BehaviorUnitPlan`、双层嵌套线程池与整页推倒重跑逻辑；轻页（`K = 1`）与重页（`K >= 2`）走同一套 DAG，仅在内存中通过可选 `warm_messages` 无侵入复用 KV-Cache。
3. **两阶段懒加载（Plan 阶段 0 读源码）**：`Plan` 与 `audit` 阶段只消费清单 JSON、SQLite 拓扑行区间与 `os.stat()` 字节数，**严禁读盘渲染源码**；仅对缓存未命中的 `Execute` 阶段 Task 按需读盘切片。
4. **统一 Token 度量与预算信封**：全面废除分散在各模块的字符数魔法常量，统一使用 `ModelBudgetProfile` 管理输入甜点、输出预期、工具探索池与盲审批大小，并支持 `audit` 跑前预估 Token 消耗。
5. **正交轮数 + 强熔断 + 原子续跑**：废除杂糅的 `max_steps`，改用 4 项正交轮数旋钮配合“无进展早停”与“单 Task Token 硬顶熔断”；每个 `AnalyzeTask` 按内容哈希独立缓存，重页 10 个 Task 挂了第 10 个，重跑时前 9 个 0-Token 秒跳过。

---

## 二、标准输入协议（Manifest v3：`Feature → Scope`）

标准输入协议位于目标仓库 `.casebuilder/manifest.json` 或分片目录 `.casebuilder/manifest/*.json`（由 `code2req-compiler` Skill 一次性精读源码产出并过 0-Token `audit` 校验）。

### 1. 两层客观业务维度

| 协议层级 | 维度定义 | 职责边界 | 交付/调度映射 |
| :--- | :--- | :--- | :--- |
| **L1：`Feature`** | 独立可交付的业务功能单元（Web 路由页、桌面端窗口或后端业务模块） | 定义最终文档归属、`widget_refs` 共用组件指针、页面级 `permissions` 与可选 `dict_codes` | 对应 1 份最终交付文档 `features/{feature_id}.md` 与 `.json` |
| **L2：`Scope`** | 功能内客观存在的独立交互闭环（主列表、独立弹窗、抽屉、Tab 或业务子模块） | 强闭合绑定 `files[]`（本区块私有源码）、`actions[]`（真实按钮及行号）、可选 `endpoints[]`（补漏端点）与可选 `symbols[]`（CodeGraph 符号起点） | 运行期 0-LLM Planner 拆合 `Task` 的最小语义原子 |

### 2. `version = 3` 完整 JSON Schema 示例

```json
{
  "version": 3,
  "features": [
    {
      "feature_id": "channels_page",
      "title": "渠道管理",
      "module": "channels",
      "entry_ref": "/channels",
      "primary_file": "src/pages/ChannelsPage.tsx",
      "permissions": ["channel:manage"],
      "dict_codes": ["channel_type", "channel_status"],
      "widget_refs": [
        {
          "tag": "confirm-dialog",
          "file": "src/components/ConfirmDialog.tsx",
          "summary": "通用二次确认弹窗，接收 onConfirm 回调"
        }
      ],
      "scopes": [
        {
          "scope_id": "main_list",
          "title": "主列表",
          "files": [
            { "path": "src/pages/ChannelsPage.tsx", "lines": [1, 260] },
            { "path": "src/components/MappingChips.tsx" }
          ],
          "symbols": ["ChannelsPage", "handleDelete", "loadChannels"],
          "actions": [
            {
              "name": "删除",
              "position": "操作列",
              "handler": "handleDelete(row)",
              "permission": "channel:delete",
              "api_ref": "IPC delete_channel",
              "file": "src/pages/ChannelsPage.tsx",
              "line": 218,
              "status": "active",
              "origin": "local"
            }
          ],
          "endpoints": [
            {
              "method": "IPC",
              "path": "delete_channel",
              "callee": "deleteChannel",
              "file": "src/pages/ChannelsPage.tsx",
              "line": 221
            }
          ]
        },
        {
          "scope_id": "channel_form",
          "title": "渠道表单弹窗",
          "files": [
            { "path": "src/components/ChannelForm.tsx" },
            { "path": "src/pages/ChannelsPage.tsx", "lines": [261, 360] }
          ],
          "symbols": ["ChannelForm", "handleSubmit"],
          "actions": [
            {
              "name": "保存",
              "position": "弹窗底部",
              "handler": "handleSubmit",
              "file": "src/components/ChannelForm.tsx",
              "line": 1329,
              "status": "active",
              "origin": "local"
            }
          ],
          "endpoints": []
        }
      ],
      "meta": {}
    }
  ]
}
```

### 3. 相比 `v2` 的 5 项关键收口与机械门禁

1. **支持文件行区间 `files[].lines`（可选）**：当单个巨型页面文件内同时写了主列表与弹窗时，可直接声明 `[start, end]` 行区间；既精准划分前端源码，又给 CodeGraph 提供精确起点。未写 `lines` 时默认整文件。
2. **消除 `component_path` 隐式特权**：`primary_file` / `entry_ref` 退化为纯展示与菜单元数据（允许纯后端功能留空），引擎**只消费 `scopes[].files`**，彻底消除各处 `| {entry.component_path}` 特判。
3. **补回 `dict_codes[]`**：弥补删除旧静态前端扫描后，未命中本地 `DictCatalog` 的前端字典码无法在门禁预警的缺口。
4. **`endpoints[]` 降级为可选补漏**：CodeGraph 已有完整 `client→server` 跨层边的单仓工程可留空或只补动态 URL；分仓/桌面端（如 `ruoyi-ui`、JavaFX）仍显式声明。
5. **5 条 0-Token 机械校验（`ManifestValidator`）**：
   * 严格 `version == 3`，`ConfigDict(extra="forbid")`，全仓分片合并后 `feature_id` 全局唯一、同 Feature 内 `scope_id` 唯一；
   * 沙箱与存在性：`files[].path` 与 `widget_refs[].file` 均在 `client_root` 内且磁盘存在，且 `widget_refs` 严禁混入 `scope.files`；
   * 按钮归属强闭环：`origin == "local"` 的按钮，`file` 必须属于当前 `scope.files`（且若声明了 `lines`，须落入区间）；`origin == "widget"` 的按钮，`file` 或 `widget_tag` 必须命中当前 `feature.widget_refs`（二者同填时须匹配同一组件）；`active` 按钮禁含 `{{...}}` 插值；
   * 归一化端点跨 Scope 互斥：经 `PathNormalizer` 归一化后的 `(method, canonical_path)` 在同一 `Feature` 不同 `Scope` 间严禁重复；
   * `±3` 行源码锚点核验：仅对有 `line` 的声明按需流式抽检该行窗口（绝不预热 `RepoIndex` 全文缓存，不全量拼装渲染字符串）。

---

## 三、CodeGraph 符号级对齐与 0 读盘物理估算

### 1. 统一后端目标模型：`ResolvedTarget`

无论后端入口来自 CodeGraph 跨层边还是声明式 `endpoints[]`，在 Plan 阶段第一步全部归一化为统一的 `ResolvedTarget`：

```python
@dataclass(frozen=True)
class ResolvedTarget:
    target_id: str          # 命中本地图谱时为 CodeGraph node_id；外部未命中为 "ext:{METHOD}:{path}"
    scope_id: str           # 唯一归属的 Scope ID
    method: str             # HTTP/IPC/RPC/EVENT
    path: str               # 展示路径或命令名
    matched: bool           # 是否命中本地 CodeGraph 后端节点
    controller_file: str    # 后端入口文件（用于超载拆分分组）
    controller_line: int
    source: str             # "codegraph" | "manifest"
```

### 2. 前后端对齐两级通道（符号/行区间级主查 + 声明式补漏）

* **主通道（CodeGraph 符号/行区间级跨层 CTE）**：
  * **第 0 跳种子精确定位**：对每个 `Scope`，不再以整个文件为起点（避免单文件多弹窗串台或共享 `api.ts` 扇出 173 个命令），而是按文件分流构造种子节点集合：
    1. 若显式 `scope.symbols` 在某文件有命中，仅对该文件走 Priority `0` 符号种子（不吞掉同一 Scope 下未命中符号的兄弟文件）；
    2. 其余文件：若声明了 `files[].lines`，以该行区间覆盖节点 **UNION** 派生 `handler_symbols`（Priority `1`），兼顾非按钮挂载查询（`useEffect`/`onMounted`）与按钮句柄；若跨 Scope 共享未分区间文件且命中 `handler_symbols`，以 `handler_symbols` 隔离（Priority `1`）；
    3. 仅当某独占文件未命中显式 `symbols` 且未声明 `lines` 时，退化为该文件全节点（Priority `2`）。
  * **CTE 透传 `origin_scope_id` 与 `origin_file`**：沿前端 `calls` / `references` 向下遍历（`depth <= 4`），命中 `json_extract(edges.metadata, '$.tier') = 'client→server'` 时直接返回 `(origin_scope_id, origin_file, target_node_id, channel, command/path)`，**天然自带精确 `scope_id` 归属**，彻底修复旧版 `origin_file` 断链问题。
* **补漏通道（声明式 `scope.endpoints[]` + `PathNormalizer`）**：
  * 遍历 `scope.endpoints[]`，先检查是否已被主通道命中（按归一化 `(method, path)` 去重）；未命中的走 `PathNormalizer` 匹配 CodeGraph `kind = 'route'` 节点并映射为 `ResolvedTarget(matched=True)`；仍未命中则生成外部契约目标 `ResolvedTarget(matched=False)`。

### 3. Plan 阶段 0 读盘：基于 SQLite 元数据与 `stat()` 的三维估算

新增纯元数据查询接口 `GraphStore.query_call_tree_meta(target_node_id, max_depth=6) -> List[NodeSpanMeta]`，**不调用 `_read_source_snippet()`，完全不碰业务源码文件**，只返回 `(node_id, kind, file_path, start_line, end_line, depth)`。

基于纯元数据，单次规划耗时 **1～5ms** 即可精确算出每个 `Scope` / 候选 `Task` 的 **三维物理开销**：

1. **后端去重代码行数与 Token 估算**（仅计 `kind IN ('method', 'function')` 且排除 DTO/VO/零出边短访问器，按 `file_path` 合并重叠 `[start_line, end_line]` 区间，单节点封顶 100 行，缺失行号给默认权重 25 行）：
   $$L_{\text{be}} = \sum_{(f, s, e) \in \text{merge\_spans}(\text{exec\_nodes})} \min(e - s + 1,\; 100)$$
   $$T_{\text{be}} = 12 \times L_{\text{be}}$$
2. **前端私有文件 Token 估算**（仅统计 `scope.files`，严禁计入 `widget_refs`；整文件用 `os.stat(path).st_size`，带 `lines` 区间按占比估算）：
   $$T_{\text{fe}} = \sum_{f \in \text{scope.files}} \lceil 0.30 \times \text{utf8\_bytes}(f) \rceil$$
3. **预期输出 Token 估算**（防长输出截断；若启用思考模式则再乘 `1.8`）：
   $$T_{\text{out}} = 500 + 70 \times N_{\text{active\_actions}} + 650 \times N_{\text{write\_targets}} + 350 \times N_{\text{read\_targets}}$$

---

## 四、单层全局 `TaskScheduler` 与 Task 级缓存模型

### 1. 一等公民 `TaskSpec` 与三节点极简 DAG

彻底删除 `PageBehaviorPlan`、`ExecutionPlan.is_progressive`、`UnitScope.is_unit_scoped`、`pipeline.py` + `runner.py` 双层线程池。全仓加载后，0-LLM Planner 一次性产出扁平的全局任务图（每个 `Feature` 对应一个标准 3 层子 DAG）：

1. **`AnalyzeTask`（叶子节点 · 调 LLM + 只读双层门禁）**：
   * 每个 Task 绑定不可变的 `AnalyzePayload`：`scope_ids`、`files`（仅私有本地文件，不含 `widget_refs`）、`target_ids`（后端 `ResolvedTarget` 列表）、`mandatory_actions`（本 Task 必覆按钮）、`is_primary_ui`（是否负责区块共用 UI 与无 `api_ref` 通用按钮）。
   * 无论一个 Feature 有 1 个还是 10 个 `AnalyzeTask`，**执行器 `TaskExecutor` 只走唯一一套代码路径**。
2. **`ReduceTask`（汇聚节点 · 0-LLM 纯函数）**：
   * 依赖：`deps = [本 Feature 全部 AnalyzeTask.task_id]`。
   * 动作：仅当全部前置 `AnalyzeTask` 为 `PASS` 时执行——全局重排 `BR_001..BR_nnn`、静态表锚定并查集去重、附录水合（权限、接口实证标记、静态物理表）、O(1) 全页必覆按钮守恒校验 → 产出定稿 `VerifiedFeatureSrs`。任意前置 Task 失败则短路跳过，已通过的兄弟 Task 缓存完好保留。
3. **`TestCaseTask`（后置用例节点 · 调 LLM + 门禁）**：
   * 依赖：`deps = [ReduceTask.task_id]`。
   * 动作：按本 Feature 的 `AnalyzeTask` 分片对应派发（1 个 `AnalyzeTask` 对应 1 个 `TestCaseTask`，K 个对应 K 个并行），直接绑定定稿全局 `BR_xxx`，合并后 0-LLM 全局重排 `TC_001..TC_nnn` 并经 `AssetRepository` 原子发布至 `features/`。

### 2. 0-LLM Planner 三维确定性拆合规则

对于每个 `Feature`，Planner 按以下 3 条 100% 确定性规则生成 `AnalyzeTask[]`：

1. **规则 ① · 轻页自动合并（`K = 1`）**：若整页所有 `Scope` 合并后同时满足 4 项上限——`routes <= max_routes (6)`、`T_be <= split_backend_tokens (6,500)`、`T_fe <= max_frontend_tokens (7,500)`、`T_out <= 0.6 * max_output_tokens`——直接合并为 **1 个 `AnalyzeTask`**（`is_primary_ui = True`）。
2. **规则 ② · 达标 Scope 1:1 映射**：整页超限时，逐个检查每个 `Scope`：
   * 若满足上述 4 项上限 → 直接产出 **1 个 `AnalyzeTask`**；
   * 若 `target_ids` 为空但存在活跃必覆按钮（纯 UI 弹窗）→ 独立产出 **1 个纯 UI `AnalyzeTask`**。
3. **规则 ③ · 超载单 Scope 内部拆分与“最轻子桶当主任务”**：
   * 仅对超限且 `len(target_ids) >= 2` 的单个 `Scope`，按 **① 后端 `controller_file` → ② 去公共前缀后的静态路径子段 → ③ CodeGraph 去重合并行数最小增量装箱** 递归二分，直到每个子桶达标（单目标自身超限则独占 1 桶防死循环）。
   * **文件与按钮分配（修复旧版 P1-1 与 P2-1）**：
     * 所有子任务只继承该 `Scope` 的 `local` 私有 `files`（绝不因 `origin="widget"` 按钮把共享组件拉进前端渲染预算）；
     * 带 `api_ref` 且命中某子桶路由的按钮跟随该子桶；
     * **选择 `T_be` 最小（最轻）的子桶设为 `is_primary_ui = True`**，承接该 Scope 内全部无 `api_ref` 通用按钮与 `runtime` 按钮；其余重后端子桶标 `is_primary_ui = False` 专注深层接口规则，消除长尾短板。

### 3. 内容寻址 Task 级缓存与原子 `--resume`

每个 `TaskSpec` 在 Plan 阶段计算确定性 `input_hash`：

```text
input_hash = sha256(
    task_kind
    + sorted(local_file_content_hashes)      # 仅本 Task 的私有前端文件 SHA256
    + sorted(backend_span_file_hashes)       # 本 Task 后端调用树涉及文件的 SHA256
    + canonical_json(actions + targets + rules + dict_subset)
    + prompt_version + gate_version + model_profile_id
)[:16]
```

* **缓存目录**：`{output_dir}/.cache/tasks/{task_id}.{input_hash}.json`。
* **命中判定**：开启 `--resume` 时，只要对应 `input_hash` 的缓存文件存在且 `passed == True`，该 Task **0 读源码、0 Token 直接复用产物**。
* **增量收益**：
  * 重页 10 个 Task 中第 10 个失败，修复或重跑时前 9 个秒跳过；
  * 修改某个弹窗组件代码，只触发关联这 1 个弹窗的 `AnalyzeTask` 与其下游 `ReduceTask` / `TestCaseTask`，其余区块零开销。

### 4. 单层全局调度与 `K = 1` 无侵入 KV-Cache 透传

* **全局单层 `TaskScheduler`**：只维护 **1 个全局 `ThreadPoolExecutor(max_workers=W)`** 与就绪队列（Ready Queue）。全仓所有 Feature 的所有 `AnalyzeTask` 混合排程，优先按 `(feature_remaining_tasks, -est_tokens)` 调度（优先让接近收尾的 Feature 尽快完成交付，避免尾部空转）。
* **纯优化层 KV-Cache 透传**：当某 Feature 只有 1 个 `AnalyzeTask` 且本次实际执行了 LLM（非磁盘缓存恢复），该 Task 在内存返回对象中附带可选的 `warm_messages`（不写入磁盘缓存）。紧随其后的 `ReduceTask` 透传该内存引用给 `TestCaseTask`：
  * 若 `warm_messages` 存在且 `est_tokens(warm_messages) <= profile.stage2_prefix_cache_tokens (35,000)` → 直接续接前缀，保留 **98%+ KV-Cache**；
  * 否则（`K >= 2` 或缓存命中恢复）→ 基于定稿 `VerifiedFeatureSrs` 独立合成用例。架构代码完全零双轨分叉。

---

## 五、`ModelBudgetProfile` Token 信封与 4 项正交轮数熔断

### 1. 零依赖轻量 Token 估算器（`case_builder/budget.py`）

* **Plan 阶段（0 读盘）**：使用第三节公式（`0.30 * utf8_bytes` 与 `12 * merged_lines`）。
* **Execute 阶段（内存文本）**：统一替代所有 `len(text)` 字符判定：
  $$T(s) = \lceil 0.70 \times N_{\text{non\_ascii}}(s) + 0.28 \times N_{\text{ascii}}(s) \rceil$$

### 2. 统一 `ModelBudgetProfile` 预算信封

以大模型高精度代码审计的 **32K 注意力甜点**（而非 128K 物理窗口）为默认锚点，通过 `.casebuilder.yml` 可一键切换档位（如 `compact-16k` / `standard-32k` / `extended-64k`）：

| 预算槽位字段 | 默认值 (`standard-32k`) | 说明与约束 |
| :--- | :---: | :--- |
| `fixed_scaffold_tokens` | `3,500` | System Prompt + JSON Schema + 命中的 `writer` 规则 + 骨架摘要（字节恒定保缓存） |
| `max_frontend_tokens` | `7,500` | 单 Task 独享前端私有文件公平预算（≈ 25 KB UTF-8）；严禁内联 `widget_refs` |
| `split_backend_tokens` | `6,500` | Planner 触发超载拆分的后端去重代码上限（≈ 540 行） |
| `max_backend_tokens` | `9,000` | 单 Task 实际注入后端切片硬顶（为共享层与跨层调用留出 2,500 缓冲） |
| `max_single_snippet_tokens` | `1,200` | 单个方法/函数切片上限（≈ 100 行） |
| `tool_pool_tokens` | `6,000` | 单 Task 全部工具返回累计预算（单次工具返回软顶 `800`）；池满立即切 `DRAFT` |
| `repair_feedback_tokens` | `2,500` | 门禁驳回后回灌的冲突源码原文与缺漏按钮清单上限 |
| `max_output_tokens` | `16,384` | 单次 LLM 输出上限；Planner 保证 `T_out <= 0.6 * max_output_tokens` |
| `verifier_batch_tokens` | `4,500` | Tier-2 零历史语义盲审单批上限（且 `<= 10` 条规则） |
| `stage2_prefix_cache_tokens` | `35,000` | `K = 1` 热会话续接 KV-Cache 的前缀上限（替代旧 `140,000` 字符） |
| `max_task_total_tokens` | `80,000` | **单 Task 硬熔断红线**（含 Explore + Draft/Patch + Verifier 累计真实 Token） |

### 3. 四项正交轮数旋钮 + 两道硬熔断铁律

彻底删除旧版杂糅的 `max_steps`，`AgentLoop` 只接受以下 4 个互不干扰的轮数参数：

| 旋钮 | 默认值 | 语义与触发条件 |
| :--- | :---: | :--- |
| `explore_turns` | 完整 Task `0`；有缺口最多 `2` | 85%+ 源码齐备的 Task 首轮直出 `DRAFT`；仅当存在前端截断、后端未内联关键节点或 `HIGH` 级盲区时开放最多 2 轮，且 Prompt 强制要求**单轮并行批量发起多个工具调用** |
| `repair_turns` | `1`（严格模式上限 `2`） | 门禁驳回自愈配额。若 `MISSING_UI_BUTTON` 或 `ANCHOR_LINE_UNOBSERVED` 指向 `SourceLedger` 未读区间，自动开放 1 轮定向补读再出 `PATCH`；否则 0 工具轮带冲突源码直出 `PATCH` |
| `format_retries` | `1` | 仅用于 JSON 语法/Schema 校验失败、空壳输出或长度截断（截断自动降级 `reasoning_effort="none"`），不消耗业务门禁配额 |
| `testcase_turns` | `1 + 1` | `TestCaseTask` 固定 1 轮生成 + 最多 1 轮门禁纠偏，永不触发工具循环 |

**两道硬熔断铁律（内置于 `AgentLoop`）**：
1. **无进展早停（No-Progress Early Stop）**：每次 `PATCH` 后比对 Tier-1 + Tier-2 的 `ISSUE` 签名集合 `(code, anchor_or_button)`；若错误数未严格减少或核心错误原地踏步，立刻终止并标 `FAIL`。
2. **双红线熔断器（Circuit Breaker）**：单个 `AnalyzeTask` 满足以下任一条件立即熔断落草稿标 `FAIL`：① 主对话 LLM 调用次数达到 `5` 次；② `RunTelemetry` 统计该 Task 累计消耗（含盲审）超过 `profile.max_task_total_tokens (80,000)`。

### 4. `audit` 跑前预算预估报告

由于 Plan 阶段 0 读盘即可算出全仓 DAG 与三维 Token 估算，`code2req audit` 直接输出 **跑前体检 + 成本预估**：
* 机械门禁：`ANOMALY_MANIFEST_DRIFT` 必须为 `0`；
* 规划拓扑：总 `Feature` 数、总 `AnalyzeTask` 数、轻页 `K=1` 占比、最大单 Task 估算 `T_fe / T_be / T_out`；
* 费用预估：按“正常一次过基线”与“含 15% 重试上限”给出全仓预计总 Input / Output Token 区间。

---

## 六、目标代码拓扑与存量处置清单（11.4K → ~6.5K LOC）

严格维持 **5 层自底向上单向 Import DAG**，模块由 44 个压至 **24 个**，预计总代码量 **~6,500 LOC**：

```text
case_builder/                         # 目标总计 ~6,500 LOC (较 v4.0 11,375 LOC 再减 ~43%)
├── L0 契约与预算 (无业务依赖)          # ~1,100 LOC
│   ├── config.py                     #   PipelineConfig + ProjectConfig + ModelBudgetProfile
│   ├── budget.py                     #   [新增] Plan/Execute 双模式 Token 估算器 + 预算裁剪原语
│   ├── entities.py                   #   FeatureAsset / TaskSpec / TaskResult / Patch 领域契约
│   ├── languages.py                  #   多语言扩展名、围栏语言、行锚点正则
│   └── utils.py                      #   LLMBaseModel、路径沙箱、原子写盘、编号行渲染
├── L1 代码图谱与协议 (0 读源码规划底座)  # ~1,750 LOC
│   ├── workspace/
│   │   ├── repo_index.py             #   单次遍历文件索引、stat 字节数与 SHA256 缓存
│   │   ├── normalizer.py             #   PathNormalizer 路由/协议归一化
│   │   ├── schema_extractor.py       #   ISchemaExtractor SPI + JavaOrmSchemaExtractor
│   │   └── graph_store.py            #   [瘦身+升级] 符号/行区间级跨层 CTE + 0 读盘元数据查询
│   └── manifest.py                   #   [重写] 纯 v3 Feature/Scope 加载与 5 条 0-Token 校验
├── L2 规划与按需上下文装填             # ~950 LOC
│   ├── planner.py                    #   [重写] 0-LLM 三维预算拆合 → 扁平 Task DAG + input_hash
│   ├── context_loader.py             #   [合并精简] 懒加载单个 Task 的 7.5K 前端 + 9K 后端切片
│   ├── catalog.py                    #   DictCatalog 轻量字典/菜单/角色目录
│   └── rules.py                      #   .casebuilder/rules.yml 4 字段便携规则层
├── L3 网关、执行内核与只读门禁          # ~1,950 LOC
│   ├── llm/provider.py               #   OpenAI 兼容同步连接池网关 + Task 级 RunTelemetry
│   ├── llm/schema.py                 #   Pydantic Prompt 模板生成与校验错误压缩
│   ├── agent/ledger.py               #   SourceLedger 精确行区间账本
│   ├── agent/tools.py                #   4 个只读调查工具（共享 RepoIndex / GraphStore）
│   ├── agent/prompts.py              #   Stage-1 / Stage-2 提示词唯一真源（含并行工具指令）
│   ├── agent/critic.py               #   Tier-1 确定性门禁 + 3 条语言无关 rule_lint
│   ├── agent/verifier.py             #   Tier-2 零历史语义盲审器（按 verifier_batch_tokens 装箱）
│   ├── agent/gate.py                 #   只读 VerificationGate（含未读按钮行解锁）
│   ├── agent/loop.py                 #   [升级] 4 项正交轮数 + 无进展早停 + Token 硬熔断器
│   └── agent/executors.py            #   [合并精简] Analyze / Reduce / TestCase 三类 Task 执行器
└── L4 调度、仓储与入口                 # ~750 LOC
    ├── scheduler.py                  #   [新增] 单层全局 TaskScheduler + .cache/tasks/ 原子续跑
    ├── store/repository.py           #   PASS 正式交付 (features/) 与 FAIL 墓碑隔离 (drafts/)
    ├── store/exporters.py            #   Markdown / JSON / CSV / DATA_DICTIONARY 导出
    ├── audit.py                      #   [重写] 0 读盘 v3 门禁 + DAG 体检 + Token 费用预估
    └── cli.py                        #   5 子命令: scan | audit | build | all | export
```

### 存量代码处置矩阵

| 处置动作 | 涉及旧模块 | 原体积 | 目标处置说明 |
| :--- | :--- | :---: | :--- |
| **彻底删除** | `pipeline.py`、`agent/runner.py`、`context/progressive.py`、`agent/models.py`、`requirements.txt` 中的 `tree-sitter*`、`tests/semantic_fixtures/` | ~55 KB | 全部由一等公民 `TaskSpec` + `planner.py` + `scheduler.py` 取代，彻底消灭双层线程池与 `is_progressive` 双轨分支 |
| **大刀重写与合并** | `context/formatter.py`（32.7K）+ `context/builder.py`（19.2K）→ `context_loader.py` | ~52 KB → ~12 KB | 删掉全部提前读盘逻辑、启发式前端调用点反查与复杂多轮字符排版；改为仅对缓存未命中 Task 懒加载渲染 |
| **大刀重写与合并** | `agent/merger.py`（25.8K）+ `stage1.py`（10.5K）+ `stage2.py`（12.4K）→ `agent/executors.py` | ~49 KB → ~18 KB | 合并为 3 个无状态执行函数（`run_analyze` / `run_reduce` / `run_testcase`），删除双分支判断、冗余去重键与兼容字段 |
| **精简升级** | `frontend/manifest.py`（26.6K）→ `manifest.py`、`agent/planner.py`（17.3K）→ `planner.py`、`workspace/graph_store.py`（39.7K） | ~84 KB → ~45 KB | `manifest.py` 去掉加载期源码渲染；`graph_store.py` 拆出 0 读盘元数据查询与符号/行区间级跨层 CTE |
| **原样复用** | `ledger.py`、`tools.py`、`critic.py`、`verifier.py`、`gate.py`、`provider.py`、`schema.py`、`schema_extractor.py`、`normalizer.py`、`repository.py`、`exporters.py` | ~175 KB | 核心实证护城河，仅把内部字符常量切到 `ModelBudgetProfile` 与 `budget.est_tokens()` |

---

## 七、分阶段实施路线图与进度跟踪（Progress Tracker）

| 里程碑 | 核心交付范围 | 状态 | Commit | 必须通过的硬门禁 |
| :---: | :--- | :---: | :---: | :--- |
| **M0** | `v5.0` Task-First 架构设计 SSOT 定稿 + 双驱动 Skill 同步至 Manifest v3 | `[x]` | `57504b6` / `dde7d20` / `9716113` | 文档与 `skills/code2req-compiler`、`skills/code2req` 全部对齐至 v5 Task-First + Manifest v3，已提交至 `refactor/v5-task-first` |
| **M1** | 协议、预算与 0 读盘图谱底座：`budget.py`、`ModelBudgetProfile`、`manifest.py`（`v3` + 5 条校验）、`workspace/models.py`、`graph_store.py`（符号/行区间级跨层 CTE + 0 读盘 `query_call_tree_meta`）、清理 `tree-sitter*` | `[~]` | `793d7eb` / `c989164` / `d5b2c85` / `993d4f6` / `bca0920` / `63f92a3` / `2fdbc73`（代码与 P1/P2 加固已完成，待本地全量验收） | 单测覆盖 `v3` 全部 5 条门禁、符号级单文件多区块隔离、0 读盘行数估算精度；`pytest -q` 全绿 |
| **M2** | 0-LLM Task Planner 与单层 `TaskScheduler`：`TaskSpec`/`TaskResult`、`planner.py`（三维拆合 + 最轻子桶主任务）、`context_loader.py`（懒加载，严禁内联 `widget_refs`）、`scheduler.py`（单层线程池 + `.cache/tasks/` 原子续跑 + `warm_messages`） | `[ ]` | — | 单测验证：10 个 Task 中第 10 个失败后重跑，前 9 个 0-Token 跳过；`K=1` 保留 `warm_messages`；`widget` 按钮不内联源码 |
| **M3** | 执行内核收口、旧代码清零与 `audit` 升级：合并 `agent/executors.py`；升级 `loop.py`（4 项正交轮数 + 无进展早停 + 80K Token 熔断）；删除 `pipeline.py`/`runner.py`/`formatter.py`/`progressive.py`；`audit.py` 输出跑前 Token 预估；6 套黄金基准迁 `v3` + 新增 v5 机械守卫 | `[ ]` | — | 生产总 LOC `<= 7,500`；`test_architecture_guards.py` 锁死零 `is_progressive` / 零双层线程池 / 零 Plan 期读盘；6/6 黄金基准 PASS |
| **M4** | 三仓实证回归（对标 `v4.0` M5 基线）：`qh-wz-yjbid`（7 页）、`WaLiAPI`（`ChannelsPage`）、`ruoyi`（6 页）全量复跑并入仓归档 `run_summary.json` | `[ ]` | — | 14/14 一次全 PASS（`drafts = 0`、`truncations = 0`）；全仓总 Token 较 `v4.0` 下降 `>= 30%`；`K=1` 轻页 KV-Cache `>= 95%`；人工注入 1 个 Task 失败后 `--resume` 仅重跑该 1 个 Task |

### M1 实施明细与验收清单

**已提交至 `refactor/v5-task-first`（`[x]`）**：
* [x] **`57504b6`**：M0 架构设计 SSOT 定稿（`docs/09-v5-task-first-architecture-plan.md`）。
* [x] **`dde7d20` / `9716113`**：同步 `skills/code2req-compiler/{SKILL.md,references/manifest-schema.md}` 与 `skills/code2req/SKILL.md` 至 Manifest v3（`Feature → Scope`）与 v5 Task-First 流程。
* [x] **`793d7eb`**：新增 L0 `case_builder/budget.py`（Plan 0 读源码 / Execute 中英混排双模式 Token 估算器、`ModelBudgetProfile` 三档预设与 4 项正交轮数、`allocate_token_budget`、`truncate_to_token_budget`），扩展 L1 `case_builder/workspace/{models.py,__init__.py}`（`FileSpanSpec`、`ScopeSeedSpec`、`NodeSpanMeta`、`CallTreeMeta`、`merge_line_spans`、`estimate_merged_backend_budget`），新增单测 `case_builder/tests/test_budget_and_workspace_models.py`。
* [x] **`c989164`**：新增 L1 `case_builder/manifest.py`（严格 `version = 3` `Feature → Scope` Schema、`extra="forbid"`、单文件与分片 `ManifestLoader`、5 条 0-Token / 0 全文渲染 `ManifestValidator` 与按需 `±3` 行窗口抽检），新增独立单测 `case_builder/tests/test_manifest_v3.py`。
* [x] **`d5b2c85`**：清理 `requirements.txt` 与 `pyproject.toml` 中已废弃的 `tree-sitter>=0.23.0` 与 `tree-sitter-typescript>=0.23.0` 依赖。
* [x] **`993d4f6`**：更新 `case_builder/tests/test_architecture_guards.py` 中 `test_strict_five_layer_import_dag` 的 `layer_map`，补登记 `"budget": 0` 与 `"manifest": 1`。
* [x] **`bca0920`**：在 `case_builder/config.py` 的 `ProjectConfig` 中挂载 `budget: ModelBudgetProfile` 配置段（支持 `.casebuilder.yml` 字符串档位简写、`{preset, ...}` 局部覆写、预设 `profile_name` 展开与非法档位校验），并补充单测至 `case_builder/tests/test_budget_and_workspace_models.py`。
* [x] **`63f92a3`**：升级 `case_builder/workspace/graph_store.py`（`_build_scope_seed_cte` 支持 `ScopeSeedSpec` 按 `symbols[]` → 严格包含行区间 → 整文件三级优先级构造种子并透传 `origin_scope_id` / `origin_file` / `seed_priority`；抽离纯 SQLite `_query_call_tree_rows` 并新增 0 读盘 `query_call_tree_meta` 与 `_meta_cache`；`_populate_slice_from_cte` 复用同一拓扑查询），新增单测 `case_builder/tests/test_graph_store_v5.py`。
* [x] **`2fdbc73`**：M1 审查加固（P1 + P2-1/2/3 + 行数收口）：`ScopeSeedSpec` 拆分显式 `symbols` 与派生 `handler_symbols`，`_build_scope_seed_cte` 按文件分流并将 `files[].lines` 与 `handler_symbols` 做 `UNION`（修复非按钮挂载接口及多文件 Scope 漏采）；`ManifestValidator` 加固 `origin == "widget"` 缺 `file` 时的 `widget_tag` 闭环校验，并将 `_line_count` / `_read_anchor_window` 统一为纯流式读取严禁预热 `RepoIndex` 全文缓存；`query_call_tree_meta` 按归一化 `(tid, tkind, eff_lang, eff_depth)` 建缓存键；收紧 `graph_store.py` 至 899 行（远低于 950 行守卫上限），并补齐回归单测。

**M1 收尾验收项**：
* [x] **1. 升级 `case_builder/workspace/graph_store.py` 并补齐单测**（`63f92a3` / `2fdbc73`）：
  * 已完成 `discover_cross_tier_targets(..., scope_seeds=...)`、`_query_call_tree_rows()`、0 读盘 `query_call_tree_meta()`（含 `eff_lang` 缓存键与 `handler_symbols` 拆分）及 `case_builder/tests/test_graph_store_v5.py`。
* [x] **2. 更新架构守卫 `layer_map`（`case_builder/tests/test_architecture_guards.py`）**（`993d4f6`）：
  * 已在 `test_strict_five_layer_import_dag` 的 `layer_map` 中补登记 `"budget": 0` 与 `"manifest": 1`。
* [x] **3. 挂载预算配置与清理废弃依赖**（`d5b2c85` / `bca0920`）：
  * [x] 从 `requirements.txt` 与 `pyproject.toml` 删除已无消费者的 `tree-sitter>=0.23.0` 与 `tree-sitter-typescript>=0.23.0`（`d5b2c85`）；
  * [x] 在 `case_builder/config.py` 的 `ProjectConfig` 中挂载可选 `budget: ModelBudgetProfile` 配置段（支持预设字符串与 `{preset, ...}` 覆写）并补齐单测（`bca0920`）。
* [ ] **4. M1 全量验收收口**：
  * 本地 `git pull` 后运行 `pytest -q` 与 `python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression` 全绿后，将进度表中 M1 状态更新为 `[x]` 并进入 M2。

---

## 八、新会话一键接续开场提示词

> 请先阅读根目录 `GEMINI.md` 与 `docs/09-v5-task-first-architecture-plan.md`，确认当前处于 `refactor/v5-task-first` 分支且 `refactor/v4-compile-first`（`2970292`）未受影响。当前 M0（`57504b6` / `dde7d20` / `9716113`）已完成，M1 全部代码、P1/P2 审查加固与单测均已提交（`793d7eb`、`c989164`、`d5b2c85`、`993d4f6`、`bca0920`、`63f92a3`、`2fdbc73`）。请先本地跑通 `pytest -q` 与黄金基准审计将 M1 标为 `[x]`，再按序推进 **M2 → M4**，每里程碑同步更新进度表与 Commit SHA，严禁保留 `is_progressive` 双轨或旧版提前读盘兼容垫片。
