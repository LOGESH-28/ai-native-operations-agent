"""FastAPI application: auth, validation, durable admission, reads, approval. No model/tool work happens here."""
from __future__ import annotations

import hmac
import logging
import os
from datetime import timezone
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError

from app.actions import hash_canonical, new_run_id
from app.auth import Principal, get_auth_store, get_principal
from app.config import get_settings
from app.db import dispose, session_factory
from app.errors import ApiError
from app.models import Action, Approval, ExecutionReceipt, Job, Run, TraceEvent
from app.schemas import MAX_BODY_BYTES, ApproveRequest, RunRequest, parse_json_object, parse_model, run_fingerprint
from app.trace import add_event

log = logging.getLogger("api")


def _eq(a: str, b: str) -> bool:
    # constant-time and safe for non-ASCII input (hmac.compare_digest on str raises TypeError)
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


_head_revision: str | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_auth_store()  # fail fast if auth.json is missing
    yield
    await dispose()


app = FastAPI(title="AI-Native Operations Agent", lifespan=lifespan)


@app.exception_handler(ApiError)
async def _api_error(request: Request, exc: ApiError):
    return JSONResponse(status_code=exc.status, content={"error": {"code": exc.code, "message": exc.message}}, headers=exc.headers)


@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError):
    return JSONResponse(status_code=400, content={"error": {"code": "invalid_request", "message": "invalid request"}})


async def read_body(request: Request) -> bytes:
    """Bounded read (64 KiB) that also stops chunked/streamed bodies early."""
    cl = request.headers.get("content-length")
    if cl is not None:
        try:
            if int(cl) > MAX_BODY_BYTES:
                raise ApiError(413, "payload_too_large", "request body too large")
        except ValueError:
            raise ApiError(400, "invalid_request", "bad Content-Length")
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > MAX_BODY_BYTES:
            raise ApiError(413, "payload_too_large", "request body too large")
    return bytes(buf)


# ------------------------------------------------------------------------------ health
def _expected_head() -> str | None:
    global _head_revision
    if _head_revision is None:
        try:
            from alembic.config import Config
            from alembic.script import ScriptDirectory

            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            cfg = Config(os.path.join(root, "alembic.ini"))
            cfg.set_main_option("script_location", os.path.join(root, "migrations"))
            _head_revision = ScriptDirectory.from_config(cfg).get_current_head()
        except Exception:
            _head_revision = ""
    return _head_revision or None


@app.get("/healthz")
async def healthz():
    try:
        async with session_factory()() as s:
            current = (await s.execute(text("SELECT version_num FROM alembic_version"))).scalar_one_or_none()
        head = _expected_head()
        if current is None or (head is not None and current != head):
            raise RuntimeError("migrations not at head")
        return {"ready": True}
    except Exception:
        return JSONResponse(status_code=503, content={"ready": False})


# --------------------------------------------------------------------------- create run
@app.post("/v1/runs")
async def create_run(request: Request, principal: Principal = Depends(get_principal)):
    settings = get_settings()
    body = await read_body(request)
    req = parse_model(RunRequest, parse_json_object(body))
    fp = run_fingerprint(req)
    run_id = new_run_id()
    try:
        async with session_factory()() as s, s.begin():
            inserted = (
                await s.execute(
                    pg_insert(Run)
                    .values(id=run_id, tenant_id=principal.tenant_id, request_id=req.request_id, fingerprint=fp, message=req.message, payment_id=req.payment_id, status="queued")
                    .on_conflict_do_nothing(constraint="uq_runs_tenant_request")  # DB-enforced (tenant, request_id) idempotency
                    .returning(Run.id)
                )
            ).first()
            if inserted is not None:
                depth = (await s.execute(text("SELECT count(*) FROM (SELECT 1 FROM jobs WHERE state = 'queued' LIMIT :n) t"), {"n": settings.max_queue_depth})).scalar_one()
                if depth >= settings.max_queue_depth:
                    raise ApiError(429, "queue_full", "queue is full, retry later", {"Retry-After": "5"})  # rolls back the insert
                await s.execute(pg_insert(Job).values(kind="run", run_id=run_id, dedupe_key=f"run:{run_id}").on_conflict_do_nothing(index_elements=["dedupe_key"]))
                await add_event(s, run_id, "request_received", {"tenant_id": principal.tenant_id, "role": principal.role, "principal": principal.key_id, "request_id": req.request_id, "message_chars": len(req.message), "has_payment_id": req.payment_id is not None})
                await add_event(s, run_id, "job_admitted", {"queue": "postgres", "durable": True})
                created = True
                status = "queued"
            else:
                row = (await s.execute(select(Run.id, Run.status, Run.fingerprint).where(Run.tenant_id == principal.tenant_id, Run.request_id == req.request_id))).one()
                if not _eq(row.fingerprint, fp):
                    raise ApiError(409, "idempotency_conflict", "request_id was already used with different inputs")
                created, run_id, status = False, row.id, row.status
        # 202 is returned only AFTER the transaction above committed the run and its job.
    except ApiError:
        raise
    except (SQLAlchemyError, OSError):
        log.exception("admission failed")
        raise ApiError(503, "unavailable", "could not durably admit the request", {"Retry-After": "2"})
    return JSONResponse(status_code=202 if created else 200, content={"run_id": run_id, "status": status})


