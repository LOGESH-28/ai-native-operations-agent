"""Server-side validation of model-selected tools and model-generated results.

Both are UNTRUSTED. These are pure functions so they can be tested directly.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from pydantic import ValidationError

from app.schemas import AgentResult

ALLOWED_TOOL = "get_payment_status"
PAYOUT_DOC = "payout-policy"


class ToolRejected(Exception):
    def __init__(self, reason: str, tool_name: str | None = None, arg_keys: list[str] | None = None):
        super().__init__(reason)
        self.reason = reason
        self.tool_name = tool_name
        self.arg_keys = arg_keys or []


def validate_tool_calls(tool_calls, requested_payment_id: str | None) -> tuple[str, str]:
    """Return (tool_call_id, payment_id) or raise ToolRejected.

    Exactly one call, to get_payment_status, with arguments exactly {"payment_id": <the requested id>}.
    The tenant is never an argument: the server injects the authenticated tenant when it calls the gateway.
    """
    if not isinstance(tool_calls, list) or len(tool_calls) != 1:
        raise ToolRejected("exactly_one_tool_call_required")
    call = tool_calls[0]
    if not isinstance(call, dict) or call.get("type") != "function" or not isinstance(call.get("function"), dict):
        raise ToolRejected("malformed_tool_call")
    fn = call["function"]
    name = fn.get("name")
    if name != ALLOWED_TOOL:
        raise ToolRejected("unknown_tool", str(name)[:64])
    raw = fn.get("arguments")
    if isinstance(raw, str):
        try:
            args = json.loads(raw)
        except ValueError:
            raise ToolRejected("arguments_not_json", name)
    else:
        args = raw
    if not isinstance(args, dict):
        raise ToolRejected("arguments_not_object", name)
    keys = sorted(str(k) for k in args)
    if set(args) != {"payment_id"}:
        raise ToolRejected("unexpected_arguments", name, keys)
    pid = args["payment_id"]
    if not isinstance(pid, str) or requested_payment_id is None or pid != requested_payment_id:
        raise ToolRejected("payment_id_mismatch", name, keys)
    call_id = call.get("id")
    return (call_id if isinstance(call_id, str) and call_id else "call_0"), pid


class ResultInvalid(Exception):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def parse_model_json(content) -> dict:
    """Tolerate a ```json fence (common with hosted models) but nothing else."""
    if not isinstance(content, str) or not content.strip():
        raise ResultInvalid(["empty model output"])
    s = content.strip()
    m = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", s, re.DOTALL)
    if m:
        s = m.group(1)
    try:
        obj = json.loads(s)
    except ValueError:
        raise ResultInvalid(["output is not valid JSON"])
    if not isinstance(obj, dict):
        raise ResultInvalid(["output must be a JSON object"])
    return obj


def validate_result(
    obj: dict,
    requested_payment_id: str | None,
    observed_status: str | None,
    evidence: dict[tuple[str, int], str],
) -> dict:
    """Validate schema + business rules against what the SERVER observed. Returns the normalised dict."""
    try:
        # JSON-mode validation: strict scalar types (no "2" -> 2, no "false" -> False) while nested
        # objects (citations, proposed_action) are accepted as plain JSON objects.
        r = AgentResult.model_validate_json(json.dumps(obj, allow_nan=False))
    except ValueError as e:
        if not isinstance(e, ValidationError):
            raise ResultInvalid(["schema: not representable as JSON"])
        raise ResultInvalid([f"schema: {'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors(include_input=False)][:6])
    except Exception:
        raise ResultInvalid(["schema: invalid result object"])

    errs: list[str] = []
    if requested_payment_id is None:
        if r.payment_status is not None:
            errs.append("payment_status must be null when no payment_id was requested")
        if r.route == "payment_status":
            errs.append("route payment_status requires a payment_id")
    else:
        if observed_status is None:
            errs.append("payment status was not obtained from the get_payment_status tool")
        elif r.payment_status != observed_status:
            errs.append(f"payment_status must equal the tool result '{observed_status}'")
        if r.route == "policy_question":
            errs.append("a request with a payment_id must use route payment_status or needs_human")

    if r.route == "needs_human":
        if not r.needs_human:
            errs.append("needs_human must be true for route needs_human")
        if r.citations:
            errs.append("needs_human results must have empty citations")
        if r.proposed_action is not None:
            errs.append("needs_human results must not propose an action")
        if requested_payment_id is not None and observed_status != "missing":
            errs.append("needs_human is only valid for a missing payment when a payment_id is given")
    else:
        if r.needs_human:
            errs.append("needs_human must be false for this route")
        if not r.citations:
            errs.append("at least one citation is required")

    if r.route == "payment_status":
        if observed_status == "missing":
            errs.append("a missing payment must route to needs_human")
        if not any(c.document_id == PAYOUT_DOC for c in r.citations):
            errs.append("payment answers must cite the active payout-policy")
        if observed_status == "held" and r.proposed_action is None:
            errs.append("a held payment requires exactly one create_followup proposal")
        if observed_status == "paid" and r.proposed_action is not None:
            errs.append("a paid payment must not propose an action")
    if r.route == "policy_question" and r.proposed_action is not None:
        errs.append("policy questions must not propose an action")

    if r.proposed_action is not None:
        if requested_payment_id is None or r.proposed_action.payment_id != requested_payment_id:
            errs.append("proposed_action.payment_id must equal the requested payment_id")
        if observed_status != "held":
            errs.append("an action may only be proposed for a held payment")

    for i, c in enumerate(r.citations):
        text = evidence.get((c.document_id, c.version))
        if text is None:
            errs.append(f"citation {i}: {c.document_id} v{c.version} is not in the authorized active evidence")
        elif not c.quote.strip() or c.quote not in text:
            errs.append(f"citation {i}: quote is not an exact substring of {c.document_id} v{c.version}")

    if errs:
        raise ResultInvalid(errs[:8])
    return {
        "route": r.route,
        "answer": r.answer,
        "citations": [c.model_dump() for c in r.citations],
        "payment_status": r.payment_status,
        "proposed_action": r.proposed_action.model_dump() if r.proposed_action else None,
        "needs_human": r.needs_human,
    }
