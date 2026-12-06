# Code2Req 离线诊断报告 (`learn_report.md`)

- 资产输入: `C:\Users\哒\benchmarks\ruoyi-bench\out_exp3b_rules\all_test_cases.json`
- 扫描页面总数: **8**（含 `drafts/` 隔离页 **0**）
- 聚类阈值: `>= 3` 页 | 命中高频错聚类: **2** 项
- 优先级原则: **桶 A（缺上下文/工具盲区）> 桶 B（裁判标尺偏差）> 桶 C（模型习惯）**（本报告为只读诊断，不自动修改任何配置）

## [桶 A] 上下文切片不足或工具盲区（波及 4 页）

- **波及页面**: 字典管理（字典类型维护）, 部门管理, 角色管理, 分配角色
- **首败→修通**: 1 页 | **终败隔离**: 0 页
- **处置建议**: 归口引擎/适配器/Phase 0 修复，严禁用 Prompt 规则掩盖工具缺陷。

### 源码对账样本

| 页面 | 规则断言 | 源码原句 | 驳回/未证实理由 |
| :--- | :--- | :--- | :--- |
| 字典管理（字典类型维护） | 字典类型各接口分别要求 system:dict:list、system:dict:export、system:dict:query、system:dict:add、system:dict:edit、s | - | 切片已展示 list、export、query、add、edit 的 @PreAuthorize 权限码，但删除接口与刷新缓存接口的权限声明不在切片中，且相关行 L99-131 属于未观察区间，无法确认 system:dict:remove 及刷新缓存复用该权限。 |
| 部门管理 | 删除部门前先校验是否存在下级部门，存在则返回警告“存在下级部门,不允许删除”；再校验部门下是否存在用户，存在则返回警告“部门存在用户,不允许删除”；两项均通过后才做数据权限校验并执行删除。 | if (deptService.hasChildByDeptId(deptId))         {             return warn("存在下级部门,不允许删除");         | 可见片段确认了先 hasChildByDeptId 判下级部门并返回 warn("存在下级部门,不允许删除")，随后进入 checkDeptExistUser 判断，校验顺序与描述相符；但片段在第 142 行 if 条件处截断，"部门存在用户,不允许删除"告警文案、通过后的数据权 |
| 部门管理 | 服务端对部门名称（非空、最长 30 字符）、显示排序（非空）、负责人（最长 20 字符）、联系电话（最长 11 字符）、邮箱（邮箱格式、最长 50 字符）做参数级校验。 | @NotBlank(message = "部门名称不能为空")     @Size(min = 0, max = 30, message = "部门名称长度不能超过30个字符") ...     @N | 切片明确支持前三项校验：部门名称 @NotBlank + @Size(max=30)、显示顺序 @NotNull、负责人 @Size(max=20)、联系电话 @Size(max=11)，边界值与规则描述一致（30/20/11 为最大允许长度）。但规则还声称对邮箱做“邮箱格式 + |

## [桶 A] 切片截断或未包含被调方法/相邻注解（波及 3 页）

- **波及页面**: 岗位管理, 角色管理, 用户管理
- **首败→修通**: 0 页 | **终败隔离**: 0 页
- **处置建议**: 归口引擎/适配器/Phase 0 修复，严禁用 Prompt 规则掩盖工具缺陷。

### 源码对账样本

| 页面 | 规则断言 | 源码原句 | 驳回/未证实理由 |
| :--- | :--- | :--- | :--- |
| 岗位管理 | 岗位管理各接口均通过权限注解做服务端鉴权，依次要求 system:post:list、system:post:query、system:post:add、system:post:edit、system | 40:     @PreAuthorize("@ss.hasPermi('system:post:list')") 50:     @PreAuthorize("@ss.hasPermi('syste | 切片可见 list(L40)、export(L50)、query(L62)、add(L72)、edit(L92) 五个接口的 @PreAuthorize 权限标识，但规则同时声称 remove 接口要求 system:post:remove 权限，而 SysPostControl |
| 岗位管理 | 岗位保存时后端强制校验：岗位编码不能为空且长度不超过64个字符；岗位名称不能为空且长度不超过50个字符；显示顺序不能为空。 | @Size(min = 0, max = 64, message = "岗位编码长度不能超过64个字符") | 岗位编码 @NotBlank + @Size(max = 64)、岗位名称 @NotBlank + @Size(max = 50) 在可见片段中得到明确支持；但“显示顺序不能为空”的约束注解通常位于 getPostSort() 等 getter 上，而该部分落在 SysPost. |
| 角色管理 | 角色相关接口分别以 system:role:list、system:role:query、system:role:add、system:role:edit、system:role:edit、syste | 56:     @PreAuthorize("@ss.hasPermi('system:role:list')") 78:     @PreAuthorize("@ss.hasPermi('syste | 可见源码片段仅能确认 list、query、add、edit 分别使用 system:role:list、system:role:query、system:role:add、system:role:edit；但描述还包含 system:role:remove 与导出接口 syst |
