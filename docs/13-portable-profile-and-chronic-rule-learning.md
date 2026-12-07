# 便携式极简规则层、内核去定制化与 Error-Driven 闭环方案（附 RuoYi 隔离实验基准）

> **文档状态**：修订定稿（2026-12-06）  
> **架构定位**：脱离存量代码惯性、基于第一性原理收敛的极简工程方案。拒绝为新框架堆砌重型适配器，拒绝在配置文件中引入重型状态机或自动改盘黑盒；通过 **“通用图谱底座 + 存量加速层冻结 + 证据区间诚实性 + 4 字段扁平规则 + 离线诊断分桶”** 承接无限的企业项目定制化需求，并以开源项目 **RuoYi（`RuoYi-Vue` + `RuoYi-Vue3`）** 作为公开、可复现的最小隔离实验靶场。

---

## 一、核心架构决策（第一性原理拍板）

企业项目的历史包袱、自定义封装与团队规范是无穷无尽的，智能体时代的逆向工程引擎不能沿用“每个框架写一套解析器 + 靠 Prompt 打补丁”的旧范式。系统确立以下四项核心拍板：

### 1. 多语言与适配器策略：**重图谱、薄通用、`VueAdapter` 冻结为存量加速层**
- **绝不规划重型框架适配器全家桶**：不编写 `ReactAdapter`、`AngularAdapter`、`FlutterAdapter` 等高维护成本解析器。
- **通用底座承接 80%+ 栈**：后端全语言（Java / Go / Python / Rust / C# / Node）与现代前端/跨端（React / Next.js / Tauri / Electron）统一由 **`CodeGraph`（符号 + 调用链 + `client→server` 跨层边）+ `GenericClientAdapter` + Agent 只读工具**承接。
- **`VueAdapter` 立即冻结为存量加速层**：保留其对老旧 Vue 2/3 企业项目与 4 套黄金基准（`golden_fixtures`）的兼容与提速价值，**禁止再向其新增项目级特化逻辑**；凡可由 `CodeGraph` / 通用 AST / Phase 0 接管的能力逐步下沉至通用底座。

### 2. 企业定制硬拆两层：**结构事实 vs 语义规范**
| 企业定制类型 | 典型示例 | 承载层 | 校验与演进方式 |
| :--- | :--- | :--- | :--- |
| **A. 结构性方言**（代码如何组织与连接） | 自定义 API 封装 `post()`、非标 SQL 字典/菜单表、自定义字典函数 `useDict()`、网关前缀 `/gw`、未调用辅助模块 `workflow.js` | **Phase 0 编译事实层**<br>`.casebuilder/facts.json` + 极简 `.casebuilder.yml` | 绑定源码 `SHA256[:12]` + 确定性程序验真（文件/路由/字面量实存），源码改动自动失效重编 |
| **B. 语义与业务规范**（企业如何解读与验收） | `@Log` / `@OperateLog` 属审计元数据而非业务风险、`@DataScope` 隐式数据权限口径、BA 团队专属粒度/措辞规范 | **扁平规则层**<br>`.casebuilder/rules.yml` + 共享目录 `rules/*.yml` | 唯一极简 **4 字段 YAML**（`id` / `role` / `when` / `text`），进入 Git 版本控制，每角色硬上限 **≤ 10 条** |

### 3. 视野误杀治本方案：**证据区间诚实性（栈无关），清空内核硬编码**
此前在 `semantic_verifier.py` 中硬编码 Vue `<template>` 正则与 `:disabled` 条款，本质上是**裁判不知道自己存在视野盲区**，把“未看到的区段”武断当成了“代码里不存在”。
- **裁判可见区间（Judge-visible spans）与未观察区间声明**：按当前核验任务（`_VerificationTask`）实际送入 Payload 的源码行号集合对比磁盘文件总行数，生成裁判级区间声明（例如 `src/views/system/user/index.vue: judge-visible L140-260 / total 380; unobserved: L1-139, L261-380`），避免把调查员已读但未送入当前裁判批次的区间误算为“已完整观察”。
- **区分“直接冲突”与“缺失证伪”（防裁判变软）**：
  - **直接冲突**：当展示的源码片段中存在明确反向逻辑（如边界条件写反、状态流转/权限拦截/异常码明显冲突）时，**必须判 `CONTRADICTED`**，不得以文件存在未观察区间为由赦免；
  - **缺失证伪**：仅当需要断言“**代码未实现/未配置某能力**”（如按钮未做 `:disabled` 置灰、未做鉴权、无某校验），而相关文件存在未观察行区间或未包含被调符号时，严禁按“未见到即不存在”判 `CONTRADICTED`，须判 `UNVERIFIABLE` 并指明缺失区间。
