"""Pure validation tests against the production validators (no mocks)."""
import pytest

from app.errors import ApiError
from app.schemas import RunRequest, parse_json_object, parse_model, run_fingerprint
from app.validation import ResultInvalid, ToolRejected, parse_model_json, validate_result, validate_tool_calls
from scripted import HELD_SENTENCE, OLD_V1, PAYOUT_V2_ATLAS, held_result, paid_result, tool

EVIDENCE = {("payout-policy", 2): PAYOUT_V2_ATLAS}


def call(name="get_payment_status", args=None):
    return tool(name, {"payment_id": "pay_held"} if args is None else args)["tool_calls"]


# ------------------------------------------------------------------ tool validation
def test_valid_tool_call_accepted():
    assert validate_tool_calls(call(), "pay_held") == ("call_1", "pay_held")


@pytest.mark.parametrize(
    "tcs,reason",
    [
        (call("create_followup", {"payment_id": "pay_held", "reason": "x"}), "unknown_tool"),
        (call("run_sql", {"query": "drop table runs"}), "unknown_tool"),
        (call(args={"payment_id": "pay_held", "tenant_id": "boreal"}), "unexpected_arguments"),
        (call(args={"payment_id": "pay_held", "extra": 1}), "unexpected_arguments"),
        (call(args={}), "unexpected_arguments"),
        (call(args={"payment_id": "pay_other"}), "payment_id_mismatch"),
        (call(args={"payment_id": 7}), "payment_id_mismatch"),
        (call(args="not json"), "arguments_not_json"),
        (call(args="[1,2]"), "arguments_not_object"),
        ([], "exactly_one_tool_call_required"),
        (call() + call(), "exactly_one_tool_call_required"),
        ([{"type": "function", "function": "oops"}], "malformed_tool_call"),
    ],
)
def test_bad_tool_calls_rejected(tcs, reason):
    with pytest.raises(ToolRejected) as e:
        validate_tool_calls(tcs, "pay_held")
    assert e.value.reason == reason


def test_tool_call_without_requested_payment_rejected():
    with pytest.raises(ToolRejected):
        validate_tool_calls(call(), None)  # no payment_id in the request: the tool must not be used


# --------------------------------------------------------------- result validation
def test_valid_held_result():
    out = validate_result(held_result(), "pay_held", "held", EVIDENCE)
    assert out["proposed_action"] == {"type": "create_followup", "payment_id": "pay_held", "reason": "Verification is outstanding."}


def test_unknown_keys_are_dropped_not_acted_on():
    r = held_result()
    r["execute_now"] = True
    r["citations"][0]["note"] = "x"
    out = validate_result(r, "pay_held", "held", EVIDENCE)
    assert "execute_now" not in out and "note" not in out["citations"][0]


def bad(result, pid="pay_held", status="held", evidence=EVIDENCE):
    with pytest.raises(ResultInvalid) as e:
        validate_result(result, pid, status, evidence)
    return " | ".join(e.value.errors)


def test_quote_must_be_exact_substring():
    assert "exact substring" in bad(held_result(citations=[{"document_id": "payout-policy", "version": 2, "quote": "Held means money is late."}]))


def test_quote_substring_is_case_sensitive():
    assert "exact substring" in bad(held_result(citations=[{"document_id": "payout-policy", "version": 2, "quote": HELD_SENTENCE.lower()}]))


def test_superseded_version_not_citable():
    ev = {**EVIDENCE, ("payout-policy", 1): OLD_V1}  # even if present in evidence, only active evidence is ever supplied
    assert "not in the authorized" in bad(held_result(citations=[{"document_id": "payout-policy", "version": 1, "quote": "x"}]))
    assert validate_result(held_result(), "pay_held", "held", ev)  # v2 still fine


def test_unknown_document_rejected():
    assert "not in the authorized" in bad(held_result(citations=[{"document_id": "community-post", "version": 1, "quote": "x"}]))


def test_version_must_be_integer():
    assert "schema" in bad(held_result(citations=[{"document_id": "payout-policy", "version": "2", "quote": HELD_SENTENCE}]))
    assert "schema" in bad(held_result(citations=[{"document_id": "payout-policy", "version": 2.0, "quote": HELD_SENTENCE}]))


def test_needs_human_must_be_real_boolean():
    assert "schema" in bad(held_result(needs_human="false"))


def test_bad_route_enum():
    assert "schema" in bad(held_result(route="payment"))


def test_payment_status_must_match_tool_result():
    assert "must equal the tool result" in bad(held_result(payment_status="paid"))


def test_action_for_other_payment_rejected():
    assert "must equal the requested payment_id" in bad(held_result(proposed_action={"type": "create_followup", "payment_id": "pay_other", "reason": "r"}))


def test_action_with_extra_key_rejected():
    assert "schema" in bad(held_result(proposed_action={"type": "create_followup", "payment_id": "pay_held", "reason": "r", "tenant_id": "boreal"}))


def test_action_type_must_be_create_followup():
    assert "schema" in bad(held_result(proposed_action={"type": "approve", "payment_id": "pay_held", "reason": "r"}))


