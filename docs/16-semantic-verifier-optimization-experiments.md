# Tier-2 语义盲审（SEMANTIC）耗时与成本优化：单变量实证与 `git worktree` 执行手册

> **文档状态**：可执行实验设计稿（按 `git worktree` 隔离执行，顺序 P1 → P2 → P3，未达门禁即删 worktree 止损归零）  
> **设计日期**：2026-12-07（2026-12-08 补充 P1 动态输出余量及 P2/P3 实操细节与探针脚本）  
> **相关文档**：[Exp 6/7 跨代全量基准对照](benchmarks/enterprise_kb/exp6_full62_three_gen_comparison.md) | [Exp 7 原始汇总数据](benchmarks/enterprise_kb/exp7_enterprise_kb_full62_run_summary.json) | [通用内核边界归位与重构设计](15-core-boundary-realignment-and-refactor-assessment.md) | [设计与修改原则](../GEMINI.md)

---

## 一、背景与实证基线（Exp 7 瓶颈画像）

在完成核心边界归位与同步单轨收敛后，[Exp 7 企业知识库全量 62 页复跑](benchmarks/enterprise_kb/exp7_enterprise_kb_full62_run_summary.json)（`workers=4`，含 `codegraph init`）已将端到端墙钟耗时从 Exp 6 的 `2,147.2s` 压降至 `1,681.6s`（**-21.7%**），总 Token 从 `9.79M` 降至 `9.10M`（**-7.0%**），Critic 首过率升至 `74.2%`（46/62）。

但从 `llm_stage_breakdown` 来看，**Tier-2 语义盲审（`SEMANTIC`）已成为全链路绝对第一大耗时与调用数瓶颈**：

| 指标 | Exp 7 全量 62 页（`SEMANTIC` 阶段） | 占全链路比例 / 关键诊断 |
| :--- | :---: | :--- |
| **模型调用数** | **458 次** | 占总调用（723 次）的 **63.3%**，平均 **7.4 批/页** |
| **累计耗时（多线程累加）** | **5,031.6s** | 远超 `SYNTHESIZE`（3,243.8s）与 `STAGE2`（1,764.3s） |
| **Prompt Tokens / 缓存命中** | `1,390,851` / `38,400` | KV-Cache 命中率仅 **2.76%**（对比 `EXPLORE` 为 47.2%） |
| **Completion / Reasoning Tokens** | `567,171` / **`373,179`** | 推理 Token 占盲审总输出的 **65.8%** |
| **长尾单页表现** | `问答助手 (/chat/:id)` 仅 2 步耗时 `167.1s` | 瓶颈不在多轮探索，而在单页多微批排队与深度推理 |
| **真矛盾门禁基线** | 1 页拦截（`我发起表单流程 BR_011`） | 61 页成功资产 `CONTRADICTED = 0`，规则实证率 `94.0%` |

结合 `case_builder/agent/semantic_verifier.py` 现状（`RULE_BATCH_SIZE = 3`、`MICRO_BATCH_MAX_TOKENS = 8192`、`MAX_PARALLEL_BATCHES = 5`，`strict` 模式全量开启默认深度推理），以及对主流开源 Coding Agent / 代码评审工具工程实践的横向调研，锁定三大根因与对应开源参照：

1. **固定小微批导致并发排队与前缀重复**：对标 `The-PR-Agent/pr-agent` 的 `AttemptTokenBudget` 与 `pr_processing.py`（先算含推理预留的预算、能单次装箱绝不硬拆碎）。
2. **评审角色全量无差别深度推理**：对标 `openai/codex` Guardian Reviewer 的 `preferred_reasoning_effort` 角色解耦与 `anomalyco/opencode` 的高低档位分层思路。
3. **零历史微批间缺乏前缀共享与缓存亲和**：对标 `openai/codex` 的 `PromptCacheKey` + `prepare_review_prewarm`、`anomalyco/opencode` 的 `promptCacheKey` / `acceptsAffinity`，以及 `cline/cline` 的 `cache_control: {"type": "ephemeral"}` 多网关兼容写法。

---

## 二、实验纪律：`git worktree` 物理隔离与硬门禁

