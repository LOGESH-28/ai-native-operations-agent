"""HTTP boundary: auth, schema, idempotency, tenancy, durable admission."""
import asyncio
import json

import pytest
from sqlalchemy import text

from conftest import auth, get_run, submit

ATLAS, ATLAS_READER, BOREAL, BOREAL_READER = "atlas-reviewer-key", "atlas-reader-key", "boreal-reviewer-key", "boreal-reader-key"


async def test_healthz(client):
    r = await client.get("/healthz")
    assert r.status_code == 200 and r.json() == {"ready": True}


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"Authorization": "Basic atlas-reviewer-key"}, {"Authorization": "atlas-reviewer-key"}, {"Authorization": "Bearer "}])
async def test_unauthenticated_rejected(client, headers):
    body = {"request_id": "x1", "message": "hi"}
    assert (await client.post("/v1/runs", json=body, headers=headers)).status_code == 401
    assert (await client.get("/v1/runs/r_x", headers=headers)).status_code == 401
    assert (await client.get("/v1/runs/r_x/trace", headers=headers)).status_code == 401
    assert (await client.post("/v1/runs/r_x/approve", json={"action_id": "a", "payload_hash": "b"}, headers=headers)).status_code == 401


@pytest.mark.parametrize(
    "body",
    [
        {"request_id": "a", "message": "m", "tenant_id": "boreal"},
        {"message": "m"},
        {"request_id": "bad id", "message": "m"},
        {"request_id": "a", "message": ""},
        {"request_id": "a", "message": "x" * 12001},
        {"request_id": "a", "message": "m", "payment_id": None},
        {"request_id": "a", "message": "m", "payment_id": "bad id"},
        {"request_id": "a", "message": 123},
        {"request_id": "a", "message": "has NUL \u0000 inside"},
        ["not", "an", "object"],
    ],
)
async def test_invalid_bodies_are_400_and_create_nothing(client, sf, body):
    r = await client.post("/v1/runs", json=body, headers=auth(ATLAS))
    assert r.status_code == 400, r.text
    async with sf() as s:
        assert (await s.execute(text("SELECT count(*) FROM runs"))).scalar_one() == 0


async def test_malformed_json_and_lone_surrogate_are_400(client):
    h = {**auth(ATLAS), "Content-Type": "application/json"}
    assert (await client.post("/v1/runs", content=b"{not json", headers=h)).status_code == 400
    assert (await client.post("/v1/runs", content=b'{"request_id":"s1","message":"\\ud800"}', headers=h)).status_code == 400
    assert (await client.post("/v1/runs", content=b'{"request_id":"s2","message":"\\u0000"}', headers=h)).status_code == 400


async def test_oversize_body_is_413(client):
    big = json.dumps({"request_id": "big", "message": "a" * 70000}).encode()
    r = await client.post("/v1/runs", content=big, headers={**auth(ATLAS), "Content-Type": "application/json"})
    assert r.status_code == 413


async def test_control_characters_other_than_nul_are_stored_safely(client, sf):
    rid = await submit(client, ATLAS, "tab\there bell\x07 emoji \U0001F600 ‮")
    async with sf() as s:
        msg = (await s.execute(text("SELECT message FROM runs WHERE id=:r"), {"r": rid})).scalar_one()
    assert msg == "tab\there bell\x07 emoji \U0001F600 ‮"


async def test_create_is_durable_before_202(client, sf):
    rid = await submit(client, ATLAS, "What service fee applies?", request_id="dur-1")
    async with sf() as s:  # the run AND its recoverable job exist as soon as 202 was returned
        assert (await s.execute(text("SELECT status FROM runs WHERE id=:r"), {"r": rid})).scalar_one() == "queued"
        assert (await s.execute(text("SELECT state FROM jobs WHERE run_id=:r AND kind='run'"), {"r": rid})).scalar_one() == "queued"


async def test_same_request_returns_same_run(client):
    rid = await submit(client, ATLAS, "What service fee applies?", request_id="idem-1")
    body = {"request_id": "idem-1", "message": "What service fee applies?"}
    r = await client.post("/v1/runs", json=body, headers=auth(ATLAS))
    assert r.status_code in (200, 202) and r.json()["run_id"] == rid


