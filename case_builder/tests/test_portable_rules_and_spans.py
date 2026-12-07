from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock

from case_builder.agent.critic import EvidenceContext, ObservedSourceIndex
from case_builder.agent.semantic_verifier import (
    SEMANTIC_VERIFIER_SYSTEM_PROMPT,
    SemanticEvidenceVerifier,
)
from case_builder.model.entities import BusinessRuleEntity, CodeAnchor, FeatureAsset
from case_builder.model.provider import TurnResponse
from case_builder.rules import (
    ENV_NO_USER_RULES,
    ProjectRule,
    RuleCondition,
    format_rules_prompt,
    load_rules,
    match_rules,
)


def test_load_rules_override_disable_and_isolation(tmp_path: Path, monkeypatch):
    builtin_dir = tmp_path / "builtin"
    user_dir = tmp_path / "user"
    proj_dir = tmp_path / "proj"
    (proj_dir / ".casebuilder").mkdir(parents=True)
    builtin_dir.mkdir()
    user_dir.mkdir()

    (builtin_dir / "base.yml").write_text(
        "- id: r_shared\n"
        "  role: judge\n"
        "  when: { ext: ['.java'] }\n"
        "  text: 'builtin rule'\n"
        "- id: r_bad_shared\n"
        "  role: writer\n"
        "  text: 'empty when in shared should be skipped'\n",
        encoding="utf-8",
    )
    (user_dir / "team.yml").write_text(
        "- id: r_user_only\n"
        "  role: writer\n"
        "  when: { ext: ['.vue'] }\n"
        "  text: 'user team rule'\n"
        "- id: r_shared\n"
        "  role: judge\n"
        "  when: { ext: ['.java'] }\n"
        "  text: 'user override'\n",
        encoding="utf-8",
    )
    (proj_dir / ".casebuilder" / "rules.yml").write_text(
        "- id: r_shared\n"
        "  role: judge\n"
        "  when: { ext: ['.java'] }\n"
        "  text: ''\n"
        "- id: r_proj_global\n"
        "  role: writer\n"
        "  text: 'project global allowed with empty when'\n",
        encoding="utf-8",
    )

    monkeypatch.delenv(ENV_NO_USER_RULES, raising=False)
    rules = load_rules(str(proj_dir), user_rules_dir=user_dir, builtin_rules_dir=builtin_dir)
    ids = {r.id: r for r in rules}
    assert "r_shared" not in ids  # disabled by project text: ''
    assert "r_bad_shared" not in ids  # empty when rejected in shared layer
    assert "r_user_only" in ids
    assert "r_proj_global" in ids

    # Env isolation skips user_dir
    monkeypatch.setenv(ENV_NO_USER_RULES, "1")
    isolated = load_rules(str(proj_dir), user_rules_dir=user_dir, builtin_rules_dir=builtin_dir)
    assert {r.id for r in isolated} == {"r_proj_global"}

    # Explicit include_user_rules=False overrides env
    monkeypatch.delenv(ENV_NO_USER_RULES, raising=False)
    isolated2 = load_rules(str(proj_dir), include_user_rules=False, user_rules_dir=user_dir, builtin_rules_dir=builtin_dir)
    assert {r.id for r in isolated2} == {"r_proj_global"}


def test_match_rules_and_scope_and_budget():
    rules = [
        ProjectRule(
            id="r_match",
            role="writer",
            when=RuleCondition(ext=[".vue"], regex=r"useDict\(", scope="system/user"),
            text="matched rule",
        ),
        ProjectRule(
            id="r_wrong_scope",
            role="writer",
            when=RuleCondition(ext=[".vue"], regex=r"useDict\(", scope="user_profile"),
            text="should not match system/user",
        ),
        ProjectRule(
            id="r_wrong_ext",
            role="writer",
            when=RuleCondition(ext=[".rs"], regex=r"useDict\("),
            text="rust only",
        ),
    ]
    matched = match_rules(
        rules,
        role="writer",
        files=["src/views/system/user/index.vue"],
        source_corpus="const { sys_normal } = useDict('sys_normal');",
        route_path="/system/user",
        component_path="src/views/system/user/index.vue",
    )
    assert [r.id for r in matched] == ["r_match"]

    # Zero-char injection on non-matching stack (e.g., Rust)
    none_matched = match_rules(
        rules,
        role="writer",
        files=["src-tauri/src/main.rs"],
        source_corpus="fn main() {}",
        route_path="/",
        component_path="src-tauri/src/main.rs",
    )
    assert none_matched == []
    assert format_rules_prompt(none_matched, role="writer") == ""

    # Max 10 rules & char budget
    many = [
        ProjectRule(id=f"r_{i:02d}", role="judge", when=RuleCondition(ext=[".py"]), text="x" * 75)
        for i in range(15)
    ]
    capped = match_rules(many, role="judge", files=["app.py"], max_rules=10, max_chars=800)
    assert len(capped) <= 10
    assert sum(len(r.id) + len(r.text) + 6 for r in capped) <= 800


