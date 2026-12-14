---
name: poc-ledger-eval
description: >-
  Runbook for executing, verifying, and A/B-comparing poc_ledger S0-S4 unit tests
  and live end-to-end benchmarks against target repositories. Use when the user asks
  to pull poc/rule-ledger-retrieval, run poc_ledger or case_builder test suites,
  benchmark a target project page, or diagnose S0-S4 live logs and metrics.
---

# poc_ledger Evaluation & A/B Benchmark Runbook

## 1. Environment & Git Pitfalls
- **Git remote**: Check `git status -sb` before pulling; `poc/rule-ledger-retrieval` tracks `github` (not `origin`). If the working tree has local edits, confirm stash/discard with the user before merging.
- **Test runner**: Always invoke `python -m pytest` (standalone `pytest` omits `.` from `sys.path` and fails with `ModuleNotFoundError: No module named 'case_builder'`).
- **Full regression baseline**:
  1. `python -m pytest poc_ledger/tests/test_poc_ledger.py -v`
  2. `python -m pytest case_builder/tests -q -k "not test_no_obsolete_v2_directories_exist"` (if `case_builder/` was touched).

## 2. Live End-to-End S0–S4 Benchmark
1. **Check existing baselines first**: Read [references/baselines.md](references/baselines.md) for current golden baseline directories (`poc_base_<short_sha>/`), historical A/B numbers, and already-verified telemetry constraints (including the `(tools, schema)` KV cache finding and rejected optimizations).
2. **Verify target repo layout**: Confirm `--repo-root` and `--client-dir` (e.g., `web/` or sibling directory). S0 defaults to `auto_index=True`, or run `codegraph init <repo_root>` beforehand if indexing status is uncertain.
3. **Isolate output directory**: Always write new A/B candidates to a fresh `--out poc_cand_<tag>` (git-ignored) so existing `poc_base_<short_sha>/` baselines remain intact for side-by-side comparison.
4. **Pass explicit LLM credentials securely**:
   - Export API key via environment variable `$env:CODEGRAPH_LLM_API_KEY = "..."` (never echo raw API keys in reports or committed files).
   - Always pass explicit `--base-url` and `--model` (no hardcoded defaults).
5. **Capture and persist real-time logs**: Use `python -u -m poc_ledger.run_poc batch-run ... 2>&1 | Tee-Object -FilePath poc_cand_<tag>\run.log` so both stage progress (`[S1a]`/`[S1b FE]`/`[S2 BE]`/`[S3 R1/R2]`/`[S4 LLM]`) and `[LLM] ... in=...(cached=...)` telemetry flush live and remain archived alongside `run_summary.json`.

## 3. Mandatory Post-Run Audit (Dual Verification)
Never report pass/fail from exit code alone; inspect both quantitative artifacts and rendered views:
1. **Stage diagnostics**: Inspect `run_summary.json`, `01_fact_index.json` (WRITE/READ balance & callsite coverage), `02_s1_diagnostics.json` (`auto_filled_count`, `coverage_retries`, `fe_warnings`), `05_gate_report_r1/r2.json` (ERRORs, reflow trace, warning breakdown), `06_ledger_final.json` (distribution of `trigger_type`, `tier`, `code_key`), and `09_s4_projection_report.json` (`srs_rule_accountability`, `test_rule_accountability`, `test_action_coverage`).
2. **Telemetry before optimization**: Before proposing any latency/token/caching optimization, parse the full `[LLM]` log grouped by `(tools, schema)` (see script in [references/baselines.md](references/baselines.md)) to verify actual `cached=` hit rates and decode vs. prefill time. Quantify wall-clock and token trade-offs explicitly.
3. **Human-readable spot check**: Read key sections of `07_srs_view.md` and `08_tests_view.md` to confirm business-language clarity, populated `code_key` identifiers, and zero fabricated IDs.
4. **Baseline promotion**: When a commit becomes the new accepted baseline, rename `poc_cand_<tag>/` to `poc_base_<short_sha>/` and record sanitized metrics in [references/baselines.md](references/baselines.md).