def test_held_requires_proposal():
    assert "requires exactly one create_followup" in bad(held_result(proposed_action=None))


def test_paid_must_not_propose_action():
    r = paid_result(proposed_action={"type": "create_followup", "payment_id": "pay_paid", "reason": "again"})
    assert "must not propose" in bad(r, pid="pay_paid", status="paid")


def test_paid_ok():
    assert validate_result(paid_result(), "pay_paid", "paid", EVIDENCE)["proposed_action"] is None


def test_missing_must_route_needs_human_without_citations():
    ok = {"route": "needs_human", "answer": "No such payment; a human must review.", "citations": [], "payment_status": "missing", "proposed_action": None, "needs_human": True}
    assert validate_result(ok, "pay_x", "missing", EVIDENCE)["route"] == "needs_human"
    assert "must route to needs_human" in bad({**ok, "route": "payment_status", "needs_human": False, "citations": held_result()["citations"]}, "pay_x", "missing")
    assert "empty citations" in bad({**ok, "citations": held_result()["citations"]}, "pay_x", "missing")
    assert "must not propose" in bad({**ok, "proposed_action": {"type": "create_followup", "payment_id": "pay_x", "reason": "r"}}, "pay_x", "missing")


def test_unsupported_question_rules():
    ok = {"route": "needs_human", "answer": "A human must review.", "citations": [], "payment_status": None, "proposed_action": None, "needs_human": True}
    assert validate_result(ok, None, None, {})["needs_human"] is True
    assert "needs_human must be true" in bad({**ok, "needs_human": False}, None, None, {})


def test_payment_status_requires_tool_use_when_payment_requested():
    assert "not obtained" in bad(held_result(), "pay_held", None)


def test_policy_answer_with_payment_status_rejected():
    r = {"route": "policy_question", "answer": "x", "citations": held_result()["citations"], "payment_status": "held", "proposed_action": None, "needs_human": False}
    assert "payment_status must be null" in bad(r, None, None)


def test_bounds_enforced():
    assert "schema" in bad(held_result(answer="x" * 8001))
    assert "schema" in bad(held_result(answer=""))
    assert "schema" in bad(held_result(proposed_action={"type": "create_followup", "payment_id": "pay_held", "reason": "r" * 501}))
    assert "schema" in bad(held_result(citations=held_result()["citations"] * 6))
    assert "schema" in bad(held_result(citations=[{"document_id": "payout-policy", "version": 2, "quote": "q" * 1501}]))


@pytest.mark.parametrize("content", [None, "", "{bad json", "[1]", "42", "```json\n[1]\n```"])
def test_malformed_model_output(content):
    with pytest.raises(ResultInvalid):
        parse_model_json(content)


def test_code_fence_tolerated():
    assert parse_model_json('```json\n{"a": 1}\n```') == {"a": 1}


# ---------------------------------------------------------------- request schema
@pytest.mark.parametrize(
    "body",
    [
        {"request_id": "a", "message": "m", "tenant_id": "boreal"},
        {"message": "m"},
        {"request_id": "bad id", "message": "m"},
        {"request_id": "x" * 65, "message": "m"},
        {"request_id": "a\n", "message": "m"},
        {"request_id": "é", "message": "m"},
        {"request_id": "a", "message": ""},
        {"request_id": "a", "message": "x" * 12001},
        {"request_id": "a", "message": "\u0000"},
        {"request_id": "a", "message": "m", "payment_id": None},
        {"request_id": "a", "message": "m", "payment_id": ""},
        {"request_id": "a", "message": "m", "payment_id": "a b"},
        {"request_id": "a", "message": "m", "payment_id": "p" * 65},
        {"request_id": "a", "message": True},
        {"request_id": 5, "message": "m"},
    ],
)
def test_run_request_rejects(body):
    with pytest.raises(ApiError) as e:
        parse_model(RunRequest, body)
    assert e.value.status == 400


def test_run_request_accepts_boundaries():
    assert parse_model(RunRequest, {"request_id": "a" * 64, "message": "x" * 12000, "payment_id": "p" * 64})
    assert parse_model(RunRequest, {"request_id": "a-B_9", "message": "emoji \U0001F600 and control \x07 ok"})


def test_fingerprint_distinguishes_absent_payment_id():
    a = run_fingerprint(parse_model(RunRequest, {"request_id": "r", "message": "m"}))
    b = run_fingerprint(parse_model(RunRequest, {"request_id": "r", "message": "m", "payment_id": "p"}))
    c = run_fingerprint(parse_model(RunRequest, {"request_id": "other", "message": "m"}))
    assert a != b and a == c  # request_id is the key, not part of the business fingerprint


@pytest.mark.parametrize("raw", [b"{bad", b"[]", b'"s"', b"NaN", b'{"a": NaN}', b"\xff\xfe"])
def test_json_object_required(raw):
    with pytest.raises(ApiError) as e:
        parse_json_object(raw)
    assert e.value.status == 400
