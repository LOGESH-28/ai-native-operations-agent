"""Approval authorization, immutability, and exactly-once external execution."""
import asyncio
import uuid

import pytest
from sqlalchemy import text

from app import queue as jobq
from app.actions import build_payload, canonical_json, hash_canonical
from app.gateway import Gateway
from conftest import auth, get_run, get_trace, replace_settings, run_to_end, submit

ATLAS, ATLAS_READER, BOREAL, BOREAL_READER = "atlas-reviewer-key", "atlas-reader-key", "boreal-reviewer-key", "boreal-reader-key"


async def held_run(client, drain, token=ATLAS, pid="pay_held"):
    rid, run = await run_to_end(client, drain, token, "My payout is held. Please arrange a follow-up.", pid)
    assert run["status"] == "succeeded" and run["action"]["status"] == "pending_approval", run
    return rid, run["action"]["action_id"], run["action"]["payload_hash"]


async def approve(client, token, rid, aid, h):
    return await client.post(f"/v1/runs/{rid}/approve", json={"action_id": aid, "payload_hash": h}, headers=auth(token))


async def count(sf, sql, **p):
    async with sf() as s:
        return (await s.execute(text(sql), p)).scalar_one()


async def test_authorization_matrix_changes_nothing(client, drain, sf):
    rid, aid, h = await held_run(client, drain)
    path = f"/v1/runs/{rid}/approve"
    assert (await approve(client, ATLAS_READER, rid, aid, h)).status_code == 403  # reader
    assert (await approve(client, BOREAL, rid, aid, h)).status_code == 404  # other tenant reviewer
    assert (await approve(client, BOREAL_READER, rid, aid, h)).status_code == 404
    assert (await client.post(path, json={"action_id": aid, "payload_hash": h})).status_code == 401
    assert (await approve(client, ATLAS, rid, aid, "0" * 64)).status_code == 409  # wrong hash
    assert (await approve(client, ATLAS, rid, "a_other", h)).status_code == 409  # wrong action id
    assert (await client.post(path, json={"action_id": aid, "payload_hash": h, "x": 1}, headers=auth(ATLAS))).status_code == 400
    assert (await client.post(path, json={"action_id": aid}, headers=auth(ATLAS))).status_code == 400
    assert (await client.post(path, json={"action_id": 5, "payload_hash": h}, headers=auth(ATLAS))).status_code == 400
    assert (await client.post(path, json={"action_id": aid, "payload_hash": None}, headers=auth(ATLAS))).status_code == 400
    assert (await client.post(path, json=[aid, h], headers=auth(ATLAS))).status_code == 400
    assert (await client.post(path, content=b"{nope", headers={**auth(ATLAS), "Content-Type": "application/json"})).status_code == 400
    assert (await get_run(client, ATLAS, rid))["action"]["status"] == "pending_approval"
    assert await count(sf, "SELECT count(*) FROM approvals") == 0
    assert await count(sf, "SELECT count(*) FROM jobs WHERE kind='execute_action'") == 0


async def test_non_ascii_hash_is_409_not_500(client, drain):
    rid, aid, h = await held_run(client, drain)
    assert (await approve(client, ATLAS, rid, aid, "é" * 64)).status_code == 409
    assert (await approve(client, ATLAS, rid, "ä", h)).status_code == 409


async def test_no_approvable_proposal_is_409(client, drain):
    rid, run = await run_to_end(client, drain, ATLAS, "Was my payment completed?", "pay_paid")  # paid: no action
    assert (await approve(client, ATLAS, rid, "a_none", "0" * 64)).status_code == 409
    queued = await submit(client, ATLAS, "What service fee applies?")  # not even processed yet
    assert (await approve(client, ATLAS, queued, "a_none", "0" * 64)).status_code == 409


async def test_approval_then_exactly_one_execution(client, drain, kit, sf):
    rid, aid, h = await held_run(client, drain)
    r = await approve(client, ATLAS, rid, aid, h)
    assert r.status_code == 202 and r.json()["action_id"] == aid and r.json()["status"] == "approved"
    # approval is durable, but nothing has been executed until the worker runs
    assert await count(sf, "SELECT count(*) FROM approvals WHERE action_id=:a", a=aid) == 1
    assert await kit.receipts_for(aid) == []
    assert (await get_run(client, ATLAS, rid))["action"]["status"] == "approved"
    await drain()
    run = await get_run(client, ATLAS, rid)
    assert run["action"]["status"] == "completed" and run["action"]["payload_hash"] == h
    assert run["action"]["receipt"]["action_id"] == aid and run["result"]["proposed_action"]["payment_id"] == "pay_held"
    rec = await kit.receipts_for(aid)
    assert len(rec) == 1 and rec[0]["idempotency_key"] == "followup-" + aid and rec[0]["tenant_id"] == "atlas"
    ev = {e["type"]: e["data"] for e in await get_trace(client, ATLAS, rid)}
    assert ev["action_approved"]["role"] == "reviewer" and ev["action_approved"]["payload_hash"] == h and ev["action_approved"]["external_idempotency_key"] == "followup-" + aid
    assert ev["action_executed"]["receipt"]["receipt_id"] == rec[0]["receipt_id"]


