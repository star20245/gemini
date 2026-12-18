# `.casebuilder/entries.json` 与 `.casebuilder/entries/*.json` 预编译协议规范 (`version = 1`)

> 支持单文件 `.casebuilder/entries.json` 或按菜单/模块分片的 `.casebuilder/entries/<module>.json` 目录（引擎自动合并所有分片文件并全局校验 `entry_id` / `route_path` / `component_path` 唯一性）。

## 1. 完整 JSON 结构示例

```json
{
  "version": 1,
  "entries": [
    {
      "entry_id": "catalog_list",
      "entry_title": "资产目录管理",
      "route_path": "/catalog/list",
      "component_path": "src/views/catalog/index.vue",
      "module": "catalog",
      "files": [
        "src/views/catalog/columns.ts",
        "src/views/catalog/components/EditModal.vue"
      ],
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
      "actions": [
        {
          "name": "新建",
          "container": "工具栏",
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
          "container": "操作列 > 更多",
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
          "container": "操作列 > 更多",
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
          "path": "/catalog/create",
          "callee_name": "createCatalog",
          "api_file": "src/views/catalog/index.vue",
          "source_line": 92
        },
        {
          "method": "POST",
          "path": "/catalog/void",
          "callee_name": "voidCatalog",
          "api_file": "src/views/catalog/index.vue",
          "source_line": 115
        }
      ],
      "meta": {}
    }
  ]
}
```

---

## 2. 字段语义与 0-Token 漂移门禁规则

| 字段 | 必填 | 说明 | `audit` 漂移门禁校验规则 |
| :--- | :---: | :--- | :--- |
| `entry_id` / `entry_title` / `route_path` / `component_path` | 是 | 入口主键（全文件内 `entry_id` / `route_path` / `component_path` 均不可重复） | 校验 `component_path` 在仓库沙箱内且文件存在 |
| `files[]` | 否 | **仅放本页私有文件**（子弹窗、同级 `columns.ts`/`custom.js`、桌面端 Controller），会按 24K 总预算公平切片内联 | 逐项校验沙箱与文件存在 |
| `widget_refs[]` | 否 | **共用组件指针**（`tag` / `rel_path` / 1 句 `summary`），**绝不内联源码**，仅写入 Evidence Manifest 供 Agent 按需 `read_code_lines` | 校验 `rel_path` 沙箱与文件存在 |
| `permissions[]` | 否 | 页面级权限标识列表（会自动合并 `actions[]` 中活跃按钮的 `permission`） | 自动去重 |
| `actions[]` | 否 | 按钮真源清单。**非空时引擎跳过启发式标记扫描直用此清单**；为空时回退内置 `ui_markup` 扫描 | 见下方动作校验细则 |
| `endpoints[]` | 否 | 前端显式调用的后端端点（`method` / `path` / `callee_name` / `api_file` / `source_line`）。`api_file` / `source_line` 优先锚定视图或业务组件内的调用行（跨文件封装无直接调用行时退回 API 定义文件），`path` 优先剥离纯前端代理前缀以对齐后端路由 | 有 `source_line > 0` 时必检 `api_file` 存在、行号不越界、且 `±3` 行内匹配 `callee_name` 或路径尾段 |

### `actions[]` 字段与校验细则
- `status`：`active`（可见且实际可达操作）或 `commented`（源码已注释不可达，含弹窗底部注释按钮，用于防幻觉拦截）。**严禁**将模板中存在但页面无任何活跃入口可打开的孤儿弹窗内部按钮标为 `active`。
- `origin`：`local`（本页源码）、`widget`（共用组件展开）、`runtime`（测试环境实测发现）。
- **确定性单元归属与字段口径**：
  - `container`：使用可读业务层级（如 `工程列表 > 阶段单元格`、`文件管理弹窗 > 操作列`），不要裸写无上下文的 `操作列` 或字段变量名；
  - `handler`：建议保留关键字面量参数（如 `toDetail(row,'可研估算')`），便于下游区分同函数多入口，门禁锚点校验会自动截取 `(` 前符号名并剥离 `this.`；
  - `api_ref`：支持顺着本地辅助方法追 2 跳（如 `openDialog` → `loadList` → `POST /...`）或读取组件 URL 属性（如 `queryFileInfo`）；若同一句柄按条件分支调多个不同接口（如新增/编辑共用 `saveOrUpdate`），`api_ref` **保持留空**，严禁二选一硬猜；
  - `permission`：无直连接口的弹窗打开或纯跳转按钮务必补齐权限码与 `handler`，便于 S1 确定性单元分流。
