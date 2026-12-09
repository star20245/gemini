# Code2Req 产后健康与日志分析报告

- **产物目录**: `<redacted>` | **模式**: `full` | **墙钟**: `529.83s`

## 核心指标

| 维度 | 数值 |
| :--- | :--- |
| 交付 | `64 / 71` (90.1%) · drafts `7` |
| 盲审实证 | `534 / 568` (94.0%) · 不完整 `0` 页 |
| 用量与账单 | `511` 次 (差值 `+0`) · 截断 `0` · 重试 `0` |

## 自动告警

- **[HIGH] `DELIVERY_REJECTED_OR_FAILED`**: 存在 7 个 drafts 隔离页 / 7 个失败入口。
- **[MEDIUM] `LOG_ERRORS_DETECTED`**: run.log 捕获 7 条 ERROR 日志。

## 基线对比：**REGRESSION**

- 退化: pass_rate 下降: 1.0 -> 0.9014 (-0.0986)
- 退化: rule_verified_ratio 下降: 0.9744 -> 0.9401 (-0.0343)