async def test_run_result_is_immutable_after_approval(client, drain):
    rid, aid, h = await held_run(client, drain)
    before = (await get_run(client, ATLAS, rid))["result"]
    await approve(client, ATLAS, rid, aid, h)
    await drain()
    assert (await get_run(client, ATLAS, rid))["result"] == before


async def test_concurrent_and_repeated_approvals_create_one_effect(client, drain, kit, sf):
    rid, aid, h = await held_run(client, drain)
    rs = await asyncio.gather(*[approve(client, ATLAS, rid, aid, h) for _ in range(12)])
    codes = sorted(r.status_code for r in rs)
    assert set(codes) <= {200, 202} and codes.count(202) == 1, codes
    assert {r.json()["action_id"] for r in rs} == {aid}
    assert await count(sf, "SELECT count(*) FROM approvals") == 1
    assert await count(sf, "SELECT count(*) FROM jobs WHERE kind='execute_action'") == 1
    await drain()
    assert len(await kit.receipts_for(aid)) == 1
    again = await approve(client, ATLAS, rid, aid, h)  # after completion
    assert again.status_code == 200 and again.json()["status"] == "completed" and again.json()["action_id"] == aid
    assert await drain() == 0 and len(await kit.receipts_for(aid)) == 1


async def test_two_workers_racing_on_one_action_still_one_effect(client, drain, kit, sf, settings, gateway):
    from app.execution import execute_action

    rid, aid, h = await held_run(client, drain)
    await approve(client, ATLAS, rid, aid, h)
    async with sf() as s:
        jid = (await s.execute(text("SELECT id FROM jobs WHERE kind='execute_action'"))).scalar_one()
    job = jobq.ClaimedJob(jid, "execute_action", rid, aid, 1)
    await asyncio.gather(execute_action(sf, job, gateway, settings), execute_action(sf, job, gateway, settings))
    assert len(await kit.receipts_for(aid)) == 1
    assert (await get_run(client, ATLAS, rid))["action"]["status"] == "completed"


async def test_commit_then_disconnect_is_reconciled_not_duplicated(client, drain, kit):
    rid, aid, h = await held_run(client, drain)
    await kit.config(write_fault="commit_then_disconnect")
    await approve(client, ATLAS, rid, aid, h)
    await drain()
    run = await get_run(client, ATLAS, rid)
    assert run["action"]["status"] == "completed"
    assert len(await kit.receipts_for(aid)) == 1
    types = [e["type"] for e in await get_trace(client, ATLAS, rid)]
    assert "execution_ambiguous" in types and types.count("action_executed") == 1
    ev = {e["type"]: e["data"] for e in await get_trace(client, ATLAS, rid)}
    assert ev["action_executed"]["how"] == "reconciled_after_lost_response"


async def test_worker_crash_after_external_commit_reconciles(client, drain, kit, sf, gateway):
    rid, aid, h = await held_run(client, drain)
    await approve(client, ATLAS, rid, aid, h)
    # a previous worker created the follow-up at the gateway and died before recording the receipt
    async with sf() as s:
        a = (await s.execute(text("SELECT payment_id, reason, idempotency_key FROM actions WHERE id=:a"), {"a": aid})).one()
    await gateway.create_followup({"tenant_id": "atlas", "payment_id": a.payment_id, "reason": a.reason, "action_id": aid}, a.idempotency_key, 10)
    crashed = await jobq.claim_next(sf, "dead-worker", 0.3)  # claimed, never finished, lease expires
    assert crashed.kind == "execute_action"
    assert await jobq.claim_next(sf, "w2", 0.3) is None  # lease still valid: not stolen early
    await asyncio.sleep(0.5)
    assert await drain(worker="w2") == 1  # reclaimed
    assert (await get_run(client, ATLAS, rid))["action"]["status"] == "completed"
    assert len(await kit.receipts_for(aid)) == 1
    ev = {e["type"]: e["data"] for e in await get_trace(client, ATLAS, rid)}
    assert ev["action_executed"]["how"] == "reconciled_existing_receipt"


async def test_worker_crash_before_external_write_creates_exactly_one(client, drain, kit, sf):
    rid, aid, h = await held_run(client, drain)
    await approve(client, ATLAS, rid, aid, h)
    await jobq.claim_next(sf, "dead-worker", 0.3)
    await asyncio.sleep(0.5)
    await drain(worker="w2")
    await drain(worker="w3")
    assert len(await kit.receipts_for(aid)) == 1


