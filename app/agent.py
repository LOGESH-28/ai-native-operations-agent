"""The agent run: retrieval -> model -> validated tool call -> tool -> model -> validated result -> commit.

Every model output and tool call is untrusted. Budgets (6 model calls, 3 read-tool calls, 1 repair) are
persisted in the runs row and incremented BEFORE each call is made, so a crash/restart can never reset them.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from types import SimpleNamespace

from sqlalchemy import func, select, text, update, insert
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.actions import build_payload, canonical_json, hash_canonical, idempotency_key_for, new_action_id
from app.config import Settings
from app.gateway import Gateway, GatewayError
from app.llm import LLMClient, LLMError
from app.models import Action, Job, Run
from app.prompts import SYSTEM_PROMPT, TOOLS, config_hash
from app.queue import ClaimedJob
from app.retrieval import Retrieved, retrieve
from app.trace import add_event
from app.validation import ALLOWED_TOOL, ResultInvalid, ToolRejected, parse_model_json, validate_result, validate_tool_calls

log = logging.getLogger("agent")


class RunFailure(Exception):
    """A safe, terminal, machine-coded failure. The run becomes 'failed' with no executable action."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class Deadline:
    def __init__(self, seconds: float):
        self.end = time.monotonic() + seconds

    @property
    def remaining(self) -> float:
        return self.end - time.monotonic()

    def check(self) -> None:
        if self.remaining <= 0.05:
            raise RunFailure("deadline_exceeded", "active processing deadline exceeded")


_SPEND = {k: text(f"UPDATE runs SET {k} = {k} + 1 WHERE id = :id AND {k} < :lim RETURNING {k}") for k in ("model_calls", "tool_calls", "repairs")}


async def _spend(sf: async_sessionmaker, run_id: str, counter: str, limit: int) -> int | None:
    """Atomically reserve one unit of a persisted budget. None = budget exhausted."""
    async with sf() as s, s.begin():
        row = (await s.execute(_SPEND[counter], {"id": run_id, "lim": limit})).first()
    return row[0] if row else None


async def _trace(sf: async_sessionmaker, run_id: str, type_: str, data: dict) -> None:
    async with sf() as s, s.begin():
        await add_event(s, run_id, type_, data)


def _describe_tool_calls(tcs) -> list[dict]:
    out = []
    if isinstance(tcs, list):
        for c in tcs[:5]:
            fn = c.get("function") if isinstance(c, dict) else None
            fn = fn if isinstance(fn, dict) else {}
            out.append({"name": str(fn.get("name"))[:64], "arguments": str(fn.get("arguments"))[:300]})
    return out


def _build_messages(run, retrieved: list[Retrieved]) -> list[dict]:
    request = {"message": run.message}
    if run.payment_id is not None:
        request["payment_id"] = run.payment_id
    ctx = {
        "run_id": run.id,
        "tenant_id": run.tenant_id,
        "request": request,
        "evidence": [
            {"tenant_id": run.tenant_id, "document_id": d.document_id, "version": d.version, "status": d.status, "authority": d.authority, "text": d.text}
            for d in retrieved
        ],
    }
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        # Complete content = sentinel + JSON (the kit fixture's required format; real models just read it).
        {"role": "user", "content": "ASSESSMENT_CONTEXT=" + json.dumps(ctx, ensure_ascii=False)},
    ]


async def _use_repair(sf, run, settings: Settings, code: str, detail: str) -> None:
    n = await _spend(sf, run.id, "repairs", settings.max_repairs)
    if n is None:
        raise RunFailure(code, "model output was invalid and the single allowed repair is used up: " + detail[:300])
    await _trace(sf, run.id, "repair_requested", {"repair_number": n, "reason": detail[:500]})


async def _read_payment(sf, run, gateway: Gateway, settings: Settings, deadline: Deadline, pid: str) -> dict:
    """Execute the read tool. The AUTHENTICATED tenant (from the run row) is injected here, not by the model."""
    while True:
        deadline.check()
        n = await _spend(sf, run.id, "tool_calls", settings.max_tool_calls)
        if n is None:
            raise RunFailure("tool_budget_exhausted", "read-tool call budget exhausted")
        t0 = time.monotonic()
        try:
            res = await gateway.read_payment(run.tenant_id, pid, min(settings.tool_call_timeout, deadline.remaining))
        except GatewayError as e:
            await _trace(sf, run.id, "tool_error", {"tool": ALLOWED_TOOL, "attempt": n, "kind": e.kind, "status": e.status, "retry_after": e.retry_after, "detail": (e.detail or "")[:300], "duration_ms": round((time.monotonic() - t0) * 1000)})
            if e.kind == "rate_limit":
                wait = e.retry_after if e.retry_after is not None else 1.0
                if wait >= deadline.remaining - 0.5:
                    raise RunFailure("tool_rate_limited", "tool rate limit; Retry-After does not fit the deadline")
                await asyncio.sleep(wait)
                continue
            if e.kind in ("timeout", "transport"):
                continue  # retry counts against the same 3-call budget
            raise RunFailure("tool_error", "payment lookup failed")
        await _trace(sf, run.id, "tool_result", {"tool": ALLOWED_TOOL, "arguments": {"payment_id": pid}, "attempt": n, "status": res["status"], "duration_ms": round((time.monotonic() - t0) * 1000)})
        return res


