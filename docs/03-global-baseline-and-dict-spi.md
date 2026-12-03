# 工程全局基座与外部先验字典 SPI 扩展设计方案

> **文档状态**：✅ 已落地并演进至统一事实库与验真字典链路（`BaselineDistiller` 缓存已由 `.codegraph/baseline_cache.json` 迁入 `.casebuilder/facts.json`；SQL 字典已由 `StaticRepoDictProvider` 猜列升级为 [sql_mapping.py](../case_builder/knowledge/sql_mapping.py) LLM 发现 + 数据级确定性验真 + 反向词元匹配，详见 [09 演进报告](09-agentic-architecture-evolution.md)）  
> **关联文档**：作为 [系统总体架构设计书](01-system-architecture-guide.md) 的演进专题，与 [智能体双闭环自愈架构设计方案](02-agentic-self-healing-architecture.md) 共同构成系统“全量上下文、高保真 SRS 与可执行级用例”的设计与实现基线。

---

## 一、 演进背景：单页切片模式的两大结构性边界

在现有 `Client SPI -> PathNormalizer -> GraphSlicer -> AgenticInvestigator -> Exporters` 链路中，系统能够高保真还原单个功能页面及其直连后端接口的业务逻辑；但在从“单页闭环”走向“完整系统级需求规格说明书（SRS）与可执行级测试资产”时，暴露出两类**与具体技术栈无关的通用数据源边界**：

| 边界类型 | 典型缺失要素 | 根本症结 | 纯单页扫描的局限 |
| :--- | :--- | :--- | :--- |
| **工程内横切信息（横向基座缺失）** | 公共表格默认分页/排序、上传组件通用限制、路由鉴权守卫、全局 HTTP 加解密与错误拦截、跨页面状态初始化链 | 当前 `IClientAdapter` 仅按单个 `component_path` 向下切片，缺少**工程级横切扫描抽象** | 每个页面重复盲猜通用交互，或漏掉全局前置条件（如首次登录强制改密、统一权限拦截） |
| **代码外先验信息（外部元数据缺失）** | 下拉/多选字典的真实业务枚举（编码对应的中文含义与可选项）、外部部署配置开关（验证码开关、上传大小上限） | 真值存于数据库字典表、独立初始化脚本或部署配置中心，源码中仅保留编码引用（如 `dict_code`） | 为防幻觉只能输出编码本身，SRS 可读性受限，且测试用例缺少合法/越界输入实参 |

### 核心设计红线（通用性原则）

本方案面向任意前后端技术栈（Vue / React / Angular / 小程序 / Flutter + Java / Node / Go / Python），必须严格遵守以下设计红线：
1. **微内核零框架耦合**：`PipelineOrchestrator`、`AgenticInvestigator`、`CriticValidator`、`MarkdownExporter` 与领域实体模型**严禁硬编码**任何具体项目的组件名、目录名、字典字段名或状态库语法。
2. **所有技术栈差异收口于 SPI**：不同前端如何识别公共组件、路由守卫与状态仓库，完全下沉至 `IClientAdapter` 实现类；外部枚举从哪里加载，完全收口于 `IDictProvider` SPI。
3. **来源诚实与零幻觉底线**：引入全局基座与外部字典不得削弱 `CriticValidator` 的代码实证约束，必须对每一条规则或字段选项显式区分来源，**未提供的字典绝不编造枚举值**。

---

## 二、 总体演进架构：三阶段流水线升级

整体流水线从当前的“单页直出”升级为 **“Phase 0 全局前置加载 + Phase 1 单页增量推理 + Phase 2 全局与单页协同交付”**：

