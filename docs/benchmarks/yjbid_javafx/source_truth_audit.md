# JavaFX 跨栈基准实测与源码真源审计报告（`qh-wz-yjbid`）

> **基准对象**：`qh-wz-yjbid`（JavaFX 19 桌面端 + 外部 `ColumnConfig.xml` 动态列配置 + 自定义 `*TableCell`/`*TreeCell` + 本地客户端数据库 + Spring/MyBatis 后端）  
> **覆盖范围**：全量 7 个业务菜单（43 个后端接口、11 张外部 XML 配置表共 87 列）  
> **本地完整产物目录**（git-ignored）：`poc_bench_yjbid_javafx/`（含 7 个菜单的 `06_ledger_final.json`、`07_srs_view.md`、`07_srs_verified.md`、`08_tests_view.md`、`run.log`）  
> **归档可复现输入**：[`inputs/`](inputs/)（7 个菜单的标准化 `01_fact_index.json`，支持 `--skip-s0` 一键复现）

---

## 一、为何将该项目收入测试集

此前测试集覆盖了 Vue + Spring（`enterprise_kb`、`ruoyi`）与 Tauri/React + Rust（`wali`），均属于“视图模板内直接声明表格列与按钮”的常规形态。`qh-wz-yjbid` 补充了以下高难度真实场景，用于检验通用 S0–S4 引擎在**零框架特判**前提下的泛化能力：

1. **跨文件动态界面装配**：所有 `.fxml` 中 `<TableView>` 仅含占位列 `C1/C2`，真实表头与列属性统一定义在外部 `tool/bidfile-tool/resource/config/ColumnConfig.xml`，行内按钮分散在 `ItemTableCell`、`ItemTransOperTableCell`、`DownTableCell`、`CustomTableCell` 与 `UserTreeCell`/`TreeNodeCell` 中；
2. **多页面共享 ViewModel 与注释残留入口**：`ItemController` 与 `ItemTransController` 共享 `ItemViewModel`，部分 FXML 已注释掉重置/查询按钮但保留了 `@FXML` 方法，天然检验 `logic_only` 判定与 `unmounted_ui` 识别；
3. **重客户端异步引擎混合架构**：下载管理（`menu_006_down`）与传输管理（`menu_007_upload`）混合了本地状态存储、后台线程池/定时队列任务与远端断点续传/分片接口。

---

## 二、复现命令（`--skip-s0`）

```powershell
$env:CODEGRAPH_LLM_API_KEY = "<api-key>"
New-Item -ItemType Directory -Force poc_cand_yjbid | Out-Null
Copy-Item -Recurse docs/benchmarks/yjbid_javafx/inputs/* poc_cand_yjbid/
python -u -m poc_ledger.run_poc batch-run `
  --repo-root "<path-to-qh-wz-yjbid>" `
  --client-dir "<path-to-qh-wz-yjbid>" `
  --skip-s0 `
  --out poc_cand_yjbid `
  --base-url "<gateway-base-url>" `
  --model "<model-name>" 2>&1 | Tee-Object -FilePath poc_cand_yjbid\run.log
```

---

## 三、全量聚合指标与旧版对照

| 维度 | 旧版基线 (`poc_out_yjbid`) | 本次实测 (`poc_bench_yjbid_javafx`) | 说明 |
| :--- | :---: | :---: | :--- |
| **菜单完成率** | `7/7`（含 `2` 个续跑跳过） | **`7/7`**（全量从零重跑，零失败） | 端到端墙钟 `1,749.0s`（29m 09s） |
| **后端接口 / Callsite** | `43 / 43` | **`43 / 43`** | 100% 覆盖 |
| **识别行为数 (`behaviors`)** | `46` | **`52`** | 新增精准拆分独立交互/未挂载逻辑动作 |
| **抽取规则数 (`rules`)** | `424` | **`443`** | `avg_valid_anchor_ratio = 1.0` |
| **S1c 界面区域 / 要素** | 无（旧引擎无 S1c） | **`49` 区域 / `202` 要素** | **11/11 张 `ColumnConfig.xml` 表格 `87/87` 列 100% 命中** |
| **S3 门禁与告警** | `R1 5/7 → Final 7/7`，`9` warn | **`R1 5/7 → Final 7/7`，`7` warn** | 2 例回流均转绿；其中 `menu_006_down` 实测验证了**仅 `reflow_ui=True`** 独立回流闭环 |
| **S4 SRS 规则 / QA 用例** | `375` / `264`（平铺旧版 SRS） | **`415` / `285`**（双视角场景化 As-Is SRS） | `srs/test accountability = 1.0`，`action_coverage = 1.0` |
| **`.md` 笔记误读 / 跨接口漂移** | 未设防（曾现跨接口幻觉） | **`0` / `0`** | `search_code` 默认过滤 `.md` + S3 `CROSS_ENDPOINT_ANCHOR` 生效 |
| **纯净度守卫** | N/A | **7/7 全过** | 清洁版 `0` 溯源编号、`0` 代码黑话、`0` 折叠权限规则、QA `0` 排除重叠 |
| **LLM 调用与截断** | `187` 次 / `6` 截断 *(仅含 5 菜单)* | **`364` 次 / `3` 截断 / `0` 重试 / `0` 修复** | 总 Token `4,119,843`（`in=3,595,382`, `out=524,461`）；注：旧版 `usage` 仅统计续跑的 5 个菜单，不可直接对比总 Token |

