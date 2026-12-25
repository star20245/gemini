# 跨栈接入、工程配置与便携规则 (`v3.0`)

本文档说明如何在不修改引擎源码的前提下，将 `code-to-requirements` 接入任意前后端技术栈工程，并通过 `.casebuilder.yml`、外部先验快照与 `.casebuilder/rules.yml` 完成项目定制。

---

## 一、零改源码接入多技术栈工程

系统采用 **CodeGraph 跨层图谱 + `GenericClientAdapter` 通用底座**，支持 React、Next.js、Vue、Svelte、Tauri、Electron、Java/Spring、Go、Python、Rust、C# 等全栈或单仓项目。

### 接入步骤
1. **在目标工程根目录建图**：
   ```bash
   cd /path/to/target-repo
   codegraph init -i
   ```
   确保生成的 `.codegraph/codegraph.db` 包含前端调用节点、后端路由/方法节点及 `tier = 'client→server'` 跨层边（如有）。
2. **指定客户端目录与适配器运行扫描与体检**：
   ```bash
   # 非 Vue 项目（或前端直接位于仓库根目录，如 Tauri / Next.js 单仓）
   python run_builder.py scan --project /path/to/target-repo --framework generic --client-dir .
   python run_builder.py audit --project /path/to/target-repo --framework generic --client-dir .
   ```
   > **提示**：当仓库根目录同时存在 `package.json` 与无关 `web/` 子目录时，显式传入 `--client-dir .` 可避免自动探测误选子目录。
3. **环境变量配置大模型网关**：
   * `CODEGRAPH_LLM_BASE_URL`（回退 `OPENAI_BASE_URL`）
   * `CODEGRAPH_LLM_MODEL`（回退 `OPENAI_MODEL`）
   * `CODEGRAPH_LLM_API_KEY`（回退 `OPENAI_API_KEY`）
   * `CODEGRAPH_LLM_MAX_CONCURRENCY`（默认 `8`，控制网关最大并发请求数）
   * `CODEGRAPH_LLM_REASONING_EFFORT`（可选，如设为 `none` 可关闭默认长思考链以降低延迟）

---

## 二、声明式工程配置（`.casebuilder.yml`）

在目标工程根目录放置 `.casebuilder.yml`（或 `.casebuilder.yaml`，亦可通过 `--profile <path>` 指定），`config.py` 中的 `ProjectConfig` 支持以下 5 段配置；配置变更会自动刷新 `profile_hash`，使 `--resume` 增量重跑受影响入口：

```yaml
version: 1

project:
  client_dir: web                   # 前端相对子目录（manifest 模式下未显式指定时默认锚定仓库根目录）
  framework: vue                    # generic | vue | manifest
  manifest_path: .casebuilder/entries.json  # 可选：自定义声明式入口清单相对路径
  include_flowchart: false          # 是否在 SRS 子用例中生成 Mermaid 流程图（默认关闭，CLI 可用 --include-flowchart 开启）
  include_patterns: ["/biz/"]       # 默认入口包含关键字
  exclude_patterns: ["/demo/"]      # 默认入口排除关键字
  ignore_path_patterns:             # 图谱切片与代码搜索忽略路径/通配符
    - "libs/angular"
    - "*.min.js"

routing:
  gateway_prefixes: ["/gw-api"]     # 前端代理剥离前缀（如 Vite/Nginx 转发前缀）
  context_paths: ["/app-server"]    # 后端 Servlet ContextPath
  strip_suffixes: [".do", ".act"]   # 后端请求后缀剥离
  api_prefix_var_names:             # 前端 API 文件中的自定义前缀常量名
    - "CUSTOM_SVC_PREFIX"
  ignore_unmatched_prefixes:        # 外部公共平台接口前缀（不计入未命中告警）
    - "/common/workflow/"

ui_extraction:
  field_config_files: ["custom.js", "columns.ts"] # 同级界面配置伴随文件（Vue 存量项目，支持内联源码与字典扫描）
  dict_call_functions: ["loadDict", "$enum.load"] # 前端字典加载函数名（支持带点号成员调用）
  dict_code_arg_keys: ["dicCode"]   # 字典编码参数键名
  shell_component_tags: ["x-page"]  # 动态薄壳容器标签
  permission_directives: ["v-hasPermi", "v-acl"]  # 可选：追加自定义模板权限指令（内置已支持 v-permission/v-auth/v-perm）
  component_barrel_globs:           # 全局组件注册桶文件通配符
    - "src/components/*/index.js"

backend_slicing:
  xml_vendor_suffixes: ["_dm", "_kingbase"] # 非常规数据库方言 Mapper XML 后缀
  noise_methods: ["buildResp", "getSqlMapClientTemplate"] # 调用树过滤的通用包装/旧框架方法名
  max_slice_nodes: 40               # 单路由最大调用树节点数
  max_prompt_slice_chars: 18000     # 单页后端切片基础字符预算（渐进单元按行区间动态扩至 32,000）
  max_single_snippet_chars: 4000    # 单文件代码片段字符上限

progressive:
  enabled: true                     # 是否对重型/多簇页面启用 S0→S1→并行单元→S4 渐进式披露
  max_units: 8                      # 单页最大拆解单元数（CLI 可用 --max-units 覆写）
  max_routes_per_unit: 6            # 单单元路由上限（同时作为 S0 大簇打标与 S1 拆分阈值）
  max_unit_workers: 4               # 单元级并行度（CLI 可用 --max-unit-workers 覆写）
  unit_backend_budget_ceiling: 32000 # 单单元后端动态预算上限（字符）
```

