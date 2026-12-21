"""Async dispatch worker. Driven by a Redis Stream (consumer group), never by an HTTP request.

Runs embedded in the API process (RUN_EMBEDDED_WORKER=1, default) or standalone: `python -m app.worker`.
Any number of instances can run in parallel: the Lua guards make parallel dispatch safe.
"""
import asyncio
import json
import logging
import os
import signal
import socket
import time
from datetime import timedelta

from redis.exceptions import ResponseError
from sqlalchemy import select

from app import keys as k
from app.config import settings
from app.db import SessionLocal, init_db
from app.models import Order, utcnow
from app.rds import rds
from app.services import dispatch
from app.services.locations import sweep_offline

log = logging.getLogger("tomato.worker")
CONSUMER = f"{socket.gethostname()}-{os.getpid()}"


async def ensure_group() -> None:
    try:
        await rds.xgroup_create(k.STREAM, k.GROUP, id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


async def _handle(msg_id: str, fields: dict) -> None:
    try:
        await dispatch.dispatch_order(fields["order_id"], int(fields.get("attempt", 0)))
    except Exception:
        log.exception("dispatch failed for %s; message stays pending and will be reclaimed", fields.get("order_id"))
        return
    await rds.xack(k.STREAM, k.GROUP, msg_id)


async def consume() -> None:
    while True:
        try:
            batches = await rds.xreadgroup(k.GROUP, CONSUMER, {k.STREAM: ">"}, count=32, block=1000)
            tasks = [_handle(mid, f) for _, entries in batches or [] for mid, f in entries]
            if tasks:
                await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("consumer loop error")
            await asyncio.sleep(1)


async def reclaim() -> None:
    """If a worker crashed mid-message, another one takes the message over after 30 s."""
    while True:
        await asyncio.sleep(10)
        try:
            res = await rds.xautoclaim(k.STREAM, k.GROUP, CONSUMER, min_idle_time=30_000, start_id="0-0", count=32)
            await asyncio.gather(*[_handle(mid, f) for mid, f in res[1] if f])
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("reclaim error")


async def mover() -> None:
    """Moves due jobs from the delayed ZSET: dispatch retries and offer expiries (the 30 s timeout)."""
    while True:
        try:
            due = await rds.zrangebyscore(k.DELAYED, "-inf", time.time(), start=0, num=200)
            jobs = []
            for raw in due:
                if await rds.zrem(k.DELAYED, raw):  # ZREM returning 1 == this instance owns the job
                    jobs.append(json.loads(raw))
            for job in jobs:
                if job["t"] == "dispatch":
                    await dispatch.enqueue_dispatch(job["order_id"], job.get("attempt", 0))
            await asyncio.gather(*[dispatch.expire_offer(j["offer_id"]) for j in jobs if j["t"] == "expire"])
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("mover error")
        await asyncio.sleep(0.25)


async def sweeper() -> None:
    while True:
        try:
            n = await sweep_offline()
            if n:
                log.info("marked %s riders offline", n)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("sweeper error")
        await asyncio.sleep(5)


async def reconciler() -> None:
    """Safety net: a READY, unassigned order nobody is working on gets re-enqueued (lost message, restart...)."""
    while True:
        await asyncio.sleep(15)
        try:
            cutoff = utcnow() - timedelta(seconds=20)
            async with SessionLocal() as s:
                ids = (await s.execute(
                    select(Order.id).where(Order.status == "READY", Order.rider_id.is_(None), Order.ready_at < cutoff).limit(500)
                )).scalars().all()
            if ids:
                pipe = rds.pipeline(transaction=False)
                for oid in ids:
                    pipe.exists(k.order_dispatching(oid))
                active = await pipe.execute()
                for oid, alive in zip(ids, active):
                    if not alive:
                        await dispatch.enqueue_dispatch(oid)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("reconciler error")


def start_tasks() -> list[asyncio.Task]:
    return [asyncio.create_task(c(), name=c.__name__) for c in (consume, reclaim, mover, sweeper, reconciler)]


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    await init_db()
    await ensure_group()
    tasks = start_tasks()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    log.info("dispatch worker %s running", CONSUMER)
    await stop.wait()
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
