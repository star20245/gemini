# 全仓 6 大“过度兼容 / 无 LLM 启发式”清单（按体量排序）

> **统计基准**：`E:\project\code_to_requirements`（提交 `09ff3e5`）`case_builder/` 生产代码 **53 个文件共 17,815 行**。

在确立“系统必须配备支持原生 `tools` 的 LLM”第一性前提后，以下 6 块早期因“假定无 LLM / 不支持原生 `tools` / 尽量靠静态正则兜底”而堆积的多轨兼容代码可大幅瘦身：

| 序号 | 模块与实测代码量 | 它在兼容什么？ | 在“必须有 LLM”前提下怎么简化 |
| :---: | :--- | :--- | :--- |
| **1** | **离线体检 + 内置自愈系统**<br>`audit/`（**1,191 行**）+ `healer.py` / `healer_toolkit.py` / `patch_verifier.py` / `patch_policy.py` / `worktree_sandbox.py`（**2,157 行**）= **3,348 行** | 专门用来监测并自动修补“静态正则漏抓”的二阶自愈引擎（占比接近全仓 **19%**） | 一旦核心不再靠堆正则而是靠 LLM 理解代码，就不需要在程序里内嵌一个 SWE-Agent 来天天修自己的正则 |
| **2** | **前端 UI 表单/规则硬正则提取**<br>`client/vue_adapter.py` 共 **1,736 行**（其中 `_extract_rules_from_text` 占 **541 行**、`extract_ui_rules` **79 行**）+ `client/js_ast.py`（**450 行**） | 一边用 `tree-sitter` AST 解析，一边保留全套正则作为“无 tree-sitter 兜底”；同时用 541 行正则静态硬抠表单字段、按钮、校验规则、字典码——而后续本就会把源码给 LLM 写 SRS | `tree-sitter` 设为必装依赖（删正则兜底）；前端适配只保留**路由发现 + 子组件收集 + API 路径提取**（接通后端 CodeGraph 切片），表单/字段/按钮规则直接交回给 LLM |
| **3** | **项目记忆与双保险合并层**<br>`memory/store.py`（**928 行**）+ `analyzer.py`（**733 行**，含 `locked_skeleton` / `merge_deterministic_srs`） | 既要把学到的 API 映射回填给静态正则链路，又要为“不信任 LLM 看懂前端表单”做静态字段强制直通合并 | 记忆层只保留极简的“跨页共享已发现 API 映射 + 模块摘要”缓存，取消笨重的静态骨架强制拼接 |
| **4** | **SQL 猜列 + 离线方言探测**<br>`knowledge/dict_providers.py`（951 行中硬猜逻辑 **313 行**）+ `profile/profiler.py`（359 行中 `_heuristic_detect` **122 行**）= **435 行** | 为支持 `--offline` 无 LLM 跑 `scan`/`profile`/`audit`，手写了 5 套 SQL 列名猜解与 122 行本地规则探测 | 首次接入按表抽样前 3 行，**1 次 LLM 产出 `metadata_mapping` 落盘缓存（绑定 SHA256 指纹）**，之后同项目永久 0 Token 复用，删掉双轨启发式 |
| **5** | **大模型多协议与旧接口兼容**<br>`model/provider.py`（**783 行**）+ `agent/loop.py`（**593 行**） | 同时兼容：① 原生 `tools`、② 降级 JSON `tool_calls`、③ 早期 `Allow-Ask`（`NEED_CONTEXT`）、④ 旧单轮 `complete_json` / `generate_feature_asset` / `flatten_messages_to_prompts`、⑤ 不支持 `reasoning_effort` 的网关 | 实测 `Qoder-dsf4.1` 原生支持 `tools`（`tool_protocol: native`，0 重试）；统一只认 OpenAI 原生 `tools` + 结构化输出，可砍掉近一半协议胶水 |
| **6** | **后端图谱提取里的规则硬拼与代理壳**<br>`graph/graph_slicer.py`（**1,385 行**）+ `orchestrator.py`（**688 行**，含十余个转发给 `analyzer.py` 的旧私有方法壳） | `graph_slicer.py` 除图谱遍历外，还做了大量 Java 继承 Controller / MyBatis 厂商后缀 XML / 表结构正则解析；`orchestrator.py` 保留旧私有兼容壳 | `graph_slicer` 只负责查 `.codegraph/codegraph.db` 拿到相关文件与调用链，读表结构/复杂 SQL 交给 `AgentLoop` 调 `read_code_lines`；清理旧兼容壳 |