严格遵循 [GEMINI.md](../GEMINI.md) **原则 4（全局端到端净收益）** 与 **原则 5（先单变量最小实证，未达门禁即止损归零）**。

### 2.1 为什么用 `git worktree` 而不是临时环境变量开关

* **主分支零侵入**：不向生产代码（`semantic_verifier.py` / `provider.py`）塞入临时环境变量开关或实验兼容分支；
* **单变量 diff 清晰可审计**：每个变体独占一个独立目录与临时分支，改动精确到几十行，绝不交叉污染；
* **一键晋级或零残留止损**：达标变体经 `pytest -q` 验证后合入 `main` 作为下一优先级的新基线；未达标变体直接 `git worktree remove` + `git branch -D` 彻底归零。

### 2.2 执行优先级（严格串行）

1. **P1 · 实验 1（预算驱动动态装箱 / 放宽微批粒度 + 按批动态输出余量）** —— 改动最小、风险最低，先压减 458 次碎片调用与并发排队；
2. **P2 · 实验 3（评审推理档位独立化 / 两级级联盲审）** —— 在 P1 收敛后的 `main` 基线上，直击 `373k` 推理 Token；
3. **P3 · 实验 2（页内稳定前缀与网关缓存亲和）** —— 在 P1/P2 收敛后的 `main` 基线上，先跑 0 侵入网关探针，再决定是否实施前缀共享与缓存键。

### 2.3 固定隔离样本集（6 页核心集，可追加 1–2 个常规页）

所有对照组必须使用**完全一致的目标仓、模型、网关、`workers=4`、以及固定路由子集**，并显式关闭自动重索引与外部记忆/规则干扰（`--no-auto-index --no-user-rules --no-memory`，前提是目标仓 `.codegraph/codegraph.db` 已存在）：

```bash
export TARGET_PROJECT="/path/to/enterprise-kb"
export EXP_OUT_ROOT="/tmp/code2req_semantic_exp"
export EXP_INCLUDE="/security/flowable/bwActFormLaunch/,/EntKnowledgeBase/KnowledgeBaseModule/System/LogAudit/logIndex/,/EntKnowledgeBase/KnowledgeBaseModule/Main/libFile/,/EntKnowledgeBase/KnowledgeBaseModule/QAAssistant/assistantDetail/,/EntKnowledgeBase/KnowledgeBaseModule/Main/libSlice/,/chat/:id"
```

| 样本类型 | 路由（精确命中，避免标题模糊多匹配） | 核心验证目的 |
| :--- | :--- | :--- |
| **真矛盾回归哨兵（必选）** | `/security/flowable/bwActFormLaunch/` | 验证 `BR_011` 边界逻辑冲突仍被 **100% 拦出**（核心红线） |
| **高耗时多规则长尾页** | `/EntKnowledgeBase/KnowledgeBaseModule/System/LogAudit/logIndex/`<br>`/EntKnowledgeBase/KnowledgeBaseModule/Main/libFile/` | 观测大页面装箱、截断率与尾延迟改善 |
| **少步高耗时密集页** | `/chat/:id`（2 步 167.1s）<br>`/EntKnowledgeBase/KnowledgeBaseModule/Main/libSlice/`（3 步 168.6s） | 剥离探索干扰，纯粹观测 `SYNTHESIZE + SEMANTIC` 收益 |
| **多轮 PATCH 修通页** | `/EntKnowledgeBase/KnowledgeBaseModule/QAAssistant/assistantDetail/`（6 步 193.2s） | 验证多轮修正、增量复用与重验稳定性 |

*(可选：通过 `python run_builder.py scan --project "$TARGET_PROJECT"` 再挑 1–2 个 Exp 7 首过常规页路由追加进 `EXP_INCLUDE`，验证 80% 主路径零退化。)*

### 2.4 统一硬门禁与止损规则

任一实验变体合入 `main` 前必须**全部满足**以下 4 条硬门禁；任一不达标即直接否决并删除对应 worktree：

