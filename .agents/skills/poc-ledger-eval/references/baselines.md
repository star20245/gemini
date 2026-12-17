# poc_ledger Local A/B Baselines & Empirical Telemetry

> **Security rule**: Never record API keys, internal gateway IPs/URLs, or local credentials in this file. Raw local run artifacts live in git-ignored `poc_base_*` / `poc_cand_*` / `poc_out*` / `poc_bench_*` directories.

---

## 1. Local Baseline Directory Registry

| Local Dir | Git Commit / Phase | Target Project & Scope | Model | Endpoints (`W/R`) | Behaviors (`auto_filled`) | Rules (`FE/BE`) | S3 Gate (`R1 -> Final`, Warnings) | S4 Output (`SRS / TC`, Accountability) | Calls / Tokens / Wall-Clock | Raw Log |
| :--- | :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`poc_base_6e13d8f/`** *(Current Golden)* | `6e13d8f` (Plan B: unified `llm_utils`, schema generalization `data_access`/`code_key`/5-state `trigger_type`, tier-routed reflow, public `case_builder` APIs) | `EntKnowledgeBase` → `知识文件库` (1 page, 9 FE files) | `workbuddy-dsf-4.1` | `25` (`17/8`, `downloadSliceTemplate` → `READ`) | `24` (`0`, `cov_retries=1`) | `232` (`81 / 151`) | `R1 Fail (1) -> R2 Pass`, **23 warn** (20 sym, 3 long, 0 dup) | `223 / 157`, **100.0% / 100.0%** (caught 5 omitted rules) | `173` / `2,027,995` / `399s` (`0` retry/trunc/repair) | `poc_base_6e13d8f/run.log` |
| `poc_out_verify/` | Pre-Plan-B (Plan A: 5+5 structural fixes, before `code_key`/`data_access`/5-state `trigger_type`) | `EntKnowledgeBase` → `知识文件库` (1 page) | `workbuddy-dsf-4.1` | `25` (`18/7`) | `17` (`0`, `cov_retries=1`) | `190` (`65 / 125`) | `R1 Fail (1) -> R2 Pass`, 43 warn (40 sym, 3 long, 0 dup) | `179 / 131`, 100.0% / 100.0% (caught 1 omitted rule) | `143` / `1,814,544` / `357s` (`0` retry/trunc/repair) | `poc_out_verify/run.log` *(minimal pre-logging)* |
| `poc_out/` | Pre-refactor (`66561e1` era) | `EntKnowledgeBase` (3 pages; `知识文件库` subset) | `workbuddy-dsf-4.1` | `25` (`18/7`) | `19` (`1`) | `228` | `R1 Pass`, 51 warn (43 long, 7 sym, 1 dup) | `203 / 146`, 99.6% (1 dropped rule silently passed) | N/A | N/A |
| `poc_bench_ruoyi_vue/` | Pre-refactor cross-repo sweep | `RuoYi-Vue` (8 pages, `--framework vue`) | `workbuddy-dsf-4.1` | `53` (`51` w/ callsites) | `53` | `381` | `8/8 Pass` (`7` R1, `1` reflow), 96 warn | `377 / 276`, `1.0 / 0.9946` | `274` / `2,050,403` / `648s` | N/A |
| `poc_bench_wali/` | Pre-refactor cross-repo sweep | `WaLiAPI` (10 pages, `--framework generic`) | `workbuddy-dsf-4.1` | `133` (`133` w/ callsites) | `101` | `895` | `9/10 Pass` (`3` R1, `6` reflow, `1` failed), 481 warn | `879 / 636`, `0.9992 / 0.9814` | `935` / `9,361,382` / `2179s` (`1` trunc) | N/A |
| **`poc_bench_yjbid_javafx/`** *(JavaFX Cross-Stack Golden)* | Phase 1–3 upgraded engine (S1c UI ledger + dual-view As-Is SRS + 4-layer fixes, `--skip-s0`) | `qh-wz-yjbid` JavaFX + Spring/MyBatis (all 7 menus, 11 external XML tables) | `workbuddy-dsf-4.1` | `43` (`43` w/ callsites) | `52` (`0` auto_filled) | `443` + `49` UI surfaces (`202` items, **87/87** XML cols) | `7/7 Pass` (`5` R1, `2` reflow incl. `menu_006_down` UI-only reflow), **7 warn**, `valid_anchor=1.0` | `415 / 285`, **100.0% / 100.0%** (`0` `.md` reads, `0` cross-endpoint drift, `7/7` clean purity) | `364` / `4,119,843` / `1,749s` (`0` retry, `3` trunc, `0` repair; explore cache **77.5%**) | `poc_bench_yjbid_javafx/run.log` *(archived summary & audit: `docs/benchmarks/yjbid_javafx/`)* |

### Structural Gains Verified on `poc_base_6e13d8f/` vs `poc_out_verify/`
- **`SharedContextAtom.code_key` fill rate**: jumped from **9%** (`dict_code`: 2/23 in Plan A; 4/21 = 19% in `poc_out/`) to **92%** (`code_key`: 23/25 in Plan B) because generalized semantics capture API fields, status codes, enums, and permissions instead of only dictionary codes.
- **`EvidenceAnchor.tier = "data_access"`**: increased **+58%** (`19` `sql` anchors → `30` `data_access` anchors) by capturing repository/ORM/query boundaries beyond raw SQL.
- **`BehaviorUnit.trigger_type`**: cleanly utilizes all 5 orthogonal values (`user_action: 14, form_submit: 4, auto_load: 3, ui_event: 2, query_filter: 1`) with zero catch-all buckets.
- **S3 Warnings**: dropped **-47%** (`43` → `23`), with `0` duplicates and `valid_anchor_ratio = 1.0`.
- **S4 Accountability**: `validate_s4_projection` actively caught and self-corrected 5 omitted rules (`BR_157/170/171/172`, `BR_206`) to reach 100.0% SRS and Test accountability.

