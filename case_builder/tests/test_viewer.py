from __future__ import annotations

import json
from pathlib import Path
import threading
import urllib.error
import urllib.request

from case_builder.viewer import (
    DEFAULT_EVENTS_FILENAME,
    RunEventSink,
    bind_event_sink,
    build_project_state,
    create_viewer_server,
    emit_run_event,
    read_events,
)
from case_builder.viewer.server import resolve_allowed_artifact


def test_event_sink_append_incremental_read_and_partial_line_safety(tmp_path: Path):
    out_dir = tmp_path / "output_cases"
    sink = RunEventSink(out_dir, run_id="run_test_01")

    with bind_event_sink(sink):
        emit_run_event("run_start", detail="2 entries")
        emit_run_event("entry_start", entry="ApiKeysPage", route="/ApiKeysPage", stage="EXPLORE", turn=1)

    events_file = out_dir / DEFAULT_EVENTS_FILENAME
    assert events_file.is_file()

    batch1, off1, reset1 = read_events(events_file, offset=0)
    assert reset1 is False
    assert len(batch1) == 2
    assert batch1[0]["event"] == "run_start"
    assert batch1[1]["stage"] == "EXPLORE"

    # Simulate an incomplete trailing line written concurrently (no trailing newline)
    with events_file.open("ab") as fh:
        fh.write(b'{"ts":"2026-12-07T00:00:00Z","run_id":"run_test_01","event":"stage"')

    batch_partial, off_partial, _ = read_events(events_file, offset=off1)
    assert batch_partial == []
    assert off_partial == off1

    # Complete the line
    with events_file.open("ab") as fh:
        fh.write(b',"entry":"ApiKeysPage","stage":"SEMANTIC"}\n')

    batch2, off2, _ = read_events(events_file, offset=off_partial)
    assert len(batch2) == 1
    assert batch2[0]["stage"] == "SEMANTIC"
    assert off2 > off1

    # File truncation/recreation resets cleanly
    events_file.write_text('{"ts":"2026-12-07T00:01:00Z","run_id":"run_test_02","event":"run_start"}\n', encoding="utf-8")
    batch3, off3, reset3 = read_events(events_file, offset=off2)
    assert reset3 is True
    assert len(batch3) == 1
    assert batch3[0]["run_id"] == "run_test_02"
    assert off3 > 0


