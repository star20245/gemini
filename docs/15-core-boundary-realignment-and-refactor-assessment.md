# 通用内核边界归位、同步单轨收敛与 JS/TS API 追踪下沉设计

> **文档状态**：已拍板（边界归位 + 候选 A + 候选 B 全部纳入实施）  
> **设计日期**：2026-12-07  
> **相关文档**：[便携式规则层与三栈基准](13-portable-profile-and-chronic-rule-learning.md) | [阶段与产物地图](14-live-viewer-and-artifact-map.md) | [设计与修改原则](../GEMINI.md)

---

## 核心目标与非目标

- **核心目标**：
  1. **轨道 1（核心边界归位）**：在坚持 [docs/13](13-portable-profile-and-chronic-rule-learning.md)“允许 `VueAdapter` 作为冻结存量加速层存在、与通用层互不干扰”的前提下，彻底切断加速层向通用内核的残留外溢，清除 0 消费死代码与私有特判，并用机械源码净度守卫锁死防回流；
  2. **轨道 2（候选 A：同步单轨彻底收敛）**：彻底删除 5 个核心模块中 ~500 行异步镜像代码与 `httpx` 依赖，同步清理 `README.md` 残留，收敛为“同步线程池 + `requests.Session` 连接池”唯一执行轨；
  3. **轨道 3（候选 B：JS/TS API 封装追踪下沉与通用适配器加固）**：将 `js_ast.py` 已具备的框架无关 API 封装解析能力抽成共享方法，同时赋能 `GenericClientAdapter` 与 `VueAdapter`（消除重复实现、补齐 React/Next/Svelte/通用 JS/TS 仓对 `src/api/*.ts` 的静态追踪能力），并顺手修复 `GenericClientAdapter` 同名页面 `route_path` 碰撞覆盖、`startswith` 兄弟目录沙箱漏洞与 `tsconfig.json` `paths` 别名解析。
- **明确非目标**：
  - 不为单文件行数强拆 `analyzer.py` 或推倒重写 `VueAdapter`；
  - 不向 `IClientAdapter` 抽象基类新增服务于单个项目/框架的专用钩子方法；
  - 不夹带未经单变量实证的 `SEMANTIC` 批策略或 `STAGE2` 并行策略翻转。

---

## 一、全系统四层边界与架构全景

全链路静态扫描与推理管线由四层组成，数据只允许自下而上通过**结构化契约**流动，严禁通用内核反向硬编码下层框架语法或单项目文件名：

```mermaid
flowchart TB
    L1["Layer 1: 图谱与索引层 (CodeGraph / RepoIndex)<br/>语言无关符号、调用链、client→server 跨层边"]
    L2["Layer 2: 客户端适配层 (GenericClientAdapter + 冻结 VueAdapter)<br/>共享 js_ast 通用 JS/TS API 追踪 → 输出 ClientEntry / UIRules / NetworkCall"]
    L3["Layer 3: 项目方言层 (.casebuilder.yml / ProjectDialectProfile)<br/>承载老项目私有约定 (shell_component_tags / field_config_files)"]
    L4["Layer 4: 同步单轨通用内核 (analyzer / orchestrator / anomaly_detector / profiler / facts / sql_mapping)<br/>仅消费前 3 层结构化输出，禁止任何框架语法、私有标签、单项目文件名与异步双轨镜像"]

    L1 --> L2
    L1 --> L4
    L2 -->|"ClientEntry / UIRules / NetworkCall"| L4
    L3 -->|"ProjectDialectProfile"| L2
    L3 -->|"ProjectDialectProfile"| L4
```

---

## 二、轨道 1：通用内核边界归位（消除加速层外溢）

### 2.1 入口伴随文件所有权归位：统一消费 `UIRules`

**单一事实源**：任何伴随配置文件/子模块由适配器在 `extract_ui_rules()` 中产出为 `UIRules.aggregated_components` 与 `UIRules.source_blocks`（外加 `.casebuilder.yml` 显式声明的 `ui_extraction.field_config_files`）。通用内核全部改读该结构化契约，零硬编码文件名：