1. **真矛盾召回红线（零漏拦）**：哨兵页 `/security/flowable/bwActFormLaunch/` 的 `BR_011` 必须继续被准确判为 `CONTRADICTED` 并拦截（或在同批次内被精准指出并修通，禁止静默放水）；
2. **裁判诚实性与零误杀**：通过页面保持 `CONTRADICTED = 0`，缺失证伪继续诚实判 `UNVERIFIABLE`；
3. **稳定性不退化**：`length_truncations`、`retries`、`json_repairs` 及局部降级数不显著恶化；
4. **端到端净收益为正**：隔离样本**墙钟耗时**降幅 `>= 10%`（或 `SEMANTIC` 阶段累计耗时降幅 `>= 20%`），且总 Token 无明显反增、单测 `pytest -q` 全绿。

---

## 三、本地 `git worktree` 标准操作流（Base 基线先行）

在仓库根目录执行（假设当前位于最新 `main` 且工作区干净）：

```bash
# 0. 确保 main 最新
git checkout main && git pull --ff-only

# 1. 先在 main 上跑出隔离样本的纯净 Base 基线（作为 P1 对照锚点）
mkdir -p "$EXP_OUT_ROOT"
python run_builder.py all \
  --project "$TARGET_PROJECT" \
  --output "$EXP_OUT_ROOT/base" \
  --workers 4 --no-auto-index --no-user-rules --no-memory \
  --include "$EXP_INCLUDE"
```

后续每个实验变体均按统一模板拉起独立 worktree：

```bash
# 创建隔离 worktree（位于仓库同级目录，避免污染当前仓库）
git worktree add -b exp/<variant> "../gemini-wt-<variant>" main
cd "../gemini-wt-<variant>"

# ... 按第四节对应规格修改代码并先跑本地单测 ...
pytest -q

# 运行完全相同的隔离样本命令（注意切换独立 --output 目录）
python run_builder.py all \
  --project "$TARGET_PROJECT" \
  --output "$EXP_OUT_ROOT/<variant>" \
  --workers 4 --no-auto-index --no-user-rules --no-memory \
  --include "$EXP_INCLUDE"
```

实验裁决与清理：

```bash
# 情况 A：达标晋级 → 回到主仓库合入并清理 worktree（成为下一优先级的新基线）
cd /path/to/gemini
git merge --no-ff exp/<variant>   # 或先在 worktree 提交后 cherry-pick
git worktree remove "../gemini-wt-<variant>"
git branch -d exp/<variant>

# 情况 B：未达门禁止损归零 → 直接彻底销毁 worktree 与实验分支
cd /path/to/gemini
git worktree remove --force "../gemini-wt-<variant>"
git branch -D exp/<variant>
```

---

## 四、P1 / P2 / P3 逐项代码实现规格（本地可直接按此实施）

### P1 · 实验 1：预算驱动动态装箱，放宽微批粒度 + 按批动态输出余量

* **开源对标**：`The-PR-Agent/pr-agent`（`AttemptTokenBudget` + `pr_processing.py` 预算优先装箱、预留输出/推理空间）。
* **核心假设**：在 `workers=4`、`CODEGRAPH_LLM_MAX_CONCURRENCY=8` 下，每页仅分到 ~2 个并发槽；固定 `RULE_BATCH_SIZE=3` 将 ~17 条规则/页硬切成 6–7 批，产生严重串行排队与系统提示词重复开销；同时微批固定 `MICRO_BATCH_MAX_TOKENS=8192` 在规则增多时易触发假性截断并引发二分拆批重试。由于 `_execute_task_isolated_sync` 已有**失败/截断自动二分拆批重试**兜底，应放宽初始装箱上限，并按本批规则规模动态计算输出余量（设地板与天花板）。
* **改动范围（唯一文件）**：`case_builder/agent/semantic_verifier.py`（及对应单测 `case_builder/tests/test_perf_optimizations.py`）。
* **严格不变项**：不修改 `SEMANTIC_VERIFIER_SYSTEM_PROMPT`、`reasoning_effort`、`temperature`、增量复用逻辑与二分重试逻辑。

