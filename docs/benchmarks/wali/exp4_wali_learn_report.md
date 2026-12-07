# Code2Req 离线诊断报告 (`learn_report.md`)

- 资产输入: `C:\Users\BW\benchmarks\wali-bench\out_wali_smoke\all_test_cases.json`
- 扫描页面总数: **4**（含 `drafts/` 隔离页 **0**）
- 聚类阈值: `>= 2` 页 | 命中高频错聚类: **3** 项
- 优先级原则: **桶 A（缺上下文/工具盲区）> 桶 B（裁判标尺偏差）> 桶 C（模型习惯）**（本报告为只读诊断，不自动修改任何配置）

## [桶 A] 上下文/锚点缺口 (SEMANTIC_UNVERIFIABLE)（波及 3 页）

- **波及页面**: API 密钥管理（ApiKeysPage）, 认证渠道账号管理（AuthChannelsPage）, ChannelsPage
- **首败→修通**: 2 页 | **终败隔离**: 0 页
- **处置建议**: 归口引擎/适配器/Phase 0 修复，严禁用 Prompt 规则掩盖工具缺陷。

### 源码对账样本

| 页面 | 规则断言 | 源码原句 | 驳回/未证实理由 |
| :--- | :--- | :--- | :--- |
| API 密钥管理（ApiKeysPage） | 创建密钥时名称必填；自定义密钥为可选项，留空则由系统自动生成 sk-waliapi- 前缀的 UUID 密钥。 |     /// 可选自定义密钥。留空则自动生成 sk-waliapi-<uuid>。     #[serde(default)]     pub key: Option<String>, | `CreateApiKeyInput` 中 `name: String` 无 serde 默认值，需必填；`key: Option<String>` 带 `#[serde(default)]` 为可选，均与描述相符。但“留空则自动生成 sk-waliapi-<uuid>”仅有文档 |
| API 密钥管理（ApiKeysPage） | 知识库授权读取返回该密钥名下的知识库 ID 列表；保存时以传入的 ID 列表整体覆盖原有授权集合。 | crate::server::knowledge_access::set_grants(&state.db.pool, &id, &kb_ids) | 读取命令直接调用 get_grants 并返回 Vec<String>，可确认读取路径；但 set_grants 的内部实现未在片段中展示，无法确认保存时是否以传入列表整体覆盖原有授权集合。 [未证实子句: set_grants 是否以传入 ID 列表整体覆盖原有授权集合未展示] |
| API 密钥管理（ApiKeysPage） | Wiki 授权读取返回该密钥名下的 Wiki 项目 ID 列表；保存时以传入的项目 ID 列表整体覆盖原有授权集合。 | crate::server::knowledge_access::set_wiki_grants(&state.db.pool, &id, &project_ids) | 读取命令直接调用 get_wiki_grants 并返回 Vec<String>，可确认读取路径；但 set_wiki_grants 的内部实现未在片段中展示，无法确认保存时是否以传入项目列表整体覆盖原有授权集合。 [未证实子句: set_wiki_grants 是否以传入项目  |

## [桶 C] 模型编写/规范习惯 (RULE_LINT_COMPOUND_SINGLE_ANCHOR)（波及 2 页）

- **波及页面**: 应用配置（AppConfigPage）, 认证渠道账号管理（AuthChannelsPage）
- **首败→修通**: 1 页 | **终败隔离**: 0 页
- **处置建议**: 请结合上方样本补充下方规则骨架，写入 `.casebuilder/rules.yml` 并用 `all --include` 抽跑验证。

### 源码对账样本

| 页面 | 规则断言 | 源码原句 | 驳回/未证实理由 |
| :--- | :--- | :--- | :--- |
| 应用配置（AppConfigPage） | BR_012, BR_014, BR_015 | - | 静态对齐检查命中 RULE_LINT_COMPOUND_SINGLE_ANCHOR (共 4 处) |
| 认证渠道账号管理（AuthChannelsPage） | BR_022 | - | 静态对齐检查命中 RULE_LINT_COMPOUND_SINGLE_ANCHOR (共 1 处) |

### 规则骨架草案（`.casebuilder/rules.yml`）

```yaml
- id: writer_rule_lint_compound_single_anchor
  role: writer
  when: { ext: [".rs", ".tsx"] }
  text: "TODO: 请结合上方样本在此填写 1 句项目编写规范（<=80字）"
```

## [桶 C] 模型编写/规范习惯 (RULE_LINT_GLOBAL_CLAIM)（波及 2 页）

- **波及页面**: API 密钥管理（ApiKeysPage）, 应用配置（AppConfigPage）
- **首败→修通**: 0 页 | **终败隔离**: 0 页
- **处置建议**: 请结合上方样本补充下方规则骨架，写入 `.casebuilder/rules.yml` 并用 `all --include` 抽跑验证。

### 源码对账样本

| 页面 | 规则断言 | 源码原句 | 驳回/未证实理由 |
| :--- | :--- | :--- | :--- |
| API 密钥管理（ApiKeysPage） | BR_006 | - | 静态对齐检查命中 RULE_LINT_GLOBAL_CLAIM (共 1 处) |
| 应用配置（AppConfigPage） | BR_001 | - | 静态对齐检查命中 RULE_LINT_GLOBAL_CLAIM (共 1 处) |

### 规则骨架草案（`.casebuilder/rules.yml`）

```yaml
- id: writer_rule_lint_global_claim
  role: writer
  when: { ext: [".rs", ".tsx"] }
  text: "TODO: 请结合上方样本在此填写 1 句项目编写规范（<=80字）"
```