def test_observed_source_index_unobserved_spans(tmp_path: Path):
    src = tmp_path / "UserController.java"
    src.write_text("\n".join(f"// line {i}" for i in range(1, 21)), encoding="utf-8")
    ctx = EvidenceContext(
        observed_files={"UserController.java"},
        project_root=str(tmp_path),
    )
    idx = ObservedSourceIndex(ctx)
    spans = ObservedSourceIndex.parse_excerpt_line_spans("5: a\n6: b\n7: c\n15: d\n16: e")
    assert spans == [(5, 7), (15, 16)]
    summary = idx.compute_unobserved_spans({"UserController.java": spans})
    assert len(summary) == 1
    assert "judge-visible L5-7, L15-16 / total 20; unobserved: L1-4, L8-14, L17-20" in summary[0]


def test_semantic_verifier_zero_char_when_no_judge_rules_and_bisect_preserves_rules(tmp_path: Path):
    src = tmp_path / "main.rs"
    src.write_text("\n".join(f"fn f{i}() {{}}" for i in range(1, 31)), encoding="utf-8")

    asset = FeatureAsset(
        feature_name="Main",
        menu_path="Main",
        api_endpoint="/api/main",
        entry_path="/main",
        business_rules=[
            BusinessRuleEntity(
                rule_id=f"BR_{i:03d}",
                rule_type="validation",
                tier="backend",
                description=f"rule {i}",
                code_anchor=f"main.rs:{i}",
                anchor=CodeAnchor(file="main.rs", line_start=i, line_end=i, grounding="observed"),
            )
            for i in range(1, 5)
        ],
    )
    ctx = EvidenceContext(
        observed_files={"main.rs"},
        project_root=str(tmp_path),
        source_corpus="fn f1() {}",
    )

    seen_sys_prompts = []
    seen_payloads = []

    def fake_chat_turn(**kwargs):
        msgs = kwargs["messages"]
        seen_sys_prompts.append(msgs[0]["content"])
        seen_payloads.append(msgs[1]["content"])
        # Force bisection on batch > 1 by failing first 3-rule batch
        if '"BR_003"' in msgs[1]["content"] and '"BR_001"' in msgs[1]["content"]:
            raise RuntimeError("simulated batch failure")
        verdicts = []
        for i in range(1, 5):
            if f'"BR_{i:03d}"' in msgs[1]["content"]:
                verdicts.append({"rule_id": f"BR_{i:03d}", "reason": "ok", "evidence_quote": f"fn f{i}()", "verdict": "SUPPORTED"})
        return TurnResponse(parsed_dict={"verdicts": verdicts}, truncated=False)

    provider = MagicMock()
    provider.chat_turn.side_effect = fake_chat_turn

    # 1) No matching judge rules -> exact SEMANTIC_VERIFIER_SYSTEM_PROMPT (0 chars appended)
    res_no_rules = SemanticEvidenceVerifier.verify(
        asset, ctx, provider, rules=[], include_user_rules=False
    )
    assert res_no_rules.supported_count == 4
    assert all(p == SEMANTIC_VERIFIER_SYSTEM_PROMPT for p in seen_sys_prompts)
    assert all("unobserved_spans" in pl for pl in seen_payloads)

    # 2) Matching judge rule -> preserved across micro-batch bisection
    seen_sys_prompts.clear()
    rust_rule = ProjectRule(
        id="rust_check",
        role="judge",
        when=RuleCondition(ext=[".rs"]),
        text="check rust ownership",
    )
    res_with_rules = SemanticEvidenceVerifier.verify(
        asset, ctx, provider, rules=[rust_rule], include_user_rules=False
    )
    assert res_with_rules.supported_count == 4
    assert all("rust_check" in p for p in seen_sys_prompts)


def test_kernel_and_diagnostics_have_no_stack_hardcoding():
    """Guardrail: core verification, rule_lint, learner, and audit diagnostics stay stack-agnostic."""
    pkg_root = Path(__file__).resolve().parent.parent
    guarded_files = [
        pkg_root / "agent" / "semantic_verifier.py",
        pkg_root / "agent" / "rule_lint.py",
        pkg_root / "profile" / "learner.py",
        pkg_root / "audit" / "probes.py",
        pkg_root / "audit" / "clustering.py",
    ]
    forbidden_tokens = (
        "@OperateLog",
        ":disabled",
        '".vue"',
        "'.vue'",
        '".java"',
        "'.java'",
        '"vue_adapter"',
        "<template>",
        "组件模板",
        "mybatis-config",
        "B_JUDGE_AUDIT_ANNOTATION",
        "UNOBSERVED_FILE_CITATION",
        "finding_codes",
    )
    for fp in guarded_files:
        text = fp.read_text(encoding="utf-8")
        for token in forbidden_tokens:
            assert token not in text, f"Forbidden stack-specific token {token!r} leaked into {fp.name}"