#### 按批动态算 `max_tokens` 的统一规格（`p1a` 与 `p1b` 共用）
* 固定小微批基准线设为 `DEFAULT_MICRO_BATCH_SIZE = 3`（**严禁**写成 `cls.RULE_BATCH_SIZE`，否则把 `RULE_BATCH_SIZE` 改成 `8` 后会连带把 `8` 条规则压回 `8192`）；
* 规则数 `<= 3` 时沿用 `cls.MICRO_BATCH_MAX_TOKENS`（`8192`）；规则数 `> 3` 时按本批规则数线性预留输出余量，并在 `[8192, 16384]` 区间内夹紧（例如 `min(16384, max(cls.MICRO_BATCH_MAX_TOKENS, len(rule_items) * 2048))`）；当二分拆回 `<= 3` 条时自动回到 `8192`。

#### 变体 `exp/p1a-batch8`（定长放大对照）
1. 将类常量 `RULE_BATCH_SIZE` 从 `3` 改为 `8`（保留 `DEFAULT_MICRO_BATCH_SIZE = 3` 作为输出余量基准）。
2. 在 `_run_single_sync()` / `_execute_task_isolated_sync()` 中按上述动态 `max_tokens` 公式计算输出上限（不再简单按 `is_micro` 写死 `8192`）。
3. 跑 `pytest -q`（若 `test_perf_optimizations.py` 中旧用例硬断言了 `3` 条一拆，先在实验分支中记录该断言差异，晋级时同步调整测试入参条数或预期批次数）。

#### 变体 `exp/p1b-budget12k`（双阈值预算动态装箱对照）
1. 在 `SemanticEvidenceVerifier` 中设定：
   * `RULE_BATCH_SIZE = 10`（单批最大规则条数上限）；
   * `RULE_BATCH_CHAR_BUDGET = 12000`（单批规则序列化的近似字符预算上限）；
   * `DEFAULT_MICRO_BATCH_SIZE = 3`（输出余量基准线）。
2. 新增辅助方法 `_chunk_rule_items(cls, delta_items: List[RuleEvidenceItem]) -> List[List[RuleEvidenceItem]]`：
   * 按现有 `_serialize_task_payload` 的单条规则结构精确计算每条 `RuleEvidenceItem` 的 JSON 字符数；
   * 顺序贪心装箱：若当前桶非空且（`len(cur) >= cls.RULE_BATCH_SIZE` 或 `cur_chars + item_chars > cls.RULE_BATCH_CHAR_BUDGET`），则封桶新开一桶；
   * 单条规则自身超过预算时允许独占 1 桶，防止死循环。
3. 在 `_build_verification_tasks()` 中用 `chunks = cls._chunk_rule_items(delta_items)` 替换原先按 `cls.RULE_BATCH_SIZE` 的定长切片与单批判断（`if len(chunks) == 1:` 走单批快路径）。
4. 按上述动态 `max_tokens` 公式计算输出上限，并同步观测 `include_body`（首/合批附带 `srs_claims`）同批合并时是否触发拆批或 `SEMANTIC_BODY_CHECK_SKIPPED`。

#### 拉起与运行命令
```bash
git worktree add -b exp/p1a-batch8 ../gemini-wt-p1a main
git worktree add -b exp/p1b-budget12k ../gemini-wt-p1b main
# 分别在两个 worktree 实现上述规格后，执行第三节中的隔离样本命令，输出至 $EXP_OUT_ROOT/p1a 与 $EXP_OUT_ROOT/p1b
```

---

### P2 · 实验 3：评审推理档位独立化与两级级联盲审

> **前置条件**：必须先完成 P1 裁决（晋级合入 `main` 或止损丢弃），从最新 `main` 拉出 P2 worktree；**绝不与 P1 混测**。

* **开源对标**：`openai/codex` Guardian Reviewer（`preferred_reasoning_effort` 评审角色推理档位解耦）；`anomalyco/opencode` 分层推理控制。
* **核心假设**：Exp 7 中 `SEMANTIC` 消耗 `373k` 推理 Token（占盲审总输出 65.8%），但 94% 规则为明确 `SUPPORTED`，全量无上限深度推理是尾延迟主因。
* **改动范围**：仅 `case_builder/agent/semantic_verifier.py`（先核对 `case_builder/model/provider.py` 确认网关/Provider 实际支持的 `reasoning_effort` 传参方式与合法枚举值，避免传参被静默忽略或报错）。

