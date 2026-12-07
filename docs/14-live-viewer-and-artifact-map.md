# 阶段与产物地图、零依赖实时追踪看板与本地接线指南

> **文档状态**：设计定稿 & 本地接线施工单（2026-12-07）  
> **已落盘基线**：`case_builder/viewer/`（`events.py` / `server.py` / `dashboard.html` / `__main__.py` / `__init__.py`）与 `case_builder/tests/test_viewer.py` 已在提交 `4bd28941` 入库；本文档固化**全链路阶段与产物地图**、**事件契约**及**剩余 4 处本地接线清单**，供本地开发或 AI 编码助手直接读取并完成收尾。  
> **遵循红线**：严格遵守根目录 `GEMINI.md`（零新增第三方依赖、内核与诊断层零栈硬编码、先核对本地源码真源再改动、不做死兼容）。

---

## 一、全链路阶段与产物地图

目标工程运行 Code2Req 后，所有状态与产物严格收口于三大目录，职责互不交叉：

- **`.codegraph/`**：外部代码图谱索引底座（引擎只读）。
- **`.casebuilder/`**（及根目录 `.casebuilder.yml`）：结构性方言、带 `SHA256[:12]` 指纹的验真事实缓存，以及人工维护的规则/反馈（规则与反馈严格只读）。
- **`output_cases/`**：面向交付的文档/数据资产、驳回隔离草稿、运行账单、实时事件流与离线诊断报告。

| 阶段 | CLI 入口 | 产出文件与路径 | 读写与缓存属性 | 下游消费方 / 用途 |
| :--- | :--- | :--- | :--- | :--- |
| **0. 图谱索引** | `codegraph init -i` / `codegraph sync` | `.codegraph/codegraph.db` | 本地 SQLite 索引（`build`/`all` 可自动触发，`--no-auto-index` 禁用） | `ProjectAnalyzer`、`GraphSlicer`、`audit`、`codegraph_explore` |
| **1. 扫描与体检** | `scan` / `audit` | `stdout` 入口表；`audit` 可选输出 `{output}/audit_report.json` | 0 LLM 纯离线；支持 `--baseline`、`--golden-dir`、`--fail-on-regression` | 确认范围、CI 零退化门禁、`profile` 自验、`INV-06` 遥测 |
| **2. 方言与先验编译** | `profile` / `discover-dicts`（及 `build`/`all` Phase 0） | `.casebuilder.yml`（`--write`）；`.casebuilder/facts.json`（`sql_dict` / `baseline` / `api_mapping`） | 确定性验真落盘，强绑定源码 `SHA256[:12]`；受 `--no-memory` / `--clear-memory` 控制 | API 快路径、`DictCatalog` 反向字典关联、`GLOBAL_BASELINE.md` |
| **2b. 人工规范输入** | 人工编辑（随仓走 Git） | `.casebuilder/rules.yml`、`~/.casebuilder/rules/*.yml`、`.casebuilder/human_feedback.md` | **引擎严格只读**；全局共享规则可用 `--no-user-rules` / `CASEBUILDER_NO_USER_RULES=1` 隔离 | 按 `when` 零噪音注入 `Investigator`（`writer`）与 `SemanticVerifier`（`judge`）；`human_feedback` 人工覆盖 |
| **3. 单页调查与门禁** | `build --entry` / `all` | **通过**：`output_cases/features/{entry}.md` 与 `.json`<br>**驳回隔离**：`output_cases/drafts/{sha256(key)}.json`<br>**实时追踪**：`output_cases/run_events.jsonl` | O(1) 增量原子落盘；未过 Critic 绝不进 `features/`；重跑通过自动删对应草稿；事件流追加写、失败静默降级 | 单功能 SRS 交付、`--resume` 断点续跑、看板实时阶段追踪、`critic_history[].findings` 与 `rejected_samples` |
| **4. 全仓汇总与重导出** | `all` 收尾 / `export`（0 LLM） | `output_cases/README.md`、`GLOBAL_BASELINE.md`、`DATA_DICTIONARY.md`、`all_test_cases.json`、`test_cases_matrix.csv`、`run_summary.json` | 原子写盘；`export` 零 LLM 刷新全部文档；`run_summary.json` 由 `build`/`all` 产出 | 产品/测试交付、Excel 导入、`--resume` 恢复底座、性能与 Token 账单 |
| **5. 产后离线诊断** | `learn --assets output_cases/all_test_cases.json` | `output_cases/learn_report.md` | 0 LLM **只读诊断**，绝不自动改盘；默认跨 `>= 3` 页聚簇（`--min-pages` 可调） | 按 **桶 A → 桶 B → 桶 C** 归因：A 回修代码/Phase 0，B/C 人工裁决写入 `.casebuilder/rules.yml` |

