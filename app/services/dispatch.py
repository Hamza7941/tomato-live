"""Dispatch: offer READY orders to the nearest free rider, safely under parallelism.

Correctness rests on three layers:
  1. Redis Lua scripts (atomic): one live offer per order, load + pending offers < capacity per rider.
  2. Postgres row lock (SELECT ... FOR UPDATE) when an offer is accepted.
  3. Partial unique indexes: at most one OFFERED and one ACCEPTED offer per order.
"""
import json
import logging
import time
import uuid
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app import keys as k
from app.config import settings
from app.db import SessionLocal
from app.errors import AppError
from app.models import Offer, Order, OrderEvent, User, utcnow
from app.rds import rds
from app.services import events

log = logging.getLogger("tomato.dispatch")

# KEYS: order_assigned, order_offer, rider_load, rider_pending | ARGV: offer_id, capacity, ttl_ms
# returns 1 offered | 0 order already assigned | -1 order already has a live offer | -2 rider full
OFFER_LUA = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
if redis.call('EXISTS', KEYS[2]) == 1 then return -1 end
redis.call('ZREMRANGEBYSCORE', KEYS[4], '-inf', now)
local load = tonumber(redis.call('GET', KEYS[3]) or '0')
local pending = redis.call('ZCARD', KEYS[4])
if load + pending >= tonumber(ARGV[2]) then return -2 end
redis.call('SET', KEYS[2], ARGV[1], 'PX', ARGV[3])
redis.call('ZADD', KEYS[4], now + tonumber(ARGV[3]), ARGV[1])
return 1
"""

# KEYS: order_assigned, order_offer, rider_load, rider_pending | ARGV: offer_id, capacity, rider_id
# returns 1 accepted | 0 offer expired/not current | -1 order already assigned | -2 rider full
ACCEPT_LUA = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
if redis.call('GET', KEYS[2]) ~= ARGV[1] then return 0 end
local exp = redis.call('ZSCORE', KEYS[4], ARGV[1])
if (not exp) or tonumber(exp) <= now then return 0 end
if redis.call('EXISTS', KEYS[1]) == 1 then return -1 end
local load = tonumber(redis.call('GET', KEYS[3]) or '0')
if load + 1 > tonumber(ARGV[2]) then return -2 end
redis.call('ZREM', KEYS[4], ARGV[1])
redis.call('DEL', KEYS[2])
redis.call('SET', KEYS[1], ARGV[3])
redis.call('INCR', KEYS[3])
return 1
"""

# KEYS: order_offer, rider_pending | ARGV: offer_id
RELEASE_OFFER_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then redis.call('DEL', KEYS[1]) end
redis.call('ZREM', KEYS[2], ARGV[1])
return 1
"""

# KEYS: order_assigned, rider_load, rider_orders | ARGV: rider_id, order_id
RELEASE_ASSIGNMENT_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('DEL', KEYS[1])
  local l = tonumber(redis.call('GET', KEYS[2]) or '0')
  if l > 0 then redis.call('DECR', KEYS[2]) end
  redis.call('SREM', KEYS[3], ARGV[2])
  return 1
end
return 0
"""

_offer = rds.register_script(OFFER_LUA)
_accept = rds.register_script(ACCEPT_LUA)
_release_offer = rds.register_script(RELEASE_OFFER_LUA)
_release_assignment = rds.register_script(RELEASE_ASSIGNMENT_LUA)


# ------------------------------------------------------------------ queue helpers
async def enqueue_dispatch(order_id: str, attempt: int = 0, delay_s: float = 0) -> None:
    if delay_s <= 0:
        await rds.xadd(k.STREAM, {"order_id": order_id, "attempt": attempt}, maxlen=200_000, approximate=True)
    else:
        job = json.dumps({"t": "dispatch", "order_id": order_id, "attempt": attempt}, sort_keys=True, separators=(",", ":"))
        await rds.zadd(k.DELAYED, {job: time.time() + delay_s})


async def _schedule_expiry(offer_id: str, order_id: str) -> None:
    job = json.dumps({"t": "expire", "offer_id": offer_id, "order_id": order_id}, sort_keys=True, separators=(",", ":"))
    await rds.zadd(k.DELAYED, {job: time.time() + settings.offer_ttl_s + 0.3})


async def get_capacities(rider_ids: list[str]) -> dict[str, int]:
    if not rider_ids:
        return {}
    cached = await rds.mget([k.rider_cap(r) for r in rider_ids])
    caps = {r: int(c) for r, c in zip(rider_ids, cached) if c is not None}
    missing = [r for r in rider_ids if r not in caps]
    if missing:
        async with SessionLocal() as s:
            rows = (await s.execute(select(User.id, User.capacity).where(User.id.in_(missing), User.role == "rider"))).all()
        found = {r.id: r.capacity for r in rows}
        pipe = rds.pipeline(transaction=False)
        for rid in missing:
            caps[rid] = found.get(rid, 0)  # unknown / non-rider => capacity 0, never offered
            pipe.set(k.rider_cap(rid), caps[rid], ex=3600)
        await pipe.execute()
    return caps