```mermaid
flowchart TD
    classDef p0 fill:#e0f2fe,stroke:#0284c7,stroke-width:2px,color:#0c4a6e;
    classDef p1 fill:#f3e8ff,stroke:#9333ea,stroke-width:2px,color:#581c87;
    classDef p2 fill:#dcfce7,stroke:#16a34a,stroke-width:2px,color:#14532d;
    classDef ext fill:#fef3c7,stroke:#d97706,stroke-width:2px,color:#78350f;

    subgraph Phase0 ["Phase 0: 工程级前置基座与先验字典加载 (全工程仅执行一次)"]
        direction LR
        ClientBaseline["IClientAdapter\ndiscover_baseline_sources()"]:::p0
        BaselineBuilder["BaselineDistiller\n确定性抽取 + 1次LLM浓缩(指纹缓存)"]:::p0
        BaselineCache[(".casebuilder/facts.json\nkind=baseline (SHA256)")]:::p0

        RepoScan["StaticRepoDictProvider\n仓库 SQL / Enum / 常量扫描"]:::ext
        SnapshotLoad["SnapshotDictProvider\n--dict-file / --context-file"]:::ext
        DictCatalog["CompositeDictProvider\n合并形成 DictCatalog"]:::p0

        ClientBaseline --> BaselineBuilder --> BaselineCache
        RepoScan --> DictCatalog
        SnapshotLoad --> DictCatalog
    end

    subgraph Phase1 ["Phase 1: 单功能入口分析 (并发复用 Phase 0 产物)"]
        direction TB
        SingleSlice["单页 UI 规则提取 + CodeGraph 后端切片"]:::p1
        ContextPack["轻量化上下文拼装\n基线摘要(<500字) + 小字典全量 / 大字典代表项"]:::p1
        Investigator["AgenticInvestigator + CriticValidator\n支持 state_action_index 快速跨文件溯源"]:::p1

        SingleSlice --> ContextPack --> Investigator
    end

    subgraph Phase2 ["Phase 2: 分层资产交付 (Exporters)"]
        direction LR
        FeatureDocs["features/*.md & *.json\n单页规则 + 小字典内联 + 大字典锚点链接"]:::p2
        GlobalBaselineDoc["GLOBAL_BASELINE.md\n工程全局守卫与通用控件基线"]:::p2
        GlobalDictDoc["DATA_DICTIONARY.md\n全局数据字典全量表 + 未解析编码清单"]:::p2
    end

    BaselineCache --> ContextPack
    DictCatalog --> ContextPack
    Investigator --> FeatureDocs
    BaselineCache --> GlobalBaselineDoc
    DictCatalog --> GlobalDictDoc
```

---

## 三、 改造一：工程全局基座抽象（`ProjectBaseline` SPI）

### 3.1 通用领域模型（`case_builder/client/base.py` / `model/entities.py`）

微内核只消费高度抽象、与框架无关的 `ProjectBaseline` 实体，不感知 Vue Router、Redux、Vuex 或具体 UI 组件库名称：

```python
from typing import List, Dict
from pydantic import BaseModel, Field


class GuardRuleSpec(BaseModel):
    """全局前置守卫与鉴权流程契约"""
    name: str = Field(description="守卫或拦截机制名称 (如 路由鉴权守卫 / 首次改密拦截)")
    trigger_scope: str = Field(default="全局", description="作用范围 (全局受保护路由 / 登录态 / 所有请求)")
    behavior: str = Field(description="业务语言描述的流转条件、放行规则与阻断跳转行为")
    source_anchor: str = Field(default="", description="源码文件路径或符号锚点")


class SharedWidgetDefaultSpec(BaseModel):
    """公共基础组件的隐式默认行为契约"""
    widget_role: str = Field(description="组件业务角色 (如 数据表格 / 查询栏 / 文件上传 / 确认弹窗)")
    default_behaviors: List[str] = Field(default_factory=list, description="影响需求与测试的默认行为 (如 默认每页10行、隐含重置按钮)")
    source_anchor: str = Field(default="", description="公共组件或文档锚点")


class ProjectBaseline(BaseModel):
    """工程级静态全局基座"""
    fingerprint: str = Field(default="", description="用于缓存校验的基线源文件哈希指纹")
    global_auth_and_guards: List[GuardRuleSpec] = Field(default_factory=list)
    shared_widget_defaults: List[SharedWidgetDefaultSpec] = Field(default_factory=list)
    global_http_contracts: List[str] = Field(default_factory=list, description="全局请求/响应拦截契约 (如统一加解密、会话失效处理)")
    state_action_index: Dict[str, str] = Field(default_factory=dict, description="全局状态动作/Store名到源码路径索引，辅助内循环I定位")
    summary_for_prompt: str = Field(default="", description="注入单页推理 Prompt 的浓缩基线摘要 (建议 <= 500 字)")
```

