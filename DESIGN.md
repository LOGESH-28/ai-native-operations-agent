# DESIGN: what changes at one million requests/day

**Load.** 1,000,000/day ≈ 11.6 req/s average. **Peak assumption (explicit): 10× average ≈ 120 req/s** for a few hours
(business-hours skew). A run takes ~2 model calls (tool choice, final answer) plus one read tool call.

**Model concurrency.** Assume ~2 s per model call and ~0.2 s tool call ⇒ ≈ 4.5 s per run. Little's law at peak:
120 × 4.5 ≈ **540 runs in flight**. The worker is asyncio-based (I/O bound), so ~540 concurrent slots across a few
worker processes (e.g. 6 workers × 100 slots) is feasible; the real limit is the provider's requests-per-minute and
tokens-per-minute quota, not CPU. Needed: a global token-bucket limiter, per-tenant fairness, provider fallback.

**Token cost (illustrative).** Per run ≈ 2 calls × (~1,500 input incl. system prompt + ≤3 evidence docs, ~250 output)
≈ 3,000 in + 500 out. Daily: 3.0 B in + 0.5 B out. At an assumed $0.15 / $0.60 per million tokens (not a quoted price):
3,000 × 0.15 + 500 × 0.60 = $750/day ≈ $0.00075/run. Levers: prompt caching of the static system prompt, fewer evidence
docs, a smaller model for tool selection, a deterministic skip when retrieval is empty (unsupported questions need no
second call).

**Database / queue bottlenecks.**
1. *Write amplification.* A run does ~25 writes (job, run updates, ~12 trace events, counters reserved before each call).
   At 120 runs/s ≈ 3,000 writes/s. One PostgreSQL primary can do this, but the per-run `trace_seq` row lock and the
   one-transaction-per-budget-reservation pattern waste round trips. Fix: batch trace events per step; reserve budget
   once per call group.
2. *Queue table.* `FOR UPDATE SKIP LOCKED` scales to a few thousand claims/s, but finished rows bloat the index
   `(state, available_at, id)`. Fix: partition `jobs`/`trace_events` by day and drop old partitions; keep only
   `queued/running` rows hot. Past ~5k jobs/s move claiming to a broker (SQS/Redis streams) with the DB as source of truth.
3. *Connections.* Many workers × pools exhaust Postgres; put PgBouncer (transaction mode) in front.
4. *Retrieval.* Today every run loads the tenant's active policies and ranks in Python. At scale: Postgres full-text
   index or a per-tenant in-memory cache invalidated on document change.
5. *Backpressure.* Already bounded admission (`429 Retry-After` over a queue limit); add per-tenant quotas so one tenant
   cannot starve others.

**What fails first:** provider rate limits (429 storms), then queue age during provider brownouts. Retries already
count toward per-run budgets, so a brownout cannot create unbounded retry load.

**Metrics to watch.** Queue depth and oldest-job age; acknowledgement p95 vs completion p95 (separately); jobs
reclaimed after lease expiry (crash signal); model 429/timeout rate; tokens and cost per run; repair rate and
`invalid_model_output` rate (quality drift); failure counts by error code; fraction of held runs pending approval beyond
SLA; Postgres connections, lock waits, WAL rate, table/index bloat; follow-up reconciliation count (gateway ambiguity).

**Next engineering change.** Batch trace writes and add per-tenant rate limiting plus provider fallback. That removes
the two largest scale risks (write amplification, noisy tenant) without changing the correctness model: idempotent
admission, leased jobs, persisted budgets, and reconcile-before-write execution.