#### 变体 `exp/p2a-effort-low`（单级受控推理档位）
1. 在 `_run_single_sync()` 中，将 `strict` 模式的 `reasoning_effort` 从 `None`（默认深度思考）改为明确受控档位（优先测试 `"low"`；若网关仅支持开关型或特定取值则按 Provider 实际支持档位设低档）。
2. **分步验证，勿一次性混改**：
   * 第一次跑只改 `reasoning_effort` 低档，观察 `SEMANTIC` 推理 Token、累计耗时、墙钟耗时及 `BR_011` 哨兵表现；
   * 若单调低档仍偏慢或有余量，再另起对照测“对 `SUPPORTED` 规则约束精简输出、仅对 `CONTRADICTED` / `UNVERIFIABLE` 展开完整子句差异”。

#### 变体 `exp/p2b-cascade`（两级级联盲审：快筛 + 异常项深度复审）
1. **Pass 1（快筛）**：在 `verify()` 中保持既有分批与并发结构，先用最低/无推理档位（如网关支持的 `"none"` / `"minimal"` / `"low"`）执行一轮盲审，得到初筛 `verdicts_pass1`。
2. **筛选升级集**：提取初筛结果为 `CONTRADICTED`、`UNVERIFIABLE` 或被跳过/漏判的 `rule_id` 子集 `escalate_items`（预期仅占 6%–15%）。
3. **Pass 2（深度复核）**：若 `escalate_items` 非空，仅对这部分规则用 `reasoning_effort=None`（`strict` 深度推理）重审一次，并用 Pass 2 裁决覆盖对应规则的 Pass 1 裁决；若为空则直接结束。
4. **双维度账本对比与假阴性高压校验**：
   * **防“省了推理 Token、没省墙钟”**：即使单条规则升级率仅 ~6%–15%，只要页面里出现 `UNVERIFIABLE`（Exp 7 涉及 38/62 页），按页聚合后仍可能触发 Pass 2 的额外串行 RTT。跑完后务必把 `p2a`（单轮降档）与 `p2b`（两级级联）并列对比总墙钟耗时；
   * **零假阴性红线**：除 6 页隔离样本集外，若 `p2a` 或 `p2b` 初测达标，**必须额外抽测历史真矛盾样本页**，确认“低思考快筛”不存在将真矛盾直接误判为 `SUPPORTED` 的假阴性漏拦；出现任意 1 条真矛盾漏拦即直接止损归零。

#### 拉起命令
```bash
git worktree add -b exp/p2a-effort-low ../gemini-wt-p2a main
git worktree add -b exp/p2b-cascade ../gemini-wt-p2b main
```

---

### P3 · 实验 2：页内稳定前缀结构与网关缓存亲和

> **前置条件**：在 P1、P2 全部收口后的最新 `main` 上执行。先看 P1 之后单页平均批次数和 `PATCH` 重验占比——若绝大多数页面已降为 1 批/页且多批/跨轮重验很少，同页微批缓存的边际收益会明显变小，需结合探针结果审慎判断是否值得引入复杂度。

* **开源对标**：`openai/codex`（`PromptCacheKey` + `prepare_review_prewarm`）、`anomalyco/opencode`（`acceptsAffinity` + `promptCacheKey`）、`cline/cline`（multipart `cache_control: {"type": "ephemeral"}`）。

