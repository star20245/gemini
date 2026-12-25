# `v3.1` 多数据集对比评测与防过拟合验证计划

> **适用分支与基线**：`architecture_refactor_step2`（基准提交 `fbe5feb`，包含 Step 2 M1–M6 四层正交重构、`verifier.py` 跨文件独立 `body_only` 修复、`include_flowchart: bool = False` 默认关闭）。  
> **工作目录**：`C:\Users\BW\.gemini\antigravity\worktrees\code_to_requirements\architecture_refactor_step2`  
> **核心目标**：在 4 种异构真实技术栈（JavaFX/Java、Vue2/SpringBoot、Tauri+React/Rust、Go/Vue3 盲测集）上完成端到端实证评测，量化对比 `v3.1` 相对 `v3.0` 基线的质量与成本变化，并检验零项目过拟合。

---

## 一、前置约束与执行原则

执行本计划的新会话必须严格遵守根目录 [GEMINI.md](../GEMINI.md) 原则：

1. **隔离输出，禁止覆盖历史基线**：所有本次实测输出统一写入 `E:\project\code_to_requirements\bench_v31_<dataset>`，绝不覆盖 `output_yjbid_manifest_all7`、`docs/benchmarks/*` 等历史基线目录。
2. **如实记录环境差异**：对比耗时与 Token 时，必须同时核对并标注 `reasoning_tokens`（思考模式开/关）与 `cached_tokens` 差异，禁止拿模型端参数变化冒充架构加速收益。
3. **遇失败先查源码真源再归因**：若出现 `drafts/` 驳回或指标退化，必须拆开 `drafts/*.json` 的 `critic_history` 并核对目标项目真实源码，严格区分「确定性代码/切片缺陷」「裁判标尺偏差」与「模型偶发波动」；若发现真实确定性缺陷，先停下汇报并提出修复方案，禁止靠改 Prompt 或放宽门禁粉饰通过率。
4. **拒绝只看账面指标**：每套数据集跑完后，必须人工/代理**随机抽读至少 1 份生成的 `features/*.md`**，逐段核对子用例、按钮清单、规则锚点与用例质量。

### 环境核对命令
```powershell
# 确认分支、工作区洁净度与 LLM 环境变量（勿打印 API Key 明文）
git status --short; git rev-parse --short HEAD
foreach ($k in @("CODEGRAPH_LLM_BASE_URL","CODEGRAPH_LLM_MODEL")) {
  Write-Host "$k = $([Environment]::GetEnvironmentVariable($k))"
}
```

---

## 二、总进度跟踪表（Progress Tracker）

| 阶段 | 数据集 / 范围 | 技术栈与适配器 | 状态 | 输出目录 | 结论 |
| :---: | :--- | :--- | :---: | :--- | :--- |
| **T0** | 单元测试 + 6 黄金基准 + 4 实仓 `audit` | 全栈 0-Token 静态守恒 | `[ ]` | `bench_v31_audit/` | — |
| **T1A** | `E:\project\qh-wz-yjbid`（全量 7 页） | JavaFX + Java (`Manifest`) | `[ ]` | `bench_v31_yjbid_all7/` | — |
| **T1B** | `E:\project\ruoyi` + `ruoyi-ui`（抽样 6 页） | Vue 2 + Spring Boot / MyBatis (`Vue`) | `[ ]` | `bench_v31_ruoyi_6p/` | — |
| **T1C** | `E:\project\WaLiAPI`（`--limit 5`） | Tauri + React + Rust IPC (`Generic`) | `[ ]` | `bench_v31_wali_5p/` | — |
| **T2** | `E:\project\WeKnora`（`--limit 3`，Holdout） | Go + Vue 3 / TS（零配置盲测） | `[ ]` | `bench_v31_weknora_3p/` | — |
| **T3** | 全量对照表 + 正文抽读验收 + 归档 | 跨版本对比与防过拟合结论 | `[ ]` | 更新本文档第六节 | — |

---

## 三、统一硬验收门禁（Hard Gates）

