---
name: code2req-compiler
description: 将任意新仓库（Vue 2/3、React、JavaFX、Qt/WPF、混合端等）按仓预编译为 Code2Req v3 引擎可消费的标准声明式协议 `.casebuilder/entries.json`（含私有文件、共用组件指针、真实按钮清单与后端调用点），并通过 0-Token `audit` 漂移门禁验收。当用户要接入新项目、解决共用组件/“更多”菜单漏按钮，或将测试环境运行时按钮与源码真源融合后交给 Code2Req 生成需求文档时使用。
---

# Code2Req Repo Pre-Compiler（按仓一策预编译流程）

本 Skill 负责把**框架方言与采集复杂度消化在目标仓库的一次性预编译阶段**，输出一份零漂移、零伪造的 `.casebuilder/entries.json` 交给通用引擎 `case_builder`。

**核心原则：引擎与协议守死通用，预编译阶段靠 Agent 语义精读而非脆弱正则脚本。** 预编译是一次性沉淀到仓库的长期真源，针对当前目标仓的实际框架或桌面端结构，优先结合运行时实测（Web 有测试环境时）与**逐页精读源码**采集事实；脚本仅用于目录/路由盘点与反向查漏对账，**严禁用正则扫描脚本直接替代精读生成最终清单**。

完整字段规范与 Playwright 样例见 `references/manifest-schema.md`。

---

## 阶段 1：仓库侦察（明确“一仓一策”）

先摸清目标仓库的 4 项事实，再动手生成协议：
1. **入口与路由真源**：前端路由表、动态菜单表、桌面端主界面菜单注册类，以及用户本次指定要编译的页面范围（建议先拿 **1~3 个代表性复杂页** 试点跑通）。
2. **共用组件边界**：找出会被多页复用的公共表格、搜索栏、“更多”下拉菜单、公共上传/审批弹窗所在目录。**提前约定：它们只进 `widget_refs[]`，严禁塞进单页 `files[]`。**
3. **按钮与接口组织方式**：确认该仓是模板直写按钮、配置数组驱动（如 `columns.ts` / `custom.js`）、桌面端 FXML/XAML 绑定，还是高度依赖后端下发/权限配置。
4. **是否有可访问的测试环境**：如果用户提供了 Web 测试环境 URL 和登录态，优先结合运行时实测抓全真实可见按钮（尤其是折叠在“更多”下拉里的子项）。

---

## 阶段 2：按仓采集真实事实

根据阶段 1 的侦察结果自由选用最高效的组合：

- **路径 A（Web 仓 + 有测试环境，强烈推荐）**：
  1. 先看一眼目标页面的实际 DOM / UI 库写法（如 Element / AntD / 自研下拉组件），参考 `references/manifest-schema.md` 中的样例，**现场改写一个贴合当前项目类名和触发词的一次性只读 Playwright 脚本**，抓取可见按钮、安全展开“更多”/操作下拉菜单并记录 XHR/fetch 请求（**红线：只点下拉触发器，严禁点击删除/提交/审批等写操作项**）。
  2. 拿到运行时按钮列表后，逐项回源码反查 `source_file`、`source_line`、`handler`、`permission`、`trigger_condition` 和 `api_ref`；确实由后端动态下发、源码无固定行的按钮，保留 `origin: "runtime"` 且 `source_file` 留空。
  3. 顺手从源码补齐测试环境当前数据状态未触发的条件按钮（标注 `trigger_condition`），以及源码中已注释掉的按钮（标为 `status: "commented"`）。
- **路径 B（纯离线仓 / JavaFX / 桌面端 / 多页分模块编译）**：
  1. **按菜单树/业务模块拆任务**：先盘点菜单树与路由表，按业务模块规划分片 `.casebuilder/entries/<module>.json`，禁止一把梭哈把全仓几十页塞进单个文件。
  2. **逐页精读源码（核心硬要求）**：对目标模块下的每个页面，**逐页精读**主视图、私有伴随文件（如 `config.js`/`columns.ts`）、相关 API 定义及公共组件契约（核查组件 URL 属性如 `queryFileInfo`/`action`、追踪孤儿弹窗与死代码、语义化命名交互入口）。多页仓库按模块分批推进，或按模块/页面并发派发子代理各自精读 1~3 页后汇入对应模块分片，**严禁用一次性正则扫描脚本直接批量生成最终 `actions[]` / `endpoints[]`**。
  3. **脚本反向对账查漏（只查不生）**：精读落盘后，可在 `/tmp` 运行一次性只读对账脚本（用完即删），将模板中全部 `@click`/`v-auth`/事件绑定行号与已落盘的 `actions[]` 交叉比对，确认既无遗漏（如非 `<el-button>` 的可点击 `span`/`div` 或弹窗注释按钮），也未误录孤儿弹窗与死代码。

