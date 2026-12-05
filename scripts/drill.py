#!/usr/bin/env python3
"""Failure / recovery drill (host side, stdlib only). Run from the repo root with the stack up:

    python3 scripts/drill.py            # fixture mode, serial, idle system

It restarts the REAL api/worker containers with accepted work outstanding and counts external effects at
the kit gateway. It uses the kit admin fault controls (allowed for test scripts) and never modifies the kit.
Paste the full output as the recovery-drill evidence.
"""
import json, subprocess, sys, time, uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "kit"))
from client import request  # noqa: E402  (kit helper, read-only)

API, KIT = "http://localhost:8090", "http://localhost:8091"
ATLAS, ADMIN = "atlas-reviewer-key", "kit-admin-token"
T0 = time.monotonic()


def log(msg):
    print(f"[{time.monotonic() - T0:7.1f}s] {msg}", flush=True)


def dc(*args):
    r = subprocess.run(["docker", "compose", *args], capture_output=True, text=True)
    log("$ docker compose " + " ".join(args) + ("" if r.returncode == 0 else f"   (rc={r.returncode}) {r.stderr.strip()[:200]}"))


def fault(**kw):
    request(KIT, "/__admin/config", "POST", kw, ADMIN)


def audit():
    return request(KIT, "/__admin/audit", token=ADMIN)[1]


def receipts(action_id):
    return [r for r in audit()["receipts"] if r["action_id"] == action_id]


def submit(message, pid=None):
    body = {"request_id": "drill-" + uuid.uuid4().hex[:12], "message": message}
    if pid:
        body["payment_id"] = pid
    code, b = request(API, "/v1/runs", "POST", body, ATLAS)
    assert code == 202, (code, b)
    return b["run_id"]


def get(rid):
    return request(API, f"/v1/runs/{rid}", token=ATLAS)[1]


def poll(rid, want, key, seconds=120):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            run = get(rid)
            if key(run) in want:
                return run
        except Exception:
            pass
        time.sleep(0.5)
    raise SystemExit(f"TIMEOUT waiting for {rid}")


def wait_api():
    for _ in range(120):
        try:
            if request(API, "/healthz")[0] == 200:
                return
        except Exception:
            pass
        time.sleep(1)
    raise SystemExit("api never became healthy")


def trace(rid):
    return request(API, f"/v1/runs/{rid}/trace", token=ATLAS)[1]["events"]


results = {}
fault(model_fault=None, read_fault=None, write_fault=None)

# ---------------------------------------------------------------- Drill 1: accepted work survives api+worker outage
log("DRILL 1: stop worker, accept work (202), restart api, then start worker")
dc("stop", "worker")
rids = [submit("My payout is held. Please arrange a follow-up.", "pay_held") for _ in range(3)]
log(f"accepted {len(rids)} runs with NO worker running: {[get(r)['status'] for r in rids]}")
dc("restart", "api")
wait_api()
after_restart = [get(r)["status"] for r in rids]
log(f"after API restart statuses (work still durable): {after_restart}")
dc("up", "-d", "worker")
t = time.monotonic()
done = [poll(r, {"succeeded", "failed"}, lambda x: x["status"]) for r in rids]
log(f"all runs terminal {time.monotonic() - t:.1f}s after worker start: {[d['status'] for d in done]}")
results["drill1"] = {"statuses_after_api_restart": after_restart, "final": [d["status"] for d in done], "actions": [d["action"]["status"] for d in done]}

# ---------------------------------------------------------------- Drill 2: worker SIGKILLed mid-run, lease reclaim
log("DRILL 2: SIGKILL the worker while a run is in-flight (read fault holds it ~10s), restart, measure reclaim")
fault(read_fault="timeout_once")
rid = submit("My payout is held. Please arrange a follow-up.", "pay_held")
poll(rid, {"running"}, lambda x: x["status"], 30)
log("run is 'running'; killing worker now")
t_kill = time.monotonic()
dc("kill", "-s", "KILL", "worker")
dc("up", "-d", "worker")
run = poll(rid, {"succeeded", "failed"}, lambda x: x["status"], 90)
reclaim = time.monotonic() - t_kill
starts = [e["data"]["attempt"] for e in trace(rid) if e["type"] == "processing_started"]
log(f"run {run['status']} {reclaim:.1f}s after kill; processing_started attempts={starts} (>=2 means it was reclaimed)")
results["drill2"] = {"final": run["status"], "seconds_from_kill_to_terminal": round(reclaim, 1), "attempts": starts, "under_30s_after_lease_expiry": reclaim < 60}
fault(read_fault=None)

# ---------------------------------------------------------------- Drill 3: approval + lost response + concurrent approvals
log("DRILL 3: approve with write fault commit_then_disconnect, 10 concurrent approvals, exactly one effect")
rid = submit("My payout is held. Please arrange a follow-up.", "pay_held")
run = poll(rid, {"succeeded"}, lambda x: x["status"])
aid, h = run["action"]["action_id"], run["action"]["payload_hash"]
fault(write_fault="commit_then_disconnect")
import concurrent.futures as cf
with cf.ThreadPoolExecutor(10) as ex:
    codes = list(ex.map(lambda _: request(API, f"/v1/runs/{rid}/approve", "POST", {"action_id": aid, "payload_hash": h}, ATLAS)[0], range(10)))
log(f"approval HTTP codes: {sorted(codes)}")
final = poll(rid, {"completed", "failed"}, lambda x: (x.get("action") or {}).get("status"))
rec = receipts(aid)
log(f"action {final['action']['status']}; external receipts for action: {len(rec)}")
tr = [e["type"] for e in trace(rid)]
log("trace: " + " > ".join(tr))
results["drill3"] = {"approval_codes": sorted(codes), "action": final["action"]["status"], "external_receipts": len(rec), "ambiguous_then_reconciled": "execution_ambiguous" in tr}

print(json.dumps(results, indent=2))
ok = (
    set(after_restart) == {"queued"} and results["drill1"]["final"] == ["succeeded"] * 3
    and results["drill2"]["final"] == "succeeded" and max(starts) >= 2
    and results["drill3"]["external_receipts"] == 1 and results["drill3"]["action"] == "completed"
)
print("DRILL RESULT:", "PASS" if ok else "FAIL")
raise SystemExit(0 if ok else 1)
