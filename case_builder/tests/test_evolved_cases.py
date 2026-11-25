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


if __name__ == "__main__":
    unittest.main()