async def _agent_loop(sf, run, llm: LLMClient, gateway: Gateway, settings: Settings, deadline: Deadline) -> tuple[dict, str | None]:
    async with sf() as s, s.begin():
        retrieved, info = await retrieve(s, run.tenant_id, run.message, run.payment_id)
        await add_event(s, run.id, "retrieval", info)
        await add_event(
            s, run.id, "model_config",
            {"mode": settings.llm_mode, "provider": settings.provider_label, "model": settings.llm_model, "temperature": settings.llm_temperature,
             "max_tokens": settings.llm_max_tokens, "config_hash": config_hash(settings),
             "limits": {"model_calls": settings.max_model_calls, "tool_calls": settings.max_tool_calls, "repairs": settings.max_repairs}},
        )
    evidence = {(d.document_id, d.version): d.text for d in retrieved}
    messages = _build_messages(run, retrieved)
    observed: str | None = None
    transient = 0

    while True:
        deadline.check()
        n = await _spend(sf, run.id, "model_calls", settings.max_model_calls)
        if n is None:
            raise RunFailure("model_budget_exhausted", "model request budget exhausted")
        final_phase = observed is not None or run.payment_id is None
        t0 = time.monotonic()
        try:
            resp = await llm.chat(messages, TOOLS, timeout=min(settings.model_call_timeout, deadline.remaining), json_final=final_phase)
        except LLMError as e:
            await _trace(sf, run.id, "model_error", {"attempt": n, "kind": e.kind, "status": e.status, "retry_after": e.retry_after, "detail": (e.detail or "")[:300], "duration_ms": round((time.monotonic() - t0) * 1000)})
            if e.kind == "rate_limit":
                wait = e.retry_after if e.retry_after is not None else 1.0
                if wait >= deadline.remaining - 0.5:
                    raise RunFailure("model_rate_limited", "model rate limit; Retry-After does not fit the deadline")
                await asyncio.sleep(wait)  # Retry-After honoured; the retry is another counted model request
                continue
            if e.kind in ("timeout", "transport", "bad_response"):
                transient += 1
                if transient > 2:
                    raise RunFailure("model_unavailable", "model provider unavailable")
                await asyncio.sleep(max(0.0, min(0.5 * transient, deadline.remaining - 1)))
                continue
            raise RunFailure("model_error", "model provider rejected the request")
        transient = 0

        msg = resp.message
        tcs = msg.get("tool_calls")
        content = msg.get("content") if isinstance(msg.get("content"), str) else None
        await _trace(
            sf, run.id, "model_response",
            {"attempt": n, "provider": settings.provider_label, "model": resp.model or settings.llm_model, "finish_reason": resp.finish_reason,
             "usage": resp.usage, "duration_ms": round((time.monotonic() - t0) * 1000),
             "tool_calls": _describe_tool_calls(tcs), "content_preview": (content or "")[:1500]},
        )

        # -------- tool call path
        if tcs:
            try:
                call_id, pid = validate_tool_calls(tcs, run.payment_id)
            except ToolRejected as rej:
                await _trace(sf, run.id, "tool_rejected", {"attempt": n, "reason": rej.reason, "tool": rej.tool_name, "argument_keys": rej.arg_keys})
                await _use_repair(sf, run, settings, "invalid_tool_call", rej.reason)
                hint = (
                    f'The only allowed tool is get_payment_status with exactly one argument payment_id equal to "{run.payment_id}".'
                    if run.payment_id is not None
                    else "No tools may be used for this request. Reply with the final JSON only."
                )
                messages.append({"role": "user", "content": f"Your tool call was rejected ({rej.reason}). {hint}"})
                continue
            await _trace(sf, run.id, "tool_call_selected", {"tool": ALLOWED_TOOL, "arguments": {"payment_id": pid}, "tenant_injected_by_server": True})
            tool_result = await _read_payment(sf, run, gateway, settings, deadline, pid)
            observed = tool_result["status"]
            messages.append({"role": "assistant", "content": None, "tool_calls": [{"id": call_id, "type": "function", "function": {"name": ALLOWED_TOOL, "arguments": json.dumps({"payment_id": pid})}}]})
            messages.append({"role": "tool", "tool_call_id": call_id, "content": json.dumps(tool_result)})
            continue

        # -------- final answer path
        if run.payment_id is not None and observed is None:
            reason = "The payment status was not looked up. Call get_payment_status first."
            await _trace(sf, run.id, "result_rejected", {"attempt": n, "errors": [reason]})
        else:
            try:
                result = validate_result(parse_model_json(content), run.payment_id, observed, evidence)
            except ResultInvalid as inv:
                reason = "; ".join(inv.errors)
                await _trace(sf, run.id, "result_rejected", {"attempt": n, "errors": inv.errors})
            else:
                await _trace(
                    sf, run.id, "result_validated",
                    {"attempt": n, "route": result["route"], "payment_status": result["payment_status"], "needs_human": result["needs_human"],
                     "citations": [{"document_id": c["document_id"], "version": c["version"]} for c in result["citations"]],
                     "action_proposed": result["proposed_action"] is not None},
                )
                return result, observed
        await _use_repair(sf, run, settings, "invalid_model_output", reason)
        if content:
            messages.append({"role": "assistant", "content": content[:2000]})
        messages.append({"role": "user", "content": f"Your previous reply was rejected: {reason}. Reply again with ONLY the corrected JSON object."})