- **可选加速钩子**：若存量加速层（如 `VueAdapter`）希望顺手补送关键模板片段，仅通过 `IClientAdapter.extract_verification_context()` 填入 `EvidenceContext.supplemental_context`；`semantic_verifier.py` 零正则、零框架名硬编码，且在无命中规则时保持 System Prompt **0 字符追加**，并在微批二分拆解中透传已匹配的 `judge` 规则与 `dialect_profile`。

### 4. “扫描 → 反馈 → 再扫描”闭环：**Error-Driven Harness 离线诊断，拒绝黑盒自动改盘**
放弃容易引发震荡和盲推副作用的“自动写入 + 自动衰减状态机”，采用工业界最稳健的 **Harness-First 分桶闭环**：
- `code2req learn` 做成**秒级只读、纯结构化信号诊断报告器**（输出 `output_cases/learn_report.md`，绝不静默篡改配置，也不内嵌任何栈/注解关键词硬编码）；
- 严格按 **A（缺上下文/工具盲区）> B（裁判标尺偏差）> C（模型习惯）** 分三桶归因：
  - **桶 A**：明确归口到引擎/适配器/Phase 0 修复，**严禁用 Prompt 规则掩盖工具缺陷**；
  - **桶 B**：附 2～3 组真实 `(规则断言 | 源码原句 | 裁判驳回理由)` 对账样本 + 唯一 ID 且按实证源码后缀派生的 4 行 `role: judge` 规则骨架，供工程师 30 秒拍板；
  - **桶 C**：附唯一 ID 且按实证源码后缀派生的 4 行 `role: writer` 规则骨架，工程师补充一句项目规范粘贴进 `.casebuilder/rules.yml` 后，用 `all --include` 抽跑 2～3 个错题页即可验证实效。

---

## 二、总体数据流全景

![双层记忆与闭环规则学习数据流全景图](assets/portable-profile-dataflow.svg)

---

## 三、极简契约设计（预计核心净增 < 180 行代码）

### 3.1 唯一规则 Schema（`case_builder/rules/`）

放弃多层 `extends` 继承树和复杂状态机，全系统只保留**一种极简 4 字段规则**：

```python
class RuleCondition(LLMBaseModel):
    ext: List[str] = Field(default_factory=list)   # 命中任一文件后缀，如 [".vue"]
    regex: str = ""                                # 命中当前页 source_corpus 正则
    scope: str = "*"                               # "*" 全局，或路由/路径前缀/路径段


class ProjectRule(LLMBaseModel):
    id: str                                        # 全局唯一标识；同 id 后者覆盖前者
    role: Literal["writer", "judge"]               # writer=仅注入 Investigator；judge=仅注入 SemanticVerifier
    when: RuleCondition = Field(default_factory=RuleCondition)
    text: str = ""                                 # <= 80 字凝练规则；设为空串 "" 表示精准禁用共享规则
```

### 3.2 两级扁平加载与零噪音按需匹配

1. **两级叠加与环境隔离（零 `extends` 配置负担）**：
   - **共享层**：引擎内置 `case_builder/rules/*.yml` + 用户/团队共享目录 `~/.casebuilder/rules/*.yml`；
   - **隔离开关契约**：`all` 与 `learn` 子命令统一支持 `--no-user-rules`，且支持环境变量 `CASEBUILDER_NO_USER_RULES=1`（命中任一即跳过 `~/.casebuilder/rules/*.yml`；单测与隔离基准默认启用此隔离以保证可复现性）；
   - **项目私有层**：目标仓 `.casebuilder/rules.yml`（随仓库走 Git，同 `id` 覆写共享层，设 `text: ""` 即可禁用某条共享规则）。