async def forge(sf, tenant, pid, *, approval=True, bad_hash=False):
    rid, aid = "r_" + uuid.uuid4().hex, "a_" + uuid.uuid4().hex
    canon = canonical_json(build_payload(tenant, pid, "forged"))
    h = hash_canonical(canon)
    stored = "f" * 64 if bad_hash else h
    async with sf() as s, s.begin():
        await s.execute(text("INSERT INTO runs (id,tenant_id,request_id,fingerprint,message,payment_id,status,result) VALUES (:r,:t,:q,'x','m',:p,'succeeded','{}'::jsonb)"), {"r": rid, "t": tenant, "q": rid, "p": pid})
        await s.execute(text("INSERT INTO actions (id,run_id,tenant_id,type,payment_id,reason,payload_canonical,payload_hash,idempotency_key,status) VALUES (:a,:r,:t,'create_followup',:p,'forged',:c,:h,:k,'approved')"), {"a": aid, "r": rid, "t": tenant, "p": pid, "c": canon, "h": stored, "k": "followup-" + aid})
        if approval:
            await s.execute(text("INSERT INTO approvals (action_id,tenant_id,approver_key_id,role,payload_hash,idempotency_key) VALUES (:a,:t,'k','reviewer',:h,:k)"), {"a": aid, "t": tenant, "h": stored, "k": "followup-" + aid})
        await s.execute(text("INSERT INTO jobs (kind,run_id,action_id,dedupe_key) VALUES ('execute_action',:r,:a,:d)"), {"r": rid, "a": aid, "d": "exec:" + aid})
    return rid, aid


async def test_application_refuses_ineligible_payment_even_if_approved(client, drain, kit, sf):
    rid, aid = await forge(sf, "atlas", "pay_paid")  # paid payment with an approved action row
    await drain()
    run = await get_run(client, ATLAS, rid)
    assert run["action"]["status"] == "failed" and run["action"]["error"]["code"] == "not_eligible"
    assert await kit.receipts_for(aid) == []


async def test_missing_payment_action_is_never_executed(client, drain, kit, sf):
    rid, aid = await forge(sf, "atlas", "pay_missing")
    await drain()
    assert (await get_run(client, ATLAS, rid))["action"]["status"] == "failed" and await kit.receipts_for(aid) == []


async def test_execution_requires_matching_persisted_approval(client, drain, kit, sf):
    rid, aid = await forge(sf, "atlas", "pay_held", approval=False)
    rid2, aid2 = await forge(sf, "atlas", "pay_held", bad_hash=True)
    await drain()
    for r, a in ((rid, aid), (rid2, aid2)):
        run = await get_run(client, ATLAS, r)
        assert run["action"]["status"] == "failed" and run["action"]["error"]["code"] == "approval_integrity_violation"
        assert await kit.receipts_for(a) == []


async def test_database_blocks_payload_tampering(client, drain, sf):
    rid, aid, h = await held_run(client, drain)
    for sql in ("UPDATE actions SET reason='tampered' WHERE id=:a", "UPDATE actions SET payment_id='pay_paid' WHERE id=:a", "UPDATE actions SET payload_hash=repeat('a',64) WHERE id=:a", "UPDATE actions SET tenant_id='boreal' WHERE id=:a"):
        with pytest.raises(Exception, match="immutable"):
            async with sf() as s, s.begin():
                await s.execute(text(sql), {"a": aid})
    with pytest.raises(Exception, match="immutable"):
        async with sf() as s, s.begin():
            await s.execute(text("UPDATE runs SET result='{}'::jsonb WHERE id=:r"), {"r": rid})


async def test_payload_hash_is_documented_canonical_sha256(client, drain):
    rid, aid, h = await held_run(client, drain)
    run = await get_run(client, ATLAS, rid)
    pa = run["result"]["proposed_action"]
    canon = '{"payment_id":"%s","reason":%s,"tenant_id":"atlas","type":"create_followup"}' % (pa["payment_id"], __import__("json").dumps(pa["reason"]))
    assert hash_canonical(canon) == h


async def test_retry_limit_marks_unconfirmed_not_success(client, drain, kit, sf, settings):
    rid, aid, h = await held_run(client, drain)
    await approve(client, ATLAS, rid, aid, h)
    dead_gw = Gateway(replace_settings(settings, kit_base_url="http://127.0.0.1:9"))  # connection refused
    cfg = replace_settings(settings, max_exec_attempts=2)
    for _ in range(12):
        await drain(cfg=cfg, gw=dead_gw)
        if (await get_run(client, ATLAS, rid))["action"]["status"] == "failed":
            break
        await asyncio.sleep(1)
    run = await get_run(client, ATLAS, rid)
    assert run["action"]["status"] == "failed" and run["action"]["error"]["code"] == "execution_unconfirmed"
    assert await kit.receipts_for(aid) == []
    assert "execution_retry" in [e["type"] for e in await get_trace(client, ATLAS, rid)]
