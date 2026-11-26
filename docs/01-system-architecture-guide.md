# 基于代码拓扑图谱的通用端到端功能用例自动构建系统架构设计书

---

## 方案设计宗旨 (Design Principles)

本系统旨在解决复杂异构系统研发中**“代码即资产、代码即文档”**的自动化沉淀问题。

在设计哲学上，系统坚持以下三大原则：
1. **彻底解耦框架与语言（Framework & Language Agnostic）**：无论是 React、Vue、Angular、移动端（Flutter/RN/原生）、小程序，还是各类自研前端/客户端框架，核心系统不绑定任何单一技术栈，全部通过标准 SPI 插件实现。
2. **图谱拓扑定骨架，大模型推理理血肉**：通过 CodeGraph 的代码关系图谱建立 100% 确定性的端到端静态调用切片，大模型仅负责边界推理、业务规则归纳与测试用例结构化生成。
3. **微内核与多大模型路由（Pluggable Gateway）**：底层大模型（开源本地、商业 API、专有中转）纯配置驱动，统一协议接入与输出强类型校验。

---

## 一、 系统全景架构设计 (System Architecture)

系统采用典型的**微内核 + 插件化（Microkernel & SPI）架构**，分为：客户端适配层、拓扑切片层、大模型网关层、资产交付层。

```mermaid
flowchart TD
    classDef client fill:#e0f2fe,stroke:#0284c7,stroke-width:2px,color:#0369a1;
    classDef core fill:#eff6ff,stroke:#1d4ed8,stroke-width:2px,color:#1e3a8a;
    classDef be fill:#fef3c7,stroke:#d97706,stroke-width:2px,color:#92400e;
    classDef llm fill:#f3e8ff,stroke:#9333ea,stroke-width:2px,color:#6b21a8;
    classDef asset fill:#dcfce7,stroke:#16a34a,stroke-width:2px,color:#15803d;

    subgraph ClientLayer ["1. 客户端多技术栈适配层 (Client SPI)"]
        direction TB
        AdapterIF["标准接口: IClientAdapter"]:::client
        ReactPlugin["React / Web 插件"]:::client -.实现.-> AdapterIF
        VuePlugin["Vue / Web 插件"]:::client -.实现.-> AdapterIF
        MobilePlugin["移动端 / 小程序 插件"]:::client -.实现.-> AdapterIF
        CustomPlugin["自研 / 遗留系统 插件"]:::client -.实现.-> AdapterIF
    end

    subgraph Orchestrator ["2. 核心调度微内核 (Pipeline Orchestrator)"]
        direction TB
        Phase0["Phase 0: 全局基座 (ProjectBaseline) + 字典 SPI (IDictProvider)"]:::core --> Scanner["入口与菜单发现器"]:::core
        Scanner --> Normalizer["网络路径与网关归一化器"]:::core
        Normalizer --> Bridge["前后端端点跨层对齐器"]:::core
    end

    subgraph GraphLayer ["3. 代码关系图谱与切片层 (CodeGraph Engine)"]
        direction TB
        GraphDB[(".codegraph/graph.db (SQLite 拓扑图)")]:::be
        Slicer["深度链路切片器 (Graph Slicer)"]:::be --> GraphDB
        GraphDB --> SliceOutput["端到端垂直代码切片 (Context Slice)"]:::be
    end

    subgraph ModelGateway ["4. 统一大模型网关 (LLM Gateway SPI)"]
        direction TB
        ModelIF["标准接口: IModelProvider"]:::llm
        Router["策略路由 (轻量总结 / 深度逻辑推理)"]:::llm --> ModelIF
        CloudModel["商业公有云模型"]:::llm -.-> ModelIF
        PrivateModel["内网私有化 / Ollama / vLLM"]:::llm -.-> ModelIF
        ModelIF --> Validator["Pydantic / JSON Schema 契约校验"]:::llm
    end

    subgraph AssetLayer ["5. 业务资产交付层 (Asset Exporter)"]
        direction TB
        Rules["核心业务规则矩阵"]:::asset
        Cases["功能与测试用例库"]:::asset
        ExportIF["导出适配: Markdown / Excel / Jira / 禅道"]:::asset
    end

    AdapterIF --> Scanner
    Bridge ==> Slicer
    SliceOutput ==> Router
    Validator ==> Rules & Cases
    Rules & Cases --> ExportIF
```