2. **匹配与预算约束**：
   - `RuleCondition` 多条件之间为严格 **AND 语义**（`ext` 且 `regex` 且 `scope`）；共享层规则必须至少声明 `ext` 或高特异 `regex`（禁止空 `when` 污染跨栈项目），仅项目私有 `.casebuilder/rules.yml` 允许空 `when` 作为全项目规范；
   - `scope` 匹配语义：当 `scope` 非 `"*"` 时，先做路径分隔符与大小写规范化；若以 `"/"` 开头则按 `route_path` 或仓库相对路径前缀匹配，否则匹配规范化路径段或组件/关联文件路径前缀（例如 `system/user` 仅匹配 `system/user` 路径段或前缀，不误伤 `user_profile`）；
   - **未命中条件时 0 字符注入**（跑 Rust/Tauri 或 Python 仓库时，Prompt 中绝不出现一个字的 Vue/Java 规则）；
   - 规则按确定性键排序（`writer` 按优先级/ID，`judge` 按 `id`），每个角色每页最多注入 **10 条**，且不超过字符硬上限（`writer <= 1000`、`judge <= 800`）；`writer` 规则按首包已观测上下文匹配且绝不混入 `source_corpus`，本页实际生效规则 ID 记入 `agent_metadata["applied_rules"]`。

**规则文件示例（`.casebuilder/rules.yml` 或共享层）：**
```yaml
- id: java_audit_annotation_not_biz_risk
  role: judge
  when: { ext: [".java"], regex: "@(?:OperateLog|Log)\\b" }
  text: "仅依据控制流、边界校验与权限拦截判定矛盾；严禁仅凭 @Log/@OperateLog 审计注解否定删除/不可逆操作的业务风险描述。"

- id: ruoyi_datascope_implicit_filter
  role: writer
  when: { ext: [".java"], regex: "@DataScope\\b" }
  text: "带 @DataScope 注解的查询方法默认受部门/角色数据权限过滤约束，请结合源码注解参数在查询规则中如实说明。"
```

### 3.3 核心模块瘦身清单

| 模块 | 改造内容 |
| :--- | :--- |
| **`case_builder/agent/critic.py`** | `ObservedSourceIndex` 新增基于文件总行数与观察区间计算未观察区间的辅助方法，并按当前裁判可见区间输出“直接冲突 vs 缺失证伪”约束。 |
| **`case_builder/agent/semantic_verifier.py`** | **删除**硬编码的 `_extract_ui_template_context` 正则及 Prompt 中的 Vue `:disabled` / Java `@OperateLog` 条款；在 Payload 中注入裁判级未观察区间声明与可选 `ctx.supplemental_context`；按 `when` 拼接命中的 `role: judge` 规则（每页最多 10 条且 `<= 800` 字，微批二分透传，无命中 0 字符）。 |
| **`case_builder/agent/investigator.py`** | 按 `when` 拼接命中的 `role: writer` 规则至初始提示词（每页最多 10 条且 `<= 1000` 字，不混入 `source_corpus`）；门禁驳回含语义矛盾时顺带记录至多 3 条 `rejected_samples`（含首轮 `rule_claim`、锚点/源码原句与驳回理由），便于产后对账；`_finalize()` 落盘 `applied_rules`。 |
| **`case_builder/client/base.py` & `vue_adapter.py`** | `IClientAdapter` 新增可选钩子 `extract_verification_context(...) -> str`；`VueAdapter` 冻结不再新增项目特化，可配置化共享目录与未调用辅助模块名单。 |
| **`case_builder/profile/learner.py` & `cli.py`** | `cli.py` 新增 `--no-user-rules`（响应 `CASEBUILDER_NO_USER_RULES`）与只读诊断子命令 `code2req learn --assets output_cases/all_test_cases.json`，纯结构化信号聚出 `>= 3` 页高频错（含「首败→修通」与终败），输出 A/B/C 分桶诊断报告 `output_cases/learn_report.md`。 |

---

## 四、公开隔离实验基准：RuoYi（`RuoYi-Vue` + `RuoYi-Vue3`）

在动手大规模重构前，先在公开、完全可复现的 **RuoYi** 仓库上执行三组最小隔离实验，用真实数据锚定每一个架构决策。

### 4.1 为什么选 RuoYi 作为标准靶场
RuoYi 天然覆盖了企业全栈逆向工程的 4 类核心考题：
1. **动态菜单路由**：`RuoYi-Vue3` 的 `src/router/index.js` 仅含公共路由，核心业务菜单全部存放在 `sql/ry_*.sql` 的 `sys_menu` 表中（直击 `VueAdapter` 加速层 vs `Generic + Phase 0` 边界）；
2. **项目自定义字典方言**：前端广泛使用 `useDict("sys_normal_disable")` 等 Composable（不在内置字典函数清单中，直击 `code2req profile` 零代码探测）；
3. **按钮禁用与审计切面**：前端含 `:disabled="single"`、`v-hasPermi="['system:user:edit']"`，后端 Controller 全量挂有 `@Log(title=..., businessType=...)`（直击“证据区间诚实性 + 4 字段规则”能否替代内核硬编码）；
4. **企业级隐式拦截规范**：`SysUserServiceImpl` / `SysRoleServiceImpl` / `SysDeptServiceImpl` 均带有 `@DataScope` 切面（直击项目语义规范层价值）。

