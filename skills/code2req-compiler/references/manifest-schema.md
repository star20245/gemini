# `.casebuilder/manifest.json` 与 `.casebuilder/manifest/*.json` 预编译协议规范 (`version = 3`)

> 支持单文件 `.casebuilder/manifest.json` 或按业务模块分片的 `.casebuilder/manifest/<module>.json` 目录（引擎自动合并所有分片文件并全局校验 `feature_id` 唯一性）。
>
> **v5.0 唯一协议（Task-First）**：引擎严格要求 `version = 3`、`ConfigDict(extra="forbid")`，以 **`Feature → Scope`** 两层客观模型组织代码事实（L1 `Feature` = 交付功能单元，L2 `Scope` = 业务原子能力）；**已彻底废除 `version = 1` 扁平清单与 `version = 2` 的 `entries[]` / `sections[]` 协议**。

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
          "scope_id": "list_query",
          "title": "渠道列表检索与查看",
          "files": [
            { "path": "src/pages/ChannelsPage.tsx" },
            { "path": "src/components/MappingChips.tsx" }
          ],
          "symbols": [
            "loadChannels",
            "handleReset"
          ],
          "actions": [
            {
              "name": "查询",
              "position": "筛选栏",
              "handler": "loadChannels",
              "api_ref": "IPC list_channels",
              "file": "src/pages/ChannelsPage.tsx",
              "line": 120,
              "status": "active",
              "origin": "local"
            },
            {
              "name": "重置",
              "position": "筛选栏",
              "handler": "handleReset",
              "file": "src/pages/ChannelsPage.tsx",
              "line": 128,
              "status": "active",
              "origin": "local"
            },
            {
              "name": "动态报表导出",
              "position": "操作列 > 更多",
              "status": "active",
              "origin": "runtime"
            }
          ],
          "endpoints": [
            {
              "method": "IPC",
              "path": "list_channels",
              "callee": "listChannels",
              "file": "src/pages/ChannelsPage.tsx",
              "line": 84
            }
          ]
        },
        {
          "scope_id": "save_channel",
          "title": "新增与编辑渠道",
          "files": [
            { "path": "src/pages/ChannelsPage.tsx" },
            { "path": "src/components/ChannelForm.tsx" }
          ],
          "symbols": [
            "openChannelForm",
            "ChannelForm",
            "handleSubmit"
          ],
          "actions": [
            {
              "name": "新增",
              "position": "工具栏",
              "handler": "openChannelForm()",
              "permission": "channel:create",
              "file": "src/pages/ChannelsPage.tsx",
              "line": 140,
              "status": "active",
              "origin": "local"
            },
            {
              "name": "编辑",
              "position": "操作列",
              "handler": "openChannelForm(row)",
              "permission": "channel:edit",
              "file": "src/pages/ChannelsPage.tsx",
              "line": 205,
              "status": "active",
              "origin": "local"
            },
            {
              "name": "保存",
              "position": "弹窗底部",
              "handler": "handleSubmit",
              "api_ref": "IPC save_channel",
              "file": "src/components/ChannelForm.tsx",
              "line": 1329,
              "status": "active",
              "origin": "local"
            }
          ],
          "endpoints": [
            {
              "method": "IPC",
              "path": "get_channel_detail",
              "callee": "getChannelDetail",
              "file": "src/components/ChannelForm.tsx",
              "line": 92
            },
            {
              "method": "IPC",
              "path": "save_channel",
              "callee": "saveChannel",
              "file": "src/components/ChannelForm.tsx",
              "line": 1280
            }
          ]
        },
        {
          "scope_id": "delete_channel",
          "title": "删除渠道",
          "files": [
            { "path": "src/pages/ChannelsPage.tsx" }
          ],
          "symbols": [
            "handleDelete"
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
        }
      ],
      "meta": {}
    }
  ]
}
```

---

## 2. `Feature → Scope` 业务原子建模原则（严禁编造运行期 `tasks`）

- **事实与调度彻底解耦**：编译器只需忠实按交付边界写 `features[]`，按**客观业务原子能力**（用户完成一项独立业务目标的最小端到端闭环，跨 UI 容器聚合触发入口、表单弹窗与后端接口；仅调制同一主能力的辅助控件归入同一原子）写 `scopes[]`。运行期轻页自动合并（`K=1` 保留 98%+ KV-Cache）、重页多原子 First-Fit 合箱（优先把共享后端接口与共享前端文件的原子装入同一 Task）以及超载单 `Scope` 兜底二分，全部由引擎 0-LLM Planner 结合 `ModelBudgetProfile` 自动完成。
- **轻页与纯后端写法**：纯后端服务/API 模块可将 `entry_ref`、`primary_file` 与 `actions[]` 留空，直接按业务原子通过 `scopes[].files[]` / `symbols[]` / `endpoints[]` 声明业务入口。
- **符号级对齐优先，`files[].lines` 降级为可选优化**：多业务原子共享同一前端文件时，优先通过 `scope.symbols[]` + `actions[].handler` 为 CodeGraph 提供符号级起点（引擎自动防止退化种子窃取同文件兄弟原子的精确目标）；仅在巨型单文件确需缩减前端 Token 预算时再按需加 `lines: [start, end]`。
- **无 `primary_file` 隐式特权**：`primary_file` 仅作展示元数据；若主入口文件参与某 `Scope` 的逻辑或包含该 `Scope` 的按钮，必须显式写入该 `scope.files[]`。
- **`endpoints[]` 按需补漏且允许合法复用**：单仓且 CodeGraph 跨层边完整时，`endpoints[]` 可留空或仅补动态 URL；分仓（如 `ruoyi` + `ruoyi-ui`）、桌面端（JavaFX/Qt/WPF）或代理改写路径，应在 `scope.endpoints[]` 中显式补齐。不同业务原子若客观共享同一后端接口（如详情回显、共用提交入口）允许如实声明，同 Scope 内自动去重，跨 Scope 由 Planner 合箱与 Reducer 确定性去重收口。

---

## 3. 字段语义与 0-Token 机械校验规则（`ManifestValidator`）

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
| `scopes[]` | 是 | **非空业务原子能力数组**（`len >= 1`，同 `Feature` 内 `scope_id` 唯一） | 逐 `Scope` 校验文件、符号、按钮归属与源码行锚点 |
| `meta` | 否 | 附加元数据（如 `menu_code`） | 透传保留 |

### `scopes[]` 字段

| 字段 | 必填 | 说明 | `audit` 机械校验规则 |
| :--- | :---: | :--- | :--- |
| `scope_id` / `title` | 是 / 否 | 业务原子标识（同 `Feature` 内唯一）与标题（默认同 `scope_id`） | 非空且同 `Feature` 内唯一 |
| `files[]` | 否 | 私有源码文件列表，元素为 `{ "path": str, "lines"?: [start, end] }` | 校验 `path` 在沙箱内、磁盘存在、未命中 `widget_refs[].file`；有 `lines` 时校验 `1 <= start <= end <= 文件总行数` |
| `symbols[]` | 否 | 该业务原子的 CodeGraph 入口符号名（函数/组件/方法名），供跨层 CTE 第 0 跳精准定位 | 字符串去重 |
| `actions[]` | 否 | **该业务原子唯一按钮真源**（引擎不再回退启发式标记扫描） | 见下方动作校验细则 |
| `endpoints[]` | 否 | 可选补漏端点（`method` / `path` / `callee` / `file` / `line`） | 同 `Scope` 内自动按 `(method, path)` 去重；允许跨 `Scope` 合法共享；有 `line > 0` 时检 `±3` 行锚点 |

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
| L2 业务原子 | `sections[]` (`section_id`) | `scopes[]` (`scope_id`) | 语义泛化至 Web/桌面/后端业务原子能力 |
| 私有文件 | `files: ["a.tsx"]` | `files: [{ "path": "a.tsx", "lines": [1, 260] }]` | `lines` 为可选优化项，多原子共享文件优先用 `symbols[]` 隔离 |
| 符号起点 | 无 | `scope.symbols[]` | 供 CodeGraph 符号级精准跨层追踪 |
| 按钮锚点 | `source_file` / `source_line` | `file` / `line` | 统一简洁命名，增加 `widget` 归属校验 |
| 端点锚点 | `callee_name` / `api_file` / `source_line` | `callee` / `file` / `line` | 降级为可选补漏，允许跨 Scope 合法复用并由 Planner/Reducer 去重 |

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
