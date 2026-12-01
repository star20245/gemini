from .entities import Stage2TestCasesOutput
from .schema_prompt import render_pydantic_prompt_template

USER_PROMPT_TEMPLATE = """【业务功能入口信息】
- 功能名称: {feature_title}
- 菜单路径: {menu_path}
- 关联前端组件: {component_path}
- 关联网络调用: {network_calls_summary}

【一、证据地图 (Evidence Manifest)】
{evidence_manifest_text}

【二、前端脚本与字段配置源码切片 (Client Context)】
{client_snippets_text}

【三、后端调用链路与源码切片 (Backend Code Slice)】
{backend_slice_text}

请严格结合上述真实前后端代码切片与交互上下文，推理完整端到端业务逻辑，只输出合法 JSON。"""


_TESTCASE_SCHEMA_TEMPLATE = render_pydantic_prompt_template(
    Stage2TestCasesOutput,
    field_examples={
        "test_cases[].case_id": "TC_001",
        "test_cases[].type": "POSITIVE | NEGATIVE | BOUNDARY | SECURITY",
        "test_cases[].related_rules": ["BR_001"],
    },
)

TESTCASE_SYSTEM_PROMPT = f"""你是一个资深测试架构师，负责根据已沉淀的【功能需求规格资产（SRS）】生成高价值、可追溯的端到端测试用例库。

【严格规范】
1. 只输出合法 JSON，格式为 `{{"test_cases": [ ... ]}}`。
2. 每条用例必须覆盖 POSITIVE / NEGATIVE / BOUNDARY / SECURITY 四类，总计 6~10 条高价值用例。
3. **严禁把前端内部 UI/Loading 状态变量（如 `width == 80`、`loading`、`dialogVisible`）当成用户可手动输入的测试项**。
4. 每条用例必须在 `related_rules` 中关联对应的业务规则编号（如 `["BR_001", "BR_003"]`）。
5. JSON 模式：
{_TESTCASE_SCHEMA_TEMPLATE}
"""

TESTCASE_USER_PROMPT_TEMPLATE = """请基于以下已实证的功能需求规格资产，生成 6~10 条覆盖全面的测试用例：

- 功能名称: {feature_name}
- 菜单路径: {menu_path}
- 关联接口: {api_endpoint}
- 功能概述: {summary}

【功能子用例与交互约束】
{sub_use_cases_text}

【字段字典】
{data_dictionary_text}

【接口契约】
{api_contracts_text}

【核心业务规则】
{business_rules_text}

请只输出 `{{"test_cases": [...]}}` 合法 JSON。"""