### 4.2 靶场一键搭建
```bash
mkdir -p ~/benchmarks/ruoyi-bench && cd ~/benchmarks/ruoyi-bench
git clone --depth 1 https://github.com/yangzongzhuan/RuoYi-Vue.git .
rm -rf ruoyi-ui
git clone --depth 1 https://github.com/yangzongzhuan/RuoYi-Vue3.git ruoyi-ui
codegraph init
```

### 4.3 固定 5 页实验样本（4 类典型场景 + 1 页金丝雀）

| 序号 | 前端页面（`ruoyi-ui/` 相对路径） | 后端对应核心实现 | 角色与测试目标 |
| :---: | :--- | :--- | :--- |
| 1 | `src/views/system/user/index.vue` | `SysUserController` / `SysUserServiceImpl` | **综合压力页**：`:disabled="single"`、`v-hasPermi`、多接口、`@DataScope`、导入导出 |
| 2 | `src/views/system/dept/index.vue` | `SysDeptController` / `SysDeptServiceImpl` | **树形校验页**：删除前置校验、`@Log` 审计注解、`@DataScope` |
| 3 | `src/views/system/role/index.vue` | `SysRoleController` / `SysRoleServiceImpl` | **多关联页**：角色状态切换、授权子页（`authUser.vue` / `selectUser.vue`） |
| 4 | `src/views/system/dict/index.vue` | `SysDictTypeController` / `SysDictDataController` | **方言探测页**：`useDict("sys_normal_disable")` + 子抽屉 `./detail` |
| 5 | `src/views/system/post/index.vue` | `SysPostController` / `SysPostServiceImpl` | **金丝雀对照组**：标准 CRUD，专门检验加规则后是否引入副作用/退化 |

### 4.4 三组隔离对照实验步骤与命令

> 注：所有隔离实验均应隔离本机全局规则（`CASEBUILDER_NO_USER_RULES=1` 或 `--no-user-rules`），并在跑 `all` 前先通过 `audit` 输出确认精确的入口名称/路径，确保 Exp 1a、Exp 1b、Exp 3a、Exp 3b 实际执行的页面数量与目标页集合完全一致，避免 `--include` 子串误纳入子路由或衍生页导致耗时失真。

#### 实验 1（Exp 1）：实测 `VueAdapter` 加速层的真实 ROI
屏蔽一切规则层改动，先摸清现状下 `vue` 加速层与 `generic` 通用层在 RuoYi 上的真实差距：

```bash
# 1a. 离线全仓体检对照（0 LLM），并顺便核对目标 5 页对应的精确入口标识
python run_builder.py audit --project ~/benchmarks/ruoyi-bench --framework vue --include-standalone --output ~/benchmarks/ruoyi-bench/audit_vue.json
python run_builder.py audit --project ~/benchmarks/ruoyi-bench --framework generic --output ~/benchmarks/ruoyi-bench/audit_generic.json

# 1b. 裸跑固定 5 页（先不写入方言配置，保持 Exp 1a 与 Exp 1b 输入条件纯净）
CASEBUILDER_NO_USER_RULES=1 python run_builder.py all --project ~/benchmarks/ruoyi-bench --framework vue --include-standalone \
  --include "system/user/index,system/dept/index,system/role/index,system/dict/index,system/post/index" \
  --output ~/benchmarks/ruoyi-bench/out_exp1_vue --workers 2

CASEBUILDER_NO_USER_RULES=1 python run_builder.py all --project ~/benchmarks/ruoyi-bench --framework generic \
  --include "user/index,dept/index,role/index,dict/index,post/index" \
  --output ~/benchmarks/ruoyi-bench/out_exp1_generic --workers 2

# 1c. 单独观察 Phase 0 探测输出（仅做诊断记录，不混入 Exp 1 对比）
python run_builder.py profile --project ~/benchmarks/ruoyi-bench --offline
```

