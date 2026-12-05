# TEACHING GUIDE — understand it, defend it, change it

Read this with the code open. Each section ends with the file/function to point at in the walkthrough.

## Code map (where to look first)

| Topic | File → function |
|---|---|
| Routes, 202-after-commit, approve | `app/main.py` → `create_run`, `approve`, `get_run`, `get_trace` |
| Schemas and request rules | `app/schemas.py` → `RunRequest`, `run_fingerprint`, `AgentResult` |
| Auth (token → tenant/role) | `app/auth.py` → `AuthStore.lookup` |
| Retrieval | `app/retrieval.py` → `retrieve`, `bm25` |
| Agent loop (model ↔ tool) | `app/agent.py` → `_agent_loop`, `process_run` |
| Validation of model output | `app/validation.py` → `validate_tool_calls`, `validate_result` |
| Queue / lease | `app/queue.py` → `CLAIM`, `heartbeat`; `app/worker.py` → `handle_job` |
| Exactly-once execution | `app/execution.py` → `execute_action` |
| Tables and triggers | `migrations/versions/0001_initial.py` |
| Tests | `tests/` (`conftest.py` explains the harness) |

## 1. What problem this solves
Employees ask "where is my payout?" or "what is the fee?". A support agent must (a) read the *right company's current
policy*, (b) look up the *real* payment status, (c) answer without inventing facts or promising dates, and (d) for a
held payment, ask a human to approve opening a follow-up. We automate (a)–(c) with an LLM and keep (d) human-controlled.
The hard part is not the LLM call; it is making the whole system safe when things fail.

## 2. Why this is an agent, not a chatbot
A chatbot only replies with text. This system lets the model **choose a tool** (`get_payment_status`), receives
real data back, then writes the final result, and it produces a **structured proposal** that can lead to a real side
effect (a follow-up record). Because the model's choices drive actions, everything it outputs is treated as untrusted.

```
request ─▶ retrieve policy ─▶ LLM ─▶ "call get_payment_status(pay_held)" ─▶ server checks ─▶ gateway read
                                  ◀────────────────── {"status":"held"} ◀─────────────────────┘
                                  ─▶ final JSON (answer, citation, proposed_action) ─▶ server validates ─▶ saved
```

## 3. What RAG does here
RAG = Retrieval-Augmented Generation: fetch relevant text first, give *only that* to the model, make the answer cite it.
Here retrieval is plain SQL + BM25 (a keyword scoring formula). Crucially the **SQL filter is the security boundary**:
`tenant_id = <caller's tenant> AND status='active' AND authority='policy'`. Other tenants, old versions, the hostile
"community post" and the internal-reference doc are never loaded, so the model cannot leak or obey them.
BM25 ranks the remaining few docs (top 3). A small synonym table helps paraphrases ("charge"→"fee", "banks"→"account").

## 4. How the LLM chooses tools
We send the model the tool schema (`get_payment_status` with one string argument). The model replies either with text
or with `tool_calls`. We do **not** pre-decide with keywords: if a `payment_id` exists the system prompt tells the model to
call the tool, and if it answers without calling it, the server rejects the answer and asks once more (that uses the repair).
The model's call is then checked by `validate_tool_calls`: exactly one call, name must be `get_payment_status`, arguments
must be exactly `{"payment_id": <the requested id>}`. Extra fields (e.g. `tenant_id`), other tools, other ids → rejected and traced.

## 5. How the payment tool works
The server (not the model) calls `GET /v1/payments/{id}?tenant_id=<authenticated tenant>` on the kit gateway with the
backend-only tool token. The tenant comes from the authenticated run row. The result (`held|paid|missing`) goes back to the model as a
standard `tool` message. The server also remembers the observed status and later requires the model's `payment_status`
to equal it, so the model cannot claim "paid" when the tool said "held".

## 6. How the backend validates model output
`validate_result` is a pure function with these rules (all in `app/validation.py`): schema (strict types, bounds),
route/needs_human consistency, status equals tool result, held ⇒ exactly one `create_followup` for the *same* payment id,
paid/missing/policy/unsupported ⇒ no action, citations only from the evidence we supplied, **quote is an exact substring**
of that document+version, ≤5 citations. Invalid → one repair prompt listing the errors → else the run is `failed` with a
machine code and **no action is stored**. Unknown extra keys are dropped, never acted on.

## 7. Why PostgreSQL
It owns all durable state so any process can die: runs, jobs (the queue), actions, approvals, receipts, trace. It gives us
*constraints* (unique idempotency key, CHECKs, triggers) and *transactions* (run + job created together; result + action +
job-done committed together). A separate broker would add a second place where "accepted" work could be lost.

## 8. What idempotency means
Doing the same request twice has the same effect as doing it once.
- **Client request**: `(tenant, request_id)` is UNIQUE. Same inputs → same run id, no second model run. Different inputs → 409.
- **External follow-up**: each action has one stable key `followup-<action_id>`. The gateway returns the same receipt when it
  sees the key again, so a retry cannot create a second follow-up.

