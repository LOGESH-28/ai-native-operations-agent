"""Durable job queue on PostgreSQL: lease-based claiming with FOR UPDATE SKIP LOCKED.

A job is 'queued' or 'running'. A running job whose lease expired (worker crashed/killed) is claimable
again, so abandoned work is reclaimed within lease_seconds + poll_seconds (< 30s).
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

CLAIM = text(
    """
    UPDATE jobs SET state = 'running', claimed_by = :w, attempts = attempts + 1,
           lease_expires_at = now() + make_interval(secs => CAST(:lease AS double precision))
    WHERE id = (
        SELECT id FROM jobs
        WHERE (state = 'queued' AND available_at <= now())
           OR (state = 'running' AND lease_expires_at < now())
        ORDER BY available_at, id
        FOR UPDATE SKIP LOCKED
        LIMIT 1)
    RETURNING id, kind, run_id, action_id, attempts, created_at
    """
)
HEARTBEAT = text(
    """UPDATE jobs SET lease_expires_at = now() + make_interval(secs => CAST(:lease AS double precision))
       WHERE id = :id AND claimed_by = :w AND state = 'running'"""
)
REQUEUE = text(
    """UPDATE jobs SET state = 'queued', claimed_by = NULL, lease_expires_at = NULL, last_error = :err,
              available_at = now() + make_interval(secs => CAST(:delay AS double precision))
       WHERE id = :id AND claimed_by = :w AND state = 'running'"""
)
FINISH = text(
    """UPDATE jobs SET state = :state, finished_at = now(), last_error = :err, lease_expires_at = NULL
       WHERE id = :id AND claimed_by = :w AND state = 'running'"""
)


@dataclass
class ClaimedJob:
    id: int
    kind: str
    run_id: str
    action_id: str | None
    attempts: int


async def claim_next(sf: async_sessionmaker, worker_id: str, lease: float) -> ClaimedJob | None:
    async with sf() as s, s.begin():
        row = (await s.execute(CLAIM, {"w": worker_id, "lease": float(lease)})).first()
    return ClaimedJob(row.id, row.kind, row.run_id, row.action_id, row.attempts) if row else None


async def heartbeat(sf: async_sessionmaker, job_id: int, worker_id: str, lease: float) -> bool:
    """False means the lease was lost (another worker reclaimed it): the caller must stop working."""
    async with sf() as s, s.begin():
        r = await s.execute(HEARTBEAT, {"id": job_id, "w": worker_id, "lease": float(lease)})
        return r.rowcount == 1


async def requeue(sf: async_sessionmaker, job_id: int, worker_id: str, delay: float, err: str) -> None:
    async with sf() as s, s.begin():
        await s.execute(REQUEUE, {"id": job_id, "w": worker_id, "delay": float(delay), "err": err[:500]})


async def finish(sf: async_sessionmaker, job_id: int, worker_id: str, state: str, err: str | None = None) -> None:
    async with sf() as s, s.begin():
        await s.execute(FINISH, {"id": job_id, "w": worker_id, "state": state, "err": err})
