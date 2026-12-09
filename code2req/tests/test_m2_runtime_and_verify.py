"""Zero-LLM unit tests for v2 M2: runtime (llm/tools/engine) & verify (critic/judge)."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import requests

from code2req.deliver.schema import (
    BusinessRule,
    CriticFinding,
    CriticReport,
    FeatureAsset,
    SemanticAuditOutput,
    TestCase,
    TestCaseBatch,
)
from code2req.runtime.engine import Engine, EngineConfig
from code2req.runtime.llm import (
    IModelProvider,
    OpenAICompatibleProvider,
    RunTelemetry,
    ToolCall,
    TurnResponse,
    bind_run_telemetry,
    llm_call_stage,
    summarize_llm_timings,
    telemetry_entry_scope,
    GatewayRequestError,
)
from code2req.runtime.tools import ReadOnlyToolkit
from code2req.substrate.discovery import ClientEntry
from code2req.verify.critic import (
    CriticValidator,
    EvidenceContext,
    ObservedSourceIndex,
    ensure_critic_report,
    merge_findings,
)
from code2req.verify.judge import SemanticJudge


def _mock_http_resp(msg: Dict[str, Any], *, usage: Optional[Dict[str, Any]] = None, finish_reason: str = "stop"):
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    payload: Dict[str, Any] = {"choices": [{"finish_reason": finish_reason, "message": msg}]}
    if usage is not None:
        payload["usage"] = usage
    resp.json.return_value = payload
    return resp


def test_llm_provider_xor_protocol_502_retry_fake_stop_and_telemetry():
    prov = OpenAICompatibleProvider("http://127.0.0.1:8000/v1", "test-key", "demo-model", max_retries=3, max_concurrency=2)

    # 1. tools XOR response_format mutual exclusion
    _, p_tools = prov._build_payload([], [{"type": "function", "function": {"name": "ping"}}], "auto", 0.2, 1024, None, SemanticAuditOutput)
    assert "tools" in p_tools and "response_format" not in p_tools
    _, p_schema = prov._build_payload([], None, None, 0.0, 1024, "none", SemanticAuditOutput)
    assert "response_format" in p_schema and "tools" not in p_schema

    # 2. HTTP 502 retry resilience + RunTelemetry single source of truth
    err_resp = MagicMock()
    err_resp.status_code = 502
    err_resp.text = "Bad Gateway"
    http_502 = requests.exceptions.HTTPError("502", response=err_resp)
    sess = MagicMock()
    sess.post.side_effect = [
        http_502,
        _mock_http_resp(
            {"role": "assistant", "content": '{"verdicts": []}'},
            usage={"prompt_tokens": 12, "completion_tokens": 4, "prompt_tokens_details": {"cached_tokens": 6}},
        ),
        # Fake-stop truncation: completion_tokens == max_tokens & broken JSON
        _mock_http_resp(
            {"role": "assistant", "content": '{"verdicts": [{"rule_id": "BR_1"'},
            usage={"prompt_tokens": 10, "completion_tokens": 512},
            finish_reason="stop",
        ),
    ]

    tel = RunTelemetry()
    with patch.object(prov, "_get_session", return_value=sess), patch("code2req.runtime.llm.time.sleep"):
        with bind_run_telemetry(tel), telemetry_entry_scope("page_1"), llm_call_stage("SEMANTIC"):
            t1 = prov.chat_turn([{"role": "user", "content": "hi"}], response_schema=SemanticAuditOutput)
            t2 = prov.chat_turn([{"role": "user", "content": "hi"}], max_tokens=512, response_schema=SemanticAuditOutput)

    assert t1.parsed_dict == {"verdicts": []} and t1.truncated is False
    assert t2.truncated is True and t2.parsed_dict is None
    assert prov.get_usage_stats()["retries"] == 1
    assert prov.get_usage_stats()["length_truncations"] == 1
    summary = summarize_llm_timings(tel.all_timings())
    assert summary["SEMANTIC"]["calls"] == 2
    assert summary["SEMANTIC"]["cached_tokens"] == 6
    assert len(tel.timings_for_entry("page_1")) == 2


def test_tools_evidence_ledger_duplicate_read_interception_and_sandbox(tmp_path: Path):
    proj = tmp_path / "repo"
    sibling = tmp_path / "repo2"
    proj.mkdir()
    sibling.mkdir()
    (proj / "Svc.java").write_text("\n".join(f"int line_{i} = {i};" for i in range(1, 31)) + "\n", encoding="utf-8")
    (sibling / "secret.java").write_text("SECRET\n", encoding="utf-8")

    tk = ReadOnlyToolkit(proj)
    first = tk.read_code_lines("Svc.java", start=1, end=20)
    assert "10: int line_10 = 10;" in first
    # Duplicate sub-range read is intercepted
    dup = tk.read_code_lines("Svc.java", start=5, end=15)
    assert "完整读取过" in dup
    # Sandbox blocks sibling directory traversal
    blocked = tk.read_code_lines("../repo2/secret.java", start=1, end=5)
    assert "路径受限" in blocked
    # Search and outline work cleanly
    assert "Svc.java:10:" in tk.search_code("line_10")
    assert "read_code_lines" in tk.outline_file("Svc.java")
    assert "Svc.java" in tk.ledger.get_observed_files()
    assert tk.ledger.get_observed_ranges()["Svc.java"] == [(1, 20)]


def test_critic_grounding_bridge_rule_lint_pseudo_ui_and_report_merger(tmp_path: Path):
    svc = tmp_path / "Svc.java"
    svc.write_text(
        "\n".join([
            "class Svc {",                                               # L1
            "  private static final int MAX_LEN = 200;",                 # L2
            "  // header note 1",                                        # L3
            "  // header note 2",                                        # L4
            "  // header note 3",                                        # L5
            "  void a() {",                                              # L6
            "    if (x < 0) throw new RuntimeException();",              # L7
            "  }",                                                       # L8
            "",                                                          # L9
            "  // trivial comment bridge",                               # L10
            "  void b() {",                                              # L11
            "    if (name.length() > MAX_LEN) throw new RuntimeException();",  # L12
            "  }",                                                       # L13
            "}",                                                         # L14
        ]) + "\n",
        encoding="utf-8",
    )

    ctx = EvidenceContext(
        observed_files={"Svc.java"},
        observed_ranges={"Svc.java": [(6, 8), (11, 13)]},
        project_root=str(tmp_path),
        require_test_cases=True,
    )
    asset = FeatureAsset(
        feature_name="测试",
        menu_path="/test",
        business_rules=[
            BusinessRule(
                rule_id="BR_001",
                code_anchor="Svc.java:6-12",
                description="所有接口必须校验名称长度不超过 200；并且非空；同时记录审计日志",
            )
        ],
        test_cases=[
            TestCase(
                case_id="TC_001", type="NEGATIVE", title="伪输入", pre_condition="已登录",
                input_and_steps="将 loading 设为 true 后点击保存", expected_ui="禁用", expected_db="无",
                related_rules=["BR_001", "BR_999"],
            )
        ],
    )

    rep = CriticValidator.verify(asset, ctx)
    codes = {f.code for f in rep.findings}
    # Line range (6-12) bridged across blank + comment line -> anchor grounding PASSES!
    assert "ANCHOR_LINE_UNOBSERVED" not in codes
    # Pseudo UI input blocks Stage 2
    assert "PSEUDO_UI_INPUT" in codes
    assert rep.passed is False
    # Dangling rule ref + 3 language-agnostic rule_lint warnings (MAX_LEN defined at L2 outside L6-12 ±2)
    assert "DANGLING_RULE_REF" in codes
    assert {"RULE_LINT_GLOBAL_CLAIM", "RULE_LINT_COMPOUND_SINGLE_ANCHOR", "RULE_LINT_MISSING_CONST_DEF"}.issubset(codes)

    # Report merger dedup & structured CRITIC_NOT_RUN fallback
    not_run = ensure_critic_report(None)
    assert [f.code for f in not_run.findings] == ["CRITIC_NOT_RUN"]
    clean = CriticReport(passed=True, memory_safe=True, grounding_score=1.0)
    f_iss = CriticFinding(code="E1", severity="ISSUE", stage="STAGE1_SRS", message="bad", blocks_memory=True)
    merge_findings(clean, [f_iss, f_iss])
    assert len(clean.findings) == 1 and clean.grounding_score == 0.85 and clean.memory_safe is False


def test_semantic_judge_p2b_cascade_fail_closed_spoof_guard_and_frozen_suite(tmp_path: Path):
    # 1. Anti-spoof & P2-b cascade fail-closed: Pass 1 flags CONTRADICTED, Pass 2 fails -> preserve CONTRADICTED!
    (tmp_path / "Order.java").write_text(
        "class Order {\n  void check(int n) {\n    if (n > 200) throw new IllegalArgumentException();\n  }\n}\n",
        encoding="utf-8",
    )
    asset = FeatureAsset(
        feature_name="订单",
        menu_path="/order",
        business_rules=[
            BusinessRule(rule_id="BR_001", code_anchor="Order.java:2-4", description="允许最大值为 201")
        ],
    )
    ctx = EvidenceContext(observed_files={"Order.java"}, project_root=str(tmp_path), require_test_cases=False)

    class _CascadeFailPass2Provider(IModelProvider):
        def __init__(self):
            self.efforts: List[Optional[str]] = []

        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                      reasoning_effort=None, *, response_schema=None):
            self.efforts.append(reasoning_effort)
            if reasoning_effort == "none":
                # Pass 1 catches contradiction, also attempts to spoof degraded=True
                payload = {"verdicts": [{
                    "rule_id": "BR_001", "verdict": "CONTRADICTED",
                    "reason": "边界写反", "evidence_quote": "if (n > 200)",
                    "degraded": True, "omitted": True,
                }]}
                return TurnResponse(content=json.dumps(payload), parsed_dict=payload)
            # Pass 2 fails with gateway error -> must NOT drop Pass 1 CONTRADICTED!
            raise GatewayRequestError("HTTP 502")

    prov = _CascadeFailPass2Provider()
    sem = SemanticJudge.verify(asset, ctx, prov, mode="strict", cascade=True)
    assert prov.efforts == ["none", None]
    assert sem.contradicted_count == 1
    assert sem.verdicts[0].verdict == "CONTRADICTED"
    assert sem.verdicts[0].degraded is False
    assert sem.verdicts[0].omitted is False
    assert any(f.code == "SEMANTIC_CONTRADICTION" and f.severity == "ISSUE" for f in sem.findings)

    # 2. Verify all 6 frozen multi-language cases from existing benchmark suite via deterministic Oracle
    frozen_path = Path(__file__).resolve().parents[2] / "case_builder" / "tests" / "semantic_fixtures" / "cases.json"
    if frozen_path.is_file():
        cases = json.loads(frozen_path.read_text(encoding="utf-8"))
        assert len(cases) == 6
        for case in cases:
            case_dir = tmp_path / case["case_id"]
            for rel, src in case["source_files"].items():
                p = case_dir / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(src, encoding="utf-8")
            raw_asset = case["asset"]
            v2_asset = FeatureAsset.model_validate(raw_asset)
            case_ctx = EvidenceContext(
                observed_files=set(case["observed_files"]),
                project_root=str(case_dir),
                require_test_cases=False,
            )
            items = SemanticJudge.extract_items(v2_asset, case_ctx)
            assert {it.rule_id for it in items} == set(case["expected"]["rule_verdicts"].keys())
            if case["expected"].get("expect_unobserved_spans"):
                with ObservedSourceIndex(case_ctx) as sources:
                    spans = SemanticJudge.compute_unobserved_spans(sources, items)
                assert any("unobserved:" in s and "(none)" not in s for s in spans)


def test_engine_linear_pipeline_explore_patch_verify_stage2_and_zero_billing_gap(tmp_path: Path):
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "src" / "pages" / "Users.tsx").write_text(
        "export default function Users() { fetch('/api/users'); return null; }\n", encoding="utf-8"
    )
    (tmp_path / "UserService.java").write_text(
        "class UserService {\n  void save(String name) {\n    if (name.length() > 200) throw new RuntimeException();\n  }\n}\n",
        encoding="utf-8",
    )

    class _LinearScriptedProvider(IModelProvider):
        def __init__(self):
            self._lock = threading.Lock()
            self.calls = 0
            self.stage1_turn = 0
            self.stage2_turn = 0

        def chat_turn(self, messages, tools=None, tool_choice=None, temperature=0.2, max_tokens=16384,
                      reasoning_effort=None, *, response_schema=None):
            with self._lock:
                self.calls += 1
            OpenAICompatibleProvider._emit_llm_timing(
                5, {"prompt_tokens": 20, "completion_tokens": 10},
                has_tools=bool(tools), has_schema=bool(response_schema), truncated=False,
            )

            # Tier-2 SemanticJudge call
            if response_schema is SemanticAuditOutput:
                payload = json.loads(messages[-1]["content"])
                verdicts = []
                for r in payload.get("rules") or []:
                    if "201" in r["description"]:
                        verdicts.append({"rule_id": r["rule_id"], "verdict": "CONTRADICTED", "reason": ">200上限200", "evidence_quote": "name.length() > 200"})
                    else:
                        verdicts.append({"rule_id": r["rule_id"], "verdict": "SUPPORTED", "reason": "一致", "evidence_quote": "name.length() > 200"})
                return TurnResponse(content=json.dumps({"verdicts": verdicts}), parsed_dict={"verdicts": verdicts})

            # Stage-2 TestCaseBatch call (Turn 1 schema error -> Turn 2 pseudo-UI -> Turn 3 pass)
            if response_schema is TestCaseBatch:
                self.stage2_turn += 1
                if self.stage2_turn == 1:
                    return TurnResponse(content="{}", parsed_dict={"test_cases": [{"case_name": "漂移字段"}]}, raw_assistant_msg={"role": "assistant", "content": "{}"})
                if self.stage2_turn == 2:
                    bad = {"test_cases": [{
                        "case_id": "TC_1", "type": "NEGATIVE", "title": "伪UI", "pre_condition": "已登录",
                        "input_and_steps": "将 loading 设为 true", "expected_ui": "禁用", "expected_db": "无", "related_rules": ["BR_001"],
                    }]}
                    return TurnResponse(content="{}", parsed_dict=bad, raw_assistant_msg={"role": "assistant", "content": "{}"})
                good = {"test_cases": [{
                    "case_id": "TC_1", "type": "BOUNDARY", "title": "超长拒绝", "pre_condition": "已登录",
                    "input_and_steps": "输入 201 字符用户名点击保存", "expected_ui": "提示超长", "expected_db": "无新增", "related_rules": ["BR_001"],
                }]}
                return TurnResponse(content="{}", parsed_dict=good, raw_assistant_msg={"role": "assistant", "content": "{}"})

            # Stage-1 Draft -> Tool read -> Semantic reject -> Patch pass
            self.stage1_turn += 1
            if self.stage1_turn == 1:
                # Emit unobserved anchor to trigger evidence retry + tool exploration
                d1 = {
                    "feature_name": "用户管理", "menu_path": "/Users", "api_endpoint": "GET /api/users",
                    "business_rules": [{
                        "rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE",
                        "code_anchor": "UserService.java:2-4", "description": "用户名最大长度为 201",
                    }],
                }
                return TurnResponse(content=json.dumps(d1), parsed_dict=d1, raw_assistant_msg={"role": "assistant", "content": json.dumps(d1)})
            if self.stage1_turn == 2:
                return TurnResponse(tool_calls=[ToolCall(id="c1", name="read_code_lines", arguments={"file_path": "UserService.java", "start": 1, "end": 5})])
            if self.stage1_turn == 3:
                # Re-submit still with 201 -> Tier-2 catches semantic contradiction
                p_bad = {"upsert_business_rules": [{
                    "rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE",
                    "code_anchor": "UserService.java:2-4", "description": "用户名最大长度为 201",
                }]}
                return TurnResponse(content=json.dumps(p_bad), parsed_dict=p_bad, raw_assistant_msg={"role": "assistant", "content": json.dumps(p_bad)})
            p_good = {"upsert_business_rules": [{
                "rule_id": "BR_001", "rule_type": "VALIDATION", "tier": "BACKEND_SERVICE",
                "code_anchor": "UserService.java:2-4", "description": "用户名长度不能超过 200",
            }]}
            return TurnResponse(content=json.dumps(p_good), parsed_dict=p_good, raw_assistant_msg={"role": "assistant", "content": json.dumps(p_good)})

        def get_usage_stats(self) -> Dict[str, int]:
            with self._lock:
                return {"calls": self.calls, "prompt_tokens": self.calls * 20, "completion_tokens": self.calls * 10, "total_tokens": self.calls * 30}

    prov = _LinearScriptedProvider()
    engine = Engine(
        str(tmp_path),
        prov,
        config=EngineConfig(mode="full", max_explore_turns=2, max_critic_retries=1, semantic_mode="strict", cascade_semantic=True, workers=1),
    )
    entry = ClientEntry(entry_id="e1", entry_title="Users", route_path="/Users", component_path="src/pages/Users.tsx")
    outcomes, summary = engine.run_entries([entry])

    assert len(outcomes) == 1
    out = outcomes[0]
    assert out.passed is True
    assert out.asset is not None
    assert out.asset.business_rules[0].verification_tier == "SEMANTIC"
    assert len(out.asset.test_cases) == 1
    assert out.asset.metadata["patch_retries"] == 2
    assert len(out.asset.metadata.get("rejected_samples") or []) == 1
    # Zero billing gap between provider usage and RunTelemetry stage breakdown
    stage_sum = sum(v["calls"] for v in summary["llm_stage_breakdown"].values())
    assert summary["usage"]["calls"] == stage_sum
    assert stage_sum > 0


def test_v2_source_purity_sync_only_and_no_legacy_spillover():
    pkg_root = Path(__file__).resolve().parent.parent
    forbidden_async = ("import asyncio", "import httpx", "async def ")
    forbidden_spillover = ('"x-page"', '"custom.js"', "bw_", "finding_codes", "repair_target")
    py_files = [p for p in pkg_root.rglob("*.py") if "tests" not in p.parts]
    assert len(py_files) >= 8
    for fp in py_files:
        text = fp.read_text(encoding="utf-8")
        for tok in (*forbidden_async, *forbidden_spillover):
            assert tok not in text, f"Forbidden token {tok!r} found in {fp.relative_to(pkg_root)}"