### 3.2 `IClientAdapter` 扩展协议（向后兼容）

在 `IClientAdapter` 中增加两个**非强制（带默认空实现）**的方法，确保 `GenericClientAdapter` 与已有单测 100% 兼容：

```python
class BaselineSourceBundle(BaseModel):
    """适配器定位出的工程级基线源码清单"""
    guard_and_router_files: List[str] = Field(default_factory=list)
    store_files: List[str] = Field(default_factory=list)
    http_interceptor_files: List[str] = Field(default_factory=list)
    shared_component_files: List[str] = Field(default_factory=list)  # 优先包含公共组件 README/props 定义
    global_config_files: List[str] = Field(default_factory=list)
    state_action_index: Dict[str, str] = Field(default_factory=dict)


class IClientAdapter(ABC):
    # ... 原有 discover_entries / extract_ui_rules / extract_network_calls 保持不变 ...

    def discover_baseline_sources(self, client_root: str) -> BaselineSourceBundle:
        """定位工程内路由守卫、全局状态、公共组件及配置文件 (默认返回空清单)"""
        return BaselineSourceBundle()

    def extract_project_baseline(self, client_root: str) -> ProjectBaseline:
        """确定性提取部分全局基线与状态索引 (默认返回空基线)"""
        return ProjectBaseline()
```

### 3.3 混合提取与指纹缓存机制

为了兼顾**跨未知框架泛化能力**与**零冗余延迟**，推荐采用“确定性定位 + Phase 0 一次性浓缩 + 指纹缓存”方案：

1. **确定性先行**：
   - `IClientAdapter` 先确定性扫描 `state_action_index`（如各类 Store/Slice 的导出动作名 $\rightarrow$ 源码路径）与显式静态配置项（如 `pageSize`、`timeout`、白名单路由常量）。
2. **Phase 0 一次性工程级 LLM 浓缩**：
   - 当 `discover_baseline_sources()` 找到全局守卫、拦截器或公共组件定义/说明文档时，计算源文件内容的组合哈希 `fingerprint`。
   - 若命中 `.casebuilder/facts.json`（`kind="baseline", key="global"`）且 `fingerprint` 一致，**直接复用缓存，零模型调用**（受 `--no-memory` 与 `--memory-file` 控制）；
   - 若未命中，在 Phase 0 仅发起 **1 次** 大模型调用，将公共组件默认行为与全局守卫流程浓缩为纯业务语言描述的 `ProjectBaseline`（含 `< 500` 字 `summary_for_prompt`）并写入缓存。
3. **防 UI 噪音污染约束**：
   - 在 Phase 0 浓缩 Prompt 中显式禁止输出前端渲染态实现细节（如 `loading`、`v-model` 双向绑定语法、样式类名、内部防抖毫秒数），只保留对业务规则、前置条件、分页/校验默认值和异常处理有实质影响的行为契约。

---

## 四、 改造二：外部字典与先验配置插件（`IDictProvider` SPI）

### 4.1 通用字典与先验上下文模型

