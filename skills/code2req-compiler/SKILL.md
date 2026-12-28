---
name: code2req-compiler
description: 将任意新仓库（Vue 2/3、React、Tauri、JavaFX、Qt/WPF、纯后端服务或混合端等）按仓预编译为 Code2Req v5 引擎唯一消费的 `version = 3` 标准声明式协议 `.casebuilder/manifest.json`（`Feature → Scope` 两层模型，L2 `Scope` 按业务原子能力组织，含私有文件及可选行区间、CodeGraph 符号起点、共用组件指针、真实按钮清单、字典编码与可选补漏端点），并通过 0-Token `audit` 门禁验收。当用户要接入新项目、解决共用组件/“更多”菜单漏按钮、按业务原子拆分复杂页面，或将测试环境运行时按钮与源码真源融合后交给 Code2Req 生成需求文档时使用。
---

# Code2Req Repo Pre-Compiler（按仓一策预编译流程 · `version = 3`）

本 Skill 负责把**框架方言与采集复杂度消化在目标仓库的一次性预编译阶段**，输出一份零漂移、零伪造的 `version = 3` 清单（`.casebuilder/manifest.json` 或分片 `.casebuilder/manifest/*.json`）交给通用 Task-First 引擎 `case_builder`。

**核心原则：引擎与协议守死通用，预编译阶段靠 Agent 语义精读而非脆弱正则脚本；编译器只忠实描述客观业务交付单元 `Feature` 与业务原子能力 `Scope`，绝不在编译器里编造运行期 `tasks`。** 轻页可写 1~N 个业务原子 `scope`，重页按独立业务原子写 N 个 `scope`；运行期轻页自动合并（`K=1` 保留 98%+ KV-Cache）、重页多原子 First-Fit 合箱（优先聚合共享后端接口与同文件原子）以及超载单 `scope` 兜底二分，全部由引擎 0-LLM Planner 结合 CodeGraph 行数与 `ModelBudgetProfile` 自动完成。

完整字段规范、v2→v3 字段对照与 Playwright 只读探针样例见 `references/manifest-schema.md`。

---

## 阶段 1：仓库侦察（明确“一仓一策”）

先摸清目标仓库的 5 项事实，再动手生成协议：
1. **交付单元 `Feature` 真源**：前端路由表、动态菜单表、桌面端主界面菜单注册类或后端业务模块入口，以及用户本次指定要编译的范围（建议先拿 **1~3 个代表性复杂功能** 试点跑通）。
2. **业务原子能力 `Scope` 与共用组件边界**：
   - 按**独立业务目标**（如列表检索、新增/编辑、删除、审批、导出、状态变更或后端业务操作）拆分 `scopes[]`，**不按 UI 物理容器（主列表/弹窗/抽屉）割裂同一业务流**；触发入口与承载表单跨文件时一并写入同一 `scope.files[]`，仅用于调制同一主能力的辅助控件归入该主原子；
   - 多个业务原子共享同一大文件时，优先通过 `scope.symbols[]` 与 `actions[].handler` 做符号级跨层追踪（`files[].lines` 降级为巨型文件可选优化项）；
   - 找出多页复用的公共表格、搜索栏、“更多”下拉菜单、公共上传/审批弹窗所在目录 → **只进 `feature.widget_refs[]`，严禁塞进任何 `scope.files[]`**。
3. **CodeGraph 跨层边覆盖度**：确认该仓是单仓全栈（如 Tauri / Next.js / 全栈 TS，CodeGraph 已合成完整 `client→server` 跨层边，此时优先填写 `scope.symbols[]` 与按钮 `handler`，`scope.endpoints[]` 仅作动态 URL 补漏），还是前后端分仓 / 桌面端 / 自定义代理（如 `ruoyi-ui`、JavaFX，需要显式填全 `scope.endpoints[]`）。
4. **按钮、权限与字典组织方式**：确认该仓是模板直写按钮、配置数组驱动（如 `columns.ts` / `custom.js`）、桌面端 FXML/XAML 绑定，还是依赖后端下发；同时留意页面引用的数据字典编码（收入 `feature.dict_codes[]`）。
5. **是否有可访问的测试环境**：如果用户提供了 Web 测试环境 URL 和登录态，优先结合运行时实测抓全真实可见按钮（尤其是折叠在“更多”下拉里的子项）。

