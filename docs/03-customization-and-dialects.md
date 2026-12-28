# 跨栈接入、工程配置与便携规则 (`v5.0`)

本文档说明如何在不修改引擎源码的前提下，将 `code-to-requirements` (`v5.0`) 接入任意前后端技术栈（Web / Tauri / JavaFX / Qt / WPF / 纯后端服务等），并通过 `.casebuilder.yml`、外部先验目录与 `.casebuilder/rules.yml` 完成项目定制。

---

## 一、零改源码接入任意技术栈

`v5.0` 已彻底移除 `--framework` 等静态前端猜测参数，所有技术栈统一走 **CodeGraph 图谱 + Manifest v3 预编译清单** 闭环：

1. **在目标工程根目录建图**：
   ```bash
   cd /path/to/target-repo
   codegraph init -i
   ```
   确认生成的 `.codegraph/codegraph.db` 包含代码节点与调用边（单仓全栈如 Tauri / Next.js 会自动合成 `client→server` 跨层边）。
2. **用 `code2req-compiler` Skill 生成 Manifest v3 清单并过 `audit` 门禁**：
   * 产出 `.casebuilder/manifest.json`（或按模块分片 `.casebuilder/manifest/<module>.json`，严格 `version = 3`）；
   * 只需把**本功能私有前端页面与私有弹窗/子表单组件**写入 `scope.files[]`（共用组件放 `feature.widget_refs[]`，API 封装与后端调用链由 CodeGraph 自动追链，无需手写）；
   * 执行 0-Token 离线体检：
     ```bash
     python run_builder.py audit --project /path/to/target-repo --fail-on-regression
     ```
3. **环境变量与模型参数**：
   * `CODEGRAPH_LLM_BASE_URL`（回退 `OPENAI_BASE_URL`）
   * `CODEGRAPH_LLM_MODEL`（回退 `OPENAI_MODEL`，亦可通过 CLI `--model <name>` 传入）
   * `CODEGRAPH_LLM_API_KEY`（回退 `OPENAI_API_KEY`）
   * `CODEGRAPH_LLM_MAX_CONCURRENCY`（默认 `8`，网关最大并发请求数）
   * `CODEGRAPH_LLM_REASONING_EFFORT`（可选，如 `none` 关闭长思考链降延迟）

---

## 二、声明式工程配置（`.casebuilder.yml`）

在目标工程根目录放置 `.casebuilder.yml`（或 `.casebuilder.yaml`，亦可通过 `--profile <path>` 指定）。`case_builder/config.py` 中的 `ProjectConfig` 收敛为以下 **4 段配置**（已删除历史 `framework` / `ui_extraction` / `progressive` 段）；配置变更会自动刷新指纹，使 `--resume` 精准失效受影响缓存：

```yaml
version: 1

project:
  client_dir: web                        # 前端子目录（省略时默认锚定 .casebuilder 清单所在目录）
  manifest_path: .casebuilder/manifest.json  # 可选：自定义 Manifest v3 文件或分片目录路径
  include_flowchart: false               # 是否在 SRS 子用例中生成 Mermaid 流程图（CLI 可用 --include-flowchart 开启）
  include_patterns: ["/biz/"]            # 默认包含关键字
  exclude_patterns: ["/demo/"]           # 默认排除关键字
  ignore_path_patterns:                  # 图谱切片与代码搜索忽略路径/通配符
    - "libs/angular"
    - "*.min.js"

routing:
  gateway_prefixes: ["/gw-api"]          # 前端代理剥离前缀（Vite/Nginx 转发前缀）
  context_paths: ["/app-server"]         # 后端 Servlet ContextPath
  strip_suffixes: [".do", ".act"]        # 后端请求后缀剥离
  ignore_unmatched_prefixes:             # 外部公共平台接口前缀（不计入未命中告警）
    - "/common/workflow/"

backend_slicing:
  xml_vendor_suffixes: ["_dm", "_kingbase"] # 非常规数据库方言 Mapper XML 后缀
  noise_methods: ["buildResp", "getSqlMapClientTemplate"] # 调用树过滤的通用包装方法名
  max_slice_nodes: 40                    # 单路由最大调用树节点数

budget:
  preset: standard-32k                   # compact-16k | standard-32k | extended-64k（也可直接写 budget: standard-32k）
  model_context_limit: 128000            # 可选：模型物理上下文窗口上限（CLI 可用 --model-context-limit 覆盖）
  model_output_limit: 16384              # 可选：模型物理最大输出上限（CLI 可用 --model-output-limit 覆盖）
  explore_turns: 2                       # 有缺口 Task 最大只读探索轮数
  repair_turns: 1                        # 门禁驳回最大自愈轮数（同时作用于 Fact IR 与 RenderSrsTask）
  format_retries: 1                      # JSON/Schema 格式容错重试次数
```