```python
from typing import List, Dict, Optional
from pydantic import BaseModel, Field


class DictItem(BaseModel):
    value: str = Field(description="字典项存储值/编码 (如 '1', '.doc')")
    label: str = Field(description="字典项业务展示名称 (如 '送审版', 'Word文档')")


class DictDefinition(BaseModel):
    dict_code: str = Field(description="字典唯一编码")
    dict_name: str = Field(default="", description="字典中文名称")
    items: List[DictItem] = Field(default_factory=list)
    source: str = Field(default="UNKNOWN", description="来源标识: CODE_LITERAL | REPO_STATIC | DICT_SNAPSHOT")


class RuntimeConfigSpec(BaseModel):
    """可选：外部化部署参数或全局运行开关说明"""
    key: str
    description: str
    default_or_value: str = ""
    source: str = "CONTEXT_SNAPSHOT"


class DictCatalog(BaseModel):
    """全局解析后的字典与先验配置目录"""
    dictionaries: Dict[str, DictDefinition] = Field(default_factory=dict)
    runtime_configs: List[RuntimeConfigSpec] = Field(default_factory=list)
    unresolved_codes: Dict[str, List[str]] = Field(default_factory=dict, description="未命中编码 -> 引用它的功能名称列表")
```

### 4.2 `IDictProvider` SPI 与 3 层合并优先级

```python
class IDictProvider(ABC):
    """外部/静态字典元数据提供者 SPI"""

    @abstractmethod
    def load(self, project_root: str) -> DictCatalog:
        pass
```

`PipelineOrchestrator` 内置 `CompositeDictProvider`，按**由低到高覆盖**的优先级加载字典源：

1. **兜底层（零配置自动生效）：`StaticRepoDictProvider`**
   - 通用扫描工程内的潜在静态枚举来源：
     - `.sql` 初始化/迁移脚本中常见的字典表 `INSERT` 语句（如匹配字典主表/明细表插入模式）；
     - 后端代码中的 `enum` / 常量字典定义（当注解或命名与前端 `dict_code` 对应时自动关联）；
     - 前端静态 mock / 常量枚举配置文件。
2. **外部导入层（推荐主路径）：`SnapshotDictProvider`**
   - **轻量纯字典快照（`--dict-file <path.json>`）**：接入成本最低，只需将数据库字典表导出为标准 JSON：
     ```json
     {
       "VERSION_TYPE": {
         "dict_name": "版本类型",
         "items": [
           {"value": "1", "label": "送审版"},
           {"value": "2", "label": "审定版"}
         ]
       }
     }
     ```
   - **完整先验上下文包（`--context-file <path.json>`）**：向上兼容扩展，除了 `dictionaries` 外，还可携带无法从源码获取的外部化运行参数说明（`runtime_configs`）与系统角色术语表：
     ```json
     {
       "dictionaries": { "...": "..." },
       "runtime_configs": [
         {
           "key": "login.validatecode.enabled",
           "description": "登录界面是否启用图形验证码校验",
           "default_or_value": "true"
         }
       ]
     }
     ```
3. **在线拉取彻底解耦原则**：
   - 主分析流水线（`run_builder.py`）**不直连业务数据库，也不在线请求业务环境 API**，避免引入数据库连接驱动、内网认证 Token 失效或测试库波动风险。
   - 若项目需要从测试库或字典接口自动同步，应通过外围独立导出脚本生成上述标准 JSON 文件，再作为只读快照传入流水线。

### 4.3 边界红线：系统语义字典 vs 动态业务数据

为了防止把业务库里的“脏数据/实例数据”污染进需求规格文档，必须在规范上划定清晰边界：

| 数据类别 | 判定特征 | 是否允许进入 `DictCatalog` | 产出处理策略 |
| :--- | :--- | :--- | :--- |
| **系统语义枚举字典** | 选项集相对稳定、直接决定页面分支逻辑与测试等价类（如状态、类型、后缀白名单） | **是** | 标记 `[字典快照]` 或 `[仓库枚举]`，用于 SRS 字段说明与测试用例构造 |
| **源码内联选项** | 前端配置或组件源码中直接写明的选项列表 | **是** | 标记 `[源码字面量]` |
| **未解析的字典编码** | 源码引用了 `dict_code`，但所有 Provider 均未命中 | **留白记录** | 标记 `[待补录字典]`，统一汇总至全局缺失清单，**严禁 LLM 推测填充** |
| **动态业务/组织主数据** | 随业务运营持续增删的数据（组织机构树、人员列表、项目清单、业务目录树实例） | **否** | 仅在流程/字段说明中描述其动态来源关系，绝不把数据库行快照写入 SRS |

