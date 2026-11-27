import os
import tempfile
import unittest

from case_builder.client.vue_adapter import VueAdapter
from case_builder.normalizer.path_normalizer import PathNormalizer


class TestEvolvedCases(unittest.TestCase):
    def test_evolved_api_client_send_pattern(self):
        import tempfile
        import os
        from case_builder.client.vue_adapter import VueAdapter
        from case_builder.client.base import NetworkCall

        adapter = VueAdapter()

        # 模拟项目结构
        with tempfile.TemporaryDirectory() as tmpdir:
            # 1. 创建 API 文件 src/api/orders.js
            api_dir = os.path.join(tmpdir, 'src', 'api')
            os.makedirs(api_dir)
            api_content = """
            import apiClient from '@/utils/apiClient'
            export const createOrder = (payload) => apiClient.send({
              path: '/orders/create.do',
              type: 'POST',
              data: payload
            })
            """
            api_file = os.path.join(api_dir, 'orders.js')
            with open(api_file, 'w') as f:
                f.write(api_content)

            # 2. 创建 Vue 组件 src/views/orders/CreateOrder.vue
            view_dir = os.path.join(tmpdir, 'src', 'views', 'orders')
            os.makedirs(view_dir)
            vue_content = """
            <template>
              <el-button @click="submit">Submit</el-button>
            </template>
            <script>
            import { createOrder } from '@/api/orders'
            export default {
              methods: {
                async submit() {
                  await createOrder({ amount: 100 })
                }
              }
            }
            </script>
            """
            vue_file = os.path.join(view_dir, 'CreateOrder.vue')
            with open(vue_file, 'w') as f:
                f.write(vue_content)

            # 3. 执行提取
            calls = adapter.extract_network_calls(tmpdir, 'src/views/orders/CreateOrder.vue')

            # 4. 断言
            self.assertEqual(len(calls), 1, f"Expected 1 network call, got {len(calls)}")
            if calls:
                call = calls[0]
                self.assertEqual(call.path, '/orders/create.do')
                self.assertEqual(call.method, 'POST')
                self.assertEqual(call.callee_name, 'createOrder')

    def test_evolved_partial_rule_loss_nonstandard_arrays(self):
        from case_builder.client.vue_adapter import VueAdapter
        from case_builder.client.base import UIRules

        adapter = VueAdapter()
        rules = UIRules()
        custom_js = '''
    export const formlist = [
      { label: '菜单名称', prop: 'menuName', type: 'text', required: true },
      { label: '菜单编号', prop: 'menuCode', type: 'text', required: true },
      { label: '菜单URL', prop: 'url', type: 'text', required: true },
      { label: '菜单状态', prop: 'status', type: 'radio', required: true },
      { label: '是否显示', prop: 'displayFlag', type: 'radio', required: true },
      { label: '来源', prop: 'org', type: 'select', required: true },
      { label: '样式名', prop: 'icon', type: 'text' },
    ]

    export const slicebtn = [
      { label: '按钮名称', prop: 'bName', type: 'text', required: true },
      { label: '按钮编号', prop: 'bCode', type: 'text', required: true },
      { label: '函数名', prop: 'fName', type: 'text', required: true },
      { label: '样式名', prop: 'bClass', type: 'text', required: true },
      { label: '类型', prop: 'type', type: 'radio', required: true },
    ]

    export const session = [
      { label: '明细KEY', prop: 'codeKey', type: 'text', required: true },
      { label: '明细值', prop: 'codeValue', type: 'text', required: true },
      { label: '明细名称', prop: 'codeDesc', type: 'text', required: true },
    ]
    '''
        adapter._extract_rules_from_text(custom_js, 'custom.js', rules)
        req_props = {f.prop for f in rules.fields if f.required and f.prop}
        self.assertEqual(
            len(req_props), 14,
            f'expected 14 unique required props after fix, got {len(req_props)}: {sorted(req_props)}'
        )


if __name__ == "__main__":
    unittest.main()
