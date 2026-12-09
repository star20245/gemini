# 编码需求映射 (Code to Requirements · v3-clean)

基于 **CodeGraph 代码拓扑图谱** 与 **极简实证智能体** 的自动化需求规格（SRS）与端到端测试用例构建系统。

从前端入口出发，结合 **PathNormalizer 路由对齐 + CodeGraph 跨层边 (`client→server`)** 双通道后端切片，通过单轨 ReAct 调查循环与 **Tier-1 确定性锚点校验 + Tier-2 零历史语义盲审**，沉淀可追溯的需求规格书与测试用例库。

---

## 一、v3-clean 极简分层架构

```text
case_builder/
├── config.py          # PipelineConfig + 声明式项目配置 (.casebuilder.yml)
├── languages.py       # 多语言扩展名、代码高亮与锚点正则单一真源
├── utils.py           # LLMBaseModel、原子写盘、路径沙箱与编号行渲染
├── workspace/         # Layer 1: 代码仓基础设施
│   ├── repo_index.py  #   单次遍历线程安全文件/行/SHA256[:12] 缓存真源
│   ├── normalizer.py  #   网关前缀、ContextPath、.do 与路径参数归一化
│   └── graph_store.py #   CodeGraph SQLite 连接池、路由 CTE、跨层边、FTS5 与库表提取
├── frontend/          # Layer 2: 客户端入口与调用扫描
│   ├── models.py      #   ClientEntry / UIRules / NetworkCall / IClientAdapter
│   ├── js_ast.py      #   共享 Tree-sitter JS/TS/TSX/SFC 静态提取底座
│   ├── generic.py     #   通用跨栈适配器 (React/Next/Tauri/TS/JS，支持 tsconfig paths)
│   └── vue.py         #   Vue 2/3 存量加速适配器 (通过全部 4 套黄金基准)
├── context/           # Layer 2: 轻量先验与静态上下文装配
│   ├── rules.py       #   4 字段便携规则层 (.casebuilder/rules.yml: id/role/when/text)
│   ├── catalog.py     #   轻量字典/菜单/角色目录 (仓库静态枚举 + --dict-file/--context-file)
│   └── builder.py     #   双通道切片融合、异常探测、Git 增量筛选与 Prompt 装配
├── llm/               # Layer 3: 模型网关与领域契约
│   ├── entities.py    #   单一领域模型 (FeatureAsset / SubUseCaseSpec / BusinessRuleEntity / TestCaseEntity)
│   ├── schema.py      #   Pydantic Prompt 模板生成与紧凑校验错误压缩
│   └── provider.py    #   OpenAI 兼容同步连接池网关 (tools XOR json_schema + RunTelemetry)
├── agent/             # Layer 3: 极简实证智能体内核
│   ├── ledger.py      #   统一 SourceLedger (观察文件/行区间、磁盘摘录与未观察区间诚实报告)
│   ├── tools.py       #   4 个只读工具 (codegraph_explore / read_code_lines / search_code / outline_file)
│   ├── critic.py      #   Tier-1 确定性门禁 + 3 条语言无关 rule_lint
│   ├── verifier.py    #   Tier-2 零历史预算装箱语义盲审器 (strict / warn / off)
│   └── runner.py      #   单轨 AgentLoop + FeatureInvestigator (Explore -> Draft -> Gate -> Fix)
├── store/             # Layer 4: 交付仓储与导出
│   ├── repository.py  #   O(1) 增量落盘、drafts/ 驳回隔离、离线重导出
│   └── exporters.py   #   Markdown / JSON / CSV 统一导出器
├── audit.py           # 离线全仓体检、基线对比与 4 套黄金基准回归门禁
├── pipeline.py        # 纯净调度器 (ThreadPoolExecutor、内容寻址 --resume、run.log、run_summary.json)
└── cli.py             # 5 个核心子命令: scan | build | all | export | audit
```

---

## 二、快速开始

### 1. 安装依赖
```bash
pip install -r requirements.txt
pip install -e .
```

### 2. 核心 5 命令工作流
```bash
# 1. 目标项目建立 CodeGraph 图谱索引
codegraph init -i

# 2. 0-Token 扫描前端入口与离线体检
python run_builder.py scan --project /path/to/repo
python run_builder.py audit --project /path/to/repo --output audit_report.json

# 3. 单模块或全量构建 (支持 --mode srs | full，--resume 断点续跑)
python run_builder.py build --project /path/to/repo --entry 部门管理
python run_builder.py all --project /path/to/repo --workers 4 --resume

# 4. 纯离线重新导出 Markdown / JSON / CSV
python run_builder.py export --project /path/to/repo
```

### 3. 运行测试与黄金基准门禁
```bash
# 运行全部单元测试与架构净度守卫
pytest -q

# 运行 4 套脱敏黄金基准集回归门禁
python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression
```

---

## 三、交付产出物 (`output_cases/`)

- `README.md`：通过门禁的功能总览表（规则数、用例数、锚点命中率、语义实证率）
- `features/*.md` & `features/*.json`：逐功能需求规格说明书与强类型结构化资产
- `all_test_cases.json` / `test_cases_matrix.csv`：全量结构化 JSON 与 Excel/CSV 用例矩阵
- `DATA_DICTIONARY.md`：已加载全局数据字典附录（有字典时输出）
- `drafts/<sha256>.json`：未通过 Critic / 语义盲审门禁的隔离草稿（禁止污染正式交付）
- `run_summary.json` & `run.log`：运行账单、分阶段耗时与详细日志