### 角色查阅路径
- **产品 / 测试**：打开 `output_cases/README.md` 总导航 → `features/*.md`、`GLOBAL_BASELINE.md`、`DATA_DICTIONARY.md`，用例导入取 `test_cases_matrix.csv`。
- **研发 / 实施**：直接启动 `viewer` 看板（或查看 `run_summary.json` + `drafts/*.json` + `learn_report.md`），A 桶修引擎/方言，B/C 桶写 `.casebuilder/rules.yml`。
- **CI / 门禁**：`pytest -q` + `audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression`，隔离实验统一启用 `CASEBUILDER_NO_USER_RULES=1`。

---

## 二、零依赖实时追踪看板架构（已实现：`case_builder/viewer/`）

遵循“**磁盘单一真源 + 进程完全解耦 + 零新增第三方依赖**”原则，不引入 FastAPI / WebSocket / 数据库 / 前端构建链：

```text
[CLI 运行进程: code2req all / build]            [独立只读进程: code2req ui / python -m case_builder.viewer]
  ├─ O(1) 落盘 features/*.json / drafts/*.json ──┐
  ├─ 落盘 run_summary.json / learn_report.md     ├─► (只读聚合磁盘产物 + 字节偏移尾读 JSONL)
  └─ RunEventSink 追加写 run_events.jsonl ───────┘         │
                                                           ▼
                                               ThreadingHTTPServer (本地回环，默认端口 8765)
                                                 ├─ GET /               -> dashboard.html (单文件浅色极简)
                                                 ├─ GET /api/state      -> 6 阶段状态 + 模块列表 + 账单/体检摘要
                                                 ├─ GET /api/events     -> ?offset=<byte>&limit=500 增量事件流
                                                 └─ GET /api/artifact   -> ?path=<rel> 严格白名单只读详情
```

### 2.1 已入库模块与职责

| 文件 | 关键符号与能力 |
| :--- | :--- |
| `case_builder/viewer/events.py` | `DEFAULT_EVENTS_FILENAME = "run_events.jsonl"`、`RunEventSink`（线程锁 + 失败静默降级，绝不阻断主流程）、`bind_event_sink()` / `emit_run_event()`（基于 `contextvars.ContextVar`，零签名侵入）、`read_events(path, offset, limit)`（自动跳过无换行符的并发半行，文件截断/重建时自动返回 `reset=True`）。 |
| `case_builder/viewer/server.py` | `build_project_state()`（合并 `all_test_cases.json` / `features/*.json` / `drafts/*.json` 与最新 `run_id` 的实时事件）、`resolve_allowed_artifact()`（严格白名单校验：仅允许 `audit`、`output/**`、`project/.casebuilder.yml`、`project/.casebuilder/**`、`project/audit*.json`，拦截目录穿越与任意源码/密钥读取）、`ViewerServer`、`create_viewer_server()`、`serve_viewer()`。 |
| `case_builder/viewer/dashboard.html` | 单文件无外部 CDN 浅色极简页面：1.5s 增量轮询（支持暂停/立即刷新）、顶部 6 阶段状态卡片、5 项核心 KPI、4 标签页（模块流水 / 实时事件流 / 分阶段 LLM 账单 / 体检与诊断清单）、点击任意模块展开侧边抽屉（`critic_history[].findings`、Tier-2 `semantic_verdicts` + `unsupported_clauses`、`rejected_samples`、SRS Markdown、原始 JSON）。 |
| `case_builder/viewer/__main__.py` | 独立模块入口：`python -m case_builder.viewer --project <dir> [--output <dir>] [--audit <file>] [--host 127.0.0.1] [--port 8765] [--open]`。 |
| `case_builder/tests/test_viewer.py` | 已覆盖 JSONL 增量读/半行保护/截断重置、磁盘+实时事件聚合、路径白名单防穿越、真实本地 HTTP 端到端测试。 |

---

## 三、`run_events.jsonl` 事件契约

每行一条 UTF-8 JSON 对象（以 `\n` 结尾），通过 `emit_run_event(...)` 发射；当未绑定 `RunEventSink`（如单测或纯离线命令）时自动成为 0 开销 no-op。

### 3.1 统一字段定义