---

## 五、 上下文注入、Critic 护栏与交付资产分工

### 5.1 Prompt 注入 vs Exporter 后置组装矩阵

直接把全量基线和 30+ 项大字典全部塞进单页 Prompt 会稀释模型注意力并引发截断。推荐采用**“Prompt 轻量化提示 + Exporter 全量落盘”**的分工模型：

| 信息类型 | 单页推理 Prompt（`Investigator`）接收什么 | 单页文档（`features/*.md`）展示什么 | 总览/附录文档展示什么 |
| :--- | :--- | :--- | :--- |
| **工程全局基座 (`ProjectBaseline`)** | 仅接收 `< 500` 字的 `summary_for_prompt` + 本页涉及的 `state_action_index` 提示 | 仅在必要时简述触发的全局前置（如“需先完成登录态与角色鉴权校验”），**不重复抄写通用控件规则** | 生成 **`GLOBAL_BASELINE.md`**：完整呈现全局鉴权/守卫流程、公共组件默认契约、全局 HTTP 拦截与外部部署开关 |
| **小字典（`<= 8` 项）** | 注入**完整枚举项**（帮助 Stage 1 理解业务分支、Stage 2 构造等价类用例） | 在业务字段字典表中**直接内联展开**全部选项及 `[来源标签]` | 同样汇总入全局字典表，保持全系统索引一致 |
| **大字典（`> 8` 项）** | 仅注入**字典中文名 + 总项数 + 前 3~5 个代表样本**（足够构建合法代表值与白名单外逆向用例） | 字段表展示**前 3 项摘要 + 总数 + 跳转锚点**（例：`[字典快照] 共 32 项（如 .doc, .docx, .BJS2 等），详见全局数据字典`） | 生成 **`DATA_DICTIONARY.md`**：完整展开全量字典条目、引用功能页面反查表 |
| **未解析字典编码** | 明确告知模型“仅有编码 `XXX`，无枚举定义，禁止猜测示例值” | 字段表诚实保留编码并标 `[待补录字典]` | 在 `DATA_DICTIONARY.md` 末尾（及 `README.md` 统计中）输出 **未解析字典编码清单（`missing_dicts`）** |

### 5.2 `CriticValidator` 护栏协同

现有 [critic.py](../case_builder/agent/critic.py) 的核心职责是防止“编造不存在的代码行号”与“把内部 UI 状态变量当成用户输入”。接入本方案后，护栏规则做以下轻量协同增强：
1. **源码锚点校验不变**：`business_rules.code_anchor` 中引用的所有源码文件仍必须真实存在于 `observed_files`（或 `ProjectBaseline` 记录的真实基线源锚点集合 `baseline_observed_files`）中。
2. **新增字典来源校验（防幻觉）**：当字段存在未解析的 `dict_code` 时，若大模型在 `form_fields` 或测试用例中擅自编造了不在源码、也不在 `DictCatalog` 中的具体枚举中文名，可由 `CriticValidator` 给出告警或驳回修正。
3. **全量元信息溯源**：在 `FeatureAsset.agent_metadata` 中新增 `baseline_used: bool` 与 `dict_sources: Dict[str, str]`，保证每一份交付 JSON 都可追溯“哪些结论来自代码，哪些来自字典快照”。

### 5.3 升级后的交付目录结构（`output_cases/`）

```text
output_cases/
├── README.md                 # 全系统汇总表（新增全局基线摘要与字典覆盖率统计）
├── GLOBAL_BASELINE.md        # [新增] 全局前置守卫、公共组件默认契约与运行参数说明
├── DATA_DICTIONARY.md        # [新增] 全局数据字典全量附录 + 未解析字典编码清单
├── all_test_cases.json       # 全量强类型结构化 JSON 资产（含全局基线与字典溯源元数据）
├── test_cases_matrix.csv     # 兼容 Excel 的测试用例矩阵
├── run_summary.json          # 本次运行轻量账单（总耗时、Token/重试统计、Critic 首过率与失败摘要）
└── features/                 # 按业务入口拆分的专属 SRS 与 JSON
    └── ...
```