---

## 二、 客户端多技术栈通用抽象机制（Client Adapter SPI）

无论客户端使用的是何种语言或框架，在业务软件架构中，其承担的职责均可归纳为三个抽象动作：
1. **业务入口定义**：路由表、菜单配置、视图组件文件。
2. **界面约束规则**：表单校验规则、组件可见/置灰状态、字段展示与字典映射。
3. **数据通道调用**：发起网络请求（HTTP / RPC / WebSocket）的目标路径与请求方法。

### 2.1 客户端适配器接口定义（Python 抽象基类）
```python
from abc import ABC, abstractmethod
from typing import List, Dict, Any
from pydantic import BaseModel

class ClientEntry(BaseModel):
    """通用的业务入口定义 (如一个菜单项或独立功能页)"""
    entry_id: str
    entry_title: str          # 菜单/功能名称
    route_path: str           # 前端路由/页面标识
    component_path: str       # 关联的视图源码路径
    module: Optional[str] = ""
    is_standalone: bool = False             # 是否为未被路由引用的孤立视图
    consumed_components: List[str] = []     # 已聚合归属的子组件路径列表

class UIRules(BaseModel):
    """从任意客户端代码中提取出的通用业务约束与结构化直通要素"""
    validation_rules: List[str]  # 必填、格式正则、范围约束等
    state_controls: List[str]    # 按钮置灰 (disabled)、显示/隐藏 (v-if/hidden)
    data_mappings: List[str]     # 字典映射 (如 statusMap)、单位/脱敏格式化
    fields: List[FieldSpec] = [] # 结构化字段字典 (直通 SRS)
    actions: List[UIActionSpec] = [] # 结构化按钮与操作清单
    permissions: List[str] = []  # 前端权限标识列表
    aggregated_components: List[str] = [] # 合并提取的子组件相对路径

class NetworkCall(BaseModel):
    """客户端发起的通用网络调用特征"""
    method: str                  # GET / POST / PUT / RPC 等
    path: str                    # 请求路径模板 (如 /api/orders 或 /orders/{id})
    callee_name: str             # 发起调用的函数名

class IClientAdapter(ABC):
    """
    客户端适配器顶层 SPI 接口
    任何前端/客户端框架只需实现此 3 个方法即可接入系统
    """

    @abstractmethod
    def discover_entries(self, client_root: str) -> List[ClientEntry]:
        """从客户端代码库中自动扫描并返回所有业务菜单/入口"""
        pass

    @abstractmethod
    def extract_ui_rules(self, client_root: str, component_path: str) -> UIRules:
        """从具体的视图组件代码中提炼界面约束与显性规则"""
        pass

    @abstractmethod
    def extract_network_calls(self, client_root: str, component_path: str) -> List[NetworkCall]:
        """提炼该页面组件触发的网络请求特征"""
        pass

    def discover_baseline_sources(self, client_root: str) -> BaselineSourceBundle:
        """可选：定位工程级路由守卫、全局状态、公共组件及配置文件 (详见 03 文档)"""
        return BaselineSourceBundle()

    def extract_project_baseline(self, client_root: str) -> ProjectBaseline:
        """可选：确定性提取全局基线与 state_action_index 索引"""
        ...
```

> **全局基座与外部字典扩展**：除单页提取外，系统提供 Phase 0 工程全局基座（`BaselineDistiller` + 指纹缓存）与先验字典插件（`IDictProvider`：`StaticRepoDictProvider` / `SnapshotDictProvider` / `CompositeDictProvider`），支持产出 `GLOBAL_BASELINE.md` 与 `DATA_DICTIONARY.md`，详见 [工程全局基座与外部先验字典 SPI 扩展设计方案](03-global-baseline-and-dict-spi.md)。

