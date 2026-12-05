# AI_USAGE

## Tools used
- **Claude (Anthropic) via Claude Code-style agent session** — generated the first full draft of the application,
  tests, compose/Docker configuration, scripts and documents from the assessment contracts.
- The **LLM under test** (`<provider/model>`) is a runtime component of the product, not a coding tool; see `EVAL.md`.

## How it was used
1. The assistant read `ASSESSMENT.md`, `API_CONTRACT.md`, `MODEL_PROTOCOL.md` and the whole kit before writing code.
2. It drafted the schema, queue, agent loop, validators, approval and execution paths, and tests.
3. It could not run Docker in its environment, so it did **static review and syntax checks only**; I ran every
   command myself (`docs/RUN_ME.md`) and the results in `README.md`/`EVAL.md` are mine, from real runs.
4. `<describe your own reading, changes and what you can explain without AI>`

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

## Rejected suggestions
- A fixed keyword classifier choosing the tool (contract forbids a decorative model call): rejected.
- Deriving the action from final answer text at approval time: rejected; the payload is frozen, hashed and DB-immutable.
- A vector database / broker / agent framework: rejected as unnecessary for the core.

## How the final implementation was verified
`<fill after running>`: `make test` output, `kit/check_core.py`, dev evaluation, `scripts/drill.py` replay, secret scan
(`git grep -nE "sk-|Bearer [A-Za-z0-9]{20,}"` returns only kit fixture tokens), and manual answer inspection in `EVAL.md`.