### 5.4 现有代码审视与实现前置约束（避免落地踩坑）

对照当前 `case_builder/` 源码，实施本方案时必须同步遵守以下 5 条工程约束：

1. **Stage 2 用例生成前必须完成字典与静态字段融合**：当前 `investigator.py` 在 `investigate_and_build()` 内部调用 `_generate_stage2_test_cases()`，而 `orchestrator.py` 的 `_merge_deterministic_srs()` 发生在返回之后，导致 Stage 2 看不到静态提取的字段与字典枚举。实施 Phase 1 时，需将 `ui_rules.fields + DictCatalog` 的解析前置到 `investigate_and_build()` 之前（或在进入 Stage 2 前同步回填），确保测试用例生成阶段稳定吃到字典选项。
2. **统一单一 Markdown 渲染路径（旧模板已移除）**：`MarkdownExporter` 已移除旧版 `_render_legacy_srs_markdown`，全系统统一使用 `sub_use_cases` 标准用例模板。字典来源标签（`[字典快照]`/`[待补录字典]`）与 `DATA_DICTIONARY.md` 锚点链接直接面向 `uc.form_fields` 渲染，不再维护双模板兼容逻辑。
3. **`--resume` 断点续跑必须持久化字典引用**：`orchestrator.py` 在 `--resume` 模式下直接从 `all_test_cases.json` 恢复已完成的 `FeatureAsset` 且不重跑静态提取。因此必须在 `FieldDictionaryEntity`（新增可选 `dict_code`）及 `FeatureAsset.agent_metadata.referenced_dict_codes` 中持久化本页引用的字典编码，确保增量运行或续跑时 `DATA_DICTIONARY.md` 与 `missing_dicts` 全量统计不断层。
4. **Phase 0 LLM 浓缩必须懒加载，严禁阻塞 `cli.py scan`**：`cli.py` 执行 `scan` 时也会实例化 `PipelineOrchestrator`。`DictCatalog`（纯本地离线）可随初始化加载，但 `ProjectBaseline` 的工程级 LLM 浓缩必须在 `run_pipeline()` 存在待处理入口时再懒加载触发，保证 `scan` 永远纯本地零成本秒出。
5. **同步清理残留硬编码并放宽通用后缀白名单**：
   - `agent/toolkit.py`：清理 `IGNORE_DIRS` 中的特定历史目录名（如 `"backup-20260916"`），并将 `ALLOWED_EXTS` 补齐 `.md`、`.json`、`.tsx`、`.jsx`，以支持读取公共组件文档、前端配置与多框架组件；
   - `agent/critic.py`：同步扩展 `FILE_REF_REGEX` 后缀范围（纳入 `.md`、`.yml`、`.yaml`、`.json`、`.tsx`、`.jsx`、`.py`、`.go`），防止合法基线锚点被误判；
   - `orchestrator.py`：将 `_format_backend_slices` 中的特定框架方法名过滤（如 `BwResult`）抽象为可配置噪声过滤列表，彻底对齐通用性红线。

---

## 六、 落地实现状态与验收清单

上述三阶段改造均已在 `case_builder/` 中完成落地（可通过 `python -m unittest discover -s case_builder/tests -v` 验证全量单元测试）：