def test_build_project_state_aggregates_disk_and_live_events(tmp_path: Path):
    proj = tmp_path / "demo_repo"
    out = proj / "output_cases"
    (proj / ".codegraph").mkdir(parents=True)
    (proj / ".codegraph" / "codegraph.db").write_bytes(b"sqlite-placeholder")
    (proj / ".casebuilder").mkdir(parents=True)
    (proj / ".casebuilder" / "rules.yml").write_text(
        "- id: r1\n  role: judge\n  text: 'rule one'\n- id: r2\n  role: writer\n  text: 'rule two'\n",
        encoding="utf-8",
    )
    (proj / ".casebuilder" / "facts.json").write_text(
        json.dumps({"facts": [{"kind": "api_mapping"}, {"kind": "sql_dict"}]}, ensure_ascii=False),
        encoding="utf-8",
    )
    (out / "features").mkdir(parents=True)
    (out / "drafts").mkdir(parents=True)

    (out / "features" / "ApiKeysPage.md").write_text("# ApiKeysPage\n", encoding="utf-8")
    (out / "features" / "ApiKeysPage.json").write_text(
        json.dumps(
            {
                "feature_name": "ApiKeysPage",
                "menu_path": "/ApiKeysPage",
                "business_rules": [{"rule_id": "BR_001", "description": "r1"}],
                "test_cases": [{"case_id": "TC_001"}],
                "agent_metadata": {
                    "critic_passed": True,
                    "critic_first_pass": True,
                    "duration_ms": 12500,
                    "steps_taken": 2,
                    "applied_rules": ["r1"],
                    "semantic_verdicts": [
                        {"rule_id": "BR_001", "verdict": "SUPPORTED", "reason": "ok", "evidence_quote": "fn a()"},
                    ],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (out / "drafts" / "abc123.json").write_text(
        json.dumps(
            {
                "feature_name": "ChannelsPage",
                "menu_path": "/ChannelsPage",
                "agent_metadata": {
                    "critic_passed": False,
                    "delivery_rejection": "语义矛盾",
                    "semantic_verdicts": [
                        {"rule_id": "BR_002", "verdict": "CONTRADICTED", "reason": "bad", "evidence_quote": "x != y"},
                    ],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (out / "run_summary.json").write_text(
        json.dumps(
            {
                "elapsed_seconds": 42.5,
                "mode": "full",
                "workers": 2,
                "usage": {"calls": 10, "total_tokens": 12000, "retries": 0, "length_truncations": 0, "json_repairs": 0},
                "quality": {"critic_evaluated": 2, "critic_first_pass": 1, "critic_final_pass": 1, "avg_steps": 2.5},
                "llm_stage_breakdown": {"EXPLORE": {"calls": 3, "elapsed_ms": 5000, "prompt_tokens": 4000, "completion_tokens": 300, "reasoning_tokens": 0, "cached_tokens": 1000}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (out / "learn_report.md").write_text("# Report\n\n## [桶 A] 缺口（波及 3 页）\n", encoding="utf-8")

    # Live running entry in run_events.jsonl
    sink = RunEventSink(out, run_id="run_live_1")
    sink.emit("run_start")
    sink.emit("stage", entry="AppConfigPage", route="/AppConfigPage", stage="SEMANTIC", turn=2, detail="checking 12 rules")

    state = build_project_state(proj, output_dir=out)
    assert state["counts"]["passed"] == 1
    assert state["counts"]["rejected"] == 1
    assert state["counts"]["running"] == 1
    assert state["config_artifacts"]["facts_json"]["total"] == 2
    assert state["config_artifacts"]["rules_yml"]["rules_count"] == 2
    assert state["learn"]["clusters_count"] == 1

    running_row = next(r for r in state["entries"] if r["feature_name"] == "AppConfigPage")
    assert running_row["status"] == "running"
    assert running_row["current_stage"] == "SEMANTIC"
    assert running_row["current_turn"] == 2


def test_viewer_http_endpoints_and_artifact_path_guard(tmp_path: Path):
    proj = tmp_path / "repo"
    out = proj / "output_cases"
    (proj / ".casebuilder").mkdir(parents=True)
    (proj / ".casebuilder" / "rules.yml").write_text("- id: demo\n  role: judge\n  text: 'ok'\n", encoding="utf-8")
    (proj / "secret.env").write_text("API_KEY=do_not_expose\n", encoding="utf-8")
    (out / "features").mkdir(parents=True)
    (out / "features" / "Demo.json").write_text('{"feature_name":"Demo"}', encoding="utf-8")

    # Path guard rejects traversal and non-allowlisted project files
    assert resolve_allowed_artifact("project/secret.env", project_root=proj, output_dir=out) is None
    assert resolve_allowed_artifact("output/../../secret.env", project_root=proj, output_dir=out) is None
    assert resolve_allowed_artifact("project/.casebuilder/rules.yml", project_root=proj, output_dir=out) is not None
    assert resolve_allowed_artifact("output/features/Demo.json", project_root=proj, output_dir=out) is not None

    srv = create_viewer_server(proj, output_dir=out, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/") as resp:
            html = resp.read().decode("utf-8")
            assert resp.status == 200
            assert "Code2Req" in html

        with urllib.request.urlopen(f"{base}/api/state") as resp:
            st = json.loads(resp.read().decode("utf-8"))
            assert st["counts"]["passed"] == 1

        with urllib.request.urlopen(f"{base}/api/events?offset=0") as resp:
            ev = json.loads(resp.read().decode("utf-8"))
            assert ev["events"] == []
            assert ev["offset"] == 0

        with urllib.request.urlopen(f"{base}/api/artifact?path=output/features/Demo.json") as resp:
            art = json.loads(resp.read().decode("utf-8"))
            assert art["parsed"]["feature_name"] == "Demo"

        try:
            urllib.request.urlopen(f"{base}/api/artifact?path=project/secret.env")
            assert False, "Expected 404 for disallowed path"
        except urllib.error.HTTPError as err:
            assert err.code == 404
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)