---

## 阶段 2：按仓采集真实事实

根据阶段 1 的侦察结果自由选用最高效的组合：

- **路径 A（Web 仓 + 有测试环境，强烈推荐）**：
  1. 先看一眼目标页面的实际 DOM / UI 库写法，参考 `references/manifest-schema.md` 中的样例，**现场改写一个贴合当前项目类名和触发词的一次性只读 Playwright 脚本**，抓取可见按钮、安全展开“更多”/操作下拉菜单并记录 XHR/fetch 请求（**红线：只点下拉触发器，严禁点击删除/提交/审批等写操作项**）。
  2. **拿到运行时按钮列表后**，逐项按所属业务原子归入对应 `scope.actions[]` 并回源码反查 `file`、`line`、`handler`、`permission`、`trigger_condition` 和 `api_ref`；确实由后端动态下发、源码无固定行的按钮，保留 `origin: "runtime"` 且 `file` 留空。
  3. 顺手从源码补齐测试环境当前数据状态未触发的条件按钮（标注 `trigger_condition`）、已注释按钮（标为 `status: "commented"`）及页面引用的 `dict_codes[]`。
- **路径 B（纯离线仓 / JavaFX / 桌面端 / 纯后端 / 多页分模块编译）**：
  1. **按菜单树/业务模块拆任务**：先盘点菜单树、路由表或模块清单，按业务模块规划分片 `.casebuilder/manifest/<module>.json`，禁止一把梭哈把全仓几十个功能塞进单个文件。
  2. **逐功能精读源码（核心硬要求）**：对目标模块下的每个 `Feature`，**逐个精读**主视图、各独立弹窗/子视图私有伴随文件（可先核对主视图 `import` 或 CodeGraph `imports` 边，确认未遗漏独占的私有子弹窗/子表单组件，同时排除多页共用组件）、相关 API 定义、字典常量及共用组件契约，按独立业务原子分别归入 `scopes[]`。**严禁用一次性正则扫描脚本直接批量生成最终 `actions[]` / `endpoints[]`**。
  3. **脚本反向对账查漏（只查不生）**：精读落盘后，可在 `/tmp` 运行一次性只读对账脚本（用完即删），将模板中全部 `@click`/`v-auth`/事件绑定行号与已落盘的 `scopes[].actions[]` 交叉比对，确认既无遗漏也未误录孤儿弹窗与死代码。

---

## 阶段 3：落盘 `version = 3` 清单（严格 6 条红线）

- 单功能试点直接写入 `.casebuilder/manifest.json`；多模块大仓推荐按业务模块拆分为 `.casebuilder/manifest/<module>.json`（每个文件保持相同 `{"version": 3, "features": [...]}` 结构，引擎自动合并加载并校验全仓 `feature_id` 全局唯一）。

严格遵守以下 6 条边界：

1. **纯两层 `Feature → Scope`，绝不编造运行期 `tasks`**：
   - 按客观业务原子能力拆写 `scopes[]`，同 `Feature` 内 `scope_id` 唯一（无需为凑 Token 预算手动拼装，Planner 自动完成轻页合并与重页 First-Fit 合箱）；
   - `primary_file` / `entry_ref` 仅作展示与菜单元数据（纯后端功能可留空），**无隐式文件特权**——引擎只消费 `scopes[].files[]`，因此主入口文件若参与某业务原子，必须显式写入该 `scope.files[]`。
