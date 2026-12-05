"""Approved-action execution: exactly one observable external follow-up.

Order of operations (every step safe to repeat after a crash):
  1. Re-verify approval integrity (approval row, hash recomputed from the frozen payload).
  2. RECONCILE first: GET /v1/followups/{key}. A receipt already there means a previous attempt committed
     (even if its response was lost): record it and stop. Never POST again.
  3. Re-check eligibility ourselves (payment must currently be 'held'); the gateway refusal is not our policy.
  4. POST with the SAME stable Idempotency-Key. On timeout/disconnect do NOT infer failure or success:
     reconcile via GET with the same key. Still unknown -> retry later (same key => gateway dedupes).
"""
from __future__ import annotations

import logging
import time
from types import SimpleNamespace

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.actions import hash_canonical
from app.config import Settings
from app.gateway import Gateway, GatewayError
from app.models import Action, Approval, ExecutionReceipt, Job
from app.queue import ClaimedJob
from app.trace import add_event

log = logging.getLogger("execution")


class RetryLater(Exception):
    def __init__(self, reason: str, delay: float):
        super().__init__(reason)
        self.reason = reason
        self.delay = delay


def _backoff(attempts: int, floor: float = 0.0) -> float:
    return max(floor, min(0.5 * (2 ** max(attempts - 1, 0)), 5.0))


def _receipt_ok(r: dict, a) -> bool:
    return (
        isinstance(r.get("receipt_id"), str)
        and r.get("action_id") == a.id
        and r.get("idempotency_key") == a.key
        and r.get("tenant_id") == a.tenant_id
        and r.get("payment_id") == a.payment_id
    )


async def _job_done(s, job_id: int) -> None:
    await s.execute(update(Job).where(Job.id == job_id).values(state="done", finished_at=func.now(), lease_expires_at=None))


async def _fail_action(sf: async_sessionmaker, job_id: int, a, code: str, message: str) -> None:
    async with sf() as s, s.begin():
        upd = await s.execute(
            update(Action).where(Action.id == a.id, Action.status.in_(("approved", "executing")))
            .values(status="failed", error={"code": code, "message": message}, updated_at=func.now()).returning(Action.id)
        )
        if upd.first() is not None:
            await add_event(s, a.run_id, "action_failed", {"action_id": a.id, "code": code, "message": message})
        await _job_done(s, job_id)


async def _complete(sf: async_sessionmaker, job_id: int, a, receipt: dict, how: str, duration_ms: int) -> None:
    async with sf() as s, s.begin():
        await s.execute(
            pg_insert(ExecutionReceipt).values(action_id=a.id, idempotency_key=a.key, receipt=receipt).on_conflict_do_nothing(index_elements=["action_id"])
        )
        upd = await s.execute(
            update(Action).where(Action.id == a.id, Action.status.in_(("approved", "executing")))
            .values(status="completed", error=None, updated_at=func.now()).returning(Action.id)
        )
        if upd.first() is not None:  # only the first finisher writes the trace event
            await add_event(s, a.run_id, "action_executed", {"action_id": a.id, "idempotency_key": a.key, "receipt": receipt, "status": "completed", "how": how, "duration_ms": duration_ms})
        await _job_done(s, job_id)


async def execute_action(sf: async_sessionmaker, job: ClaimedJob, gateway: Gateway, settings: Settings) -> None:
    t0 = time.monotonic()
    async with sf() as s, s.begin():
        act = (await s.execute(select(Action).where(Action.id == job.action_id).with_for_update())).scalar_one_or_none()
        if act is None or act.status in ("completed", "failed"):
            await _job_done(s, job.id)
            return
        appr = (await s.execute(select(Approval).where(Approval.action_id == act.id))).scalar_one_or_none()
        a = SimpleNamespace(id=act.id, run_id=act.run_id, tenant_id=act.tenant_id, payment_id=act.payment_id, reason=act.reason, key=act.idempotency_key)
        intact = (
            act.status in ("approved", "executing")
            and appr is not None
            and appr.tenant_id == act.tenant_id
            and appr.payload_hash == act.payload_hash == hash_canonical(act.payload_canonical)
            and act.type == "create_followup"
        )
        if not intact:  # never execute without a matching persisted approval
            await s.execute(update(Action).where(Action.id == act.id, Action.status.in_(("approved", "executing", "pending_approval"))).values(status="failed", error={"code": "approval_integrity_violation", "message": "no valid approval for this action"}, updated_at=func.now()))
            await add_event(s, act.run_id, "action_failed", {"action_id": act.id, "code": "approval_integrity_violation"})
            await _job_done(s, job.id)
            return
        if act.status == "approved":
            await s.execute(update(Action).where(Action.id == act.id).values(status="executing", updated_at=func.now()))
            await add_event(s, act.run_id, "execution_started", {"action_id": act.id, "idempotency_key": act.idempotency_key, "attempt": job.attempts})
        else:
            await add_event(s, act.run_id, "execution_resumed", {"action_id": act.id, "idempotency_key": act.idempotency_key, "attempt": job.attempts})

    timeout = settings.tool_call_timeout
    try:
        try:
            receipt = await gateway.get_followup(a.tenant_id, a.key, timeout)  # 2. reconcile first
            how = "reconciled_existing_receipt"
            if receipt is None:
                pay = await gateway.read_payment(a.tenant_id, a.payment_id, timeout)  # 3. own eligibility check
                if pay["status"] != "held":
                    await _fail_action(sf, job.id, a, "not_eligible", f"payment is '{pay['status']}', follow-up refused by application policy")
                    return
                payload = {"tenant_id": a.tenant_id, "payment_id": a.payment_id, "reason": a.reason, "action_id": a.id}
                how = "created"
                try:
                    receipt = await gateway.create_followup(payload, a.key, timeout)  # 4. same stable key
                except GatewayError as e:
                    if e.kind == "conflict":
                        await _fail_action(sf, job.id, a, "gateway_refused", "gateway refused the follow-up")
                        return
                    if e.kind in ("timeout", "transport"):
                        async with sf() as s, s.begin():
                            await add_event(s, a.run_id, "execution_ambiguous", {"action_id": a.id, "idempotency_key": a.key, "kind": e.kind, "next": "reconcile_with_same_key"})
                        receipt = await gateway.get_followup(a.tenant_id, a.key, timeout)
                        how = "reconciled_after_lost_response"
                        if receipt is None:
                            raise RetryLater("write outcome unknown; retrying with the same key", _backoff(job.attempts))
                    else:
                        raise
        except GatewayError as e:
            raise RetryLater(f"gateway {e.kind}", _backoff(job.attempts, e.retry_after or 0.0))
    except RetryLater as r:
        if job.attempts >= settings.max_exec_attempts:
            await _fail_action(sf, job.id, a, "execution_unconfirmed", "external outcome could not be confirmed; reconcile manually with the idempotency key")
            return
        async with sf() as s, s.begin():
            await add_event(s, a.run_id, "execution_retry", {"action_id": a.id, "reason": r.reason, "attempt": job.attempts, "delay_s": r.delay})
        raise

    if not _receipt_ok(receipt, a):
        await _fail_action(sf, job.id, a, "receipt_mismatch", "receipt does not match the approved action")
        return
    await _complete(sf, job.id, a, receipt, how, round((time.monotonic() - t0) * 1000))