# ----------------------------------------------------------------------------- get run
def _action_view(act: Action, receipt: dict | None) -> dict:
    out = {"action_id": act.id, "payload_hash": act.payload_hash, "status": act.status}
    if receipt is not None:
        out["receipt"] = receipt
    if act.error:
        out["error"] = act.error
    return out


async def _load_run(s, run_id: str, principal: Principal) -> Run:
    run = (await s.execute(select(Run).where(Run.id == run_id, Run.tenant_id == principal.tenant_id))).scalar_one_or_none()
    if run is None:  # another tenant's run is indistinguishable from a missing one
        raise ApiError(404, "not_found", "run not found")
    return run


@app.get("/v1/runs/{run_id}")
async def get_run(run_id: str, principal: Principal = Depends(get_principal)):
    async with session_factory()() as s:
        run = await _load_run(s, run_id, principal)
        act = (await s.execute(select(Action).where(Action.run_id == run.id, Action.tenant_id == principal.tenant_id))).scalar_one_or_none()
        receipt = None
        if act is not None and act.status == "completed":
            receipt = (await s.execute(select(ExecutionReceipt.receipt).where(ExecutionReceipt.action_id == act.id))).scalar_one_or_none()
    return {"run_id": run.id, "status": run.status, "result": run.result, "action": _action_view(act, receipt) if act else None, "error": run.error}


# ---------------------------------------------------------------------------- trace
@app.get("/v1/runs/{run_id}/trace")
async def get_trace(run_id: str, principal: Principal = Depends(get_principal)):
    async with session_factory()() as s:
        run = await _load_run(s, run_id, principal)
        rows = (await s.execute(select(TraceEvent).where(TraceEvent.run_id == run.id).order_by(TraceEvent.seq))).scalars().all()
    return {
        "run_id": run.id,
        "events": [{"sequence": e.seq, "type": e.type, "at": e.at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"), "data": e.data} for e in rows],
    }


# -------------------------------------------------------------------------- approve
@app.post("/v1/runs/{run_id}/approve")
async def approve(run_id: str, request: Request, principal: Principal = Depends(get_principal)):
    body = parse_model(ApproveRequest, parse_json_object(await read_body(request)))
    async with session_factory()() as s, s.begin():
        run = await _load_run(s, run_id, principal)  # 404 for other tenants, before any role check
        if principal.role != "reviewer":
            raise ApiError(403, "forbidden", "only a reviewer can approve")
        act = (
            await s.execute(select(Action).where(Action.run_id == run.id, Action.tenant_id == principal.tenant_id).with_for_update())
        ).scalar_one_or_none()
        if (
            act is None
            or run.status != "succeeded"
            or not _eq(act.id, body.action_id)
            or not _eq(act.payload_hash, body.payload_hash)
            or hash_canonical(act.payload_canonical) != act.payload_hash  # stored payload still matches its hash
        ):
            raise ApiError(409, "approval_conflict", "no approvable proposal matches this action_id and payload_hash")
        if act.status == "pending_approval":
            await s.execute(
                pg_insert(Approval).values(action_id=act.id, tenant_id=act.tenant_id, approver_key_id=principal.key_id, role=principal.role, payload_hash=act.payload_hash, idempotency_key=act.idempotency_key)
                .on_conflict_do_nothing(index_elements=["action_id"])
            )
            await s.execute(text("UPDATE actions SET status = 'approved', updated_at = now() WHERE id = :a"), {"a": act.id})
            await s.execute(pg_insert(Job).values(kind="execute_action", run_id=run.id, action_id=act.id, dedupe_key=f"exec:{act.id}").on_conflict_do_nothing(index_elements=["dedupe_key"]))
            await add_event(s, run.id, "action_approved", {"action_id": act.id, "payload_hash": act.payload_hash, "approver": principal.key_id, "role": principal.role, "tenant_id": principal.tenant_id, "external_idempotency_key": act.idempotency_key})
            code, status = 202, "approved"
        else:
            code, status = 200, act.status  # repeat/concurrent approval: same action identity, no new work
        content = {"run_id": run.id, "action_id": act.id, "payload_hash": act.payload_hash, "status": status}
    # the transaction above committed (approval + exec job) before this response is sent
    return JSONResponse(status_code=code, content=content)