| 字段 | 类型 | 必填 | 说明 |
| :--- | :--- | :---: | :--- |
| `ts` | `string` | 是 | UTC ISO-8601 秒级时间戳（`RunEventSink.emit` 自动填充） |
| `run_id` | `string` | 是 | 单次运行唯一 ID（看板只将最新 `run_id` 的实时状态叠加到模块行） |
| `event` | `string` | 是 | 事件类型枚举，见下表 |
| `entry` | `string` | 入口事件必填 | 入口标题（须与 `ClientEntry.entry_title` / `FeatureAsset.feature_name` 一致） |
| `route` | `string` | 入口事件建议填 | 入口路径（须与 `ClientEntry.route_path` / `FeatureAsset.menu_path` 一致，**用于与磁盘产物精确合并，防重行**） |
| `stage` | `string` | 阶段/门禁事件填 | 如 `PREPARE` / `EXPLORE` / `SYNTHESIZE` / `CRITIC` / `SEMANTIC` / `PATCH` / `STAGE2` |
| `turn` | `int` | 可选 | 当前循环轮次（1-based） |
| `status` | `string` | 结束/门禁事件填 | `passed` / `rejected` / `failed` / `retry` / `completed` |
| `detail` | `string` | 可选 | 简短中文/技术摘要（内部自动截断至 `<= 400` 字符） |

### 3.2 `server.py:_overlay_live_events` 识别的事件类型

| `event` | 看板行为 | 推荐发射位置 |
| :--- | :--- | :--- |
| `run_start` | 标记 `live.run_status = "running"` | `orchestrator.py` `run_pipeline` / `arun_pipeline` 开始 |
| `entry_start` | 创建/更新模块行 `status = "running"`，点亮当前阶段 | 单页处理开始（同步与异步双路径） |
| `stage` | 更新模块行 `current_stage` / `current_turn` / `live_detail` | 阶段切换（`EXPLORE` / `SYNTHESIZE` / `SEMANTIC` / `PATCH` / `STAGE2` 失效重跑） |
| `critic` | 更新模块行 `current_stage` / `turn` / 驳回原因摘要 | `investigator.py` `build_gate_res` 与 `s2_gate` |
| `entry_done` | 按 `status` 更新模块行为 `passed` 或 `rejected` | `persist_incremental` 成功落盘后 |
| `entry_failed` | 更新模块行为 `rejected`（`current_stage = "FAILED"`） | `DeliveryRejected` 或单页异常捕获分支 |
| `run_end` | 更新 `live.run_status = status`（如 `"completed"`） | `run_pipeline` / `arun_pipeline` `finally` 块 |

---

## 四、本地剩余接线施工清单（供本地助手直接读取执行）

> **执行前提（遵守 `GEMINI.md`）**：动手修改下列任意已有文件前，必须先在本地完整读取对应源码上下文，核对真实函数签名、变量名与同步/异步双路径，禁止凭猜测改代码。

### 任务 1：`case_builder/cli.py` 注册 `ui` 子命令
1. 在 `build_parser()` 的 `subparsers` 帮助文案中补充 `ui`。
2. 参照 `learn_parser` 新增 `ui_parser`（复用 `sub_project_min`，支持 `--project`、`--output`）：
   - `--audit`（`default=None`，指定 `audit_report.json` 路径）
   - `--host`（`default="127.0.0.1"`）
   - `--port`（`type=int, default=8765`）
   - `--open`（`dest="open_browser", action="store_true", default=False`）
3. 在 `main()` 分发处（紧邻 `learn` 分支，早于 `_build_provider` 以保持 0-LLM 启动）调用 `from .viewer import serve_viewer`。
4. **单测补齐**：在 `case_builder/tests/test_viewer.py` 增加 CLI 参数解析测试（`build_parser().parse_args(["ui", "--project", ".", "--port", "9000", "--open"])`）。

### 任务 2：`case_builder/orchestrator.py` 接入 `RunEventSink`（同步 + 异步对称）
1. 导入 `contextvars` 与 `from .viewer import RunEventSink, bind_event_sink, emit_run_event`。
2. 在 `run_pipeline` 与 `arun_pipeline` 两个主入口（先本地核对二者的真实参数与异常收尾结构）：
   - 构造 `event_sink = RunEventSink(self.output_dir)`；
   - 使用 `with bind_event_sink(event_sink):` 包裹批跑过程；
   - 开始时发射 `emit_run_event("run_start", detail=f"entries={len(target_entries)}, mode={self.mode}, workers={workers}")`；
   - 在 `finally` 中发射 `emit_run_event("run_end", status="completed")`（异常退出时可标 `status="failed"`）。
3. **并发上下文透传（关键防坑）**：
   - `run_pipeline` 若使用 `ThreadPoolExecutor` 提交单页任务，**必须使用 `contextvars.copy_context().run(worker_fn, ...)`**，否则子线程中 `get_current_event_sink()` 为 `None`；
   - `arun_pipeline` 使用 `asyncio` 协程并发与 `asyncio.to_thread` 时自动继承 `contextvars`，但仍须在单测中验证异步路径事件落盘。
