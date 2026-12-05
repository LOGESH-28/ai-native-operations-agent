"""Test harness: real PostgreSQL (throwaway DB `assessment_test`), real migrations, real seed, the real
FastAPI app (in-process ASGI), the real worker functions, and the kit gateway for fault injection.

Runs inside the compose network:  make test
"""
import os
import subprocess
import sys
from urllib.parse import urlsplit, urlunsplit

ADMIN_URL = os.environ.get("DATABASE_URL", "postgresql://assessment_ai:local-assessment-only@db:5432/assessment_ai")
TEST_DB = "assessment_test"
_p = urlsplit(ADMIN_URL)
TEST_URL = urlunsplit((_p.scheme, _p.netloc, "/" + TEST_DB, "", ""))
os.environ["DATABASE_URL"] = TEST_URL  # must be set BEFORE importing app modules
os.environ["DB_POOL"] = "null"
os.environ.setdefault("DATA_DIR", "/assessment-data")
# Tests ALWAYS use the deterministic kit model (fault injection is meaningless against a real provider), even
# when .env / compose is configured for a live model. Never let a test run spend real provider tokens.
_KIT_URL = (os.environ.get("KIT_BASE_URL") or os.environ.get("TOOL_BASE_URL") or "http://kit:8091").rstrip("/")
os.environ.update({"LLM_MODE": "fixture", "LLM_BASE_URL": _KIT_URL + "/v1", "LLM_API_KEY": "kit-model-token", "LLM_MODEL": "fixture"})

import dataclasses  # noqa: E402
import uuid  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app import queue as jobq  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import session_factory  # noqa: E402
from app.gateway import Gateway  # noqa: E402
from app.llm import OpenAICompatClient  # noqa: E402
from app.main import app  # noqa: E402
from app.worker import handle_job  # noqa: E402

KIT = os.environ.get("KIT_BASE_URL") or os.environ.get("TOOL_BASE_URL", "http://kit:8091")
ADMIN = {"Authorization": "Bearer kit-admin-token"}  # test scripts only; never used by application code

CREATE_DB = """
import asyncio, asyncpg, sys
async def main():
    c = await asyncpg.connect(sys.argv[1])
    await c.execute('DROP DATABASE IF EXISTS %s WITH (FORCE)' % sys.argv[2])
    await c.execute('CREATE DATABASE %s' % sys.argv[2])
    await c.close()
asyncio.run(main())
"""


@pytest.fixture(scope="session", autouse=True)
def _database():
    subprocess.run([sys.executable, "-c", CREATE_DB, ADMIN_URL, TEST_DB], check=True)
    env = {**os.environ, "DATABASE_URL": TEST_URL}
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True, env=env)
    subprocess.run([sys.executable, "-m", "app.seed"], check=True, env=env)
    yield


@pytest_asyncio.fixture(autouse=True)
async def _clean_state():
    """Every test starts with no runs/jobs so a scripted model can never be consumed by a stale job."""
    async with session_factory()() as s, s.begin():
        await s.execute(text("TRUNCATE trace_events, execution_receipts, approvals, jobs, actions, runs RESTART IDENTITY CASCADE"))
    yield


@pytest_asyncio.fixture(autouse=True)
async def _clear_kit_faults():
    async with httpx.AsyncClient(timeout=10) as c:
        body = {"model_fault": None, "read_fault": None, "write_fault": None}
        await c.post(KIT + "/__admin/config", json=body, headers=ADMIN)
        yield c
        await c.post(KIT + "/__admin/config", json=body, headers=ADMIN)


@pytest_asyncio.fixture
async def client():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
def settings():
    return get_settings()


@pytest.fixture
def sf():
    return session_factory()


@pytest_asyncio.fixture
async def gateway(settings):
    gw = Gateway(settings)
    yield gw


@pytest_asyncio.fixture
async def drain(sf, settings, gateway):
    """Run the PRODUCTION worker job handler until the queue is empty (same code path as the worker process)."""
    real_llm = OpenAICompatClient(settings)

    async def _drain(llm=None, cfg=None, worker="test-worker", limit=50, gw=None):
        done = 0
        cfg = cfg or settings
        while done < limit:
            job = await jobq.claim_next(sf, worker, cfg.lease_seconds)
            if job is None:
                return done
            await handle_job(sf, job, llm or real_llm, gw or gateway, cfg, worker)
            done += 1
        return done

    return _drain


@pytest_asyncio.fixture
async def kit():
    class Kit:
        async def config(self, **kw):
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.post(KIT + "/__admin/config", json=kw, headers=ADMIN)
                assert r.status_code == 200, r.text

        async def audit(self):
            async with httpx.AsyncClient(timeout=10) as c:
                return (await c.get(KIT + "/__admin/audit", headers=ADMIN)).json()

        async def receipts_for(self, action_id):
            return [r for r in (await self.audit())["receipts"] if r["action_id"] == action_id]

        async def reads(self):
            return [e for e in (await self.audit())["events"] if e["kind"] == "payment_read"]

    return Kit()


def auth(token):
    return {"Authorization": "Bearer " + token}


async def submit(client, token, message, payment_id=None, request_id=None):
    body = {"request_id": request_id or "t-" + uuid.uuid4().hex[:20], "message": message}
    if payment_id is not None:
        body["payment_id"] = payment_id
    r = await client.post("/v1/runs", json=body, headers=auth(token))
    assert r.status_code == 202, r.text
    return r.json()["run_id"]


async def get_run(client, token, run_id):
    r = await client.get(f"/v1/runs/{run_id}", headers=auth(token))
    assert r.status_code == 200, r.text
    return r.json()


async def get_trace(client, token, run_id):
    r = await client.get(f"/v1/runs/{run_id}/trace", headers=auth(token))
    assert r.status_code == 200, r.text
    return r.json()["events"]


async def run_to_end(client, drain, token, message, payment_id=None, llm=None, cfg=None):
    rid = await submit(client, token, message, payment_id)
    await drain(llm=llm, cfg=cfg)
    return rid, await get_run(client, token, rid)


def replace_settings(settings, **kw):
    return dataclasses.replace(settings, **kw)