- **锚点校验规则**：
  - `source_file` 为空且 `source_line == 0`：合法（适用于 `origin: "runtime"` 动态下发按钮）。
  - `source_line > 0` 但 `source_file` 为空：**报错**（`ANOMALY_MANIFEST_DRIFT`）。
  - `source_file` 非空且 `source_line > 0`：校验文件存在、行号不越界，且该行 `±3` 行窗口内至少命中 `name`（含 `/` 拆词）、`handler` 首个标识符（自动剥离 `this.`）、`permission` 或 `widget_tag` 之一（多行标签优先锚到 `@click`/`@command` 行）。
  - **禁止在 `active` 按钮 `name` 中保留 `{{...}}` 模板插值**：门禁会直接报 `ANOMALY_MANIFEST_DRIFT`，请改为可读业务名称并填写真实 `handler` 或 `widget_tag` 供行号锚点校验。

---

## 3. Web 测试环境只读探针参考样例（按目标仓现场改写）

> **注意**：下面只是参考骨架，**不是**通用工具。遇到新项目时，请先看一眼目标页实际的主内容区根节点、UI 库类名和下拉触发方式，修改选择器后在 `/tmp` 运行，抓完即删。务必限定 `ROOT_SEL` 到业务主内容区（排除顶栏/侧边栏/分页器壳按钮），并保留点击前后的 URL 防跳转校验。

```python
# 首次抓取登录态（手动登录一次后关闭浏览器即可复用）:
#   playwright codegen --save-storage=/tmp/auth.json "http://test-env/"
import json, sys
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright

URL, STORAGE, OUT = sys.argv[1], sys.argv[2], sys.argv[3]

# 按目标仓实际页面结构与 UI 库自由修改下面三个选择器
ROOT_SEL = "main, .app-main, [role='main'], body"
BTN_SEL = "button, [role='button'], [role='menuitem'], .el-dropdown-menu__item, .ant-dropdown-menu-item, a[class*='btn']"
DROPDOWN_SEL = ".el-dropdown, .ant-dropdown-trigger, [aria-haspopup='menu'], button:has-text('更多'), span:has-text('更多')"

JS_GRAB = f"""([container, includePoppers]) => {{
  const root = document.querySelector({ROOT_SEL!r}) || document.body;
  const scopes = includePoppers ? [root, ...document.querySelectorAll('.el-dropdown-menu, .ant-dropdown, [role="menu"]')] : [root];
  const vis = el => {{ const r = el.getBoundingClientRect(), s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden'; }};
  const out = [];
  for (const sc of scopes) {{
    for (const el of sc.querySelectorAll({BTN_SEL!r})) {{
      if (!vis(el) || el.closest('nav, header, .el-pagination, .ant-pagination')) continue;
      const name = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || '').replace(/\\s+/g, ' ').trim();
      if (name && name.length <= 32) out.push({{ name, container, origin: 'runtime', status: 'active' }});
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
    # 仅只读展开主内容区下拉触发器，严禁点击菜单项；若误触跳转立即回退并丢弃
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

dedup = list({(a["name"], a["container"]): a for a in actions}.values())
open(OUT, "w", encoding="utf-8").write(json.dumps({"url": URL, "actions": dedup, "observed_requests": sorted(reqs)}, ensure_ascii=False, indent=2))
```