## 9. Why human approval is necessary
A model can be wrong or manipulated. Creating a follow-up changes the outside world, so a same-tenant **reviewer** must approve
the *exact* stored action: the approve call carries `action_id` and `payload_hash` (SHA-256 of the frozen payload). The
payload is DB-immutable, so nobody — including later model text — can change what was approved. Readers get 403; other
tenants get 404.

## 10. How tenant isolation works (defence in depth)
1. Token → tenant/role from `auth.json` on the server; body/headers/model never choose tenant.
2. Every run/action/trace query has `tenant_id = caller`; other tenants' ids return 404 (indistinguishable from missing).
3. Retrieval filters by tenant in SQL before ranking.
4. The gateway read call injects the authenticated tenant; a model-supplied `tenant_id` argument is rejected.
5. Traces are redacted and only contain the caller's own evidence IDs.

## 11. How the worker recovers after a crash
Jobs are rows. A worker *claims* one with `FOR UPDATE SKIP LOCKED`, sets `lease_expires_at = now()+20s`, and renews it every 5 s
(heartbeat). If the worker dies, nobody renews; after ≤20 s any worker's claim query matches `state='running' AND lease_expired`
and re-takes the job (`attempts+1`). Model/tool/repair budgets live in the `runs` row and are reserved *before* each call, so a
restart cannot grant new budget. After too many attempts the run fails with `too_many_attempts`.

```
queued ──claim──▶ running(lease) ──done──▶ done
                      │ crash (no heartbeat)
                      └─ lease expires ──▶ claimable again (attempt 2)
```

## 12. How evaluation works
`kit/evaluate.py` submits each labelled case through the real API, waits, and checks: route, payment_status, needs_human,
action presence, expected citation (doc id + version) and that every quote is an exact substring of the active policy.
These are *proxies*. A cited document id does not prove the answer follows from it, so we also read answers manually.
Development cases are for tuning; the audit set is run once after freezing prompt/config (hash recorded in the trace).

## 13. What happens in each important failure

| Failure | What the system does |
|---|---|
| Model returns invalid JSON | trace `result_rejected` → 1 repair → else `failed: invalid_model_output`, no action |
| Model calls unknown tool / adds `tenant_id` / other payment id | rejected, traced, gateway **not** called; 1 repair; second time `failed: invalid_tool_call` |
| Model loops calling the tool | stops at 3 tool calls → `failed: tool_budget_exhausted` (max 6 model calls) |
| Model/tool 429 | wait `Retry-After` if it fits the 60 s deadline (counts toward budget) else `failed: …_rate_limited` |
| Model/tool timeout (10 s) | retried within budget, else `failed` with a code |
| Quote not in evidence / wrong version / status mismatch | validation fails → repair → failed; nothing persisted |
| Worker killed mid-run | lease expires ≤20 s, another claim resumes; budgets unchanged |
| API restart | nothing in memory matters; 202'd work is in Postgres |
| Gateway commits follow-up but drops response | worker does GET with the same key → finds receipt → completes; never a second POST |
| Same approval sent many times / concurrently | action row locked; one 202, others 200; one job; one effect |
| Payment is paid/missing at execution time | app's own eligibility check refuses → action `failed: not_eligible` |
| External outcome never confirmable | after max attempts `failed: execution_unconfirmed` (never "success by assumption") |

---

# 20 likely interview questions (short, accurate answers)

**1. When exactly do you return 202?** After one DB transaction has committed the run row *and* its job row. If the DB is unavailable I return 503 + Retry-After instead, so a 202 is never followed by lost work.

**2. How do you make duplicate and concurrent identical requests produce one run?** `UNIQUE(tenant_id, request_id)` plus `INSERT … ON CONFLICT DO NOTHING RETURNING`. The loser re-selects the existing row, compares the stored fingerprint (SHA-256 of canonical business inputs), returns the same run id or 409 if inputs differ. The database, not application code, enforces it.

**3. Why is the fingerprint separate from request_id?** request_id is the key; the fingerprint detects reuse of that key with different message/payment_id. An absent `payment_id` is omitted from the fingerprinted JSON so it differs from any present value; explicit `null` is rejected as malformed.

**4. How does the model "choose" the tool and how do you know it isn't decorative?** The tool schema is offered with `tool_choice=auto`; no keyword router exists. If a payment_id is present and the model answers without a tool call, the server rejects it. The final `payment_status` must equal what the tool returned, so the answer depends on the tool result. Traces show `tool_call_selected` and `tool_result`.

**5. What do you validate on a tool call?** Exactly one call; function name equals `get_payment_status`; arguments parse to an object with exactly `payment_id`; the id equals the requested id; a run without a payment_id may not call it. Anything else is rejected before the gateway is touched.

