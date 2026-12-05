"""Independent background worker: claims jobs from PostgreSQL, keeps a heartbeat lease, dispatches."""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import uuid

from sqlalchemy import text, update, func

from app import queue
from app.agent import _commit_failure, process_run
from app.config import get_settings, validate_llm_config
from app.db import dispose, session_factory
from app.execution import RetryLater, execute_action
from app.gateway import Gateway
from app.llm import LLMClient, OpenAICompatClient
from app.models import Job
from app.prompts import config_hash

log = logging.getLogger("worker")


async def wait_for_schema(sf, seconds: float = 120) -> None:
    for _ in range(int(seconds)):
        try:
            async with sf() as s:
                if (await s.execute(text("SELECT to_regclass('public.jobs')"))).scalar_one() is not None:
                    return
        except Exception:
            pass
        await asyncio.sleep(1)
    raise RuntimeError("database schema not ready")


async def handle_job(sf, job, llm: LLMClient, gateway: Gateway, settings, worker_id: str) -> None:
    """Run the job with a heartbeat. If the lease is lost we stop: another worker owns it now."""

    async def work():
        if job.kind == "run":
            await process_run(sf, job, llm, gateway, settings)
        else:
            await execute_action(sf, job, gateway, settings)

    task = asyncio.create_task(work())

    async def beat():
        while True:
            await asyncio.sleep(settings.heartbeat_seconds)
            if not await queue.heartbeat(sf, job.id, worker_id, settings.lease_seconds):
                log.warning("lease lost for job %s; cancelling", job.id)
                task.cancel()
                return

    hb = asyncio.create_task(beat())
    try:
        await task
    except asyncio.CancelledError:
        if not task.cancelled():
            raise
        # lease lost: do not touch the job, the new owner finishes it
    except RetryLater as r:
        await queue.requeue(sf, job.id, worker_id, r.delay, r.reason)
    except Exception as e:  # unexpected: retry with backoff, then fail safely
        log.exception("job %s failed unexpectedly", job.id)
        limit = settings.max_run_attempts if job.kind == "run" else settings.max_exec_attempts
        if job.attempts >= limit:
            await queue.finish(sf, job.id, worker_id, "failed", f"{type(e).__name__}")
            if job.kind == "run":
                await _commit_failure(sf, job.run_id, "internal_error", "run failed after repeated internal errors")
        else:
            await queue.requeue(sf, job.id, worker_id, min(2.0 * job.attempts, 10.0), f"{type(e).__name__}")
    finally:
        hb.cancel()


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = get_settings()
    validate_llm_config(settings)
    sf = session_factory()
    await wait_for_schema(sf)
    worker_id = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    llm = OpenAICompatClient(settings)
    gateway = Gateway(settings)
    log.info("worker %s started: mode=%s provider=%s model=%s config_hash=%s", worker_id, settings.llm_mode, settings.provider_label, settings.llm_model, config_hash(settings))

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    slots = asyncio.Semaphore(settings.worker_concurrency)
    tasks: set[asyncio.Task] = set()

    async def runner(job):
        try:
            await handle_job(sf, job, llm, gateway, settings, worker_id)
        finally:
            slots.release()

    while not stop.is_set():
        await slots.acquire()
        try:
            job = await queue.claim_next(sf, worker_id, settings.lease_seconds)
        except Exception:
            log.exception("claim failed")
            job = None
        if job is None:
            slots.release()
            try:
                await asyncio.wait_for(stop.wait(), timeout=settings.poll_seconds)
            except asyncio.TimeoutError:
                pass
            continue
        t = asyncio.create_task(runner(job))
        tasks.add(t)
        t.add_done_callback(tasks.discard)

    log.info("shutting down; waiting for %d running jobs", len(tasks))
    if tasks:
        await asyncio.wait(tasks, timeout=15)
    await dispose()


if __name__ == "__main__":
    asyncio.run(main())