> **甜点预算与物理上下限的正交关系**：`preset` 决定注意力甜点（`max_frontend_tokens` / `max_backend_tokens` / 拆分阈值），保护大窗口模型不被无关代码稀释；`model_context_limit` / `model_output_limit` 仅做物理封顶与接口 `api_max_tokens` 计算，互不冲突。

---

## 三、轻量先验数据目录（`DictCatalog`）

`case_builder/context/catalog.py` 通过零 LLM 的确定性方式装载数据字典、菜单树与角色绑定快照，消除模型对未知枚举和岗位名称的臆造：

1. **仓库静态枚举自动扫描**：自动扫描仓库中的 Java/Kotlin `enum` 与 JS/TS 字典常量数组。
2. **外部字典快照（`--dict-file <dicts.json>`）**：支持对象映射或扁平数组格式：
   ```json
   {
     "ORDER_STATUS": {
       "dict_name": "订单状态",
       "items": [
         { "value": "0", "label": "待提交" },
         { "value": "1", "label": "已审核" }
       ]
     }
   }
   ```
3. **外部综合先验包（`--context-file <context.json>`）**：除 `dictionaries` 外，还支持注入 `menus`（多级菜单树，支撑 `--only-menu` 过滤）与 `roles`（角色-菜单绑定，约束 `actors` 引用实证角色）。
4. **渲染与防幻觉闭环**：已解析字典自动内联展开（`<= 8` 项展开全部 `值=标签`，`> 8` 项生成指向 `DATA_DICTIONARY.md#<slug>` 的链接）；清单 `feature.dict_codes[]` 中未解析的字典码在 Prompt 中明确标注 `[未解析，严禁臆造枚举值]`，若模型仍臆造枚举示例，Tier-1 门禁会报 `UNRESOLVED_DICT_ENUM_HINT`。

---

## 四、4 字段便携规则层（`.casebuilder/rules.yml`）

当目标项目存在特定业务约定或评审标尺时，可在目标工程 `.casebuilder/rules.yml`（项目私有）或本机 `~/.casebuilder/rules/*.yml`（用户跨项目共享）中编写扁平 4 字段 YAML 规则：

```yaml
- id: java_tx_rollback
  role: writer
  when:
    ext: [".java"]
    regex: "@Transactional"
    scope: "*"
  text: "涉及 @Transactional 注解的写接口，须明确异常回滚条件与跨表原子性约束。"

- id: order_status_enum_judge
  role: judge
  when:
    ext: [".java", ".ts"]
    scope: "/orders"
  text: "订单状态流转仅核对源码中显式出现的枚举分支，未在切片中体现的状态机跳转判 UNVERIFIABLE。"
```

* **严格 AND 过滤**：`when` 中的 `ext`、`regex` 与 `scope` 必须同时命中才注入，未命中时 **0 字符注入**；
* **共享规则防污染**：本机全局共享规则（`~/.casebuilder/rules/*.yml`）必须至少声明 `ext` 或 `regex` 之一；
* **预算与隔离**：`writer` 上限 `10` 条 / `<= 1,000` 字符，`judge` 上限 `10` 条 / `<= 800` 字符；基准对比或纯净运行可传 `--no-user-rules` 或设 `CASEBUILDER_NO_USER_RULES=1`。

---

## 五、Manifest v3 清单契约要点（`.casebuilder/manifest.json`）

完整字段说明与 Playwright 只读采集样例见 [skills/code2req-compiler/references/manifest-schema.md](../skills/code2req-compiler/references/manifest-schema.md)。核心边界：

* **纯两层 `Feature → Scope`**：`primary_file` / `entry_ref` 仅为元信息，引擎只消费 `scopes[].files[]`；
* **私有与共用分离**：本功能私有视图及私有弹窗/表单组件入 `scope.files[]`（大文件可按需加 `lines: [start, end]`）；多页共用组件入 `feature.widget_refs[]`；
* **允许合法共享端点**：不同业务原子客观复用同一后端接口时可如实声明，由 Planner 合箱与 ReduceTask 自动去重；
* **严禁转译假壳**：全部路径必须直连仓库真实源码，由 `audit --fail-on-regression` 在 0-Token 下核验沙箱路径、文件存在性、按钮归属闭环与 `±3` 行源码锚点。
