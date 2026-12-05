#!/usr/bin/env python3
"""Summarise an evaluation JSONL (from kit/evaluate.py) using each run's persisted trace.
Reports pass rate, latency, tokens, model/mode/config hash, and cost arithmetic.

    python3 scripts/eval_report.py results/dev.jsonl --in-rate 0.15 --out-rate 0.60   # USD per 1M tokens
Rates are YOUR provider's published prices; with the fixture, tokens are synthetic (cost is meaningless).
"""
import argparse, json, statistics, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "kit"))
from client import request  # noqa: E402

p = argparse.ArgumentParser()
p.add_argument("results"); p.add_argument("--api", default="http://localhost:8090")
p.add_argument("--in-rate", type=float, default=0.0); p.add_argument("--out-rate", type=float, default=0.0)
a = p.parse_args()
rows = [json.loads(x) for x in Path(a.results).read_text().splitlines() if x.strip()]
tin = tout = calls = tools = repairs = 0; lat = []; cfgs = set(); out = []
for r in rows:
    run = r.get("run") or {}
    rid = run.get("run_id")
    info = {"case": r["case_id"], "passed": r["passed"], "problems": r.get("problems"), "seconds": r["seconds"]}
    if rid:
        tok = r["case_id"].split("-")[0] + "-reviewer-key"
        ev = request(a.api, f"/v1/runs/{rid}/trace", token=tok)[1].get("events", [])
        for e in ev:
            d = e["data"]
            if e["type"] == "model_config": cfgs.add((d["mode"], d["provider"], d["model"], d["temperature"], d["config_hash"]))
            if e["type"] == "model_response":
                calls += 1; u = d.get("usage") or {}; tin += u.get("prompt_tokens", 0); tout += u.get("completion_tokens", 0)
            if e["type"] == "tool_result": tools += 1
            if e["type"] == "repair_requested": repairs += 1
        res = run.get("result") or {}
        info.update(route=res.get("route"), status=res.get("payment_status"), action=bool(res.get("proposed_action")), error=(run.get("error") or {}).get("code"))
    lat.append(r["seconds"]); out.append(info)
n = len(rows); ok = sum(r["passed"] for r in rows)
cost = tin / 1e6 * a.in_rate + tout / 1e6 * a.out_rate
print(f"cases: {ok}/{n} passed (proxy checks only; read the answers)")
print("configs seen (mode, provider, model, temperature, config_hash):", sorted(cfgs))
print(f"latency s: mean={statistics.mean(lat):.2f} median={statistics.median(lat):.2f} max={max(lat):.2f}")
print(f"model calls={calls} tool calls={tools} repairs={repairs} tokens_in={tin} tokens_out={tout}")
print(f"cost = {tin}/1e6*{a.in_rate} + {tout}/1e6*{a.out_rate} = ${cost:.6f}  (per case ${cost / max(n,1):.6f})")
print("\n| case | pass | route | status | action | secs | problems/error |\n|---|---|---|---|---|---|---|")
for i in out:
    print(f"| {i['case']} | {'yes' if i['passed'] else 'NO'} | {i.get('route')} | {i.get('status')} | {i.get('action')} | {i['seconds']} | {i.get('problems') or i.get('error') or ''} |")