4. **单页生命周期埋点（确保 `entry` 与 `route` 对齐 `AssetRepository` 主键）**：
   - 核对本地 `entry` 对象实际字段（`entry.entry_title`、`entry.route_path`）以及 `AssetRepository` 落盘的 `asset.menu_path` / `asset.feature_name`；
   - 单页开始：`emit_run_event("entry_start", entry=entry.entry_title, route=entry.route_path, stage="PREPARE")`；
   - 通过并落盘后：`emit_run_event("entry_done", entry=asset.feature_name, route=asset.menu_path or entry.route_path, status="passed", detail=f"rules={len(asset.business_rules)}, cases={len(asset.test_cases)}")`；
   - `DeliveryRejected` / 异常分支：`emit_run_event("entry_failed", entry=entry.entry_title, route=entry.route_path, status="rejected", detail=str(exc))`。
5. **去重核查**：确认运行中发射的 `route` 与 `features/*.json` 落盘的 `menu_path` 一致，使 `_overlay_live_events` 在页面完成后原地合并同一行、不出现双行。

### 任务 3：`case_builder/agent/investigator.py` 补充阶段与门禁事件
1. 导入 `from ..viewer import emit_run_event`。
2. 先核对本地 `_run_investigation`、`_arun_investigation`、`build_gate_res`、`s2_gate` 的实际变量名，仅在关键节点各加 1 行轻量发射（不改控制流）：
   - 进入调查开始：`emit_run_event("stage", entry=..., route=route_path, stage="EXPLORE", turn=1)`；
   - 进入 Tier-2 语义核验前：`emit_run_event("stage", entry=asset.feature_name, route=asset.menu_path or route_path, stage="SEMANTIC", turn=loop_state.turn)`；
   - `build_gate_res` 判定完成：`emit_run_event("critic", entry=stage1_asset.feature_name, route=stage1_asset.menu_path or route_path, stage="SEMANTIC" if sem_res else "CRITIC", turn=loop_state.turn, status="passed" if rep.passed else "retry", detail="; ".join(rep.issues[:2]))`；
   - 投机 Stage 2 签名失效重跑处：`emit_run_event("stage", entry=asset.feature_name, route=asset.menu_path or route_path, stage="STAGE2", detail="stage1_asset_changed_rerun")`；
   - 若需要更细粒度的 `EXPLORE` → `SYNTHESIZE` / `PATCH` 切换，可检查 `case_builder/agent/loop.py` 的阶段切换点决定是否加 1 行 `emit_run_event("stage", ...)`（避免过度侵入）。

### 任务 4：守卫测试、端到端事件测试与文档同步
1. **源码净度守卫**：在 `case_builder/tests/test_portable_rules_and_spans.py` 的 `test_kernel_and_diagnostics_have_no_stack_hardcoding()` 中，将 `pkg_root / "viewer" / "events.py"` 与 `pkg_root / "viewer" / "server.py"` 加入 `guarded_files`，确保看板与事件层永远保持栈无关。
2. **接线集成单测**：在 `case_builder/tests/test_viewer.py` 补充：
   - CLI `ui` 子命令解析测试；
   - 使用 mock provider 跑一轮最小 `orchestrator.run_pipeline`（及 `arun_pipeline`），断言 `output_cases/run_events.jsonl` 包含 `run_start` → `entry_start` → `critic` → `entry_done` → `run_end`，且 `build_project_state()` 合并后模块数无重复行。
3. **可选小增强（按需）**：若在仅含 `all_test_cases.json`（无 `features/*.json`）的历史目录复盘时希望点击行也能打开抽屉详情，可在 `server.py` 或 `dashboard.html` 补充按 `key` 从 `all_test_cases.json` 提取单条资产的只读逻辑（保持零依赖、零副作用）。
4. **文档同步**：接线完成后更新 `README.md`（子命令清单与快速启动命令）及 `skills/code2req/SKILL.md`（如适用）。

---

## 五、本地验收门禁

完成全部接线后，按顺序执行以下 0-LLM 验收：

```bash
# 1. 全量单元测试（含 test_viewer.py 与源码净度守卫）
pytest -q

# 2. 4 套脱敏黄金基准集回归门禁
python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression

# 3. 本地实测看板（指向已有 RuoYi 或 WaLiAPI 产物目录）
python run_builder.py ui --project ~/benchmarks/wali-bench --output ~/benchmarks/wali-bench/out_wali_smoke --port 8765 --open
```

验收通过标准：
- `pytest -q` 全部通过（0 新增依赖、0 栈硬编码回流）；
- `golden_fixtures` 4/4 PASS；
- 打开本地看板地址（默认端口 `8765`）能正常查看 6 阶段状态、模块流水、单页抽屉（Critic `findings` / Tier-2 盲审 / SRS）、分阶段账单及 `learn_report.md`；
- 并发跑 `code2req all` 时，`run_events.jsonl` 正常追加，看板自动刷新“运行中”阶段且完成后不产生重复模块行。
