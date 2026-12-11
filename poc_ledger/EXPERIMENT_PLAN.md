# 规则账本 + 按需渐进取证（五阶段 PoC 实验方案）

> **隔离分支**：`poc/rule-ledger-retrieval`（基于 `v3-clean@42261d75`）  
> **核心纪律**：零定制探针正则、零 DTO 后缀词表、零预展开 `call_tree`、零 24k 全局静态打包；严格按五阶段闭环实证。

---

## 五阶段架构与落盘产物

| 阶段 | 模块 | 核心机制 | 落盘产物 |
| :--- | :--- | :--- | :--- |
| **S0. 轻量事实索引** | `bridge.py` | 0-LLM 只提取前端文件/动作线索 + 后端接口 `depth=0` 入口坐标（彻底丢弃预展开 `call_tree`） | `01_fact_index.json` |
| **S1. 业务动作拆解** | `decomposer.py` | 阅读前端源码 + 轻量路由表，拆出独立 `BehaviorUnit` 与页面级 `SharedContextAtom`，确定性防漏挂守卫 | `02_behavior_plan.json` |
| **S2. 按需渐进取证** | `navigator.py` + `retriever.py` | **围绕单个 `BehaviorUnit`**，仅从该动作入口出发，通过 `read_code_lines` / `find_symbol` / `search_code` 逐跳拉取真实业务类（如顺字段类型直达 `RegenerateSlice.java`），写操作上限 6 步 / 读操作 3 步 / 单动作 12k 字符止损，全程登记 `observed_ranges` | `03_action_traces/<action_id>.json` + `04_ledger_raw.json` |
| **S3. 规则账本与门禁回流** | `retriever.py` + `gate.py` | 跨动作共享规则按锚点去重归并 + 重排 `BR_001..BR_N`；跑 G1~G5 确定性校验（含 `ANCHOR_LINE_UNOBSERVED` 诚实性校验），有 ERROR 仅对命中的 `reflow_action_ids` 触发最多 **1 轮 S3→S2 单动作回流** | `05_gate_report_r1/r2.json` + `06_ledger_final.json` |
| **S4. 双视图投射** | `projector.py` | 基于 `06_ledger_final.json` 确定性投射 SRS 规格与精炼高覆盖测试用例 | `07_srs_view.md` + `08_tests_view.md` |

---

## 推荐最小实验命令流（先测单动作，再测整页）

```bash
# 0. 运行离线单测验证五阶段闭环
pytest -q poc_ledger/tests/test_poc_ledger.py

# S0: 导出轻量 01_fact_index.json（检查 json_chars 是否在几 KB 级别，彻底告别 41 万字符）
python -m poc_ledger.run_poc s0-index \
  --repo-root <后端/项目根路径> \
  --client-root <前端路径> \
  --entry "知识文件库" \
  --out poc_out

# S1: 拆解页面为 BehaviorUnit + SharedContextAtom（也可先用 --dry-run 看 Prompt 大小，或用 --fallback-by-endpoint 零成本直达 S2 测单接口）
python -m poc_ledger.run_poc s1-decompose \
  --dir poc_out/<entry_id> \
  --repo-root <后端/项目根路径> \
  --client-root <前端路径>

# S2: 先只测单个动作（如 regenerateSlice / moveFile），验证是否零定制直达真实 Action 实现类
python -m poc_ledger.run_poc s2-pull \
  --dir poc_out/<entry_id> \
  --repo-root <后端/项目根路径> \
  --client-root <前端路径> \
  --filter regenerateSlice

# S3: 跑 G1~G5 门禁，仅对报错的单个动作触发最多 1 轮回流
python -m poc_ledger.run_poc s3-gate \
  --dir poc_out/<entry_id> \
  --repo-root <后端/项目根路径> \
  --client-root <前端路径> \
  --reflow

# S4: 投射 SRS 与测试用例双视图，人工逐行盲读验收
python -m poc_ledger.run_poc s4-project --dir poc_out/<entry_id>
```
