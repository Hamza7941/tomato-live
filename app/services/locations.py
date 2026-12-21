"""Rider location ingestion. Pings live only in Redis: one pipeline of O(log N) writes per ping."""
import time
from datetime import datetime, timedelta, timezone

from app import keys as k
from app.config import settings
from app.rds import rds
from app.services.events import publish
from app.services.geo import eta_seconds


async def record_ping(rider_id: str, lat: float, lng: float) -> int:
    ts_ms = int(time.time() * 1000)
    pipe = rds.pipeline(transaction=False)
    pipe.geoadd(k.GEO, (lng, lat, rider_id))
    pipe.zadd(k.SEEN, {rider_id: ts_ms})
    pipe.hset(k.rider_loc(rider_id), mapping={"lat": lat, "lng": lng, "ts": ts_ms})
    pipe.smembers(k.rider_orders(rider_id))
    *_, order_ids = await pipe.execute()
    if order_ids:
        await _fan_out(rider_id, lat, lng, ts_ms, sorted(order_ids))
    return ts_ms


async def _fan_out(rider_id: str, lat: float, lng: float, ts_ms: int, order_ids: list[str]) -> None:
    pipe = rds.pipeline(transaction=False)
    for oid in order_ids:
        pipe.hgetall(k.order_meta(oid))
    metas = await pipe.execute()
    now = datetime.now(timezone.utc)
    for oid, meta in zip(order_ids, metas):
        if not meta:
            continue
        eta = eta_seconds(
            meta["status"], (lat, lng), (float(meta["plat"]), float(meta["plng"])), (float(meta["dlat"]), float(meta["dlng"]))
        )
        await publish(oid, "location", {
            "order_id": oid, "rider_id": rider_id, "lat": lat, "lng": lng, "ts": ts_ms, "status": meta["status"],
            "eta_seconds": eta, "eta_at": (now + timedelta(seconds=eta)).isoformat() if eta is not None else None,
        })


async def sweep_offline() -> int:
    """Riders silent for > rider_offline_after_s leave the GEO set, so they can never be offered work."""
    cutoff = int((time.time() - settings.rider_offline_after_s) * 1000)
    stale = await rds.zrangebyscore(k.SEEN, "-inf", cutoff)
    if stale:
        pipe = rds.pipeline(transaction=True)
        pipe.zrem(k.GEO, *stale)
        pipe.zrem(k.SEEN, *stale)
        await pipe.execute()
    return len(stale)


async def rider_status(rider_id: str) -> dict:
    loc = await rds.hgetall(k.rider_loc(rider_id))
    if not loc:
        return {"online": False, "lat": None, "lng": None, "ts": None, "silent_s": None}
    silent = time.time() - int(loc["ts"]) / 1000
    return {
        "online": silent <= settings.rider_offline_after_s,
        "lat": float(loc["lat"]), "lng": float(loc["lng"]), "ts": int(loc["ts"]), "silent_s": round(silent, 1),
    }
