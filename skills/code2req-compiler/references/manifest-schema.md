# `.casebuilder/entries.json` 与 `.casebuilder/entries/*.json` 预编译协议规范 (`version = 2` 纯嵌套 `sections[]`)

> 支持单文件 `.casebuilder/entries.json` 或按菜单/模块分片的 `.casebuilder/entries/<module>.json` 目录（引擎自动合并所有分片文件并全局校验 `entry_id` / `route_path` / `component_path` 唯一性）。
>
> **v4.0 唯一协议**：引擎严格要求 `version = 2` 且每条 entry 必须以 `sections[]` 描述页面客观界面区块；**已彻底废除 `version = 1` 顶层扁平 `files / actions / endpoints` 与 `container` 字符串前缀匹配约定**。

## 1. 完整 JSON 结构示例

```json
{
  "version": 2,
  "entries": [
    {
      "entry_id": "catalog_list",
      "entry_title": "资产目录管理",
      "route_path": "/catalog/list",
      "component_path": "src/views/catalog/index.vue",
      "module": "catalog",
      "widget_refs": [
        {
          "tag": "more-action-menu",
          "rel_path": "src/components/MoreActionMenu.vue",
          "summary": "接收 :actions 数组渲染更多下拉项，点击通过 @command 回传父页"
        }
      ],
      "permissions": [
        "catalog_view",
        "catalog_add",
        "catalog_void"
      ],
      "sections": [
        {
          "section_id": "main_list",
          "title": "主列表",
          "files": [
            "src/views/catalog/index.vue",
            "src/views/catalog/columns.ts"
          ],
          "actions": [
            {
              "name": "新建",
              "position": "工具栏",
              "handler": "openCreate",
              "permission": "catalog_add",
              "api_ref": "POST /catalog/create",
              "source_file": "src/views/catalog/index.vue",
              "source_line": 12,
              "status": "active",
              "origin": "local"
            },
            {
              "name": "作废",
              "position": "操作列 > 更多",
              "handler": "handleMore('void')",
              "permission": "catalog_void",
              "trigger_condition": "row.status == 1",
              "api_ref": "POST /catalog/void",
              "source_file": "src/views/catalog/columns.ts",
              "source_line": 48,
              "status": "active",
              "origin": "widget",
              "widget_tag": "more-action-menu"
            },
            {
              "name": "导出报表",
              "position": "操作列 > 更多",
              "status": "active",
              "origin": "runtime"
            },
            {
              "name": "批量删除",
              "source_file": "src/views/catalog/index.vue",
              "source_line": 18,
              "status": "commented",
              "origin": "local"
            }
          ],
          "endpoints": [
            {
              "method": "POST",
              "path": "/catalog/list",
              "callee_name": "queryCatalog",
              "api_file": "src/views/catalog/index.vue",
              "source_line": 70
            },
            {
              "method": "POST",
              "path": "/catalog/void",
              "callee_name": "voidCatalog",
              "api_file": "src/views/catalog/index.vue",
              "source_line": 115
            }
          ]
        },
        {
          "section_id": "edit_modal",
          "title": "新建/编辑弹窗",
          "files": [
            "src/views/catalog/components/EditModal.vue",
            "src/views/catalog/index.vue"
          ],
          "actions": [
            {
              "name": "保存",
              "position": "弹窗底部",
              "handler": "handleSubmit",
              "source_file": "src/views/catalog/components/EditModal.vue",
              "source_line": 88,
              "status": "active",
              "origin": "local"
            }
          ],
          "endpoints": [
            {
              "method": "POST",
              "path": "/catalog/create",
              "callee_name": "createCatalog",
              "api_file": "src/views/catalog/index.vue",
              "source_line": 92
            },
            {
              "method": "POST",
              "path": "/catalog/update",
              "callee_name": "updateCatalog",
              "api_file": "src/views/catalog/index.vue",
              "source_line": 102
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

## 2. 客观区块 `sections[]` 建模原则（严禁编造运行期 `tasks`）

- **只描述客观界面区块，不预测运行期任务拆分**：编译器只需忠实按页面客观存在的 UI 区块（主列表、独立弹窗、独立抽屉、独立 Tab）书写 `sections[]`；运行期物理任务调度（轻页自动合为 `K=1`、单区块超载内部拆分）完全由引擎的 0-LLM 物理规划器负责。
- **轻页写法**：单视图普通页面只需写 **1 个 `section`**（如 `section_id: "main"`，`title: "主视图"`）。
- **多弹窗/多子视图重页写法**：按客观区块写 **N 个 `section`**；每个区块直接持有该区块相关的 `files[]`、`actions[]`、`endpoints[]`：
  - 允许多个 `section.files[]` 共享父页文件（如 `ChannelsPage.tsx`），因为运行时每个 Task 独享完整 24K 前端预算；
  - 非按钮触发的自动加载接口（如弹窗打开自动查 `get_channel_presets`）与一对多分支按钮（新建/编辑共用「保存」）自然同属该区块，无需猜 `api_ref`。

---

## 3. 字段语义与 0-Token 漂移门禁规则

| 字段 | 必填 | 说明 | `audit` 机械校验规则 |
| :--- | :---: | :--- | :--- |
| `version` | 是 | 固定为整数 `2` | 非 `2` 直接抛 `ValueError` |
| `entry_id` / `entry_title` / `route_path` / `component_path` | 是 | 入口主键（全仓分片合并后不可重复） | 校验 `component_path` 在仓库沙箱内且文件存在 |
| `widget_refs[]` | 否 | **共用组件指针**（`tag` / `rel_path` / 1 句 `summary`），**绝不内联源码** | 校验 `rel_path` 沙箱与文件存在 |
| `permissions[]` | 否 | 页面级权限标识列表（自动合并各区块活跃按钮的 `permission`） | 自动去重 |
| `sections[]` | 是 | **非空客观界面区块数组**（`len >= 1`，同 entry 内 `section_id` 唯一） | 逐区块校验文件沙箱/存在、按钮归属与锚点、端点跨区块互斥与锚点 |
| `sections[].files[]` | 否 | **该区块私有源码文件**（含子弹窗、伴随 Controller/PageModel、可共享父页文件） | 逐项校验沙箱与文件存在 |
| `sections[].actions[]` | 否 | **该区块唯一按钮真源**（引擎不再回退启发式标记扫描） | 见下方动作校验细则 |
| `sections[].endpoints[]` | 否 | 该区块触发或自动加载的后端端点（`method` / `path` / `callee_name` / `api_file` / `source_line`） | 同 entry 不同 section 间 `(method, path)` **严格互斥**；有 `source_line > 0` 时检 `±3` 行锚点 |

### `sections[].actions[]` 字段与校验细则
- `position`：按钮在该区块内的纯展示位置（如 `工具栏`、`操作列 > 更多`、`弹窗底部`）；运行时自动拼接为 `"{section.title} > {position}"` 仅用于展示，不再做字符串反推。
- `status`：`active`（可见且实际可达操作）或 `commented`（源码已注释不可达，用于防幻觉拦截）。**严禁**将无任何活跃入口可打开的孤儿弹窗内部按钮标为 `active`。
- `origin`：`local`（本区块源码）、`widget`（共用组件展开）、`runtime`（测试环境实测发现）。
- **按钮归属强门禁**：`origin == "local"` 且填写了 `source_file` 时，**强制校验 `source_file ∈ set(section.files) | {entry.component_path}`**，从编译期杜绝按钮跨区块错配。
- **锚点与插值校验**：
  - `source_line > 0` 但 `source_file` 为空 → 报错（`ANOMALY_MANIFEST_DRIFT`）。
  - `source_file` 非空且 `source_line > 0` → 校验文件存在、行号不越界，且 `±3` 行窗口内至少命中 `name`（含 `/` 拆词）、`handler` 首个标识符（自动剥离 `this.`）、`permission` 或 `widget_tag` 之一。
  - **禁止在 `active` 按钮 `name` 中保留 `{{...}}` 模板插值**：门禁直接报 `ANOMALY_MANIFEST_DRIFT`，请改为可读业务名称并保留真实 `handler` 或 `widget_tag`。
- `api_ref`：可明确归属单一后端接口时填写（如 `POST /catalog/void`）；一对多分支句柄（如新建/编辑共用 `handleSubmit`）**保持留空**，严禁二选一硬猜。

---

## 4. Web 测试环境只读探针参考样例（按目标仓现场改写）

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