| # | 验收维度 | 硬门禁标准 |
| :---: | :--- | :--- |
| 1 | **静态守恒回归（T0）** | `pytest -q` 全绿；6/6 `golden_fixtures` PASS；实仓 `audit --baseline ... --fail-on-regression` 返回码 `0`（无路由/抽表/按钮/Controller 留存率退化）。 |
| 2 | **端到端交付通过率** | `failed == 0` 且 `drafts/` 残留为 `0`（如遇偶发模型失误需先核对 `critic_history` 并单记一次 `--resume` 闭环）。 |
| 3 | **语义盲审质量** | `semantic_incomplete_pages == 0`，规则级 `semantic_verified_ratio >= 95%`，零增量/多批 `SRS_BODY` 误杀。 |
| 4 | **规则与按钮覆盖** | Stage 2 `test_case_rule_coverage >= 90%`，`MISSING_UI_BUTTON == 0`。 |
| 5 | **输出稳定性** | `length_truncations == 0`，`json_repairs == 0`。 |
| 6 | **快路径与关闭流程图收益** | 常规页走 `stage1_mode == "single"` 且 Stage 2 命中 `cached_tokens`；默认 `include_flowchart=False` 下 `features/*.md` 含 `0` 个 ` ```mermaid ` 块，且 `qh-wz-yjbid` 输出 Token 较开启流程图版（`output_step2_verify_yjbid_all7`，`187,567` completion tokens）明显下降。 |
| 7 | **正文抽读验收** | 每套数据集至少抽读 1 份 `features/*.md`，确认无编造字段/按钮、无规则与正文自相矛盾、用例无注水重复。 |

---

## 四、分阶段执行清单与命令

### 阶段 T0：0-Token 确定性静态守恒门禁（预计 `< 30s`，0 Token）

- [ ] **T0.1** 全量单元测试与 6 套黄金基准：
  ```powershell
  pytest -q
  python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression
  ```
- [ ] **T0.2** 4 个实仓离线体检与基线对比（输出报告至 `E:\project\code_to_requirements\bench_v31_audit\`）：
  ```powershell
  $out = "E:\project\code_to_requirements\bench_v31_audit"
  New-Item -ItemType Directory -Force -Path $out | Out-Null

  # 1. RuoYi (Vue 适配器 vs 基线 docs/benchmarks/ruoyi/audit_vue.json)
  python run_builder.py audit --project E:\project\ruoyi --client-dir E:\project\ruoyi-ui --framework vue `
    --baseline docs/benchmarks/ruoyi/audit_vue.json --output "$out\audit_ruoyi_vue.json" --fail-on-regression

  # 2. RuoYi (Generic 适配器 vs 基线 docs/benchmarks/ruoyi/audit_generic.json)
  python run_builder.py audit --project E:\project\ruoyi --client-dir E:\project\ruoyi-ui --framework generic `
    --baseline docs/benchmarks/ruoyi/audit_generic.json --output "$out\audit_ruoyi_generic.json" --fail-on-regression

  # 3. WaLiAPI (Tauri+React+Rust vs 基线 docs/benchmarks/wali/audit_wali.json)
  python run_builder.py audit --project E:\project\WaLiAPI --client-dir . --framework generic `
    --baseline docs/benchmarks/wali/audit_wali.json --output "$out\audit_wali.json" --fail-on-regression

  # 4. qh-wz-yjbid (JavaFX Manifest 零漂移校验)
  python run_builder.py audit --project E:\project\qh-wz-yjbid `
    --output "$out\audit_yjbid.json" --fail-on-regression

  # 5. WeKnora (Go + Vue3 Holdout 盲测体检，观察开箱扫描与跨层命中，不强制 --fail-on-regression)
  python run_builder.py audit --project E:\project\WeKnora --client-dir frontend `
    --output "$out\audit_weknora.json"
  ```

---

### 阶段 T1A：`E:\project\qh-wz-yjbid`（JavaFX + Java · `Manifest` · 全量 7 页）

**验证重点**：重页并行分治（`项目管理`/`下载管理`/`账号管理`）、`verifier.py` 跨文件独立 `body_only` 修复后的一次性通过率、以及 `include_flowchart=False` 默认关闭对输出 Token 与耗时的真实节省。  
**对比基线**：
- v3.0 基线：`E:\project\code_to_requirements\output_yjbid_manifest_all7\run_summary.json`（7/7，385.09s，2,009,365 total / 328,179 completion，开思考模式）
- v3.1 开启流程图版：`E:\project\code_to_requirements\output_step2_verify_yjbid_all7\run_summary.json`（首跑 6/7 + resume 7/7，178.06s，1,897,786 total / 187,567 completion，关思考模式）

- [ ] **T1A.1** 执行全量 7 页构建（默认关闭流程图）：
  ```powershell
  python run_builder.py all --project E:\project\qh-wz-yjbid `
    --output E:\project\code_to_requirements\bench_v31_yjbid_all7 `
    --workers 3 --mode full --no-auto-index
  ```
- [ ] **T1A.2** 核对 `run_summary.json`、`drafts/` 数量、所有 `features/*.md` 中 ` ```mermaid ` 计数应为 `0`，并抽读 1 份重页（建议 `账号管理.md` 或 `项目管理.md`）。

---

### 阶段 T1B：`E:\project\ruoyi` + `E:\project\ruoyi-ui`（Vue 2 + Spring Boot / MyBatis · 抽样 6 页）

**验证重点**：`VueAdapter` + 抽离为 SPI 后的 `JavaOrmSchemaExtractor`（MyBatis XML / `@Table` 抽表）+ 常规页 `U=1` KV-Cache 快路径零退化。  
**对比基线**：`docs/benchmarks/ruoyi/exp1a_vue_run_summary.json` 与 `docs/benchmarks/ruoyi/exp3b_rules_run_summary.json`。

- [ ] **T1B.1** 先 `scan` 确认准确入口路径与标题：
  ```powershell
  python run_builder.py scan --project E:\project\ruoyi --client-dir E:\project\ruoyi-ui --framework vue
  ```
- [ ] **T1B.2** 抽取 6 个核心业务管理页运行构建（按 `scan` 输出确认关键字，若标题有差异以 `scan` 为准）：
  ```powershell
  python run_builder.py all --project E:\project\ruoyi --client-dir E:\project\ruoyi-ui --framework vue `
    --include "system/user,system/role,system/menu,system/dept,system/post,system/config" `
    --output E:\project\code_to_requirements\bench_v31_ruoyi_6p `
    --workers 3 --mode full --no-auto-index
  ```
- [ ] **T1B.3** 核对 `run_summary.json`、检查 `features/*.json` 中 `table_schemas` 物理表提取完整度与 `stage2` KV-Cache 命中，抽读 1 份 `features/*.md`（建议 `user` 或 `role`）。

---

### 阶段 T1C：`E:\project\WaLiAPI`（Tauri + React + Rust IPC · `Generic` · `--limit 5`）

**验证重点**：**核心防 Java/Vue 过拟合样本**——验证非 Java 后端（Rust）、非 Vue 前端（React/TSX）、CodeGraph `client→server` IPC 跨层边、`GraphStore` 零 ORM 硬编码后的真实端到端质量。  
**对比基线**：`docs/benchmarks/wali/exp4_wali_smoke_run_summary.json`。

- [ ] **T1C.1** 先 `scan` 确认入口列表：
  ```powershell
  python run_builder.py scan --project E:\project\WaLiAPI --client-dir . --framework generic
  ```
- [ ] **T1C.2** 运行前 5 个入口端到端构建：
  ```powershell
  python run_builder.py all --project E:\project\WaLiAPI --client-dir . --framework generic `
    --limit 5 --output E:\project\code_to_requirements\bench_v31_wali_5p `
    --workers 3 --mode full --no-auto-index
  ```
- [ ] **T1C.3** 核对 `run_summary.json`、`drafts/` 数量与 Rust IPC 调用链锚点命中率，抽读 1 份 `features/*.md`。

---

### 阶段 T2：`E:\project\WeKnora`（Go + Vue 3 / TS · Holdout 防过拟合盲测 · `--limit 3`）

**验证重点**：开发期从未调优过、无 `.casebuilder.yml` 且无 `.casebuilder/entries.json` 的独立开源 Go + Vue3 全栈项目，验证开箱泛化能力（检验是否存在隐性过拟合）。

- [ ] **T2.1** 先 `scan` 观察自动探测适配器与入口列表：
  ```powershell
  python run_builder.py scan --project E:\project\WeKnora --client-dir frontend
  ```
- [ ] **T2.2** 抽取 3 个业务页面运行构建：
  ```powershell
  python run_builder.py all --project E:\project\WeKnora --client-dir frontend `
    --limit 3 --output E:\project\code_to_requirements\bench_v31_weknora_3p `
    --workers 3 --mode full --no-auto-index
  ```
- [ ] **T2.3** 记录零配置下的通过率、锚点/语义实证率与遇到的任何真实通用盲区，抽读 1 份 `features/*.md`。

---

### 阶段 T3：汇总对比报告与文档归档

- [ ] **T3.1** 将 T0–T2 的全部实测数据回填至下方第六节「实测结果登记表」。
- [ ] **T3.2** 给出清晰结论：哪些维度优于基线、哪些维度存在退化或新发现的通用盲区、是否达到合并主干条件。
- [ ] **T3.3** 提交更新后的本文档（仅提交文档，不把 `bench_v31_*` 临时产物提交进仓库）。

---

## 五、新对话无缝接续提示词（直接复制使用）

在新对话中直接发送下面这段话即可自动接力执行：

> 请阅读 `docs/07-v31-benchmark-verification-plan.md` 和根目录 `GEMINI.md`，在当前工作树按顺序执行进度表中未勾选的评测阶段（先跑 **T0** 0-Token 静态守恒门禁确认全绿，再依次执行 **T1A → T1B → T1C → T2 → T3**）。每套数据集均输出到隔离目录 `E:\project\code_to_requirements\bench_v31_*`，跑完后核对硬门禁、每套抽读至少 1 份 `features/*.md` 正文、如实记录 `reasoning_tokens` / `cached_tokens` 差异；如遇失败先查 `drafts/*.json` 的 `critic_history` 与目标项目源码定位真根因再汇报。全部完成后把对比数据回填到 `docs/07-v31-benchmark-verification-plan.md` 并给出汇总结论。

---

## 六、实测结果登记表（Execution & Comparison Log）

### 6.1 阶段 T0 离线体检基线对比

| 项目 / 适配器 | 对比基线 | 退出码 | 路由命中 | 物理表数 | 活跃按钮 | Controller 留存率 | 结论 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `golden_fixtures` (6 套) | 内置 baseline | — | — | — | — | — | 待测 |
| `ruoyi` (`vue`) | `audit_vue.json` | — | — | — | — | — | 待测 |
| `ruoyi` (`generic`) | `audit_generic.json` | — | — | — | — | — | 待测 |
| `WaLiAPI` (`generic`) | `audit_wali.json` | — | — | — | — | — | 待测 |
| `qh-wz-yjbid` (`manifest`) | 0-drift gate | — | — | — | — | — | 待测 |
| `WeKnora` (Holdout) | 无基线 | — | — | — | — | — | 待测 |

### 6.2 阶段 T1–T2 端到端 LLM 实测对比

| 数据集 | 页数 (PASS/FAIL) | 耗时 (s) | 总 Token / 输出 Token | `cached` / `reasoning` | 截断 / JSON 修补 | 语义实证率 (`incomplete`) | 用例规则覆盖率 | 抽读正文结论 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **T1A: `qh-wz-yjbid`** | — | — | — | — | — | — | — | 待测 |
| **T1B: `ruoyi` (6 页)** | — | — | — | — | — | — | — | 待测 |
| **T1C: `WaLiAPI` (5 页)** | — | — | — | — | — | — | — | 待测 |
| **T2: `WeKnora` (3 页)** | — | — | — | — | — | — | — | 待测 |
