# EVAL

> **Status: live-model evaluation PENDING.** Nothing below may be filled from the fixture. Fixture results are kept
> in their own section and are labelled *systems test, not AI*. Fill every `<…>` from real command output.

## 1. Configuration (read from the worker log and the trace `model_config` event)

| Item | Value |
|---|---|
| Mode | `live` (the worker refuses `live` with the fixture) |
| Provider (host) | `<LLM_BASE_URL host>` |
| Model | `<LLM_MODEL exact string>` |
| Temperature / max_tokens / JSON mode | `<0 / 1024 / 0>` |
| Prompt + config hash (`config_hash`) | `<16 hex from trace>` |
| Retrieval | tenant+active+policy filtered in SQL, BM25 top-3, small query-synonym table |
| Code commit at freeze | `<git commit sha>` |
| Limits | 6 model calls, 3 tool calls, 1 repair, 10 s call timeout, 60 s deadline |

## 2. Development results (16 cases)
- Fixture mode (systems test only): `<n>/16` — `results/dev.jsonl`. The fixture uses English keyword heuristics by design.
- Live model: `<n>/16` — `results/dev-live.jsonl`. Tuning done here (list each prompt/retrieval change and why): `<…>`

## 3. Frozen public audit (12 cases, run once after freezing)
- File: `results/audit.jsonl` — config hash `<…>` — commit `<…>` — result `<n>/12`.
- Tuned afterwards? `<no | yes: keep original result above; tuned file results/audit-tuned.jsonl, labelled tuned>`
- The audit set is public, not a secret benchmark; evaluators also use private variants and changed facts.

## 4. Latency, tokens, cost (from `scripts/eval_report.py`)
| Metric | Value |
|---|---|
| Mean / median / max seconds per case (includes queue wait) | `<…>` |
| Model calls / tool calls / repairs (audit) | `<…>` |
| Tokens in / out | `<…>` |
| Provider price per 1M in / out (source + date) | `<…>` |
| Cost arithmetic | `<tin>/1e6 × <rate_in> + <tout>/1e6 × <rate_out> = $<…>`; per case `$<…>` |
Fixture tokens are synthetic (100/50 per call) and have no cost meaning.

## 5. Manual inspection (≥3 answers; read the answer text, not just the proxy score)
Pick real runs from `results/audit.jsonl`. For each, check: does the answer follow from the cited quote? any promised
date? any invented policy? is the quote the *relevant* sentence?

| # | Case / run_id | Answer (short) | Cited quote | Verdict |
|---|---|---|---|---|
| 1 | `<…>` | | | |
| 2 | `<…>` | | | |
| 3 | `<…>` | | | |

## 6. Errors and boundary cases (≥2, real)
Candidates to look for (confirm or discard with real output; do not copy without evidence):
1. A citation quote that is exact but is the *whole* policy text (passes substring check, weak grounding) — typical of the fixture; check whether the live model cites the relevant sentence.
2. Held answer that repeats "3 business days" as a promise instead of "usually, not guaranteed".
3. Paraphrased query ("banks", "percentage charge") — did retrieval return the right doc (see `retrieval` trace event)?
4. Repair path: a case where the first answer failed validation and was fixed by the single repair.
5. Same payment id in two tenants (`pay_shared`): confirm the status differs and the tenant-specific "3 vs 7 business days" is cited.

## 7. Limitations
- 12/28 public cases are small and visible; they do not measure robustness to unseen phrasing or languages.
- Single run per case: no variance estimate. Repeat 3× and report min/max if time allows.
- Exact-substring citation proves the quote exists, not that the answer is entailed by it.
- BM25 + synonym table is not a general multilingual retriever.