---

## 2. Empirical Telemetry Findings (Do Not Re-Propose Rejected Ideas)

Parsed from all **173 LLM calls** in `poc_base_6e13d8f/run.log` (`workbuddy-dsf-4.1`):

| Call Path (`tools`, `schema`) | Stages | Calls | Input Tokens | Cached Tokens | Cache Hit Rate |
| :--- | :--- | :---: | :---: | :---: | :---: |
| `tools=False, schema=True` | S1a, S1b, S2 DRAFT, S4 | `43` | `648,382` | `1,024` | **0.2%** *(even on 100% sequential same-thread retries in S1a & S4)* |
| `tools=True, schema=False` | S2 EXPLORE | `130` | `1,180,078` | `777,728` | **65.9%** *(up to ~91% on deep explore turns)* |

### Explicitly Rejected Optimization: Serializing S1b Batch 1 to Warm KV Cache
- **Hypothesis tested**: Run S1b Batch 1 first before launching Batches `2..N` concurrently to improve KV Prefix Cache hits on the immutable frontend prefix.
- **Why rejected**:
  1. On this gateway, `tools=False, schema=True` has a **0.2%** cache hit rate even on strictly sequential calls (`S1a` turn 2 and `S4` retries had `cached=0` despite identical prefixes).
  2. S1b latency is dominated by **decode** (`6k–8.6k` output tokens taking `25–33s` per batch), not prefill. Serializing Batch 1 deterministically adds ~`25–33s` to the critical path (+72% wall-clock on 3-batch pages, ~2x on 2-batch pages) for zero verified cache savings.
- **Decision**: Keep S1b full concurrency (`ThreadPoolExecutor`) with static prefix first (`prefix_bundle.prefix_text` before `target_items`). Re-evaluate only if gateway/model telemetry proves high `cached=` hit rates under `schema=True`.

---

## 3. Standard A/B Comparison Workflow

### Run a Candidate Against the Golden Baseline
```powershell
$env:CODEGRAPH_LLM_API_KEY = "<api-key>"
New-Item -ItemType Directory -Force poc_cand_<tag> | Out-Null
python -u -m poc_ledger.run_poc batch-run `
  --repo-root "<target-repo-root>" `
  --client-dir "<target-client-dir>" `
  --entry "<page-filter>" `
  --out poc_cand_<tag> `
  --base-url "<gateway-base-url>" `
  --model "<model-name>" 2>&1 | Tee-Object -FilePath poc_cand_<tag>\run.log
```

### Side-by-Side Quantitative Diff (Baseline vs Candidate)
```powershell
@'
import json, pathlib, re, sys
dirs = sys.argv[1:] or ["poc_base_6e13d8f", "poc_cand_test"]
for d in dirs:
    p = pathlib.Path(d)
    s = json.loads((p / "run_summary.json").read_text(encoding="utf-8"))
    q, u, e, m = s["quality"], s["usage"], s["entries"], s["meta"]
    print(f"=== {d} (elapsed={m['total_elapsed_ms']/1000:.1f}s) ===")
    print(f"  entries: ok={e['succeeded']}/{e['total']} s3_r1={e['s3_r1_passed']} s3_final={e['s3_final_passed']} reflow={e['s3_reflow_used']} s4={e['s4_passed']}")
    print(f"  quality: ep={q['total_endpoints']} beh={q['total_behaviors']} rules={q['total_rules']} warn={q['total_s3_warnings']} srs={q['total_projected_srs_rules']} tc={q['total_projected_test_cases']} acc={q['avg_srs_accountability']}/{q['avg_test_accountability']}")
    print(f"  usage:   calls={u['calls']} tok={u['total_tokens']} (in={u['prompt_tokens']} out={u['completion_tokens']}) retry={u['retries']} trunc={u['length_truncations']} repair={u['json_repairs']}")
    log = p / "run.log"
    if log.is_file():
        agg = {}
        pat = re.compile(r"in=(\d+)\(cached=(\d+)\).*?tools=(True|False) schema=(True|False)")
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            mt = pat.search(line)
            if mt:
                k = f"tools={mt.group(3)},schema={mt.group(4)}"
                c, inp, cac = agg.get(k, (0, 0, 0))
                agg[k] = (c + 1, inp + int(mt.group(1)), cac + int(mt.group(2)))
        for k, (c, inp, cac) in sorted(agg.items()):
            print(f"  cache[{k}]: calls={c} in={inp} cached={cac} ({100*cac/max(inp,1):.1f}%)")
'@ | python - poc_base_6e13d8f poc_cand_<tag>
```

### Promoting a New Golden Baseline
After an accepted commit (`<short_sha>`) passes both unit tests and A/B audit:
1. Rename `poc_cand_<tag>/` → `poc_base_<short_sha>/` (ensuring `run.log` is inside).
2. Append a sanitized row to Section 1 of this file (`references/baselines.md`).