# ------------------------------------------------------------------ dispatching one order
async def dispatch_order(order_id: str, attempt: int = 0) -> str:
    async with SessionLocal() as s:
        order = await s.get(Order, order_id)
    if order is None or order.status != "READY" or order.rider_id is not None:
        return "skipped"
    await rds.set(k.order_dispatching(order_id), "1", ex=settings.offer_ttl_s + 15)

    radius = min(settings.dispatch_max_radius_km, settings.dispatch_radius_km * (1 + attempt // 5))
    found = await rds.geosearch(
        k.GEO, longitude=order.pickup_lng, latitude=order.pickup_lat, radius=radius, unit="km",
        sort="ASC", count=40, withdist=True,
    )
    if found:
        ids = [f[0] for f in found]
        seen = await rds.zmscore(k.SEEN, ids)
        tried = await rds.smembers(k.order_tried(order_id))
        caps = await get_capacities(ids)
        cutoff = (time.time() - settings.rider_offline_after_s) * 1000
        for (rider_id, dist), last_seen in zip(found, seen):
            if last_seen is None or last_seen < cutoff:
                continue  # offline (the sweeper may not have removed it yet)
            if rider_id in tried:
                continue
            offer_id = uuid.uuid4().hex
            res = await _offer(
                keys=[k.order_assigned(order_id), k.order_offer(order_id), k.rider_load(rider_id), k.rider_pending(rider_id)],
                args=[offer_id, caps.get(rider_id, 0), settings.offer_ttl_s * 1000],
            )
            if res == 1:
                return await _persist_offer(order, rider_id, offer_id, float(dist), attempt)
            if res in (0, -1):
                return "held"  # assigned, or another worker already holds the live offer
            # -2: this rider is full, try the next nearest
        if all(r in tried for r, _ in found):
            await rds.delete(k.order_tried(order_id))  # everyone nearby was tried: start a new round

    if attempt >= settings.dispatch_max_attempts:
        await _log_event(order_id, "dispatch_failed", {"attempts": attempt})
        return "gave_up"
    await enqueue_dispatch(order_id, attempt + 1, delay_s=settings.dispatch_retry_s)
    return "no_rider"


async def _persist_offer(order: Order, rider_id: str, offer_id: str, dist_km: float, attempt: int) -> str:
    try:
        async with SessionLocal() as s:
            s.add(Offer(id=offer_id, order_id=order.id, rider_id=rider_id, status="OFFERED",
                        expires_at=utcnow() + timedelta(seconds=settings.offer_ttl_s)))
            s.add(OrderEvent(order_id=order.id, type="offer_created",
                             data={"offer_id": offer_id, "rider_id": rider_id, "distance_km": round(dist_km, 3), "attempt": attempt}))
            await s.commit()
    except IntegrityError:
        await _release_offer(keys=[k.order_offer(order.id), k.rider_pending(rider_id)], args=[offer_id])
        return "held"  # DB-level uniqueness caught a stale live offer
    except Exception:
        await _release_offer(keys=[k.order_offer(order.id), k.rider_pending(rider_id)], args=[offer_id])
        raise
    pipe = rds.pipeline(transaction=False)
    pipe.sadd(k.order_tried(order.id), rider_id)
    pipe.expire(k.order_tried(order.id), 86400)
    await pipe.execute()
    await _schedule_expiry(offer_id, order.id)
    await events.publish(order.id, "offer", {"order_id": order.id, "status": "searching_rider"})
    return "offered"


async def _log_event(order_id: str, type_: str, data: dict) -> None:
    async with SessionLocal() as s:
        s.add(OrderEvent(order_id=order_id, type=type_, data=data))
        await s.commit()


# ------------------------------------------------------------------ expiry / decline
async def expire_offer(offer_id: str) -> None:
    async with SessionLocal() as s:
        res = await s.execute(
            update(Offer).where(Offer.id == offer_id, Offer.status == "OFFERED")
            .values(status="EXPIRED", responded_at=utcnow()).returning(Offer.order_id, Offer.rider_id)
        )
        row = res.first()
        if row:
            s.add(OrderEvent(order_id=row.order_id, type="offer_expired", data={"offer_id": offer_id, "rider_id": row.rider_id}))
        await s.commit()
    if row:
        await _release_offer(keys=[k.order_offer(row.order_id), k.rider_pending(row.rider_id)], args=[offer_id])
        await enqueue_dispatch(row.order_id)  # next nearest rider


async def decline_offer(rider_id: str, offer_id: str) -> None:
    async with SessionLocal() as s:
        res = await s.execute(
            update(Offer).where(Offer.id == offer_id, Offer.rider_id == rider_id, Offer.status == "OFFERED")
            .values(status="DECLINED", responded_at=utcnow()).returning(Offer.order_id)
        )
        row = res.first()
        if row:
            s.add(OrderEvent(order_id=row.order_id, type="offer_declined", data={"offer_id": offer_id, "rider_id": rider_id}))
        await s.commit()
    if not row:
        raise AppError(409, "offer_not_active", "Offer is no longer active")
    await _release_offer(keys=[k.order_offer(row.order_id), k.rider_pending(rider_id)], args=[offer_id])
    await enqueue_dispatch(row.order_id)


async def cancel_active_offers(order_id: str) -> None:
    async with SessionLocal() as s:
        res = await s.execute(
            update(Offer).where(Offer.order_id == order_id, Offer.status == "OFFERED")
            .values(status="CANCELLED", responded_at=utcnow()).returning(Offer.id, Offer.rider_id)
        )
        rows = res.all()
        await s.commit()
    for r in rows:
        await _release_offer(keys=[k.order_offer(order_id), k.rider_pending(r.rider_id)], args=[r.id])


# ------------------------------------------------------------------ accept
async def accept_offer(rider_id: str, offer_id: str) -> dict:
    async with SessionLocal() as s:
        offer = await s.get(Offer, offer_id)
    if offer is None or offer.rider_id != rider_id:
        raise AppError(404, "offer_not_found", "Offer not found")
    order_id = offer.order_id
    if offer.status == "ACCEPTED":
        return {"offer_id": offer_id, "order_id": order_id, "status": "ACCEPTED", "idempotent": True}
    if offer.status != "OFFERED":
        raise AppError(409, "offer_not_active", f"Offer is {offer.status.lower()}")

    cap = (await get_capacities([rider_id])).get(rider_id, 0)
    res = await _accept(
        keys=[k.order_assigned(order_id), k.order_offer(order_id), k.rider_load(rider_id), k.rider_pending(rider_id)],
        args=[offer_id, cap, rider_id],
    )
    if res == 0:
        if await rds.get(k.order_assigned(order_id)) == rider_id:  # concurrent duplicate accept in flight
            return {"offer_id": offer_id, "order_id": order_id, "status": "ACCEPTED", "idempotent": True}
        raise AppError(409, "offer_expired", "Offer expired (accept within 30 seconds)")
    if res == -1:
        raise AppError(409, "order_already_assigned", "Order was assigned to another rider")
    if res == -2:
        raise AppError(409, "rider_at_capacity", "You are already carrying the maximum number of orders")

    ok = False
    try:
        async with SessionLocal() as s:
            order = (await s.execute(select(Order).where(Order.id == order_id).with_for_update())).scalar_one()
            if order.status == "READY" and order.rider_id is None:
                upd = await s.execute(
                    update(Offer).where(Offer.id == offer_id, Offer.status == "OFFERED")
                    .values(status="ACCEPTED", responded_at=utcnow())
                )
                if upd.rowcount == 1:
                    order.rider_id = rider_id
                    order.updated_at = utcnow()
                    s.add(OrderEvent(order_id=order_id, type="offer_accepted", data={"offer_id": offer_id, "rider_id": rider_id}))
                    ok = True
            if ok:
                await s.commit()
            else:
                await s.rollback()
    except Exception:
        await _release_assignment(keys=[k.order_assigned(order_id), k.rider_load(rider_id), k.rider_orders(rider_id)], args=[rider_id, order_id])
        raise
    if not ok:
        await _release_assignment(keys=[k.order_assigned(order_id), k.rider_load(rider_id), k.rider_orders(rider_id)], args=[rider_id, order_id])
        raise AppError(409, "offer_expired", "Order is no longer available")

    pipe = rds.pipeline(transaction=False)
    pipe.sadd(k.rider_orders(rider_id), order_id)
    pipe.hset(k.order_meta(order_id), "rider", rider_id)
    await pipe.execute()
    await events.publish(order_id, "assigned", {"order_id": order_id, "rider_id": rider_id})
    return {"offer_id": offer_id, "order_id": order_id, "status": "ACCEPTED", "idempotent": False}


async def release_assignment(order_id: str, rider_id: str) -> None:
    await _release_assignment(keys=[k.order_assigned(order_id), k.rider_load(rider_id), k.rider_orders(rider_id)], args=[rider_id, order_id])
