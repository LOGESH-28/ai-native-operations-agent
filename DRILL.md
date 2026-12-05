# Failure / recovery drill

Command: `python3 scripts/drill.py` (stack up, idle, fixture mode). It uses the real containers and the kit's admin
fault controls (test scripts only) and counts external effects through the gateway audit. It asserts and prints
`DRILL RESULT: PASS|FAIL`.

| Drill | Injection | Expected observation |
|---|---|---|
| 1 Outage with accepted work | `docker compose stop worker`; submit 3 runs (each returns 202); `restart api`; then `up -d worker` | After the API restart all 3 runs are still `queued` (durable); after the worker starts all become `succeeded` with a `pending_approval` action |
| 2 Worker SIGKILL mid-run | `read_fault=timeout_once` keeps the run in a 10 s tool call; `kill -s KILL worker`; restart | The run is reclaimed once its 20 s lease expires (≤ ~21 s, requirement 30 s) and finishes; trace shows `processing_started` with `attempt` ≥ 2 and a single run; budgets were not reset |
| 3 Lost external response + concurrent approvals | `write_fault=commit_then_disconnect`; 10 concurrent approvals | HTTP codes: one 202, the rest 200; trace has `execution_ambiguous` then `action_executed` (`how=reconciled_after_lost_response`); **exactly 1** receipt at the gateway |

## Recorded replay
Run on 2026-12-05 on Windows 11 / Docker Desktop (WSL2), worker in **fixture** mode (`config_hash=d3bc59503cf10ec1`), idle system, serial. Raw file: `results/drill-output.txt`.
In drill 3 nine approval requests returned 200 (already approved / already executing or done) and one returned 202; the gateway shows exactly one receipt. The drill ran against the fixture model; it exercises the queue, lease, approval and execution paths, which do not depend on the model.
```
[    0.1s] DRILL 1: stop worker, accept work (202), restart api, then start worker
[    1.0s] $ docker compose stop worker
[    1.1s] accepted 3 runs with NO worker running: ['queued', 'queued', 'queued']
[    2.6s] $ docker compose restart api
[    7.7s] after API restart statuses (work still durable): ['queued', 'queued', 'queued']
[    8.5s] $ docker compose up -d worker
[   11.2s] all runs terminal 2.7s after worker start: ['succeeded', 'succeeded', 'succeeded']
[   11.2s] DRILL 2: SIGKILL the worker while a run is in-flight (read fault holds it ~10s), restart, measure reclaim
[   11.9s] run is 'running'; killing worker now
[   12.6s] $ docker compose kill -s KILL worker
[   13.5s] $ docker compose up -d worker
[   32.5s] run succeeded 20.5s after kill; processing_started attempts=[1, 2] (>=2 means it was reclaimed)
[   32.5s] DRILL 3: approve with write fault commit_then_disconnect, 10 concurrent approvals, exactly one effect
[   33.5s] approval HTTP codes: [200, 200, 200, 200, 200, 200, 200, 200, 200, 202]
[   34.1s] action completed; external receipts for action: 1
[   34.1s] trace: request_received > job_admitted > processing_started > retrieval > model_config > model_response > tool_call_selected > tool_result > model_response > result_validated > action_proposed > run_succeeded > action_approved > execution_started > execution_ambiguous > action_executed
{
  "drill1": {
    "statuses_after_api_restart": [
      "queued",
      "queued",
      "queued"
    ],
    "final": [
      "succeeded",
      "succeeded",
      "succeeded"
    ],
    "actions": [
      "pending_approval",
      "pending_approval",
      "pending_approval"
    ]
  },
  "drill2": {
    "final": "succeeded",
    "seconds_from_kill_to_terminal": 20.5,
    "attempts": [
      1,
      2
    ],
    "under_30s_after_lease_expiry": true
  },
  "drill3": {
    "approval_codes": [
      200,
      200,
      200,
      200,
      200,
      200,
      200,
      200,
      200,
      202
    ],
    "action": "completed",
    "external_receipts": 1,
    "ambiguous_then_reconciled": true
  }
}
DRILL RESULT: PASS
```
Manual equivalents if you prefer to type: `docker compose kill -s KILL worker`, `docker compose up -d worker`,
`curl -s localhost:8091/__admin/audit -H 'Authorization: Bearer kit-admin-token'` (kit admin: tests only).
