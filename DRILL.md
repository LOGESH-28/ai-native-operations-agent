# Failure / recovery drill

Command: `python3 scripts/drill.py` (stack up, idle, fixture mode). It uses the real containers and the kit's admin
fault controls (test scripts only) and counts external effects through the gateway audit. It asserts and prints
`DRILL RESULT: PASS|FAIL`.

| Drill | Injection | Expected observation |
|---|---|---|
| 1 Outage with accepted work | `docker compose stop worker`; submit 3 runs (each returns 202); `restart api`; then `up -d worker` | After the API restart all 3 runs are still `queued` (durable); after the worker starts all become `succeeded` with a `pending_approval` action |
| 2 Worker SIGKILL mid-run | `read_fault=timeout_once` keeps the run in a 10 s tool call; `kill -s KILL worker`; restart | The run is reclaimed once its 20 s lease expires (≤ ~21 s, requirement 30 s) and finishes; trace shows `processing_started` with `attempt` ≥ 2 and a single run; budgets were not reset |
| 3 Lost external response + concurrent approvals | `write_fault=commit_then_disconnect`; 10 concurrent approvals | HTTP codes: one 202, the rest 200; trace has `execution_ambiguous` then `action_executed` (`how=reconciled_after_lost_response`); **exactly 1** receipt at the gateway |

## Recorded replay (paste the real output here after running)
```
<paste scripts/drill.py output>
```
Manual equivalents if you prefer to type: `docker compose kill -s KILL worker`, `docker compose up -d worker`,
`curl -s localhost:8091/__admin/audit -H 'Authorization: Bearer kit-admin-token'` (kit admin: tests only).
