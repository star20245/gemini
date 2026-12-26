# `.casebuilder/manifest.json` 与 `.casebuilder/manifest/*.json` 预编译协议规范 (`version = 3`)

> 支持单文件 `.casebuilder/manifest.json` 或按业务模块分片的 `.casebuilder/manifest/<module>.json` 目录（引擎自动合并所有分片文件并全局校验 `feature_id` 唯一性）。
>
> **v5.0 唯一协议（Task-First）**：引擎严格要求 `version = 3`、`ConfigDict(extra="forbid")`，以 **`Feature → Scope`** 两层客观模型组织代码事实；**已彻底废除 `version = 1` 扁平清单与 `version = 2` 的 `entries[]` / `sections[]` 协议**。

## 1. 完整 JSON 结构示例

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
      "permissions": [
        "channel:manage"
      ],
      "dict_codes": [
        "channel_type",
        "channel_status"
      ],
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
          "symbols": [
            "ChannelsPage",
            "handleDelete",
            "loadChannels"
          ],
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
            },
            {
              "name": "二次确认",
              "position": "确认弹窗",
              "handler": "onConfirm",
              "file": "src/components/ConfirmDialog.tsx",
              "line": 42,
              "status": "active",
              "origin": "widget",
              "widget_tag": "confirm-dialog"
            },
            {
              "name": "动态报表导出",
              "position": "操作列 > 更多",
              "status": "active",
              "origin": "runtime"
            },
            {
              "name": "批量删除",
              "file": "src/pages/ChannelsPage.tsx",
              "line": 180,
              "status": "commented",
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
          "symbols": [
            "ChannelForm",
            "handleSubmit"
          ],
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

---

## 2. `Feature → Scope` 建模原则（严禁编造运行期 `tasks`）

- **事实与调度彻底解耦**：编译器只需忠实按业务交付边界写 `features[]`，按客观存在的交互闭环（主列表、独立弹窗、抽屉、Tab 或业务子模块）写 `scopes[]`；运行期物理合并（轻页三维均达标自动合为 `K=1` 保留 98%+ KV-Cache）或超载单 `Scope` 内部按 CodeGraph 去重行数拆分，全部由引擎 0-LLM Planner 结合 `ModelBudgetProfile` 自动完成。
- **轻页与纯后端写法**：单视图普通页面只写 **1 个 `scope`**（如 `scope_id: "main"`）；纯后端服务/API 模块可将 `entry_ref`、`primary_file` 与 `actions[]` 留空，直接通过 `scopes[].files[]` / `endpoints[]` 声明业务入口。
- **单文件多闭环推荐用 `files[].lines`**：当一个大文件同时承载主列表与多个弹窗时，在各 `scope.files[]` 中声明 `{ "path": "...", "lines": [start, end] }`，既精准控制前端 Token 预算，也为 CodeGraph 提供行区间级起点。
- **无 `primary_file` 隐式特权**：`primary_file` 仅作展示元数据；若主入口文件参与某 `Scope` 的逻辑或包含该 `Scope` 的按钮，必须显式写入该 `scope.files[]`。
- **符号级对齐优先，`endpoints[]` 按需补漏**：单仓且 CodeGraph 跨层边完整时，填写 `scope.symbols[]` 即可精准追踪 `client→server` 边（`endpoints[]` 可留空或仅补动态 URL）；分仓（如 `ruoyi` + `ruoyi-ui`）、桌面端（JavaFX/Qt/WPF）或代理改写路径，应在 `scope.endpoints[]` 中显式补齐。

---

## 3. 字段语义与 5 条 0-Token 机械校验规则（`ManifestValidator`）

### 顶层与 `features[]` 字段

| 字段 | 必填 | 说明 | `audit` 机械校验规则 |
| :--- | :---: | :--- | :--- |
| `version` | 是 | 固定整数 `3` | 非 `3` 直接抛 `ValueError`；所有层级启用 `extra="forbid"` 禁止拼错/废弃字段 |
| `feature_id` / `title` | 是 | 业务交付单元唯一主键与展示标题 | 全仓分片合并后 `feature_id` 全局唯一且非空 |
| `module` | 否 | 所属业务模块（默认 `"manifest"`） | 仅用于归类与筛选 |
| `entry_ref` / `primary_file` | 否 | 路由/菜单标识与主视图路径（纯展示元数据，无隐式文件特权） | 非空 `primary_file` 校验沙箱与文件存在 |
| `permissions[]` | 否 | 功能级权限标识列表（自动合并各 `scope` 活跃按钮的 `permission`） | 自动去重 |
| `dict_codes[]` | 否 | 页面引用的业务字典编码列表（用于对齐 `DictCatalog` 与未解析字典门禁预警） | 自动去重 |
| `widget_refs[]` | 否 | **共用组件指针**（`tag` / `file` / 1 句 `summary`），**绝不内联源码** | 校验 `file` 在沙箱内、磁盘存在，且**严禁出现在任何 `scope.files[]` 中** |
| `scopes[]` | 是 | **非空客观交互闭环数组**（`len >= 1`，同 `Feature` 内 `scope_id` 唯一） | 逐 `Scope` 校验文件、符号、按钮归属、归一化端点互斥与行锚点 |
| `meta` | 否 | 附加元数据（如 `menu_code`） | 透传保留 |

### `scopes[]` 字段

| 字段 | 必填 | 说明 | `audit` 机械校验规则 |
| :--- | :---: | :--- | :--- |
| `scope_id` / `title` | 是 / 否 | 交互闭环标识（同 `Feature` 内唯一）与标题（默认同 `scope_id`） | 非空且同 `Feature` 内唯一 |
| `files[]` | 否 | 私有源码文件列表，元素为 `{ "path": str, "lines"?: [start, end] }` | 校验 `path` 在沙箱内、磁盘存在、未命中 `widget_refs[].file`；有 `lines` 时校验 `1 <= start <= end <= 文件总行数` |
| `symbols[]` | 否 | 该闭环的 CodeGraph 入口符号名（函数/组件/方法名），供跨层 CTE 第 0 跳精准定位 | 字符串去重 |
| `actions[]` | 否 | **该闭环唯一按钮真源**（引擎不再回退启发式标记扫描） | 见下方动作校验细则 |
| `endpoints[]` | 否 | 可选补漏端点（`method` / `path` / `callee` / `file` / `line`） | 同 `Feature` 不同 `scope` 间经 `PathNormalizer` 归一化后的 `(method, canonical_path)` **严格互斥**；有 `line > 0` 时检 `±3` 行锚点 |

### `scopes[].actions[]` 字段与校验细则
- `position`：按钮在该闭环内的纯展示位置（如 `工具栏`、`操作列 > 更多`、`弹窗底部`）。
- `status`：`active`（可见且实际可达操作）或 `commented`（源码已注释不可达，用于防幻觉拦截）。**严禁**将无任何活跃入口可打开的孤儿弹窗内部按钮标为 `active`。
- `origin`：`local`（本闭环私有源码）、`widget`（共用组件展开）、`runtime`（测试环境实测发现）。
- **按钮归属双闭环门禁**：
  - `origin == "local"` 且 `file` 非空：**强制校验 `file ∈ scope.files[].path`**；若该文件声明了 `lines: [start, end]` 且 `line > 0`，强制校验 `start <= line <= end`。
  - `origin == "widget"` 且 `file` 非空：**强制校验 `file ∈ feature.widget_refs[].file`**（且运行期严禁将共用组件内联进 Task 前端预算）。
- **锚点与插值校验（按需读窗口，0 全文渲染）**：
  - `file` 为空且 `line == 0`：合法（适用于 `origin: "runtime"` 动态下发按钮）。
  - `line > 0` 但 `file` 为空：**报错**（`ANOMALY_MANIFEST_DRIFT`）。
  - `file` 非空且 `line > 0`：校验文件存在、行号不越界，且 `±3` 行窗口内至少命中 `name`（含 `/` 拆词）、`handler` 首个标识符（自动剥离 `this.`）、`permission` 或 `widget_tag` 之一。
  - **禁止在 `active` 按钮 `name` 中保留 `{{...}}` 模板插值**：门禁直接报 `ANOMALY_MANIFEST_DRIFT`，请改为可读业务名称并保留真实 `handler` 或 `widget_tag`。
- `api_ref`：可明确归属单一后端接口时填写（如 `IPC delete_channel`、`POST /catalog/void`）；一对多分支句柄（如新建/编辑共用 `handleSubmit`）**保持留空**，严禁二选一硬猜。

---

## 4. `v2` → `v3` 字段迁移速查表

| 维度 | `v2` 旧协议（已废除） | `v3` 新协议（唯一标准） | 变更说明 |
| :--- | :--- | :--- | :--- |
| 清单路径 | `.casebuilder/entries[.json]` | `.casebuilder/manifest[.json]` | 与“交付功能 + 交互闭环”语义对齐 |
| 顶层结构 | `version: 2`, `entries[]` | `version: 3`, `features[]` | 明确 L1 为业务交付单元 `Feature` |
| Feature 标识 | `entry_id` / `entry_title` / `route_path` / `component_path` | `feature_id` / `title` / `entry_ref` / `primary_file` | 去 Web 强假设，移除 `component_path` 隐式文件特权 |
| 字典声明 | 无 | `feature.dict_codes[]` | 补齐前端引用字典编码，供门禁核查 |
| 共用组件 | `widget_refs[].rel_path` | `widget_refs[].file` | 统一文件路径字段名为 `file` |
| L2 闭环数组 | `sections[]` (`section_id`) | `scopes[]` (`scope_id`) | 语义泛化至 Web/桌面/后端闭环 |
| 私有文件 | `files: ["a.tsx"]` | `files: [{ "path": "a.tsx", "lines": [1, 260] }]` | 支持单文件行区间精准切分 |
| 符号起点 | 无 | `scope.symbols[]` | 供 CodeGraph 符号级精准跨层追踪 |
| 按钮锚点 | `source_file` / `source_line` | `file` / `line` | 统一简洁命名，增加 `widget` 归属校验 |
| 端点锚点 | `callee_name` / `api_file` / `source_line` | `callee` / `file` / `line` | 降级为可选补漏，跨 Scope 归一化互斥 |

---

## 5. Web 测试环境只读探针参考样例（按目标仓现场改写）

> **注意**：下面只是参考骨架，**不是**通用工具。遇到新项目时，请先看一眼目标页实际的主内容区根节点、UI 库类名和下拉触发方式，修改选择器后在 `/tmp` 运行，抓完即删。务必限定 `ROOT_SEL` 到业务主内容区（排除顶栏/侧边栏/分页器壳按钮），并保留点击前后的 URL 防跳转校验。

```python
# 首次抓取登录态（手动登录一次后关闭浏览器即可复用）:
#   playwright codegen --save-storage=/tmp/auth.json "http://test-env/"
import json, sys
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright

URL, STORAGE, OUT = sys.argv[1], sys.argv[2], sys.argv[3]

ROOT_SEL = "main, .app-main, [role='main'], body"
BTN_SEL = "button, [role='button'], [role='menuitem'], .el-dropdown-menu__item, .ant-dropdown-menu-item, a[class*='btn']"
DROPDOWN_SEL = ".el-dropdown, .ant-dropdown-trigger, [aria-haspopup='menu'], button:has-text('更多'), span:has-text('更多')"

JS_GRAB = f"""([position, includePoppers]) => {{
  const root = document.querySelector({ROOT_SEL!r}) || document.body;
  const scopes = includePoppers ? [root, ...document.querySelectorAll('.el-dropdown-menu, .ant-dropdown, [role="menu"]')] : [root];
  const vis = el => {{ const r = el.getBoundingClientRect(), s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden'; }};
  const out = [];
  for (const sc of scopes) {{
    for (const el of sc.querySelectorAll({BTN_SEL!r})) {{
      if (!vis(el) || el.closest('nav, header, .el-pagination, .ant-pagination')) continue;
      const name = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || '').replace(/\\s+/g, ' ').trim();
      if (name && name.length <= 32) out.push({{ name, position, origin: 'runtime', status: 'active' }});
    }}
  }}
  return out;
}}"""

reqs = set()
with sync_playwright() as p:
    b = p.chromium.launch(headless=True)
    ctx = b.new_context(storage_state=STORAGE or None, ignore_https_errors=True)
    page = ctx.new_page()
    page.on("request", lambda r: r.resource_type in ("xhr", "fetch") and reqs.add(f"{r.method} {urlparse(r.url).path}"))
    page.goto(URL, wait_until="networkidle", timeout=30000)
    page.wait_for_timeout(1500)
    orig_url = page.url
    actions = page.evaluate(JS_GRAB, ["主视图", False])
    base = {a["name"] for a in actions}
    loc = page.locator(ROOT_SEL).first.locator(DROPDOWN_SEL)
    for i in range(min(loc.count(), 6)):
        try:
            loc.nth(i).hover(timeout=1200); page.wait_for_timeout(250)
            added = [a for a in page.evaluate(JS_GRAB, ["更多下拉", True]) if a["name"] not in base]
            if not added:
                loc.nth(i).click(timeout=1200); page.wait_for_timeout(350)
                if page.url != orig_url:
                    page.goto(orig_url, wait_until="networkidle", timeout=15000); continue
                added = [a for a in page.evaluate(JS_GRAB, ["更多下拉", True]) if a["name"] not in base]
            actions.extend(added); page.keyboard.press("Escape")
        except Exception:
            pass
    b.close()

dedup = list({(a["name"], a["position"]): a for a in actions}.values())
open(OUT, "w", encoding="utf-8").write(json.dumps({"url": URL, "actions": dedup, "observed_requests": sorted(reqs)}, ensure_ascii=False, indent=2))
```