#### 实验 2（Exp 2）：真实轨迹 A / B / C 根因分桶
直接检查 `out_exp1_vue/all_test_cases.json`、`out_exp1_vue/drafts/` 与 `out_exp1_generic/` 中的每一条 `critic_history` 驳回和 `semantic_verdicts`（`CONTRADICTED` / `UNVERIFIABLE`），逐条归入三桶：
- **A 桶（视野/工具缺口）**：如 `useDict` 未解析、动态菜单未挂接、切片截断丢失目标方法；
- **B 桶（裁判标尺误杀）**：如仅凭事件函数反推 `:disabled`、或将 `@Log` 误解为业务风险；
- **C 桶（模型编写/锚定习惯）**：如多段行为合并单规则、遗漏 `@DataScope` 数据范围说明。

> **实验判定门禁**：若 A 桶占比 > 50%，优先加固 Phase 0 探测与证据切片；只有确认存在稳定重复的 B/C 桶错因，才按最小集合提炼进 `.casebuilder/rules.yml`。

#### 实验 3（Exp 3）：内核去硬编码 + 证据区间诚实性（3a）与极简 `rules.yml` 验证（3b）
按本文第三章完成最小代码改造后（剥离 `semantic_verifier.py` 硬编码、加入裁判级未观察区间声明、启用扁平 `rules.yml`），拆分为 **3a（无项目规则，仅验内核去硬编码 + 区间诚实性）** 与 **3b（在 3a 基础上加入最小 `rules.yml`）**，使用同一模型重跑同 5 页：
```bash
# Exp 3a：内核去硬编码 + 证据区间诚实性（不挂载项目私有 rules.yml，且隔离用户全局规则）
CASEBUILDER_NO_USER_RULES=1 python run_builder.py all --project ~/benchmarks/ruoyi-bench --framework vue --include-standalone \
  --include "system/user/index,system/dept/index,system/role/index,system/dict/index,system/post/index" \
  --output ~/benchmarks/ruoyi-bench/out_exp3a_honest --workers 2

# Exp 3b：在 RuoYi 放入最小 .casebuilder/rules.yml 后重跑同 5 页
CASEBUILDER_NO_USER_RULES=1 python run_builder.py all --project ~/benchmarks/ruoyi-bench --framework vue --include-standalone \
  --include "system/user/index,system/dept/index,system/role/index,system/dict/index,system/post/index" \
  --output ~/benchmarks/ruoyi-bench/out_exp3b_rules --workers 2
```
同时在任意非 Vue/Java 仓库（如 React + Tauri）与 4 套 `golden_fixtures` 上验证零跨栈注入与零回归：
```bash
pytest -q
python run_builder.py audit --golden-dir case_builder/tests/golden_fixtures --fail-on-regression
```

### 4.5 实验结果记录表（已回填 `docs/benchmarks/ruoyi/` 实测数据）

| 实验组 | `audit` 后端命中/抽表 | 总耗时（匹配页数） | 平均轮次 | Critic 首过率 | Critic 终过率 | `SUPPORTED` 占比 | `CONTRADICTED` / 误杀数 | `post` 金丝雀退化 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Exp 1a：`vue` 加速层基线** | 32/36 (115 路由) / 26 页 (21 表) | 397.4s (8 页) | 3.00 | 7/8 (87.5%) | 8/8 (100%) | 125/130 (96.2%) | 0 / 0 | — |
| **Exp 1b：`generic` 通用层基线** | 5/43 (5 路由) / 0 页 (0 表) | 673.9s (7 页) | 6.43 | 6/7 (85.7%) | 7/7 (100%) | 110/110 (100%) | 0 / 0 | — |
| **Exp 3a：去硬编码 + 区间诚实性（无项目规则）** | 32/36 (115 路由) / 26 页 (21 表) | 426.4s (8 页) | 3.50 | 5/8 (62.5%) | 7/8 (87.5%) | 117/123 (95.1%) | 0 / 0 | 0 |
| **Exp 3b：3a + 极简 `.casebuilder/rules.yml`** | 32/36 (115 路由) / 26 页 (21 表) | 381.7s (8 页) | 3.12 | 7/8 (87.5%) | 8/8 (100%) | 129/140 (92.1%) | 0 / 0 | 0 |

> 数据来源：`docs/benchmarks/ruoyi/audit_vue.json`、`audit_generic.json`、`exp1a_vue_run_summary.json`、`exp1b_generic_run_summary.json`、`exp3a_honest_run_summary.json` 与 `exp3b_rules_run_summary.json`。  
> **RuoYi 实测结论**：`VueAdapter` 存量加速层带来 ~1.94x 均页提速与 14.6x 探索耗时下降，而 `GenericAdapter` 靠工具补查仍能达到 100% 终过与实证；去除全部内核栈硬编码后，Exp 3b 在 0 误杀、0 金丝雀退化下拿到四组最快总耗时（`381.7s`）与最高绝对实证规则数（`129` 条）；`exp3b_learn_report.md` 显示残余未证实项 100% 属 A 桶（大颗粒汇总规则触发的切片行截断），不应用 Prompt 规则掩盖，暂降级搁置，优先推进跨栈实证。

