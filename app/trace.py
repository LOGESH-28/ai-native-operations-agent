"""Persisted, ordered, redacted audit trace. Never stores keys, auth headers, DB URLs or chain-of-thought."""
from __future__ import annotations

from typing import Any

from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import TraceEvent

_SENSITIVE_KEYS = {"authorization", "api_key", "apikey", "token", "password", "secret", "database_url", "reasoning", "chain_of_thought"}
MAX_STR = 4000


def scrub(value: Any, secrets: list[str] | None = None) -> Any:
    secrets = get_settings().secrets() if secrets is None else secrets
    if isinstance(value, dict):
        return {str(k): ("[redacted]" if str(k).lower() in _SENSITIVE_KEYS else scrub(v, secrets)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v, secrets) for v in value]
    if isinstance(value, str):
        for s in secrets:
            if s in value:
                value = value.replace(s, "[redacted]")
        return value if len(value) <= MAX_STR else value[:MAX_STR] + "...[truncated]"
    return value


async def add_event(session: AsyncSession, run_id: str, type_: str, data: dict | None = None) -> int:
    """Sequence comes from runs.trace_seq. The UPDATE row-locks the run, so concurrent writers
    (API approval vs worker) get strictly increasing, gap-free sequence numbers."""
    seq = (
        await session.execute(
            text("UPDATE runs SET trace_seq = trace_seq + 1 WHERE id = :r RETURNING trace_seq"), {"r": run_id}
        )
    ).scalar_one()
    await session.execute(insert(TraceEvent).values(run_id=run_id, seq=seq, type=type_, data=scrub(data or {})))
    return seq
