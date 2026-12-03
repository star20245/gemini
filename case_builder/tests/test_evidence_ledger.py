import json
import os
import tempfile
import unittest
from pathlib import Path

from case_builder.agent.critic import CriticValidator, EvidenceContext
from case_builder.agent.evidence_ledger import EvidenceLedger, render_numbered_lines
from case_builder.agent.toolkit import LocalCodeGraphToolkit
from case_builder.analyzer import ProjectAnalyzer
from case_builder.client.vue_adapter import VueAdapter
from case_builder.config import PipelineConfig
from case_builder.graph.graph_slicer import BackendSlice, CallTreeNode
from case_builder.model.entities import BusinessRuleEntity, FeatureAsset
from case_builder.model.provider import TurnResponse
from case_builder.orchestrator import PipelineOrchestrator


class TestEvidenceLedgerAndAciTools(unittest.TestCase):
    def test_render_numbered_lines_raw_budget_and_single_line_overflow(self):
        # 1. Raw char budget should NOT be prematurely exhausted by line-number prefixes
        lines = ["const x = 1;" for _ in range(450)]  # ~5850 raw chars < 8000
        rendered, end_ln, trunc = render_numbered_lines(lines, start_line=1, char_budget=8000)
        self.assertFalse(trunc)
        self.assertEqual(end_ln, 450)
        self.assertIn("450: const x = 1;", rendered)

        # 2. Single-line overflow (>budget on 1 line) emits truncated line 1 and marks truncated=True
        long_line = ["<span>" + ("A" * 5000) + "</span>"]
        rendered_s, end_s, trunc_s = render_numbered_lines(long_line, start_line=1, char_budget=100)
        self.assertTrue(trunc_s)
        self.assertEqual(end_s, 1)
        self.assertIn("1: <span>", rendered_s)
        self.assertIn("源码已截断", rendered_s)

    def test_vue_truncated_component_registers_exact_span_and_blocks_unobserved_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "src/router").mkdir(parents=True)
            Path(tmp, "src/views/big").mkdir(parents=True)
            Path(tmp, "package.json").write_text('{"name":"demo"}', encoding="utf-8")
            Path(tmp, "src/router/index.js").write_text(
                "export default [{ path: '/big', meta: { title: '大页' }, component: () => import('@/views/big/index.vue') }]\n",
                encoding="utf-8",
            )
            script_lines = [f"const item_{i} = 'val_{i:04d}_padding_abcdefghij';" for i in range(1, 350)]
            vue_src = (
                "<template>\n<div>大页</div>\n</template>\n<script>\n"
                + "\n".join(script_lines)
                + "\nconst tailRule = 999;\n</script>\n"
            )
            vue_path = Path(tmp, "src/views/big/index.vue")
            vue_path.write_text(vue_src, encoding="utf-8")
            total_lines = len(vue_src.splitlines())

            ui = VueAdapter().extract_ui_rules(tmp, "src/views/big/index.vue")
            self.assertTrue(any(sb.truncated for sb in ui.source_blocks))
            scr_sb = [sb for sb in ui.source_blocks if sb.title == "组件脚本"][0]
            self.assertLess(scr_sb.end_line, total_lines - 10)

            # Orchestrator registers exact truncated spans instead of None (whole file)
            class _TailAnchorProvider:
                def chat_turn(self, messages, tools=None, tool_choice=None, reasoning_effort=None, *, response_schema=None):
                    c = json.dumps({
                        "feature_name": "大页",
                        "menu_path": "/big",
                        "api_endpoint": "无",
                        "business_rules": [{
                            "rule_id": "BR_1",
                            "rule_type": "VALIDATION",
                            "tier": "CLIENT_UI",
                            "code_anchor": f"src/views/big/index.vue:{total_lines - 1}",
                            "description": "尾部未读行规则",
                        }],
                    }, ensure_ascii=False)
                    return TurnResponse(content=c, parsed_dict=json.loads(c), raw_assistant_msg={"role": "assistant", "content": c})

            cfg = PipelineConfig(
                project_root=tmp,
                client_dir=tmp,
                auto_index=False,
                mode="srs",
                max_steps=1,
                use_memory=False,
                verify_sql_dicts=False,
                semantic_critic="off",
            )
            orch = PipelineOrchestrator(config=cfg, model_provider=_TailAnchorProvider())
            entries = orch.scan_entries()
            from case_builder.exporter.repository import DeliveryRejected
            with self.assertRaises(DeliveryRejected) as cm:
                orch.repository.persist_incremental(entries[0], orch.build_feature(entries[0]), {})
            self.assertTrue(any("仅观察过该文件的行区间" in iss for iss in cm.exception.asset.agent_metadata["critic_issues"]))

    def test_backend_truncated_snippet_shrinks_included_ranges(self):
        long_code = "\n".join(f"int v{i} = {i}; // padding_0123456789abcdef" for i in range(1, 200))
        bs = BackendSlice(
            route_id="r:1",
            route_name="POST /x",
            route_method="POST",
            route_path="/x",
            matched=True,
            controller_file="Svc.java",
            controller_line=1,
            call_tree=[
                CallTreeNode(
                    node_id="m:1", kind="method", name="save",
                    file_path="Svc.java", start_line=1, end_line=200, depth=0,
                    code_snippet=long_code,
                )
            ],
        )
        _text, ranges = ProjectAnalyzer.format_backend_slices_with_ranges([bs], max_single_chars=300)
        self.assertIn("Svc.java", ranges)
        span = ranges["Svc.java"][0]
        self.assertEqual(span[0], 1)
        self.assertLess(span[1], 50)

    def test_outline_file_does_not_pollute_observed_ranges_and_search_code_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "backend").mkdir()
            java_file = Path(tmp, "backend/OrderSvc.java")
            java_file.write_text(
                "public class OrderSvc {\n"
                "    public void checkLimit(int n) {\n"
                "        // target_marker_line\n"
                "        if (n > 50) throw new IllegalArgumentException();\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )
            tk = LocalCodeGraphToolkit(tmp)
            outline = tk.outline_file("backend/OrderSvc.java")
            self.assertIn("public class OrderSvc", outline)
            self.assertEqual(tk.get_observed_files(), set())
            self.assertEqual(tk.get_observed_ranges(), {})

            res = tk.search_code(r"target_\w+_line", scope="backend", regex=True, context_lines=1)
            self.assertIn("backend/OrderSvc.java:3:", res)
            self.assertIn("if (n > 50)", res)
            self.assertEqual(tk.get_observed_ranges().get("backend/OrderSvc.java"), [(2, 4)])


if __name__ == "__main__":
    unittest.main()