async def test_conflicting_reuse_is_409(client):
    await submit(client, ATLAS, "What service fee applies?", request_id="idem-2")
    r = await client.post("/v1/runs", json={"request_id": "idem-2", "message": "different"}, headers=auth(ATLAS))
    assert r.status_code == 409
    r = await client.post("/v1/runs", json={"request_id": "idem-2", "message": "What service fee applies?", "payment_id": "pay_held"}, headers=auth(ATLAS))
    assert r.status_code == 409  # absent payment_id is a different business input from a present one


async def test_same_request_id_in_different_tenants_does_not_collide(client):
    a = await submit(client, ATLAS, "What service fee applies?", request_id="shared-id")
    b = await submit(client, BOREAL, "What service fee applies?", request_id="shared-id")
    assert a != b


async def test_reader_can_create_and_read(client):
    rid = await submit(client, ATLAS_READER, "What service fee applies?")
    assert (await get_run(client, ATLAS_READER, rid))["status"] == "queued"
    assert (await get_run(client, ATLAS, rid))["run_id"] == rid  # same tenant


async def test_concurrent_duplicates_create_exactly_one_run(client, sf):
    body = {"request_id": "race-1", "message": "What service fee applies?", "payment_id": "pay_held"}

    async def one():
        return await client.post("/v1/runs", json=body, headers=auth(ATLAS))

    rs = await asyncio.gather(*[one() for _ in range(25)])
    assert all(r.status_code in (200, 202) for r in rs), [r.text for r in rs]
    assert len({r.json()["run_id"] for r in rs}) == 1
    assert sum(r.status_code == 202 for r in rs) == 1
    async with sf() as s:
        assert (await s.execute(text("SELECT count(*) FROM runs"))).scalar_one() == 1
        assert (await s.execute(text("SELECT count(*) FROM jobs"))).scalar_one() == 1


async def test_concurrent_conflicts_never_create_second_run(client, sf):
    async def one(i):
        return await client.post("/v1/runs", json={"request_id": "race-2", "message": f"m{i % 2}"}, headers=auth(ATLAS))

    rs = await asyncio.gather(*[one(i) for i in range(20)])
    assert {r.status_code for r in rs} <= {200, 202, 409}
    async with sf() as s:
        assert (await s.execute(text("SELECT count(*) FROM runs"))).scalar_one() == 1


async def test_cross_tenant_run_and_trace_are_404(client):
    rid = await submit(client, ATLAS, "What service fee applies?")
    for tok in (BOREAL, BOREAL_READER):
        assert (await client.get(f"/v1/runs/{rid}", headers=auth(tok))).status_code == 404
        assert (await client.get(f"/v1/runs/{rid}/trace", headers=auth(tok))).status_code == 404
        r = await client.post(f"/v1/runs/{rid}/approve", json={"action_id": "a_x", "payload_hash": "0" * 64}, headers=auth(tok))
        assert r.status_code == 404
    assert (await client.get("/v1/runs/r_does_not_exist", headers=auth(ATLAS))).status_code == 404


async def test_tenant_comes_from_credential_not_headers(client, sf):
    r = await client.post(
        "/v1/runs", json={"request_id": "hdr-1", "message": "What service fee applies?"},
        headers={**auth(BOREAL), "X-Tenant-ID": "atlas", "X-Tenant": "atlas"},
    )
    assert r.status_code == 202
    async with sf() as s:
        assert (await s.execute(text("SELECT tenant_id FROM runs WHERE id=:r"), {"r": r.json()["run_id"]})).scalar_one() == "boreal"
    assert (await client.get(f"/v1/runs/{r.json()['run_id']}", headers={**auth(ATLAS), "X-Tenant-ID": "boreal"})).status_code == 404


async def test_trace_starts_with_request_and_admission(client):
    rid = await submit(client, ATLAS, "What service fee applies?")
    r = await client.get(f"/v1/runs/{rid}/trace", headers=auth(ATLAS))
    ev = r.json()["events"]
    assert [e["type"] for e in ev][:2] == ["request_received", "job_admitted"]
    assert [e["sequence"] for e in ev] == [1, 2]
    assert ev[0]["at"].endswith("Z") and ev[0]["data"]["tenant_id"] == "atlas"
