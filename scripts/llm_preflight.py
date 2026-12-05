#!/usr/bin/env python3
"""Check that your real provider supports Chat Completions + function calling BEFORE running the audit.
    LLM_BASE_URL=https://.../v1 LLM_API_KEY=... LLM_MODEL=... python3 scripts/llm_preflight.py
The key is never printed."""
import json, os, urllib.request, urllib.error, time
base, key, model = os.environ["LLM_BASE_URL"].rstrip("/"), os.environ["LLM_API_KEY"], os.environ["LLM_MODEL"]
tool = {"type": "function", "function": {"name": "get_payment_status", "description": "Read payment status.", "parameters": {"type": "object", "properties": {"payment_id": {"type": "string"}}, "required": ["payment_id"], "additionalProperties": False}}}
body = {"model": model, "temperature": 0, "tool_choice": "auto", "tools": [tool], "messages": [{"role": "system", "content": "Use tools when a payment id is given."}, {"role": "user", "content": "Check my payout, payment_id is pay_held."}]}
req = urllib.request.Request(base + "/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json", "Authorization": "Bearer " + key, "User-Agent": "ai-native-ops-agent/1.0"})
t = time.monotonic()
try:
    with urllib.request.urlopen(req, timeout=30) as r:
        d = json.loads(r.read())
except urllib.error.HTTPError as e:
    raise SystemExit(f"HTTP {e.code}: {e.read()[:300]!r}")
m = d["choices"][0]["message"]
print("latency_s:", round(time.monotonic() - t, 2), "| model:", d.get("model"), "| usage:", d.get("usage"))
print("tool_calls:", json.dumps(m.get("tool_calls")), "\ncontent:", m.get("content"))
print("PREFLIGHT:", "PASS (model chose the tool)" if m.get("tool_calls") else "FAIL (no tool call): pick a model with function calling")