#### 第一步：0 侵入网关缓存探针（不改仓库代码，先验真）
在本地终端运行一段最小探针脚本（读取环境变量 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`），向目标网关连续发送相同长前缀（约 `2500` tokens）请求，分别测试：
1. **默认裸请求**：两次请求的 `usage.prompt_tokens_details.cached_tokens`（或 `cache_read_input_tokens`）是否 `> 0`；
2. **附带 `prompt_cache_key`**：传 `"prompt_cache_key": "probe-sem-001"` 是否被网关接受（不报 HTTP 400）且显著提高缓存命中；
3. **附带 `cache_control`**：multipart content 块带 `{"type": "text", "text": "...", "cache_control": {"type": "ephemeral"}}` 是否生效；
4. **并发齐发（3 路并发）**：同时并发发 3 个相同前缀请求，观察后 2 个是否因冷启动竞态（Thundering Herd）出现 `0` 命中。

> **提前止损点**：若网关对以上所有方式均不支持（返回 400 或缓存命中始终为 0），直接记录探针结论并终止 P3，无需建 worktree 改代码。

#### 第二步：变体 `exp/p3-cache-affinity`（仅当探针证实有效时实施）
1. **改动文件**：`case_builder/model/provider.py`、`case_builder/agent/semantic_verifier.py`。
2. **Provider 透传**：在 `IModelProvider.chat_turn()` 与 `UniversalOpenAICompatibleProvider._build_payload()` 增加可选参数 `prompt_cache_key: Optional[str] = None`（仅非空且探针证实网关支持时写入 payload）。
3. **页内静态前缀稳定化**：在 `SemanticEvidenceVerifier` 中，将同页多批共享的静态内容（`system_prompt` + `judge_rules_prompt` + 按路径与行号确定性排序的页级共享上下文摘要）固定置顶，把差异化的待审规则数组放在 user message 末尾，并为同页所有批次及跨轮 `PATCH` 复验绑定统一的页级 key（如 `f"sem:{sha256(route_path or component_path)[:16]}"`）。
4. **反面代价核对**：核算开启后总 `prompt_tokens` 是否因共享前缀复制而净膨胀、总 `cached_tokens` 减免是否净覆盖膨胀、以及端到端墙钟耗时是否真的下降。

```bash
git worktree add -b exp/p3-cache-affinity ../gemini-wt-p3 main
```

---

## 五、本地一键汇总对照脚本

每跑完一组隔离实验，可直接运行以下脚本自动提取各目录的 `run_summary.json` 并打印 Markdown 对照行，零手工算错地回填第六节表格：

```bash
python - <<'PY'
import json, pathlib

root = pathlib.Path("/tmp/code2req_semantic_exp")
variants = ["base", "p1a", "p1b", "p2a", "p2b", "p3"]

print("| 变体 | 成功/总数 | 墙钟(s) | 总调用 | 总Token(M) | SEMANTIC调用 | SEMANTIC累计(s) | SEMANTIC推理Tok | SEMANTIC缓存率 | 截断/重试 | 拦截页 |")
print("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |")

for v in variants:
    fp = root / v / "run_summary.json"
    if not fp.is_file():
        continue
    d = json.loads(fp.read_text(encoding="utf-8"))
    ent = d.get("entries", {})
    usg = d.get("usage", {})
    sem = (d.get("llm_stage_breakdown") or {}).get("SEMANTIC", {})
    sem_pt = sem.get("prompt_tokens", 0) or 0
    sem_ct = sem.get("cached_tokens", 0) or 0
    cache_pct = f"{(sem_ct / sem_pt * 100):.1f}%" if sem_pt else "0.0%"
    failed = ", ".join(f.get("entry", "?") for f in (d.get("failed_entries") or [])) or "无"
    print(
        f"| `{v}` | {ent.get('succeeded', 0)}/{ent.get('total', 0)} "
        f"| {d.get('elapsed_seconds', 0):.1f} "
        f"| {usg.get('calls', 0)} "
        f"| {usg.get('total_tokens', 0) / 1e6:.2f} "
        f"| {sem.get('calls', 0)} "
        f"| {sem.get('elapsed_ms', 0) / 1000:.1f} "
        f"| {sem.get('reasoning_tokens', 0):,} "
        f"| {cache_pct} "
        f"| {usg.get('length_truncations', 0)}/{usg.get('retries', 0)} "
        f"| {failed} |"
    )
