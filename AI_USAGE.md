# AI_USAGE

## Tools used
- **ChatGPT (OpenAI)**: used to turn the assessment requirements into one structured build prompt. It did not write application code.
- **Claude (Anthropic) via Claude Code-style agent session** — generated the first full draft of the application,
  tests, compose/Docker configuration, scripts and documents from the assessment contracts.
- The **LLM under test** (Groq `openai/gpt-oss-120b`) is a runtime component of the product, not a coding tool; see `EVAL.md`.

## How it was used
1. The assistant read `ASSESSMENT.md`, `API_CONTRACT.md`, `MODEL_PROTOCOL.md` and the whole kit before writing code.
2. It drafted the schema, queue, agent loop, validators, approval and execution paths, and tests.
3. It could not run Docker in its environment, so it did **static review and syntax checks only**; I ran every
   command myself (`docs/RUN_ME.md`) and the results in `README.md`/`EVAL.md` are mine, from real runs.

4. **My own work.** My process, in order:
   - I read the assessment PDF and the contracts myself until I understood the requirements.
   - I gave the requirements to ChatGPT and used it to write one structured, detailed prompt for the build.
   - I gave that prompt to Claude, which produced the first full draft of the code, tests, Docker setup and documents.
   - I did not accept the draft as correct. I installed the toolchain on my Windows 11 machine (Docker Desktop with WSL2; I fixed a stale
     `wsl` junction left by an older Docker install on another drive) and went through the requirements one by one, running every
     command by hand and pasting the real output back whenever something failed, until each check passed. This took about 7.5 to 8 hours.
   - I chose the live model (Groq `openai/gpt-oss-120b`), checked with the recruiter that free-tier use was acceptable, and kept the API
     key only in my git-ignored `.env` and local shell.
   - The live dev runs failed twice (7/16, 8/16). I kept those files, read the traces, and found the provider was rejecting the final-answer
     call; the fix gave 16/16. I froze the configuration at commit `23b7f8c` before running the public audit once.
   - I read six answers myself and recorded errors and boundary cases in `EVAL.md`.
   

## Errors found in AI-generated work (found by review of the draft, before first run)
These were real defects in the first draft, caught by reading it against the contract and library semantics:

1. **JSON `null` vs SQL `NULL` (important).** The draft cleared `runs.result` with `result=None` on a JSONB column.
   SQLAlchemy stores Python `None` in JSON columns as JSON `null`, which is `NOT NULL` in SQL, so the
   `CHECK ((status='succeeded') = (result IS NOT NULL))` would reject every failed run (and `error=None` would store
   `'null'`). *Changed:* columns use `JSONB(none_as_null=True)`; the failure path no longer writes `result`.
2. **Strict validation of nested objects.** The draft validated model output with `model_validate(obj, strict=True)`;
   in strict Python mode nested models may be rejected for plain dicts, which would reject valid answers.
   *Changed:* validate through JSON mode (`model_validate_json`), keeping strict scalar types (`"2"`≠2, `"false"`≠false).
3. **Crash on non-ASCII input.** `hmac.compare_digest(str, str)` raises `TypeError` for non-ASCII strings, so a hash
   like `"é…"` in the approve body would have produced HTTP 500 instead of 409. *Changed:* compare encoded bytes;
   added `test_non_ascii_hash_is_409_not_500`.
4. **Tests that would fail on the second run.** Early tests asserted the kit's receipt list was empty / contained only
   one tenant, but the kit state persists in a Docker volume across runs. *Changed:* assert deltas before/after.
5. **Explicit `payment_id: null`** was accepted by the draft schema (`Optional[str]`), contradicting the contract
   ("absent optional fields distinct from malformed nulls"). *Changed:* a before-validator rejects explicit null (400).

## Errors found only when running against the real provider (after the first run)
6. **Provider blocked the default user agent.** The first preflight returned `HTTP 403 error code: 1010` from Groq's edge
   (it blocks the stdlib/default Python agent). *Changed:* explicit `User-Agent` in the adapter and the preflight script.
7. **Final answer rejected by the provider (the big one).** Live dev was 7/16, then 8/16: `gpt-oss-120b` tried to deliver
   its final JSON as a call to a tool named `json`, and Groq returned 400 `tool_use_failed`. The first trace only said
   `status 400`, so I had the provider message added to the trace and read the cause from it. *Changed:* the final-answer
   call declares no tools; result 16/16 with no prompt change. The draft had also never recorded provider error text.
8. **Tests silently used the live provider.** `os.environ.setdefault("LLM_MODE","fixture")` in `tests/conftest.py` does not
   override a value set by compose, so with `.env` in live mode 5 fault-injection tests failed and spent real tokens.
   *Changed:* tests force the fixture model, URL, key and model name.

## Rejected suggestions
- A fixed keyword classifier choosing the tool (contract forbids a decorative model call): rejected.
- Deriving the action from final answer text at approval time: rejected; the payload is frozen, hashed and DB-immutable.
- A vector database / broker / agent framework: rejected as unnecessary for the core.

## How the final implementation was verified
I ran everything myself on Windows 11 / Docker Desktop on 2026-12-05: 175 tests passed (`test-output.txt`; re-run after the
late changes, no failures); `kit/check_core.py` 14/14; fixture dev 16/16; live dev 7/16, 8/16, 16/16 (all kept, with causes in
`EVAL.md`); frozen live audit 12/12 at commit `23b7f8c`; recovery drill PASS (`results/drill-output.txt`); six answers read by
hand in `EVAL.md` section 5. Secret scan: see the final-checks step (`.env` is git-ignored and never committed).