---

## 三、轻量先验数据目录（`DictCatalog`）

`case_builder/context/catalog.py` 通过零 LLM 的确定性方式装载数据字典、菜单树与角色绑定快照，消除模型对未知枚举和岗位名称的臆造：

1. **仓库静态枚举自动扫描**：自动扫描仓库中的 Java/Kotlin `enum`（`CODE("val", "label")`）与 JS/TS 字典常量数组（`export const STATUS = [{ value: '1', label: '启用' }]`）。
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
3. **外部综合先验包（`--context-file <context.json>`）**：除 `dictionaries` 外，还支持注入 `menus`（多级菜单树，生成完整菜单面包屑并支撑 `--only-menu` 过滤）与 `roles`（角色-菜单绑定，约束 `actors` 引用实证角色）。
4. **渲染与防幻觉闭环**：
   * 已解析字典在 Prompt 与 Markdown 表单/列表/筛选说明中自动内联展开（`<= 8` 项展开全部 `值=标签`，`> 8` 项生成指向 `DATA_DICTIONARY.md#<slug>` 的跳转链接）；
   * 未解析字典码在 Prompt 中明确标注 `[未解析，严禁臆造枚举值]`，若模型仍在同条字段或规则中猜测枚举示例，Tier-1 门禁会发出 `UNRESOLVED_DICT_ENUM_HINT` 告警。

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

### 规则契约与隔离机制
* **严格 AND 过滤**：`when` 中的 `ext`（文件后缀）、`regex`（匹配 `source_corpus`）与 `scope`（匹配路由/组件/观察文件路径段）必须同时满足才会注入；未命中任何规则时 **0 字符注入**，避免无关提示词稀释上下文。
* **共享规则防污染**：本机全局共享规则（`~/.casebuilder/rules/*.yml`）强制要求声明至少一个 `ext` 或 `regex` 条件，无条件规则会被自动跳过。
* **预算上限**：`writer` 角色最多注入 `10` 条 / `<= 1,000` 字符（拼入生成 Prompt）；`judge` 角色最多注入 `10` 条 / `<= 800` 字符（拼入 Tier-2 盲审系统提示）；命中规则 ID 统一记录于 `agent_metadata.applied_rules`。
* **隔离开关**：执行基准对比或纯净评估时，传入 `--no-user-rules` 或设置环境变量 `CASEBUILDER_NO_USER_RULES=1` 可完全隔离 `~/.casebuilder/rules/*.yml`。

---

## 五、非 Web 与非常规路由工程接入（`.casebuilder/entries.json`）

对于 JavaFX、Qt、WPF、Android、iOS 等非 Web 客户端，或存在数据库动态菜单、微前端、老旧非标路由的工程，**严禁编写有损转译壳（如生成假 `.vue`）**——假代码会污染 `SourceLedger` 并导致 Tier-1/Tier-2 门禁产生“账面 100% 实证、实际 0% 业务”的误导。

统一通过仓库根目录的声明式入口清单 `.casebuilder/entries.json` 直连真实源码（存在该文件且未显式指定 `--framework` / `--client-dir` 时，引擎自动选用 `manifest` 适配器并将 `client_root` 锚定到仓库根目录；若需改走 Web 扫描，显式传入 `--framework vue|generic` 即可）：

```json
{
  "version": 1,
  "entries": [
    {
      "entry_id": "menu_006_down",
      "entry_title": "下载管理",
      "route_path": "/menu_006_down",
      "component_path": "tool/src/main/resources/views/DownView.fxml",
      "module": "down",
      "files": [
        "tool/src/main/java/com/example/DownController.java",
        "tool/src/main/java/com/example/DownViewModel.java"
      ],
      "endpoints": [
        {
          "method": "POST",
          "path": "/item/getBidItem",
          "callee_name": "getBidItem",
          "api_file": "tool/src/main/java/com/example/DownloadManager.java",
          "source_line": 122
        }
      ],
      "meta": {}
    }
  ]
}
```

### 契约与机械门禁
* **只声明边界，不转译内容**：`component_path` 与 `files[]` 必须指向仓库内真实源码；`endpoints` 为可选字段（纯本地桌面功能可留空；未来若 CodeGraph 补齐该语言 `client→server` 跨层边，`ContextBuilder` 通道 B 会自动发现并去重合并）。
* **0-Token 离线防腐败核验**：运行 `python run_builder.py audit --project <repo> --fail-on-regression` 时，引擎自动校验路径沙箱、文件存在性、`source_line` 行号范围及调用点上下文匹配；任意一条清单漂移或行号幻觉都会触发 `HIGH` 级 `INV05_ANOMALY_MANIFEST_DRIFT` 直接拦截。
* **增量重跑与变更过滤**：`.casebuilder/entries.json` 的内容指纹自动并入 `profile_hash`，修改清单后 `--resume` 自动失效旧缓存重跑；`--changed-since` 自动追踪清单内全部 `files[]` 及切片后端调用树。