### 2.2 插件注册机制（微内核挂载）
```python
class ClientAdapterRegistry:
    """插件注册中心"""
    _adapters: Dict[str, IClientAdapter] = {}

    @classmethod
    def register(cls, framework_name: str, adapter: IClientAdapter):
        cls._adapters[framework_name.lower()] = adapter

    @classmethod
    def get(cls, framework_name: str) -> IClientAdapter:
        adapter = cls._adapters.get(framework_name.lower())
        if not adapter:
            raise ValueError(f"未注册的客户端技术栈插件: {framework_name}，请先实现 IClientAdapter 并挂载！")
        return adapter
```

> **扩展说明与粒度收敛策略**：当项目是 React 时加载 `ReactAdapter`，当是 Vue 时加载 `VueAdapter`，当是原生 App 时加载 `MobileAdapter`。调度微内核只面对 `IClientAdapter` 编程，彻底解耦。`VueAdapter` 默认采用**菜单优先 + 子组件 Import 聚合**策略：主菜单自动吸收其引用的表单/弹窗子组件（记录于 `consumed_components`），避免弹窗碎片化；未被路由引用的 `demo*`/`test*` 默认过滤，真孤立视图标记 `is_standalone=True` 并由 `--include-standalone` 控制是否导出。

---

## 三、 网络通信与 API 网关通用对齐机制

客户端与服务端解耦通信时，最常见的阻断是**网关前缀与路由别名（Path Mismatch）**。

```mermaid
flowchart LR
    Client["客户端调用路径<br/>(/orders/create)"] --> Normalizer["网络路径归一化引擎"]
    Normalizer --> PatternA["模式 A: 原始路径 (/orders/create)"]
    Normalizer --> PatternB["模式 B: 网关前缀拼接 (/api/v1/orders/create)"]
    Normalizer --> PatternC["模式 C: 环境变量替换 (/prod-api/orders/create)"]
    
    PatternA & PatternB & PatternC --> Matcher["CodeGraph 路由匹配器"]
    Matcher ==> Route["后端真实 Route 节点"]
```

### 3.1 通用网关归一化引擎
```python
class PathNormalizer:
    """通用网络路径归一化器：用于抹平网关前缀、环境前缀与版本号差异"""
    
    def __init__(self, global_prefixes: List[str] = None):
        # 常见网关前缀集合，可通过配置文件动态传入
        self.prefixes = global_prefixes or ["/api/v1", "/api", "/prod-api", "/dev-api", "/gateway"]

    def generate_candidate_paths(self, raw_path: str) -> List[str]:
        cleaned = "/" + raw_path.strip().strip("/")
        candidates = {cleaned}

        # 1. 尝试去除已有前缀
        for p in self.prefixes:
            if cleaned.startswith(p):
                candidates.add(cleaned[len(p):])

        # 2. 尝试追加常见前缀
        for p in self.prefixes:
            candidates.add(f"{p}{cleaned}")

        return list(candidates)
```

---

## 四、 基于 CodeGraph 的后端图谱切片引擎

后端依托 CodeGraph 的拓扑图数据库（`.codegraph/graph.db`），无论后端是 Java、Go、Python 还是 C#，均依托其统一的图模型：
* **节点（Nodes）**：`route`, `class`, `method`, `interface`, `constant` 等。
* **关系（Edges）**：`calls`, `references`, `implements`, `contains`。

```mermaid
sequenceDiagram
    participant Normalizer as 归一化对齐器
    participant Slicer as 图谱切片器 (Graph Slicer)
    participant SQLite as .codegraph/graph.db
    participant FS as 源码文件系统

    Normalizer->>Slicer: 提供候选 API 路径列表 (如 ['/api/orders', '/orders'])
    Slicer->>SQLite: 匹配 Route 节点 (kind = 'route')
    SQLite-->>Slicer: 返回 Route 节点与绑定的 Controller Method
    Slicer->>SQLite: 递归 CTE 追溯 calls/references (Depth <= 4)
    SQLite-->>Slicer: 返回 Controller -> Service -> DAO -> XML/SQL 全链路符号元数据
    Slicer->>FS: 根据行号范围 (start_line, end_line) 读取源码片段
    Slicer-->>Normalizer: 返回组装好的《端到端垂直代码切片》
```

