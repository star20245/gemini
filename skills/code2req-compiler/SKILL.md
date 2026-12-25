---
name: code2req-compiler
description: 将任意新仓库（Vue 2/3、React、JavaFX、Qt/WPF、混合端等）按仓预编译为 Code2Req v4 引擎唯一消费的 `version = 2` 纯嵌套 `sections[]` 协议 `.casebuilder/entries.json`（含客观界面区块、私有文件、共用组件指针、真实按钮清单与后端调用点），并通过 0-Token `audit` 漂移门禁验收。当用户要接入新项目、解决共用组件/“更多”菜单漏按钮，或将测试环境运行时按钮与源码真源融合后交给 Code2Req 生成需求文档时使用。
---

# Code2Req Repo Pre-Compiler（按仓一策预编译流程 · `version = 2`）

本 Skill 负责把**框架方言与采集复杂度消化在目标仓库的一次性预编译阶段**，输出一份零漂移、零伪造的 `version = 2` 纯嵌套 `sections[]` 清单（`.casebuilder/entries.json` 或 `.casebuilder/entries/*.json`）交给通用引擎 `case_builder`。

**核心原则：引擎与协议守死通用，预编译阶段靠 Agent 语义精读而非脆弱正则脚本；编译器只忠实描述页面客观界面区块 `sections[]`，绝不在编译器里编造运行期 `tasks`。** 轻页写 1 个主视图 `section`，多弹窗/多子视图重页按客观界面区块写 N 个 `section`；运行期物理合并（轻页自动 `K=1`）或超载单区块拆分由引擎 0-LLM 规划器自动完成。

完整字段规范与 Playwright 样例见 `references/manifest-schema.md`。

---

## 阶段 1：仓库侦察（明确“一仓一策”）

先摸清目标仓库的 4 项事实，再动手生成协议：
1. **入口与路由真源**：前端路由表、动态菜单表、桌面端主界面菜单注册类，以及用户本次指定要编译的页面范围（建议先拿 **1~3 个代表性复杂页** 试点跑通）。
2. **客观 UI 区块与共用组件边界**：
   - 识别每个页面客观存在的独立界面区块（主列表、独立弹窗/抽屉、独立 Tab）→ 映射为 `sections[]`；
   - 找出多页复用的公共表格、搜索栏、“更多”下拉菜单、公共上传/审批弹窗所在目录 → **只进 `widget_refs[]`，严禁塞进任何 `section.files[]`**。
3. **按钮与接口组织方式**：确认该仓是模板直写按钮、配置数组驱动（如 `columns.ts` / `custom.js`）、桌面端 FXML/XAML 绑定，还是高度依赖后端下发/权限配置。
4. **是否有可访问的测试环境**：如果用户提供了 Web 测试环境 URL 和登录态，优先结合运行时实测抓全真实可见按钮（尤其是折叠在“更多”下拉里的子项）。

---

## 阶段 2：按仓采集真实事实

根据阶段 1 的侦察结果自由选用最高效的组合：

- **路径 A（Web 仓 + 有测试环境，强烈推荐）**：
  1. 先看一眼目标页面的实际 DOM / UI 库写法，参考 `references/manifest-schema.md` 中的样例，**现场改写一个贴合当前项目类名和触发词的一次性只读 Playwright 脚本**，抓取可见按钮、安全展开“更多”/操作下拉菜单并记录 XHR/fetch 请求（**红线：只点下拉触发器，严禁点击删除/提交/审批等写操作项**）。
  2. 拿到运行时按钮列表后，逐项按所属 UI 区块归入对应 `section.actions[]` 并回源码反查 `source_file`、`source_line`、`handler`、`permission`、`trigger_condition` 和 `api_ref`；确实由后端动态下发、源码无固定行的按钮，保留 `origin: "runtime"` 且 `source_file` 留空。
  3. 顺手从源码补齐测试环境当前数据状态未触发的条件按钮（标注 `trigger_condition`），以及源码中已注释掉的按钮（标为 `status: "commented"`）。
