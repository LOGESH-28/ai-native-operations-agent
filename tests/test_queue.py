"""Durable queue, crash recovery, persisted budgets, restart behaviour."""
import asyncio

from sqlalchemy import text

from app import db, queue as jobq
from app.main import app
from conftest import auth, get_run, get_trace, run_to_end, submit
from scripted import ScriptedLLM, final, held_result, rate_limited, tool
import httpx

ATLAS = "atlas-reviewer-key"


async def test_reclaim_budget_is_under_thirty_seconds(settings):
    assert settings.lease_seconds + settings.poll_seconds < 30


async def test_abandoned_run_is_reclaimed_and_finishes(client, drain, sf):
    rid = await submit(client, ATLAS, "What service fee applies?")
    j1 = await jobq.claim_next(sf, "worker-A", 0.3)  # worker A "crashes" holding the job
    assert j1 and j1.attempts == 1
    assert await jobq.claim_next(sf, "worker-B", 0.3) is None  # lease still valid
    await asyncio.sleep(0.5)
    assert await drain(worker="worker-B") == 1
    run = await get_run(client, ATLAS, rid)
    assert run["status"] == "succeeded"
    starts = [e for e in await get_trace(client, ATLAS, rid) if e["type"] == "processing_started"]
    assert len(starts) == 1 and starts[0]["data"]["attempt"] == 2  # second claim of the same job


async def test_skip_locked_gives_each_job_to_exactly_one_worker(client, sf):
    ids = [await submit(client, ATLAS, "What service fee applies?") for _ in range(2)]
    got = await asyncio.gather(*[jobq.claim_next(sf, f"w{i}", 20) for i in range(6)])
    claimed = [g for g in got if g]
    assert len(claimed) == 2 and len({g.id for g in claimed}) == 2 and {g.run_id for g in claimed} == set(ids)


async def test_crash_loop_is_stopped_by_attempt_limit_without_model_calls(client, drain, sf, settings):
    rid = await submit(client, ATLAS, "What service fee applies?")
    async with sf() as s, s.begin():
        await s.execute(text("UPDATE jobs SET attempts = :n"), {"n": settings.max_run_attempts})  # next claim exceeds the limit
    llm = ScriptedLLM([])  # any model call would raise IndexError
    await drain(llm=llm)
    run = await get_run(client, ATLAS, rid)
    assert run["status"] == "failed" and run["error"]["code"] == "too_many_attempts" and run["action"] is None
    assert llm.calls == []


async def test_budget_survives_restart(client, drain, sf):
    rid = await submit(client, ATLAS, "What service fee applies?")
    async with sf() as s, s.begin():  # a previous (crashed) attempt already used 5 model requests
        await s.execute(text("UPDATE runs SET model_calls = 5 WHERE id = :r"), {"r": rid})
    llm = ScriptedLLM([rate_limited(0.0), rate_limited(0.0)])
    await drain(llm=llm)
    run = await get_run(client, ATLAS, rid)
    assert run["status"] == "failed" and run["error"]["code"] == "model_budget_exhausted"
    assert len(llm.calls) == 1  # only the one remaining request was available


async def test_repair_budget_survives_restart(client, drain, sf):
    rid = await submit(client, ATLAS, "What service fee applies?")
    async with sf() as s, s.begin():
        await s.execute(text("UPDATE runs SET repairs = 1 WHERE id = :r"), {"r": rid})
    llm = ScriptedLLM([final("{bad json")])
    await drain(llm=llm)
    run = await get_run(client, ATLAS, rid)
    assert run["status"] == "failed" and run["error"]["code"] == "invalid_model_output"


async def test_terminal_run_is_not_reprocessed(client, drain, sf):
    rid, run = await run_to_end(client, drain, ATLAS, "What service fee applies?")
    assert run["status"] == "succeeded"
    async with sf() as s, s.begin():  # simulate a duplicate/late job for a finished run
        await s.execute(text("UPDATE jobs SET state='queued', claimed_by=NULL, lease_expires_at=NULL WHERE run_id=:r"), {"r": rid})
    llm = ScriptedLLM([])
    await drain(llm=llm)
    assert llm.calls == [] and (await get_run(client, ATLAS, rid)) == run


async def test_state_and_idempotency_survive_api_restart(drain, sf):
    async def fresh_client():
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    c1 = await fresh_client()
    body = {"request_id": "restart-1", "message": "My payout is held. Please arrange a follow-up.", "payment_id": "pay_held"}
    r1 = await c1.post("/v1/runs", json=body, headers=auth(ATLAS))
    rid = r1.json()["run_id"]
    await c1.aclose()
    await db.dispose()  # "restart": drop engine, pools, in-memory state
    c2 = await fresh_client()
    assert (await get_run(c2, ATLAS, rid))["status"] == "queued"  # accepted work was durable
    await drain()
    done = await get_run(c2, ATLAS, rid)
    await c2.aclose()
    await db.dispose()
    c3 = await fresh_client()
    assert await get_run(c3, ATLAS, rid) == done  # terminal state survives another restart
    again = await c3.post("/v1/runs", json=body, headers=auth(ATLAS))
    assert again.status_code in (200, 202) and again.json()["run_id"] == rid
    assert await drain(llm=ScriptedLLM([])) == 0  # replay created no new job and no model call
    async with sf() as s:
        assert (await s.execute(text("SELECT count(*) FROM jobs WHERE kind='run'"))).scalar_one() == 1
    await c3.aclose()


async def test_queue_backpressure_returns_429_with_retry_after(client, sf, settings, monkeypatch):
    import app.main as m
    from app.config import get_settings

    monkeypatch.setattr(m, "get_settings", lambda: __import__("dataclasses").replace(get_settings(), max_queue_depth=1))
    await submit(client, ATLAS, "What service fee applies?")
    r = await client.post("/v1/runs", json={"request_id": "bp-2", "message": "What service fee applies?"}, headers=auth(ATLAS))
    assert r.status_code == 429 and r.headers["Retry-After"]
    async with sf() as s:
        assert (await s.execute(text("SELECT count(*) FROM runs WHERE request_id='bp-2'"))).scalar_one() == 0  # rolled back