### 4.1 通用后端切片查询算法（递归 CTE）
```sql
-- 通用后端调用链路递归抽取算法 (适用于任意后端语言)
WITH RECURSIVE call_tree(node_id, depth) AS (
    -- 起点: 目标 Controller / API Handler 节点
    SELECT target, 0 
    FROM edges 
    WHERE source = :route_node_id AND kind = 'references'
    
    UNION ALL
    
    -- 向下遍历调用边 (calls) 与实现边 (references/implements)
    SELECT e.target, ct.depth + 1
    FROM edges e
    JOIN call_tree ct ON e.source = ct.node_id
    WHERE e.kind IN ('calls', 'references', 'implements') 
      AND ct.depth < 4
)
SELECT DISTINCT 
    n.id, 
    n.kind, 
    n.name, 
    n.file_path, 
    n.start_line, 
    n.end_line, 
    ct.depth
FROM call_tree ct
JOIN nodes n ON ct.node_id = n.id
ORDER BY ct.depth ASC;
```

---

## 五、 统一大模型网关与强类型资产契约（Model Gateway SPI）

用户拥有多种模型（商业 API、开源内网、自定义网关）。大模型适配层的核心不在于写死某种模型，而在于**定义统一的调用契约与输出强类型模式（Schema Enforcement）**。

### 5.1 统一模型提供商接口（IModelProvider）
```python
class IModelProvider(ABC):
    """大模型提供商统一接口"""

    @abstractmethod
    def complete(self, system_prompt: str, user_prompt: str, temperature: float = 0.2) -> str:
        """接收标准 Prompt，返回模型推理文本"""
        pass
```

### 5.2 统一配置支持（OpenAI 兼容协议作为通用底座）
由于当前几乎所有大模型框架（Ollama, vLLM, DeepSeek, 阿里云百炼, OneAPI, OpenAI）均全面兼容 `/v1/chat/completions` 协议，因此我们提供一套通用的通用适配实现：

```python
import requests

class UniversalOpenAICompatibleProvider(IModelProvider):
    """通用兼容协议提供商：适用于 95% 以上的商业与私有化模型"""
    
    def __init__(self, base_url: str, api_key: str, model_name: str, timeout: int = 360):
        self.endpoint = f"{base_url.rstrip('/')}/chat/completions"
        self.api_key = api_key
        self.model_name = model_name
        self.timeout = timeout

    def complete(self, system_prompt: str, user_prompt: str, temperature: float = 0.2,
                 max_tokens: int = 16384, reasoning_effort: Optional[str] = None) -> str:
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}"
        }
        payload = {
            "model": self.model_name,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            "temperature": temperature,
            "max_tokens": max_tokens
        }
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
        # 遇 ReadTimeout 或 502/504 网关超时时，自动降级 reasoning_effort='low' 重试一次
        ...
```

---

## 六、 领域核心资产模型与两阶段交付（Domain Asset Model & SRS Upgrade）

系统最终沉淀的不只是“规则 + 用例清单”，而是面向需求资产沉淀的**标准功能需求规格说明书（SRS）+ 可追溯验收用例库**：

1. **四类标准场景子用例（`SubUseCaseSpec`）**：自动按页面形态拆分（如既有列表又含弹窗的页面拆为 `LIST` + `FORM`，另有 `CUSTOM_PAGE` 与 `BACKGROUND`），每个子用例遵循顺排 `1 系统操作流程/审批流程`、`2 规则与约束`、`3 功能及数据权限`、`4 非功能性需求` 结构，并在复杂分支/多角色流转时自动生成 Mermaid 流程图。
2. **技术溯源后置为附录（确定性直通 + LLM 归纳）**：
   * **附录 A**：`ApiContractEntity`（后端接口契约与实证类型）与 `TableSchemaEntity`（`GraphSlicer._extract_table_schemas` 从 MyBatis XML / Entity 确定性提取的库表与主外键/审计列）。
   * **附录 B**：`BusinessRuleEntity`（带 `related_action`、`code_anchor`、`VALIDATION/PERMISSION/STATE_MACHINE/CALCULATION/EXCEPTION`）与 `TestCaseEntity`（带 `related_rules` 实现用例到规则的双向追溯）。
   * **附录 C**：`agent_metadata` 智能体实证统计（源码实证 vs 契约推演、迭代轮次、工具补查轨迹）。