### 4.6 跨栈隔离冒烟基准：`WaLiAPI`（Tauri 2 + React + Rust）

在 RuoYi 验证完 Vue + Java 栈零回归后，选用开源桌面项目 **[`fuzhengwei/WaLiAPI`](https://github.com/fuzhengwei/WaLiAPI)**（纯 **Tauri 2 + React TypeScript + Rust**，零 Vue / Java / Spring / MyBatis）执行跨栈隔离冒烟，验证“重图谱薄通用 + 内核零硬编码 + 证据区间诚实性 + 零跨栈规则污染”在全新技术栈上的真实表现。

> **目录结构提醒**：`WaLiAPI` 根目录包含 Tauri 桌面端（`package.json` + `src/pages/*.tsx` + `src/lib/api.ts` + `src-tauri/src/commands/*.rs`），同时存在独立的 `web/` 子目录。运行命令时显式传入 `--client-dir .`，避免前端探测偏到 `web/`。

#### 固定 4 页冒烟样本

| 序号 | 前端页面（`src/pages/`） | 对应 Rust 后端（`src-tauri/src/commands/`） | 测试目标 |
| :---: | :--- | :--- | :--- |
| 1 | `ApiKeysPage.tsx` (47 KB) | `api_key.rs` (17 KB) + `src/lib/keyRules.ts` | **标准 CRUD / 金丝雀**：表单校验、密钥规则、前端独立规则库 |
| 2 | `ChannelsPage.tsx` (42 KB) | `channel.rs` (24 KB) | **配置与状态流转**：多渠道类型、启停与连通性校验 |
| 3 | `AuthChannelsPage.tsx` (27 KB) | `auth.rs` (64 KB) | **鉴权复杂链路**：OAuth/凭证流转，检验大文件跨函数追踪 |
| 4 | `AppConfigPage.tsx` (22 KB) | `app_config.rs` (86 KB) | **小前端 + 超大 Rust 后端**：压测裁判级 `unobserved_spans` 在大 Rust 文件上的防误杀表现 |

#### 执行命令

```bash
# 0. 克隆并建图
mkdir -p ~/benchmarks && cd ~/benchmarks
git clone --depth 1 https://github.com/fuzhengwei/WaLiAPI.git wali-bench
cd wali-bench
codegraph init

# 1. 0 LLM 体检（核对 --client-dir . 入口识别与 Tauri IPC 跨层边命中率）
python run_builder.py audit --project ~/benchmarks/wali-bench --framework generic --client-dir . \
  --output ~/benchmarks/wali-bench/audit_wali.json

# 2. 4 页零规则裸跑（强制隔离本机全局规则）
CASEBUILDER_NO_USER_RULES=1 python run_builder.py all --project ~/benchmarks/wali-bench --framework generic --client-dir . \
  --include "ApiKeysPage,ChannelsPage,AuthChannelsPage,AppConfigPage" \
  --output ~/benchmarks/wali-bench/out_wali_smoke --workers 2

# 3. 离线只读诊断（4 页小样本使用 --min-pages 2 放大共性信号）
python run_builder.py learn --assets ~/benchmarks/wali-bench/out_wali_smoke/all_test_cases.json --min-pages 2
```

#### 核心观测口径与结果记录表

1. **零跨栈污染**：4 页产物 `agent_metadata.applied_rules` 须全为 `[]`，Prompt 中 0 字符 Vue/Java 规则注入；
2. **通用底座接通度**：观察 `audit_wali.json` 跨层边命中率与 `EXPLORE` 平均轮次（对比 RuoYi `Exp 1b` 的 `6.43` 步）；
3. **大 Rust 文件区间诚实性**：核查 `AppConfigPage`（86 KB 后端）与 `AuthChannelsPage`（64 KB 后端）的 `CONTRADICTED` / 误杀数；
4. **真瓶颈归桶**：记录 `learn_report.md` 聚出的首个共性问题属于 A 桶（Tauri IPC / TS 封装盲区）还是 B/C 桶。

| 实验组 | `audit` 跨层命中 | 总耗时（4 页） | 平均轮次 | Critic 首过率 | Critic 终过率 | `SUPPORTED` 占比 | `CONTRADICTED` / 误杀数 | `applied_rules` 跨栈污染 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Exp 4：`WaLiAPI` 跨栈冒烟（`generic` + 零规则）** | 10/10 (157 路由) | 285.4s (4 页) | 2.75 | 2/4 (50.0%) | 4/4 (100%) | 62/71 (87.3%) | 0 / 0 | `[]` (4/4 零污染) |

> 数据来源：`docs/benchmarks/wali/audit_wali.json`、`exp4_wali_smoke_run_summary.json` 与 `exp4_wali_learn_report.md`。  
> **WaLiAPI 实测结论**：
> 1. **零跨栈污染与通用底座接通**：无需任何 Tauri / React / Rust 专用适配器，`GenericClientAdapter + CodeGraph` 离线体检即达成 **10/10 入口全命中（157 条跨层路由，0 零接口）**，平均轮次仅 `2.75`（较 RuoYi `Exp 1b` 的 `6.43` 下降 57%）；4 页 `agent_metadata.applied_rules` 全部为 `[]`，0 字符 Vue/Java 规则渗入；
> 2. **大 Rust 文件区间诚实性与精准打假并存**：86 KB 后端 `AppConfigPage` 首过即达 `17/17 SUPPORTED`（0 误杀）；64 KB 后端 `AuthChannelsPage` 首轮精准捕获 1 条真实条件逻辑冲突（`BR_016` 多账号 `result.notice` 优先级冲突），经 PATCH 自动修通并现场触发 Wave-2 Stage 2 签名失效重跑；其余 9 条未证实项均为跨模块辅助函数/未观察区间（如 `set_grants`、`effective_probe_key`），裁判全部诚实判为 `UNVERIFIABLE` 并指明未观察行号，**0 误杀**（另 `ChannelsPage` 首轮驳回系模型触及 `max_tokens=16384` 输出截断，非裁判误杀）；
> 3. **残留栈回流已彻底清零**：针对本次冒烟暴露的 3 处外围栈泄漏，已按纯减法一次性收口——① `learner.py` 剥离全部注解/关键词猜子桶与写死模板，改为纯结构化信号分桶 + 唯一 ID + 实证源码后缀骨架；② `rule_lint.py` 移除 `.vue` `<template>` 特判，只留 3 条语言无关检查；③ `audit/` 移除 MyBatis XML 扫描与 `INV03_ZERO_TABLE_CONVERSION` 跨栈假高危，目标名去 `vue_adapter` 化，并补齐源码净度守卫单测。

### 4.7 企业级多模块回归验证（脱敏 Vue 2 + 多模块 Java 内部仓 `enterprise-kb`）

在开源 RuoYi 与跨栈 WaLiAPI 之后，追加一套真实企业级多模块知识库仓（Vue 2.6 + Element UI + 多模块 Java，全仓 62 入口 / 317 注册路由，已脱敏）的**零规则隔离回放（Exp 5：`CASEBUILDER_NO_USER_RULES=1`，零项目 `rules.yml`）**。样本精确锁定 **改造前历史全量跑批中全部 4 个终败隔离页**（含此前触发 `:disabled` vs `send()` 误杀的原告页）+ **1 个带 `@OperateLog` 与不可逆删除的回收站金丝雀页**：

| 序号 | 脱敏页面（路由） | 改造前历史基线 | Exp 5 新架构（零规则） | `SUPPORTED` | 关键表现 |
| :---: | :--- | :---: | :---: | :---: | :--- |
| 1 | `KB -> 问答助手详情页` (`/kb/assistant/detail/`) | 终败隔离（`:disabled` 误杀） | **PASS (1.0)** | 15/15 (100%) | 历史 `:disabled` 误杀消失；首轮精准捕获 1 条真矛盾（保存与发布校验不一致），PATCH 修通并触发 Stage 2 失效重跑 |
| 2 | `KB -> 知识文件库` (`/kb/main/libFile/`) | 终败隔离（未观察区间） | **PASS (1.0)** | 17/17 (100%) | 首轮 `max_tokens` 截断重试；次轮精准捕获 1 条真矛盾（遗漏策略分支），PATCH 自动修通 |
| 3 | `KB -> 知识库` (`/kb/main/lib/`) | 终败隔离（未观察区间） | **PASS (1.0)** | 21/21 (100%) | 首过 PASS，0 矛盾，0 未证实 |
| 4 | `KB -> 评测任务详情` (`/kb/eval/detail/`) | 终败隔离（大组件未观察区间） | **PASS (1.0)** | 13/13 (100%) | 首过 PASS，0 矛盾，0 未证实 |
| 5 | `KB -> 回收站` (`/kb/recycle/`) | 金丝雀（`@OperateLog` + 彻底删除） | **PASS (1.0)** | 20/20 (100%) | 首过 PASS，零项目规则下 0 次 `@OperateLog` 误杀 |

| 实验组 | `audit` 后端命中/抽表 | 总耗时（5 页） | 平均轮次 | Critic 首过率 | Critic 终过率 | `SUPPORTED` 占比 | `CONTRADICTED` / 误杀数 | `learn` 高频错 (`>=2` 页) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Exp 5：脱敏企业多模块仓（零规则回放）** | 47/62 (239 路由) / 45 页 (52 表) | 400.6s (5 页) | 4.60 | 3/5 (60.0%) | 5/5 (100%) | 86/86 (100%) | 0 / 0 | 0 项 |

> 数据来源（已脱敏）：`docs/benchmarks/enterprise_kb/audit_enterprise_kb.json`、`exp5_enterprise_kb_run_summary.json`、`exp5_enterprise_kb_learn_report.md`；另已完成全仓 **62/62 (100%) 一次性通关**的三代横向对照，见 [`exp6_full62_three_gen_comparison.md`](benchmarks/enterprise_kb/exp6_full62_three_gen_comparison.md)。  
> **企业仓实测结论**：
> 1. **历史 4 个终败重灾区页 4/4 翻盘通关**：零项目规则下 5 页终盘达成 **86/86（100%）全部 `SUPPORTED`、0 误杀**，原告页 `:disabled` 误杀与回收站 `@OperateLog` 误杀均未复现，同时裁判在 `问答助手详情页` 与 `知识文件库` 上仍精准拦截 2 条真实业务逻辑冲突并自动修通；
> 2. **结构化 `critic_history.findings` 现场防错位**：两次首轮失败中均出现 `WARNING` 排在 `ISSUE` 前的真实场景，新落盘的结构化 `findings` 彻底避免旧版 `finding_codes`/`issues` 下标错位；
> 3. **拒绝过度配置验证**：`exp5_enterprise_kb_learn_report.md`（`--min-pages 2`）聚出 **0 项高频错**，印证新架构在无项目规则下已足够稳健，无需强行堆砌 `.casebuilder/rules.yml`。

---

## 五、分步落地与验收标准

| 阶段 | 核心交付 | 验收门禁 |
| :--- | :--- | :--- |
| **Phase 1：RuoYi 基线与 A/B/C 分桶** | 本地完成 Exp 1 & Exp 2，填完 4.5 实测表与分桶统计 | 明确 `VueAdapter` 真实提速幅度与 A/B/C 三类错误占比，用数据锁定规则层边界。 |
| **Phase 2：内核去硬编码 + 极简规则层** | 新增 `case_builder/rules/`（`ProjectRule` + 扁平加载与 `when` 匹配）；`ObservedSourceIndex` 输出裁判级未观察区间声明与“直接冲突 vs 缺失证伪”约束；清理 `semantic_verifier.py` 硬编码与 `investigator.py` `rejected_samples` 埋点 | `semantic_verifier.py` 中 0 出现 `@OperateLog` / `:disabled` / `组件模板`；Exp 3a / 3b 在 RuoYi 上无退化且金丝雀 0 回归；跨栈仓 0 字符无关规则注入；`pytest -q` 与 4/4 `golden_fixtures` 全绿。 |
| **Phase 3：离线诊断报告器 `code2req learn`** | 新增只读 `learn` 子命令，纯结构化信号从 `all_test_cases.json` + `drafts/` 聚类 `>= 3` 页高频错，输出 A/B/C 分桶、源码对账样本与唯一 ID 规则骨架 | 单测覆盖「首败→修通」样本提取、`rejected_samples` 还原、`>= 3` 页过滤、A/B/C 归类、跨栈后缀推断、只读不篡改配置文件。 |
| **Phase 4：衔接 Wave-2 静态检查/失效重跑与跨栈验证** | 落地语言无关 `rule_lint.py`、`unsupported_clauses`、Stage 2 签名失效重跑，完成 `WaLiAPI` Exp 4 与脱敏企业多模块仓 Exp 5 实测并清理外围栈泄漏 | Wave-2 结构化诊断码自动汇入 `learn_report.md`；`WaLiAPI` 4 页 `applied_rules == []`、无跨栈污染、源码净度守卫全绿。 |