**6. How is tenant isolation enforced if the model is manipulated?** The model never receives other tenants' data (SQL filter before retrieval) and cannot pass a tenant (rejected). The server injects the authenticated tenant into gateway calls. Even a fully compromised model output cannot read another tenant.

**7. What stops prompt injection from the hostile community post?** It is `authority='untrusted'` so the retrieval SQL never selects it. A user message may contain injection text, but the model has no approve/execute tool, validation rejects unauthorized outputs, and approval is a separate authenticated HTTP call.

**8. What exactly is in the payload hash and why?** SHA-256 of canonical JSON of `{type, tenant_id, payment_id, reason}` (sorted keys, compact separators, ASCII). The reviewer approves a hash of what they saw; the DB trigger prevents changing those columns, so execution always uses what was approved.

**9. Two reviewers approve at the same time. What happens?** `SELECT … FOR UPDATE` on the action row serializes them. The first changes `pending_approval→approved`, inserts the approval and a job (UNIQUE `dedupe_key`), commits, returns 202. The second sees `approved`, returns 200 with the same action id. Only one job exists.

**10. Gateway committed but the response was lost. How do you avoid a duplicate?** Reconcile-first: before any POST I `GET /v1/followups/{key}`; after a timeout/disconnect on POST I GET again with the same key. If a receipt exists I record it. If still unknown I retry later with the *same* key, which the gateway dedupes. I never infer success or failure from a timeout.

**11. Why also check eligibility in your own code?** The gateway's refusal is not my policy. Before writing I re-read the payment; if it is not `held` the action fails `not_eligible`. Also paid/missing runs never create an action at all.

**12. How does worker recovery work and why < 30 s?** Lease 20 s, heartbeat 5 s, poll 0.5 s. A crashed worker stops heartbeating; after ≤20 s the claim query matches the expired `running` job. Worst case ≈ 20.5 s after the last heartbeat.

**13. Why can't a restart loop forever or reset the budget?** Counters `model_calls`, `tool_calls`, `repairs` are in the `runs` row with CHECK limits and are incremented (committed) before each call. A new worker continues from the stored values; `attempts` also caps reclaim cycles (`too_many_attempts`).

**14. What are the transaction boundaries of one run?** (1) API: insert run+job+trace → commit → 202. (2) Worker start: mark running + trace. (3) Each budget reservation and trace write is its own small transaction. (4) Final: one transaction stores result, the action row, trace, and marks the job done. Approve: one transaction (approval, action status, exec job, trace). Execution: lock/mark executing; external call outside any DB transaction; then one transaction to store receipt+complete.

**15. What do you do about a model that returns a quote that is slightly paraphrased?** It fails the exact-substring check, the repair prompt says which quote was not exact, the model gets one retry; if still wrong the run fails and nothing is stored. That is deliberate: an unverifiable citation is worse than escalation.

**16. What is `trace_seq` for?** A per-run counter, incremented with `UPDATE runs … RETURNING`, so concurrent writers (API approval and worker) get strictly increasing, gap-free sequence numbers; `UNIQUE(run_id, seq)` backs it up.

**17. Why not hold a DB transaction during the model/tool call?** It would hold locks and connections for seconds and a crash would roll back nothing useful. Instead durable state transitions are small and the external effect is made idempotent.

**18. What would you do for one million requests/day?** Peak ≈ 120 rps (assumption), ≈ 540 in-flight runs. Bottlenecks: provider rate limits and tokens, trace write amplification, queue table bloat. Mitigate with global/tenant rate limiting, batched trace writes, partitioning, PgBouncer, provider fallback. See `DESIGN.md`.

**19. Which of your tests are most meaningful and which mock things?** They run the real FastAPI app, real worker functions, real PostgreSQL and the kit gateway (faults via its admin API). The only double is `ScriptedLLM`, used to inject hostile model outputs through the real validation path; it is a test double, not an AI result.

**20. What are the known weaknesses?** Lexical retrieval; answer semantics beyond exact citation can't be machine-verified (manual review required); an uncertain model call can be repeated after a crash (extra cost); only one real-model run per case so no variance estimate; no UI; single-region single-DB.

---

# Small-change exercises (practise before the call)
1. **Change the lease** to 10 s: env `JOB_LEASE_SECONDS=10`, `JOB_HEARTBEAT_SECONDS=3`; rerun drill 2 and compare reclaim time.
2. **Allow 2 repairs** (not allowed by the contract — explain why clamped): see `Settings.max_repairs = min(1, …)`.
3. **Add a new policy synonym** ("refund" → "fee") in `app/retrieval.py: SYNONYMS`; add a retrieval test.
4. **Reject answers that contain a calendar date** when status is held: add a rule in `validate_result`, add a test in `tests/test_validation.py`.
5. **Add a new trace field** (e.g. `top_k`) in `retrieve()`; assert it in `test_trace_is_ordered_complete_and_redacted`.
6. **Trace what happens when a reviewer approves an already completed action**: run the approve twice and read the trace.