### 遥测缓存分解（解析自 `run.log` 全部 364 次调用）

| 调用路径 (`tools`, `schema`) | 调用次数 | 输入 Token | 缓存命中 Token | 缓存命中率 | 累计耗时 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `tools=True, schema=False`（S1c/S2 探索） | `249` | `2,333,328` | `1,808,256` | **77.5%** | `773.3s` |
| `tools=False, schema=True`（S1a/S1b/DRAFT/S4） | `115` | `1,262,054` | `58,240` | **4.6%** | `2,356.0s` |

---

## 四、7 菜单逐项源码真源核验总表

| 菜单 ID | 页面名称 | 接口 / 行为 / 规则 | UI 区域(项) | `ColumnConfig.xml` 列真源命中 | S3 (`R1 → Final`, 告警) | SRS 场景 / 规则 / 用例 | 源码核验结论 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| `menu_001_item` | 项目管理 | `13 / 13 / 120` | `10 (52)` | `ItemController` **7/7** + `BidFileController` **14/14** | `Fail → Pass` (1w) | `11 / 108 / 83` | **高保真**：行内 `进入`/`维护截标时间`、9 筛选项、6 菜单项与 3 处 `unmounted_ui`（置顶/上移/下移）100% 实证；未顺手报出 `ItemController.java:85` 同源翻页清空关键字 Bug |
| `menu_002_itemtrans` | 搬运管理 | `4 / 4 / 39` | `4 (13)` | `ItemTransController` **7/7** *(6列+操作列归入toolbar)* | `Pass → Pass` (1w) | `4 / 44 / 22` | **高保真**：精准挖出 `ItemTransController.java:80` 翻页调 `initData(true)` 清空关键字真 Bug 及 `ItemTransView.fxml:54` 注释掉的重置按钮；§1.2 轻微口误称“查询按钮” |
| `menu_003_itemauth` | 权限管理 | `4 / 5 / 37` | `7 (14)` | `ItemAuthController` **3/3** | `Pass → Pass` (1w) | `4 / 35 / 24` | **高保真**：用户树/已选清单树自定义渲染、`移除`、全量覆盖事务与管理员角色过滤全部准确；§1.2 误将水平三栏 `SplitPane` 描述为上下布局 |
| `menu_004_operator` | 账号管理 | `7 / 8 / 69` | `8 (34)` | `OperatorController` **8/8** | `Pass → Pass` (**0w**) | `6 / 68 / 46` | **高保真**：3 个弹窗字段（含原文 `允许IP端`）、SM2 加解密、角色→账号级别映射、管理员 12 位密码、受保护账号禁用编辑/删除及注释掉的重置按钮全部实证；`ACT_07` 删除接口 `/sys/operator/delete` 位于外部 JAR 不在本仓 |
| `menu_005_log` | 日志管理 | `4 / 4 / 37` | `7 (22)` | `OperateLogController` **9/9** + `HighRiskLogController` **2/2** | `Pass → Pass` (2w) | `4 / 37 / 21` | **高保真（含 1 处 S0 边界过判）**：4 条代码冲突/外部依赖（`.xlsx` vs `.xls`、排序强制覆盖、`safe_mode`、备份无参）100% 命中真实代码；`ACT_04` 高风险日志弹窗实际由外部 `HighRiskLogMonitor.java` 定时触发，因 S0 未收录被判 `unmounted_ui` |
| `menu_006_down` | 下载管理 | `7 / 10 / 90` | `6 (33)` | `DownController` **7/7** + `DownDetailController` **11/11** | `Fail(UI only) → Pass` (2w) | `10 / 73 / 51` | **高保真（含 1 处后台过判与 1 处单元格规则缺失）**：`DownTableCell` 三按钮、3 分钟定时扫描、未截标脱敏与 `DownDetailController:230` 悬空搬运入口 100% 实证；`ACT_09` 实际为后台下载池被过判为 `unmounted_ui`；未捕获 `DownTableCell` 行按钮按状态禁用动态规则 |
| `menu_007_upload` | 传输管理 | `4 / 8 / 51` | `7 (34)` | `UploadController` **8/8** + `UploadDetailController` **11/11** | `Pass → Pass` (**0w**) | `8 / 50 / 38` | **高保真（含 1 处标签笔误与 1 处后台过判）**：分片续传 409/429、MD5/验签、状态乐观锁及拷贝残留文案“删除该下载操作记录”均准确；`UI_05` 把顶部 `itemCodeLab/itemNameLab` 误标为“分标编号/分标名称”（实为项目编号/名称）；`ACT_03` 实际由 `FileTransferQueueExecuteJob` 后台调度被过判为 `unmounted_ui` |

---

## 五、源码对照确认的高价值命中项

