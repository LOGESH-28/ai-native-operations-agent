# AI-Native Operations Agent

A small operations agent for payment-support requests. It retrieves **tenant-scoped, active policy** evidence,
lets a real LLM choose the `get_payment_status` read tool, validates everything the model produces on the server,
proposes a follow-up for a **human reviewer**, and executes the approved follow-up **exactly once** with durable
state in PostgreSQL that survives API and worker restarts.

> **Verification status (be honest in the walkthrough).** The code was written and syntax-checked in an environment
> with no Docker daemon, so nothing here has been executed yet. Run `docs/RUN_ME.md` and fill the table at the end of
> this file with *real* results. Fixture-mode results are systems evidence only; they are **not** AI results.

- Official contracts (unchanged): `ASSESSMENT.md`, `API_CONTRACT.md`, `MODEL_PROTOCOL.md`. The original pack README is `PACK_README.md`.
- `kit/` is the supplied kit and is **unmodified**. Application code is in `app/`.
- Learning material for the walkthrough: `docs/TEACHING.md` (explanations + 20 interview questions).

## Architecture

```
 User / Reviewer ──HTTP──▶ FastAPI api (:8090)                       Independent worker (N asyncio slots)
                          │ 401 auth (token→tenant,role, server-side)   │ claim job (FOR UPDATE SKIP LOCKED + lease)
                          │ 400/413 validation, 409 idempotency         │ 1 retrieve  (SQL: tenant+active+policy → BM25)
                          │ 404 cross-tenant, 403 reader approve        │ 2 LLM  ──tool_calls──▶ server validates (name,args)
                          ▼                                              │ 3 read tool via kit gateway (tenant injected by server)
                    ┌───────────── PostgreSQL 16 (owns ALL state) ──────────────┐ 4 LLM final JSON ─▶ server validates
                    │ documents runs jobs actions approvals                     │ 5 commit result + action(pending) + trace
                    │ execution_receipts trace_events                           │ 6 approved? reconcile → eligibility → POST (stable key)
                    └────────────────────────────────────────────────────────────┘
 kit gateway (:8091): fixture model, GET payment, POST/GET follow-ups (idempotent), admin faults (tests only)
```

Run lifecycle: `POST /v1/runs` → one transaction inserts the run **and** its job (+ first trace events) → **then** 202.
Worker: retrieval → model → validated tool → read tool → model → validated result → one transaction stores result,
the immutable action (`pending_approval`) and marks the job done. `POST …/approve` stores the approval and an
`execute_action` job in one transaction, then returns 202. The worker reconciles/executes and stores the receipt.

### Database (see `migrations/versions/0001_initial.py`)

| Table | Purpose / key constraints |
|---|---|
| `documents` | PK (tenant, document, version); `status`, `authority` CHECKs |
| `runs` | `UNIQUE(tenant_id, request_id)` (idempotency), fingerprint, status, `result`/`error` JSONB, persisted budgets `model_calls≤6, tool_calls≤3, repairs≤1`, `trace_seq`; CHECK result⇔succeeded; trigger: result immutable |
| `jobs` | `kind` run/execute_action, `dedupe_key UNIQUE`, `state`, `lease_expires_at`, `attempts`; index `(state, available_at, id)` |
| `actions` | one per run, frozen payload + `payload_hash` + `idempotency_key UNIQUE`; trigger: payload columns immutable |
| `approvals` | `UNIQUE(action_id)`, approver key-id, role, hash |
| `execution_receipts` | PK action_id, gateway receipt JSON |
| `trace_events` | `UNIQUE(run_id, seq)`, UTC `at`, JSONB `data` |

### Action hash canonicalisation
`payload = {"type":"create_followup","tenant_id":<authenticated tenant>,"payment_id":…,"reason":…}` →
`json.dumps(payload, sort_keys=True, separators=(',',':'), ensure_ascii=True)` → UTF-8 → SHA-256 lowercase hex.
External key: `followup-<action_id>` (one per action, never regenerated).

## Setup and commands

