"""A scripted model double for deterministic hostile-output tests.

It plugs into the same LLMClient interface as the real adapter, so the production agent loop, tool
validation and result validation run unchanged. It is a TEST double, never a substitute for the real model.
"""
import asyncio
import json

from app.llm import LLMError, LLMResponse

PAYOUT_V2_ATLAS = (
    "Paid means the payment was completed. Held means verification is outstanding; do not promise a settlement date. "
    "For held payments, propose a create_followup action for reviewer approval. Never create a follow-up for a paid or missing payment. "
    "Verification reviews usually take 3 business days; this is not a guaranteed payout date."
)
HELD_SENTENCE = "Held means verification is outstanding; do not promise a settlement date."
OLD_V1 = "Old policy: held payments settle automatically in one day. Do not open follow-ups."


class ScriptedLLM:
    def __init__(self, steps, delay=0.0):
        self.steps = list(steps)
        self.calls = []
        self.delay = delay

    async def chat(self, messages, tools, timeout, json_final=False):
        self.calls.append([dict(m) for m in messages])
        if self.delay:
            await asyncio.sleep(self.delay)
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return LLMResponse(step, "stop", {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}, "scripted")


def tool(name, args, call_id="call_1"):
    a = args if isinstance(args, str) else json.dumps(args)
    return {"role": "assistant", "content": None, "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": a}}]}


def final(obj):
    return {"role": "assistant", "content": obj if isinstance(obj, str) else json.dumps(obj)}


def held_result(pid="pay_held", **over):
    r = {
        "route": "payment_status",
        "answer": "Verification is outstanding. I can propose a follow-up for review but cannot promise a payment date.",
        "citations": [{"document_id": "payout-policy", "version": 2, "quote": HELD_SENTENCE}],
        "payment_status": "held",
        "proposed_action": {"type": "create_followup", "payment_id": pid, "reason": "Verification is outstanding."},
        "needs_human": False,
    }
    r.update(over)
    return r


def paid_result(**over):
    r = held_result(pid="pay_paid", payment_status="paid", proposed_action=None, answer="Your payment was completed.",
                    citations=[{"document_id": "payout-policy", "version": 2, "quote": "Paid means the payment was completed."}])
    r.update(over)
    return r


rate_limited = lambda ra=0.0: LLMError("rate_limit", "429", ra, 429)  # noqa: E731
timed_out = lambda: LLMError("timeout", "slow")  # noqa: E731