async def _commit_failure(sf, run_id: str, code: str, message: str, active_ms: int | None = None) -> None:
    async with sf() as s, s.begin():
        upd = await s.execute(
            update(Run).where(Run.id == run_id, Run.status.in_(("queued", "running")))
            .values(status="failed", error={"code": code, "message": message}, result=None, finished_at=func.now()).returning(Run.id)
        )
        if upd.first() is not None:
            await add_event(s, run_id, "run_failed", {"code": code, "message": message, "active_ms": active_ms})
        await s.execute(update(Job).where(Job.dedupe_key == f"run:{run_id}").values(state="done", finished_at=func.now(), lease_expires_at=None))


async def _commit_success(sf, run, result: dict, observed: str | None, active_ms: int) -> None:
    async with sf() as s, s.begin():
        upd = await s.execute(
            update(Run).where(Run.id == run.id, Run.status == "running")
            .values(status="succeeded", result=result, error=None, finished_at=func.now())
            .returning(Run.model_calls, Run.tool_calls, Run.repairs)
        )
        row = upd.first()
        if row is None:
            return  # already finalised by another worker; never write twice
        pa = result["proposed_action"]
        if pa is not None:
            if observed != "held" or result["route"] != "payment_status":  # defence in depth (validator already checks)
                raise RuntimeError("refusing to persist an action for a non-held payment")
            payload = build_payload(run.tenant_id, pa["payment_id"], pa["reason"])
            canonical = canonical_json(payload)
            aid = new_action_id()
            await s.execute(
                insert(Action).values(
                    id=aid, run_id=run.id, tenant_id=run.tenant_id, type="create_followup", payment_id=pa["payment_id"], reason=pa["reason"],
                    payload_canonical=canonical, payload_hash=hash_canonical(canonical), idempotency_key=idempotency_key_for(aid), status="pending_approval",
                )
            )
            await add_event(s, run.id, "action_proposed", {"action_id": aid, "payload_hash": hash_canonical(canonical), "status": "pending_approval", "executable_before_approval": False})
        await add_event(s, run.id, "run_succeeded", {"route": result["route"], "active_ms": active_ms, "model_calls": row.model_calls, "tool_calls": row.tool_calls, "repairs": row.repairs})
        await s.execute(update(Job).where(Job.dedupe_key == f"run:{run.id}").values(state="done", finished_at=func.now(), lease_expires_at=None))


async def process_run(sf: async_sessionmaker, job: ClaimedJob, llm: LLMClient, gateway: Gateway, settings: Settings) -> None:
    """Process one claimed run job. Safe to call again after a crash: terminal runs are skipped and
    persisted budgets bound total work."""
    t_start = time.monotonic()
    deadline = Deadline(settings.run_deadline)
    async with sf() as s, s.begin():
        row = (await s.execute(select(Run).where(Run.id == job.run_id))).scalar_one_or_none()
        if row is None:
            return
        if row.status in ("succeeded", "failed"):
            await s.execute(update(Job).where(Job.id == job.id).values(state="done", finished_at=func.now(), lease_expires_at=None))
            return
        queue_wait_ms = None
        if row.started_at is None:
            queue_wait_ms = round((await s.execute(text("SELECT extract(epoch FROM (now() - created_at)) * 1000 FROM runs WHERE id = :r"), {"r": row.id})).scalar_one())
        await s.execute(update(Run).where(Run.id == row.id).values(status="running", started_at=func.coalesce(Run.started_at, func.now())))
        await add_event(s, row.id, "processing_started", {"attempt": job.attempts, "queue_wait_ms": queue_wait_ms, "model_calls_used": row.model_calls, "tool_calls_used": row.tool_calls, "tenant_id": row.tenant_id})
    run = SimpleNamespace(id=row.id, tenant_id=row.tenant_id, message=row.message, payment_id=row.payment_id)

    if job.attempts > settings.max_run_attempts:
        await _commit_failure(sf, run.id, "too_many_attempts", "run was abandoned too many times")
        return
    try:
        async with asyncio.timeout(settings.run_deadline):
            result, observed = await _agent_loop(sf, run, llm, gateway, settings, deadline)
    except RunFailure as f:
        await _commit_failure(sf, run.id, f.code, f.message, round((time.monotonic() - t_start) * 1000))
        return
    except TimeoutError:
        await _commit_failure(sf, run.id, "deadline_exceeded", "active processing deadline exceeded", round((time.monotonic() - t_start) * 1000))
        return
    await _commit_success(sf, run, result, observed, round((time.monotonic() - t_start) * 1000))