---

## 阶段 3：落盘清单（`.casebuilder/entries.json` 或 `.casebuilder/entries/<module>.json`，严格 5 条红线）

- 单页试点直接写入 `.casebuilder/entries.json`；多页大仓推荐按菜单/模块拆分为 `.casebuilder/entries/<module>.json`（每个文件保持相同 `{"version": 1, "entries": [...]}` 结构，引擎自动合并加载并校验跨文件主键唯一）。

严格遵守以下 5 条边界：

1. **私有进 `files[]`，共用进 `widget_refs[]`**：
   - `files[]` 只放本页私有组件、同级配置脚本、桌面端 Controller/ViewModel。
   - 跨页复用的大组件只写进 `widget_refs[]`（填 `tag`、`rel_path` 和 1 句话 `summary` 说明 Props/事件/按钮机制），**绝不内联进 `files[]`**，彻底杜绝上下文爆炸。
2. **真源直连，严禁假文件**：
   - `component_path`、`files[]`、`widget_refs[].rel_path`、`endpoints[].api_file`、`actions[].source_file` 必须全部是相对仓库根目录的正斜杠真实路径，**严禁生成假 `.vue` 等有损转译壳**。
3. **行号必须实证，严禁保留模板插值名**：
   - 凡填写 `source_line > 0`，必须核实目标文件该行 `±3` 行内真实包含对应接口片段、按钮文案、事件句柄或权限码（多行标签优先锚到 `@click`/`@command` 事件绑定行，避免属性过多超出行窗）。
   - 动态插值文案（如 `{{ row.num }}`）**严禁**原样写入 `actions[].name`（`audit` 门禁会直接拦截），须改写为可读业务名称（如「可研估算文件列表」）并填写真实 `handler` 或 `widget_tag`；同页多个同构单元格按钮（如多阶段列的「查看」）建议带列/阶段语义区分命名。
4. **覆盖策略知情**：
   - 一旦某条 entry 填写了非空 `actions[]`，引擎将直接信任该清单作为按钮真源（不再跑启发式模板扫描）；若留空 `actions[]`，引擎自动回退到内置标记提取。
5. **只录可达真源，剔除孤儿弹窗与未触发占位接口**：
   - 模板中虽有定义、但页面脚本/模板中**没有任何活跃入口将其打开的孤儿弹窗/抽屉**，其内部按钮严禁标为 `status: "active"`；所有已注释按钮（含弹窗底部注释按钮）须按 `status: "commented"` 录入以供防幻觉门禁拦截。
   - 仅作为组件属性占位传入、实际由其他接口静态填充数据而不会主动触发的回调方法，不要盲目录入 `endpoints[]`。
   - **字段口径统一**（详见 `references/manifest-schema.md`）：
     - `container` 使用业务层级名称（如 `工程列表 > 阶段单元格`、`文件管理弹窗 > 操作列`），避免裸属性名或无前缀的 `操作列`；
     - `handler` 建议保留关键传参（如 `toDetail(row,'可研估算')`，门禁校验自动取 `(` 前符号名）；
     - `api_ref` 追至 2 跳辅助方法或组件 URL 属性填写真实端点，但**一对多分支句柄（如同时可能调 `save`/`update`）保持 `api_ref` 留空**不硬猜；
     - `endpoints[]` 的 `api_file` / `source_line` 优先锚定视图或业务组件内的真实调用行（找不到直接调用行时再退回 API 定义文件），`path` 优先去除纯前端代理前缀对齐后端真实路由。

---

## 阶段 4：0-Token 漂移自愈验收与交接

写入或修改 `.casebuilder/entries.json` 后，**必须**运行离线体检门禁核验（需要确保目标仓已同步 `codegraph init -i` 或 `codegraph sync`）：

```bash
python run_builder.py audit --project "<目标工程>" --fail-on-regression
```

- 若报告出现任意 `ANOMALY_MANIFEST_DRIFT`（路径越界、文件不存在、行号越界、调用点或按钮锚点窗口未命中），逐条回源码修正 `.casebuilder/entries.json` 并重跑 `audit`，**直到 `ANOMALY_MANIFEST_DRIFT = 0` 为止**。
- 验收通过后，先用单页试跑验证交付质量（按钮覆盖 + 后端规则准确度），再交由 `code2req` 技能或直接执行批量构建：

```bash
python run_builder.py build --project "<目标工程>" --entry "<试点页面标题或路由>" --output "<输出目录>"
```