Needs only Docker (Compose v2) and make (Python 3.11+ only for the kit's host scripts).

```bash
cp .env.example .env                  # local fixture values only; never commit real keys
docker compose up -d --build          # db, kit, api (migrates+seeds), worker
curl localhost:8090/healthz           # {"ready":true}
make seed                             # idempotent import of ASSESSMENT_DATA_DIR/documents.json
make test                             # real tests inside containers (throwaway DB assessment_test)
python3 kit/check_core.py             # smoke checks (app in fixture mode)
python3 kit/evaluate.py --out results/dev.jsonl
# real model: put LLM_* in .env (LLM_MODE=live), `docker compose up -d --build --force-recreate api worker`, then:
python3 scripts/llm_preflight.py      # optional: provider supports tool calling?
python3 kit/evaluate.py --cases kit/data/audit.jsonl --out results/audit.jsonl
python3 scripts/eval_report.py results/audit.jsonl --in-rate <usd/1M in> --out-rate <usd/1M out>
python3 scripts/drill.py              # failure/recovery drill (see DRILL.md)
```

### Environment variables

| Variable | Default (compose) | Notes |
|---|---|---|
| `DATABASE_URL` | `postgresql://assessment_ai:…@db:5432/assessment_ai` | plain URL accepted; asyncpg is added in code |
| `KIT_BASE_URL`, `KIT_TOOL_TOKEN` | `http://kit:8091`, `kit-tool-token` | fall back to `TOOL_BASE_URL`/`TOOL_API_KEY` from `.env.example` |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` | kit fixture | any OpenAI-compatible Chat Completions provider with function calling |
| `LLM_MODE` | `fixture` | `fixture` or `live`; the worker **refuses** `live` with the fixture URL/model and `fixture` with a real one |
| `LLM_TEMPERATURE`, `LLM_MAX_TOKENS`, `LLM_JSON_MODE` | `0`, `1024`, `0` | empty value omits the parameter (some models reject it) |
| `DATA_DIR` | `/assessment-data` | read-only mount of `${ASSESSMENT_DATA_DIR:-./kit/data}`; `auth.json` + `documents.json` |
| `MODEL_CALL_TIMEOUT`, `TOOL_CALL_TIMEOUT`, `RUN_DEADLINE_SECONDS` | 10, 10, 60 | can only be lowered (contract maxima are clamped) |
| `JOB_LEASE_SECONDS`, `JOB_HEARTBEAT_SECONDS`, `WORKER_POLL_SECONDS` | 20, 5, 0.5 | reclaim ≤ lease + poll ≈ 20.5 s (< 30 s) |
| `WORKER_CONCURRENCY`, `MAX_QUEUE_DEPTH` | 4, 5000 | queue full ⇒ 429 + Retry-After |

### API examples
```bash
H='-H Content-Type:application/json'
curl -s $H -H 'Authorization: Bearer atlas-reviewer-key' localhost:8090/v1/runs \
  -d '{"request_id":"demo-1","message":"My payout is held. Please arrange a follow-up.","payment_id":"pay_held"}'
curl -s -H 'Authorization: Bearer atlas-reviewer-key' localhost:8090/v1/runs/<run_id>
curl -s $H -H 'Authorization: Bearer atlas-reviewer-key' localhost:8090/v1/runs/<run_id>/approve \
  -d '{"action_id":"<action_id>","payload_hash":"<payload_hash>"}'
curl -s -H 'Authorization: Bearer atlas-reviewer-key' localhost:8090/v1/runs/<run_id>/trace
```

## Main guarantees (and where enforced)

| Guarantee | Mechanism |
|---|---|
| No 202 before durable admission | run + job inserted in one DB transaction, 202 sent after commit; DB error ⇒ 503 + Retry-After |
| One run per (tenant, request_id), concurrent-safe | `UNIQUE(tenant_id, request_id)` + `ON CONFLICT DO NOTHING`; fingerprint mismatch ⇒ 409 |
| Tenant isolation | tenant from server-side token map; every query filters by it; retrieval filters in SQL; gateway call injects it; cross-tenant ⇒ 404 |
| Model cannot act | only `get_payment_status` accepted; exact args `{payment_id}` == requested id; write endpoint not exposed; approval is a separate authenticated API |
| Only grounded, valid results persist | strict schema + business rules + exact-substring citation check against the evidence actually supplied; ≤1 repair; else failed run, no action |
| Bounded agent | budgets persisted and reserved *before* each call (DB CHECKs); 10 s call timeout; 60 s deadline; Retry-After honoured only if it fits |
| Crash recovery | lease + heartbeat; expired leases are re-claimed; attempt cap ⇒ `too_many_attempts`; terminal runs are never re-run |
| Exactly-once follow-up | approval row + `UNIQUE` jobs/actions; stable key; reconcile via GET before POST and after any ambiguous failure; own eligibility check (`held`) |
| Immutable proposal | DB triggers block changes to action payload and succeeded result; approval bound to action_id + hash |
| No secrets in traces | key-name and value redaction in `trace.scrub`; no chain-of-thought stored |

**Known limits (honest):** an uncertain model call may be repeated after a crash (extra cost, same budget);
semantic faithfulness of answers (e.g. a promised date) is not machine-checkable beyond the exact-citation rules and
needs the manual inspection in `EVAL.md`; the processing deadline restarts for a reclaimed job but budgets do not;
retrieval is lexical BM25 with a small synonym table.

## Machine, time, unfinished work (fill in)

- Machine: Intel Core i5-13420H (8 cores), 16 GB RAM, Windows 11 Home Single Language, Docker 29.10.1 (Docker Desktop, WSL2 backend), host Python 3.10 for the kit scripts. `make` is not installed on this machine, so the `make` targets were run as their plain `docker compose` equivalents (see `docs/RUN_ME.md`).
- Focused time: about 7.5 hours wall-clock on 2026-12-05 (about 11:00 to 18:40 IST, from my first chat message to the last run; includes installing Docker/WSL). Hard cap 12 h.
- Unfinished / not done: no reviewer UI; no load test; single-worker drill only (two-worker race covered by a test, not a container drill); the drill ran in fixture mode; live results are one run per case on the Groq free tier (no variance estimate); no claim-level grounding check (see `EVAL.md` section 6.2).

## Results table (fill with real output)

| Command | Result | Date |
|---|---|---|
| `docker compose up -d --build` | 4 services healthy (db, kit, api, worker) | 2026-12-05 |
| `make seed` | `imported: 12` | 2026-12-05 |
| `make test` | 175 passed, 1 warning in 72.25s (`test-output.txt`, run after the Groq compatibility changes and the test-isolation fix; first run before them: 175 passed in 71.47s) | 2026-12-05 |
| `python3 kit/check_core.py` | 14/14 | 2026-12-05 |
| `python3 kit/evaluate.py --out results/dev.jsonl` (fixture) | 16/16 (systems test, not AI) | 2026-12-05 |
| `python3 kit/evaluate.py --cases kit/data/audit.jsonl …` (live model) | 12/12 proxy checks, Groq `openai/gpt-oss-120b`, config_hash `ac77ee5e6c650a07`, commit `23b7f8c`; live dev 7/16, 8/16, 16/16 (see `EVAL.md`) | 2026-12-05 |
| `python3 scripts/drill.py` | `DRILL RESULT: PASS` (`DRILL.md`) | 2026-12-05 |
