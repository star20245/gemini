# Code2Req 产后健康与日志分析报告 (`analyze_report.md`)

- **产物目录**: `<redacted>` | **模式**: `full` | **并发**: `1` | **墙钟**: `240.11s`

> **注意**：本次为 `--resume` 续跑（跳过 `61` 页），账单（calls/tokens/墙钟）与 Critic 首过率仅反映本次续跑切片，交付与盲审指标为全量汇总。

## 一、核心指标总览

| 维度 | 指标 | 数值 |
| :--- | :--- | :--- |
| **交付** | 通过 / 总数 (`drafts` / 失败) | `62 / 62` (100.0%) · drafts `0` · 失败 `0` |
| **Critic** | 首过率 / 平均步数 | `0 / 1` (0.0%) · 均步 `4.0` |
| **盲审实证** | 规则汇总实证率 (`SUPPORTED`/`checked`) | `1003 / 1033` (97.1%) · 页均 `0.9703` |
| **盲审完整性** | 漏判/降级/跳过通过页 | **`2` 页**（omitted `3`, degraded `0`, unchecked `0`） |
| **纠错与作废** | 首败修通 / 首轮拦矛盾 / Stage2 作废 | `13` 页 / `5` 条 / `4` 页 |
| **用量与账单** | 调用数 / 总 Token / 截断 / 重试 | `10` 次（账单差值 `+0`）· `0.23M` · 截断 `1` · 重试 `0` |
| **缓存与推理** | Prompt 缓存命中率 / 推理 Token 占比 | `84.5%` / `42.8%` |

## 二、自动体检告警

- **[MEDIUM] `TRUNCATION_OR_RETRY_DETECTED`**: 本次运行存在截断 (1) 或网关重试 (0)。
- **[MEDIUM] `SEMANTIC_INCOMPLETE_PASSED`**: 2 个已通过页存在盲审漏判/降级/正文跳过或缺失。
- **[MEDIUM] `LOG_ERRORS_DETECTED`**: run.log 捕获 10 条 ERROR 日志。
- **[LOW] `STAGE2_INVALIDATIONS`**: 4 页在 Stage 1 PATCH 后触发了投机 Stage 2 失效重跑。

## 三、盲审不完整的已通过页面（0 门槛明细）

| 页面 | 路由 | 规则/已审 | 实证率 | 跳过码 | 漏判/降级规则 |
| :--- | :--- | :---: | :---: | :--- | :--- |
| 企业知识库 -> 知识图谱卡片列表 | `/EntKnowledgeBase/KnowledgeBaseModule/Graph/kgGraphList/` | 16/16 | 0.81 | `SEMANTIC_OMITTED` | BR_008, BR_009 |
| 检索运营（检索记录列表与详情） | `/EntKnowledgeBase/KnowledgeBaseModule/Operations/SearchOperations/roIndex/` | 19/19 | 0.89 | `SEMANTIC_OMITTED` | BR_019 |

## 四、LLM 分阶段成本与耗时拆解

| 阶段 | 调用数 | 累计耗时 (s) | Prompt Tok | 缓存命中率 | Completion Tok | 推理占比 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `EXPLORE` | 2 | 6.2 | 64,630 | 96.6% | 446 | 28.9% |
| `SYNTHESIZE` | 2 | 139.2 | 72,630 | 91.6% | 22,765 | 31.9% |
| `SEMANTIC` | 5 | 88.6 | 19,314 | 11.9% | 8,043 | 80.4% |
| `STAGE2` | 1 | 27.1 | 41,772 | 86.7% | 3,280 | 27.6% |

## 五、运行日志聚类（`run.log`: 共 976 行，WARNING=36，ERROR=10）

### 高频 ERROR
- `2x` ✗ [企业知识库 -> 知识文件库] 处理失败: 未生成任何业务规则 (business_rules 为空)。
- `1x` ✗ [企业知识库 -> api详情] 处理失败: 未生成任何业务规则 (business_rules 为空)。
- `1x` ✗ [企业知识库 -> mcp详情] 处理失败: 未生成任何业务规则 (business_rules 为空)。
- `1x` ✗ [企业知识库 -> 授权列表] 处理失败: 规则 BR_003 的源码文件 'index.vue' 未能唯一对应本轮观察到的文件。
- `1x` ✗ [企业知识库 -> 知识库调试] 处理失败: 规则 BR_001 缺少可核验的源码位置，请补查并引用实际文件。
- `1x` ✗ [企业知识库 -> 知识切片] 处理失败: 未生成任何业务规则 (business_rules 为空)。
- `1x` ✗ [企业知识库 -> 评测任务详情] 处理失败: 规则 BR_001 缺少可核验的源码位置，请补查并引用实际文件。
- `1x` ✗ [企业知识库 -> 评测运行报告] 处理失败: 未生成任何业务规则 (business_rules 为空)。

### 高频 WARNING
- `21x` [AgenticLoop 门禁驳回 修正 <N>/<N>] ### [Critic 裁判驳回意见 - 请基于上一轮草稿立即修正以下问题]
- `10x` [Stage <N> 已跳过] Stage <N> SRS 未通过 Critic 门禁 (<N> 个问题)。
- `5x` [ModelProvider] 模型响应因达到 max_tokens=<N> 被截断。

## 六、与基线对比（结论: **REGRESSION**）

| 指标 | 基线 | 当前 | 变化 |
| :--- | :---: | :---: | :---: |
| `pass_rate` | 1.0 | 1.0 | 0.0 |
| `critic_first_pass_rate` | 0.5 | 0.0 | -0.5 |
| `rule_verified_ratio` | 0.9744 | 0.971 | -0.0034 |
| `incomplete_passed_page_count` | 0 | 2 | 2 |
| `length_truncations` | 0 | 1 | 1 |
| `retries` | 0 | 0 | 0 |
| `elapsed_seconds` | 213.92 | 240.11 | 26.19 |
| `calls` | 22 | 10 | -12 |
| `total_tokens` | 438751 | 232880 | -205871 |

**退化项**:
- 盲审不完整通过页增加: 0 -> 2 (+2)
- length_truncations 增加: 0 -> 1 (+1)