1. **[orchestrator.py:378-388](../case_builder/orchestrator.py#L378-L388)**：直接删除冗余的 4 文件循环（上方 L362-364 已按 `ui_rules.source_blocks` 精确行区间注册 `ledger`，同时根治未切片 `config.js`/`rules.js` 虚报已观察 Bug）。
2. **[analyzer.py:457-470](../case_builder/analyzer.py#L457-L470)（`filter_entries_by_git_changes`）**：删去 4 个写死文件名，复用 `RepoIndex` 内存缓存调用 `self.client_adapter.extract_ui_rules(self.client_root, entry.component_path)`，将 `aggregated_components`、`source_blocks` 及显式配置的 `field_config_files` 纳入受影响文件集。**顺带补齐 `GenericClientAdapter` 修改被 import 子组件或辅助库时 `--changed-since` 漏判的真实盲区**。
3. **[analyzer.py:575, 1087-1110](../case_builder/analyzer.py#L575)（反向字典匹配）**：将 `*(sb.rel_path for sb in ui_rules.source_blocks)` 一并传入 `_match_catalog_dicts_in_components`，删除该方法内写死的 `custom.js` 读取分支。
4. **[analyzer.py:964-970](../case_builder/analyzer.py#L964-L970)（`build_evidence_manifest`）**：列出 `ui_rules.source_blocks` 中不在主组件/子组件列表内的伴随文件（标签取 `sb.title or "伴随文件"`），再按需补充显式配置的 `field_config_files`。
5. **[profile/profiler.py:118-122](../case_builder/profile/profiler.py#L118-L122)**：删去硬扫 `custom.js`/`custom.ts`，改为通用抽样同样本组件目录下至多 1 个非测试辅助 `.js`/`.ts` 文件。

### 2.2 静态扫描缺口上报范式统一：语法判定归适配层，死代码直接删

对齐 `ANOMALY_PARTIAL_API_LOSS` 的既有范式（适配器解析导入语法并输出 `unresolved_api_imports`，`AnomalyDetector` 仅消费结构化缺口）：

1. **[client/base.py:64](../case_builder/client/base.py#L64)**：`UIRules` 新增栈无关字段 `unresolved_shells: List[str] = Field(default_factory=list)`。
2. **[client/vue_adapter.py:515-525](../case_builder/client/vue_adapter.py#L515-L525)**：在 `extract_ui_rules()` 中将原本泄漏在 `anomaly_detector.py` 里的存量 Vue 动态薄壳未穿透判定归还回 `VueAdapter` 写入 `rules.unresolved_shells`（不新增项目特化、不改内部签名）。
3. **[agent/anomaly_detector.py:15-80](../case_builder/agent/anomaly_detector.py#L15-L80)**：
   - 彻底删除全仓 0 消费的僵尸字段 `AnomalySignal.repair_target`（连同 `"vue_adapter"` 和 `"Inner Loop II"`）；
   - 彻底删除僵尸 `"x-page"` 及全部 Vue SFC 薄壳正则；
   - `ANOMALY_SHELL_COMPONENT` 仅消费 `ui_rules.unresolved_shells` 与 `.casebuilder.yml` 显式声明的 `shell_component_tags`（`< 1800` 字符）；
   - `ANOMALY_ZERO_API` 统一为通用网络/状态分发特征正则（`/api/|request\s*\(|axios\b|fetch\s*\(|invoke\s*\(|dispatch\s*\(`）。

### 2.3 通用内核残余偏置清零

1. **[analyzer.py:300, 346](../case_builder/analyzer.py#L300-L346)**：`detect_client_framework()` 未知/空目录兜底由 `"vue"` 改为 `"generic"`（含 `vue`/`nuxt`/`@vue/*` 或 `.vue` 文件仍 100% 命中 `"vue"`）。
2. **[normalizer/path_normalizer.py](../case_builder/normalizer/path_normalizer.py#L61)** 与 **[profile/profiler.py](../case_builder/profile/profiler.py#L32-L138)**：共享常量 `FRONTEND_PROXY_CONFIG_FILES`；样本围栏改用 `fence_language_for_path(rel)`；去掉 `common.*` 置顶硬编码；Prompt 去 Vue 绑定措辞。
3. **[facts/store.py:94, 269](../case_builder/facts/store.py#L94)**：删冗余且在多目录仓易错配路径的 `"web/"` 特判；`"index.vue"` 改为语言无关的 `stem != "index"`。
4. **[knowledge/sql_mapping.py:35, 39](../case_builder/knowledge/sql_mapping.py#L35-L39)**：删私有前缀 `bw_`，`_SOURCE_EXTS` 复用 `(*CLIENT_CODE_EXTS, *BACKEND_CODE_EXTS, ".xml")`（保留排除 `.sql` 自身）。

---

## 三、轨道 2（候选 A）：同步 / 异步双轨彻底收敛

**架构依据**：本地依赖（`sqlite3`、`Tree-sitter`、`RepoIndex`）均为同步阻塞，LLM 并发受网关 `CODEGRAPH_LLM_MAX_CONCURRENCY=8` 封顶，CLI 全程仅调用同步路径；保留同步线程池 + `requests.Session` 连接池唯一单轨，净删 ~500 行镜像债并移除 `httpx` 依赖。

**精确清理清单（遵循 `GEMINI.md` 修改原则 2：清理就彻底删除，不留死兼容）：**
1. [orchestrator.py](../case_builder/orchestrator.py)：删除 `import asyncio`、`abuild_feature`、`arun_pipeline`；
2. [agent/investigator.py](../case_builder/agent/investigator.py)：删除 `import asyncio`、`ainvestigate_bundle`、`_arun_speculative_stage2`、`_arun_investigation`；
3. [agent/loop.py](../case_builder/agent/loop.py)：删除 `import asyncio`、`Awaitable`、`arun`；
4. [agent/semantic_verifier.py](../case_builder/agent/semantic_verifier.py)：删除 `import asyncio`、`_arun_single`、`_execute_task_isolated_async`、`averify`；
5. [model/provider.py](../case_builder/model/provider.py)：删除 `import asyncio`、`import httpx`、`WeakKeyDictionary`、`achat_turn`、`agenerate_structured_json`、`_arequest_with_retries*`、`_get_async_client`、`_get_async_sem`、`aclose`、`__aenter__`、`__aexit__`；
6. [pyproject.toml](../pyproject.toml)、[requirements.txt](../requirements.txt)：移除 `httpx>=0.27.0`；同步更新 [README.md](../README.md) 中 `arun_pipeline` / `httpx.AsyncClient` 过时描述，并清理测试中仅验证已删除异步镜像的用例。

---

## 四、轨道 3（候选 B）：JS/TS API 封装追踪下沉与 `GenericClientAdapter` 加固

### 4.1 共享 JS/TS API 模块静态追踪（下沉至 `js_ast.py`，反哺 `VueAdapter` 去重）

1. 在 **[client/js_ast.py](../case_builder/client/js_ast.py)** 新增通用共享辅助：
   - `extract_sfc_script_text(content: str, file_path: str) -> str`：对 `.vue`/`.svelte`/`.astro` 单文件组件提取 `<script>` 块，普通 `.js`/`.ts`/`.jsx`/`.tsx` 原样返回；
   - `resolve_api_module_calls(api_content: str, target_funcs: Sequence[str], *, extra_prefix_vars: Optional[Sequence[str]] = None, ignored_prefixes: Optional[Sequence[str]] = None, require_http_hint_for_unresolved: bool = False) -> Tuple[Dict[str, Tuple[str, str]], List[str]]`：统一执行 `extract_js_string_constants_ast` → `extract_api_function_calls_ast` → 过滤 `ignored_prefixes` → `extract_value_exports_ast` 精准剥离纯 TypeScript `interface`/`type`，返回 `(parsed_map, unresolved_funcs)`。
2. **赋能 [client/generic_adapter.py](../case_builder/client/generic_adapter.py)**：
   - `_resolve_local_imports()` 通过 `extract_sfc_script_text()` 兼容 `.tsx`/`.ts`/`.jsx`/`.js`/`.vue`/`.svelte`/`.astro`；同时识别命名导入函数（`import { listUsers } from '../api/user'`）与对象/默认导出成员调用（`userApi.list()`）；
   - `extract_network_calls_with_unresolved()` 扫描页面本身及已聚合的一级本地子组件，对解析出的每个 API 模块调用共享的 `js_ast.resolve_api_module_calls(...)`（支持 `dialect_profile.routing.api_prefix_var_names` 与 `ignore_unmatched_prefixes`），已解出 HTTP 路径的产出 `NetworkCall`，未解出的非类型值导出（如 Tauri `invoke` 封装或空对象桩）保留在 `unresolved` 中交由 `CodeGraph` 跨层边或 Phase 0 事实库继续消解。
3. **反哺 [client/vue_adapter.py](../case_builder/client/vue_adapter.py)**：`_scan_api_imports()` 内联解析逻辑改调共享 `js_ast.resolve_api_module_calls(..., require_http_hint_for_unresolved=True)`，消除两套适配器之间的重复实现。

### 4.2 `GenericClientAdapter` 3 处确定性底座修复

1. **修复路径沙箱兄弟目录绕过**（[generic_adapter.py:55](../case_builder/client/generic_adapter.py#L55)）：将 `os.path.abspath(raw_abs).startswith(client_abs)` 替换为 [utils.py:108](../case_builder/utils.py#L108) 的 `is_path_within(client_abs, raw_abs)`。
2. **修复同名页面 `route_path` 碰撞覆盖**（[generic_adapter.py:105-113](../case_builder/client/generic_adapter.py#L105-L113)）：从 `item.rel_path` 剥离入口基目录前缀（如 `src/pages/`、`src/views/`、`src/screens/`）与扩展名，若末段为 `index` 则剥离末段，生成唯一层级路径（例如 `src/pages/users/detail.tsx` → `/users/detail`，`src/pages/orders/detail.tsx` → `/orders/detail`，`src/pages/ApiKeysPage.tsx` 仍保持 `/ApiKeysPage` 零兼容破坏），并显式排除 `components/`、`hooks/`、`utils/`、`__tests__/` 子目录。
3. **轻量支持 `tsconfig.json` / `jsconfig.json` `paths` 别名解析**：在 `_resolve_import_path()` 中容忍 JSONC 注释与尾逗号，按 `client_root` 缓存读取 `compilerOptions.baseUrl` 与 `compilerOptions.paths`，通用映射 `@/*`、`~/*`、`@lib/*` 等任意路径别名，缺省回退 `@/ -> src/`。

---

## 五、全局关键路径与反面代价核算（落实 `GEMINI.md` 原则 4）

| 轨道 | 解决的原问题 | 引入的代价 / 兼容变化 | 未受影响的 80% 主路径与 4 套黄金基准影响 |
| :--- | :--- | :--- | :--- |
| **轨道 1（边界归位）** | 清除 5 处 `custom.js` 外溢、死字段 `repair_target`、僵尸 `"x-page"`、内核 Vue 正则与私有 `bw_` / `web/`；修复 `ledger` 虚报与 Generic `--changed-since` 漏判 | 2 条绕过 `VueAdapter` 直接传空 `UIRules()` 的旧单测改走真实链路；1 条空目录探测断言由 `"vue"` 改为 `"generic"` | 企业 62 页 / RuoYi / WaLiAPI / 4 套 golden 正常构建 **0 退化** |
| **轨道 2（候选 A：同步单轨）** | 净删 ~500 行异步镜像代码与 `httpx` 依赖，消除核心 5 文件双轨维护与漂移债 | 失去进程内原生 `async/await` 入口（未来接入异步服务需用 `asyncio.to_thread` 或独立 worker）；删除仅测异步镜像的旧单测 | CLI 全程同步执行，**吞吐与质量 0 变化** |
| **轨道 3（候选 B：API 追踪下沉 + 通用加固）** | 打通 React/Next/Svelte/通用 JS/TS 仓对 `src/api/*.ts` 的静态解析，反哺 `VueAdapter` 去重，修复同名路由覆盖与沙箱漏洞 | 嵌套目录页面 `route_path` 从碰撞的 `/detail` 规范化为 `/users/detail`（顶层页 `/ApiKeysPage` 不变）；对已有 Tauri IPC 跨层边的仓，`unresolved` 保持 100% 兼容 | `VueAdapter` 4 套 golden **4/4 PASS**；WaLiAPI 与 React+HTTP 仓首包命中能力净提升 |

---

## 六、机械门禁与验收标准

1. **源码净度与单轨守卫**（[test_portable_rules_and_spans.py](../case_builder/tests/test_portable_rules_and_spans.py)）：
   - 通用内核 6 文件（`anomaly_detector.py`、`analyzer.py`、`orchestrator.py`、`profile/profiler.py`、`facts/store.py`、`knowledge/sql_mapping.py`）机械封杀外溢词；
   - 核心 5 文件（`orchestrator.py`、`investigator.py`、`loop.py`、`semantic_verifier.py`、`provider.py`）机械封杀 `import asyncio`、`import httpx`、`async def `，`pyproject.toml` 与 `requirements.txt` 封杀 `httpx`。
2. **新增行为回归测试**：
   - 轨道 1：`--changed-since` 追踪 Generic 导入辅助模块、防未切片 `config.js` 虚报 `ledger`、防 `facts/store.py` 错剥 `"web/"`；
   - 轨道 3：React/TSX 通过 `tsconfig.json` `@lib/*` 别名导入 `src/lib/api.ts`（含命名导出函数与对象方法调用）直接静态解出 `NetworkCall`、同名 `users/detail.tsx` 与 `orders/detail.tsx` 生成不碰撞唯一 `route_path`、兄弟目录 `../repo2` 被沙箱拦截、`test_cross_stack_generalization.py` 现有 Tauri IPC 契约全绿。
3. **全量回归与跨栈离线体检**：
   - 裸 `pytest -q` 全绿；
   - `python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression` **4/4 PASS**；
   - （若本地存在 `wali-bench` / `ruoyi-bench`）运行 0-LLM 离线 `audit` 抽检确认零退化与通用层首包命中改善。