1. **跨文件 UI 表格 100% 真源还原**：全部 11 张依赖 `ColumnConfig.xml` 的配置表共 **87 列** 全部命中，且无一例误将 FXML 占位列 `C1/C2` 写进文档；`DownView`/`DownDetailView`/`UploadView`/`UploadDetailView` 确实无 `<PagingControl>`，S1c 准确做到不虚构分页条。
2. **6 条真实代码冲突/缺陷/外部依赖零幻觉捕获**：
   - `menu_002_itemtrans`：`ItemTransController.java:80` 翻页回调误传 `initData(true)` 清空搜索框；`ItemTransView.fxml:54` 注释掉重置按钮但保留 `onRefreshAction()`；
   - `menu_005_log`：`OperateLogController.java:279` 拼 `.xlsx` vs `BaseOperateLogController.java:185` 输出 `.xls`；`BaseOperateLogController.java:162-163` 无条件覆盖前端传入排序；`BaseOperateLogController.java:51` 依赖外部配置 `att.strategy=safe_mode`；`backup()` 无参调用且与前端“默认备份前 3 个月”提示解耦。
3. **5 处真实死代码/未挂载入口准确识别**：`menu_001_item`（`ACT_02/03/04` 因共享 `ItemViewModel` 继承来的置顶/上移/下移）、`menu_004_operator`（`ACT_02` 被注释的重置按钮）、`menu_006_down`（`ACT_10` 拷贝自 `BidFileController` 但未在 `DownDetailView.fxml` 挂载的 `reStartItemTransAction`）。
4. **纯 UI 报错触发 S3 定向回流闭环实证**：`menu_006_down` 在 R1 全部 90 条规则通过（`reflow_action_ids=[]`）仅 `UI_04` 触发 `INCOMPLETE_UI_FIELD`（`reflow_ui=True`），引擎成功走独立 S1c 回流并在 R2 转绿（`valid_ui_anchor_ratio=1.0`）。

---

## 六、源码对照暴露的真实局限与后续优化方向（诚实记录）

1. **后台守护/定时任务被归入 `logic_only → unmounted_ui`（3/8 过判）**：
   - `menu_005_log` `ACT_04`（`HighRiskLogMonitor.java:137` 登录后每 10s 轮询弹窗）、`menu_007_upload` `ACT_03`（`FileTransferQueueExecuteJob.java` 调度 `UploadFileAppService`）系 S0 `01_fact_index.json` 未包含外部 Job/Monitor 调用方所致；`menu_006_down` `ACT_09`（`DownloadManager` 异步消费线程池）系 S1a 将后台 worker 误判为 `logic_only` 而非 `auto_load`。
   - **后续改进方向**：在 S1a 区分“无 UI 挂载的异步/定时后台任务（`auto_load` / `background_job`）”与“真正的悬空逻辑入口（`logic_only`）”，并在 S0 入口构建时收纳菜单关联的后台调度器/监控器类。
2. **动态单元格内的行为规则盲区（1 类）**：
   - `DownTableCell.java:108, 127` 包含“仅异常结束状态可点恢复、非进行中状态可点删除”的行内按钮禁用规则。因 `DownTableCell.java` 未列入 S0 `frontend_files`，S1c 通过 `search_code` 查到了该文件的 3 个按钮标签但按职责只记录静态 UI，S1b/S2 则未读取该文件，导致这两条动态禁用规则未被收入 `menu_006_down` / `menu_007_upload` 规则账本。
3. **S1c 无静态文本标签的 1 处语义漂移**：
   - `UploadDetailView.fxml:42-56` 的 `itemCodeLab`/`itemNameLab` 无静态文案，绑定 `bidItemVo.projectCode/projectName`；S1c 在 `menu_007_upload` `UI_05` 中把 `note` 写对了（“只读展示当前项目编号/名称”），但把 `label` 笔误成了 `分标编号`/`分标名称`，并经 UI 术语表带入场景叙述。
4. **LLM 叙述层面的轻微口语偏差（不影响业务规则真值）**：
   - `ItemView`/`ItemTransView`/`DownView`/`UploadView` 顶部 `查询` 是不可点击卡片 `<Label>`（通过文本框回车触发），§3 界面表均正确标为 `标签`，但部分 §1.2/§4.1 叙述写成了“点击查询按钮”；
   - `menu_003_itemauth` §1.2 将横向三栏 `SplitPane` 误描述为“顶部/下方/右侧”；
   - `menu_001_item` §4.1 未像 `menu_002_itemtrans` 一样主动报出 `ItemController.java:85` 同源的翻页清空关键字 Bug；`menu_005_log` §4.1 未指出 `OperateLogController.java:197` 先校验旧值后拷贝日期选择器的时序缺陷。
5. **仓库外部依赖边界（非引擎问题）**：
   - `menu_004_operator` `ACT_07`（删除账号）调用 `/sys/operator/delete`，其后端控制器不在 `qh-wz-yjbid` 源码仓内（来自平台依赖 JAR），文档如实仅覆盖前端确认、遮罩与刷新规则。