- **路径 B（纯离线仓 / JavaFX / 桌面端 / 多页分模块编译）**：
  1. **按菜单树/业务模块拆任务**：先盘点菜单树与路由表，按业务模块规划分片 `.casebuilder/entries/<module>.json`，禁止一把梭哈把全仓几十页塞进单个文件。
  2. **逐页精读源码（核心硬要求）**：对目标模块下的每个页面，**逐页精读**主视图、各独立弹窗/子视图私有伴随文件（如 `config.js`/`columns.ts`/Controller/PageModel）、相关 API 定义及公共组件契约，按客观界面区块分别归入 `sections[]`。**严禁用一次性正则扫描脚本直接批量生成最终 `actions[]` / `endpoints[]`**。
  3. **脚本反向对账查漏（只查不生）**：精读落盘后，可在 `/tmp` 运行一次性只读对账脚本（用完即删），将模板中全部 `@click`/`v-auth`/事件绑定行号与已落盘的 `sections[].actions[]` 交叉比对，确认既无遗漏也未误录孤儿弹窗与死代码。

---

## 阶段 3：落盘 `version = 2` 清单（严格 6 条红线）

- 单页试点直接写入 `.casebuilder/entries.json`；多页大仓推荐按菜单/模块拆分为 `.casebuilder/entries/<module>.json`（每个文件保持相同 `{"version": 2, "entries": [...]}` 结构，引擎自动合并加载并校验跨文件主键唯一）。

严格遵守以下 6 条边界：

1. **纯嵌套 `sections[]`，绝不编造运行期 `tasks`**：
   - 轻页写 1 个主视图 `section`（如 `main`）；多弹窗/多子视图重页按客观 UI 区块写 N 个 `section`，同 entry 内 `section_id` 唯一；
   - 每个 `section` 独立承载其 `files[]`、`actions[]`、`endpoints[]`；非按钮自动加载接口与一对多分支按钮自然归属所在区块。
2. **私有进 `section.files[]`，共用进 `entry.widget_refs[]`**：
   - `section.files[]` 只放该区块私有视图、同级配置脚本、桌面端 Controller/ViewModel（允许多个区块共享父页文件如 `ChannelsPage.tsx`）；
   - 跨页复用的大组件只写进 `entry.widget_refs[]`（填 `tag`、`rel_path` 和 1 句话 `summary`），**绝不内联进 `files[]`**。
3. **按钮归属强闭环与唯一真源**：
   - 引擎已移除启发式标记扫描回退，`sections[].actions[]` 是唯一按钮真源（请完整录入全部可达 `active` 按钮与已注释 `commented` 按钮）；
   - `origin: "local"` 且填写 `source_file` 时，**`source_file` 必须属于当前区块的 `section.files[]` 或 `entry.component_path`**，否则 `audit` 门禁直接拦截。
4. **同页跨区块端点严格互斥**：
   - 同一 `entry` 内不同 `section.endpoints[]` 之间 `(method, path)` 不允许重复声明（重复即报 `ANOMALY_MANIFEST_DRIFT`）。
5. **真源直连，行号实证，严禁模板插值名**：
   - 全部路径必须为相对仓库根目录的正斜杠真实路径，**严禁生成假 `.vue` 转译壳**；
   - 凡填写 `source_line > 0`，必须核实该行 `±3` 行内真实命中对应接口片段、按钮文案、事件句柄、权限码或 `widget_tag`；
   - 动态插值文案（如 `{{ row.num }}`）**严禁**原样写入 `actions[].name`，须改为可读业务名称并保留真实 `handler` / `widget_tag`。
6. **只录可达真源，剔除孤儿弹窗与占位回调**：
   - 孤儿弹窗内部按钮严禁标为 `active`；按钮位置字段统一用 `position`（如 `工具栏`、`操作列 > 更多`、`弹窗底部`）；一对多分支句柄保持 `api_ref` 留空不硬猜。

---

## 阶段 4：0-Token 漂移自愈验收与交接

写入或修改 `.casebuilder/entries.json` 后，**必须**运行离线体检门禁核验（确保目标仓已同步 `codegraph init -i` 或 `codegraph sync`）：

```bash
python run_builder.py audit --project "<目标工程>" --fail-on-regression
```

- 若报告出现任意 `ANOMALY_MANIFEST_DRIFT`（路径越界、文件不存在、行号越界、按钮越出所属区块 `files[]`、跨区块重复端点、调用点或按钮锚点窗口未命中），逐条回源码修正清单并重跑 `audit`，**直到 `ANOMALY_MANIFEST_DRIFT = 0` 为止**。
- 验收通过后，先用单页试跑验证交付质量，再执行批量构建：

```bash
python run_builder.py build --project "<目标工程>" --entry "<试点页面标题或路由>" --output "<输出目录>"
```