### Phase 1：外部与静态字典闭环 — ✅ 已落地
- `case_builder/knowledge/base.py` 与 `dict_providers.py`：实现 `DictItem`、`DictDefinition`、`RuntimeConfigSpec`、`DictCatalog`、`IDictProvider`、`StaticRepoDictProvider`、`SnapshotDictProvider` 与 `CompositeDictProvider`；
- `case_builder/model/entities.py`、`cli.py`、`orchestrator.py`、`agent/investigator.py`：新增 `--dict-file` 与 Stage 1/2 字典前置融合，在 `agent_metadata` 持久化 `referenced_dict_codes` 与 `dict_sources` 以兼容 `--resume`；
- `case_builder/exporter/markdown_exporter.py`：移除旧版 Markdown 模板，在统一用例模板的 `uc.form_fields` 自动追加来源标签与跳转链接，并生成 `DATA_DICTIONARY.md`（含未解析编码清单）。

### Phase 2：工程全局基座 `ProjectBaseline` — ✅ 已落地
- `case_builder/client/base.py` 与 `vue_adapter.py`：新增 `ProjectBaseline` / `BaselineSourceBundle` 与可选钩子 `discover_baseline_sources` / `extract_project_baseline`（含确定性 `state_action_index` 提取）；
- `case_builder/knowledge/baseline_distiller.py`：实现 Phase 0 一次性 LLM 浓缩与 `.casebuilder/facts.json`（`kind="baseline"`）SHA-256 指纹缓存；
- `case_builder/orchestrator.py`、`agent/toolkit.py`、`agent/critic.py`、`exporter/markdown_exporter.py`：实现 `scan` 零 LLM 懒加载、单页 Prompt 轻量化注入、基线锚点白名单放行、通用后缀清理与 `GLOBAL_BASELINE.md` 导出。

### Phase 3：先验上下文包与文档回写同步 — ✅ 已落地
- `case_builder/cli.py` 与 `orchestrator.py`：支持 `--context-file` 加载 `dictionaries`、`runtime_configs`、`menus` 与 `roles`；
- `case_builder/tests/test_dict_provider.py` 与 `test_project_baseline.py`：补齐 Phase 1~3 全链路单元测试；
- 同步更新 [01-system-architecture-guide.md](01-system-architecture-guide.md)、本文档与 [README.md](../README.md)。

### Phase 4：运行时元数据统一扩展（菜单树 + 角色防幻觉 + 低代码壳穿透）— ✅ 已落地
- **标准内部模型解耦（`case_builder/knowledge/base.py`）**：在 `DictCatalog` 中新增 `MenuNode`、`RoleBinding` 与 `WorkflowSpec`，使下游 `Orchestrator`、`CriticValidator` 与 `MarkdownExporter` 与具体业务系统的表名/架构彻底解耦；
- **双轨零侵入扩展（`case_builder/knowledge/dict_providers.py`）**：
  - **轨道 A（外部快照）**：`--context-file` 平滑支持 `menus`（兼容扁平 `id/parent_id` 列表与嵌套 `children` 树）与 `roles`（兼容 `menu->roles` 映射与角色对象列表），对接任意第三方权限/门户系统零改码；
  - **轨道 B（仓库零配置语义识别）**：`StaticRepoDictProvider` 升级平衡括号 SQL 元组解析器（兼容 `NOW()`/`CONCAT()` 嵌套函数、MySQL `\'` 转义与 `#` 注释），不硬编码表名，支持字典主子表 `dict_id` 外键关联、菜单表限定 `UPDATE` 回放与角色-菜单关联表解析；
- **角色防幻觉与 Critic 纠偏（`agent/investigator.py`、`agent/critic.py`）**：隔离纯源码 `source_corpus`（消除提示词反面示例自投毒）、逐词核查混合参与者与越权角色、放宽工具单次预算至 `8000` 字符、将 Stage 2 纳入 Critic 自修正闭环并注入 `sub_use_cases` 摘要；
- **全栈 Phase 0 基座与增量变更刷新（`knowledge/baseline_distiller.py`、`orchestrator.py`、`cli.py`）**：Phase 0 补齐后端全局横切基座扫描（`@RestControllerAdvice`/安全过滤器/数据权限/`application.yml` 脱敏），支持 `--changed-since <git-ref>` 增量刷新受影响功能模块，并确保 `scan`/`export` 纯离线不触发 `codegraph init`。