PY
```

---

## 六、单变量对照实验记录表（待实测回填）

> 严格按“P1 单变量过门禁 → 合入 `main` 作新基线 → P2 → P3”的节奏回填真实数据与最终裁决。

| 轮次 | worktree 分支 / 变体 | 隔离样本数 | 墙钟耗时 (s) | `SEMANTIC` 调用数 | `SEMANTIC` 累计耗时 (s) | `SEMANTIC` 推理 Tokens | `SEMANTIC` 缓存命中率 | 截断 / 重试 | 真矛盾哨兵 (`BR_011`) | 实证率 / 误杀数 | 裁决（晋级 / 止损归零） |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Base** | `main`（`BATCH=3`, `strict`） | 6 | `177.0` | `47` | `234.0` | `0`（`workbuddy-dsf-4.1`） | `10.5%` | `0 / 0` | 6/6 通过（未触发幻觉） | 6/6 / 0 | 基线 |
| **P1-a** | `exp/p1a-batch8`（定长 `BATCH=8` + 动态余量） | 6 | `146.5` (**-17.2%**) | `20` (**-57.4%**) | `110.1` (**-53.0%**) | `0` | `5.3%` | `0 / 0` | 拦截 `问答助手` SRS 正文矛盾 | 5/6 / 0 | **晋级合入 `main`** |
| **P1-b** | `exp/p1b-budget12k`（`<=10` 且 `<=12K` + 动态余量） | 6 | `175.4` (-0.9%) | `29` (-38.3%) | `191.5` (-18.2%) | `0` | `8.7%` | `0 / 0` | 拦截 `日志审计主页面` `BR_009` 矛盾 | 5/6 / 0 | **止损归零**（未达墙钟/累计降幅门禁） |
| **P2-base** | `main`（`BATCH=8`, `strict`, `wlt-dsf.4.1`） | 6 | `469.1` | `15` | `599.8` | `69,410` | `10.2%` | `2 / 0` | 2 页未生成规则 | 4/6 / 0 | P2 基线 |
| **P2-a** | `exp/p2a-effort-low`（`effort="low"`） | 6 | `657.2` (+40.1%) | `21` | `665.2` (+10.9%) | `70,865` (+2.1%) | `5.2%` | `1 / 0` | 2 页失败 | 4/6 / 0 | **止损归零**（`low` 仍深度思考） |
| **P2-b** | `exp/p2b-cascade`（两级级联盲审） | 6 | `402.2` (**-14.3%**) | `27` | `113.8` (**-81.0%**) | `6,275` (**-91.0%**) | `7.7%` | `0 / 0` | 抽测 `BR_011` 100% 拦截 | 6/6 / 0 | **晋级合入 `main`** |
| **P3** | `exp/p3-cache-affinity`（稳定前缀 + 亲和键） | 6 | `448.4` (+11.5% vs P2-b) | `23` | `133.5` (+17.3% vs P2-b) | `5,933` | `8.8%` (+1.1pp) | `0 / 0` | 6/6 通过 | 6/6 / 0 | **止损归零**（网关原生支持缓存但 P1 后批次少，边际收益未达门禁） |

---

## 七、全量 62 页端到端复跑汇总（`P1-a` + `P2-b` 合入 `main` 后）

在 `P1-a`（`RULE_BATCH_SIZE=8` + 动态余量）与 `P2-b`（`effort="none"` 快筛 + 异常规则深度复核两级级联）均合入 `main`（`9bb6a77`）后，严格按 [SKILL.md](../skills/code2req/SKILL.md) 完成 `codegraph index`（2,752 文件 / 317 后端路由）与 `scan` / `audit` 体检，对 `EntKnowledgeBase` 全量 62 页进行了端到端复跑：

| 指标 | Exp 7 基线<br>(`azh-dsf-4.1`) | `wlt-dsf.4.1`<br>(P1-a + P2-b) | `workbuddy-dsf-4.1`<br>(P1-a + P2-b 首轮) | `workbuddy-dsf-4.1`<br>(含 `--resume` 续跑) |
| :--- | :---: | :---: | :---: | :---: |
| **成功 / 总数** | `61 / 62` | `56 / 62` | `59 / 62` | **`62 / 62`（100%）** |
| **端到端墙钟耗时** | `1,681.6s` | `3,077.3s` | **`1,188.2s`（-29.3%）** | `1,188.2s` + `88.3s` |
| **Critic 首过率** | `46 / 62` (`74.2%`) | `43 / 61` (`70.5%`) | **`48 / 61` (`78.7%`)** | `51 / 64` |
| **总产出规模** | `1,051` 规则 / `606` 用例 | `984` 规则 / `543` 用例 | `952` 规则 / `593` 用例 | **`999` 规则 / `623` 用例** |
| **规则核对数 / 汇总实证率** | `985 / 1,048` (`94.0%`) | `957 / 983` (`97.4%`) | `929 / 949` (`97.9%`) | **`975 / 996` (`97.9%`)** |
| **按页平均实证率** | `0.942` | `0.974` | **`0.980`** | **`0.980`** |
| **总模型调用数** | `723` | `505` (-30.2%) | **`511` (-29.3%)** | `539` |
| **总 Token 消耗** | `9.10M` | `8.29M` (-8.9%) | **`8.53M` (-6.3%)** | `8.90M` |
| **`SEMANTIC` 调用 / 累计耗时** | `458` 次 / `5,031.6s` | `232` 次 / **`969.5s` (-80.7%)** | `241` 次 / `1,332.6s` (-73.5%) | `252` 次 / `1,394.8s` |
| **截断 / 重试** | `2 / 1` | `7 / 1` | **`0 / 0`** | **`0 / 0`** |

---

## 八、离线冻结盲审回归集（消除哨兵随机性与 `n=1` 噪声）

> 此前 `BR_011` 依赖写手 LLM 随机复现，单次 `n=1` 结果无法区分“模型偶发”与“真实回归”。现将跨语言脱敏用例固化为**零外部依赖的冻结基准集**，同一 `provider` 重复跑 `SemanticEvidenceVerifier.verify`，只做单变量对照（`base_url` / `model` / `mode` / `repeats` 之外不改动盲审逻辑）。

**基准数据**：`case_builder/tests/semantic_fixtures/cases.json`（6 个自包含用例，JSON 列表，源码内嵌于 `source_files`）。

| `case_id` | 覆盖能力 | 冻结预期 |
| :--- | :--- | :--- |
| `java_boundary_gt_flip` | Java 边界 `> 200` 误写“允许 201” | `BR_001: CONTRADICTED`，strict 阻断 |
| `java_boundary_exact_supported` | 同源码，规则精确写“不超过 200” | `BR_001: SUPPORTED`，不阻断 |
| `ts_logic_negation_flip` | TS `if (!user.isAdmin) throw` 取反 | `BR_001: CONTRADICTED`，strict 阻断 |
| `java_srs_body_contradiction` | 规则正确但正文声称“允许金额为 0” | 规则 `SUPPORTED` + 正文矛盾，strict 阻断 |
| `rust_unverifiable_missing_span` | 44 行源码仅引用 L1-L8，L17 之后未观察 | `BR_001: UNVERIFIABLE`，不阻断，必须产出 `unobserved_spans` |
| `go_multi_rule_mixed` | Go 3 规则（2 `SUPPORTED` + 1 状态冲突） | 精确召回 `BR_003: CONTRADICTED`，strict 阻断 |

**门禁命令**（默认读 `CODEGRAPH_LLM_*` / `OPENAI_*` 环境变量；`--repeats` 默认 3）：

```bash
python case_builder/tests/semantic_fixtures/eval_semantic_suite.py --repeats 3
# 可选：--base-url / --model / --api-key / --mode strict --cases <path> --json-out report.json
```

**准入红线**（`report["passed"]` 为真的充要条件）：

1. **真矛盾召回 100%**：`contradiction_recall == 1.0`（规则级 + `SRS_BODY` 正文级真矛盾全部命中，预期矛盾数为 0 时记 `1.0`）。
2. **误杀 0**：`false_positives == 0`（预期 `SUPPORTED` / `UNVERIFIABLE` 被误判 `CONTRADICTED`，或预期无正文矛盾却产出 `SEMANTIC_BODY_CONTRADICTION`）。
3. **阻断结论一致**：`strict_block_mismatches == 0`（`any(f.severity == "ISSUE")` 与 `expect_strict_block` 完全一致）。
4. **墙钟取 3 轮中位数**：报告同时给出 `per_repeat_elapsed_ms` 与 `median_elapsed_ms`，用于单变量对照；禁止用单轮最优值申报收益。

未通过时脚本以 `sys.exit(1)` 退出；`--json-out` 可留存 `llm_stage_breakdown`（来自 `summarize_llm_timings`）与逐用例失败原因。另提供零 LLM 离线单测 `case_builder/tests/test_semantic_frozen_suite.py`，用确定性 Oracle 证明门禁可放行正确裁决，并用“全返 `SUPPORTED` / 全返 `CONTRADICTED`”桩证明门禁能分别拦住假阴性漏拦与误杀。