3. **两阶段生成策略（`--mode full | srs`）**：Stage 1 专注高保真 SRS 需求规格生成，并与静态/图谱确定性提取要素在 `PipelineOrchestrator._merge_deterministic_srs` 中差集直通合并；`--mode full` 下再进入 Stage 2 基于 Stage 1 资产生成可追溯测试用例，`--mode srs` 则跳过 Stage 2 以加速纯需求文档沉淀。

```mermaid
classDiagram
    class SubUseCaseSpec {
        +String use_case_name
        +String scene_type (FORM | LIST | CUSTOM_PAGE | BACKGROUND)
        +Boolean need_flowchart
        +String flow_mermaid
        +List~UseCaseFlowStep~ flow_steps
        +List~FormFieldSpec~ form_fields
        +List~ListColumnSpec~ list_columns
        +List~FilterConditionSpec~ filters
        +List~ButtonLogicSpec~ buttons
        +String permissions
        +String non_functional_reqs
    }

    class TableSchemaEntity {
        +String table_name
        +String entity_name
        +String primary_key
        +List~String~ key_columns
        +String constraints
        +String source_anchor
    }

    class ApiContractEntity {
        +String endpoint
        +String purpose
        +String request_params
        +String response_schema
        +String error_handling
        +String grounding_type (源码实证 | 契约推演)
    }

    class BusinessRuleEntity {
        +String rule_id
        +String rule_type (VALIDATION | PERMISSION | STATE_MACHINE | CALCULATION | EXCEPTION)
        +String tier (CLIENT_UI | BACKEND_SERVICE)
        +String related_action
        +String code_anchor
        +String description
    }

    class TestCaseEntity {
        +String case_id
        +String type (POSITIVE | NEGATIVE | BOUNDARY | SECURITY)
        +String title
        +String pre_condition
        +String input_and_steps
        +String expected_ui
        +String expected_db
        +List~String~ related_rules
    }

    class FeatureAsset {
        +String feature_name
        +String menu_path
        +String api_endpoint
        +String summary
        +List~SubUseCaseSpec~ sub_use_cases
        +AccessControlSpec access_control
        +List~TableSchemaEntity~ table_schemas
        +List~ApiContractEntity~ api_contracts
        +List~BusinessRuleEntity~ business_rules
        +List~TestCaseEntity~ test_cases
        +Dict agent_metadata
    }

    FeatureAsset "1" *-- "many" SubUseCaseSpec
    FeatureAsset "1" *-- "many" TableSchemaEntity
    FeatureAsset "1" *-- "many" ApiContractEntity
    FeatureAsset "1" *-- "many" BusinessRuleEntity
    FeatureAsset "1" *-- "many" TestCaseEntity
```

### 6.1 大模型产出物强契约定义（两阶段 JSON Schema 示例）

为防止长文档单次生成截断，当前实现将大模型输出拆分为 **Stage 1（SRS 需求规格资产，见 `AGENTIC_SYSTEM_PROMPT`）** 与 **Stage 2（可追溯验收测试用例，见 `TESTCASE_SYSTEM_PROMPT`，`--mode srs` 时跳过）**，并在代码层通过 Pydantic 模型（`case_builder/model/entities.py`）强校验：