2. **私有进 `scope.files[]`（`lines` 可选），共用进 `feature.widget_refs[]`**：
   - `scope.files[]` 每项为 `{ "path": "...", "lines": [start, end] }`（`lines` 可选，省略代表整文件）；只放该业务原子涉及的私有源码，多原子共享同一文件时优先用 `symbols[]` + `handler` 隔离，仅巨型文件确需缩减前端 Token 时再按需加 `lines`；
   - 跨页复用的大组件只写进 `feature.widget_refs[]`（填 `tag`、`file` 和 1 句话 `summary`），**严禁写入任何 `scope.files[]`**（`audit` 门禁直接拦截）。
3. **按钮归属双闭环与唯一真源**：
   - `scopes[].actions[]` 是唯一按钮真源（请完整录入全部可达 `active` 按钮与已注释 `commented` 按钮）；
   - `origin: "local"` 且填写 `file` 时，**`file` 必须属于当前 `scope.files[]`**（若该文件声明了 `lines`，`line > 0` 还必须落入该区间）；
   - `origin: "widget"` 且填写 `file` 时，**`file` 必须属于当前 `feature.widget_refs[].file`**。
4. **符号级对齐优先，允许业务原子合法共享端点**：
   - 推荐填写 `scope.symbols[]`（该业务原子入口函数/方法/组件名）配合按钮 `handler` 供 CodeGraph 符号级精准跨层追踪，避免多原子共享文件时整文件扇出无关接口；
   - `scope.endpoints[]` 为可选补漏（分仓/桌面端/动态 URL 必填）；不同业务原子若客观复用同一后端接口（如详情回显、共用提交入口）可如实声明，同 Scope 内自动去重，跨 Scope 由 Planner 合箱与 Reducer 确定性去重收口。
5. **真源直连，行号实证，严禁模板插值名**：
   - 全部路径必须为相对仓库根目录的正斜杠真实路径，**严禁生成假 `.vue` 转译壳**；
   - 凡填写 `line > 0`，必须核实该行 `±3` 行内真实命中对应接口片段、按钮文案、事件句柄、权限码或 `widget_tag`；
   - 动态插值文案（如 `{{ row.num }}`）**严禁**原样写入 `actions[].name`，须改为可读业务名称并保留真实 `handler` / `widget_tag`。
6. **只录可达真源，补齐字典码，剔除孤儿弹窗**：
   - 孤儿弹窗内部按钮严禁标为 `active`；按钮位置字段统一用 `position`（如 `工具栏`、`操作列 > 更多`、`弹窗底部`）；一对多分支句柄保持 `api_ref` 留空不硬猜；页面引用的业务字典编码一并记录到 `feature.dict_codes[]`。

---

## 阶段 4：0-Token 漂移自愈验收与预算体检

写入或修改 `.casebuilder/manifest.json`（或分片）后，**必须**运行离线体检门禁核验（确保目标仓已同步 `codegraph init -i` 或 `codegraph sync`）：

```bash
python run_builder.py audit --project "<目标工程>" --fail-on-regression
```

- `audit` 在 **0-Token、0 源码全文渲染** 条件下同时完成两项体检：
  1. **`v3` 清单机械门禁**：若报告出现任意 `ANOMALY_MANIFEST_DRIFT`（版本非 3、多余未定义字段、路径越界、文件不存在、共用组件混入 `scope.files`、`local`/`widget` 按钮归属越界、插值占位符、`±3` 行锚点未命中），逐条回源码修正清单并重跑 `audit`，**直到 `ANOMALY_MANIFEST_DRIFT = 0` 为止**；
  2. **0-LLM Task DAG 规划与跑前 Token 预估**：核查规划出的 `AnalyzeTask` 数量、轻页 `K=1` 占比、最大单 Task 估算 `T_fe / T_be / T_out` 及全仓预期 Token 区间，若出现异常扇出（如误引入共享聚合 API 文件），先收敛 `scope.files[]` / `scope.symbols[]` 再交付。
- 验收通过后，先用单功能试跑验证交付质量，再执行批量构建：

```bash
python run_builder.py build --project "<目标工程>" --entry "<试点功能标题或 feature_id>" --output "<输出目录>"
```