#### Stage 1：功能需求规格资产（`status = "READY"`）
```json
{
  "status": "READY",
  "feature_name": "项目工程类型",
  "menu_path": "/pzgl/xmlx",
  "api_endpoint": "POST /pzgl/pzglXmlx/save.do",
  "summary": "用于维护项目工程类型基础配置，支持查询、新增、编辑、删除与数据收集跳转。",
  "sub_use_cases": [
    {
      "use_case_name": "新增与编辑项目工程类型",
      "description": "维护项目工程类型的名称与编码，并校验全局唯一性。",
      "actors": "系统管理员、部门领导、普通工作人员",
      "priority": "高",
      "pre_condition": "用户已登录并具备配置管理权限",
      "post_condition": "保存成功后关闭弹窗并刷新列表",
      "need_flowchart": false,
      "flow_mermaid": "",
      "flow_steps": [
        {
          "step_no": 1,
          "actor": "用户",
          "system_behavior": "填写名称与编码并点击保存",
          "business_rule": "名称与编码均必填且全局唯一"
        }
      ],
      "scene_type": "FORM",
      "form_fields": [
        {
          "label": "名称",
          "widget_type": "文本输入框",
          "business_rule": "必填，最大长度40字符，全局唯一"
        }
      ],
      "buttons": [
        {
          "name": "保存",
          "logic": "校验必填与唯一性后提交保存并刷新列表"
        }
      ],
      "case_business_rules": "编辑时唯一性校验排除当前记录自身。",
      "permissions": "管理员查看全部；部门领导查看本部门；普通用户查看本人创建。",
      "non_functional_reqs": "保存与更新均记录操作日志。"
    }
  ],
  "access_control": {
    "roles_or_permissions": ["管理员 -> 全部数据", "部门领导 -> 本部门数据"],
    "data_scope": "按角色分级隔离"
  },
  "table_schemas": [
    {
      "table_name": "t_pzgl_xmlx",
      "entity_name": "PzglXmlx",
      "primary_key": "id",
      "key_columns": ["id", "name", "code", "dept_id", "create_time"],
      "constraints": "名称与编码应用层唯一校验，含审计字段",
      "source_anchor": "PzglXmlx.xml"
    }
  ],
  "api_contracts": [
    {
      "endpoint": "POST /pzgl/pzglXmlx/save.do",
      "purpose": "新增项目工程类型",
      "request_params": "name(必填,最大40), code(必填,英文数字)",
      "response_schema": "操作成功/失败状态",
      "error_handling": "重名/重码时抛出业务校验异常",
      "grounding_type": "源码实证"
    }
  ],
  "business_rules": [
    {
      "rule_id": "BR_001",
      "rule_type": "VALIDATION",
      "tier": "BACKEND_SERVICE",
      "related_action": "新增 / 编辑",
      "code_anchor": "PzglXmlxAppService.java:73-83",
      "description": "项目工程类型名称与编码必须全局唯一，编辑时排除自身。"
    }
  ]
}
```

#### Stage 2：可追溯验收测试用例（`--mode full` 时触发）
```json
{
  "test_cases": [
    {
      "case_id": "TC_001",
      "type": "POSITIVE",
      "title": "合法名称与编码新增项目工程类型成功",
      "pre_condition": "用户已登录且具备新增权限，名称与编码未被占用",
      "input_and_steps": "点击新增按钮，输入唯一名称与英文数字编码，点击保存",
      "expected_ui": "弹出保存成功提示，弹窗关闭，列表刷新显示新增记录",
      "expected_db": "t_pzgl_xmlx 新增一条记录并自动写入所属部门、创建人与创建时间",
      "related_rules": ["BR_001"]
    }
  ]
}
```

---

## 七、 实施与落地指引

1. **统一索引**：在包含各端代码的根目录运行 `npx @colbymchenry/codegraph index`，生成基础拓扑图库。
2. **挂载客户端适配器**：根据当前项目的实际技术栈，挂载对应的 `IClientAdapter` 实现类。
3. **注入模型配置**：在网关中配置你的目标模型 `base_url`、`api_key` 和 `model_name`。
4. **触发全链路分析**：输入目标功能入口名称，系统自动完成“客户端发现 $\rightarrow$ 网关前缀对齐 $\rightarrow$ 后端调用切片 $\rightarrow$ 大模型规则归纳 $\rightarrow$ 用例库导出”全流程。
